"""Standalone CLI: ``gdmutant run <file.gd>`` mutates a GDScript file and reports survivors.

No AI required — a normal command-line tool (the #1 design goal). `run_mutation` is the testable
core (inject any `Runner`); `main` wires the real `GdUnit4Runner`.
"""

from __future__ import annotations

import argparse
import contextlib
import fnmatch
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from importlib import resources
from pathlib import Path

from gdmutant import __version__
from gdmutant.adapters.gdscript import (
    ADAPTER,
    ADAPTER_WITH_GODOT_FILE_LOGGING,
    generate_mutants,
    inert_ignore_comments,
    is_valid_gdscript,
    unknown_ignore_operators,
)
from gdmutant.adapters.gdscript.marker_run import GDScriptMarker
from gdmutant.adapters.gdscript.runner import (
    DEFAULT_TIMEOUT,
    GdUnit4Runner,
    GutRunner,
)
from gdmutant.engine.adapter import Adapter
from gdmutant.engine.coverage import SELF_CHECK_SAMPLE, CoverageAnalysis, Marker
from gdmutant.engine.journal import Journal, JournalRefused, source_key
from gdmutant.engine.loop import (
    BaselineFailed,
    MutationRun,
    ProgressStyle,
    RedBaseline,
    SourceOutsideProject,
    SourceWriteFailed,
    _project_relative,
    measure,
    run,
    run_paths,
)
from gdmutant.engine.merge import MergeRefused, merge, shard_config, summary
from gdmutant.engine.mutants import Mutant
from gdmutant.engine.operators import CATALOG, Operator
from gdmutant.engine.paths import resolved
from gdmutant.engine.report import (
    STEP_SUMMARY_SURVIVORS_PER_CHANGED_FILE,
    all_survived_warning,
    console_summary,
    html_report,
    job_summary_markdown,
    stryker_report,
    stryker_report_multi,
)
from gdmutant.engine.runner import (
    CAPTURE_ENCODING,
    CAPTURE_ERRORS,
    CommandRunner,
    Runner,
    RunWarning,
)
from gdmutant.engine.saved_baseline import SavedBaseline, SavedBaselineRefused
from gdmutant.engine.saved_baseline import load as load_saved_baseline
from gdmutant.engine.saved_baseline import save as write_saved_baseline
from gdmutant.engine.shard import USAGE as SHARD_USAGE
from gdmutant.engine.shard import Shard, parse_shard, positions, select
from gdmutant.engine.stopping import stop_like_ctrl_c

#: Where the Godot editor's own binary lives inside the macOS app bundle — the path a macOS user
#: needs, whichever flag they end up putting it in.
_MACOS_GODOT_BINARY = "/Applications/Godot.app/Contents/MacOS/Godot"
_MISSING_GODOT_MACOS_HINT = (
    "  On macOS, Godot ships as an app bundle and is never on PATH. Pass the binary directly:\n"
    f"    --godot {_MACOS_GODOT_BINARY}"
)
#: Windows users meet the same wall another way: the .exe is named after its version.
_MISSING_GODOT_WINDOWS_HINT = (
    "  On Windows, the Godot .exe is named after its version, so `godot` doesn't find it.\n"
    "  Unzip the download and pass the .exe directly, with forward slashes, for example:\n"
    "    --godot C:/Godot/Godot_v4.7.2-stable_win64.exe"
)
#: The same fact for ``--runner command``, where the binary goes inside ``--command`` and naming
#: ``--godot`` here would repeat the very mistake the hint above it is correcting.
_MISSING_GODOT_MACOS_COMMAND_HINT = (
    "  On macOS, Godot ships as an app bundle and is never on PATH. Its binary is at:\n"
    f"    {_MACOS_GODOT_BINARY}"
)


#: Env vars whose value is exactly ``"true"`` when a job is running under CI. The pair (and the
#: exact-string test rather than mere presence) is one PHP tester's, which is the closest thing this
#: corner has to a convention.
_CI_ENV_VARS = ("CI", "CONTINUOUS_INTEGRATION")


def _under_ci() -> bool:
    return any(os.environ.get(name) == "true" for name in _CI_ENV_VARS)


def _resolve_progress_style(choice: str) -> ProgressStyle:
    """The heartbeat cadence for ``--progress`` `choice`.

    ``auto`` asks two questions, and either one turning up false means nobody is watching a
    terminal: is stderr a TTY, and are we in CI? A redirected log or a CI job gets the quieter
    cadence, so a long run does not bury the build log in heartbeats. ``plain`` and ``none`` are
    the explicit overrides, for a caller that knows better than the detection does.

    Nothing here draws a progress bar or rewrites a line — every surface gdmutant prints is
    append-only, so a non-TTY needs no separate rendering path, only a different rhythm.
    """
    if choice == "none":
        return ProgressStyle.NONE
    if choice == "plain":
        return ProgressStyle.PLAIN
    stderr_is_tty = getattr(sys.stderr, "isatty", None)
    if _under_ci() or stderr_is_tty is None or not stderr_is_tty():
        return ProgressStyle.PLAIN
    return ProgressStyle.RICH


def _progress_emitter(style: ProgressStyle) -> Callable[[str], None] | None:
    """Where the engine's progress lines go for `style` — stderr, or nowhere at all under ``none``.

    stderr, never stdout: a real run boots Godot per mutant, so with nothing printed the tool looks
    hung, and keeping those lines off stdout is what lets ``--json -`` stream a report a parser can
    read.

    ``none`` gets no emitter, which is the only way the flag can mean what its name says.
    `ProgressStyle` governs the periodic **heartbeat** alone: the plan line, the per-mutant
    "running" and verdict lines, and the closing wall-clock are handed to the emitter whatever the
    style is. So ``--progress none`` used to still print two lines per mutant — 36 lines for an
    18-mutant file, which is most of the volume somebody asking for no progress wants gone.
    Withholding the emitter silences the whole channel instead of a tenth of it. The console
    summary, the survivor blocks and the report are untouched: those are the run's result, not
    progress about it.

    That silence is total, and deliberately so. It includes the engine's two baseline notices —
    "preparing the project ..." and "running the unmutated (baseline) suite ..." — which are
    elsewhere justified as the signal that stops a first run on a fresh checkout from looking hung.
    Keeping a carve-out for them would rebuild the exact ambiguity this fixes: an engine style whose
    name said "none" while two lines per mutant still arrived. A flag whose contract a script can
    state in one sentence is worth more than two rescued lines, and the caller who wants the
    anti-hang signal has ``auto`` (the default) and ``plain`` — nobody reaches for ``none`` while
    watching a terminal.
    """
    if style is ProgressStyle.NONE:
        return None
    return lambda line: print(line, file=sys.stderr)


def _load_gdscript(source_path: str) -> str | None:
    """Read and validate a `.gd` source. Prints an error and returns None (the caller exits 2) if it
    can't be read or doesn't parse — never leaks an OSError or a lark traceback."""
    try:
        # Godot skips a byte-order mark at the start of a script, so `utf-8-sig` does here too.
        source = Path(source_path).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as error:
        # UnicodeDecodeError is a ValueError, not an OSError — catch it so a non-UTF-8 .gd file
        # exits gracefully instead of crashing.
        print(f"error: cannot read {source_path}: {error}", file=sys.stderr)
        return None
    if not is_valid_gdscript(source):
        print(f"error: {source_path} is not valid GDScript", file=sys.stderr)
        return None
    return source


#: Location vars git exports into a hook's environment (e.g. pre-push/pre-commit). If gdmutant is
#: invoked from such a hook (or any process git already set these for), inheriting them makes every
#: git call below operate on the *hook's* repo/worktree/index instead of the target file's own
#: repo — silently pointing --since / --require-clean at the wrong tree. Mirrors
#: tests/conftest.py's `_GIT_ENV_LEAKS` (kept separate: production code must not import from tests).
#: GIT_DIFF_OPTS is not a location: git lets it win over ``--unified=0`` on the command line, so
#: --since would count the unchanged lines around each change.
_GIT_ENV_LEAKS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
    "GIT_DIFF_OPTS",
)


def _clean_git_env() -> dict[str, str]:
    """A copy of the current environment with `_GIT_ENV_LEAKS` removed, for every git subprocess
    gdmutant runs — so an inherited GIT_DIR/etc. (e.g. from a hook) can never redirect a git call
    away from the file/ref the user actually asked about."""
    return {key: value for key, value in os.environ.items() if key not in _GIT_ENV_LEAKS}


@dataclass(frozen=True)
class _GitBackup:
    """Whether git is holding a copy of a source file that a killed run could be recovered from.

    gdmutant edits the file in place. `backed_up` is the one question that matters before it does:
    ``True`` when git has a committed copy matching what is on disk, ``False`` when it positively
    does not, and ``None`` when git could not answer at all. Those last two are genuinely different
    — "there is no safety net" versus "nobody knows whether there is one" — and collapsing them is
    what let `--require-clean` pass on a file it had never checked.
    """

    backed_up: bool | None
    #: Why there is no usable copy, in words for the user. Empty when `backed_up` is True.
    reason: str = ""
    #: What the user can actually do about it. Advice has to match the reason: telling someone to
    #: commit a file that `.gitignore` excludes sends them to do something git will refuse.
    advice: str = ""


def _judged_path(source_path: str) -> str:
    """How a message names the source file, given that `_git_backup` asks git about the resolved
    one.

    `_git_backup` follows symlinks before it asks, because the bytes gdmutant rewrites are the
    target's. Every message it produces therefore describes a check that ran somewhere else, and
    naming only the link makes that check unreadable: a link into a directory with no repository
    above it reports "not a git repository" against a path that sits inside a perfectly good one,
    which sends the reader hunting for something they already have. So the resolved file gets named
    too, and only when it is genuinely a different file.

    The comparison is `os.path.realpath` against `os.path.abspath`, both put through
    `os.path.normcase`. `Path.absolute()` cannot stand in for `abspath` here, because it only
    prefixes the working directory and never follows a link, so it differs from the resolved path
    for every file reached through a symlinked *directory* and the note would land on runs holding
    no symlink at all. `normcase` covers the mirror trap on Windows: `realpath` returns a name the
    way the filesystem spells it, so ``c:\\project\\player.gd`` comes back as
    ``C:\\Project\\player.gd`` and a raw string comparison reads a difference in case as a
    difference in file. It is a no-op on every other platform.
    """
    resolved = os.path.realpath(source_path)
    # Separators are POSIX-normalized, and nothing else is: case and relative-or-absolute stay as
    # given. A directory run passes paths gdmutant found, not paths anyone typed, and printed raw a
    # Windows run named one file `sub\\a.gd` in this warning and `sub/a.gd` on every other line.
    shown = Path(source_path).as_posix()
    if os.path.normcase(resolved) == os.path.normcase(os.path.abspath(source_path)):
        return shown
    return f"{shown} (resolved to {Path(resolved).as_posix()})"


def _git_failure_reason(judged_path: str, stderr: str) -> str:
    """Why git refused to answer for `judged_path`, in git's own words where it gave any.

    Everything non-zero used to collapse into "not inside a git working tree". That is the common
    case but far from the only one: dubious ownership, a corrupted repository, an unreadable
    ``.git`` all land here too, and each prints a specific diagnosis — often with the exact command
    that fixes it. Discarding that sends the user to look for a missing repository they have.

    `judged_path` comes from `_judged_path`, so a symlink's message names the file git was actually
    asked about rather than the link that stands in front of it.
    """
    detail = [line.strip() for line in stderr.strip().splitlines() if line.strip()]
    if not detail:
        return f"git could not check {judged_path}, and said nothing about why"
    return f"git could not check {judged_path}: " + " ".join(detail)


def _git_backup(source_path: str) -> _GitBackup:
    """Ask git whether it holds a recoverable copy of `source_path`.

    Two things make the answer honest.

    ``--ignored=matching``: plain ``git status --porcelain`` says nothing at all about an
    **ignored** file, so a `.gd` matched by `.gitignore` came back indistinguishable from a
    committed, unmodified one — while being the case where git has *never* held a copy and a killed
    run could recover nothing. Asking for ignored paths turns that silence into an explicit ``!!``.

    Resolving symlinks: git stores a symlink as the *link string*, not as the content it points at,
    so a committed, unmodified link reads as safely backed up while the bytes gdmutant actually
    rewrites are the target's — which may sit outside the repository, or in no repository at all.
    Asking about the resolved file is what makes the answer describe the thing being mutated. Every
    message below therefore names its file through `_judged_path`, so the answer and the file it is
    about stay the same file.
    """
    path = Path(os.path.realpath(source_path))
    try:
        # No check=: git exits non-zero outside a repo (the default check=False), and we read the
        # returncode ourselves below. The `--` guards a filename that starts with "-".
        completed = subprocess.run(
            ["git", "status", "--porcelain", "--ignored=matching", "--", path.name],
            cwd=path.parent,
            capture_output=True,
            encoding=CAPTURE_ENCODING,
            errors=CAPTURE_ERRORS,
            env=_clean_git_env(),
        )
    except OSError:
        return _GitBackup(None, "git could not be run here, and may not be installed")
    judged = _judged_path(source_path)
    if completed.returncode != 0:
        return _GitBackup(None, _git_failure_reason(judged, completed.stderr))
    # `--porcelain` prints one line per path and nothing at all when there is nothing to report.
    # Comparing to "" (not bool()) is also the stricter check: only a decoded, genuinely empty
    # stream reads as "git has a clean copy of this file". Neither raw bytes nor the None that a
    # failed decode leaves behind (`engine.runner.CAPTURE_ENCODING`) can equal the str "", so a
    # stream that never arrived cannot be mistaken here for one that came back empty.
    if completed.stdout == "":
        return _GitBackup(True)
    if completed.stdout.startswith("!!"):
        return _GitBackup(
            False,
            f"{judged} is ignored by git, so git holds no copy of it",
            "Take it out of .gitignore, or copy it somewhere safe first.",
        )
    return _GitBackup(
        False, f"{judged} has uncommitted changes", "Commit or stash first to be safe."
    )


def _unbacked_source_problem(source_path: str, *, require_clean: bool) -> str | None:
    """The message to print before mutating `source_path`, or None when git has it safely.

    The two modes differ on purpose, and only in what they do about *not knowing*:

    * By default a positively unsafe file warns and the run continues, and a file git could not
      judge says nothing — gdmutant has to work outside git at all, so it cannot nag every run.
      A gitignored file is newly among the warned: it is one gdmutant can positively tell has no
      copy anywhere, which is exactly what the warning is for.
    * ``--require-clean`` is someone asking for a guarantee, so anything short of a confirmed
      copy is refused. Passing because git was missing or the file was not in a repo would hand
      back exactly the assurance the flag exists to provide, without ever having checked.

    The default-mode warning does not say "Continuing ..." — it used to, but that promises a
    forward step this function has no way to back: it fires before the baseline suite has even
    run, so the very next thing printed can be an unrelated baseline failure, making "Continuing"
    read as a broken promise instead of a fact. The warning states the risk and the advice; whether
    the run actually goes anywhere is for what happens next to say, not this message.
    """
    backup = _git_backup(source_path)
    if backup.backed_up is True:
        return None
    advice = backup.advice or "Commit or stash first to be safe."
    if require_clean:
        return (
            f"error: --require-clean was given, but {backup.reason}.\n"
            "  gdmutant edits the file where it lies, so it will not start without a copy it "
            "could put back.\n"
            f"  {advice} Or re-run with --no-require-clean to accept the risk."
        )
    if backup.backed_up is None:
        return None  # cannot tell, and nobody asked for a guarantee — stay quiet
    return (
        f"warning: {backup.reason}: gdmutant mutates it in place (restoring it when done), so a "
        f"hard kill could leave it modified. {advice}"
    )


def _missing_executable(error: BaselineFailed) -> str | None:
    """The executable name if `error` was caused by a not-found test runner binary, else None.

    The baseline runner raising `FileNotFoundError` (e.g. no ``godot`` on PATH) is a *setup*
    error, not a red suite — the loop wraps it as `BaselineFailed` but preserves the original via
    ``__cause__``. Reading the missing name here lets the CLI print an actionable hint instead of a
    raw errno, and exit 2 (bad setup) rather than 1 (baseline failed)."""
    cause = error.__cause__
    if isinstance(cause, FileNotFoundError):
        return cause.filename or "the test runner"
    return None


def _command_argv(runner: Runner) -> Sequence[str] | None:
    """The ``--command`` argv when `runner` is the exit-code `CommandRunner`, else ``None``.

    The one thing an error message needs to know to give advice that works: the JUnit runners take
    their executable from ``--godot``, and the exit-code runner takes it from the ``--command``
    string. Reading it off the runner object keeps the two callers from threading a mode string
    through every layer."""
    return runner.command if isinstance(runner, CommandRunner) else None


