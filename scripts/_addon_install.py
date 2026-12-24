#!/usr/bin/env python3
"""Shared installer for a pinned, NOT-vendored Godot addon downloaded into the corpus fixture.

Both scripts/install_gdunit4.py and scripts/install_gut.py are thin pin-carriers over this: each
passes its single pin (version + commit SHA + tree-hash), its archive layout, and its own tree-hash
function; this module does the download + extract + verification + install.

Why a hash of the extracted addon *tree* (not the release tag, not the source tarball's bytes): tags
can be re-pointed, and GitHub's source-tarball gzip bytes can change under you (the 2023 codeload
recompression broke checksums ecosystem-wide). A tree hash is immune to both.

The two addons deliberately use DIFFERENT tree-hash functions (each script supplies its own): their
pins were computed with different methods and must each verify byte-for-byte — see the two callers.
This module is agnostic to which one it's handed.

The download can be cached (``--cache-dir``, used by CI). A cached archive replaces only the
network fetch: it is extracted and tree-hashed exactly like a fresh download, before anything is
installed, so a poisoned cache fails the same way a tampered download does. The cache key names the
pinned commit and the tree hash (``--print-cache-key``), so moving either pin misses the cache.
"""

import argparse
import http.client
import shutil
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

_DOWNLOAD_RETRIES = 5


def _download(url: str, dest: Path) -> None:
    """Fetch ``url`` into ``dest``, retrying transient failures.

    Mirrors the old ``curl -fsSL --retry 5 --retry-all-errors``: up to five attempts over any error.
    """
    request = urllib.request.Request(url, headers={"User-Agent": "gdmutant-addon-installer"})
    last_error: Exception | None = None
    for attempt in range(1, _DOWNLOAD_RETRIES + 1):
        try:
            with urllib.request.urlopen(request) as response:
                dest.write_bytes(response.read())
            return
        except (
            urllib.error.URLError,
            http.client.HTTPException,  # `IncompleteRead`: the connection was cut part way
            TimeoutError,
            ConnectionError,
        ) as error:
            last_error = error
            if attempt == _DOWNLOAD_RETRIES:
                break
    raise RuntimeError(f"download failed after {_DOWNLOAD_RETRIES} attempts: {url}") from last_error


def cache_key(name: str, sha: str, tree_hash_pin: str) -> str:
    """The cache key for one addon pin: its name, pinned commit and pinned tree hash."""
    return f"addon-{name.lower()}-{sha}-{tree_hash_pin}"


def _fetch_archive(url: str, sha: str, name: str, tmp: Path, cache_dir: Path | None) -> Path:
    """The archive to verify: from ``cache_dir`` when it holds this commit's, else downloaded.

    A download into ``cache_dir`` is written to the temp folder first and moved into place, so a
    failed download never leaves a partial archive behind for the next run to find."""
    if cache_dir is None:
        archive = tmp / "addon.tar.gz"
        _download(url, archive)
        return archive
    archive = cache_dir / f"{sha}.tar.gz"
    if archive.is_file():
        print(f"Cache hit: using the cached {name} archive {archive.name}; verifying it below.")
        return archive
    print(f"Cache miss: downloading the {name} archive into {cache_dir}.")
    cache_dir.mkdir(parents=True, exist_ok=True)
    partial = tmp / "addon.tar.gz"
    _download(url, partial)
    shutil.move(partial, archive)
    return archive


def install_addon(
    *,
    name: str,
    version: str,
    sha: str,
    repo: str,
    archive_member: str,
    dest_relpath: str,
    tree_hash_pin: str,
    tree_hash: Callable[[Path], str],
    cache_dir: Path | None = None,
    repo_root: Path | None = None,
) -> int:
    """Download the pinned addon, verify its tree hash, and install it into the repo.

    ``archive_member`` is the path INSIDE the GitHub source tarball to extract (e.g.
    ``gdUnit4-<sha>/addons/gdUnit4``). ``dest_relpath`` is where it lands, relative to the repo root
    (e.g. ``corpus/addons/gdUnit4``). ``tree_hash`` computes the addon's deterministic content hash;
    it must match ``tree_hash_pin`` or nothing is installed. ``cache_dir``, when given, is read
    before the network and filled on a miss; a cached archive is verified exactly as a download is.
    ``repo_root`` defaults to this checkout. Returns a process exit code.
    """
    if repo_root is None:
        repo_root = Path(__file__).resolve().parent.parent
    dest = repo_root / dest_relpath
    url = f"https://github.com/{repo}/archive/{sha}.tar.gz"

    print(f"Getting {name} {version} ({sha[:12]}) ...")
    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        archive = _fetch_archive(url, sha, name, tmp, cache_dir)

        with tarfile.open(archive, "r:gz") as tar:
            members = [
                member
                for member in tar.getmembers()
                if member.name == archive_member or member.name.startswith(archive_member + "/")
            ]
            # The tree hashes skip some links, but the copy below follows them, so a link could
            # install content that no hash covered. Neither addon has one.
            odd = [member.name for member in members if not (member.isfile() or member.isdir())]
            if odd:
                print(
                    f"ERROR: the {name} archive holds something other than files and folders, "
                    f"so it was not installed: {', '.join(odd)}",
                    file=sys.stderr,
                )
                if cache_dir is not None:
                    print(
                        f"The archive came through the cache at {archive}. Delete it to "
                        "download it again.",
                        file=sys.stderr,
                    )
                return 1
            tar.extractall(tmp, members=members, filter="data")
        extracted = tmp / archive_member

        got = tree_hash(extracted)
        if got != tree_hash_pin:
            print(f"ERROR: {name} addon hash mismatch.", file=sys.stderr)
            print(f"  expected: {tree_hash_pin}", file=sys.stderr)
            print(f"  got:      {got}", file=sys.stderr)
            print(
                "If you deliberately changed PIN_SHA/PIN_VERSION, update PIN_TREE_HASH to the "
                "value above.",
                file=sys.stderr,
            )
            print(
                "If you did NOT, the download may be corrupt or tampered — do not install.",
                file=sys.stderr,
            )
            if cache_dir is not None:
                print(
                    f"The archive came through the cache at {archive}: a poisoned cache fails "
                    "here exactly as a tampered download does.",
                    file=sys.stderr,
                )
            return 1

        if dest.exists():
            shutil.rmtree(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(extracted, dest)

    print(f"Installed {name} {version} -> {dest_relpath} (verified).")
    return 0


def main(argv: list[str] | None, **pin: Any) -> int:
    """The command line both install scripts share: install, or print the cache key.

    ``pin`` is ``install_addon``'s keyword arguments, minus ``cache_dir`` (the command line's)."""
    parser = argparse.ArgumentParser(description=f"Install the pinned {pin['name']} addon.")
    parser.add_argument(
        "--cache-dir",
        type=Path,
        help="read the download from here when present, else download into it (always verified)",
    )
    parser.add_argument(
        "--print-cache-key",
        action="store_true",
        help="print the cache key (pinned commit + tree hash) and exit",
    )
    args = parser.parse_args(argv)
    if args.print_cache_key:
        print(cache_key(pin["name"], pin["sha"], pin["tree_hash_pin"]))
        return 0
    return install_addon(**pin, cache_dir=args.cache_dir)
