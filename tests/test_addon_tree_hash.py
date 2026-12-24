"""The tree hashes that prove a downloaded test addon is the pinned one.

A hash that skipped a file, or its name, would still match a changed download. Each expected value
here is built from the written-out rule, not from the installer.
"""

from __future__ import annotations

import hashlib
import importlib
import sys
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
            raise ConnectionError(f"failure {len(asked)}")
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