def _missing_executable_hint(filename: str, command: Sequence[str] | None = None) -> str:
    """A friendly, actionable message for a not-found test-runner executable named `filename`.

    `command` is the ``--command`` argv when the run used ``--runner command``, and ``None`` for
    the JUnit runners — it picks the advice, because **the two modes take their executable from
    different places**. Telling a ``--runner command`` user to "pass its full path with --godot"
    sends them to a flag that mode never reads: they set it, get the byte-identical error, and have
    to find the caveat in the README to get unstuck. So under ``--runner command`` the message says
    where the executable actually comes from, that ``--godot`` has no effect there, and shows their
    own command back with the path slot marked.

    Either way, a Godot-looking binary on macOS also gets the app-bundle path (the single most
    common first-run failure — most Godot users are on macOS, where Godot is never on PATH), phrased
    for the flag that mode actually uses. On Windows, a Godot-looking binary gets a hint about the
    versioned .exe name, but only for the JUnit runners, where ``--godot`` applies."""
    lines = [f"error: could not run the test suite: executable {filename!r} not found."]
    if command is None:
        lines.append("  Install it and put it on your PATH, or pass its full path with --godot.")
        if sys.platform == "darwin" and "godot" in filename.lower():
            lines.append(_MISSING_GODOT_MACOS_HINT)
        elif sys.platform == "win32" and "godot" in filename.lower():
            lines.append(_MISSING_GODOT_WINDOWS_HINT)
        return "\n".join(lines)
    # main() rejects an empty --command before a runner is built, so command[0] always exists — and
    # it is the authoritative name of what could not be executed, even if the OS error lost it.
    executable = command[0]
    rest = " ".join(command[1:])
    lines += [
        "  With --runner command the executable comes from the --command string itself. --godot",
        "  is not read in this mode, so setting it changes nothing. Put the full path inside",
        "  --command instead, quoted if it contains spaces:",
        f'    --command "<full path to {executable}>{" " + rest if rest else ""}"',
    ]
    if sys.platform == "darwin" and "godot" in executable.lower():
        lines.append(_MISSING_GODOT_MACOS_COMMAND_HINT)
    return "\n".join(lines)


