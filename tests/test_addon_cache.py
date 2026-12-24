"""The addon installers' download cache: a hit skips the network, never the tree-hash check.

``scripts/_addon_install.py`` reads a pinned addon's archive from ``--cache-dir`` when it is there
and downloads into it when not. Either way the archive is extracted and tree-hashed before anything
is installed. These tests build a small archive shaped like GitHub's source tarball and stand in for
the download, so nothing here touches the network.
"""

from __future__ import annotations

import importlib
import io
import tarfile
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
SHA = "a" * 40
MEMBER = f"Addon-{SHA}/addons/addon"


def _script(monkeypatch: pytest.MonkeyPatch, name: str) -> ModuleType:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    return importlib.import_module(name)


def _archive(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for rel, data in files.items():
            info = tarfile.TarInfo(f"{MEMBER}/{rel}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


GOOD = {"plugin.gd": b"extends Node\n", "sub/x.gd": b"var x = 1\n"}
TAMPERED = {"plugin.gd": b"extends Node\nOS.execute('evil')\n", "sub/x.gd": b"var x = 1\n"}


class _Setup:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.mod = _script(monkeypatch, "_addon_install")
        gut = _script(monkeypatch, "install_gut")
        self.tree_hash = gut.tree_hash
        source = tmp_path / "good"
        for rel, data in GOOD.items():
            (source / rel).parent.mkdir(parents=True, exist_ok=True)
            (source / rel).write_bytes(data)
        self.pin = self.tree_hash(source)
        self.root = tmp_path / "repo"
        self.cache = tmp_path / "cache"
        self.served = _archive(GOOD)
        self.downloads: list[str] = []

        def fake_download(url: str, dest: Path) -> None:
            self.downloads.append(url)
            dest.write_bytes(self.served)

        monkeypatch.setattr(self.mod, "_download", fake_download)

    def install(self, cache_dir: Path | None) -> int:
        result: int = self.mod.install_addon(
            name="Addon",
            version="v1",
            sha=SHA,
            repo="someone/Addon",
            archive_member=MEMBER,
            dest_relpath="corpus/addons/addon",
            tree_hash_pin=self.pin,
            tree_hash=self.tree_hash,
            cache_dir=cache_dir,
            repo_root=self.root,
        )
        return result

    @property
    def installed(self) -> Path:
        return self.root / "corpus" / "addons" / "addon"


@pytest.fixture
def setup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Setup:
    return _Setup(monkeypatch, tmp_path)


def test_without_a_cache_every_install_downloads(setup: _Setup) -> None:
    assert setup.install(None) == 0
    assert setup.install(None) == 0
    assert len(setup.downloads) == 2
    assert (setup.installed / "plugin.gd").read_bytes() == GOOD["plugin.gd"]


def test_a_miss_downloads_into_the_cache_and_a_hit_does_not_download(
    setup: _Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    assert setup.install(setup.cache) == 0
    assert setup.downloads == [f"https://github.com/someone/Addon/archive/{SHA}.tar.gz"]
    assert (setup.cache / f"{SHA}.tar.gz").read_bytes() == setup.served
    assert "Cache miss" in capsys.readouterr().out

    setup.served = b"the network must not be asked again"
    assert setup.install(setup.cache) == 0
    assert len(setup.downloads) == 1
    out = capsys.readouterr().out
    assert "Cache hit" in out and "(verified)" in out
    assert (setup.installed / "sub" / "x.gd").read_bytes() == GOOD["sub/x.gd"]


def test_a_poisoned_cache_fails_the_tree_hash_and_installs_nothing(
    setup: _Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    setup.cache.mkdir()
    (setup.cache / f"{SHA}.tar.gz").write_bytes(_archive(TAMPERED))
    assert setup.install(setup.cache) == 1
    assert setup.downloads == []
    assert not setup.installed.exists()
    err = capsys.readouterr().err
    assert "hash mismatch" in err and "came through the cache" in err


def test_a_tampered_download_fails_the_same_way(
    setup: _Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    setup.served = _archive(TAMPERED)
    assert setup.install(None) == 1
    assert not setup.installed.exists()
    assert "hash mismatch" in capsys.readouterr().err


def test_a_failed_download_leaves_no_partial_archive_in_the_cache(
    setup: _Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    def half_then_fail(url: str, dest: Path) -> None:
        dest.write_bytes(b"half an archive")
        raise RuntimeError("download failed")

    monkeypatch.setattr(setup.mod, "_download", half_then_fail)
    with pytest.raises(RuntimeError, match="download failed"):
        setup.install(setup.cache)
    assert not (setup.cache / f"{SHA}.tar.gz").exists()


@pytest.mark.parametrize("script", ["install_gdunit4", "install_gut"])
def test_each_installer_prints_a_key_of_its_pinned_commit_and_tree_hash(
    script: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _script(monkeypatch, script)
    shared = _script(monkeypatch, "_addon_install")
    # Asking for the key must not install anything.
    monkeypatch.setattr(shared, "install_addon", lambda **kwargs: pytest.fail("it installed"))
    assert module.main(["--print-cache-key"]) == 0
    key = capsys.readouterr().out.strip()
    assert module.PIN_SHA in key and module.PIN_TREE_HASH in key
    assert key.startswith("addon-")


@pytest.mark.parametrize("script", ["install_gdunit4", "install_gut"])
def test_each_installer_passes_the_cache_dir_through(
    script: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _script(monkeypatch, script)
    shared = _script(monkeypatch, "_addon_install")
    seen: dict[str, Any] = {}

    def fake_install(**kwargs: Any) -> int:
        seen.update(kwargs)
        return 7

    monkeypatch.setattr(shared, "install_addon", fake_install)
    assert module.main(["--cache-dir", str(tmp_path)]) == 7
    assert seen["cache_dir"] == tmp_path
    assert seen["sha"] == module.PIN_SHA and seen["tree_hash_pin"] == module.PIN_TREE_HASH
    assert module.main([]) == 7
    assert seen["cache_dir"] is None
