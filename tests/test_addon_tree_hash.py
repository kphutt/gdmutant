"""The tree hashes that prove a downloaded test addon is the pinned one.

A hash that skipped a file, or its name, would still match a changed download. Each expected value
here is built from the written-out rule, not from the installer.
"""

from __future__ import annotations

import hashlib
import http.client
import importlib
import io
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"

#: In byte order of the relative path: "-" sorts before ".", and "." before "/". Sorting by folder,
#: as a directory walk does, gives another order. One file holds bytes that aren't text.
FILES = {"a-b/x.gd": b"one", "a.gd": b"two", "a/x.gd": b"three", "font.bin": b"\r\n\xff\x00"}


def _installer(name: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    monkeypatch.delitem(sys.modules, name, raising=False)
    return importlib.import_module(name)


def _tree(root: Path) -> Path:
    for rel, data in reversed(FILES.items()):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    (root / "empty").mkdir()
    return root


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _gdunit4(files: dict[str, bytes]) -> str:
    return _sha("".join(f"{_sha(data)}  ./{rel}\n" for rel, data in files.items()).encode())


def _gut(files: dict[str, bytes]) -> str:
    return _sha("\n".join(f"{rel}\0{_sha(data)}" for rel, data in files.items()).encode())


@pytest.mark.parametrize(
    ("name", "expected"), [("install_gdunit4", _gdunit4), ("install_gut", _gut)]
)
def test_the_hash_covers_every_file_its_name_and_its_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, expected: Any
) -> None:
    installer = _installer(name, monkeypatch)
    root = _tree(tmp_path / "addon")
    assert installer.tree_hash(root) == expected(FILES)
    (root / "a" / "x.gd").write_bytes(b"THREE")
    changed = installer.tree_hash(root)
    assert changed == expected(FILES | {"a/x.gd": b"THREE"})
    (root / "z.gd").write_bytes(b"")
    assert installer.tree_hash(root) == expected(FILES | {"a/x.gd": b"THREE", "z.gd": b""})


def test_the_gdunit4_hash_leaves_out_links(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Pretended, because making a link needs a special right on Windows.
    installer = _installer("install_gdunit4", monkeypatch)
    root = _tree(tmp_path / "addon")
    monkeypatch.setattr(Path, "is_symlink", lambda self: self.name == "a.gd")
    without = {rel: data for rel, data in FILES.items() if rel != "a.gd"}
    assert installer.tree_hash(root) == _gdunit4(without)


class _Response:
    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def read(self) -> bytes:
        return b"archive"


@pytest.mark.parametrize("failures", [0, 4, 5])
def test_a_download_is_tried_five_times_then_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failures: int
) -> None:
    shared = _installer("_addon_install", monkeypatch)
    asked: list[str] = []

    def urlopen(request: Any) -> _Response:
        asked.append(request.full_url)
        if len(asked) <= failures:
            kinds = (
                ConnectionError,
                TimeoutError,
                shared.urllib.error.URLError,
                http.client.HTTPException,
            )
            raise kinds[(len(asked) - 1) % 4](f"failure {len(asked)}")
        return _Response()

    monkeypatch.setattr(shared.urllib.request, "urlopen", urlopen)
    dest = tmp_path / "addon.tar.gz"
    url = "https://example.invalid/addon.tar.gz"
    if failures < 5:
        shared._download(url, dest)
        assert dest.read_bytes() == b"archive"
    else:
        with pytest.raises(RuntimeError) as raised:
            shared._download(url, dest)
        assert str(raised.value) == f"download failed after 5 attempts: {url}"
        assert str(raised.value.__cause__) == "failure 5"
        assert not dest.exists()
    assert asked == [url] * min(failures + 1, 5)


def _install(shared: Any, tmp_path: Path, pin: str, cache: Path) -> tuple[int, list[str]]:
    """Install from a cached archive whose addon has a neighbour, and say what was unpacked."""
    source = _tree(tmp_path / "source")
    cache.mkdir()
    with tarfile.open(cache / "abc.tar.gz", "w:gz") as tar:
        for folder in ("addons/x", "addons/x-other", "docs"):
            tar.add(source, arcname=f"Repo-abc/{folder}")
    unpacked: list[str] = []

    def tree_hash(root: Path) -> str:
        unpacked.extend(p.relative_to(root.parent.parent).as_posix() for p in root.rglob("*.gd"))
        unpacked.extend(p.name for p in [*root.parent.iterdir(), *root.parent.parent.iterdir()])
        return "the real hash"

    code = shared.install_addon(
        name="X",
        version="v1",
        sha="abc",
        repo="o/r",
        archive_member="Repo-abc/addons/x",
        dest_relpath="corpus/addons/x",
        tree_hash_pin=pin,
        tree_hash=tree_hash,
        cache_dir=cache,
    )
    return code, sorted(unpacked)


