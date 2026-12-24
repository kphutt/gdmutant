"""Tests for the branch-protection spec in `scripts/harden_github.py`.

The script is idempotent config-as-code: it PUTs the whole branch-protection object, so a wrong
required-check list is not a stale value that drifts harmlessly — re-running the script overwrites
the live setting with the wrong one. Two ways that goes bad, both fatal to the repo:

* requiring a context no job reports (a bare `Verify` when the matrix reports
  `Verify (ubuntu-24.04)`) leaves every PR pending forever;
* silently shipping a shorter list than the live one quietly REDUCES the merge gate.

So these tests pin the derivation against the repo's real workflow files and pin the ratchet that
refuses to write a reduced set.

`scripts/` is outside the coverage source (`pyproject.toml` sets `source = ["gdmutant"]`), so this
file adds no coverage obligation; the logic earns a test on its own.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT = _REPO_ROOT / "scripts" / "harden_github.py"
_spec = importlib.util.spec_from_file_location("harden_github", _SCRIPT)
assert _spec and _spec.loader
harden_github = importlib.util.module_from_spec(_spec)
# Register before exec: `@dataclass` resolves the defining module out of `sys.modules`, and a
# module loaded straight from a path is not there unless we put it there.
sys.modules["harden_github"] = harden_github
_spec.loader.exec_module(harden_github)


# The exact contexts GitHub would report for the required jobs, derived from THIS repo's workflow
# files. Written out in full so a workflow rename that changes a context has to be reflected here
# deliberately, not absorbed silently.
#
# Seven entries: `zizmor.yml` kept its unfiltered `pull_request` trigger throughout, so it stayed
# the one cloud check gating a merge while ADR-0012 had `ci.yml` on `workflow_dispatch` only. The
# other five came back 2026-08-04 (and `license-check` was added after them, being a job that
# reports on every pull request too) when `ci.yml`'s `pull_request`/`push` triggers were restored
# ahead of gdmutant going public (ADR-0012's Correction section) — `verify`'s two-platform matrix
# and the `secret-scan`/`selftest-godot`/`selftest-gut` gate jobs can report on every pull request
# again. This is the set `harden_github.py` requires of `main`; `--check` shows whether the live
# protection matches it. The assertion stays offline (the derivation is the thing under test,
# and a test that phoned GitHub would fail on a fork).
EXPECTED_CONTEXTS = [
    "Workflow security (zizmor)",
    "Verify (ubuntu-24.04)",
    "Verify (windows-2025)",
    "Secret scan (gitleaks)",
    "License compliance",
    "Self-test (real Godot)",
    "Self-test (real Godot + GUT)",
]


def test_required_contexts_are_derived_from_this_repos_workflows() -> None:
    """The derived list is exactly what this repo's workflows would make GitHub report."""
    assert harden_github.required_contexts() == EXPECTED_CONTEXTS


def test_all_required_contexts_appends_the_trusted_app_checks() -> None:
    """The workflow-derived list plus `REQUIRED_APP_CHECKS`, in that order — nothing dropped,
    nothing reordered, and `required_contexts()` itself stays App-check-free."""
    assert harden_github.all_required_contexts() == [
        *EXPECTED_CONTEXTS,
        *harden_github.REQUIRED_APP_CHECKS,
    ]
    assert not set(harden_github.REQUIRED_APP_CHECKS) & set(harden_github.required_contexts())


def test_all_producible_contexts_trusts_app_checks_that_producible_contexts_cannot_see() -> None:
    """No workflow file can vouch for a GitHub App's check, so `producible_contexts()` must not
    contain it — but `all_producible_contexts()` (what the write-time ratchet checks against once
    App checks are folded into the required list) must, or the ratchet would refuse forever to
    require a check that genuinely reports on every pull request."""
    app_checks = set(harden_github.REQUIRED_APP_CHECKS)
    assert not app_checks & harden_github.producible_contexts()
    assert app_checks <= harden_github.all_producible_contexts()


def test_a_name_with_parentheses_is_the_context_verbatim() -> None:
    """`zizmor` is `name: Workflow security (zizmor)`, and the whole string is the context.

    A plain job's parenthesised name looks exactly like a matrix suffix, so the derivation must
    not treat it as one — trimming it would require a context nothing reports.
    """
    job = harden_github.all_jobs()["zizmor"][0]
    assert job.matrix == {}
    assert job.contexts() == ["Workflow security (zizmor)"]


def test_matrix_job_never_yields_the_bare_job_name() -> None:
    """The regression guard: `verify` in `ci.yml` is a matrix job, so a bare `Verify` never reports.

    `verify` is not a required check any more (its workflow no longer runs on a pull request), but
    the shape that made the old hardcoded list fatal is still in the tree, so the guard stays
    pinned against the real file rather than only against a synthetic one.
    """
    verify = harden_github.all_jobs()["verify"][0]
    assert verify.name == "Verify"
    assert verify.matrix, "verify is a matrix job; a bare `Verify` context can never report"
    contexts = verify.contexts()
    assert "Verify" not in contexts
    assert all(c.startswith("Verify (") for c in contexts)


def test_every_required_job_id_exists_and_always_runs() -> None:
    jobs = harden_github.all_jobs()
    for job_id in harden_github.REQUIRED_JOBS:
        assert job_id in jobs, f"{job_id!r} is required but defined in no workflow"
        assert not jobs[job_id][0].conditional, f"{job_id!r} is if:-gated: it can skip and hang PRs"


def test_path_filtered_workers_are_not_required() -> None:
    """The heavy Godot workers are `if:`-gated, so they must stay out of the required set."""
    jobs = harden_github.all_jobs()
    for worker in ("selftest-godot-run", "selftest-gut-run"):
        assert jobs[worker][0].conditional
        assert worker not in harden_github.REQUIRED_JOBS
        for context in jobs[worker][0].contexts():
            assert context not in harden_github.required_contexts()


def test_publish_and_release_jobs_are_not_required() -> None:
    """`publish.yml` / `release.yml` never run on a pull request, so they can never be required."""
    contexts = harden_github.required_contexts()
    for never_on_a_pr in ("Publish to PyPI", "Create GitHub Release", "Build distributions"):
        assert never_on_a_pr not in contexts


def test_protection_payload_keeps_the_hardening_settings() -> None:
    payload = harden_github.protection_payload()
    assert payload["required_status_checks"]["contexts"] == [
        *EXPECTED_CONTEXTS,
        *harden_github.REQUIRED_APP_CHECKS,
    ]
    assert payload["required_status_checks"]["strict"] is True
    assert payload["enforce_admins"] is True
    assert payload["required_conversation_resolution"] is True
    assert payload["allow_force_pushes"] is False
    assert payload["allow_deletions"] is False


# --------------------------------------------------------------------------------------------
# Parser behaviour, against synthetic workflows
# --------------------------------------------------------------------------------------------


def _workflow(tmp_path: Path, body: str, filename: str = "ci.yml") -> Path:
    directory = tmp_path / "workflows"
    directory.mkdir(exist_ok=True)
    (directory / filename).write_text(body, encoding="utf-8")
    return directory


INLINE_MATRIX = """\
name: CI
on:
  pull_request:
jobs:
  verify:
    name: Verify
    strategy:
      fail-fast: false
      matrix:
        os: [ubuntu-24.04, windows-2025]
    runs-on: ${{ matrix.os }}
    steps:
      - name: Tests
        run: pytest
"""

BLOCK_MATRIX = """\
name: CI
on:
  pull_request:
jobs:
  verify:
    name: Verify
    strategy:
      matrix:
        os:
          - ubuntu-24.04
          - windows-2025
    runs-on: ${{ matrix.os }}
"""

TWO_DIMENSIONS = """\
name: CI
on:
  pull_request:
jobs:
  verify:
    name: Verify
    strategy:
      matrix:
        os: [ubuntu-24.04, windows-2025]
        python: ["3.12", "3.13"]
    runs-on: ${{ matrix.os }}
"""


@pytest.mark.parametrize("body", [INLINE_MATRIX, BLOCK_MATRIX])
def test_matrix_expands_for_both_yaml_list_styles(tmp_path: Path, body: str) -> None:
    jobs = harden_github.all_jobs(_workflow(tmp_path, body))
    assert jobs["verify"][0].contexts() == ["Verify (ubuntu-24.04)", "Verify (windows-2025)"]


def test_two_matrix_dimensions_expand_in_declaration_order(tmp_path: Path) -> None:
    """GitHub joins the values in the order the dimensions are declared, not alphabetically."""
    jobs = harden_github.all_jobs(_workflow(tmp_path, TWO_DIMENSIONS))
    assert jobs["verify"][0].contexts() == [
        "Verify (ubuntu-24.04, 3.12)",
        "Verify (ubuntu-24.04, 3.13)",
        "Verify (windows-2025, 3.12)",
        "Verify (windows-2025, 3.13)",
    ]


