"""Tests for the GDScript adapter's ``project.godot`` handling, and the ``user://`` isolation
a ``--jobs`` worker's copy needs (`gdmutant.adapters.gdscript.project_settings`).

What makes this worth a module of its own: the isolation is the difference between a parallel run
that reports the same survivors as a serial one and a parallel run that reports fewer. The live
gate (`tests/test_selftest_parallel_determinism.py`) proves it end to end against real Godot; these
are the cheap, every-platform checks of the settings it writes and the directory it removes.
"""

from __future__ import annotations

import codecs
import io
import sys
from pathlib import Path

import pytest
from conftest import HELD, hold_files, left_behind

from gdmutant.adapters.gdscript import project_settings
from gdmutant.adapters.gdscript.project_settings import (
    godot_data_path,
    isolate_user_dir,
    release_user_dir,
    with_setting,
    worker_user_dir_name,
    worker_user_dirs_root,
)

_PLAIN = 'config_version=5\n\n[application]\n\nconfig/name="demo"\n'


def _settings(tmp_path: Path, text: str = _PLAIN) -> Path:
    project = tmp_path / "copy"
    project.mkdir()
    settings = project / "project.godot"
    settings.write_text(text, encoding="utf-8", newline="")
    return settings


def _read(settings: Path) -> str:
    return settings.read_text(encoding="utf-8")


def _section(text: str, name: str) -> str:
    """The lines of ``[name]`` in a project.godot, up to the next section header ("" if none)."""
    lines = text.split("\n")
    if f"[{name}]" not in lines:
        return ""
    body: list[str] = []
    for line in lines[lines.index(f"[{name}]") + 1 :]:
        if line.startswith("["):
            break
        body.append(line)
    return "\n".join(body)


