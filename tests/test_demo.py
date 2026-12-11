"""The README demo's tape, `demo.yml` that records it, and the README stay in step.

The GIF is meant to show what a newcomer types, so the tape types the README's own commands
(plus a hidden `clear`), and the job runs them in the folder the README quickstart sets up. The
job only reads the repo and uploads the GIF, so its permissions and pins are held here too.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
TAPE = ".github/assets/demo.tape"
_JOB = yaml.safe_load((REPO / ".github/workflows/demo.yml").read_text(encoding="utf-8"))
_STEPS = _JOB["jobs"]["record"]["steps"]
_NAMED = {s["name"]: s for s in _STEPS if "name" in s}


def _tape(command: str) -> list[str]:
    """The arguments of every `command` line in the tape, in order."""
    text = (REPO / TAPE).read_text(encoding="utf-8")
    return re.findall(rf"^{command} (.+)$", text, re.M)


def _readme() -> tuple[str, list[str]]:
    text = (REPO / "README.md").read_text(encoding="utf-8")
    block = re.search(r"^## Quickstart\n.*?^```sh\n(.*?)^```$", text, re.S | re.M)
    assert block, "README.md has no ```sh block under ## Quickstart"
    commands = [re.sub(r"\s+#.*$", "", line) for line in block[1].splitlines() if line.strip()]
    (dry_run,) = re.findall(r"`(gdmutant run [^`]*--dry-run)`", text)
    return dry_run, commands


def test_the_tape_types_the_readme_dry_run_then_the_quickstart_run() -> None:
    dry_run, commands = _readme()
    assert _tape("Type") == [f'"{dry_run}"', '"clear"', f'"{commands[-1]}"']
    # The clear is hidden, so the GIF shows only what a newcomer types.
    tape = (REPO / TAPE).read_text(encoding="utf-8")
    assert re.search(r'^Hide\nType "clear"\nEnter\n(?:Sleep \S+\n)?Show$', tape, re.M)


def test_the_job_records_the_tape_in_the_quickstart_folder() -> None:
    _, commands = _readme()
    setup = _NAMED["Set up the quickstart folder"]["run"].splitlines()
    # The README's install and copy lines, with the clone's folder as the checkout's path. Then
    # gdmutant from the lockfile, hashes checked, in place of the README's PyPI install.
    assert setup == [
        *commands[1:3],
        "uv sync --frozen --no-dev --project gdmutant",
        'echo "$GITHUB_WORKSPACE/gdmutant/.venv/bin" >> "$GITHUB_PATH"',
    ]
    (checkout,) = [s for s in _STEPS if s.get("uses", "").startswith("actions/checkout@")]
    assert checkout["with"] == {"path": "gdmutant", "persist-credentials": False}
    (output,) = _tape("Output")
    # The step fails unless the real run wrote its report and the GIF is not empty, so a run that
    # crashed on camera is not uploaded as the demo.
    assert _NAMED["Record the demo"]["run"].splitlines() == [
        f"vhs gdmutant/{TAPE}",
        "ls gdmutant-report-turn_order-*.html",
        f"test -s {output}",
    ]
    (upload,) = [s for s in _STEPS if s.get("uses", "").startswith("actions/upload-artifact@")]
    assert upload["with"]["path"] == output
    assert upload["with"]["if-no-files-found"] == "error"


def test_the_tape_waits_for_text_the_real_run_prints_when_it_ends() -> None:
    # Without this, the GIF would end mid-run. The wait must name text the run prints, or it never
    # matches and the recording times out (it once waited for the score line, which prints below
    # the survivor list, out of the part of the screen VHS reads).
    (pattern,) = _tape(r"Wait\+Screen@5m")
    waited_for = pattern.strip("/")
    assert waited_for == "Done in"
    source = (REPO / "gdmutant/engine/loop.py").read_text(encoding="utf-8")
    assert f'f"{waited_for} ' in source


def test_the_job_only_reads_and_runs_on_demand() -> None:
    # PyYAML reads the bare `on:` key as True.
    assert _JOB[True] == {"workflow_dispatch": None}
    assert _JOB["permissions"] == {"contents": "read"}
    assert "permissions" not in _JOB["jobs"]["record"]
    assert 0 < _JOB["jobs"]["record"]["timeout-minutes"] <= 30
    for step in _STEPS:
        if "uses" in step:
            assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", step["uses"]), step["uses"]


def test_vhs_is_pinned_by_version_and_checksum() -> None:
    install = _NAMED["Install VHS"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", install["env"]["VHS_VERSION"])
    assert re.fullmatch(r"[0-9a-f]{64}", install["env"]["VHS_SHA256"])
    run = install["run"]
    assert "${VHS_VERSION}" in run
    assert 'echo "${VHS_SHA256}  $RUNNER_TEMP/vhs.tar.gz" | sha256sum --check' in run
    # The check sits between the download and the unpack, and nothing is installed off a pipe.
    lines = run.splitlines()
    fetch, check, unpack = (
        next(i for i, line in enumerate(lines) if line.startswith(word))
        for word in ("curl ", 'echo "${VHS_SHA256}', "tar ")
    )
    assert fetch < check < unpack
    assert [line for line in lines if "|" in line] == [
        'echo "${VHS_SHA256}  $RUNNER_TEMP/vhs.tar.gz" | sha256sum --check'
    ]