def test_a_step_name_is_not_mistaken_for_the_job_name(tmp_path: Path) -> None:
    """`name:` inside a step sits deeper than the job's own key; only the job's own counts."""
    jobs = harden_github.all_jobs(_workflow(tmp_path, INLINE_MATRIX))
    assert jobs["verify"][0].name == "Verify"


def test_job_without_a_name_reports_under_its_job_id(tmp_path: Path) -> None:
    body = "name: CI\non:\n  pull_request:\njobs:\n  lint:\n    runs-on: ubuntu-24.04\n"
    jobs = harden_github.all_jobs(_workflow(tmp_path, body))
    assert jobs["lint"][0].contexts() == ["lint"]


def test_trailing_comment_is_stripped_from_a_job_name(tmp_path: Path) -> None:
    body = (
        "name: CI\non:\n  pull_request:\njobs:\n"
        "  verify:\n    name: Verify # the fast gate\n    runs-on: ubuntu-24.04\n"
    )
    jobs = harden_github.all_jobs(_workflow(tmp_path, body))
    assert jobs["verify"][0].contexts() == ["Verify"]


def test_matrix_include_is_rejected_rather_than_guessed(tmp_path: Path) -> None:
    body = (
        "name: CI\non:\n  pull_request:\njobs:\n"
        "  verify:\n    name: Verify\n    strategy:\n      matrix:\n"
        "        os: [ubuntu-24.04]\n        include:\n          - os: macos-15\n"
    )
    with pytest.raises(ValueError, match="include"):
        harden_github.all_jobs(_workflow(tmp_path, body))


def test_templated_job_name_is_rejected(tmp_path: Path) -> None:
    body = (
        "name: CI\non:\n  pull_request:\njobs:\n"
        "  verify:\n    name: Verify ${{ matrix.os }}\n    strategy:\n      matrix:\n"
        "        os: [ubuntu-24.04]\n"
    )
    jobs = harden_github.all_jobs(_workflow(tmp_path, body))
    with pytest.raises(ValueError, match="templated name"):
        jobs["verify"][0].contexts()


def test_if_always_still_counts_as_always_running(tmp_path: Path) -> None:
    body = (
        "name: CI\non:\n  pull_request:\njobs:\n"
        "  gate:\n    name: Gate\n    if: always()\n    runs-on: ubuntu-24.04\n"
        "  worker:\n    name: Worker\n    if: needs.changes.outputs.godot == 'true'\n"
        "    runs-on: ubuntu-24.04\n"
    )
    jobs = harden_github.all_jobs(_workflow(tmp_path, body))
    assert jobs["gate"][0].conditional is False
    assert jobs["worker"][0].conditional is True


def test_a_missing_required_job_raises_instead_of_dropping_the_check(tmp_path: Path) -> None:
    """A renamed job id must fail loudly. Silently dropping it would shrink the merge gate."""
    body = "name: CI\non:\n  pull_request:\njobs:\n  something-else:\n    name: Other\n"
    with pytest.raises(ValueError, match="defined in no workflow"):
        harden_github.required_contexts(_workflow(tmp_path, body))


def test_an_if_gated_required_job_raises(tmp_path: Path) -> None:
    lines = ["name: CI", "on:", "  pull_request:", "jobs:"]
    for job_id in harden_github.REQUIRED_JOBS:
        lines += [f"  {job_id}:", f"    name: {job_id}", "    if: github.event_name == 'push'"]
    body = "\n".join(lines) + "\n"
    with pytest.raises(ValueError, match="if:-gated"):
        harden_github.required_contexts(_workflow(tmp_path, body))


# --------------------------------------------------------------------------------------------
# The ratchet: the script refuses to write a set smaller than the live one
# --------------------------------------------------------------------------------------------


TODAY_TAG_RULESET = {
    "enforcement": "active",
    "target": "tag",
    "conditions": {"ref_name": {"exclude": [], "include": ["~ALL"]}},
    "rules": [{"type": "deletion"}, {"type": "non_fast_forward"}],
    "bypass_actors": [],
}


#: How a printed warning starts.
SKIP = "\033[1;33m[skip]\033[0m "
PROTECTION = "/branches/main/protection"
#: GitHub's own answer for a branch with no protection, as `gh` prints it.
NOT_PROTECTED = "gh: Branch not protected (HTTP 404)"
#: Every address the script reads, after `repos/<owner>/<repo>`.
READS = {
    "",
    "/actions/permissions",
    PROTECTION,
    "/immutable-releases",
    "/private-vulnerability-reporting",
    "/rulesets",
    "/rulesets/7",
    *(f"/environments/{name}" for name in ("pypi", "testpypi")),
    *(f"/environments/{name}/deployment-branch-policies" for name in ("pypi", "testpypi")),
}


class _FakeGh:
    """Stands in for the `gh` CLI: records every call, answers the protection read.

    `live_contexts=None` reproduces the state that matters most: branch protection is enabled but
    carries no `required_status_checks` key at all, so nothing gates a merge.

    Environments answer as already-converged by default, so a test about status checks is not also
    asserting against environment drift it never set up. `environments_absent=True` flips them to
    the real-world state found on 2026-09-07: `deployment_branch_policy: null`, every ref allowed.
    """

    def __init__(
        self,
        live_contexts: list[str] | None,
        environments_absent: bool = False,
        immutable: bool = True,
        put_takes_effect: bool = True,
        overrides: dict[str, tuple[bool, str]] | None = None,
    ) -> None:
        # `overrides` maps an API path suffix to the answer to give instead of today's value, so a
        # watched-setting test changes exactly one read.
        self.overrides = overrides or {}
        self.live_contexts = live_contexts
        self.environments_absent = environments_absent
        self.immutable = immutable
        self.put_takes_effect = put_takes_effect
        self.calls: list[list[str]] = []
        self.sent: list[tuple[str, object]] = []

    def __call__(self, args: list[str], *, stdin: str | None = None) -> tuple[bool, str]:
        self.calls.append(args)
        joined = " ".join(args)
        if len(args) != 2:  # every read is exactly `gh api <path>`, so anything longer is a write
            self.sent.append((joined, None if stdin is None else json.loads(stdin)))
        else:  # a read of any other address must not be answered as if it were the right one
            assert joined.removeprefix("api repos/kphutt/gdmutant") in READS, joined
        if "-X" not in args:
            for suffix, answer in self.overrides.items():
                if joined.endswith(suffix):
                    return answer
            if joined.endswith("/rulesets"):
                return True, json.dumps([{"id": 7, "target": "tag"}, {"id": 8, "target": "branch"}])
            if joined.endswith("/rulesets/7"):
                return True, json.dumps(TODAY_TAG_RULESET)
            if joined.endswith("/private-vulnerability-reporting"):
                return True, '{"enabled": true}'
            if joined.endswith("/actions/permissions"):
                return True, '{"enabled": true, "sha_pinning_required": true}'
        if joined.endswith("/immutable-releases") and "PUT" in args and self.put_takes_effect:
            self.immutable = True
        if "branches/main/protection" in joined and "-X" not in args:
            if self.live_contexts is None:
                return True, '{"enforce_admins": {"enabled": false}}'
            return True, json.dumps(
                {"required_status_checks": {"strict": True, "contexts": self.live_contexts}}
            )
        if "/deployment-branch-policies" in joined and "-X" not in args:
            environment = joined.split("environments/")[1].split("/")[0]
            required = harden_github.REQUIRED_ENVIRONMENTS.get(environment, ())
            return True, json.dumps(
                {"branch_policies": [{"name": n, "type": t} for n, t in required]}
            )
        if "/environments/" in joined and "-X" not in args:
            if self.environments_absent:
                return True, '{"deployment_branch_policy": null}'
            return True, json.dumps(
                {
                    "can_admins_bypass": True,
                    "deployment_branch_policy": {
                        "protected_branches": False,
                        "custom_branch_policies": True,
                    },
                }
            )
        if joined.endswith("/immutable-releases") and "-X" not in args:
            return True, json.dumps({"enabled": self.immutable, "enforced_by_owner": False})
        if joined.startswith("api repos/") and "-X" not in args:
            return True, json.dumps(
                {
                    "security_and_analysis": {
                        "secret_scanning_non_provider_patterns": {"status": "disabled"},
                        "secret_scanning_validity_checks": {"status": "disabled"},
                    }
                }
            )
        return True, ""

    def wrote_environment_policy(self, environment: str) -> bool:
        return any(
            f"environments/{environment}/deployment-branch-policies" in " ".join(call)
            and "POST" in call
            for call in self.calls
        )

    def wrote_protection(self) -> bool:
        return any(
            "branches/main/protection" in " ".join(call) and "PUT" in call for call in self.calls
        )


@pytest.fixture
def _has_gh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harden_github.shutil, "which", lambda _name: "/usr/bin/gh")