def _other_program_warning(program: str, pass_it_in: str) -> str | None:
    """A warning when a Windows shell runs another program than gdmutant for the bare `program`.

    A shell takes the first match on PATH, a ``godot.cmd`` included. Starting a process without a
    shell finds only ``godot.exe``, so a run could use another Godot version and never say so.
    Running the ``.cmd`` instead is no fix: cmd.exe rewrites arguments that hold ``&`` or ``%``.

    A name with a dot, like ``godot4.7``, never gets ``.exe`` added, so nothing starts and the "not
    found" error speaks. A file named just ``godot`` is a Unix script. A Windows shell skips it,
    so it isn't looked for."""
    if sys.platform != "win32" or os.path.dirname(program) or os.path.splitext(program)[1]:
        return None
    # cmd.exe looks in the current folder first, as starting a process does. PowerShell doesn't, and
    # which shell the user has can't be told from here.
    folders = [os.curdir, *os.get_exec_path()]
    extensions = (os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD").split(";")
    names = (os.path.join(folder, program + end) for folder in folders for end in extensions if end)
    found = [name for name in names if os.path.isfile(name)]
    here = next((name for name in found if name.lower().endswith(".exe")), None)
    if here is None or found[0] == here:
        return None
    return (
        f"warning: your shell runs {found[0]} for `{program}`, but gdmutant runs {here}.\n"
        f"  To choose, pass the full path of the .exe you want {pass_it_in}."
    )


#: The JUnit adapters' addon locations inside a Godot project (relative to the project dir).
_GDUNIT_ADDON_REL = Path("addons") / "gdUnit4"
_GUT_ADDON_REL = Path("addons") / "gut"


def _project_above(folder: str) -> Path | None:
    """The nearest Godot project that holds `folder`, or None when `folder` is a project itself or
    is in none. A run without ``--project`` starts Godot in the source file's own folder, which is
    often a folder *inside* the project (`_default_project_dir`)."""
    here = resolved(folder)
    if (here / "project.godot").is_file():
        return None
    return next((up for up in here.parents if (up / "project.godot").is_file()), None)


def _addon_hint(
    error: BaselineFailed,
    project_dir: str,
    *,
    framework: str,
    addon_rel: Path,
    install_hint: str,
) -> str | None:
    """An actionable message when a JUnit-adapter baseline failed *because its addon isn't
    installed*, else None. This is the second most common first-run failure after a missing godot
    binary — but unlike a missing binary it surfaces as an opaque ``RuntimeError`` ("<framework>
    wrote no report"), not ``FileNotFoundError``, so without this it fell through to a raw stderr
    dump with no next step. Gated on both the framework-specific error signature (the message names
    `framework`) *and* the addon being absent, so it never fires for the other JUnit runner or for
    the `command` runner (whose projects have no addon by design)."""
    cause = error.__cause__
    if not (
        isinstance(cause, RuntimeError)
        and framework in str(cause)
        and "wrote no report" in str(cause)
    ):
        return None
    if (Path(project_dir) / addon_rel).is_dir():
        return None  # addon is present — some other framework/Godot failure, not a setup problem
    project = _project_above(project_dir)
    if project is not None:
        return (
            f"error: {project_dir} is not a Godot project, so your tests did not run.\n"
            f'  The project is above it. Pass --project "{project}".'
        )
    return (
        f"error: the {framework} addon was not found in the project: {addon_rel}/ is missing "
        f"under {project_dir}.\n"
        f"  {install_hint}, or run without the addon via "
        '--runner command --command "<your headless test command>".'
    )


def _gdunit4_addon_hint(error: BaselineFailed, project_dir: str) -> str | None:
    """`_addon_hint` for GdUnit4 — fires only on GdUnit4's "wrote no report" signature."""
    return _addon_hint(
        error,
        project_dir,
        framework="GdUnit4",
        addon_rel=_GDUNIT_ADDON_REL,
        install_hint="Install GdUnit4 (Godot Asset Library)",
    )


def _gut_addon_hint(error: BaselineFailed, project_dir: str) -> str | None:
    """`_addon_hint` for GUT — fires only on GUT's "wrote no report" signature (a missing GUT addon
    can't load ``gut_cmdln.gd``, so the run writes no report). GUT's other crash-safety error
    (``tests == 0`` from a compile crash) does not match "wrote no report", so this never misfires
    on it."""
    return _addon_hint(
        error,
        project_dir,
        framework="GUT",
        addon_rel=_GUT_ADDON_REL,
        install_hint="Install GUT (Godot Asset Library)",
    )


#: Godot writes its import cache here the first time it opens a project. Its absence is a *fact*
#: about the checkout, not a guess about speed — which is why the notice below can be stated
#: outright without ever accusing a merely-slow project of being broken.
_GODOT_IMPORT_CACHE = ".godot"


def _unmatched_exclusions(project_dir: str, tests: str, entries: Sequence[str]) -> list[str]:
    """The `entries` that match no ``.gd`` file under `tests`, by gdUnit4's ``-i`` rules: the entry,
    or the suite before ``:`` in ``suite:test``, is part of the file's ``res://`` path."""
    root = Path(project_dir) / tests.removeprefix("res://")
    files = sorted(root.rglob("*.gd")) if root.is_dir() else []
    paths = [f"res://{f.relative_to(project_dir).as_posix()}" for f in files]

    def matches(part: str) -> bool:
        return any(part in path for path in paths)

    return [
        e for e in entries if not matches(e) and not matches(e.removeprefix("res://").split(":")[0])
    ]


def _cold_import_notice(project_dir: str) -> str | None:
    """A heads-up that `project_dir` has never been imported, or ``None`` when it has.

    On a fresh checkout Godot imports every asset before it will run anything, which on a real game
    is minutes of total silence — indistinguishable, to someone running gdmutant for the first time,
    from a hung tool. The JUnit runners pay that cost inside `Preparable.prepare`, which the engine
    announces. ``--runner command`` has no such hook and cannot grow one honestly: it is handed an
    opaque command, so it does not know which Godot binary (if any) to warm the cache with, and
    guessing one to run would be gdmutant executing a program the user never named. So it says so
    instead, and names the one command that fixes it.

    Reads only whether ``.godot/`` exists, so a project that is simply slow is never accused of
    anything — and a project that has been imported gets no notice at all."""
    if (Path(project_dir) / _GODOT_IMPORT_CACHE).is_dir():
        return None
    return (
        f"note: {project_dir} has no Godot import cache ({_GODOT_IMPORT_CACHE}/ is not there), so "
        "the first\n"
        "  run of --command imports every asset in the project before a single test executes. On a "
        "real\n"
        "  game that is minutes of silence. --runner command cannot warm the cache for you: it "
        "only\n"
        "  knows the command you gave it. Run this once, then run gdmutant again:\n"
        f"    godot --headless --path {project_dir} --import"
    )


def _report_baseline_failure(
    error: BaselineFailed, project_dir: str, runner: Runner, offer_allow_failing: bool
) -> int:
    """Print the most actionable message for a `BaselineFailed` and return the exit code: 2 for a
    *setup* error (missing runner binary, or a GdUnit4 project with no addon), else 1 for a
    genuinely red baseline. Shared by the single- and multi-file run paths. `runner` is the one that
    failed — the missing-executable hint reads the mode off it (`_command_argv`) so its advice names
    the flag that mode actually uses.

    It also prints the runner's own warning (`_emit_runner_warning`) first, so a run that stops here
    does not lose a warning the runner already holds, such as `GutRunner`'s non-determinism canary.
    That is a no-op unless the runner has one by now. The exit code and score are unchanged."""
    _emit_runner_warning(runner)
    missing = _missing_executable(error)
    if missing is not None:
        print(_missing_executable_hint(missing, _command_argv(runner)), file=sys.stderr)
        return 2
    # Try each JUnit adapter's addon hint. Each is gated on its own framework's error signature, so
    # at most one fires — no need to thread the runner kind through: a GUT "wrote no report" never
    # matches the GdUnit4 hint, and vice versa.
    for hint in (_gdunit4_addon_hint(error, project_dir), _gut_addon_hint(error, project_dir)):
        if hint is not None:
            print(hint, file=sys.stderr)
            return 2
    print(f"error: {error}", file=sys.stderr)
    if offer_allow_failing and isinstance(error, RedBaseline):
        print(
            "To run anyway and leave the failing tests out, pass --allow-failing-tests.",
            file=sys.stderr,
        )
    return 1


#: Directories skipped when expanding a directory target to `.gd` files: third-party addons and the
#: engine/VCS dirs. A dot-prefixed dir (``.godot``, ``.git``) is skipped too (`_gd_files_under`).
_SKIP_DIRS = frozenset({"addons"})
#: Directory segments conventionally holding tests (GdUnit4's default lookup folder is ``test``;
#: GUT projects use ``test``/``tests``). A ``.gd`` under one of these is skipped on dir expansion.
_TEST_DIRS = frozenset({"test", "tests"})
#: Base classes a GDScript test suite extends — GdUnit4 (``GdUnitTestSuite``) and GUT (``GutTest``).
#: This is the *robust* signal: the two frameworks disagree on filename affixes, but a real test
#: suite always extends one of these, so a content check catches unconventionally-named tests. Not
#: anchored to the start of a line — Godot 4.x allows the single-line ``class_name Foo extends
#: GdUnitTestSuite`` form, where ``extends`` is mid-line; ``.`` never spans a newline, so the class
#: and its base still have to sit on one line to match.
_TEST_BASE_RE = re.compile(r"\bextends\b.*\b(GdUnitTestSuite|GutTest)\b")


def _has_test_name(name: str) -> bool:
    """True if `name` matches a GdUnit4/GUT test-file naming convention — ``test_*.gd`` (GUT / the
    GdUnit4 getting-started form), ``*_test.gd`` (GdUnit4 snake_case auto-detect), or ``*Test.gd``
    (GdUnit4 PascalCase auto-detect)."""
    return name.startswith("test_") or name.endswith("_test.gd") or name.endswith("Test.gd")


def _is_test_file(full_path: Path, relative: Path) -> bool:
    """True if the ``.gd`` at `full_path` (with path `relative` to the scanned directory) is a test
    suite — it lives under a ``test``/``tests`` directory, its name matches a test convention
    (`_has_test_name`), or its script ``extends GdUnitTestSuite``/``GutTest`` (`_TEST_BASE_RE`, the
    signal that survives the frameworks' conflicting naming). Mirrors how a JavaScript tester
    and a Rust tester keep test code out of the mutation set by default."""
    if any(part in _TEST_DIRS for part in relative.parts[:-1]):
        return True
    if _has_test_name(relative.name):
        return True
    try:
        return _TEST_BASE_RE.search(full_path.read_text(encoding="utf-8")) is not None
    except (OSError, UnicodeDecodeError):
        return False


def _gd_files_under(directory: Path) -> tuple[list[str], list[str]]:
    """Every mutable ``.gd`` file under `directory` (recursive), sorted, plus the test-file paths
    skipped. Skips ``addons/`` (third-party), any dot-directory (``.godot``, ``.git``, …), and — so
    a directory target reports mutants on *your source*, not your test machinery —
    GdUnit4 / GUT test suites (`_is_test_file`). Name a test file explicitly to mutate it anyway;
    only directory expansion applies the test skip."""
    files: list[str] = []
    skipped: list[str] = []
    for path in directory.rglob("*.gd"):
        relative = path.relative_to(directory)
        if any(part in _SKIP_DIRS or part.startswith(".") for part in relative.parts[:-1]):
            continue
        if _is_test_file(path, relative):
            skipped.append(str(path))
            continue
        files.append(str(path))
    return sorted(files), skipped


def _unique_by_resolved(candidates: list[str]) -> list[str]:
    """`candidates` in order, dropping any whose resolved path was already seen — so overlapping or
    repeated directory args don't double-count the same file."""
    seen: set[str] = set()
    unique: list[str] = []
    for candidate in candidates:
        key = str(resolved(candidate))
        if key not in seen:
            seen.add(key)
            unique.append(candidate)
    return unique


def _resolved_set(candidates: list[str]) -> set[str]:
    """The resolved absolute paths of `candidates`, de-duplicated — for set arithmetic against the
    final mutated set (e.g. was a skipped/excluded file mutated anyway via an explicit arg?)."""
    return {str(resolved(candidate)) for candidate in candidates}


def _matches_glob(path: str, patterns: list[str]) -> bool:
    """True if `path` matches any of `patterns` (`fnmatch` — ``*`` spans ``/``, so ``*.gd`` matches
    everything and ``*/vendor/*`` any file under a ``vendor`` dir). Each pattern is tried against
    both the full path and the bare filename, so ``foo.gd`` skips that file anywhere without needing
    the leading directories. A pattern that starts with ``*`` is also tried with a slash in front of
    the path: scanning ``.`` gives ``vendor/lib.gd``, which ``*/vendor/*`` would otherwise miss.
    Only such a pattern, because the added slash would also match ``[!g]`` in ``[!g]*/*``."""
    name = Path(path).name
    return any(
        fnmatch.fnmatch(path, pattern)
        or fnmatch.fnmatch(name, pattern)
        or (pattern.startswith("*") and fnmatch.fnmatch(f"/{path}", pattern))
        for pattern in patterns
    )


def _expand_sources(paths: list[str], exclude: list[str] | None = None) -> list[str] | None:
    """Expand each given path (a ``.gd`` file or a directory) into a de-duplicated, sorted list of
    `.gd` files. A directory skips GdUnit4 test files (`_gd_files_under`) and any file matching an
    `exclude` glob, noting how many of each (counted per *unique* file, so duplicate dir
    args don't inflate the note); an **explicit** file path is always included (name a test/excluded
    file to mutate it). Returns None (after printing an error) when nothing resolves to a `.gd` file
    — the "point it at a directory" adoption case. Existence/validity of each file is
    checked later by `_load_gdscript`."""
    exclude = exclude or []
    collected: list[str] = []
    skipped: list[str] = []
    excluded: list[str] = []
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            found, dir_skipped = _gd_files_under(path)
            skipped.extend(dir_skipped)
            for gd_file in found:
                (excluded if _matches_glob(gd_file, exclude) else collected).append(gd_file)
        else:
            collected.append(raw)
    unique = _unique_by_resolved(collected)
    # A file matched by a skip/exclude rule during a directory scan but *also* named explicitly (or
    # reached via another dir arg) is mutated regardless — subtract the final set so the note never
    # tells the user to "name one explicitly to mutate it" for a file they already did.
    included = _resolved_set(unique)
    n_excluded = len(_resolved_set(excluded) - included)
    if not unique:
        detail = " (every .gd file matched --exclude)" if n_excluded else ""
        print(f"error: no .gd files found in the given path(s){detail}", file=sys.stderr)
        return None
    tests_skipped = len(_resolved_set(skipped) - included)
    if tests_skipped:
        print(
            f"note: skipped {tests_skipped} test file(s) (test/ dirs, *_test.gd, or "
            "extends GdUnitTestSuite/GutTest); name one explicitly to mutate it",
            file=sys.stderr,
        )
    if n_excluded:
        print(
            f"note: excluded {n_excluded} file(s) matching --exclude; name one explicitly "
            "to mutate it",
            file=sys.stderr,
        )
    return sorted(unique)


#: One hunk per run of changed lines, whatever the user's git settings say. Each of these undoes a
#: setting that hides the ``@@`` lines `_HUNK_RE` reads (colour, an external diff tool, a text
#: converter, a "binary" attribute) or widens them (joining nearby hunks). A hidden line reads as
#: "nothing changed", and the run then passes without testing anything.
_PLAIN_DIFF = (
    "--unified=0",
    "--inter-hunk-context=0",
    "--no-color",
    "--no-ext-diff",
    "--no-textconv",
    "--text",
)

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


def _changed_lines(ref: str, files: list[str]) -> dict[str, set[int]] | None:
    """Map each of `files` (by resolved path) to the line numbers added/modified since git `ref`
    the ``+`` side of ``git diff --unified=0``, i.e. the current-tree lines a change
    touched. A file with no changes maps to an empty set. Returns None (after printing an error) if
    `ref` is unknown or a file isn't in a git repo — a bad base ref is a setup error, not a silently
    empty run."""
    changed: dict[str, set[int]] = {}
    for raw in files:
        path = resolved(raw)
        try:
            result = subprocess.run(
                ["git", "diff", *_PLAIN_DIFF, ref, "--", str(path)],
                cwd=str(path.parent),
                capture_output=True,
                encoding=CAPTURE_ENCODING,
                errors=CAPTURE_ERRORS,
                env=_clean_git_env(),
            )
        except OSError as error:
            print(f"error: could not run git for --since {ref}: {error}", file=sys.stderr)
            return None
        if result.returncode != 0:
            lines_err = result.stderr.strip().splitlines()
            detail = f": {lines_err[-1]}" if lines_err else ""
            print(f"error: git diff for --since {ref} failed{detail}", file=sys.stderr)
            return None
        touched: set[int] = set()
        for match in _HUNK_RE.finditer(result.stdout):
            start = int(match.group(1))
            count = int(match.group(2)) if match.group(2) is not None else 1
            touched.update(range(start, start + count))  # count 0 (pure deletion) adds nothing
        if not touched and path.is_file():
            # `git diff` is silent on a brand-new file that was never `git add`-ed, so an untracked
            # file maps to an empty diff. Treat it as *fully* changed (every line is new), not
            # "nothing to mutate" — silently skipping a new file is exactly the wrong-report failure
            # mode a mutation tool must avoid. (A committed-new file already diffs as fully added.)
            tracked = subprocess.run(
                ["git", "ls-files", "--error-unmatch", str(path)],
                cwd=str(path.parent),
                capture_output=True,
                encoding=CAPTURE_ENCODING,
                errors=CAPTURE_ERRORS,
                env=_clean_git_env(),
            )
            if tracked.returncode != 0:  # untracked
                touched = set(range(1, len(path.read_text(encoding="utf-8").splitlines()) + 1))
        changed[str(path)] = touched
    return changed


def _adapter(changed: dict[str, set[int]] | None, godot_file_logging: bool) -> Adapter:
    """The adapter a run uses: `ADAPTER`, keeping each worker's Godot log if asked, and scoped to
    the `changed` lines under ``--changed-since``."""
    base = ADAPTER_WITH_GODOT_FILE_LOGGING if godot_file_logging else ADAPTER
    return base if changed is None else _diff_scoped(base, changed)


def _diff_scoped(base: Adapter, changed: dict[str, set[int]]) -> Adapter:
    """Wrap `base` so it emits only mutants on lines changed since the base ref — a filter
    on the generated set, keyed by resolved path; a file with no changed lines yields no mutants.
    Application is unchanged, so this rides the engine's adapter seam (NF-3) with no engine edit."""

    def generate(path: str, source: str, catalog: tuple[Operator, ...]) -> list[Mutant]:
        """Generate `path`'s mutants via `base`, then drop any not on a line `changed` since the
        base ref."""
        lines = changed.get(str(resolved(path)), set())
        return [m for m in base.generate_mutants(path, source, catalog) if m.span.line in lines]

    # `replace`, not a fresh `Adapter(...)`: every other callable on the seam has to arrive here
    # unchanged, and spelling them out one by one is how a new one silently fails to. The field that
    # taught us that is `isolate_copy` — an adapter rebuilt without it hands `--jobs` workers a
    # project copy that is not isolated, and the only symptom is a survivor reported as killed.
    return replace(base, generate_mutants=generate)


@dataclass
class _ShardCount:
    """What a `--shard` run's adapter kept: `kept` of `total` mutants. Both stay 0 until the run
    first asks for mutants."""

    shard: Shard
    kept: int = 0
    total: int = 0
    #: Each file's kept mutants, as their indexes in the whole run's list for that file
    #: (`engine.shard.positions`), keyed by the file's name relative to the project. The report
    #: uses them as the mutants' ids, so a merge of every slice's report gives each mutant the id
    #: an unsharded run's report does.
    positions: dict[str, list[int]] = field(default_factory=dict)

    def note(self) -> str:
        """The line that says a result covers one shard and not the run."""
        return (
            f"Shard {self.shard}: {self.kept} of {self.total} mutants. "
            "Its score covers only this shard."
        )


def _shard_scoped(
    base: Adapter, sources: Mapping[str, str], project_dir: str, shard: Shard
) -> tuple[Adapter, _ShardCount]:
    """Wrap `base` so it emits only `shard`'s mutants, and the `_ShardCount` it fills in.

    The slices are taken over every file's mutants at once, after whatever `base` already filtered
    (``--since``), so the first request for any file's mutants generates all of them. Application
    is unchanged, and the files are named relative to `project_dir`, so machines that checked the
    project out in different places still agree on the slices."""
    count = _ShardCount(shard)
    chosen: dict[str, list[Mutant]] = {}

    def generate(path: str, source: str, catalog: tuple[Operator, ...]) -> list[Mutant]:
        """`path`'s mutants that fall in the shard."""
        if not chosen:
            every = {
                source_key(file, project_dir): base.generate_mutants(file, text, catalog)
                for file, text in sources.items()
            }
            chosen.update(select(shard, every))
            count.positions.update(positions(shard, every))
            count.total = sum(len(found) for found in every.values())
            count.kept = sum(len(found) for found in chosen.values())
        return list(chosen[source_key(path, project_dir)])

    return replace(base, generate_mutants=generate), count


def _shard_report_parts(
    count: _ShardCount | None,
    paths: Sequence[str],
    project_dir: str,
    settings: Mapping[str, str] | None,
) -> tuple[dict[str, list[int]] | None, dict[str, object] | None]:
    """The ids and ``config`` a ``--shard`` run's report carries, so `merge-reports` can merge it
    with the other slices' (`engine.merge`), or two ``None`` for a run that is not a slice.

    `paths` are the files as the report names them. `settings` are the run's ``--resume``
    settings, less two. The slice is what differs between the slices, and the config names it on
    its own. The Godot version is measured only when ``--resume``, ``--save-baseline`` or
    ``--load-baseline`` is given, so two slices of one run could disagree on it for no reason, and
    ``--load-baseline`` already holds every slice that shares a saved baseline to the same one."""
    if count is None:
        return None, None
    ids = {path: count.positions[source_key(path, project_dir)] for path in paths}
    others = {
        name: value
        for name, value in (settings or {}).items()
        if name not in ("shard", "godot-version")
    }
    return ids, shard_config(count.shard, count.total, others, __version__)


def _drop_unparseable(files: list[str]) -> tuple[list[str], list[str]]:
    """Partition `files` into (parseable, unparseable). A file that can't be read or that gdtoolkit
    can't parse — e.g. a grammar gap on real-world GDScript (a comment inside a line-continuation, a
    newer Godot annotation) — is dropped so one odd file in a directory doesn't abort the whole run
    Silent; the caller warns with a summary."""
    good: list[str] = []
    bad: list[str] = []
    for candidate in files:
        try:
            source = Path(candidate).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            bad.append(candidate)
            continue
        (good if is_valid_gdscript(source) else bad).append(candidate)
    return good, bad


def _default_project_dir(raw_paths: list[str], files: list[str]) -> str:
    """The Godot project dir to run tests from when ``--project`` isn't given: a lone directory
    target *is* the project; otherwise the (first) source file's own directory. That last case is a
    **best-effort** guess for multiple/nested targets — there's no single project root for disparate
    paths, so pass ``--project`` when the guess is wrong."""
    if len(raw_paths) == 1 and Path(raw_paths[0]).is_dir():
        return str(Path(raw_paths[0]))
    return str(resolved(files[0]).parent)


def _warn_unknown_ignore_operators(source_path: str, source: str) -> None:
    """Warn (stderr) for each malformed ``# gdmutant: ignore[...]`` scope — an unknown operator name
    (a likely typo) or empty brackets — that silently suppresses nothing, and for each comment that
    was meant as one but is spelled another way or sits on a line of its own.
    Each names the file, since a run can cover many. Never fails the run.
    """
    file = Path(source_path).as_posix()
    for line in inert_ignore_comments(source):
        print(
            f"warning: the gdmutant comment on line {line} of {file} suppresses nothing. "
            "Write '# gdmutant: ignore' or '# gdmutant: ignore[operator]' at the end of the "
            "line of code it is for.",
            file=sys.stderr,
        )
    for line, name in unknown_ignore_operators(source):
        if name:
            detail = (
                f"'# gdmutant: ignore[{name}]' on line {line} of {file} names an unknown operator"
            )
        else:
            detail = f"'# gdmutant: ignore[]' on line {line} of {file} has empty brackets"
        print(
            f"warning: {detail}: it suppresses nothing "
            "(name a real operator, or drop the brackets to ignore the whole line).",
            file=sys.stderr,
        )


#: `--json`/`--html` given bare (no path). A real object, not a string, so it can never collide
#: with a path a caller actually typed — `argparse`'s `const=` for `nargs='?'` accepts any object,
#: and this one is resolved to a real filename by `_resolve_default_report_paths` before anything
#: downstream (validation, writing) ever sees it. `run_mutation`/`_write_reports` keep their plain
#: ``str | None`` contract; only argument parsing knows this sentinel exists.
_DEFAULT_REPORT = object()


def _report_target_token(sources: Sequence[str]) -> str:
    """A short, filesystem-safe token naming *what* a default report name is about: the one
    source's own name, or a count when there's more than one. Never the full path — a source like
    `../my-project/src/module.gd` would otherwise put `..`/`/` into a filename."""
    if len(sources) == 1:
        return Path(sources[0]).stem or "target"
    return f"{Path(sources[0]).stem}+{len(sources) - 1}more"


def _default_report_stem(sources: Sequence[str], now: datetime | None = None) -> str:
    """A timestamped, filesystem-safe basename (no extension) for a default report name, naming
    both *what* was run and *when*.

    No colons: Windows forbids them in filenames, and this CLI treats Windows as a deployment
    target (see AGENTS.md), not just a dev machine. Second resolution is enough — a real run takes
    at least the baseline suite's wall-clock, so two runs cannot land the same stamp by accident.
    """
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    return f"gdmutant-report-{_report_target_token(sources)}-{stamp}"


def _resolve_default_report_paths(
    json_path: str | None, html_path: str | None, sources: Sequence[str]
) -> tuple[str | None, str | None]:
    """`(json_path, html_path)` with any `_DEFAULT_REPORT` sentinel replaced by a real, timestamped
    filename naming `sources`. Both flags share one stem when both are bare, so a `--json --html`
    run's two output files visibly pair up (`gdmutant-report-<target>-<stamp>.json` / `.html`)
    instead of landing seconds apart under two different stamps."""
    if json_path is not _DEFAULT_REPORT and html_path is not _DEFAULT_REPORT:
        return json_path, html_path
    stem = _default_report_stem(sources)
    if json_path is _DEFAULT_REPORT:
        json_path = f"{stem}.json"
    if html_path is _DEFAULT_REPORT:
        html_path = f"{stem}.html"
    return json_path, html_path


def _cpu_worker_ceiling() -> int:
    """The worker count `--jobs auto` picks: mutmut's own default (`os.cpu_count() or 4`). Only a
    ceiling, not a promise every worker starts immediately — `--jobs auto` still holds off starting
    one while the system's under load (`_load_average_allows_more_workers` in engine/loop.py)."""
    return os.cpu_count() or 4


def _resolve_jobs(raw: str) -> tuple[int | None, bool]:
    """Parse `--jobs`'s raw string into `(ceiling, auto)`. `ceiling` is `None` on anything that
    isn't 'auto' or a positive integer — the caller prints the error and exits 2, same as an
    explicit bad value always has. `auto` means: pick the ceiling from the CPU count and hold off
    starting a new worker under load (see `_run_mutants_parallel`); an explicit N never throttles —
    the caller asked for exactly N, so gdmutant gives them exactly N, matching every prior release's
    behavior for anyone already passing `--jobs N`."""
    if raw == "auto":
        return _cpu_worker_ceiling(), True
    try:
        n = int(raw)
    except ValueError:
        return None, False
    return (n, False) if n >= 1 else (None, False)


def _report_path_problem(path: str | None, flag: str, *, stdout_ok: bool) -> str | None:
    """A human message (naming `flag`) if a report `path` can't be written, else None — checked
    *before* the run so a long pass (minutes of booting Godot per mutant) never ends on an avoidable
    write error. ``None`` (no report) is always fine; only a real file path is validated, and the
    file itself needn't exist yet. ``-`` means stdout, valid only where `stdout_ok` (``--json``);
    for a file-only flag (``--html``) it's rejected rather than written as a file literally named
    ``-``. A ``.gd`` path is always refused: ``--json a.gd b.gd`` takes ``a.gd`` as the report's
    name, and writing there would replace the reader's own script."""
    if path is None:
        return None
    if path == "-":
        return None if stdout_ok else f"{flag} needs a file path: stdout ('-') isn't supported"
    if not path:
        return f"{flag} needs a file name, and this one is empty"
    if Path(path).suffix.lower() == ".gd":
        return (
            f"{flag} would write over the script {path}. "
            f"The name right after {flag} is the file it writes"
        )
    if os.path.isdir(path):
        return f"{flag} needs a file name, and this is a folder: {path}"
    parent = Path(path).parent
    if not parent.exists():
        return f"{flag} directory does not exist: {parent}"
    if not parent.is_dir():
        return f"{flag} needs a folder to write in, and this is a file: {parent}"
    if not os.access(parent, os.W_OK):
        return f"{flag} directory is not writable: {parent}"
    return None


def _stdout_contention_problem(json_path: str | None, step_summary: bool) -> str | None:
    """A message when ``--json -`` and ``--report step-summary`` would both put a *document* on
    stdout, else None.

    This is the one flag combination gdmutant cannot satisfy, and the reason it is refused rather
    than rerouted. Everywhere else two things want stdout, one of them is human text and can simply
    move: the ``Wrote HTML report to ...`` note does exactly that under ``--json -``. Here both are
    payloads — the JSON report a caller pipes into a parser, and the survivor Markdown a caller
    redirects into a file with ``> summary.md``. Interleaved, the JSON stops parsing and the
    Markdown stops being a document. Moving either to stderr is no better: it lands in the middle of
    the progress lines and the console summary, which is not a place anything gets read from. There
    is no destination that keeps both, so the run stops before it starts and names the two flags
    that collided.

    It fires only when the Markdown genuinely has nowhere else to go. Under GitHub Actions
    ``$GITHUB_STEP_SUMMARY`` is always set, so `_emit_step_summary` writes to that file and stdout
    stays the report's alone — the shipped action pairs these two flags on every run and never
    reaches this. Without ``--json -`` the local stdout fallback is untouched.
    """
    if json_path != "-" or not step_summary:
        return None
    if os.environ.get(_STEP_SUMMARY_ENV_VAR):
        return None
    return (
        "--json - and --report step-summary would both write to stdout, and neither is readable "
        "mixed with the other.\n"
        f"  --report step-summary writes to ${_STEP_SUMMARY_ENV_VAR} when that is set (GitHub "
        "Actions always sets it) and\n"
        "  falls back to stdout when it is not, which is the case here.\n"
        f"  Set ${_STEP_SUMMARY_ENV_VAR} to a file to keep both, or send the report to a file with "
        "--json <path>."
    )


def _wants_step_summary(report: list[str] | None) -> bool:
    """True when ``--report step-summary`` was asked for. One reader, because two call sites need
    the answer — the real run and the ``--since``-no-changes report — and two copies of the
    expression is precisely how the two came to disagree in the first place."""
    return report is not None and "step-summary" in report


def _setup_problem(
    project_dir: str, json_path: str | None, html_path: str | None, step_summary: bool
) -> str | None:
    """Everything that can be known to be wrong *before* a run starts, in one place, or None.

    Checked up front because a real pass boots Godot per mutant for minutes: an unwritable report
    target, a mistyped ``--project`` or two reports contending for stdout must all fail now rather
    than after the whole run has completed.

    This exists as one function because gdmutant has **three** entry points that produce a report —
    `run_mutation`, `run_mutation_paths` and `_no_changes_report` — and the third was written with a
    subset of the checks the first two enforce. That is how a mistyped ``--project`` came to exit 0
    with a clean-looking empty report on the ``--since``-no-changes path while both real-run paths
    exited 2, and how the ``--json -`` / ``--report step-summary`` refusal came to hold on two paths
    out of three. A shared preflight makes that class of drift impossible: a check added here is
    enforced by every path that can write a report, and there is no second list to remember.

    Order matters and mirrors what the checks cost the reader: the project dir is the thing they
    most likely mistyped, so it is named first.
    """
    if not Path(project_dir).is_dir():
        return f"project directory not found: {project_dir}"
    for problem in (
        _report_path_problem(json_path, "--json", stdout_ok=True),
        _report_path_problem(html_path, "--html", stdout_ok=False),
        _stdout_contention_problem(json_path, step_summary),
    ):
        if problem is not None:
            return problem
    return None


#: The bundled starter file's name, both inside the package (`gdmutant/examples/`) and as the
#: default filename `example` writes. One name for both so a reader who finds it on disk (an
#: editor's "recent files", a shell history line) recognizes it as the same file the command wrote.
_EXAMPLE_NAME = "gdmutant-hello-world.gd"


def _example_target(dest: str | None) -> Path:
    """Where `example` writes: `dest` itself, `_EXAMPLE_NAME` under `dest` if `dest` is an existing
    directory, or `_EXAMPLE_NAME` in the current directory if `dest` is None. A pure path
    computation — no filesystem write — so the no-`dest` default (which resolves relative to the
    cwd) is testable without a test having to change the process's working directory to observe it,
    which would break mutmut's baseline (see ``tests/test_mutation_baseline_inputs.py``)."""
    target = Path(dest) if dest else Path(_EXAMPLE_NAME)
    if target.is_dir():
        target = target / _EXAMPLE_NAME
    return target


def _write_example(dest: str | None) -> int:
    """Write the bundled starter GDScript file to `dest` (default: `_EXAMPLE_NAME` in the current
    directory; a given directory gets the same default name inside it), so a first-time reader with
    no project of their own has something to run ``--dry-run`` against without hand-copying the
    README's snippet into a file themselves. Refuses to overwrite an existing file — the
    destination is the caller's, and a silent overwrite could erase something real that happens to
    share the name. Returns 0, or 2 if the destination already exists or can't be written.
    """
    target = _example_target(dest)
    if target.exists():
        print(f"error: {target} already exists, not overwriting it", file=sys.stderr)
        return 2
    source = (
        resources.files("gdmutant").joinpath("examples", _EXAMPLE_NAME).read_text(encoding="utf-8")
    )
    try:
        target.write_text(source, encoding="utf-8")
    except OSError as error:
        print(f"error: cannot write {target}: {error}", file=sys.stderr)
        return 2
    print(f"Wrote {target}")
    print(f"Preview its mutants (no Godot needed): gdmutant run {target} --dry-run")
    return 0


def list_mutants(
    source_path: str, only_lines: set[int] | None = None, adapter: Adapter | None = None
) -> int:
    """Print every mutant gdmutant would generate for `source_path` **without running any tests** —
    a Godot-free way to see the tool work. With `only_lines` (diff-scoped) only mutants on
    those lines are listed, and with `adapter` its mutants are listed instead of the plain
    generator's (``--shard``). Returns 0, or 2 if the source can't be read/parsed.

    Both the header and every per-mutant location are displayed as POSIX paths (forward slashes),
    regardless of host OS: `m.path` comes from ``str(Path(source_path))``, the OS separator on
    Windows, and printing it unnormalized disagreed with a header built straight from the
    (typically forward-slash) string the caller typed — one console listing, two separators.
    """
    source = _load_gdscript(source_path)
    if source is None:
        return 2
    _warn_unknown_ignore_operators(source_path, source)
    if adapter is None:
        mutants = generate_mutants(str(Path(source_path)), source)
    else:
        mutants = adapter.generate_mutants(str(Path(source_path)), source, CATALOG)
    if only_lines is not None:
        mutants = [m for m in mutants if m.span.line in only_lines]
    print(f"{len(mutants)} mutants for {Path(source_path).as_posix()}:")
    for m in mutants:
        loc = f"{Path(m.path).as_posix()}:{m.span.line}:{m.span.column}"
        # A suppressed mutant is still listed (it's generated), flagged so the annotation shows.
        suppressed = ""
        if m.ignore_reason is not None:
            suppressed = f"  (ignored: {m.ignore_reason})" if m.ignore_reason else "  (ignored)"
        print(f"  {loc}  {m.operator_id}  {m.describe_change()}{suppressed}")
    return 0


def _self_check_size(value: str) -> int | None:
    """``--coverage-self-check`` as `loop.run` takes it: a count, or ``None`` for every mutant.

    Raises ``ValueError`` for anything else, which the caller turns into an exit-2 message.
    ``None`` is a real answer here, not an error, which is why this raises rather than returning
    one. A number below one is not an error either: `engine.coverage.self_check_sample` raises it
    to one, because a sample that quietly compared nothing is the silence it exists to break.
    """
    if value.strip().lower() == "all":
        return None
    return int(value)


#: The kinds of project file a test run can read: a change to one can change a verdict.
#: Scripts, which neither a suite nor Godot rewrites, unlike scenes and resources. C# tools do
#: write some `.cs` files of their own: `_project_scripts` leaves those out.
_PROJECT_SCRIPTS = frozenset({".gd", ".cs", ".gdshader", ".gdshaderinc"})

#: What a .NET build puts in the folder it writes its `.cs` files to, wherever that folder is.
_BUILD_MARKER = "project.assets.json"


def _godot_version(godot: str, project_dir: str) -> str:
    """What ``godot --version`` prints, so a journal from another Godot at the same path is refused.
    Run in `project_dir`, as the runners run it. ``unknown`` if it cannot be run."""
    try:
        done = subprocess.run(
            [godot, "--version"],
            cwd=project_dir,
            capture_output=True,
            encoding=CAPTURE_ENCODING,
            errors=CAPTURE_ERRORS,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return done.stdout.strip() or done.stderr.strip() or "unknown"


def _project_scripts(project_dir: str) -> list[str]:
    """Every script under `project_dir` a resumed journal must find unchanged, leaving out hidden
    folders such as Godot's own `.godot` cache. A `.cs` file that a C# build or GdUnit4's C# runner
    wrote is left out too, since the first run of the tests creates it."""
    found = []
    generated: set[str] = set()  # folders those tools write, and every folder inside one
    for directory, folders, names in os.walk(project_dir):
        folders[:] = sorted(folder for folder in folders if not folder.startswith("."))
        generated.update(
            os.path.join(directory, folder)
            for folder in folders
            if directory in generated
            or os.path.isfile(os.path.join(directory, folder, _BUILD_MARKER))
            or folder.startswith("gdunit4_testadapter_v")
        )
        found += [
            os.path.join(directory, name)
            for name in sorted(names)
            if Path(name).suffix in _PROJECT_SCRIPTS
            and not (name.endswith(".cs") and directory in generated)
        ]
    return found


def _open_journal(
    resume: str | None,
    project_dir: str,
    sources: Mapping[str, str],
    settings: Mapping[str, str] | None,
) -> Journal | None:
    """The ``--resume`` journal, opened before anything runs, or ``None`` without the flag.
    Raises `JournalRefused` if it belongs to another run or cannot be opened."""
    if resume is None:
        return None
    try:
        journal = Journal.open(
            resume,
            project_dir,
            sources,
            settings or {},
            __version__,
            _project_scripts(project_dir),
        )
    except OSError as error:
        raise JournalRefused(f"could not open the journal {resume}: {error}") from error
    if journal.resumed:  # how many it reuses is the plan line's to say: some may run again
        print(f"Resuming {resume}.", file=sys.stderr)
    return journal


def _load_saved(
    load_baseline: str | None,
    project_dir: str,
    sources: Mapping[str, str],
    settings: Mapping[str, str] | None,
) -> SavedBaseline | None:
    """The ``--load-baseline`` file, checked against this run, or ``None`` without the flag.
    Raises `SavedBaselineRefused` if it was saved for another run or cannot be read."""
    if load_baseline is None:
        return None
    saved = load_saved_baseline(
        load_baseline,
        project_dir,
        sources,
        settings or {},
        __version__,
        _project_scripts(project_dir),
    )
    print(f"Loading the saved baseline {load_baseline}.", file=sys.stderr)
    return saved


def save_baseline(
    source_paths: list[str],
    project_dir: str,
    runner: Runner,
    path: str,
    *,
    changed: dict[str, set[int]] | None = None,
    progress_style: ProgressStyle = ProgressStyle.RICH,
    coverage: CoverageAnalysis = CoverageAnalysis.OFF,
    marker: Marker | None = None,
    godot_file_logging: bool = False,
    baseline_settings: Mapping[str, str] | None = None,
) -> int:
    """``--save-baseline``: run the baseline, and the coverage marker run when `coverage` is on,
    over every mutant of `source_paths`, and save what they found to `path` for ``--shard`` slices
    to load with ``--load-baseline`` (`engine.loop.measure`). No mutant runs and no report is
    written.

    Returns 0 once the file is written, 1 if the unmutated baseline suite fails, and 2 for every
    setup error `run_mutation_paths` returns 2 for, or when `path` cannot be written."""
    sources: dict[str, str] = {}
    for source_path in source_paths:
        source = _load_gdscript(source_path)
        if source is None:
            return 2
        sources[str(Path(source_path))] = source
    problem = _setup_problem(project_dir, None, None, False) or _report_path_problem(
        path, "--save-baseline", stdout_ok=False
    )
    if problem is not None:
        print(f"error: {problem}", file=sys.stderr)
        return 2
    try:
        state = measure(
            project_dir,
            sources,
            runner,
            _adapter(changed, godot_file_logging),
            progress=_progress_emitter(progress_style),
            coverage=coverage,
            marker=marker,
        )
    except SourceOutsideProject as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    except BaselineFailed as error:
        return _report_baseline_failure(error, project_dir, runner, False)
    try:
        write_saved_baseline(
            path,
            state,
            project_dir,
            sources,
            baseline_settings or {},
            __version__,
            _project_scripts(project_dir),
        )
    except OSError as error:
        _emit_runner_warning(runner)
        print(f"error: cannot write the saved baseline to {path}: {error}", file=sys.stderr)
        return 2
    _emit_runner_warning(runner)
    mapped = (
        ""
        if state.coverage is None
        else f" and the coverage map of {len(state.coverage.mutants)} mutants"
    )
    print(
        f"Saved the baseline ({state.tests} tests){mapped} to {resolved(path)}. "
        f"Pass --load-baseline {path} to each --shard run."
    )
    return 0


def run_mutation(
    source_path: str,
    project_dir: str,
    runner: Runner,
    *,
    timeout: float | None = None,
    json_path: str | None = None,
    html_path: str | None = None,
    require_clean: bool = False,
    allow_failing_tests: bool = False,
    offer_allow_failing: bool = False,
    changed: dict[str, set[int]] | None = None,
    jobs: int = 1,
    jobs_auto: bool = False,
    step_summary: bool = False,
    progress_style: ProgressStyle = ProgressStyle.RICH,
    coverage: CoverageAnalysis = CoverageAnalysis.OFF,
    marker: Marker | None = None,
    self_check: int | None = SELF_CHECK_SAMPLE,
    godot_file_logging: bool = False,
    resume: str | None = None,
    resume_settings: Mapping[str, str] | None = None,
    shard: Shard | None = None,
    load_baseline: str | None = None,
    baseline_settings: Mapping[str, str] | None = None,
) -> int:
    """Mutate `source_path`, run via `runner`, print the summary, optionally write a report file.

    `coverage` and `marker` turn on coverage analysis (docs/decisions/0017): see `loop.run`.
    `resume` names the journal that records verdicts as they land and resumes an earlier run's,
    which must have had the same source and `resume_settings`. `shard` runs only that slice of the
    mutants and says so in the summary (`engine.shard`). `load_baseline` names a file
    ``--save-baseline`` wrote, which must have had the same sources, scripts and
    `baseline_settings`: the run then takes its coverage map from it instead of running the marker
    run. Its baseline still runs, and must match the saved one's test count.

    Returns 0 on a completed pass — **survivors are report output, not a failure** (FG-6.2) — 1 if
    the unmutated baseline suite fails, and 2 if the source can't be read, isn't valid GDScript, the
    project directory doesn't exist, `require_clean` is set and the source has uncommitted changes,
    the test-runner executable isn't found, or a report (JSON/HTML) can't be written.
    """
    source = _load_gdscript(source_path)
    if source is None:
        return 2
    _warn_unknown_ignore_operators(source_path, source)
    # Validating project_dir is part of `_setup_problem`: the runner shells out with
    # `cwd=project_dir`, so a missing dir raises FileNotFoundError too — indistinguishable by type
    # from a missing `godot`. Catching it up front keeps _missing_executable's FileNotFoundError
    # unambiguously about the executable, and gives a bad --project its own clear message.
    problem = _setup_problem(project_dir, json_path, html_path, step_summary)
    if problem is not None:
        print(f"error: {problem}", file=sys.stderr)
        return 2
    # In-place-mutation safety: the run edits the source file per mutant. Warn (or, with
    # require_clean, refuse) on a dirty tree so a hard interrupt can't lose uncommitted work.
    # Ordered after the read/parse validation above so a genuine read error is reported first,
    # not preceded by a dirty-tree warning about a run that was never going to start.
    problem = _unbacked_source_problem(source_path, require_clean=require_clean)
    if problem is not None:
        print(problem, file=sys.stderr)
        if require_clean:
            return 2
    path = Path(source_path)
    adapter = _adapter(changed, godot_file_logging)
    count = None
    if shard is not None:
        adapter, count = _shard_scoped(adapter, {str(path): source}, project_dir, shard)
    try:
        saved = _load_saved(load_baseline, project_dir, {str(path): source}, baseline_settings)
        journal = _open_journal(resume, project_dir, {str(path): source}, resume_settings)
        try:
            result = run(
                project_dir,
                str(path),
                source,
                runner,
                adapter,
                timeout=timeout,
                progress=_progress_emitter(progress_style),
                jobs=jobs,
                jobs_auto=jobs_auto,
                progress_style=progress_style,
                coverage=coverage,
                marker=marker,
                self_check=self_check,
                journal=journal,
                saved=saved,
                allow_failing_tests=allow_failing_tests,
            )
        finally:
            if journal is not None:
                journal.close()
    except (SourceOutsideProject, SourceWriteFailed, JournalRefused, SavedBaselineRefused) as error:
        _emit_runner_warning(runner)
        print(f"error: {error}", file=sys.stderr)
        return 2
    except BaselineFailed as error:
        return _report_baseline_failure(error, project_dir, runner, offer_allow_failing)
    # With --json - the report goes to stdout, so keep the human summary on stderr — an agent
    # capturing stdout then gets pure JSON.
    report_to_stdout = json_path == "-"
    note = None if count is None else count.note()
    if note is not None:
        print(note, file=sys.stderr if report_to_stdout else sys.stdout)
    print(console_summary(result), file=sys.stderr if report_to_stdout else sys.stdout)
    # A run whose baseline passed yet every mutant survived is usually a test command that never
    # touches the mutated file, not a worthless suite — warn (stderr, score/exit code unchanged).
    warning = all_survived_warning(result)
    if warning is not None:
        print(warning, file=sys.stderr)
    _emit_runner_warning(runner)
    if step_summary:
        _emit_step_summary(result, note, _step_summary_cap(changed))
    ids, config = _shard_report_parts(count, [str(path)], project_dir, resume_settings)
    stryker = stryker_report(
        result,
        str(path),
        source,
        "gdscript",
        ids=None if ids is None else ids[str(path)],
        config=config,
    )
    return _write_reports(stryker, json_path, html_path, project_dir)


def _emit_runner_warning(runner: Runner) -> None:
    """Print a runner's optional post-run warning (e.g. `GutRunner`'s non-determinism canary) to
    stderr, on the same surface as `all_survived_warning`. A no-op for a runner that doesn't
    implement `RunWarning` or has nothing to report; it never changes the score or the exit code."""
    if isinstance(runner, RunWarning):
        warning = runner.run_warning()
        if warning is not None:
            print(warning, file=sys.stderr)


#: The file GitHub Actions wants a job summary appended to. `_emit_step_summary` writes there, and
#: `_stdout_contention_problem` reads it to decide whether the Markdown has anywhere to go besides
#: stdout — one name, so the writer and the check on it cannot drift apart.
_STEP_SUMMARY_ENV_VAR = "GITHUB_STEP_SUMMARY"


def _step_summary_cap(changed: dict[str, set[int]] | None) -> int | None:
    """How many survivors the job summary shows from each file, or ``None`` for all of them. Only a
    ``--since`` run has a cap (`changed` is its map of files to changed lines), so a large diff does
    not flood the review. Both run paths ask this one function, so a single-file run and a
    several-file run cannot cap differently."""
    return None if changed is None else STEP_SUMMARY_SURVIVORS_PER_CHANGED_FILE


def _emit_step_summary(
    run: MutationRun, note: str | None = None, max_per_file: int | None = None
) -> None:
    """Emit the survivor explanations as Markdown for the ``--report step-summary`` reporter. The
    destination is the file named by ``$GITHUB_STEP_SUMMARY`` (appended, as GitHub Actions expects)
    when that env var is set — so the survivors land right in the CI run summary, where reviewers
    look — and stdout otherwise, so the reporter is useful locally too. Advisory output: a write
    failure warns but never changes the score or the exit code."""
    markdown = job_summary_markdown(run, note=note, max_per_file=max_per_file)
    summary_path = os.environ.get(_STEP_SUMMARY_ENV_VAR)
    if not summary_path:
        print(markdown)
        return
    try:
        with Path(summary_path).open("a", encoding="utf-8") as handle:
            handle.write(markdown)
    except OSError as error:
        print(
            f"warning: could not write the job summary to {summary_path}: {error}",
            file=sys.stderr,
        )


def _write_reports(
    stryker: dict[str, object],
    json_path: str | None,
    html_path: str | None,
    project_dir: str | None,
) -> int:
    """Write the ``--json`` / ``--html`` reports (both rendered from the same report dict). Returns
    2 on a write error, else 0. ``--json -`` streams JSON to stdout; the caller has already routed
    the human summary appropriately. Shared by the single- and multi-file run paths.

    `project_dir` reaches the HTML page so it can show paths relative to the project instead of
    absolute ones from the machine that produced the report, or is ``None`` for `merge_reports`,
    which has no project, so the page names each file as the report does. The JSON is written
    unchanged: its keys are the report's identifiers and other tooling resolves them.

    Both confirmation lines print the *resolved absolute* path, not the possibly-relative string
    the caller passed in — `--html report.html` on its own says nothing about which directory the
    file landed in, and that directory is not necessarily the project dir or the mutated file's own
    directory (the three commonly differ in a real run). A write-error message still echoes the
    literal string as given, so a mistyped path's typo stays visible instead of being resolved into
    something that looks plausible."""
    if json_path == "-":
        print(json.dumps(stryker, indent=2))
    elif json_path is not None:
        try:
            Path(json_path).write_text(json.dumps(stryker, indent=2), encoding="utf-8")
        except OSError as error:
            print(f"error: cannot write report to {json_path}: {error}", file=sys.stderr)
            return 2
        # Only reachable when the report went to a file, so stdout is not the report's channel and
        # this confirmation cannot land in the middle of anything.
        print(f"\nWrote report to {resolved(json_path)}")
    if html_path is not None:
        try:
            Path(html_path).write_text(html_report(stryker, project_dir), encoding="utf-8")
        except OSError as error:
            print(f"error: cannot write HTML report to {html_path}: {error}", file=sys.stderr)
            return 2
        # This one *is* reachable next to `--json -`, and it is human text, not report data. Under
        # `--json -` the JSON above owns stdout, so the note joins the summary on stderr. Printing
        # it to stdout appended "Wrote HTML report to ..." after the closing brace, and the caller
        # piping the run into `json.loads` got a parse error naming a column in the trailing prose
        # with nothing to say that `--html` had caused it.
        print(
            f"\nWrote HTML report to {resolved(html_path)}. Open it in a browser.",
            file=sys.stderr if json_path == "-" else sys.stdout,
        )
    return 0


def _no_changes_report(
    files: list[str],
    project_dir: str,
    json_path: str | None,
    html_path: str | None,
    *,
    step_summary: bool,
    shard: Shard | None,
    settings: Mapping[str, str] | None,
) -> int:
    """Emit the report for a ``--since`` run whose diff touched nothing: every given file present,
    each with an empty mutant list. Returns 0, or 2 if a file can't be read, ``--project`` isn't a
    directory, or a report target can't be written.

    A run that generates no mutants is still a run that **completed**, and the caller most likely to
    pass ``--since`` is a CI script piping ``--json -`` into a parser. Exiting 0 with nothing at all
    on stdout handed that caller no report and no signal: the explanation went to stderr, which the
    parser is not reading, so "nothing changed" and "the tool broke" arrived looking identical. A
    valid report with zero mutants says the same thing on the channel the caller is already
    listening to, and needs no special case at the other end — no score is reported, exactly as for
    any other run with nothing to score.

    This is gdmutant's third report-producing path, and it deliberately enforces the same contract
    as the two real ones. It shares their preflight (`_setup_problem`), warns about the same
    malformed ignore pragmas, and honours ``--report step-summary`` — because a caller cannot tell
    from the outside which path served their run, so a guarantee that holds on two paths out of
    three is not a guarantee.

    **In the same order**, which is the part that is easy to get wrong: sources are read and warned
    about *first*, and only then is the setup validated. The two orders differ only when a source
    problem and a setup problem are present at once — both exit 2 either way — but reading first is
    what lets one invocation report both, instead of making the user fix a mistyped ``--project``
    just to discover the file it pointed at never parsed. `_report_path_problem`'s "check before the
    run" rationale is about the minutes of Godot that follow, not about the milliseconds of reading
    a handful of files, so nothing is lost by ordering it second.

    What it does **not** do is `_unbacked_source_problem` /
    ``--require-clean``: that check exists to protect a file this tool is about to rewrite in place,
    and this path writes no mutant to any file, so its warning ("gdmutant mutates it in place ...")
    would be false. Nor does it print a `console_summary`: the stderr note the caller already got
    ("no lines changed since <ref> ...") says the same thing in one clearer line.

    No mutants are generated, so no test suite runs and no Godot boots: this stays the fast no-op
    it always was.

    Under ``--shard`` the report carries the slice's details, as `run_mutation`'s and
    `run_mutation_paths`'s do, so `merge-reports` takes it like any other slice's: every slice of
    a run whose diff touched nothing is this same empty report, and so is their merge.

    `step_summary`, `shard` and `settings` are required rather than defaulted. There is one
    caller, so a default would only ever be the value nothing passes — and a silent default is how
    this path came to enforce less than the real ones. A future second caller now has to decide.
    """
    empty: dict[str, tuple[MutationRun, str]] = {}
    for source_path in files:
        source = _load_gdscript(source_path)
        if source is None:
            return 2
        _warn_unknown_ignore_operators(source_path, source)
        empty[str(Path(source_path))] = (MutationRun(()), source)
    problem = _setup_problem(project_dir, json_path, html_path, step_summary)
    if problem is not None:
        print(f"error: {problem}", file=sys.stderr)
        return 2
    if step_summary:
        # An empty job summary, not a missing one: a CI job that reports survivors on every run
        # should say "nothing to mutate" in the place reviewers look, rather than leaving the
        # section blank and indistinguishable from a step that never ran.
        _emit_step_summary(MutationRun(()))
    # No mutant, so no ids: only the slice's details.
    _, config = _shard_report_parts(
        None if shard is None else _ShardCount(shard),
        [],
        project_dir,
        settings,
    )
    stryker = stryker_report_multi(empty, "gdscript", config=config)
    return _write_reports(stryker, json_path, html_path, project_dir)


def aggregate_runs(runs: dict[str, MutationRun], coverage: CoverageAnalysis) -> MutationRun:
    """Every file's outcomes as one run, carrying the run-level facts coverage analysis produced.

    Two rules, and they differ. `test_files` and `order_dependent` come from the marker run, which
    covers every file at once, so each per-file run already holds the same pair and the first one
    has it. The order-coupled sets do not: they are found as the mutants run, so an early file's
    run has seen fewer of them than a late one, and the aggregate is their union in the order they
    were first found.
    """
    first = next(iter(runs.values()), None)
    coupled = dict.fromkeys(files for run in runs.values() for files in run.order_coupled_sets)
    return MutationRun(
        tuple(outcome for run in runs.values() for outcome in run.outcomes),
        coverage_analysis=coverage is not CoverageAnalysis.OFF,
        test_files=first.test_files if first is not None else 0,
        order_dependent=first.order_dependent if first is not None else 0,
        coverage_unknown=first.coverage_unknown if first is not None else "",
        order_coupled_sets=tuple(coupled),
        known_failing=first.known_failing if first is not None else (),
        known_passing=first.known_passing if first is not None else 0,
        # One baseline served every file, so each per-file run holds the same times.
        file_times=first.file_times if first is not None else {},
    )


def run_mutation_paths(
    source_paths: list[str],
    project_dir: str,
    runner: Runner,
    *,
    timeout: float | None = None,
    json_path: str | None = None,
    html_path: str | None = None,
    require_clean: bool = False,
    allow_failing_tests: bool = False,
    offer_allow_failing: bool = False,
    changed: dict[str, set[int]] | None = None,
    jobs: int = 1,
    jobs_auto: bool = False,
    step_summary: bool = False,
    progress_style: ProgressStyle = ProgressStyle.RICH,
    coverage: CoverageAnalysis = CoverageAnalysis.OFF,
    marker: Marker | None = None,
    self_check: int | None = SELF_CHECK_SAMPLE,
    godot_file_logging: bool = False,
    resume: str | None = None,
    resume_settings: Mapping[str, str] | None = None,
    shard: Shard | None = None,
    load_baseline: str | None = None,
    baseline_settings: Mapping[str, str] | None = None,
) -> int:
    """Mutate several `.gd` files against one project in a single pass — the baseline runs **once**
    and the score is aggregated across every file, with one merged report. Same return
    codes as `run_mutation`. Every source is loaded/validated before anything runs (a bad file fails
    fast). With `jobs`, every file's mutants share one pool of workers, and `resume` journals the
    run, as `run_mutation` describes, and so do `shard` (the slices are taken over every file's
    mutants together) and `load_baseline`."""
    sources: dict[str, str] = {}
    for source_path in source_paths:
        source = _load_gdscript(source_path)
        if source is None:
            return 2
        _warn_unknown_ignore_operators(source_path, source)
        sources[str(Path(source_path))] = source
    problem = _setup_problem(project_dir, json_path, html_path, step_summary)
    if problem is not None:
        print(f"error: {problem}", file=sys.stderr)
        return 2
    for source_path in source_paths:
        problem = _unbacked_source_problem(source_path, require_clean=require_clean)
        if problem is not None:
            print(problem, file=sys.stderr)
            if require_clean:
                return 2
    adapter = _adapter(changed, godot_file_logging)
    count = None
    if shard is not None:
        adapter, count = _shard_scoped(adapter, sources, project_dir, shard)
    try:
        saved = _load_saved(load_baseline, project_dir, sources, baseline_settings)
        journal = _open_journal(resume, project_dir, sources, resume_settings)
        try:
            runs = run_paths(
                project_dir,
                sources,
                runner,
                adapter,
                timeout=timeout,
                progress=_progress_emitter(progress_style),
                jobs=jobs,
                jobs_auto=jobs_auto,
                progress_style=progress_style,
                coverage=coverage,
                marker=marker,
                self_check=self_check,
                journal=journal,
                saved=saved,
                allow_failing_tests=allow_failing_tests,
            )
        finally:
            if journal is not None:
                journal.close()
    except (SourceOutsideProject, SourceWriteFailed, JournalRefused, SavedBaselineRefused) as error:
        _emit_runner_warning(runner)
        print(f"error: {error}", file=sys.stderr)
        return 2
    except BaselineFailed as error:
        return _report_baseline_failure(error, project_dir, runner, offer_allow_failing)
    report_to_stdout = json_path == "-"
    out = sys.stderr if report_to_stdout else sys.stdout
    note = None if count is None else count.note()
    if note is not None:
        print(note, file=out)
    print(f"\n{len(runs)} files:", file=out)
    for path, file_run in runs.items():
        score = file_run.mutation_score
        score_str = "n/a" if score is None else f"{score * 100:.1f}%"
        # No coverage is undetected, like survived: the same denominator the score uses.
        scored = file_run.detected + file_run.survived + file_run.no_coverage
        # POSIX-normalized for the same reason the survivor blocks below it are: this line and those
        # sit in one report, so a host separator here would disagree with them on Windows.
        print(
            f"  {Path(path).as_posix()}: {score_str}  ({file_run.detected} detected / {scored})",
            file=out,
        )
    print("", file=out)
    # Survivors carry their own path, so one aggregate summary lists them per file with the overall
    # score across every file's mutants.
    aggregate = aggregate_runs(runs, coverage)
    print(console_summary(aggregate), file=out)
    # Across every file: baseline passed but nothing was detected — usually the test command never
    # exercised the mutated files, not a suite that catches nothing (stderr, score/exit unchanged).
    warning = all_survived_warning(aggregate)
    if warning is not None:
        print(warning, file=sys.stderr)
    _emit_runner_warning(runner)
    if step_summary:
        _emit_step_summary(aggregate, note, _step_summary_cap(changed))
    ids, config = _shard_report_parts(count, list(runs), project_dir, resume_settings)
    stryker = stryker_report_multi(
        {p: (r, sources[p]) for p, r in runs.items()}, "gdscript", ids=ids, config=config
    )
    return _write_reports(stryker, json_path, html_path, project_dir)


#: Config-file (`.gdmutant.toml`) key -> argparse dest. Keys mirror the CLI flag names (so a project
#: writes `runner = "command"`, `godot = "..."`), except `command` maps to the `test_command`
#: dest. `source`, `--json`, and `--dry-run` are deliberately absent — they're per-invocation, not
#: persistent project settings. `report-path` is deliberately absent too: gdmutant locates the
#: JUnit report internally now, so there is no flag or config key left to map it to.
_CONFIG_KEY_TO_DEST = {
    "project": "project",
    "runner": "runner",
    "command": "test_command",
    "godot": "godot",
    "tests": "tests",
    "timeout": "timeout",
    "require-clean": "require_clean",
    "allow-failing-tests": "allow_failing_tests",
    "exclude": "exclude",
    "exclude-tests": "exclude_tests",
}
_CONFIG_FILENAME = ".gdmutant.toml"

#: The config keys gdmutant will not act on without `--trust-config`: `command` and `godot` name a
#: **program gdmutant will execute**, and `project` names the directory every other operation is
#: rooted in (the `cwd` of every subprocess, and — under `--jobs N` — a tree `shutil.copytree`d
#: once per worker). A `project` outside the checkout a user actually meant to point gdmutant at
#: (a config value of e.g. their home directory) turns a plain `gdmutant run` into copying or
#: reading a tree they never chose, the same "this checkout decides what happens on your machine"
#: problem `command`/`godot` already guard against, not merely a directory picked wrong.
#:
#: `.gdmutant.toml` is read from the working directory, so on a project you cloned it is a file
#: somebody else wrote. Every OTHER key it can set is genuinely inert against this file's own
#: reach — a glob, a number, a `res://` path relative to whatever `project` resolves to (itself
#: gated, so a gated `project` bounds every path key that follows it). The JUnit report path is
#: located internally now, with no config key for it, and still refuses to resolve outside the
#: project at all as a defense-in-depth guard — see `_GodotJUnitRunner.run`.
#: So the run refuses outright unless the person at the keyboard vouches for the file with
#: ``--trust-config`` — no exception for also passing the same key as a flag, which never actually
#: helped a project set one of these once in its own config and never repeat it: that legitimate
#: case still needs ``--trust-config`` every time either way, so the exception was one more thing
#: to explain for no real benefit. `runner` is deliberately NOT here: it only picks *which*
#: runner, and the program it would need still has to come from a trusted source.
#:
#: One value is let through without the flag: a `project` that names the very folder the file
#: sits in (`project = "."`, in practice). The file is read from the working directory, so that
#: folder is the one the user chose to run gdmutant in, and the file's author already supplied
#: everything inside it. Pointing gdmutant there reaches nothing the user did not already choose,
#: which is why it is not the "a tree they never chose" case above. See
#: `_project_is_the_config_folder` for exactly which values count.
_TRUST_REQUIRED_CONFIG_KEYS = ("command", "godot", "project")


def _load_config(path: Path | None = None) -> dict[str, object] | None:
    """Load per-project defaults from `.gdmutant.toml` (a flat table of flag-named keys) in the
    current directory. Returns a dict keyed by argparse *dest* (so it can seed `set_defaults`), or
    ``{}`` if the file is absent, or ``None`` if it can't be parsed/validated (the caller exits 2).
    CLI flags still win — these become argparse defaults, which an explicit flag overrides. Unknown
    keys warn
    and are skipped (a likely typo shouldn't silently do nothing)."""
    path = path or Path(_CONFIG_FILENAME)
    if not path.is_file():
        return {}
    try:
        # Some Windows editors start a file with a byte-order mark, which `utf-8-sig` skips.
        raw = tomllib.loads(path.read_bytes().decode("utf-8-sig"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        print(f"error: cannot read {path}: {error}", file=sys.stderr)
        return None
    settings: dict[str, object] = {}
    for key, value in raw.items():
        dest = _CONFIG_KEY_TO_DEST.get(key)
        if dest is None:
            print(f"warning: {path}: unknown key '{key}', ignoring", file=sys.stderr)
            continue
        settings[dest] = value
    # Validate settings types up front — set_defaults bypasses argparse's own type/choices
    # checks, so a bad value would otherwise fail confusingly deep in the run.
    for key in ("project", "godot", "tests"):
        dest = _CONFIG_KEY_TO_DEST[key]
        val = settings.get(dest)
        if val is not None and not isinstance(val, str):
            print(f"error: {path}: '{key}' must be a string", file=sys.stderr)
            return None
    val = settings.get("test_command")
    if val is not None and not isinstance(val, str):
        print(f"error: {path}: 'command' must be a string", file=sys.stderr)
        return None

    if not isinstance(settings.get("timeout", 0), (int, float)) or isinstance(
        settings.get("timeout"), bool
    ):
        print(f"error: {path}: 'timeout' must be a number", file=sys.stderr)
        return None
    if not isinstance(settings.get("require_clean", False), bool):
        print(f"error: {path}: 'require-clean' must be true or false", file=sys.stderr)
        return None
    if not isinstance(settings.get("allow_failing_tests", False), bool):
        print(f"error: {path}: 'allow-failing-tests' must be true or false", file=sys.stderr)
        return None
    if settings.get("runner") not in (None, "gdunit4", "gut", "command"):
        print(f"error: {path}: 'runner' must be 'gdunit4', 'gut', or 'command'", file=sys.stderr)
        return None
    exclude = settings.get("exclude")
    if exclude is not None and (
        not isinstance(exclude, list) or not all(isinstance(item, str) for item in exclude)
    ):
        print(f"error: {path}: 'exclude' must be a list of glob strings", file=sys.stderr)
        return None
    exclude_tests = settings.get("exclude_tests")
    if exclude_tests is not None and (
        not isinstance(exclude_tests, list)
        or not all(isinstance(item, str) for item in exclude_tests)
    ):
        print(f"error: {path}: 'exclude-tests' must be a list of strings", file=sys.stderr)
        return None
    if exclude_tests is not None and (bad := _misread_exclusion(exclude_tests)) is not None:
        print(f"error: {path}: 'exclude-tests' entry {bad!r} {_MISREAD_EXCLUSION}", file=sys.stderr)
        return None
    return settings


_MISREAD_EXCLUSION = "is empty, has surrounding spaces, or starts with '-'"


def _misread_exclusion(entries: list[str]) -> str | None:
    """The first entry gdunit4 would misread after its -i, or None. An entry must be exactly what
    gdunit4 matches and must not look like a flag."""
    return next((e for e in entries if not e or e != e.strip() or e[0] == "-"), None)


def _project_is_the_config_folder(value: str, config_dir: Path, cwd: Path) -> bool:
    """Whether a config `project` value names the same directory `.gdmutant.toml` sits in.

    `value` is resolved the way the run will use it, against `cwd`; so is `config_dir`. "Same"
    means the operating system says both are one directory (same device, same file id), not that
    two strings match. That makes every spelling of the folder count (`.`, `./`, `sub/..`, the
    absolute path, a symlink to it, a different letter case on a case-insensitive disk) and every
    other directory fail (`..`, a sibling, a symlink pointing anywhere else). A value that cannot
    be looked up at all (missing, a NUL byte) is not the folder, so it stays gated.

    A file id of 0 means the filesystem reports none (some network and FAT volumes on Windows),
    and there every directory on the volume would compare equal, so that never counts either.

    An empty value never counts. `cwd / ""` is `cwd`, but the run reads `project = ""` as unset
    and falls back to the source file's folder, so the two would disagree about what it names.
    """
    if not value:
        return False
    try:
        named = os.stat(cwd / value)
        folder = os.stat(cwd / config_dir)
    except (OSError, ValueError):
        return False
    return named.st_ino != 0 and os.path.samestat(named, folder)


def _untrusted_config_keys(settings: dict[str, object], config_dir: Path, cwd: Path) -> list[str]:
    """The `_TRUST_REQUIRED_CONFIG_KEYS` this config actually sets, as the user wrote them,
    leaving out a `project` that names the config file's own folder (see
    `_project_is_the_config_folder`)."""
    return [
        key
        for key in _TRUST_REQUIRED_CONFIG_KEYS
        if (value := settings.get(_CONFIG_KEY_TO_DEST[key])) is not None
        and not (key == "project" and _project_is_the_config_folder(str(value), config_dir, cwd))
    ]


def _without_untrusted_keys(settings: dict[str, object]) -> dict[str, object]:
    """`settings` with every trust-required key dropped — the version that is safe to use."""
    dropped = {_CONFIG_KEY_TO_DEST[key] for key in _TRUST_REQUIRED_CONFIG_KEYS}
    return {dest: value for dest, value in settings.items() if dest not in dropped}


def _untrusted_config_message(keys: list[str]) -> str:
    """The refusal shown when `.gdmutant.toml` sets a trust-required key and nobody has vouched
    for the file."""
    named = " and ".join(f"'{key}'" for key in keys)
    flags = " / ".join(f"--{key}" for key in keys)
    # Only worth saying when 'project' is what stopped the run: it tells the user the one value
    # that would have gone through, so they can tell a wrong path from a gated one.
    project_note = (
        "  A 'project' naming the folder this file is in (project = \".\") needs no trust. "
        "This one names somewhere else.\n"
        if "project" in keys
        else ""
    )
    return (
        f"error: {_CONFIG_FILENAME} sets {named}, which gdmutant will not act on without your "
        "say-so, so gdmutant stopped instead of running.\n"
        f"  {_CONFIG_FILENAME} is read from the directory you are in. In a project you cloned, "
        "that file was written by\n"
        "  somebody else, and these keys decide what runs (command/godot) or what gdmutant reads "
        "and copies (project),\n"
        "  so gdmutant will not act on them by itself, even if you also pass the same value "
        "yourself.\n"
        f"{project_note}"
        "  If this project is yours, or you have read the file and trust it, add --trust-config.\n"
        f"  Otherwise remove {named} from {_CONFIG_FILENAME} and pass it as a flag instead "
        f"({flags}): with no matching key in the file, no trust is needed."
    )


def _detect_runner(directory: Path) -> str | None:
    """Which JUnit runner's addon is installed under `directory` (gdUnit4 checked first, then GUT),
    or `None` if neither is there. Reuses the same `_GDUNIT_ADDON_REL`/`_GUT_ADDON_REL` constants
    the post-failure addon hints (`_gdunit4_addon_hint`/`_gut_addon_hint`) already check against —
    just run proactively here, at scaffold time, instead of reactively after a baseline failure."""
    if (directory / _GDUNIT_ADDON_REL).is_dir():
        return "gdunit4"
    if (directory / _GUT_ADDON_REL).is_dir():
        return "gut"
    return None


def _scaffold_config_text(runner: str | None) -> str:
    """The starter `.gdmutant.toml` body `init` writes.

    Every key named here — commented or not — is a real key of `_CONFIG_KEY_TO_DEST`; nothing is
    invented. Two keys are set outright, uncommented, because they are never trust-required and
    always have a safe, project-agnostic value: `tests` (the same `res://test` the `run` subparser
    already defaults to) and `runner`, set to what `_detect_runner` found — but only when it found
    something; guessing a runner nobody confirmed would be worse than leaving it for the user to
    pick. That keeps the file non-empty and useful even in a fresh directory with no addon
    installed yet, which is the common case right after `gdmutant init`. Every other key
    (`timeout`, `require-clean`, `exclude`, `exclude-tests`, and the three trust-required keys
    `project`/`command`/`godot`) is documented as a commented example instead of a guess: none of
    them has a value that's right for every project, and the trust-required three additionally need
    `--trust-config` before gdmutant will act on them at all (see `_TRUST_REQUIRED_CONFIG_KEYS`).
    """
    lines = [
        "# Written by `gdmutant init`. An explicit CLI flag always overrides what's set here.",
        "",
    ]
    if runner is not None:
        lines.append(f'runner = "{runner}"  # detected from addons/ in this directory')
    else:
        lines += [
            "# No gdUnit4 or GUT addon was found under addons/ in this directory, so `runner` is",
            "# left for you to set (required, no default):",
            '# runner = "gdunit4"  # or "gut", or "command" (any harness, by exit code)',
        ]
    lines += [
        "",
        "tests = \"res://test\"  # the test directory (gdunit4's -a / gut's -gdir)",
        "",
        "# Optional, and never trust-required:",
        "# timeout = 600  # seconds allowed for the unmutated suite, the coverage marker run and "
        "each",
        "# mutant; left unset, the first two get 600 and gdmutant derives each mutant's limit from",
        "# the baseline run itself, multiplying the tests' own time and not the framework startup",
        "# require-clean = true  # refuse to run on an uncommitted source file "
        "(default: warn only)",
        "# allow-failing-tests = true  # run despite failing tests in the unmutated suite; they "
        "are left out and listed",
        '# exclude = ["*_generated.gd", "*/vendor/*"]  # globs to skip when expanding a directory',
        '# exclude-tests = ["slow_test"]  # tests to leave out of every run (gdunit4 only)',
        "",
        "# These need --trust-config: they say what gdmutant reads (project) or runs (command,",
        "# godot), and .gdmutant.toml may not be a file you wrote yourself. The one exception is",
        "# a project naming this file's own folder, which needs no trust:",
        '# project = "."',
        '# command = "godot --headless --script res://tests/run_tests.gd"',
        '# godot = "/path/to/godot"',
        "",
    ]
    return "\n".join(lines)


def _write_init_config(directory: Path | None = None, *, force: bool = False) -> int:
    """Write a starter `.gdmutant.toml` under `directory` (default: the current directory),
    auto-detecting the runner from an installed gdUnit4/GUT addon (see `_detect_runner`) and
    documenting every other `_CONFIG_KEY_TO_DEST` key as a commented example (see
    `_scaffold_config_text`), so a user does not hand-write the file. Refuses to overwrite an
    existing `.gdmutant.toml` unless `force` is set — silently clobbering a hand-tuned config is
    the one genuinely destructive way this command can go wrong. Returns 0, or 2 if the file
    exists without `--force`, or can't be written.
    """
    base = directory if directory is not None else Path()
    path = base / _CONFIG_FILENAME
    if path.exists() and not force:
        print(
            f"error: {path} already exists, not overwriting it (pass --force to overwrite)",
            file=sys.stderr,
        )
        return 2
    runner = _detect_runner(base)
    try:
        path.write_text(_scaffold_config_text(runner), encoding="utf-8")
    except OSError as error:
        print(f"error: cannot write {path}: {error}", file=sys.stderr)
        return 2
    print(f"Wrote {path}")
    if runner is not None:
        print(f"Detected the {runner} addon under {base / 'addons'}; runner is set in {path.name}.")
    else:
        print(
            f"No gdUnit4 or GUT addon found under {base / 'addons'}; set 'runner' in {path.name} "
            "yourself, or pass --runner on the command line."
        )
    return 0


#: Every one of these is a `run` flag's default, named once so `build_parser`'s
#: `add_argument(default=...)` and `main`'s `--dry-run` "ignored flags" note (hundreds of lines
#: apart) read the same value instead of each spelling out the same literal on its own, which
#: could silently drift apart. This is a plain value, never derived from a live `ArgumentParser`
#: (e.g. `parser.get_default(...)`): `main()` can reparse `args` from a second, config-seeded
#: `build_parser(config)` call without reassigning `parser` (the `--trust-config` path), so a
#: parser-derived default could read a stale value for a trust-required key. `--godot` is one
#: (see `_TRUST_REQUIRED_CONFIG_KEYS`); a plain constant, unlike a config value, cannot go stale.
_COVERAGE_ANALYSIS_DEFAULT = CoverageAnalysis.OFF.value
_GODOT_DEFAULT = "godot"
_TESTS_DEFAULT = "res://test"
_PROGRESS_DEFAULT = "auto"


def build_parser(config: dict[str, object] | None = None) -> argparse.ArgumentParser:
    """Build the `run`/`example`/`init` subcommand parser, seeding `run`'s flag defaults from
    `config` (an already-validated `.gdmutant.toml`, or `None`) so an explicit CLI flag still
    overrides it."""
    parser = argparse.ArgumentParser(
        prog="gdmutant",
        description="Mutation testing for GDScript (and, in time, other languages).",
        # Raw, so the two lines below break where written and `run --help` never wraps in half.
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Run options: gdmutant run --help\n"
        "First time here? The README Quickstart: https://github.com/kphutt/gdmutant#quickstart",
    )
    parser.add_argument("--version", action="version", version=f"gdmutant {__version__}")
    sub = parser.add_subparsers(dest="command")
    run_parser = sub.add_parser("run", help="mutate GDScript files and report survivors")
    run_parser.add_argument(
        "source",
        nargs="+",
        metavar="path",
        help="one or more .gd files or directories to mutate (a directory mutates every .gd under "
        "it, recursively, excluding addons/ and dot-dirs)",
    )
    run_parser.add_argument("--project", help="the Godot project dir (default: the source's dir)")
    run_parser.add_argument(
        "--runner",
        choices=("gdunit4", "gut", "command"),
        # No `default=`, deliberately: which runner to use is not something gdmutant should guess
        # at silently. `argparse`'s own `required=True` isn't the fix here — it enforces the flag
        # was typed on THIS invocation regardless of anything `set_defaults` supplied, which would
        # break `.gdmutant.toml`'s `runner` key (a project's own persisted, explicit choice) the
        # same way it breaks an explicit CLI flag. `main` checks for `None` itself instead, so a
        # config-supplied value still counts as having said which one, and only a run with
        # genuinely nothing set anywhere is refused.
        help="test runner: gdunit4 or gut (both JUnit XML) or command (any harness, by exit code). "
        "Required, no default. Set it here or once in .gdmutant.toml",
    )
    run_parser.add_argument(
        "--command",
        dest="test_command",  # not "command": that dest holds the subcommand name ("run")
        help="test command for --runner command (exit 0 = pass), e.g. "
        "'godot --headless --script res://tests/run_tests.gd'",
    )
    run_parser.add_argument(
        "--godot", default=_GODOT_DEFAULT, help="the Godot executable (default: godot)"
    )
    run_parser.add_argument(
        "--progress",
        choices=("auto", "plain", "none"),
        default=_PROGRESS_DEFAULT,
        dest="progress_style",
        help="how much the run says about itself while it works: auto (a heartbeat every 3s on a "
        "terminal, rarer in a log or CI), plain (the rarer cadence always), or none (nothing at "
        "all: no heartbeat, no per-mutant line, no plan or closing line, and not the 'preparing "
        "the project' / 'running the baseline suite' notices either, so a slow first run is "
        "silent). The summary and the report are unaffected either way. (default: auto)",
    )
    run_parser.add_argument(
        "--tests",
        default=_TESTS_DEFAULT,
        help="the test directory (gdunit4's -a / gut's -gdir) (default: res://test)",
    )
    run_parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="seconds allowed for the unmutated suite, the coverage marker run and each mutant "
        "(default: 600 for the first two, and derived from the baseline for a mutant)",
    )
    run_parser.add_argument(
        "--json",
        dest="json_path",
        nargs="?",
        const=_DEFAULT_REPORT,
        default=None,
        help="write the mutation-testing-elements JSON report here (use - for stdout; bare "
        "--json defaults to a timestamped filename)",
    )
    run_parser.add_argument(
        "--html",
        dest="html_path",
        nargs="?",
        const=_DEFAULT_REPORT,
        default=None,
        help="write a ready-to-open HTML report here: one self-contained file (no network "
        "needed) showing each survivor on its own source line, with the gap explained (bare "
        "--html defaults to a timestamped filename)",
    )
    run_parser.add_argument(
        "--require-clean",
        action="store_true",
        help="refuse to run if the source file has uncommitted git changes (default: warn only)",
    )
    run_parser.add_argument(
        "--no-require-clean",
        dest="require_clean",
        action="store_false",
        help="allow running even if the source file has uncommitted git changes",
    )
    run_parser.add_argument(
        "--allow-failing-tests",
        action="store_true",
        help="run even when the unmutated suite has failing tests. It runs that suite twice, and a "
        "mutant counts as caught only when a test that passed both times now fails; "
        "the failing tests are left out and listed (gdunit4 and gut only; default: refuse)",
    )
    run_parser.add_argument(
        "--no-allow-failing-tests",
        dest="allow_failing_tests",
        action="store_false",
        help="refuse a red unmutated suite, even if .gdmutant.toml sets allow-failing-tests",
    )
    run_parser.add_argument(
        "--trust-config",
        action="store_true",
        help=f"act on the keys in {_CONFIG_FILENAME} that gdmutant will not otherwise trust "
        f"({', '.join(_TRUST_REQUIRED_CONFIG_KEYS)}). Without this they are refused, because that "
        "file comes from the project directory and a project you did not write could point them "
        "at anything.",
    )
    run_parser.add_argument(
        "--exclude",
        action="append",
        metavar="glob",
        help="glob of files to skip when expanding a directory (repeatable; matched against each "
        "path and its filename). An explicitly named file is never excluded. Combines with any "
        "'exclude' list in .gdmutant.toml.",
    )
    run_parser.add_argument(
        "--exclude-tests",
        action="append",
        metavar="entry",
        help="a test to leave out of the run, as gdunit4's -i takes it: a suite name, part of a "
        "suite's res:// path, or suite:test for one test (repeatable; --runner gdunit4 only). "
        "Combines with any 'exclude-tests' list in .gdmutant.toml.",
    )
    run_parser.add_argument(
        "--since",
        metavar="ref",
        help="only mutate lines changed since this git ref (e.g. main, HEAD~1): the per-PR "
        "diff-scoped mode; a much faster, gate-able signal than a whole-file run",
    )
    run_parser.add_argument(
        "--shard",
        metavar="k/n",
        help="run only the k-th of n slices of the mutants (1 <= k <= n, for example 2/4), so n "
        "machines can split one run with nothing passed between them. Mutants are sorted and dealt "
        "out round-robin, after --since and every other filter, so each one is in exactly one "
        "slice, and slices differ in size by at most one. Each machine runs its own baseline, "
        "and its own coverage analysis unless it is given --load-baseline, writes its own report, "
        "and its score and counts cover only its slice. A --resume journal belongs to one slice",
    )
    run_parser.add_argument(
        "--save-baseline",
        metavar="FILE",
        help="run the unmutated baseline, and coverage analysis's marker run when it is on, over "
        "every mutant of the run, save what they found in FILE, and stop: no mutant runs and no "
        "report is written. The baseline runs in an isolated copy of the project, as under --jobs. "
        "Cannot be combined with --shard, --load-baseline, --resume, --json, --html or --report",
    )
    run_parser.add_argument(
        "--load-baseline",
        metavar="FILE",
        help="take the coverage map from FILE, which --save-baseline wrote, instead of running "
        "coverage analysis's marker run, so n --shard slices pay for it once. The unmutated "
        "baseline still runs and must pass. FILE is refused (exit 2) if that baseline ran a "
        "different number of tests, or FILE was written by another gdmutant version, for "
        "different sources, with a script or shader in the project changed since (tests "
        "included; scenes, resources, project.godot and other files are not checked), or under "
        "different --runner, --tests, --godot, --command, --coverage-analysis, --exclude-tests or "
        "--since settings, or with another Godot version",
    )
    run_parser.add_argument(
        "--jobs",
        "-j",
        metavar="N",
        default="1",
        help="evaluate N mutants in parallel, each on its own copy of the project (default: 1 = "
        "serial), for a faster run with the same verdicts: process isolation, and a per-mutant "
        "budget that does not depend on N, so N hanging mutants cost one budget between them "
        "rather than N. The unmutated baseline runs in an isolated copy too, so a suite that "
        "needs files in your real user:// that no test creates is refused with a message saying "
        "so, instead of being scored wrongly: make the suite create them, or pass --jobs 1. "
        "Bounded by your cores/RAM and disk: each worker gets a full copy of the project except "
        "every .git and any link that can't be followed. Pass "
        "'auto' instead of a number to "
        "pick a worker count from your CPU count and hold off starting another worker while the "
        "system is already under load (POSIX only, via the load average make -l uses; always "
        "starts the fixed count immediately on Windows, which has no such signal).",
    )
    run_parser.add_argument(
        "--godot-file-logging",
        action="store_true",
        help="under --jobs, let each worker's Godot write its log file (user://logs/godot.log). "
        "Off by default: a mutant that loops forever printing an error can grow that file until "
        "the disk is full, and a finished run deletes each worker's user:// anyway. Turn it on to "
        "read a worker's log while the run is still going. A --jobs 1 run uses your project's own "
        "setting.",
    )
    run_parser.add_argument(
        "--report",
        action="append",
        choices=("step-summary",),
        metavar="KIND",
        help="emit an extra report (repeatable). 'step-summary' renders the surviving mutants and "
        "their explanations as Markdown to the GitHub Actions job summary ($GITHUB_STEP_SUMMARY) "
        "when it's set, and to stdout otherwise. Falling back to stdout while --json - is also "
        "streaming there is refused up front, since neither document survives being mixed with the "
        "other. With --since it lists at most 7 survivors per changed file, then counts the rest.",
    )
    run_parser.add_argument(
        "--coverage-analysis",
        choices=tuple(mode.value for mode in CoverageAnalysis),
        default=_COVERAGE_ANALYSIS_DEFAULT,
        help="find which tests reach each mutant before running any: off (default: every mutant "
        "runs the whole suite), all (run the suite once on a marked copy of the project, and "
        "report a mutant whose line no test reached as 'no coverage' without running it. It is "
        "scored like a survivor, so the score does not move), or per-file (that, and every other "
        "mutant runs only the test files that reach it, which is the one that saves real time). "
        "per-file runs the suite twice up front, the second time with the files in reverse order, "
        "and needs --runner gdunit4 or gut. Needs --godot, whatever the runner",
    )
    run_parser.add_argument(
        "--coverage-self-check",
        default=str(SELF_CHECK_SAMPLE),
        metavar="N|all",
        help="how many mutants coverage analysis decided are also run against the whole suite, to "
        f"confirm it was right about them (default: {SELF_CHECK_SAMPLE} of each kind, and 0 "
        "counts as 1). 'all' checks every one, which is the two-sided equivalence check and costs a whole-suite run "
        "per mutant. Ignored with --coverage-analysis off",
    )
    run_parser.add_argument(
        "--resume",
        metavar="FILE",
        help="record each verdict in FILE as it lands, and skip every mutant FILE already has a "
        "verdict for. Run the same command again after a run stops part way, and it picks up "
        "where that one stopped (the unmutated baseline still runs first). FILE is refused if "
        "it was written for different sources, a script or shader in the project has changed "
        "since FILE was written (scenes, resources, project.godot and other files are not "
        "checked), or a setting that can change a verdict differs; --jobs may differ. Delete FILE "
        "to start over",
    )
    run_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="list the mutants without running any tests (no Godot needed)",
    )
    # Config values seed the run subparser's defaults, so an explicit CLI flag still overrides them
    # (argparse precedence: passed value > set_defaults > add_argument default). `exclude`
    # is the exception: it's resolved in main() as config + CLI (additive, like every mutation
    # tool's exclude list), so it must NOT seed the append-action default here.
    if config:
        run_parser.set_defaults(
            **{k: v for k, v in config.items() if k not in ("exclude", "exclude_tests")}
        )
    example_parser = sub.add_parser(
        "example",
        help="write a small bundled .gd file to try --dry-run on, with no project of your own yet",
    )
    example_parser.add_argument(
        "dest",
        nargs="?",
        default=None,
        metavar="path",
        help=f"where to write it: a file path, or a directory to write {_EXAMPLE_NAME} into "
        f"(default: ./{_EXAMPLE_NAME})",
    )
    merge_parser = sub.add_parser(
        "merge-reports",
        help="merge the JSON reports of every --shard k/n slice into the report of the whole run",
        description="Merge the --json reports of the n slices of one --shard run into the report "
        "an unsharded run of the same mutants gives, and print the whole run's score. The reports "
        "are refused (exit 2), with every problem named, unless there is exactly one for each k "
        "from 1 to n, all written by this gdmutant version, of the same sources, under the same "
        "settings (--shard aside), with no mutant in two of them and none missing.",
    )
    merge_parser.add_argument(
        "reports",
        nargs="+",
        metavar="report",
        help="the JSON report each slice's --shard run wrote with --json",
    )
    merge_parser.add_argument(
        "--json",
        dest="json_path",
        help="write the merged mutation-testing-elements JSON report here (use - for stdout)",
    )
    merge_parser.add_argument(
        "--html",
        dest="html_path",
        help="write the merged report as one self-contained HTML file here",
    )
    init_parser = sub.add_parser(
        "init",
        help=f"scaffold a starter {_CONFIG_FILENAME} in the current directory",
    )
    init_parser.add_argument(
        "--force",
        action="store_true",
        help=f"overwrite an existing {_CONFIG_FILENAME} (default: refuse, so a tuned config is "
        "never silently clobbered)",
    )
    return parser


def _force_utf8(stream: object) -> None:
    """Reconfigure a text stream to UTF-8 so the CLI's Unicode output prints on Windows, whose
    console defaults to cp1252 and raises ``UnicodeEncodeError`` mid-print. Found running the
    gdUnit4 dogfood on Windows: every mutant generated fine, but the run died on *output*.
    ``errors="replace"`` degrades a stray glyph to ``?`` instead of crashing. Reached via
    ``getattr`` because ``reconfigure`` is on ``TextIOWrapper``, not the ``TextIO`` type of
    ``sys.stdout`` (a direct call fails mypy); a stream without it, or that errors, is skipped."""
    reconfigure = getattr(stream, "reconfigure", None)
    if reconfigure is None:
        return
    with contextlib.suppress(ValueError, OSError):
        reconfigure(encoding="utf-8", errors="replace")


_MSYS_DRIVE_RE = re.compile(r"^/([A-Za-z])/(.*)$")

#: One word of a Windows ``--command``: a word in single quotes, or a run of plain characters and
#: double-quoted stretches (``--path="C:/My Game"``). A single quote inside a word is just a
#: character, as in ``D:\\Games\\O'Brien``.
_WINDOWS_WORD_RE = re.compile(r"""(?:'([^']*)'|(?!')((?:"[^"]*"|[^ \t\r\n"])+))(?=[ \t\r\n]|$)""")

#: What separates words, as in ``shlex``. A folder name may hold any other kind of space.
_WORD_BREAKS = " \t\r\n"


def _split_command(command: str) -> list[str]:
    """Split a ``--command`` string into an argv list, honouring the host OS's path syntax.

    Default ``shlex.split`` runs in POSIX mode, where a backslash is an *escape* — so on Windows an
    unquoted native path like ``C:\\Godot\\godot.exe`` loses its separators (``C:Godotgodot.exe``)
    and the runner is "not found" (a known path parsing bug). On Windows a backslash is kept as it
    is, and double quotes work anywhere in a word. That means ``\\"`` is not an escape: a word that
    needs a literal double quote goes in single quotes, as in ``'--json={"a":1}'``.
    ``shlex``'s non-POSIX mode does only the first half: it split ``--path="C:/My Game"`` at the
    space and left the quotes in. Unbalanced quotes raise ``ValueError`` on every host, so the
    caller's clean exit-2 for that case is the same.

    An MSYS/Git-Bash drive path (``/c/Godot/godot.exe``, common when invoking from Git Bash) is
    then rewritten to Windows form (``C:\\Godot\\godot.exe``), because the host runs the command via
    `CreateProcess` (never a shell), which cannot resolve it.

    A dedicated Windows lexer (``mslex``/``oslex``) is deliberately *not* used: it solves only the
    lexing half, not the MSYS path rewrite, so it wouldn't remove this helper — and it would add a
    dependency to a repo heading public. POSIX hosts keep the standard, correct default.
    """
    if os.name != "nt":
        return shlex.split(command)
    words: list[str] = []
    rest = command.strip(_WORD_BREAKS)
    while rest:
        match = _WINDOWS_WORD_RE.match(rest)
        if match is None:
            raise ValueError("No closing quotation, or text right after a closing single quote")
        single_quoted, plain = match.groups()
        words.append(
            _windows_drive_path(plain.replace('"', "") if single_quoted is None else single_quoted)
        )
        rest = rest[match.end() :].lstrip(_WORD_BREAKS)
    return words


def _windows_drive_path(token: str) -> str:
    drive = _MSYS_DRIVE_RE.match(token)
    if drive:
        token = f"{drive.group(1).upper()}:\\" + drive.group(2).replace("/", "\\")
    return token


def merge_reports(paths: Sequence[str], json_path: str | None, html_path: str | None) -> int:
    """Merge the ``--shard`` slices' reports at `paths` (`engine.merge`) and write the result.

    Returns 0 once written, or 2 when there is nowhere to write it, a target cannot be written, or
    the reports are refused, in which case every problem is printed. Nothing is written then: a
    merged report of a partial set would carry a score for a run that never happened. A merge has
    no project, so the HTML page names each file as the reports do."""
    if json_path is None and html_path is None:
        print("error: merge-reports needs --json or --html, or both", file=sys.stderr)
        return 2
    for problem in (
        _report_path_problem(json_path, "--json", stdout_ok=True),
        _report_path_problem(html_path, "--html", stdout_ok=False),
    ):
        if problem is not None:
            print(f"error: {problem}", file=sys.stderr)
            return 2
    try:
        merged = merge(paths, __version__)
    except MergeRefused as refused:
        print("error: the reports cannot be merged:", file=sys.stderr)
        for problem in refused.problems:
            print(f"  {problem}", file=sys.stderr)
        return 2
    print(summary(merged, len(paths)), file=sys.stderr if json_path == "-" else sys.stdout)
    return _write_reports(merged, json_path, html_path, None)


def _verdict_settings(
    args: argparse.Namespace,
    shard: Shard | None,
    changed: dict[str, set[int]] | None,
    project_dir: str,
    exclude_tests: list[str],
    *,
    measure_godot: bool,
) -> dict[str, str]:
    """Whatever can change a verdict, so a journal is resumed only under the same, a saved
    baseline is loaded only under the same (less three, see `main`), and slices are merged only
    when they ran under the same (less the slice itself, see `_shard_report_parts`).

    Asking Godot its version starts a process. `measure_godot=False` skips that, for a caller
    that drops the answer anyway (a slice's report leaves the version out), so a run that boots
    nothing else boots nothing at all. Required, not defaulted: each caller has to decide."""
    return {
        "runner": args.runner,
        "tests": args.tests,
        "godot": args.godot,
        # Only when Godot runs at all: `--runner command` users may not have one.
        "godot-version": _godot_version(args.godot, project_dir)
        if measure_godot
        and (args.resume, args.save_baseline, args.load_baseline) != (None, None, None)
        and (args.runner != "command" or args.coverage_analysis != "off")
        else "not used",
        "command": args.test_command or "",
        "timeout": str(args.timeout),
        # One journal per slice: another slice's verdicts are not this run's mutants.
        "shard": "none" if shard is None else str(shard),
        "coverage-analysis": args.coverage_analysis,
        "coverage-self-check": args.coverage_self_check,
        "exclude-tests": json.dumps(exclude_tests),
        "allow-failing-tests": "true" if args.allow_failing_tests else "false",
        "since": json.dumps(
            None
            if changed is None
            else {source_key(f, project_dir): sorted(ls) for f, ls in changed.items()},
            sort_keys=True,
        ),
    }


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI (`_main`) and return its exit code. Ctrl-C, or a signal that asks gdmutant to
    stop, ends it with one line instead of a traceback, and 128 plus the signal's number."""
    with stop_like_ctrl_c() as arrived:
        try:
            return _main(argv)
        except KeyboardInterrupt:
            by = arrived[0] if arrived else signal.SIGINT
            with contextlib.suppress(OSError, ValueError):  # the terminal may be gone
                print(f"error: stopped by {by.name} before it finished", file=sys.stderr)
            _drop_lost_output()
            return 128 + by


def _drop_lost_output() -> None:
    """Send what a closed terminal can no longer take to nowhere. Python writes it once more as it
    exits, and when that fails it ends with 120 whatever `main` returned. See the note on SIGPIPE,
    https://docs.python.org/3/library/signal.html#note-on-sigpipe"""
    # Python has None for a stream that was closed before gdmutant started.
    for stream in filter(None, (sys.stdout, sys.stderr)):
        try:
            stream.flush()
        except (OSError, ValueError):
            with contextlib.suppress(OSError, ValueError), open(os.devnull, "wb") as nowhere:
                os.dup2(nowhere.fileno(), stream.fileno())


def _main(argv: Sequence[str] | None) -> int:
    """Run the CLI end to end (config, argument parsing, dispatch to the `run`/`example`/`init`
    subcommand) and return the process exit code.

    0 on a completed pass (survivors are report output, not a failure, per FG-6.2), 1 if the
    unmutated baseline suite fails, 2 for a setup/usage error (bad config, bad flags, an unreadable
    source, a missing test-runner executable, and so on). No args prints help and returns 0.
    An unrecognized subcommand never reaches this function's own return paths: argparse rejects it
    inside `parser.parse_args`, printing a usage error and raising `SystemExit(2)` directly.
    """
    # Make the CLI's Unicode output survive a Windows cp1252 console (see `_force_utf8`).
    for _stream in (sys.stdout, sys.stderr):
        _force_utf8(_stream)

    # `init` never reads an existing config's *values* -- only whether the file is there at all,
    # which `_write_init_config` checks for itself -- so it must not be blocked by one that fails
    # to load. That's the main reason someone would reach for `init --force` in the first place: a
    # `.gdmutant.toml` broken enough to need regenerating. Parse once with config=None first (that
    # only affects `run`'s seeded defaults, not `init`'s own args or validity) to find out which
    # subcommand this is before deciding whether a broken config is fatal.
    peek_args = build_parser(None).parse_args(argv)
    if peek_args.command == "init":
        return _write_init_config(force=peek_args.force)
    if peek_args.command == "merge-reports":
        # Reads only the reports it is given, so a project's config has nothing to say to it.
        return merge_reports(peek_args.reports, peek_args.json_path, peek_args.html_path)

    config = _load_config()
    if config is None:
        return 2  # a malformed/invalid .gdmutant.toml is a setup error
    # Parse first with the trust-required keys withheld, so nothing the config file says can pick
    # what runs or what gdmutant reads/copies before the user has had a chance to vouch for it.
    # Only once --trust-config is seen on the command line are they parsed back in.
    # The file is read from `_CONFIG_FILENAME`, a path relative to the working directory, so its
    # folder is the working directory itself (tests point it at a temporary file instead).
    untrusted_keys = _untrusted_config_keys(config, Path(_CONFIG_FILENAME).parent, Path.cwd())
    parser = build_parser(_without_untrusted_keys(config) if untrusted_keys else config)
    args = parser.parse_args(argv)
    if args.command == "example":
        return _write_example(args.dest)
    if args.command == "run":
        if untrusted_keys:
            # The file sets a trust-required key — that alone needs the user's say-so, whether or
            # not they also happen to pass the same key as a flag themselves. (An earlier version
            # only refused when the file and the command line disagreed, which meant the one case
            # it was supposed to make easy — a project's own config setting `command`/`godot` once,
            # so nobody retypes it — still needed --trust-config every time, same as now; the
            # exception bought nothing and was one more thing to explain.)
            if not args.trust_config:
                print(_untrusted_config_message(untrusted_keys), file=sys.stderr)
                return 2
            args = build_parser(config).parse_args(argv)
        # Resolve a bare --json/--html (no path given) into a real, timestamped filename now, once,
        # before anything else reads args.json_path/args.html_path (the --dry-run "ignored flags"
        # note included) — every reader downstream sees a plain path or None, never the sentinel.
        args.json_path, args.html_path = _resolve_default_report_paths(
            args.json_path, args.html_path, args.source
        )
        args.jobs, args.jobs_auto = _resolve_jobs(args.jobs)
        if args.jobs is None:
            print("error: --jobs must be a positive integer or 'auto'", file=sys.stderr)
            return 2
        shard: Shard | None = None
        if args.shard is not None:
            shard = parse_shard(args.shard)
            if shard is None:
                print(f"error: {SHARD_USAGE}", file=sys.stderr)
                return 2
        if args.save_baseline is not None:
            # A saved baseline is for every slice and runs no mutant, so a flag that picks a slice,
            # loads another file, resumes mutant verdicts or writes a report of them has nothing to
            # act on. Refused rather than ignored, since each one asks for something this run will
            # not do.
            clashing = [
                flag
                for flag, value in (
                    ("--shard", args.shard),
                    ("--load-baseline", args.load_baseline),
                    ("--resume", args.resume),
                    ("--json", args.json_path),
                    ("--html", args.html_path),
                    ("--report", args.report),
                )
                if value is not None
            ]
            if clashing:
                print(
                    "error: --save-baseline runs no mutant, so it cannot be combined with "
                    f"{', '.join(clashing)}",
                    file=sys.stderr,
                )
                return 2
        # Excludes are additive: any .gdmutant.toml `exclude` list plus every --exclude on the CLI
        # (both narrow a directory target; neither can drop an explicitly named file).
        config_exclude = config.get("exclude")
        exclude = list(config_exclude) if isinstance(config_exclude, list) else []
        if args.exclude:
            exclude += args.exclude
        files = _expand_sources(args.source, exclude)
        if files is None:
            return 2
        # Additive like `exclude`. `_load_config` has already checked the config's entries.
        config_tests = config.get("exclude_tests")
        exclude_tests = list(config_tests) if isinstance(config_tests, list) else []
        if (bad := _misread_exclusion(args.exclude_tests or [])) is not None:
            print(f"error: --exclude-tests entry {bad!r} {_MISREAD_EXCLUSION}", file=sys.stderr)
            return 2
        exclude_tests += args.exclude_tests or []
        # Resilience: a file discovered by expanding a *directory* that gdtoolkit can't
        # parse is skipped with a warning and the rest are mutated — one odd file (a grammar gap on
        # real GDScript) shouldn't zero out a whole directory run. A file named *explicitly* stays
        # strict, at any count: it's never dropped here, so its parse error exits 2 downstream —
        # a direct request that fails must never be silent (count alone can't tell the two apart).
        explicit = {str(resolved(raw)) for raw in args.source if not Path(raw).is_dir()}
        discovered = [f for f in files if str(resolved(f)) not in explicit]
        _, unparseable = _drop_unparseable(discovered)
        if unparseable:
            dropped = set(unparseable)
            files = [f for f in files if f not in dropped]
            print(
                f"note: skipped {len(unparseable)} directory file(s) gdtoolkit couldn't parse; "
                f"mutating the other {len(files)}:",
                file=sys.stderr,
            )
            # These came from expanding a directory, not from what was typed, so they follow the
            # reported-path rule (POSIX-normalized) rather than the echo-what-you-typed one.
            for path in unparseable:
                print(f"  {Path(path).as_posix()}", file=sys.stderr)
        if not files:
            print("error: no parseable .gd files in the given path(s)", file=sys.stderr)
            return 2
        # The first flag that needs every machine to name each file the same way, if any.
        shared = next(
            (
                flag
                for flag, value in (
                    ("--shard", shard),
                    ("--save-baseline", args.save_baseline),
                    ("--load-baseline", args.load_baseline),
                )
                if value is not None
            ),
            None,
        )
        if shared is not None:
            # A source outside the project is named by its full path on this machine, which can
            # sort differently on another, so the slices could overlap or leave a mutant out, and
            # a saved coverage map could not find it. Refuse it, as `--jobs` above 1 does.
            shard_project = args.project or _default_project_dir(args.source, files)
            for shard_file in files:
                try:
                    _project_relative(
                        shard_file,
                        shard_project,
                        why=f"{shared} cannot name it the same way on every machine",
                        fix=f"drop {shared}",
                    )
                except SourceOutsideProject as error:
                    print(f"error: {error}", file=sys.stderr)
                    return 2
        # Diff-scoped mode: restrict mutation to lines changed since a base ref. A bad ref
        # is a setup error; no changed lines at all is a clean no-op (exit 0), not a failed run —
        # but a no-op that still reports, so a caller parsing stdout gets an answer rather than
        # silence (`_no_changes_report`).
        changed: dict[str, set[int]] | None = None
        if args.since:
            changed = _changed_lines(args.since, files)
            if changed is None:
                return 2
            if not any(changed.values()):
                print(
                    f"no lines changed since {args.since} in the given path(s): nothing to mutate",
                    file=sys.stderr,
                )
                if args.dry_run:
                    return 0  # --dry-run ignores --json/--html, and has no mutants to list
                no_changes_project = args.project or _default_project_dir(args.source, files)
                return _no_changes_report(
                    files,
                    no_changes_project,
                    args.json_path,
                    args.html_path,
                    step_summary=_wants_step_summary(args.report),
                    shard=shard,
                    # A slice's report says what it ran under, as a slice that ran mutants does,
                    # so its slices still merge. A whole run's report has no such details.
                    settings=None
                    if shard is None
                    else _verdict_settings(
                        args,
                        shard,
                        changed,
                        no_changes_project,
                        exclude_tests,
                        # The report drops the version, and this path must boot nothing.
                        measure_godot=False,
                    ),
                )
        if args.dry_run:
            ignored = [
                flag
                for flag, value, default in (
                    # Under --shard the project decides how files are named, and so the slice.
                    ("--project", args.project if shard is None else None, None),
                    # --runner has no `default=` (see the argparse definition above), so
                    # comparing against `None` here means: worth naming as ignored only when
                    # the caller actually set it to something (--dry-run never runs a test
                    # suite, so it never needs to know which one).
                    ("--runner", args.runner, None),
                    ("--command", args.test_command, None),
                    ("--godot", args.godot, _GODOT_DEFAULT),
                    ("--tests", args.tests, _TESTS_DEFAULT),
                    ("--timeout", args.timeout, None),
                    ("--require-clean", args.require_clean, False),
                    ("--allow-failing-tests", args.allow_failing_tests, False),
                    ("--json", args.json_path, None),
                    ("--html", args.html_path, None),
                    ("--report", args.report, None),
                    ("--progress", args.progress_style, _PROGRESS_DEFAULT),
                    ("--coverage-analysis", args.coverage_analysis, _COVERAGE_ANALYSIS_DEFAULT),
                    ("--coverage-self-check", args.coverage_self_check, str(SELF_CHECK_SAMPLE)),
                    ("--exclude-tests", exclude_tests, []),
                    ("--resume", args.resume, None),
                    ("--save-baseline", args.save_baseline, None),
                    ("--load-baseline", args.load_baseline, None),
                )
                if value != default
            ]
            if ignored:
                print(
                    f"note: --dry-run runs no tests, so {', '.join(ignored)} "
                    f"{'is' if len(ignored) == 1 else 'are'} ignored",
                    file=sys.stderr,
                )
            dry_adapter: Adapter | None = None
            dry_count: _ShardCount | None = None
            if shard is not None:
                dry_sources: dict[str, str] = {}
                for gd_file in files:
                    text = _load_gdscript(gd_file)
                    if text is None:
                        return 2
                    dry_sources[str(Path(gd_file))] = text
                dry_adapter, dry_count = _shard_scoped(
                    _adapter(changed, False),
                    dry_sources,
                    args.project or _default_project_dir(args.source, files),
                    shard,
                )
            for index, gd_file in enumerate(files):
                if index:
                    print()  # blank line between files
                only = changed.get(str(resolved(gd_file))) if changed is not None else None
                rc = list_mutants(gd_file, only_lines=only, adapter=dry_adapter)
                if rc != 0:
                    return rc
            if dry_count is not None:
                print()
                print(dry_count.note())
            return 0
        try:
            self_check = _self_check_size(args.coverage_self_check)
        except ValueError:
            print(
                "error: --coverage-self-check takes a whole number of mutants, or 'all'",
                file=sys.stderr,
            )
            return 2
        if args.coverage_analysis == CoverageAnalysis.PER_FILE.value and args.runner == "command":
            # An exit code cannot say which tests ran, so a command harness has to opt in to a
            # contract of its own before gdmutant may run fewer tests against it
            # (docs/decisions/0017, step 4). Refusing is the honest answer: quietly running the
            # whole suite would look exactly like selection working.
            print(
                "error: --coverage-analysis per-file needs --runner gdunit4 or gut. An exit code "
                "cannot say which tests ran, so gdmutant cannot tell which test files a custom "
                "--command actually ran. Use --coverage-analysis all, which works with every "
                "runner",
                file=sys.stderr,
            )
            return 2
        if args.runner is None:
            print(
                "error: --runner is required (gdunit4, gut, or command). Pass it on the command "
                "line, or set 'runner' once in .gdmutant.toml",
                file=sys.stderr,
            )
            return 2
        # What `--allow-failing-tests` cannot be combined with here (ADR-0032), or None.
        clash = next(
            (
                why
                for why, hit in (
                    (
                        "--runner command (an exit code has no per-test names)",
                        args.runner == "command",
                    ),
                    (
                        "--coverage-analysis other than off",
                        args.coverage_analysis != CoverageAnalysis.OFF.value,
                    ),
                    ("--shard", args.shard is not None),
                    ("--save-baseline", args.save_baseline is not None),
                    ("--load-baseline", args.load_baseline is not None),
                )
                if hit
            ),
            None,
        )
        if args.allow_failing_tests and clash is not None:
            print(f"error: --allow-failing-tests cannot be combined with {clash}", file=sys.stderr)
            return 2
        project_dir = args.project or _default_project_dir(args.source, files)
        # The runner's own timeout is the *baseline* budget (the loop derives per-mutant budgets
        # from the baseline's wall-clock); without an explicit --timeout it falls back to the
        # historical default so a legitimately slow baseline still completes.
        baseline_timeout = DEFAULT_TIMEOUT if args.timeout is None else args.timeout
        runner: Runner
        started = [(args.godot, "with --godot")]
        if args.exclude_tests and args.runner != "gdunit4":
            print(
                f"error: --exclude-tests needs --runner gdunit4 (got {args.runner})",
                file=sys.stderr,
            )
            return 2
        if exclude_tests and args.runner != "gdunit4":
            # Only the config's list is left here, and a config can't be cleared from the CLI.
            print(
                f"note: ignoring exclude-tests from {_CONFIG_FILENAME}: --runner {args.runner} "
                "can't leave tests out",
                file=sys.stderr,
            )
        if args.runner == "command":
            # Split OS-aware (see `_split_command`), then require a non-empty result: this rejects a
            # missing --command AND a whitespace-only one (which would otherwise become `[]` -> a
            # confusing subprocess IndexError deep in the run). A command that can't be split raises
            # ValueError — surface it as a clean exit-2, not a raw traceback, like every other
            # bad-input case here.
            try:
                test_command = _split_command(args.test_command) if args.test_command else []
            except ValueError as error:
                print(f"error: could not parse --command: {error}", file=sys.stderr)
                return 2
            if not test_command:
                print("error: --runner command requires a non-empty --command", file=sys.stderr)
                return 2
            runner = CommandRunner(command=test_command, timeout=baseline_timeout)
            if args.coverage_analysis == CoverageAnalysis.OFF.value:
                started = []  # only the marker run starts Godot here
            started.append((test_command[0], "in --command"))
            # The JUnit runners warm Godot's import cache themselves (Preparable.prepare, which the
            # engine announces). This mode can't, so an un-imported project gets told up front
            # rather than looking hung for minutes on its very first run.
            notice = _cold_import_notice(project_dir)
            if notice is not None:
                print(notice, file=sys.stderr)
        else:
            if args.test_command:
                # --command only applies to --runner command; flag it rather than silently drop it.
                print("note: --command is ignored unless --runner command is set", file=sys.stderr)
            # gdunit4 and gut are peer JUnit adapters over one contract (docs/decisions/0011); each
            # owns its own default report layout internally, with no flag or config key left to
            # override it — each dataclass's own field default applies.
            if args.runner == "gut":
                runner = GutRunner(
                    test_dir=args.tests,
                    godot=args.godot,
                    timeout=baseline_timeout,
                )
            else:
                runner = GdUnit4Runner(
                    test_path=args.tests,
                    godot=args.godot,
                    timeout=baseline_timeout,
                    exclude_tests=tuple(exclude_tests),
                    keep_going=args.allow_failing_tests,
                )
                for entry in _unmatched_exclusions(project_dir, args.tests, exclude_tests):
                    print(
                        f"warning: --exclude-tests entry {entry!r} matches no test file under "
                        f"{args.tests}, so it leaves nothing out",
                        file=sys.stderr,
                    )
        progress_style = _resolve_progress_style(args.progress_style)
        coverage = CoverageAnalysis(args.coverage_analysis)
        for program, pass_it_in in started:
            warning = _other_program_warning(program, pass_it_in)
            if warning is not None:
                print(warning, file=sys.stderr)
        # Coverage analysis runs Godot once to register its recorder in the marked copy, with
        # every runner, so it takes the executable from --godot even under --runner command.
        marker = GDScriptMarker(godot=args.godot)
        resume_settings = _verdict_settings(
            args, shard, changed, project_dir, exclude_tests, measure_godot=True
        )
        # What a saved baseline must match: the journal's settings, less the three a slice may set
        # for itself. Which slice it is, `--timeout` (each slice measures its own budget from its
        # own baseline) and the self-check sample (each slice samples its own mutants).
        baseline_settings = {
            name: value
            for name, value in resume_settings.items()
            if name not in ("shard", "timeout", "coverage-self-check")
        }
        if args.save_baseline is not None:
            return save_baseline(
                files,
                project_dir,
                runner,
                args.save_baseline,
                changed=changed,
                progress_style=progress_style,
                coverage=coverage,
                marker=marker,
                godot_file_logging=args.godot_file_logging,
                baseline_settings=baseline_settings,
            )
        common = {
            "timeout": args.timeout,
            "json_path": args.json_path,
            "html_path": args.html_path,
            "require_clean": args.require_clean,
            "allow_failing_tests": args.allow_failing_tests,
            "offer_allow_failing": not args.allow_failing_tests and clash is None,
            "changed": changed,
            "jobs": args.jobs,
            "jobs_auto": args.jobs_auto,
            "godot_file_logging": args.godot_file_logging,
            "step_summary": _wants_step_summary(args.report),
            "progress_style": progress_style,
            "coverage": coverage,
            "self_check": self_check,
            "marker": marker,
            "resume": args.resume,
            "shard": shard,
            "resume_settings": resume_settings,
            "load_baseline": args.load_baseline,
            "baseline_settings": baseline_settings,
        }
        if len(files) == 1:
            return run_mutation(files[0], project_dir, runner, **common)
        return run_mutation_paths(files, project_dir, runner, **common)
    parser.print_help()
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
