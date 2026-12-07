"""The clone CI builds for the gdUnit4 dogfood, proven against a tiny fake upstream.

``scripts/fetch_gdunit4_tags.py`` fetches two pinned tags into an object store CI caches, then
always builds a fresh bare clone from that store and checks every object with ``git fsck``. These
tests build a two-tag repository in a temp folder and serve it over ``file://``, so nothing here
touches the network. What they pin: a tag that moved upstream fails the fetch, a cached store with
a changed byte fails the check (loose or packed), a store missing a pinned commit fails, and a
store that points git at another object store is refused.
"""

from __future__ import annotations

import hashlib
import importlib
import os
import subprocess
import zlib
from pathlib import Path
from types import ModuleType

import pytest
from conftest import copy_of_template
from dogfood_clone import ADDON_SRC, GDUNIT4_VERSIONS, extract_addon_src, git_env

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"

_GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
}

#: The content of the one file at tag v1, so a test can name its blob.
_V1_CONTENT = b"var a = 1\n"


def _script(monkeypatch: pytest.MonkeyPatch, name: str) -> ModuleType:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    return importlib.import_module(name)


def _git(repo: Path, *args: str) -> str:
    env = {**git_env(), **_GIT_IDENTITY}
    done = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        env=env,
        encoding="utf-8",
        errors="replace",
    )
    return done.stdout.strip()


def _build_upstream(root: Path) -> dict[str, str]:
    """``root/upstream``: tag v1 holds ``old.gd``, tag v2 holds ``new.gd``. Returns the pins.

    v1 has a parent, an empty commit named in ``root/zero-commit``, which a depth-1 fetch of the
    two tags must not bring along."""
    repo = root / "upstream"
    src = repo / ADDON_SRC
    src.mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "zero")
    (root / "zero-commit").write_bytes(_git(repo, "rev-parse", "HEAD").encode())
    (src / "old.gd").write_bytes(_V1_CONTENT)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "one")
    _git(repo, "tag", "v1")
    (src / "old.gd").unlink()
    (src / "new.gd").write_bytes(b"var b = 2\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "two")
    _git(repo, "tag", "v2")
    return {tag: _git(repo, "rev-parse", f"{tag}^{{commit}}") for tag in ("v1", "v2")}


def _build_stores(root: Path) -> dict[str, str]:
    """The fake upstream, plus the object store a fetch of it leaves (``root/loose``) and the same
    objects packed (``root/packed``), and v1's root tree in ``root/v1-tree``. Built once per
    process; returns the pins."""
    import fetch_gdunit4_tags as fetch

    pins = _build_upstream(root)
    (root / "v1-tree").write_bytes(_git(root / "upstream", "rev-parse", "v1^{tree}").encode())
    fetch.fetch_objects((root / "upstream").as_uri(), pins, root / "loose")
    packer = root / "packer.git"
    fetch.assemble(root / "loose", packer, pins)
    _git(packer, "repack", "-a", "-d", "-q")
    (root / "packed" / "pack").mkdir(parents=True)
    for item in (packer / "objects" / "pack").iterdir():
        (root / "packed" / "pack" / item.name).write_bytes(item.read_bytes())
    return pins


@pytest.fixture
def stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict[str, str]]:
    _script(monkeypatch, "fetch_gdunit4_tags")
    root = tmp_path / "stores"
    pins: dict[str, str] = copy_of_template(root, "fetch_gdunit4_tags stores", _build_stores)
    return root, pins


def _make_writable(path: Path) -> None:
    """git writes its object files read-only; a test that tampers with one must undo that."""
    os.chmod(path, 0o644)


def test_the_pins_cover_every_dogfood_version_and_match_the_install_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetch = _script(monkeypatch, "fetch_gdunit4_tags")
    install = _script(monkeypatch, "install_gdunit4")
    assert tuple(sorted(fetch.PINS)) == GDUNIT4_VERSIONS
    assert fetch.PINS[install.PIN_VERSION] == install.PIN_SHA
    for sha in fetch.PINS.values():
        assert len(sha) == 40 and int(sha, 16) >= 0