@pytest.mark.usefixtures("_has_gh")
def test_write_is_refused_when_it_would_drop_a_live_required_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeGh([*EXPECTED_CONTEXTS, "Some check the spec forgot"])
    monkeypatch.setattr(harden_github, "_gh", fake)

    assert harden_github.main(["kphutt/gdmutant"]) == 1
    assert not fake.wrote_protection()


@pytest.mark.usefixtures("_has_gh")
def test_write_proceeds_when_the_spec_covers_every_live_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeGh(list(EXPECTED_CONTEXTS))
    monkeypatch.setattr(harden_github, "_gh", fake)

    assert harden_github.main(["kphutt/gdmutant"]) == 0
    assert fake.wrote_protection()


@pytest.mark.usefixtures("_has_gh")
def test_main_fails_when_every_gh_api_write_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`main`'s only signal to the operator is its exit code, and until now `_apply` only warned
    on a failed write -- nothing recorded the failure anywhere `main` checked. Reproduces the
    exact demonstration: every `gh api` write refused, and the run must not still claim success.
    The branch reads as unprotected, because a run that can't read it stops before that write.
    """
    monkeypatch.setattr(harden_github, "_gh", lambda args, stdin=None: (False, NOT_PROTECTED))

    assert harden_github.main(["kphutt/gdmutant"]) == 1
    out = capsys.readouterr().out
    assert "Branch protection NOT set" in out
    # Pins the exact "N of M" wording (not just a substring), so a mutation that corrupts the
    # literal joining them ("of") must change this exact count. Ten, not seven: the seven `_apply`
    # writes, plus the two environment READS and the immutable-releases read-back, which count as
    # failures too -- a setting this run could not read is one it never verified, and reporting
    # success about that is the shape this script exists to close.
    assert "10 of 10 setting(s) failed to apply" in out


@pytest.mark.usefixtures("_has_gh")
def test_main_fails_when_one_write_fails_among_otherwise_successful_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A partial failure must be caught too, not just the all-fail case -- a mutant that swaps
    `all()` for `any()` (or only tracks the last call) would still pass the all-fail test above."""
    fake = _FakeGh(list(EXPECTED_CONTEXTS))

    def flaky(args: list[str], *, stdin: str | None = None) -> tuple[bool, str]:
        if "vulnerability-alerts" in " ".join(args):
            return False, "rate limited"
        return fake(args, stdin=stdin)

    monkeypatch.setattr(harden_github, "_gh", flaky)

    assert harden_github.main(["kphutt/gdmutant"]) == 1


@pytest.mark.parametrize(
    ("results", "expected"),
    [
        ([True, True, True], 0),
        ([True, False, True], 1),
        ([False, False], 2),
        ([True, None, True], 1),  # a stray falsy non-bool must still count as a failure
    ],
)
def test_failure_count_treats_any_falsy_result_as_a_failure(
    results: list[object], expected: int
) -> None:
    """`_apply` is contracted to return `bool`, but the count must not rely on that holding
    forever: a plain `results.count(False)` would treat a stray `None` as a success, which is
    exactly the shape of bug this file exists to close. Caught by a mutation run over the new
    aggregation logic: mutating `_apply`'s dry-run `return True` to `return None` survived against
    `applied.count(False)` because `None != False`, and `main` kept exiting 0."""
    assert harden_github._failure_count(results) == expected  # type: ignore[arg-type]


@pytest.mark.usefixtures("_has_gh")
def test_dry_run_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeGh(list(EXPECTED_CONTEXTS))
    monkeypatch.setattr(harden_github, "_gh", fake)

    assert harden_github.main(["kphutt/gdmutant", "--dry-run"]) == 0
    assert all("-X" not in call for call in fake.calls), "a dry run must not send a write"


@pytest.mark.usefixtures("_has_gh")
def test_check_mode_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeGh(list(EXPECTED_CONTEXTS))
    monkeypatch.setattr(harden_github, "_gh", fake)

    assert harden_github.main(["kphutt/gdmutant", "--check"]) == 0
    assert all("-X" not in call for call in fake.calls), "--check must not send a write"


# --------------------------------------------------------------------------------------------
# Triggers: a job that cannot run on a pull request cannot be a required check
# --------------------------------------------------------------------------------------------


NO_PR_TRIGGER = """\
name: CI
on:
  workflow_dispatch: # manual only
jobs:
  verify:
    name: Verify
    runs-on: ubuntu-24.04
"""

PATH_FILTERED_PR = """\
name: CI
on:
  pull_request:
    paths:
      - "src/**"
jobs:
  verify:
    name: Verify
    runs-on: ubuntu-24.04
"""


@pytest.mark.parametrize(
    ("body", "events", "filtered"),
    [
        ("on:\n  pull_request:\n  push:\n    branches: [main]\n", {"pull_request", "push"}, False),
        ("on: [push, pull_request]\n", {"push", "pull_request"}, False),
        ("on: push\n", {"push"}, False),
        ("on:\n  - push\n  - pull_request\n", {"push", "pull_request"}, False),
        (NO_PR_TRIGGER, {"workflow_dispatch"}, False),
        (PATH_FILTERED_PR, {"pull_request"}, True),
        ("on:\n  pull_request:\n    paths-ignore:\n      - docs/**\n", {"pull_request"}, True),
    ],
)
def test_trigger_parsing_covers_every_on_form(body: str, events: set[str], filtered: bool) -> None:
    triggers = harden_github.parse_triggers(body.splitlines())
    assert set(triggers.events) == events
    assert triggers.pull_request_filtered is filtered


def test_a_workflow_with_no_on_block_reports_no_events() -> None:
    triggers = harden_github.parse_triggers(["name: CI", "jobs:"])
    assert not triggers.events
    assert triggers.on_pull_request is False
    assert "no events at all" in triggers.describe()


def _all_required(tmp_path: Path, on_block: str, filename: str = "a-ci.yml") -> Path:
    """A workflow defining every REQUIRED_JOBS id under `on_block`.

    Every id is present and unconditional, so the only thing left to fail is the trigger - which
    keeps each trigger test pinned to the reason it is testing.
    """
    lines = ["name: CI", *on_block.splitlines(), "jobs:"]
    for job_id in harden_github.REQUIRED_JOBS:
        lines += [f"  {job_id}:", f"    name: {job_id}", "    runs-on: ubuntu-24.04"]
    return _workflow(tmp_path, "\n".join(lines) + "\n", filename=filename)


DISPATCH_ONLY = "on:\n  workflow_dispatch: # manual only"
FILTERED_ONLY = 'on:\n  pull_request:\n    paths:\n      - "src/**"'

# The ambiguity and shadowing tests need a SECOND definition of a job id that `required_contexts()`
# actually looks at; a duplicate of any other id is invisible to it. Read out of REQUIRED_JOBS so
# those tests keep testing what they claim to when the required set changes.
A_REQUIRED_JOB_ID = harden_github.REQUIRED_JOBS[0]


def test_a_required_job_whose_workflow_no_pull_request_triggers_raises(tmp_path: Path) -> None:
    """The migration case: a `ci.yml` reduced to `workflow_dispatch` can gate nothing."""
    with pytest.raises(ValueError, match="no pull request triggers"):
        harden_github.required_contexts(_all_required(tmp_path, DISPATCH_ONLY))


def test_a_required_job_behind_a_paths_filter_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="path-filtered"):
        harden_github.required_contexts(_all_required(tmp_path, FILTERED_ONLY))


