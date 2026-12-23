"""The Godot versions the self-tests run, and every place that names them, stay in step.

`ci.yml`'s GdUnit4 worker is a matrix over Godot versions, with one gate job (`selftest-godot`)
that keeps the required check's name whatever the matrix holds. `publish.yml` runs the same list at
release time, the README's Compatibility table says which versions are "Verified at every
release", `mise.toml` pins the latest for local runs, and the speed report times the latest cell.
Each of those is a copy of one fact, so each is pinned here against the workflow.

The two self-test gates are this repo's recurring bug one waiting to happen (a gate that passes
without checking), so their script is run here, in this process, against every worker result.
"""

from __future__ import annotations

import copy
import importlib.util
import re
import sys
import textwrap
import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO / ".github" / "workflows"
SETUP_GODOT = "chickensoft-games/setup-godot@"


def _load(name: str, path: Path) -> ModuleType:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # Register before exec: `@dataclass` looks its module up in `sys.modules`.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _workflow(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    return loaded


def _norm(version: str) -> str:
    """`4.5.0` and `4.5` are the same release; Godot itself drops a `.0` patch."""
    return version[:-2] if re.fullmatch(r"\d+\.\d+\.0", version) else version


def _key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _setup_step(job: dict[str, Any]) -> dict[str, Any]:
    (step,) = [s for s in job["steps"] if str(s.get("uses", "")).startswith(SETUP_GODOT)]
    return step


def _versions(job: dict[str, Any]) -> list[str]:
    """The Godot versions a job runs: its matrix's `godot` list, or its one pinned version."""
    asked = str(_setup_step(job)["with"]["version"])
    if asked == "${{ matrix.godot }}":
        return [str(v) for v in job["strategy"]["matrix"]["godot"]]
    assert "${{" not in asked, asked
    return [asked]


CI = _workflow("ci.yml")
PUBLISH = _workflow("publish.yml")
MATRIX = _versions(CI["jobs"]["selftest-godot-run"])
LATEST = max(MATRIX, key=_key)


def test_the_gdunit4_worker_is_a_matrix_of_at_least_two_versions() -> None:
    job = CI["jobs"]["selftest-godot-run"]
    assert len(MATRIX) >= 2 and len(set(MATRIX)) == len(MATRIX), MATRIX
    assert job["strategy"]["fail-fast"] is False
    # The latest comes first, so it is the cell people read first and the one the speed leg times.
    assert MATRIX[0] == LATEST


def test_release_time_runs_exactly_what_the_merge_gate_runs() -> None:
    assert _versions(PUBLISH["jobs"]["selftest-godot"]) == MATRIX
    assert PUBLISH["jobs"]["selftest-godot"]["strategy"]["fail-fast"] is False
    assert _versions(PUBLISH["jobs"]["selftest-gut"]) == _versions(CI["jobs"]["selftest-gut-run"])
    needs = PUBLISH["jobs"]["publish-pypi"]["needs"]
    assert {"selftest-godot", "selftest-gut"} <= set(needs)


def test_gut_runs_on_the_latest_only() -> None:
    """The pinned GUT supports Godot 4.7.x only, so its job stays off the matrix."""
    assert _versions(CI["jobs"]["selftest-gut-run"]) == [LATEST]


def test_windows_runs_the_latest_only() -> None:
    assert _versions(CI["jobs"]["selftest-windows"]) == [LATEST]


def test_mise_pins_the_latest_version_ci_runs() -> None:
    mise = tomllib.loads((REPO / "mise.toml").read_text(encoding="utf-8"))
    assert mise["tools"]["aqua:godotengine/godot"] == f"{_norm(LATEST)}-stable"


def _readme_cell() -> dict[str, set[str]]:
    """The README's 'Verified at every release' Godot cell, as version -> runners."""
    text = (REPO / "README.md").read_text(encoding="utf-8")
    lines = [line for line in text.splitlines() if line.startswith("| Godot |")]
    assert len(lines) == 1, lines
    cell = [c.strip() for c in lines[0].strip().strip("|").split("|")][1]
    entries = re.findall(r"(\d+\.\d+(?:\.\d+)?) \(([^)]*)\)", cell)
    # Every character of the cell is accounted for, so a version written another way fails.
    rebuilt = ", ".join(f"{v} ({r})" for v, r in entries)
    assert rebuilt == cell, f"the cell must read 'V (runners), V (runners)': {cell!r}"
    return {v: set(re.split(r", | and ", r)) for v, r in entries}