def test_the_cache_key_names_every_pinned_tag_and_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    fetch = _script(monkeypatch, "fetch_gdunit4_tags")
    key = fetch.cache_key(fetch.PINS)
    for tag, sha in fetch.PINS.items():
        assert f"{tag}-{sha}" in key
    moved = {**fetch.PINS, "v6.0.0": "0" * 40}
    assert fetch.cache_key(moved) != key


def test_a_fetched_store_builds_a_clone_the_dogfood_reads_at_each_tag(
    stores: tuple[Path, dict[str, str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetch = _script(monkeypatch, "fetch_gdunit4_tags")
    root, pins = stores
    clone = tmp_path / "clone.git"
    fetch.assemble(root / "loose", clone, pins)
    one = extract_addon_src(clone, "v1", tmp_path / "out1")
    two = extract_addon_src(clone, "v2", tmp_path / "out2")
    assert sorted(p.name for p in one.iterdir()) == ["old.gd"]
    assert sorted(p.name for p in two.iterdir()) == ["new.gd"]
    assert (clone / "shallow").read_bytes() == "".join(
        sha + "\n" for sha in sorted(pins.values())
    ).encode("ascii")


def test_the_fetch_takes_the_tag_commits_and_not_their_history(
    stores: tuple[Path, dict[str, str]],
) -> None:
    root, pins = stores
    loose = root / "loose"

    def stored(sha: str) -> bool:
        return (loose / sha[:2] / sha[2:]).is_file()

    # The store is loose here (a fetch this small is not packed), so a missing file means a
    # missing object.
    assert all(stored(sha) for sha in pins.values())
    assert not stored((root / "zero-commit").read_bytes().decode())


def test_a_clone_git_cannot_create_fails_with_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetch = _script(monkeypatch, "fetch_gdunit4_tags")
    (tmp_path / "objects").mkdir()
    (tmp_path / "a-file").write_bytes(b"")
    with pytest.raises(fetch.CloneError, match="git init failed"):
        fetch.assemble(tmp_path / "objects", tmp_path / "a-file" / "clone.git", {"v1": "0" * 40})


def test_a_staging_repository_git_cannot_create_fails_with_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fetch's staging repository lives in a fresh temp folder, so git refusing to create it
    is stood in for: the first ``git init`` answers as a failed one would, and nothing runs."""
    fetch = _script(monkeypatch, "fetch_gdunit4_tags")
    real = fetch._git

    def refuse_init(*args: str) -> subprocess.CompletedProcess[str]:
        if args[0] == "init":
            return subprocess.CompletedProcess(["git", *args], 128, "", "cannot create")
        result: subprocess.CompletedProcess[str] = real(*args)
        return result

    monkeypatch.setattr(fetch, "_git", refuse_init)
    with pytest.raises(fetch.CloneError, match="git init failed: cannot create"):
        fetch.fetch_objects("file:///nowhere", {"v1": "0" * 40}, tmp_path / "objects")
    assert not (tmp_path / "objects").exists()


def test_a_packed_store_builds_the_same_clone(
    stores: tuple[Path, dict[str, str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetch = _script(monkeypatch, "fetch_gdunit4_tags")
    root, pins = stores
    fetch.assemble(root / "packed", tmp_path / "clone.git", pins)


def test_an_upstream_tag_that_moved_fails_the_fetch_and_writes_nothing(
    stores: tuple[Path, dict[str, str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetch = _script(monkeypatch, "fetch_gdunit4_tags")
    root, pins = stores
    moved = {"v1": pins["v2"], "v2": pins["v2"]}
    objects = tmp_path / "objects"
    with pytest.raises(fetch.CloneError, match=r"upstream tag v1 resolves to .*not the pinned"):
        fetch.fetch_objects((root / "upstream").as_uri(), moved, objects)
    assert not objects.exists()


def test_a_missing_upstream_tag_fails_the_fetch(
    stores: tuple[Path, dict[str, str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetch = _script(monkeypatch, "fetch_gdunit4_tags")
    root, pins = stores
    with pytest.raises(fetch.CloneError, match="git fetch .* failed after 3 attempts"):
        fetch.fetch_objects((root / "upstream").as_uri(), {"v9": pins["v1"]}, tmp_path / "o")
    assert not (tmp_path / "o").exists()


@pytest.mark.parametrize(("failures", "fetches"), [(5, 3), (1, 2), (0, 1)])
def test_a_failed_fetch_is_tried_three_times_and_a_good_one_once(
    failures: int, fetches: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every git call is stood in for, so this starts no process: ``init`` succeeds, the first
    ``failures`` fetches fail, and the tag read answers nothing (so a fetch that worked still
    fails the pin check, after the fetch count is known)."""
    fetch = _script(monkeypatch, "fetch_gdunit4_tags")
    seen: list[str] = []

    def fake_git(*args: str) -> subprocess.CompletedProcess[str]:
        command = next(a for a in args if a in ("init", "fetch", "rev-parse"))
        seen.append(command)
        failed = command == "fetch" and seen.count("fetch") <= failures
        failed = failed or command == "rev-parse"
        return subprocess.CompletedProcess(["git", *args], 128 if failed else 0, "", "refused")

    monkeypatch.setattr(fetch, "_git", fake_git)
    expected = "failed after 3 attempts" if failures >= 3 else "resolves to nothing"
    with pytest.raises(fetch.CloneError, match=expected):
        fetch.fetch_objects("file:///nowhere", {"v1": "0" * 40}, tmp_path / "o")
    assert seen.count("fetch") == fetches
    assert not (tmp_path / "o").exists()


def test_a_poisoned_loose_object_in_the_cache_fails_the_check(
    stores: tuple[Path, dict[str, str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The blob for v1's file keeps its name but gets other content: what a poisoned cache is."""
    fetch = _script(monkeypatch, "fetch_gdunit4_tags")
    root, pins = stores
    header = f"blob {len(_V1_CONTENT)}\0".encode()
    name = hashlib.sha1(header + _V1_CONTENT).hexdigest()
    blob = root / "loose" / name[:2] / name[2:]
    assert blob.is_file()
    _make_writable(blob)
    blob.write_bytes(zlib.compress(header + b"var a = 9\n"))
    with pytest.raises(fetch.CloneError, match="git fsck found objects"):
        fetch.assemble(root / "loose", tmp_path / "clone.git", pins)


def test_a_poisoned_pack_in_the_cache_fails_the_check(
    stores: tuple[Path, dict[str, str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real gdUnit4 fetch lands as a pack, so a changed byte inside one must fail too."""
    fetch = _script(monkeypatch, "fetch_gdunit4_tags")
    root, pins = stores
    (pack,) = (root / "packed" / "pack").glob("*.pack")
    _make_writable(pack)
    data = bytearray(pack.read_bytes())
    data[len(data) // 2] ^= 0xFF
    pack.write_bytes(bytes(data))
    with pytest.raises(fetch.CloneError):
        fetch.assemble(root / "packed", tmp_path / "clone.git", pins)


def test_a_store_without_a_pinned_commit_fails(
    stores: tuple[Path, dict[str, str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetch = _script(monkeypatch, "fetch_gdunit4_tags")
    root, pins = stores
    other = {**pins, "v2": "1" * 40}
    with pytest.raises(fetch.CloneError, match="is not there"):
        fetch.assemble(root / "loose", tmp_path / "clone.git", other)


def test_a_pin_that_names_a_tree_not_a_commit_fails(
    stores: tuple[Path, dict[str, str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """git will point a ref at any object it has; the clone's tags must point at commits."""
    fetch = _script(monkeypatch, "fetch_gdunit4_tags")
    root, pins = stores
    tree = (root / "v1-tree").read_bytes().decode()
    with pytest.raises(fetch.CloneError, match="is not a commit"):
        fetch.assemble(root / "loose", tmp_path / "clone.git", {**pins, "v1": tree})


def test_a_store_that_names_other_object_stores_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetch = _script(monkeypatch, "fetch_gdunit4_tags")
    objects = tmp_path / "objects"
    (objects / "info").mkdir(parents=True)
    (objects / "info" / "alternates").write_text("/elsewhere\n", encoding="utf-8")
    with pytest.raises(fetch.CloneError, match="alternates"):
        fetch.assemble(objects, tmp_path / "clone.git", {"v1": "0" * 40})
    assert not (tmp_path / "clone.git").exists()


def test_an_existing_clone_is_never_reused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fetch = _script(monkeypatch, "fetch_gdunit4_tags")
    clone = tmp_path / "clone.git"
    clone.mkdir()
    with pytest.raises(fetch.CloneError, match="only ever built fresh"):
        fetch.assemble(tmp_path / "objects", clone, {"v1": "0" * 40})


def _record_build(
    fetch: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[str, Path, Path | None]]:
    calls: list[tuple[str, Path, Path | None]] = []

    def fake_fetch(upstream: str, pins: dict[str, str], objects: Path) -> None:
        calls.append(("fetch", objects, None))
        (objects / "pack").mkdir(parents=True)

    def fake_assemble(objects: Path, clone: Path, pins: dict[str, str]) -> None:
        calls.append(("assemble", objects, clone))

    monkeypatch.setattr(fetch, "fetch_objects", fake_fetch)
    monkeypatch.setattr(fetch, "assemble", fake_assemble)
    return calls


@pytest.mark.parametrize("restored", ["nothing", "an empty folder"])
def test_a_cache_miss_fetches_then_checks(
    restored: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetch = _script(monkeypatch, "fetch_gdunit4_tags")
    calls = _record_build(fetch, monkeypatch)
    objects, clone = tmp_path / "objects", tmp_path / "clone.git"
    if restored == "an empty folder":
        objects.mkdir()
    assert fetch.build("u", {"v1": "0" * 40}, objects, clone) == "upstream"
    assert calls == [("fetch", objects, None), ("assemble", objects, clone)]


def test_a_cache_hit_skips_the_fetch_but_not_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetch = _script(monkeypatch, "fetch_gdunit4_tags")
    calls = _record_build(fetch, monkeypatch)
    objects, clone = tmp_path / "objects", tmp_path / "clone.git"
    (objects / "pack").mkdir(parents=True)
    assert fetch.build("u", {"v1": "0" * 40}, objects, clone) == "cache"
    assert calls == [("assemble", objects, clone)]


def test_the_command_line_reports_hit_miss_and_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fetch = _script(monkeypatch, "fetch_gdunit4_tags")
    args = ["--objects", str(tmp_path / "o"), "--clone", str(tmp_path / "c")]
    for source, said in (("cache", "Cache hit"), ("upstream", "Cache miss")):
        monkeypatch.setattr(fetch, "build", lambda *a, s=source: s)
        assert fetch.main(args) == 0
        out = capsys.readouterr().out
        assert said in out and "(verified)" in out

    def broken(*_: object) -> str:
        raise fetch.CloneError("tampered")

    monkeypatch.setattr(fetch, "build", broken)
    assert fetch.main(args) == 1
    captured = capsys.readouterr()
    assert "ERROR: tampered" in captured.err and "verified" not in captured.out

    assert fetch.main(["--print-cache-key"]) == 0
    assert capsys.readouterr().out.strip() == fetch.cache_key(fetch.PINS)
    with pytest.raises(SystemExit) as stopped:
        fetch.main(["--objects", str(tmp_path / "o")])
    assert stopped.value.code == 2
