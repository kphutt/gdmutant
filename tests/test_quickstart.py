"""The README quickstart and `quickstart.yml`, the CI job that runs it, stay in step.

The job runs the README's commands on a copy of `corpus/` and checks the survivor the README shows.
A job that ran other commands than the README's would prove nothing about what a newcomer types,
so the first test pins the two together. The rest exec the job's embedded Python, as
test_action_run_step.py does for action.yml, so its checks are tested without CI.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
_JOB = yaml.safe_load((REPO / ".github/workflows/quickstart.yml").read_text(encoding="utf-8"))
_ALL = _JOB["jobs"]["quickstart"]["steps"]
_STEPS = {s["name"]: s for s in _ALL if "name" in s}
_CLONE = "git clone https://github.com/kphutt/gdmutant"


def _readme_commands() -> list[str]:
    text = (REPO / "README.md").read_text(encoding="utf-8")
    block = re.search(r"^## Quickstart\n.*?^```sh\n(.*?)^```$", text, re.S | re.M)
    assert block, "README.md has no ```sh block under ## Quickstart"
    return [re.sub(r"\s+#.*$", "", line) for line in block[1].splitlines() if line.strip()]


def test_the_job_runs_the_readme_quickstart_commands() -> None:
    commands = _readme_commands()
    assert commands[0] == _CLONE
    # The checkout stands in for the clone, so it must land where the clone does.
    (checkout,) = [s for s in _ALL if s.get("uses", "").startswith("actions/checkout@")]
    assert checkout["with"]["path"] == "gdmutant"
    assert _STEPS["Run the README quickstart"]["run"].splitlines() == commands[1:]


def test_only_a_release_waits_and_checks_the_installed_version() -> None:
    wait = _STEPS["Wait for the release to reach the index"]
    assert wait["if"] == "github.event_name == 'release'"
    tag = "${{ github.event.release.tag_name }}"
    assert (
        wait["env"]["TAG"] == _STEPS["Check the README's survivor is reported"]["env"]["TAG"] == tag
    )


def test_the_quickstart_installs_with_pips_cache_off() -> None:
    assert _STEPS["Run the README quickstart"]["env"] == {"PIP_NO_CACHE_DIR": "1"}


def _script(step: str) -> str:
    match = re.search(r"<<'PY'\n(.*?)\nPY\n", _STEPS[step]["run"], re.S)
    assert match
    return match[1]


def _page(mutants: list[dict[str, Any]], key: str = "corpus/turn_order.gd") -> str:
    data = json.dumps({"files": {key: {"mutants": mutants}}}).replace("<", "\\u003c")
    return f'<p><script type="application/json" id="mutation-test-report">{data}</script>'


def _mutant(line: int = 27, replacement: str = "or", status: str = "Survived") -> dict[str, Any]:
    return {"status": status, "location": {"start": {"line": line}}, "replacement": replacement}


def _check(tmp: Path, monkeypatch: pytest.MonkeyPatch, *pages: str, tag: str = "") -> None:
    # The step globs its working directory. Point it at `tmp` without a chdir, which would move
    # mutmut's source paths (tests/test_mutation_baseline_inputs.py).
    monkeypatch.setattr("glob.glob", lambda pattern: [str(p) for p in sorted(tmp.glob(pattern))])
    monkeypatch.setenv("TAG", tag)
    for i, page in enumerate(pages):
        (tmp / f"gdmutant-report-turn_order-{i}.html").write_text(page, encoding="utf-8")
    exec(_script("Check the README's survivor is reported"), {"__name__": "__main__"})


def test_the_check_passes_on_the_readme_survivor(tmp_path: Path, monkeypatch: Any) -> None:
    # A report on another file is not the quickstart's, so it neither counts nor gets in the way.
    (tmp_path / "gdmutant-report-other-0.html").write_text(_page([]), encoding="utf-8")
    _check(tmp_path, monkeypatch, _page([_mutant(status="Killed"), _mutant()]))


@pytest.mark.parametrize(
    ("pages", "message"),
    [
        ((), "expected one HTML report"),
        ((_page([_mutant()]), _page([_mutant()])), "expected one HTML report"),
        (("<p>no report</p>",), "found 0"),
        ((_page([_mutant()]) * 2,), "found 2"),
        ((_page([_mutant()], key="turn_order.gd"),), "in 0 mutants"),
        ((_page([_mutant(line=26)]),), "in 1 mutants"),
        ((_page([_mutant(replacement="and")]),), "in 1 mutants"),
        ((_page([_mutant(status="Killed")]),), "in 1 mutants"),
    ],
)
def test_the_check_fails_without_the_readme_survivor(
    tmp_path: Path, monkeypatch: Any, pages: tuple[str, ...], message: str
) -> None:
    with pytest.raises(SystemExit, match=message):
        _check(tmp_path, monkeypatch, *pages)


@pytest.mark.parametrize(("installed", "ok"), [("gdmutant 0.2.0", True), ("gdmutant 0.1.9", False)])
def test_on_a_release_the_check_wants_that_release_installed(
    tmp_path: Path, monkeypatch: Any, installed: str, ok: bool
) -> None:
    def run(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        assert argv == ["gdmutant", "--version"]
        return subprocess.CompletedProcess(argv, 0, stdout=installed + "\n")

    monkeypatch.setattr(subprocess, "run", run)
    if ok:
        _check(tmp_path, monkeypatch, _page([_mutant()]), tag="v0.2.0")
    else:
        with pytest.raises(SystemExit, match="not the release"):
            _check(tmp_path, monkeypatch, _page([_mutant()]), tag="v0.2.0")


@pytest.mark.parametrize(
    ("workflow", "step", "script", "version"),
    [
        (
            "quickstart.yml",
            "Wait for the release to reach the index",
            "gdmutant/scripts/check_published_package.py",
            ("TAG", "${{ github.event.release.tag_name }}"),
        ),
        (
            "action-published.yml",
            "Wait for the pinned release to reach the index",
            "scripts/check_published_package.py",
            ("VERSION", "${{ steps.pin.outputs.version }}"),
        ),
    ],
)
def test_a_release_run_waits_until_pip_can_install_the_release(
    workflow: str, step: str, script: str, version: tuple[str, str]
) -> None:
    """Only pip knows when pip can see a release: PyPI's JSON page answered for 0.1.12 while pip
    still installed 0.1.11. The script asks pip, with its cache off, and retries."""
    text = (REPO / ".github/workflows" / workflow).read_text(encoding="utf-8")
    assert "pypi.org/pypi/" not in text
    (job,) = yaml.safe_load(text)["jobs"].values()
    names = [s.get("name") for s in job["steps"]]
    wait = job["steps"][names.index(step)]
    assert wait["env"] == dict([version])
    assert shlex.split(wait["run"]) == [
        *("python", script, "--version", f"${version[0]}", "--attempts", "40", "--delay", "60")
    ]
    # 40 tries a minute apart, plus pip's own time, have to fit inside the job.
    assert job["timeout-minutes"] >= 60