@pytest.mark.parametrize("pin", ["the real hash", "another hash"])
def test_only_the_addon_is_unpacked_and_only_a_matching_one_is_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], pin: str
) -> None:
    shared = _installer("_addon_install", monkeypatch)
    # No `repo_root` is passed, so the installer works it out from where its own file is.
    monkeypatch.setattr(
        shared, "__file__", str(tmp_path / "repo" / "scripts" / "_addon_install.py")
    )
    cache = tmp_path / "cache"
    code, unpacked = _install(shared, tmp_path, pin, cache)
    assert unpacked == ["addons", "addons/x/a-b/x.gd", "addons/x/a.gd", "addons/x/a/x.gd", "x"]
    installed = tmp_path / "repo" / "corpus" / "addons" / "x" / "a.gd"
    err = capsys.readouterr().err
    if pin == "the real hash":
        assert (code, installed.read_bytes(), err) == (0, FILES["a.gd"], "")
        return
    assert (code, installed.exists()) == (1, False)
    assert err.splitlines() == [
        "ERROR: X addon hash mismatch.",
        "  expected: another hash",
        "  got:      the real hash",
        "If you deliberately changed PIN_SHA/PIN_VERSION, update PIN_TREE_HASH to the value above.",
        "If you did NOT, the download may be corrupt or tampered \u2014 do not install.",
        f"The archive came through the cache at {cache / 'abc.tar.gz'}: a poisoned cache fails "
        "here exactly as a tampered download does.",
    ]


@pytest.mark.parametrize("cached", [True, False])
@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE])
def test_an_archive_holding_a_link_is_refused_before_it_is_unpacked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: bytes,
    cached: bool,
) -> None:
    shared = _installer("_addon_install", monkeypatch)
    archive = tmp_path / "abc.tar.gz"
    monkeypatch.setattr(
        shared, "_download", lambda url, dest: dest.write_bytes(archive.read_bytes())
    )
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(_tree(tmp_path / "source"), arcname="Repo-abc/x")
        for name in ("Repo-abc/x/one", "Repo-abc/x/two", "Repo-abc/elsewhere"):
            entry = tarfile.TarInfo(name)
            entry.type, entry.linkname = kind, "a.gd"
            tar.addfile(entry)
    code = shared.install_addon(
        name="X",
        version="v1",
        sha="abc",
        repo="o/r",
        archive_member="Repo-abc/x",
        dest_relpath="x",
        tree_hash_pin="",
        tree_hash=lambda root: pytest.fail("it was unpacked"),
        cache_dir=tmp_path if cached else None,
        repo_root=tmp_path / "repo",
    )
    assert (code, (tmp_path / "repo").exists()) == (1, False)
    assert capsys.readouterr().err == (
        "ERROR: the X archive holds something other than files and folders, "
        "so it was not installed: Repo-abc/x/one, Repo-abc/x/two\n"
    ) + (
        f"The archive came through the cache at {archive}. Delete it to download it again.\n"
        if cached
        else ""
    )


def test_without_a_cache_a_mismatch_does_not_mention_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    shared = _installer("_addon_install", monkeypatch)
    archive = tmp_path / "x.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(_tree(tmp_path / "source"), arcname="Repo-abc/x")
    monkeypatch.setattr(
        shared, "_download", lambda url, dest: dest.write_bytes(archive.read_bytes())
    )
    code = shared.install_addon(
        name="X",
        version="v1",
        sha="abc",
        repo="o/r",
        archive_member="Repo-abc/x",
        dest_relpath="x",
        tree_hash_pin="another hash",
        tree_hash=lambda root: "the real hash",
        repo_root=tmp_path / "repo",
    )
    err = capsys.readouterr().err
    assert (code, "hash mismatch" in err, "cache" in err) == (1, True, False)


def test_an_archive_entry_that_points_outside_the_temp_folder_stops_the_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = _installer("_addon_install", monkeypatch)
    with tarfile.open(tmp_path / "abc.tar.gz", "w:gz") as tar:
        tar.addfile(tarfile.TarInfo("Repo-abc/x/../../../outside.gd"), io.BytesIO())
    with pytest.raises(tarfile.OutsideDestinationError):
        shared.install_addon(
            name="X",
            version="v1",
            sha="abc",
            repo="o/r",
            archive_member="Repo-abc/x",
            dest_relpath="x",
            tree_hash_pin="",
            tree_hash=lambda root: "",
            cache_dir=tmp_path,
            repo_root=tmp_path / "repo",
        )