@pytest.fixture
def windows_file_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Make ``Path.read_text`` / ``write_text`` behave as they do on a stock Windows machine.

    A call that names no encoding gets a legacy code page rather than UTF-8, and a write that
    leaves ``newline`` at its default turns every line feed into CRLF. Neither can be reached on
    Linux any other way (the line-ending rule is fixed when the interpreter is built), so this
    stands in for them at the two places `pathlib` hands those choices to `io`. The last lines prove
    the stand-in is live, so a `pathlib` that stops going through `io` fails here instead of
    letting every test that uses it pass without checking anything.
    """
    real_open = io.open

    def text_encoding_like_windows(encoding, stacklevel=2):  # type: ignore[no-untyped-def]
        # `pathlib` asks `io` what a call that named no encoding should use. Real answer: the
        # locale's (or UTF-8 under UTF-8 mode, which a poodle run forces); here, a legacy page.
        return "cp1252" if encoding is None else encoding

    def open_like_windows(  # type: ignore[no-untyped-def]
        file, mode="r", buffering=-1, encoding=None, errors=None, newline=None
    ):
        if newline is None and "w" in mode and "b" not in mode:
            newline = "\r\n"
        return real_open(file, mode, buffering, encoding, errors, newline)

    monkeypatch.setattr(io, "text_encoding", text_encoding_like_windows)
    monkeypatch.setattr(io, "open", open_like_windows)
    probe = tmp_path / "windows-probe.txt"
    probe.write_text("a\n")
    assert probe.read_bytes() == b"a\r\n", "the Windows stand-in is not reaching write_text"
    probe.write_bytes("\N{LATIN SMALL LETTER E WITH ACUTE}".encode())
    assert probe.read_text() != "\N{LATIN SMALL LETTER E WITH ACUTE}", "stand-in misses read_text"
    probe.unlink()


def test_an_isolated_copy_points_user_dir_at_its_own_token(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    isolate_user_dir(str(settings.parent), "run-w0")
    text = _read(settings)
    assert "config/use_custom_user_dir=true" in text
    assert f'config/custom_user_dir_name="{worker_user_dir_name("run-w0")}"' in text
    # Everything the project already said is still there: this runs on a copy of somebody's real
    # project, and a setting quietly dropped here is a suite that behaves differently per worker.
    assert 'config/name="demo"' in text
    assert text.startswith("config_version=5")


def test_an_isolated_copy_is_written_with_one_line_ending(tmp_path: Path) -> None:
    """A CRLF `project.godot` comes back LF-only, and no CRLF survives anywhere in it.

    `read_text` reads with universal newlines, so the CRLF is already gone before
    `isolate_user_dir` edits anything, and `newline=""` on the write puts back exactly what it
    holds. That is the behaviour, not an accident, and the comment beside that write used to claim
    the opposite (that the file's own endings survived), so this pins which one is true. What
    matters either way is that a Windows run cannot produce a copy whose every line changed:
    without `newline=""`, `write_text` would turn each line feed into CRLF.

    Which half of that a run checks depends on the platform, so a green run here is not the same
    claim everywhere. The read side holds anywhere: make the read verbatim and the fixture's CRLF
    survives, which fails this test on any platform. The write side only bites where `write_text`
    translates, so deleting `newline=""` fails this on Windows and passes on Linux and macOS,
    where the translation is already a line feed. `Verify (windows-2025)` in CI is what keeps the
    write side honest; a Linux-only run cannot prove it.
    """
    crlf = _PLAIN.replace("\n", "\r\n")
    settings = _settings(tmp_path, crlf)
    assert settings.read_bytes().count(b"\r\n") == _PLAIN.count("\n")  # the fixture really is CRLF

    isolate_user_dir(str(settings.parent), "run-w0")

    assert b"\r" not in settings.read_bytes()
    text = _read(settings)
    assert "config/use_custom_user_dir=true" in text
    assert 'config/name="demo"' in text  # reading CRLF did not mangle what was already there


def test_two_tokens_never_land_in_the_same_user_dir() -> None:
    assert worker_user_dir_name("run-w0") != worker_user_dir_name("run-w1")
    # Nested under one parent, so a run that is killed before it can clean up leaves its
    # directories somewhere obvious instead of beside the user's own projects.
    assert (
        Path(worker_user_dir_name("run-w0")).parent == Path(worker_user_dir_name("run-w1")).parent
    )


def test_the_user_dir_name_nests_the_token_under_the_directory_cleanup_watches() -> None:
    # The value written into project.godot and the path `release_user_dir` deletes have to agree,
    # or a run isolates one directory and cleans up another. One shape, two readers: the token
    # directly inside the root, and nothing else in between.
    assert Path(worker_user_dir_name("run-w0")).parts == (worker_user_dirs_root().name, "run-w0")


def test_the_leftovers_of_an_interrupted_run_are_named_after_the_tool() -> None:
    # A run killed before it can release leaves this directory behind, in the same place the user's
    # own Godot projects keep their data. Whoever finds it has to be able to tell what put it there
    # and that deleting it is safe, so the name is part of the contract, not an implementation
    # detail.
    assert worker_user_dirs_root().name == "gdmutant"


def test_a_project_that_already_set_these_keys_is_overruled(tmp_path: Path) -> None:
    # The dangerous shape: a project that explicitly turns the custom user directory OFF, or names
    # one of its own. Adding the keys only when they are absent would leave every worker of such a
    # project pointed at one shared directory -- isolated in appearance only.
    settings = _settings(
        tmp_path,
        'config_version=5\n\n[application]\n\nconfig/name="demo"\n'
        "config/use_custom_user_dir=false\n"
        'config/custom_user_dir_name="theirs"\n',
    )
    isolate_user_dir(str(settings.parent), "run-w0")
    text = _read(settings)
    assert "config/use_custom_user_dir=false" not in text
    assert '"theirs"' not in text
    assert f'config/custom_user_dir_name="{worker_user_dir_name("run-w0")}"' in text


_THEIRS = 'config/use_custom_user_dir=true\nconfig/custom_user_dir_name="theirs"\n'


def test_a_feature_tag_override_of_these_keys_is_overruled(tmp_path: Path) -> None:
    # Godot prefers `key.windows` to `key` on Windows, so one left alone sends every worker there.
    settings = _settings(
        tmp_path,
        _PLAIN
        + "config/use_custom_user_dir.windows=false\n"
        + 'config/custom_user_dir_name.windows="theirs"\n'
        + 'config/custom_user_dir_name.linuxbsd = "theirs"\n',
    )
    isolate_user_dir(str(settings.parent), "run-w0")
    section = _section(_read(settings), "application")
    ours = worker_user_dir_name("run-w0")
    assert "config/use_custom_user_dir.windows=true" in section
    assert f'config/custom_user_dir_name.windows="{ours}"' in section
    assert f'config/custom_user_dir_name.linuxbsd="{ours}"' in section
    assert f'config/custom_user_dir_name="{ours}"' in section
    assert "theirs" not in section


def test_an_override_file_that_names_a_user_dir_is_overruled(tmp_path: Path) -> None:
    # Godot reads override.cfg after project.godot, and the last value wins.
    settings = _settings(tmp_path)
    override = settings.with_name("override.cfg")
    override.write_text("[application]\n\n" + _THEIRS, encoding="utf-8")
    isolate_user_dir(str(settings.parent), "run-w0")
    text = _read(override)
    assert f'config/custom_user_dir_name="{worker_user_dir_name("run-w0")}"' in text
    assert "theirs" not in text
    assert "config/name=" not in text, "it would rename the project"
    assert "file_logging/enable_file_logging=false" in text


def test_an_override_file_that_clears_the_project_name_gets_one(tmp_path: Path) -> None:
    # Godot ignores both user-dir settings for a project without a name.
    settings = _settings(tmp_path)
    override = settings.with_name("override.cfg")
    override.write_text('[application]\n\nconfig/name = ""\n', encoding="utf-8")
    isolate_user_dir(str(settings.parent), "run-w0")
    assert 'config/name="run-w0"' in _read(override)


def test_an_override_file_that_is_not_utf_8_keeps_its_bytes(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    override = settings.with_name("override.cfg")
    override.write_bytes(b"; caf\xe9\n[application]\n")
    isolate_user_dir(str(settings.parent), "run-w0")
    assert override.read_bytes().startswith(b"; caf\xe9\n[application]\n")
    assert worker_user_dir_name("run-w0").encode() in override.read_bytes()


@pytest.mark.parametrize("named_in", ["project.godot", "override.cfg"])
@pytest.mark.parametrize("key", ["", ".windows"])
@pytest.mark.parametrize(
    "value", ['"res://ci/test.cfg"', '"ci/test.cfg"', ' "ci/test.cfg" ; "mine"', '&"ci/test.cfg"']
)
def test_a_settings_file_the_project_names_is_overruled(
    tmp_path: Path, named_in: str, key: str, value: str
) -> None:
    # Godot loads the file this key names after every other one.
    settings = _settings(tmp_path)
    line = f"config/project_settings_override{key}={value}\n"
    settings.with_name("override.cfg").write_text("[application]\n", encoding="utf-8")
    with settings.with_name(named_in).open("a", encoding="utf-8") as file:
        file.write(f"\n[application]\n{line}")
    named = settings.with_name("ci") / "test.cfg"
    named.parent.mkdir()
    named.write_text("[application]\n\n" + _THEIRS, encoding="utf-8")
    isolate_user_dir(str(settings.parent), "run-w0")
    assert f'config/custom_user_dir_name="{worker_user_dir_name("run-w0")}"' in _read(named)
    assert "theirs" not in _read(named)
    assert line in _read(settings.with_name(named_in)), "the project still loads its own file"


def test_a_named_settings_file_outside_the_copy_is_neither_edited_nor_loaded(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "mine.cfg"
    outside.write_text("[application]\n\n" + _THEIRS, encoding="utf-8")
    key = "config/project_settings_override"
    settings = _settings(
        tmp_path, _PLAIN + f'{key}="{outside.as_posix()}"\n{key}.windows="res://../mine.cfg"\n'
    )
    isolate_user_dir(str(settings.parent), "run-w0")
    assert outside.read_text(encoding="utf-8") == "[application]\n\n" + _THEIRS
    assert f'{key}=""\n{key}.windows=""\n' in _read(settings)


def test_a_named_settings_file_that_is_missing_does_not_stop_the_run(tmp_path: Path) -> None:
    # Godot goes on without it, and so must the run.
    key = "config/project_settings_override"
    settings = _settings(tmp_path, f'{_PLAIN}{key}="res://gone.cfg"\n')
    isolate_user_dir(str(settings.parent), "run-w0")
    assert f'{key}=""\n' in _read(settings)
    assert not settings.with_name("gone.cfg").exists()


def test_a_named_settings_file_behind_a_looping_link_is_not_loaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Resolving a link that points to itself fails, which must not end the run.
    key = "config/project_settings_override"
    settings = _settings(tmp_path, f'{_PLAIN}{key}="res://loop/x.cfg"\n')
    monkeypatch.setattr(project_settings, "resolve_or_none", lambda path: None)
    isolate_user_dir(str(settings.parent), "run-w0")
    assert f'{key}=""\n' in _read(settings)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('application/{key}="theirs"\n', 'application/{key}="ours"\n'),
        ('[application/config]\n{tail}="theirs"\n', '[application/config]\n{tail}="ours"\n'),
        ('[application]\n"{key}" = "theirs"\n', '[application]\n"{key}"="ours"\n'),
        ('[ application ] ; mine\n{key}="theirs"\n', '[ application ] ; mine\n{key}="ours"\n'),
        ("x=1\n[ application ] ; mine\n", 'x=1\n[ application ] ; mine\n{key}="ours"\n'),
        *(
            (
                f'[application]\nx={opens}\n["a"]\n{closes}\n' + '{key}="theirs"\n',
                f'[application]\nx={opens}\n["a"]\n{closes}\n' + '{key}="ours"\n',
            )
            for opens, closes in (("[", "]"), ("Array(", ")"), ("{{", "}}"))
        ),
    ],
    ids=[
        *("no-section", "longer-section", "quoted-key", "header-comment", "absent"),
        *("array", "call", "dictionary"),
    ],
)
def test_every_spelling_godot_takes_for_a_setting_is_replaced(before: str, after: str) -> None:
    names = {"key": "config/custom_user_dir_name", "tail": "custom_user_dir_name"}
    settings = with_setting(before.format(**names), "application", names["key"], '"ours"')
    assert settings == after.format(**names)


@pytest.mark.parametrize(
    "above",
    [
        "x=[\n[\n1\n],\n[2]\n]\n",
        'x=[\n[\n1\n],\n["a"]\n]\n',
        *(f'smile:{bracket}=[\n["a"]\n]\n' for bracket in "[({)}"),
        'x=1)\ny=[\n["a"]\n]\n',
    ],
)
def test_only_the_brackets_of_a_value_decide_where_it_ends(above: str) -> None:
    # Godot writes a bracket in a key without quotes, and an array inside an array over many lines.
    before = f'smile:(=1\n[application]\n{above}config/name="theirs"\n'
    after = with_setting(before, "application", "config/name", '"ours"')
    assert after == before.replace("theirs", "ours")


def test_an_unusual_spelling_does_not_reach_a_shared_folder(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    override = settings.with_name("override.cfg")
    override.write_text(
        'application/config/custom_user_dir_name.linuxbsd="theirs"\n'
        '[application/config]\nproject_settings_override="res://ci\\\\l.cfg"\nname.web=""\n',
        encoding="utf-8",
    )
    named = settings.with_name("ci") / "l.cfg"
    named.parent.mkdir()
    named.write_text("[application]\n" + _THEIRS, encoding="utf-8")
    isolate_user_dir(str(settings.parent), "run-w0")
    assert "theirs" not in _read(override) + _read(named)
    assert 'name.web="run-w0"' in _read(override)
    assert '"res://ci\\\\l.cfg"' in _read(override)


def test_a_section_written_twice_is_set_in_both_places() -> None:
    # Godot uses the last value, so the second one alone would undo the setting.
    before = "[a]\n\nx=1\n\n[b]\n\nx=1\n\n[a]\n\nx=1\n"
    assert with_setting(before, "a", "x", "2") == "[a]\n\nx=2\n\n[b]\n\nx=1\n\n[a]\n\nx=2\n"
    assert with_setting("[a]\n[b]\n[a]\n", "a", "x", "2") == "[a]\nx=2\n[b]\n[a]\n"


def test_a_copy_without_an_override_file_does_not_gain_one(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    isolate_user_dir(str(settings.parent), "run-w0")
    assert not settings.with_name("override.cfg").exists()


@pytest.mark.parametrize(
    "description",
    [
        '"One\n[Alpha] Expect bugs."',
        '"One\n[application]\nTwo"',
        '"Say \\"hi\\"\n[Alpha]"',
        '"One\nconfig/custom_user_dir_name=text"',
    ],
    ids=["bracket", "this-header", "escaped-quote", "looks-like-the-key"],
)
@pytest.mark.parametrize("first", ["", "\n"], ids=["at-the-top", "after-a-blank-line"])
def test_text_in_a_long_description_is_not_read_as_settings(first: str, description: str) -> None:
    # Taking such a line for a header ended the section early, so the key was added a second time
    # above the project's own, and Godot uses the last one.
    top = f'{first}; a "comment\n[application]\n\nconfig/description={description}\n'
    before = f'{top}config/custom_user_dir_name="theirs"\n\n[debug]\n\nx=1\n'
    after = with_setting(before, "application", "config/custom_user_dir_name", '"ours"')
    assert after == before.replace('"theirs"', '"ours"')


def test_a_header_inside_an_earlier_string_is_not_the_section() -> None:
    before = '[a]\n\ntext="One\n[debug]\nTwo"\n\n[debug]\n\nx=1\n'
    assert with_setting(before, "debug", "x", "2") == before.replace("x=1", "x=2")


@pytest.mark.parametrize(
    "unnamed",
    [
        "config_version=5\n",
        "config_version=5\n\n[application]\n\nconfig/features=PackedStringArray()\n",
        'config_version=5\n\n[application]\n\nconfig/name=""\n',
        "config_version=5\n\n[application]\n\nconfig/name_localized={}\n",
    ],
    ids=["no-section", "no-name", "empty-name", "only-a-localized-name"],
)
def test_a_project_with_no_usable_name_is_given_one(tmp_path: Path, unnamed: str) -> None:
    # Godot reads the project's name FIRST and ignores both custom-user-dir settings when it is
    # empty, falling back to one "[unnamed project]" directory that every nameless project on the
    # machine shares (verified against Godot 4.7). So a nameless project cannot be isolated by the
    # custom-user-dir keys alone, and the fix for the defect would be a no-op on exactly the
    # projects that look least likely to notice.
    settings = _settings(tmp_path, unnamed)
    isolate_user_dir(str(settings.parent), "run-w0")
    # In [application], where Godot reads it: the same line in any other section names nothing.
    assert 'config/name="run-w0"' in _section(_read(settings), "application")


def test_a_project_that_already_has_a_name_keeps_it(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    isolate_user_dir(str(settings.parent), "run-w0")
    text = _read(settings)
    assert 'config/name="demo"' in text
    assert 'config/name="run-w0"' not in text


def test_a_directory_that_is_not_a_godot_project_is_left_alone(tmp_path: Path) -> None:
    # Reachable with the framework-neutral command runner (ADR-0005) pointed at something that is
    # not a Godot project. There is no project.godot, so there is no user:// to share and nothing
    # here could run a Godot suite anyway: a no-op, not a silent failure.
    copy = tmp_path / "copy"
    copy.mkdir()
    isolate_user_dir(str(copy), "run-w0")
    assert list(copy.iterdir()) == []


def test_releasing_a_copy_removes_the_user_dir_it_was_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(project_settings, "godot_data_path", lambda: tmp_path)
    mine = worker_user_dirs_root() / "run-w0"
    theirs = worker_user_dirs_root() / "run-w1"
    for directory in (mine, theirs):
        (directory / "logs").mkdir(parents=True)
        (directory / "logs" / "godot.log").write_text("x", encoding="utf-8")
    release_user_dir("run-w0")
    assert not mine.exists()
    assert theirs.exists(), "releasing one worker's directory must not touch another's"


def test_releasing_a_copy_that_left_nothing_behind_is_quiet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Cleanup runs when the mutants are already scored, so nothing it finds (or fails to find) may
    # turn a finished run into a failed one.
    monkeypatch.setattr(project_settings, "godot_data_path", lambda: tmp_path / "never-created")
    release_user_dir("run-w0")
    assert capsys.readouterr().err == ""


def test_a_user_dir_that_cannot_be_deleted_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(project_settings, "godot_data_path", lambda: tmp_path)
    mine = worker_user_dirs_root() / "run-w0"
    (mine / "logs").mkdir(parents=True)
    (mine / "logs" / HELD).write_text("open", encoding="utf-8")
    hold_files(monkeypatch)
    release_user_dir("run-w0")
    assert left_behind(capsys.readouterr().err) == [mine]


def test_the_data_path_on_windows_is_the_roaming_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A stand-in directory rather than a written-out user profile: this repository refuses an
    # absolute home path in a tracked file, and the mapping under test only joins what it is given.
    roaming = tmp_path / "roaming"
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(roaming))
    assert godot_data_path() == roaming


def test_the_data_path_on_windows_without_a_profile_falls_back_like_godot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Godot's own fallback when APPDATA is unset is the current directory, and matching it is the
    # point: this path exists to find the directory Godot created, not to pick a better one.
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("APPDATA", raising=False)
    assert godot_data_path() == Path(".")


def test_the_data_path_on_macos_is_application_support(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "somebodys-home"
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    assert godot_data_path() == home / "Library" / "Application Support"


def test_the_data_path_on_linux_follows_an_absolute_xdg_data_home(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A POSIX-absolute literal, not tmp_path: Godot takes XDG_DATA_HOME only when it begins with
    # "/", and on a Windows machine tmp_path begins with a drive letter, so the case under test
    # would never be the case running.
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", "/srv/elsewhere/share")
    assert godot_data_path() == Path("/srv/elsewhere/share")


def test_the_data_path_on_linux_without_xdg_data_home_is_local_share(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The usual case on a desktop: the variable is not set at all, which the empty value in the
    # next test does not reach. conftest.py sets it for every test, so this is the one place the
    # unset case is reached.
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert godot_data_path() == tmp_path / ".local" / "share"


@pytest.mark.parametrize("xdg", ["", "relative/share"], ids=["empty", "relative"])
def test_the_data_path_on_linux_ignores_an_xdg_data_home_godot_would_ignore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, xdg: str
) -> None:
    # Godot uses XDG_DATA_HOME only when it is an absolute path and warns otherwise, so a relative
    # one has to fall back here too or the cleanup looks for the directory in the wrong place.
    home = tmp_path / "somebodys-home"
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", xdg)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    assert godot_data_path() == home / ".local" / "share"


def test_a_setting_is_replaced_where_it_stands(tmp_path: Path) -> None:
    # `with_setting` is shared by the coverage marker run and the user-dir isolation, so its
    # behaviour is pinned here rather than through either caller.
    before = '[application]\nconfig/name="demo"\nconfig/features=PackedStringArray()\n'
    after = with_setting(before, "application", "config/name", '"other"')
    assert after == '[application]\nconfig/name="other"\nconfig/features=PackedStringArray()\n'


def test_a_missing_section_is_added_at_the_end() -> None:
    assert with_setting("config_version=5\n", "application", "config/name", '"demo"') == (
        'config_version=5\n\n[application]\n\nconfig/name="demo"\n'
    )


def test_a_setting_whose_value_contains_an_equals_sign_is_replaced_not_duplicated() -> None:
    # A value can hold "=" (a path with a query, a quoted string). The key is what precedes the
    # FIRST "=", so such a line is still found and replaced; judging it by the text before the last
    # "=" would miss it and insert a second copy of the key above the old one.
    before = '[application]\nconfig/name="a=b=c"\nrun/main_scene="res://x.tscn"\n'
    after = with_setting(before, "application", "config/name", '"other"')
    assert after == '[application]\nconfig/name="other"\nrun/main_scene="res://x.tscn"\n'


@pytest.mark.usefixtures("windows_file_defaults")
def test_a_non_ascii_project_name_survives_isolation_on_a_non_utf8_machine(
    tmp_path: Path,
) -> None:
    # Godot writes project.godot as UTF-8. On a machine whose default code page is not UTF-8
    # (Windows), reading or writing it with the default would garble a name such as this one, or
    # fail on it, and the worker's copy would no longer be the user's project.
    name = "Caf\N{LATIN SMALL LETTER E WITH ACUTE} \N{GREEK CAPITAL LETTER OMEGA}"
    text = f'config_version=5\n\n[application]\n\nconfig/name="{name}"\n'
    settings = tmp_path / "copy" / "project.godot"
    settings.parent.mkdir()
    settings.write_bytes(text.encode("utf-8"))

    isolate_user_dir(str(settings.parent), "run-w0")

    written = settings.read_bytes()
    assert f'config/name="{name}"'.encode() in written
    assert b"config/use_custom_user_dir=true" in written


@pytest.mark.usefixtures("windows_file_defaults")
def test_an_isolated_copy_has_no_crlf_even_where_the_platform_writes_them(tmp_path: Path) -> None:
    # The write side of the line-ending rule, checked on every platform: left to its default, a
    # text write turns each line feed into CRLF on Windows, and the copy would differ from the
    # user's file on every line instead of the lines isolation changed.
    settings = _settings(tmp_path)
    isolate_user_dir(str(settings.parent), "run-w0")
    assert b"\r" not in settings.read_bytes()


# Mutants of `project_settings.py` that no input can tell from the real code (GM-85). Each premise
# is checked below, so the claim does not rest on this comment alone.
#
# * `_write_isolation`: the read and write encoding "utf-8" -> "UTF-8". Python looks an encoding
#   up by a normalised name, so the two name one codec and every byte read or written is the same.
# * `with_setting`: `split("=", 1)` -> `split("=", )` (no limit) or `split("=", 2)`. Only element
#   [0], the text before the first "=", is used. A split limit changes how many pieces follow it,
#   never what comes before it.
# * `godot_data_path`: the XDG default "" -> "XXXX". The value is used only when it starts with
#   "/", and neither default does, so an unset variable falls back to ~/.local/share either way.
def test_the_premises_behind_the_recorded_equivalent_mutants_hold() -> None:
    assert codecs.lookup("UTF-8") is codecs.lookup("utf-8")
    for line in ("a", "a=", "a=b", "a=b=c", "=b=c", "a==b=c"):
        assert line.split("=", 1)[0] == line.split("=")[0] == line.split("=", 2)[0]
    assert not "".startswith("/")
    assert not "XXXX".startswith("/")