def test_readme_lists_exactly_the_versions_and_runners_verified_at_release() -> None:
    expected: dict[str, set[str]] = {}
    for job, runner in (("selftest-godot", "gdUnit4"), ("selftest-gut", "GUT")):
        for version in _versions(PUBLISH["jobs"][job]):
            expected.setdefault(_norm(version), set()).add(runner)
    assert _readme_cell() == expected


_LIVE_RUN = (
    "GDMUTANT_GODOT=godot uv run pytest tests/test_selftest_live.py"
    " -v --no-cov --basetemp=.live-tmp"
)


def _runs_every_test_on_every_cell(step: dict[str, object]) -> bool:
    """True only for the one step CI writes: a name and this exact command, nothing else.
    Any other step key or word is refused. Only the step is read: a job-level or workflow-level
    `env:` and pytest's own config files are not checked."""
    return set(step) == {"name", "run"} and str(step["run"]).strip() == _LIVE_RUN


def test_a_narrowed_live_self_test_step_does_not_count_as_running_every_test() -> None:
    name = "Live self-test (real Godot)"
    assert _runs_every_test_on_every_cell({"name": name, "run": _LIVE_RUN + "\n"})
    for run in (
        _LIVE_RUN + " -k gut",
        _LIVE_RUN + " -kgut",
        _LIVE_RUN + " --deselect tests/test_selftest_live.py::test_x",
        _LIVE_RUN + " --lf",
        _LIVE_RUN.replace("live.py", "live.py::test_gdunit4_against_real_godot"),
        "PYTEST_ADDOPTS='-k gut' " + _LIVE_RUN,
        "true || " + _LIVE_RUN,
        "exit 0\n" + _LIVE_RUN,
        _LIVE_RUN.replace("uv run", "uv run --env-file narrow.env"),
    ):
        assert not _runs_every_test_on_every_cell({"name": name, "run": run}), run
    for key, value in (("if", "matrix.godot != '4.5.2'"), ("env", {"PYTEST_ADDOPTS": "-k gut"})):
        step = {"name": name, "run": _LIVE_RUN, key: value}
        assert not _runs_every_test_on_every_cell(step), key


def _lowest_ci_version_per_runner() -> dict[str, str]:
    """The lowest Godot a CI cell runs each runner on. The command runner's live test is in the
    gdUnit4 worker's whole-file self-test run, so it runs on every cell of that matrix."""
    live = [
        s
        for s in CI["jobs"]["selftest-godot-run"]["steps"]
        if s.get("name", "").startswith("Live self-test (real")
    ]
    assert live and all(_runs_every_test_on_every_cell(s) for s in live), (
        "the command test must run on every cell"
    )
    gdunit = min(MATRIX, key=_key)
    gut = min(_versions(CI["jobs"]["selftest-gut-run"]), key=_key)
    return {"gdUnit4": gdunit, "command": gdunit, "GUT": gut}