def test_a_job_id_defined_in_two_pull_request_workflows_is_ambiguous(tmp_path: Path) -> None:
    """This repo shares job ids between `ci.yml` and `publish.yml`.

    Letting the last file parsed win would read the wrong workflow's triggers, which is exactly
    what the trigger check above exists to catch.
    """
    directory = _all_required(tmp_path, "on:\n  pull_request:")
    (directory / "b-other.yml").write_text(
        "name: Other\non:\n  pull_request:\njobs:\n"
        f"  {A_REQUIRED_JOB_ID}:\n    name: Same id elsewhere\n    runs-on: ubuntu-24.04\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="more than one workflow"):
        harden_github.required_contexts(directory)


def test_a_release_only_twin_does_not_shadow_the_pull_request_job(tmp_path: Path) -> None:
    """The real shape: an id in both `ci.yml` and a release-only workflow resolves to `ci.yml`."""
    directory = _all_required(tmp_path, "on:\n  pull_request:")
    (directory / "z-publish.yml").write_text(
        "name: Publish\non:\n  release:\n    types: [published]\njobs:\n"
        f"  {A_REQUIRED_JOB_ID}:\n    name: The same job, release-time\n"
        "    runs-on: ubuntu-24.04\n",
        encoding="utf-8",
    )
    assert [job.workflow for job in harden_github.all_jobs(directory)[A_REQUIRED_JOB_ID]] == [
        "a-ci.yml",
        "z-publish.yml",
    ]
    assert A_REQUIRED_JOB_ID in harden_github.required_contexts(directory)
    assert "The same job, release-time" not in harden_github.required_contexts(directory)


def test_producible_contexts_excludes_anything_that_misses_a_pull_request(tmp_path: Path) -> None:
    directory = _workflow(
        tmp_path,
        "name: CI\non:\n  pull_request:\njobs:\n"
        "  gate:\n    name: Gate\n    runs-on: ubuntu-24.04\n"
        "  gated:\n    name: Gated\n    if: needs.changes.outputs.x == 'true'\n",
        filename="a-ci.yml",
    )
    (directory / "b-filtered.yml").write_text(PATH_FILTERED_PR, encoding="utf-8")
    (directory / "c-dispatch.yml").write_text(NO_PR_TRIGGER, encoding="utf-8")
    assert harden_github.producible_contexts(directory) == {"Gate"}


def test_a_templated_name_cannot_vouch_for_a_required_context(tmp_path: Path) -> None:
    """An underivable name is left out rather than guessed: that can only cause a refusal."""
    body = (
        "name: CI\non:\n  pull_request:\njobs:\n"
        "  verify:\n    name: Verify ${{ matrix.os }}\n    strategy:\n      matrix:\n"
        "        os: [ubuntu-24.04]\n"
    )
    assert harden_github.producible_contexts(_workflow(tmp_path, body)) == set()


# --------------------------------------------------------------------------------------------
# The live read is three states, not one list
# --------------------------------------------------------------------------------------------


def test_absent_required_checks_are_not_collapsed_into_an_empty_match() -> None:
    """The swallowed-key bug, pinned.

    `(payload.get("required_status_checks") or {}).get("contexts") or []` gives the same empty
    list for "the branch requires nothing" and "the branch requires exactly these", which is how
    a report ends up reading as a match while nothing gates anything.
    """
    absent = harden_github.required_checks_of({"enforce_admins": {"enabled": False}})
    assert absent.configured is False
    assert absent.contexts == ()
    assert "ABSENT" in absent.describe()

    empty = harden_github.required_checks_of({"required_status_checks": {"contexts": []}})
    assert empty.configured is True
    assert "EMPTY" in empty.describe()

    populated = harden_github.required_checks_of(
        {"required_status_checks": {"contexts": ["Verify (ubuntu-24.04)"]}}
    )
    assert populated.contexts == ("Verify (ubuntu-24.04)",)
    assert "1 context(s) required" in populated.describe()

    assert len({absent.describe(), empty.describe(), populated.describe()}) == 3
    assert absent.gates_nothing and empty.gates_nothing and not populated.gates_nothing


def test_an_unreadable_protection_endpoint_is_its_own_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(harden_github, "_gh", lambda args, stdin=None: (False, "404"))
    checks = harden_github.live_required_checks("kphutt/gdmutant")
    assert checks == harden_github.LiveRequiredChecks(readable=False, configured=False, error="404")
    assert checks.describe() == "UNREADABLE: 404"
    assert not checks.gates_nothing, "we do not know that it gates nothing; we could not ask"


@pytest.mark.usefixtures("_has_gh")
def test_check_says_absent_loudly_instead_of_printing_a_row_of_matches(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The live gdmutant state: protection is enabled, but no required check exists at all."""
    monkeypatch.setattr(harden_github, "_gh", _FakeGh(None))

    assert harden_github.main(["kphutt/gdmutant", "--check"]) == 0
    out = capsys.readouterr().out

    assert "requires NO status checks at all" in out
    for context in EXPECTED_CONTEXTS:
        assert f"[ABSENT/spec] {context}" in out, "an absent live check must never read as a match"
        assert f"[  live/spec] {context}" not in out
    assert "would ADD" in out


@pytest.mark.usefixtures("_has_gh")
def test_check_reports_a_true_match_differently_from_an_absent_set(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # "Live" must include the App checks too: `--check` now compares against
    # `all_required_contexts()`, so a live set missing them would show a real (and correctly
    # reported) ADD, not a true match.
    live = [*EXPECTED_CONTEXTS, *harden_github.REQUIRED_APP_CHECKS]
    monkeypatch.setattr(harden_github, "_gh", _FakeGh(live))

    assert harden_github.main(["kphutt/gdmutant", "--check"]) == 0
    out = capsys.readouterr().out

    assert "requires NO status checks at all" not in out
    assert "ABSENT" not in out
    assert "would ADD" not in out
    for context in live:
        assert f"[  live/spec] {context}" in out


@pytest.mark.usefixtures("_has_gh")
def test_check_still_reports_when_the_spec_cannot_be_derived(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--check` is the diagnostic, so a derivation failure is reported, not hidden behind."""

    def _boom(*_args: object, **_kwargs: object) -> list[str]:
        raise ValueError("no pull request triggers ci.yml")

    monkeypatch.setattr(harden_github, "required_contexts", _boom)
    fake = _FakeGh(None)
    monkeypatch.setattr(harden_github, "_gh", fake)

    assert harden_github.main(["kphutt/gdmutant", "--check"]) == 1
    out = capsys.readouterr().out
    assert "cannot be derived" in out
    assert "no pull request triggers ci.yml" in out
    assert "no contexts on either side" in out
    assert all("-X" not in call for call in fake.calls), "--check must not send a write"


# --------------------------------------------------------------------------------------------
# The ratchet guards BOTH directions
# --------------------------------------------------------------------------------------------


@pytest.mark.usefixtures("_has_gh")
def test_write_is_refused_when_a_required_context_can_never_report(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The add direction.

    Dropping a live check was already refused; adding a context nothing can report was not, and
    that is precisely what a `workflow_dispatch`-only workflow leaves behind.
    """
    monkeypatch.setattr(
        harden_github, "required_contexts", lambda *a, **k: ["Verify", *EXPECTED_CONTEXTS]
    )
    fake = _FakeGh(None)
    monkeypatch.setattr(harden_github, "_gh", fake)

    assert harden_github.main(["kphutt/gdmutant"]) == 1
    assert not fake.wrote_protection()
    out = capsys.readouterr().out
    assert "no job reports ['Verify'] on a pull request" in out
    assert "enforce_admins" in out, "the refusal must name the escape hatch the same write closes"


@pytest.mark.usefixtures("_has_gh")
def test_write_is_refused_when_no_required_job_can_run_on_a_pull_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """End to end: workflows with no pull_request trigger refuse the run before any write."""
    monkeypatch.setattr(harden_github, "WORKFLOWS", _all_required(tmp_path, DISPATCH_ONLY))
    fake = _FakeGh(None)
    monkeypatch.setattr(harden_github, "_gh", fake)

    assert harden_github.main(["kphutt/gdmutant"]) == 1
    assert not fake.wrote_protection()


@pytest.mark.usefixtures("_has_gh")
def test_write_proceeds_onto_a_branch_that_requires_nothing_when_the_checks_are_real(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Adding checks to an unguarded branch is the script's job.

    Only unreportable ones are refused, so the add-direction ratchet must not become a blanket
    refusal to ever raise the gate.
    """
    fake = _FakeGh(None)
    monkeypatch.setattr(harden_github, "_gh", fake)

    assert harden_github.main(["kphutt/gdmutant"]) == 0
    assert fake.wrote_protection()


_NUMBER_WORDS = {6: "six", 7: "seven", 8: "eight"}


def test_codeowners_stated_check_count_matches_the_derived_list() -> None:
    # CODEOWNERS' "nine status checks" prose has no code tying it to REQUIRED_JOBS/
    # REQUIRED_APP_CHECKS -- the automated review caught exactly this drifting once already (six ->
    # eight, when Socket Security was added) before anything here would have noticed. Pin the
    # number so a future edit to either constant fails loud instead of leaving stale prose behind.
    codeowners = (_REPO_ROOT / ".github" / "CODEOWNERS").read_text(encoding="utf-8")
    assert "nine status checks" in codeowners, (
        "CODEOWNERS' stated count has changed -- update this test's expected number too, "
        "not just the one in that comment"
    )
    assert len(harden_github.all_required_contexts()) == 9
    # The count alone lets the list drift while the number stays right: name each one too.
    for context in harden_github.all_required_contexts():
        assert f"`{context}`" in codeowners, f"CODEOWNERS does not name {context!r}"
    # The "workflow-derived seven" in the Socket Security paragraph is the job-derived part.
    assert f"workflow-derived {_NUMBER_WORDS[len(harden_github.required_contexts())]}" in codeowners


# --------------------------------------------------------------------------------------------
# Deployment branch policies. The gap these close: every other check in the script reads branch
# protection, so an environment silently reverting to "no policy, every ref may publish" was
# invisible to all of them -- which is exactly how `testpypi` came to have none while two shipping
# docs described the policy as live (2026-09-07).
# --------------------------------------------------------------------------------------------


def test_absent_policy_reads_as_dangerous_not_as_an_empty_match() -> None:
    # `deployment_branch_policy: null` means EVERY ref may deploy. Collapsing that to an empty set
    # would make the most dangerous state render identically to a satisfied one.
    absent = harden_github.LiveEnvironmentPolicy(readable=True, absent=True)
    assert "EVERY ref" in absent.describe()
    assert absent.missing((("v*", "tag"),)) == {("v*", "tag")}

    unreadable = harden_github.LiveEnvironmentPolicy(readable=False, absent=False)
    assert "UNREADABLE" in unreadable.describe()

    empty = harden_github.LiveEnvironmentPolicy(readable=True, absent=False)
    assert "EMPTY" in empty.describe()  # policies on, but nothing allowed -- distinct from absent


def test_a_satisfied_environment_is_missing_nothing() -> None:
    required = harden_github.REQUIRED_ENVIRONMENTS["testpypi"]
    live = harden_github.LiveEnvironmentPolicy(
        readable=True, absent=False, policies=frozenset(required)
    )
    assert live.missing(required) == set()


def test_an_extra_live_policy_is_reported_but_never_counted_as_missing() -> None:
    # Extras are surfaced, never deleted: silently removing a deliberate manual addition would make
    # this script REDUCE a control it exists to hold.
    required = harden_github.REQUIRED_ENVIRONMENTS["pypi"]
    live = harden_github.LiveEnvironmentPolicy(
        readable=True, absent=False, policies=frozenset({*required, ("release/*", "branch")})
    )
    assert live.missing(required) == set()
    assert ("release/*", "branch") in live.policies


def test_required_environments_match_what_the_release_runbook_documents() -> None:
    # docs/releasing.md is the operator-facing description of these gates. If the spec here and the
    # runbook disagree, one of them is lying to whoever reads it -- the "two paths that should
    # agree" shape. Pins the direction that actually bit: `testpypi` must allow `main` (a rehearsal
    # builds an untagged commit on purpose) while `pypi` must NOT.
    assert ("main", "branch") in harden_github.REQUIRED_ENVIRONMENTS["testpypi"]
    assert ("main", "branch") not in harden_github.REQUIRED_ENVIRONMENTS["pypi"]
    assert ("v*", "tag") in harden_github.REQUIRED_ENVIRONMENTS["pypi"]

    runbook = (Path(__file__).resolve().parent.parent / "docs" / "releasing.md").read_text(
        encoding="utf-8"
    )
    assert "deployment-branch-policies" in runbook


@pytest.mark.usefixtures("_has_gh")
def test_a_run_adds_a_missing_deployment_branch_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The regression this closes end to end: an environment with no policy at all must be detected
    # and written, not merely reported. Before environments were managed here, a converge run
    # touched them not at all, so `testpypi` sat wide open while the tree said otherwise.
    fake = _FakeGh(list(EXPECTED_CONTEXTS), environments_absent=True)
    monkeypatch.setattr(harden_github, "_gh", fake)

    assert harden_github.main(["kphutt/gdmutant"]) == 0
    for environment in harden_github.REQUIRED_ENVIRONMENTS:
        assert fake.wrote_environment_policy(environment), environment


@pytest.mark.usefixtures("_has_gh")
def test_a_converged_environment_is_not_rewritten(monkeypatch: pytest.MonkeyPatch) -> None:
    # Idempotence: POSTing a policy that already exists is an error, so a converged environment
    # must be left alone rather than blindly re-POSTed on every run.
    fake = _FakeGh(list(EXPECTED_CONTEXTS))
    monkeypatch.setattr(harden_github, "_gh", fake)

    assert harden_github.main(["kphutt/gdmutant"]) == 0
    for environment in harden_github.REQUIRED_ENVIRONMENTS:
        assert not fake.wrote_environment_policy(environment), environment


@pytest.mark.usefixtures("_has_gh")
def test_environment_converges_even_when_branch_protection_refuses_to_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A branch-protection drift guard must not also skip the environment policies.

    The two are independent controls: one governs who may merge, the other which refs may publish
    to an index. The environment loop originally sat AFTER the `return 1` guards that refuse a
    reducing branch-protection write, so a repo with a required-check drift silently stopped
    converging its publish gate too -- at exactly the moment it was already misconfigured. Caught
    in review of PR #273.
    """
    # A live context the spec does not cover triggers the "would DROP" guard and its `return 1`.
    fake = _FakeGh([*EXPECTED_CONTEXTS, "Some check the spec forgot"], environments_absent=True)
    monkeypatch.setattr(harden_github, "_gh", fake)

    assert harden_github.main(["kphutt/gdmutant"]) == 1  # still refuses the protection write
    assert not fake.wrote_protection()
    # ...but every environment still converged.
    for environment in harden_github.REQUIRED_ENVIRONMENTS:
        assert fake.wrote_environment_policy(environment), environment


@pytest.mark.usefixtures("_has_gh")
def test_an_unreadable_environment_makes_the_run_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed environment READ must fail the run, not just warn.

    `main`'s exit code is the operator's only signal that a converge run actually converged. An
    environment this run could not even read is one whose publish gate went unverified, so exiting
    0 would report success about something never looked at -- the pass-without-checking shape this
    script exists to close. Caught in review of PR #273.
    """
    fake = _FakeGh(list(EXPECTED_CONTEXTS))
    real_call = fake.__call__

    def failing_env_read(args: list[str], *, stdin: str | None = None) -> tuple[bool, str]:
        joined = " ".join(args)
        # Fail only the read of one environment; everything else behaves normally.
        if "/environments/testpypi" in joined and "-X" not in args:
            fake.calls.append(args)
            return False, "boom"
        return real_call(args, stdin=stdin)

    monkeypatch.setattr(harden_github, "_gh", failing_env_read)

    assert harden_github.main(["kphutt/gdmutant"]) == 1
    # The readable one still converged: one bad read must not abandon the rest.
    assert not fake.wrote_environment_policy("testpypi")


# --- immutable releases -------------------------------------------------------------------------


@pytest.mark.usefixtures("_has_gh")
def test_a_run_turns_on_immutable_releases(monkeypatch: pytest.MonkeyPatch) -> None:
    # The docs pin the action by release tag, which is only safe while a release cannot change.
    fake = _FakeGh(list(EXPECTED_CONTEXTS), immutable=False)
    monkeypatch.setattr(harden_github, "_gh", fake)

    assert harden_github.main(["kphutt/gdmutant"]) == 0
    assert any(
        call[-1] == "repos/kphutt/gdmutant/immutable-releases" and "PUT" in call
        for call in fake.calls
    )


@pytest.mark.usefixtures("_has_gh")
def test_a_failed_immutable_releases_write_fails_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeGh(list(EXPECTED_CONTEXTS))

    def refuse(args: list[str], *, stdin: str | None = None) -> tuple[bool, str]:
        if "immutable-releases" in " ".join(args) and "PUT" in args:
            return False, "forbidden"
        return fake(args, stdin=stdin)

    monkeypatch.setattr(harden_github, "_gh", refuse)

    assert harden_github.main(["kphutt/gdmutant"]) == 1


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ((True, '{"enabled": true, "enforced_by_owner": false}'), True),
        ((True, '{"enabled": false, "enforced_by_owner": false}'), False),
        ((False, "HTTP 404"), None),
        ((True, "not json"), None),
        ((True, "[]"), None),
        ((True, '{"enabled": "yes"}'), None),
        ((True, "{}"), None),
    ],
)
def test_immutable_releases_read_never_guesses(
    monkeypatch: pytest.MonkeyPatch, answer: tuple[bool, str], expected: bool | None
) -> None:
    # "Could not ask" must never come back as a confirmed True, or --check would vouch for a
    # setting it never read.
    monkeypatch.setattr(harden_github, "_gh", lambda args, stdin=None: answer)
    assert harden_github.immutable_releases_enabled("kphutt/gdmutant") is expected


@pytest.mark.usefixtures("_has_gh")
@pytest.mark.parametrize(("immutable", "warned"), [(True, False), (False, True)])
def test_check_fails_and_warns_when_releases_are_not_immutable(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    immutable: bool,
    warned: bool,
) -> None:
    monkeypatch.setattr(harden_github, "_gh", _FakeGh(list(EXPECTED_CONTEXTS), immutable=immutable))

    assert harden_github.main(["kphutt/gdmutant", "--check"]) == (1 if warned else 0)
    out = capsys.readouterr().out
    assert ("Immutable releases are not confirmed on" in out) is warned
    assert ("DISABLED" in out) is warned


@pytest.mark.usefixtures("_has_gh")
def test_check_fails_when_immutable_releases_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # An unreadable setting is not a confirmed one: --check must say so, not stay quiet.
    fake = _FakeGh(list(EXPECTED_CONTEXTS))

    def unreadable(args: list[str], *, stdin: str | None = None) -> tuple[bool, str]:
        if " ".join(args).endswith("/immutable-releases"):
            return False, "HTTP 403"
        return fake(args, stdin=stdin)

    monkeypatch.setattr(harden_github, "_gh", unreadable)

    assert harden_github.main(["kphutt/gdmutant", "--check"]) == 1
    assert "Immutable releases are not confirmed on" in capsys.readouterr().out


@pytest.mark.usefixtures("_has_gh")
def test_a_run_fails_when_the_write_lands_but_releases_read_back_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The PUT reports success, yet the setting is still off (an org policy, a changed API). A run
    # that trusted the write alone would exit 0 about a control that is not there.
    fake = _FakeGh(list(EXPECTED_CONTEXTS), immutable=False, put_takes_effect=False)
    monkeypatch.setattr(harden_github, "_gh", fake)

    assert harden_github.main(["kphutt/gdmutant"]) == 1


@pytest.mark.usefixtures("_has_gh")
def test_a_run_fails_when_immutable_releases_cannot_be_read_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeGh(list(EXPECTED_CONTEXTS))

    def unreadable(args: list[str], *, stdin: str | None = None) -> tuple[bool, str]:
        if " ".join(args).endswith("/immutable-releases") and "-X" not in args:
            return False, "HTTP 403"
        return fake(args, stdin=stdin)

    monkeypatch.setattr(harden_github, "_gh", unreadable)

    assert harden_github.main(["kphutt/gdmutant"]) == 1


# --- GM-33: settings that --check watches but never writes ---------------------------------------

_WATCHED_LABELS = (
    "tag ruleset",
    "private vulnerability reporting",
    "environment admin bypass",
    "actions SHA pinning required",
    "secret scanning non-provider",
    "secret scanning validity checks",
)


def _repo_answer(**status: str) -> tuple[bool, str]:
    block = {f"secret_scanning_{k}": {"status": v} for k, v in status.items()}
    return True, json.dumps({"security_and_analysis": block})


def _check(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    overrides: dict[str, tuple[bool, str]] | None = None,
) -> tuple[int, str]:
    monkeypatch.setattr(harden_github, "_gh", _FakeGh(list(EXPECTED_CONTEXTS), overrides=overrides))
    code = harden_github.main(["kphutt/gdmutant", "--check"])
    return code, capsys.readouterr().out


@pytest.mark.usefixtures("_has_gh")
def test_check_prints_each_watched_setting_and_finds_no_drift_at_todays_values(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = _check(monkeypatch, capsys)

    assert code == 0
    for label in _WATCHED_LABELS:
        assert label in out
    assert "DRIFTED" not in out
    assert "could not be read" not in out
    assert f"    {'branch protection (main)':34} ENABLED" in out.splitlines()


_DRIFTS = [
    (
        "tag ruleset",
        {"/rulesets/7": (True, json.dumps({**TODAY_TAG_RULESET, "enforcement": "disabled"}))},
    ),
    (
        "tag ruleset",
        {"/rulesets/7": (True, json.dumps({**TODAY_TAG_RULESET, "rules": [{"type": "deletion"}]}))},
    ),
    (
        "tag ruleset",
        {
            "/rulesets/7": (
                True,
                json.dumps({**TODAY_TAG_RULESET, "bypass_actors": [{"actor_id": 5}]}),
            )
        },
    ),
    ("tag ruleset", {"/rulesets": (True, "[]")}),
    (
        "private vulnerability reporting",
        {"/private-vulnerability-reporting": (True, '{"enabled": false}')},
    ),
    ("environment admin bypass", {"/environments/pypi": (True, '{"can_admins_bypass": false}')}),
    (
        "actions SHA pinning required",
        {"/actions/permissions": (True, '{"enabled": true, "sha_pinning_required": false}')},
    ),
    (
        "secret scanning non-provider",
        {
            "kphutt/gdmutant": _repo_answer(
                non_provider_patterns="enabled", validity_checks="disabled"
            )
        },
    ),
    (
        "secret scanning validity checks",
        {
            "kphutt/gdmutant": _repo_answer(
                non_provider_patterns="disabled", validity_checks="enabled"
            )
        },
    ),
]


@pytest.mark.usefixtures("_has_gh")
@pytest.mark.parametrize(("label", "overrides"), _DRIFTS)
def test_check_reports_a_watched_setting_that_differs_from_today(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    label: str,
    overrides: dict[str, tuple[bool, str]],
) -> None:
    code, out = _check(monkeypatch, capsys, overrides)

    assert code == 1
    assert f"'{label}' DRIFTED" in out
    assert out.count("DRIFTED") == 1, "only the changed setting is reported"


@pytest.mark.usefixtures("_has_gh")
@pytest.mark.parametrize(
    ("label", "overrides"),
    [
        ("tag ruleset", {"/rulesets": (False, "HTTP 403")}),
        ("tag ruleset", {"/rulesets": (True, "not json")}),
        ("tag ruleset", {"/rulesets/7": (False, "HTTP 403")}),
        ("tag ruleset", {"/rulesets/7": (True, "{}")}),
        (
            "private vulnerability reporting",
            {"/private-vulnerability-reporting": (False, "HTTP 404")},
        ),
        ("private vulnerability reporting", {"/private-vulnerability-reporting": (True, "{}")}),
        ("environment admin bypass", {"/environments/testpypi": (False, "HTTP 403")}),
        ("environment admin bypass", {"/environments/pypi": (True, "{}")}),
        ("actions SHA pinning required", {"/actions/permissions": (False, "HTTP 403")}),
        ("actions SHA pinning required", {"/actions/permissions": (True, '{"enabled": true}')}),
        ("secret scanning non-provider", {"kphutt/gdmutant": (True, "{}")}),
        ("secret scanning validity checks", {"kphutt/gdmutant": (False, "HTTP 500")}),
    ],
)
def test_check_fails_on_a_watched_read_that_failed_or_came_back_empty(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    label: str,
    overrides: dict[str, tuple[bool, str]],
) -> None:
    code, out = _check(monkeypatch, capsys, overrides)

    assert code == 1
    assert f"'{label}' could not be read" in out
    assert "DRIFTED" not in out


@pytest.mark.usefixtures("_has_gh")
def test_a_converge_run_neither_reads_nor_fails_on_watched_settings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Check-only: the apply path writes none of these, so it must not fail on them either."""
    fake = _FakeGh(
        list(EXPECTED_CONTEXTS), overrides={"/private-vulnerability-reporting": (False, "x")}
    )
    monkeypatch.setattr(harden_github, "_gh", fake)

    assert harden_github.main(["kphutt/gdmutant"]) == 0
    assert "Watched settings" not in capsys.readouterr().out
    assert not any("private-vulnerability-reporting" in " ".join(c) for c in fake.calls)


def _watched(monkeypatch: pytest.MonkeyPatch, overrides: dict[str, tuple[bool, str]]) -> dict:
    monkeypatch.setattr(harden_github, "_gh", _FakeGh(list(EXPECTED_CONTEXTS), overrides=overrides))
    repo = json.loads(_FakeGh([])(["api", "repos/kphutt/gdmutant"])[1])
    return {s.label: s for s in harden_github.watched_settings("kphutt/gdmutant", repo)}


@pytest.mark.parametrize(
    ("label", "overrides"),
    [
        # A failed call whose body still parses must not be read as an answer.
        (
            "private vulnerability reporting",
            {"/private-vulnerability-reporting": (False, '{"enabled": true}')},
        ),
        (
            "actions SHA pinning required",
            {"/actions/permissions": (False, '{"sha_pinning_required": true}')},
        ),
        # A number is not a bool, even though 1 == True.
        (
            "actions SHA pinning required",
            {"/actions/permissions": (True, '{"sha_pinning_required": 1}')},
        ),
        (
            "private vulnerability reporting",
            {"/private-vulnerability-reporting": (True, '{"enabled": "true"}')},
        ),
        # Malformed ruleset shapes.
        ("tag ruleset", {"/rulesets": (True, '["x"]')}),
        ("tag ruleset", {"/rulesets": (True, '{"id": 7}')}),
        ("tag ruleset", {"/rulesets/7": (True, json.dumps({**TODAY_TAG_RULESET, "rules": None}))}),
        (
            "tag ruleset",
            {"/rulesets/7": (True, json.dumps({**TODAY_TAG_RULESET, "conditions": {}}))},
        ),
        (
            "tag ruleset",
            {"/rulesets/7": (True, json.dumps({**TODAY_TAG_RULESET, "bypass_actors": None}))},
        ),
        # An unknown scanning status is not a status.
        (
            "secret scanning validity checks",
            {
                "kphutt/gdmutant": (
                    True,
                    json.dumps(
                        {
                            "security_and_analysis": {
                                "secret_scanning_validity_checks": {"status": "pending"}
                            }
                        }
                    ),
                )
            },
        ),
    ],
)
def test_a_malformed_watched_answer_reads_as_unreadable(
    monkeypatch: pytest.MonkeyPatch, label: str, overrides: dict[str, tuple[bool, str]]
) -> None:
    if label.startswith("secret scanning"):
        monkeypatch.setattr(harden_github, "_gh", lambda args, stdin=None: (True, "{}"))
        repo = json.loads(overrides["kphutt/gdmutant"][1])
        found = {s.label: s for s in harden_github.watched_settings("kphutt/gdmutant", repo)}
    else:
        found = _watched(monkeypatch, overrides)
    assert found[label].live is None


def test_a_tag_ruleset_that_excludes_a_ref_is_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    narrowed = {
        **TODAY_TAG_RULESET,
        "conditions": {"ref_name": {"exclude": ["refs/tags/v1"], "include": ["~ALL"]}},
    }
    found = _watched(monkeypatch, {"/rulesets/7": (True, json.dumps(narrowed))})
    assert found["tag ruleset"].drifted
    assert found["tag ruleset"].live is not None


def _ruleset(**changes: object) -> tuple[bool, str]:
    return True, json.dumps({**TODAY_TAG_RULESET, **changes})


@pytest.mark.parametrize(
    "overrides",
    [
        {"/rulesets/7": _ruleset(rules=[{"type": "deletion"}, "junk"])},
        {"/rulesets/7": _ruleset(rules=[{"type": "deletion"}, {}])},
        {"/rulesets/7": _ruleset(rules=[{"type": 5}])},
        {"/rulesets/7": _ruleset(enforcement=None)},
        {"/rulesets/7": _ruleset(enforcement=1)},
        {"/rulesets/7": _ruleset(conditions={"ref_name": {"exclude": [], "include": None}})},
        {"/rulesets/7": _ruleset(conditions={"ref_name": {"exclude": []}})},
        {"/rulesets/7": _ruleset(conditions={"ref_name": {"include": ["~ALL"], "exclude": None}})},
        {"/rulesets/7": _ruleset(conditions={"ref_name": {"include": ["~ALL", 3], "exclude": []}})},
        {"/rulesets": (True, json.dumps([{"id": 7}]))},
        {"/rulesets": (True, json.dumps([{"id": "7", "target": "tag"}]))},
        {"/rulesets": (True, json.dumps([{"target": "tag"}]))},
        {"/rulesets": (True, json.dumps([{"id": True, "target": "tag"}]))},
    ],
)
def test_a_malformed_ruleset_field_is_refused_not_skipped(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, tuple[bool, str]]
) -> None:
    found = _watched(monkeypatch, overrides)
    assert found["tag ruleset"].live is None


def test_a_non_object_security_block_reads_as_unreadable() -> None:
    for block in ("on", ["x"], 3):
        repo = {"security_and_analysis": block}
        assert harden_github._scanning_status(repo, "secret_scanning_validity_checks") is None


def test_a_boolean_ruleset_id_is_refused_even_when_its_url_would_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found = _watched(
        monkeypatch,
        {
            "/rulesets": (True, json.dumps([{"id": True, "target": "tag"}])),
            "/rulesets/True": _ruleset(),
        },
    )
    assert found["tag ruleset"].live is None


# --- what a run sends, and what it reads ---------------------------------------------------------


def _sends(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, object]]:
    """Every write of one run onto a repository whose publish environments have no policy."""
    fake = _FakeGh(None, environments_absent=True)
    monkeypatch.setattr(harden_github, "_gh", fake)
    assert harden_github.main([]) == 0  # no argument, so the default repository is pinned too
    return fake.sent


_CUSTOM_REFS_ONLY = {
    "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True}
}
_ENV = "repos/kphutt/gdmutant/environments"


@pytest.mark.usefixtures("_has_gh")
def test_a_run_sends_exactly_the_wanted_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Written out in full: a flipped value here is a weaker repository, not a cosmetic change."""
    repo = "repos/kphutt/gdmutant"
    assert _sends(monkeypatch) == [
        (
            f"api -X PATCH {repo} --input -",
            {
                "delete_branch_on_merge": True,
                "allow_squash_merge": True,
                "allow_merge_commit": False,
                "allow_rebase_merge": False,
                "allow_auto_merge": True,
            },
        ),
        (
            f"api -X PUT {repo}/actions/permissions/workflow --input -",
            {"default_workflow_permissions": "read", "can_approve_pull_request_reviews": False},
        ),
        (f"api -X PUT {repo}/vulnerability-alerts", None),
        (f"api -X PUT {repo}/automated-security-fixes", None),
        (f"api -X PUT {repo}/immutable-releases", None),
        (
            f"api -X PATCH {repo} --input -",
            {
                "security_and_analysis": {
                    "secret_scanning": {"status": "enabled"},
                    "secret_scanning_push_protection": {"status": "enabled"},
                }
            },
        ),
        (f"api -X PUT {_ENV}/pypi --input -", _CUSTOM_REFS_ONLY),
        (f"api -X POST {_ENV}/pypi/deployment-branch-policies -f name=v* -f type=tag", None),
        (f"api -X PUT {_ENV}/testpypi --input -", _CUSTOM_REFS_ONLY),
        (
            f"api -X POST {_ENV}/testpypi/deployment-branch-policies -f name=main -f type=branch",
            None,
        ),
        (f"api -X POST {_ENV}/testpypi/deployment-branch-policies -f name=v* -f type=tag", None),
        (
            f"api -X PUT {repo}/branches/main/protection "
            "-H Accept: application/vnd.github+json --input -",
            {
                "required_status_checks": {
                    "strict": True,
                    "contexts": [*EXPECTED_CONTEXTS, *harden_github.REQUIRED_APP_CHECKS],
                },
                "enforce_admins": True,
                "required_pull_request_reviews": {
                    "required_approving_review_count": 0,
                    "require_code_owner_reviews": False,
                },
                "restrictions": None,
                "allow_force_pushes": False,
                "allow_deletions": False,
                "required_conversation_resolution": True,
            },
        ),
    ]


@pytest.mark.usefixtures("_has_gh")
def test_a_dry_run_prints_each_write_a_real_run_would_send(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent = _sends(monkeypatch)
    capsys.readouterr()

    assert harden_github.main(["kphutt/gdmutant", "--dry-run"]) == 0
    printed = [line.strip() for line in capsys.readouterr().out.splitlines() if "  gh api " in line]
    assert printed == [
        f"gh {args.removesuffix(' --input -')}  "
        + ("(no body)" if payload is None else json.dumps(payload))
        for args, payload in sent
    ]


@pytest.mark.parametrize(
    ("code", "expected"), [(0, (True, "answer")), (1, (False, "noise")), (-1, (False, "noise"))]
)
def test_gh_reports_success_only_for_exit_code_zero(
    monkeypatch: pytest.MonkeyPatch, code: int, expected: tuple[bool, str]
) -> None:
    def run(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        assert command == ["gh", "api", "x"]
        assert options["input"] == "body"
        assert options["capture_output"] is True
        return subprocess.CompletedProcess(command, code, "answer\n", "noise\n")

    monkeypatch.setattr(harden_github.subprocess, "run", run)
    assert harden_github._gh(["api", "x"], stdin="body") == expected


@pytest.mark.parametrize(
    ("code", "stdout", "stderr", "expected"),
    [
        (0, "", "text\n", (True, "text")),
        (1, "", "gh: HTTP 403\n", (False, "gh: HTTP 403")),
        (1, "text\n", "", (False, "text")),
        (1, "<html>\n<h1>502</h1>\n", "gh: HTTP 502\n", (False, "gh: HTTP 502")),
    ],
)
def test_gh_returns_the_reason_of_a_failure_and_falls_back_to_the_other_stream(
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    stdout: str,
    stderr: str,
    expected: tuple[bool, str],
) -> None:
    done = subprocess.CompletedProcess(["gh"], code, stdout, stderr)
    monkeypatch.setattr(harden_github.subprocess, "run", lambda *_a, **_k: done)
    assert harden_github._gh(["api", "x"]) == expected


@pytest.mark.parametrize("unread", ["/environments/pypi", "/pypi/deployment-branch-policies"])
def test_an_environment_that_cannot_be_read_is_neither_absent_nor_satisfied(
    monkeypatch: pytest.MonkeyPatch, unread: str
) -> None:
    monkeypatch.setattr(harden_github, "_gh", _FakeGh(None, overrides={unread: (False, "boom")}))
    policy = harden_github.live_environment_policy("kphutt/gdmutant", "pypi")
    assert policy == harden_github.LiveEnvironmentPolicy(readable=False, absent=False, error="boom")


def test_an_environment_with_no_policy_reads_as_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harden_github, "_gh", _FakeGh(None, environments_absent=True))
    policy = harden_github.live_environment_policy("kphutt/gdmutant", "pypi")
    assert policy == harden_github.LiveEnvironmentPolicy(readable=True, absent=True)


@pytest.mark.usefixtures("_has_gh")
def test_check_names_the_refs_that_may_publish_and_any_it_does_not_manage(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    listed = {"branch_policies": [{"name": "v*", "type": "tag"}, {"name": "dev"}]}
    path = "/pypi/deployment-branch-policies"
    _, out = _check(monkeypatch, capsys, {path: (True, json.dumps(listed))})
    assert "dev (branch), v* (tag)" in out
    assert "'pypi' also allows (not managed here): [('dev', 'branch')]" in out
    assert "main (branch), v* (tag)" in out
    assert "would ADD to" not in out

    _, out = _check(monkeypatch, capsys, {path: (True, '{"branch_policies": []}')})
    assert "would ADD to 'pypi': [('v*', 'tag')]" in out


@pytest.mark.usefixtures("_has_gh")
def test_check_does_not_call_unreadable_protection_absent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A bare 404 can also mean a wrong name or a token that may not look.
    code, out = _check(monkeypatch, capsys, {PROTECTION: (False, "gh: Not Found (HTTP 404)")})
    assert code == 1
    lines = [line.removeprefix(SKIP) for line in out.splitlines()]
    assert f"    {'branch protection (main)':34} ?" in lines
    assert "Branch protection on 'main' could not be read, so this run fails." in lines
    assert f"[     ?/spec] {EXPECTED_CONTEXTS[0]}" in out
    assert f"    {'required status checks':34} UNREADABLE: gh: Not Found (HTTP 404)" in lines
    assert "requires NO status checks at all" not in out


@pytest.mark.usefixtures("_has_gh")
def test_check_reads_an_unprotected_branch_as_an_answer(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = _check(monkeypatch, capsys, {PROTECTION: (False, NOT_PROTECTED)})
    assert code == 0
    assert f"    {'branch protection (main)':34} not set" in out.splitlines()
    assert f"    {'required status checks':34} ABSENT" in out
    assert "could not be read" not in out
    assert "requires NO status checks at all" in out


@pytest.mark.usefixtures("_has_gh")
@pytest.mark.parametrize("environment", ["pypi", "testpypi"])
def test_check_fails_when_a_publish_environment_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], environment: str
) -> None:
    path = f"/{environment}/deployment-branch-policies"
    code, out = _check(monkeypatch, capsys, {path: (False, "HTTP 502")})
    assert code == 1
    assert f"    {environment:34} UNREADABLE: HTTP 502" in out.splitlines()


@pytest.mark.usefixtures("_has_gh")
def test_a_run_that_cannot_read_protection_does_not_write_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _FakeGh(["A check this spec lacks"], overrides={PROTECTION: (False, "HTTP 502")})
    monkeypatch.setattr(harden_github, "_gh", fake)
    assert harden_github.main(["kphutt/gdmutant"]) == 1
    assert not [sent for sent, _ in fake.sent if PROTECTION in sent]
    out = capsys.readouterr().out
    assert out.endswith(
        f"{SKIP}Branch protection NOT written: the live checks could not be read, so this run "
        "can't\n         tell whether the write would drop one. Fix the read, then re-run.\n"
        "         UNREADABLE: HTTP 502\n"
    )


@pytest.mark.usefixtures("_has_gh")
def test_a_run_that_cannot_read_an_environment_says_why(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _FakeGh([], overrides={"/environments/pypi": (False, "HTTP 502")})
    monkeypatch.setattr(harden_github, "_gh", fake)
    assert harden_github.main(["kphutt/gdmutant"]) == 1
    assert (
        f"{SKIP}Could not read the 'pypi' environment; its policy was NOT verified.\n"
        "         UNREADABLE: HTTP 502\n"
    ) in capsys.readouterr().out


@pytest.mark.parametrize(
    ("answer", "shown"), [("gh: HTTP 403\nmore", "         gh: HTTP 403\n"), ("", "")]
)
def test_a_refused_write_says_what_github_answered(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: str,
    shown: str,
) -> None:
    monkeypatch.setattr(harden_github, "_gh", lambda args, stdin=None: (False, answer))
    assert not harden_github._apply("desc", ["x"], None, "Could not set it.", dry_run=False)
    assert capsys.readouterr().out == f"{SKIP}Could not set it.\n{shown}"


def test_an_answer_carries_no_error() -> None:
    assert harden_github.LiveRequiredChecks(readable=True, configured=False).error == ""
    assert harden_github.LiveEnvironmentPolicy(readable=True, absent=True).error == ""


def test_a_failed_answer_is_cut_to_its_first_line() -> None:
    assert harden_github._first_line("x" * 141 + "\nsecond") == "x" * 140
    assert harden_github._first_line("") == "gh printed nothing"


@pytest.mark.usefixtures("_has_gh")
def test_check_warns_about_a_drop_and_about_a_check_nothing_reports(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(harden_github, "_gh", _FakeGh(["Only live"]))
    monkeypatch.setattr(harden_github, "all_producible_contexts", lambda: {EXPECTED_CONTEXTS[0]})
    harden_github.main(["kphutt/gdmutant", "--check"])
    out = capsys.readouterr().out
    assert "would DROP: ['Only live']" in out
    wanted = [*EXPECTED_CONTEXTS[1:], *harden_github.REQUIRED_APP_CHECKS]
    assert f"NO job can report on a pull request: {sorted(wanted)}" in out


@pytest.mark.usefixtures("_has_gh")
def test_check_shows_the_value_it_read_or_a_question_mark(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    label = f"{'actions SHA pinning required':34}"
    _, out = _check(monkeypatch, capsys)
    assert f"{label} on\n" in out
    _, out = _check(monkeypatch, capsys, {"/actions/permissions": (False, "boom")})
    assert f"{label} ?\n" in out


def test_a_run_without_gh_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Every program but `gh` is found, so looking up any other name fails this test.
    monkeypatch.setattr(harden_github.shutil, "which", lambda name: None if name == "gh" else name)
    monkeypatch.setattr(harden_github, "_gh", lambda *_a, **_k: pytest.fail("gh was called"))
    assert harden_github.main(["kphutt/gdmutant"]) == 1
    assert "gh CLI not found" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("raw", "value"),
    [("''", ""), ("'a'", "a"), ("'", "'"), ("'a", "'a"), ("a'", "a'"), ("aba", "aba")],
)
def test_only_a_matching_pair_of_quotes_is_removed(raw: str, value: str) -> None:
    assert harden_github._scalar(raw) == value


def test_matrix_exclude_is_rejected_rather_than_guessed(tmp_path: Path) -> None:
    body = (
        "on:\n  pull_request:\njobs:\n  verify:\n    strategy:\n      matrix:\n"
        "        os: [a, b]\n        exclude:\n          - os: b\n"
    )
    with pytest.raises(ValueError, match="exclude"):
        harden_github.all_jobs(_workflow(tmp_path, body))


@pytest.mark.parametrize("event", ["pull_request", "pull_request_target"])
@pytest.mark.parametrize("filename", ["ci.yml", "ci.yaml"])
def test_both_file_endings_and_both_review_events_are_read(
    tmp_path: Path, event: str, filename: str
) -> None:
    body = f"on:\n  {event}:\njobs:\n  gate:\n    name: Gate\n"
    workflows = _workflow(tmp_path, body, filename)
    assert harden_github.producible_contexts(workflows) == {"Gate"}


def test_only_keys_under_jobs_are_jobs(tmp_path: Path) -> None:
    body = "on:\n  push:\njobs:\n  gate:\n    name: Gate\ndefaults:\n  run:\n    shell: bash\n"
    path = _workflow(tmp_path, body) / "ci.yml"
    assert set(harden_github.parse_workflow(path)) == {"gate"}


def test_a_comment_inside_on_does_not_end_it() -> None:
    lines = ["on:", "  push:", "", "  # and on review", "  pull_request:"]
    assert harden_github.parse_triggers(lines).events == {"push", "pull_request"}


def test_a_job_that_cannot_vouch_does_not_hide_a_later_one_with_its_id(tmp_path: Path) -> None:
    job = "jobs:\n  gate:\n    name: "
    _workflow(tmp_path, f"on:\n  push:\n{job}On push\n", "a.yml")
    _workflow(tmp_path, f"on:\n  pull_request:\n{job}Gate ${{{{ matrix.os }}}}\n", "b.yml")
    directory = _workflow(tmp_path, f"on:\n  pull_request:\n{job}Real\n", "c.yml")
    assert harden_github.producible_contexts(directory) == {"Real"}


def test_a_branch_ruleset_does_not_hide_a_tag_ruleset_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listed = [{"id": 8, "target": "branch"}, {"id": 7, "target": "tag"}]
    found = _watched(monkeypatch, {"/rulesets": (True, json.dumps(listed))})
    assert found["tag ruleset"].live == found["tag ruleset"].wanted