def test_the_lowest_version_lookup_refuses_a_narrowed_live_self_test(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    narrowed = copy.deepcopy(CI)
    for step in narrowed["jobs"]["selftest-godot-run"]["steps"]:
        if step.get("name", "").startswith("Live self-test (real"):
            step["run"] += " -k gut"
    monkeypatch.setattr(sys.modules[__name__], "CI", narrowed)
    with pytest.raises(AssertionError, match="every cell"):
        _lowest_ci_version_per_runner()


_RUNNER_WORDS = {"gdUnit4": "gdUnit4", "command": "command runner", "GUT": "GUT"}


def _minor(version: str) -> tuple[int, ...]:
    """A claim reads 'N.M+', so it is compared with the minor release a CI cell runs."""
    return _key(version)[:2]


def _claims(text: str) -> list[tuple[str, str]]:
    """Split 'V+ with A or B, or W+ with C' into (version, runners text) pairs."""
    parts = re.split(r",? (?:or )?(?=\d+\.\d+\+ with )", text.strip())
    claims = []
    for part in parts:
        match = re.fullmatch(r"(\d+\.\d+)\+ with (.+)", part)
        assert match, f"cannot read a Godot claim from {part!r}"
        claims.append((match[1], match[2]))
    return claims


def _readme_text() -> str:
    return (REPO / "README.md").read_text(encoding="utf-8")


def _prerequisite_claim() -> str:
    match = re.search(
        r"- \[Godot\]\(https://godotengine\.org/\) (.*?)(?: \(see |\. )", _readme_text(), re.DOTALL
    )
    assert match
    return " ".join(match[1].split())


def _table_claim() -> str:
    (line,) = [x for x in _readme_text().splitlines() if x.startswith("| Godot |")]
    return [c.strip() for c in line.strip().strip("|").split("|")][2]


def _assert_no_claim_below_ci(text: str, lowest: dict[str, str] | None = None) -> None:
    lowest = lowest or _lowest_ci_version_per_runner()
    seen = set()
    for version, runners in _claims(text):
        named = [r for r, word in _RUNNER_WORDS.items() if word in runners]
        assert named, f"no known runner in {runners!r}"
        for runner in named:
            seen.add(runner)
            assert _key(version) >= _minor(lowest[runner]), (
                f"README claims {runner} from Godot {version}, CI's lowest cell is {lowest[runner]}"
            )
    assert seen == set(lowest), f"every runner needs a claim: {seen}"


def test_readme_prerequisites_claim_no_godot_below_what_ci_runs() -> None:
    _assert_no_claim_below_ci(_prerequisite_claim())


def test_readme_compatibility_table_claims_no_godot_below_what_ci_runs() -> None:
    _assert_no_claim_below_ci(_table_claim())


def _assert_badge_ok(text: str, lowest: dict[str, str]) -> None:
    """The badge names one version for all runners, so it may not be below the lowest of them."""
    floor = min(lowest.values(), key=_key)
    (alt,) = re.findall(r'alt="Godot (\d+\.\d+)\+"', text)
    (url,) = re.findall(r"img\.shields\.io/badge/Godot-(\d+\.\d+)%2B-", text)
    assert alt == url
    assert _key(alt) >= _minor(floor)


def test_readme_badge_claims_no_godot_below_what_ci_runs() -> None:
    _assert_badge_ok(_readme_text(), _lowest_ci_version_per_runner())


def test_ci_lowest_version_per_runner_is_read_from_the_workflow() -> None:
    oldest = min(MATRIX, key=_key)
    assert _lowest_ci_version_per_runner() == {"gdUnit4": oldest, "command": oldest, "GUT": LATEST}


_LOWEST = {"gdUnit4": "4.5.2", "command": "4.5.2", "GUT": "4.7.2"}
_BADGE = 'alt="Godot {0}+" src="https://img.shields.io/badge/Godot-{0}%2B-478cbf"'


def test_the_claim_checks_pass_on_a_claim_at_or_above_ci_and_fail_below_it() -> None:
    """The README sits exactly on CI's lowest cell, so a flipped comparison needs its own input."""
    ok = "4.5+ with gdUnit4 or the command runner, 4.7+ with GUT"
    _assert_no_claim_below_ci(ok, _LOWEST)
    _assert_no_claim_below_ci("4.6+ with gdUnit4 or the command runner, 4.8+ with GUT", _LOWEST)
    for bad in (
        "4.4+ with gdUnit4 or the command runner, 4.7+ with GUT",
        "4.5+ with gdUnit4, 4.4+ with the command runner, 4.7+ with GUT",
        "4.5+ with gdUnit4 or the command runner, 4.6+ with GUT",
        "4.5+ with gdUnit4 or the command runner",
    ):
        with pytest.raises(AssertionError):
            _assert_no_claim_below_ci(bad, _LOWEST)
    _assert_badge_ok(_BADGE.format("4.5"), _LOWEST)
    _assert_badge_ok(_BADGE.format("4.6"), _LOWEST)
    with pytest.raises(AssertionError):
        _assert_badge_ok(_BADGE.format("4.4"), _LOWEST)


def _smoke_jobs() -> list[tuple[str, str, dict[str, Any]]]:
    found = []
    for name, workflow in (("ci.yml", CI), ("publish.yml", PUBLISH)):
        for job_id, job in workflow["jobs"].items():
            if any(str(s.get("uses", "")).startswith(SETUP_GODOT) for s in job.get("steps", [])):
                found.append((name, job_id, job))
    return found


def test_every_godot_job_checks_it_got_the_version_it_asked_for() -> None:
    jobs = _smoke_jobs()
    assert {(w, j) for w, j, _ in jobs} == {
        ("ci.yml", "selftest-godot-run"),
        ("ci.yml", "selftest-gut-run"),
        ("ci.yml", "selftest-windows"),
        ("publish.yml", "selftest-godot"),
        ("publish.yml", "selftest-gut"),
    }
    for _, job_id, job in jobs:
        (smoke,) = [s for s in job["steps"] if s.get("name") == "Godot smoke check"]
        assert smoke["env"]["WANT"] == _setup_step(job)["with"]["version"], job_id
        assert '"${WANT%.0}.stable."*) ;;' in smoke["run"], job_id
        assert "exit 1" in smoke["run"], job_id
        steps = job["steps"]
        assert steps.index(smoke) == steps.index(_setup_step(job)) + 1, job_id


# --- The two gates -------------------------------------------------------------------------------

GATES = {"selftest-godot": "selftest-godot-run", "selftest-gut": "selftest-gut-run"}


def _gate_step(job_id: str) -> dict[str, Any]:
    (step,) = CI["jobs"][job_id]["steps"]
    assert step["name"] == "Report worker result"
    return step


def _gate_script(job_id: str) -> str:
    run = _gate_step(job_id)["run"]
    match = re.fullmatch(r"python3 - <<'PY'\n(.*)\nPY\n?", run, re.DOTALL)
    assert match, f"{job_id}'s gate is no longer one python heredoc"
    return textwrap.dedent(match[1])


def test_the_gates_keep_their_names_and_always_run() -> None:
    assert CI["jobs"]["selftest-godot"]["name"] == "Self-test (real Godot)"
    assert CI["jobs"]["selftest-gut"]["name"] == "Self-test (real Godot + GUT)"
    for gate, worker in GATES.items():
        job = CI["jobs"][gate]
        assert job["if"] == "always()"
        assert "strategy" not in job, "a matrix gate would rename the required check"
        assert job["needs"] == ["secret-scan", worker]
        assert _gate_step(gate)["env"] == {
            "RESULT": f"${{{{ needs.{worker}.result }}}}",
            "GODOT_CHANGED": "${{ needs.secret-scan.outputs.godot }}",
        }
        assert not job.get("continue-on-error") and not _gate_step(gate).get("continue-on-error")


def test_both_gates_run_the_same_script() -> None:
    assert _gate_script("selftest-godot") == _gate_script("selftest-gut")


def _run_gate(
    job_id: str, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> int | str | None:
    for name in ("RESULT", "GODOT_CHANGED"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    code = compile(_gate_script(job_id), f"<{job_id} gate>", "exec")
    with pytest.raises(SystemExit) as stopped:
        exec(code, {"__name__": "__main__"})
    return stopped.value.code


@pytest.mark.parametrize("gate", sorted(GATES))
@pytest.mark.parametrize(
    ("result", "changed", "passes"),
    [
        ("success", "true", True),
        # A docs-only change: the filter said so, so the worker had nothing to check.
        ("skipped", "false", True),
        ("failure", "true", False),
        ("cancelled", "true", False),
        # A skip the filter did not ask for: the cells never ran, so nothing was checked.
        ("skipped", "true", False),
        # The secret-scan job died before the filter wrote its answer.
        ("skipped", "", False),
        (None, None, False),
        ("", "false", False),
        ("Success", "true", False),
        ("skipped", "False", False),
    ],
)
def test_a_gate_passes_only_when_every_cell_passed_or_nothing_needed_checking(
    gate: str,
    result: str | None,
    changed: str | None,
    passes: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = {k: v for k, v in (("RESULT", result), ("GODOT_CHANGED", changed)) if v is not None}
    code = _run_gate(gate, env, monkeypatch)
    assert (code in (0, None)) is passes, (env, code)
    if not passes:
        assert code == 1


# --- The speed report times the latest cell ------------------------------------------------------


def test_the_speed_legs_name_jobs_ci_reports() -> None:
    """A leg whose workflow, job or step no CI job has reads nothing, silently, so pin each one."""
    speed = _load("speed", REPO / "scripts" / "speed.py")
    harden = _load("harden_github", REPO / "scripts" / "harden_github.py")
    reported = {
        context
        for jobs in harden.all_jobs().values()
        for job in jobs
        if job.workflow == "ci.yml"
        for context in job.contexts()
    }
    steps = {step.get("name") for job in CI["jobs"].values() for step in job["steps"]}
    for leg, (workflow, job_name, step_name) in speed.CI_LEGS.items():
        assert workflow == CI["name"], (leg, workflow)
        assert job_name in reported, (leg, job_name)
        assert step_name in steps, (leg, step_name)
    assert speed.CI_LEGS["selftest-gdunit4"][1] == f"Self-test (real Godot) [worker] ({LATEST})"


def test_the_speed_report_reads_the_cell_and_the_job_before_the_matrix() -> None:
    fetch = _load("fetch_speed_history", REPO / "scripts" / "fetch_speed_history.py")
    name = fetch.MAIN_LEGS["selftest-gdunit4"][1]
    other = {"name": f"Self-test (real Godot) [worker] ({MATRIX[1]})"}
    cell = {"name": name}
    before = {"name": "Self-test (real Godot) [worker]"}
    assert fetch.find_job([other, cell], name) is cell
    assert fetch.find_job([other, before], name) is before
    assert fetch.find_job([other], name) is None
    assert fetch.find_job([{"name": "Verify (ubuntu-24.04)"}], "Verify (ubuntu-24.04)")
