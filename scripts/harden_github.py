#!/usr/bin/env python3
"""GitHub repo settings as config-as-code — not hand-clicked in the web UI.

Idempotent: re-run any time to converge the remote repo settings to this spec. Each setting is
applied independently: one failed write (a plan-tier limit — some private-repo protections need a
paid plan — an expired token, a changed API shape) does not stop the rest from being attempted. But
the exit code always reflects whether every setting actually landed: any failed write makes the run
exit non-zero, because the exit code is the only signal the operator has that this converged for
real. Re-run after upgrading the plan (or fixing whatever else failed) to pick the rest up.

    python scripts/harden_github.py                 # converge settings
    python scripts/harden_github.py --check         # read live settings + drift, write nothing
    python scripts/harden_github.py --dry-run       # show what would be sent, send nothing
    python scripts/harden_github.py owner/repo      # a different repo

Requires the `gh` CLI, authenticated. Stdlib only — no jq, no PyYAML.
"""

from __future__ import annotations

import argparse
import itertools
import json
import pathlib
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Any

DEFAULT_REPO = "kphutt/gdmutant"

WORKFLOWS = pathlib.Path(__file__).resolve().parent.parent / ".github" / "workflows"


def _workflows_dir(workflows: pathlib.Path | None) -> pathlib.Path:
    """Resolve the workflow directory at CALL time.

    `def f(workflows=WORKFLOWS)` would freeze the module global at import, which makes the
    default silently unoverridable and hides a whole class of test from ever running.
    """
    return WORKFLOWS if workflows is None else workflows


# The jobs that must block a merge, named by their **job id** (the stable YAML key) rather than by
# the status-check context string GitHub reports. The context is derived from the workflow at run
# time — see `required_contexts()` — because a job's reported context is not simply its `name:`:
#
#   * a matrix job reports one context per combination, suffixed with the matrix values.
#     `verify` is `name: Verify` over `os: [ubuntu-24.04]`, so GitHub reports
#     `Verify (ubuntu-24.04)` — never a bare `Verify`, and a second `os:` value would silently
#     become a second required context;
#   * a job's `name:` is the context verbatim, parentheses and all: `zizmor` is
#     `name: Workflow security (zizmor)`, so that whole string is the context;
#   * renaming a job's `name:` silently changes its context.
#
# Requiring a context that no job can report blocks every PR on the branch forever, and this script
# is idempotent config-as-code, so a stale literal list does not merely go out of date — re-running
# it actively overwrites a correct live setting with the broken one.
#
# Only jobs that report on EVERY pull request belong here. Four things disqualify a job, and
# `required_contexts()` raises on each rather than producing a context nothing can report:
#
#   * its workflow has no `pull_request` trigger at all - it cannot run on a PR, so it cannot
#     report on one. A workflow reduced to `workflow_dispatch` (checks moved to the local
#     pre-commit gate) puts every job in it here;
#   * its workflow's `pull_request` trigger is path-filtered (`action-smoke.yml`, `mutation.yml`),
#     so it stays pending on any PR that misses those paths;
#   * the job is `if:`-gated (`selftest-godot-run`, `selftest-gut-run`) - a skipped job never
#     reports. That is why `ci.yml` carries the always-running `selftest-godot` / `selftest-gut`
#     gate jobs, with the heavy path-filtered workers behind them;
#   * the id is defined in two workflows that both run on every PR, so which one reports is
#     ambiguous.
#
# If this list should be empty - because no check gates a merge in the cloud any more - empty it
# deliberately. Leaving ids here that nothing can report is the same failure as hardcoding a
# stale context string, just one step further back.
#
# `ci.yml`'s `pull_request`/`push` triggers were restored 2026-08-04, ahead of gdmutant going
# public (see the file's own header, and ADR-0012's Correction section) - `verify`, `secret-scan`,
# `selftest-godot` and `selftest-gut` can report on every pull request again, so they're back here
# too. `zizmor.yml` was the one cloud check left gating a merge while `ci.yml` was
# `workflow_dispatch`-only; it stays required alongside the restored four, not in place of them.
# `license-check` was added after them: it runs unconditionally on every pull request, and a
# failing licence scan should stop a merge, not only a release (publish.yml already gated that).
REQUIRED_JOBS = (
    "zizmor",
    "verify",
    "secret-scan",
    "license-check",
    "selftest-godot",
    "selftest-gut",
)

# Status checks posted by a GitHub App rather than a workflow job. An App calls the Checks API
# directly, so its context string appears in no `.github/workflows/*.yml` file, and
# `required_contexts()` (which derives everything above from those files) has no way to see it.
# Listed here explicitly, by the exact context string GitHub reports, so an App-based check can
# still be made required and this stays config-as-code rather than a one-time console click.
#
# Unlike REQUIRED_JOBS, nothing here is verified against the repo: there is no file to check an
# App's behavior against, so this list is a trusted assertion, not a derivation. Requiring a
# context that turns out not to fire on every pull request blocks every PR forever, same as an
# unproducible workflow-derived context (`producible_contexts()`'s job) — before adding a new
# entry, confirm it actually posted on a recent PR, e.g. `gh pr checks <number>`.
#
# Socket Security is installed as a GitHub App and posts two checks on every pull request: a
# supply-chain project report and a pull-request alert summary. Neither was a required check
# before this was added, so a PR carrying a Socket alert (install scripts, obfuscation,
# typosquats, behavioral signals — none of which `pip-audit`'s known-CVE scan in `verify` covers)
# merged clean.
REQUIRED_APP_CHECKS = (
    "Socket Security: Project Report",
    "Socket Security: Pull Request Alerts",
)

# Deployment branch policies for the two publish environments: which refs may reach an index at
# all. Config-as-code here rather than a one-time manual seed, because this script's other checks
# read branch protection ONLY — an environment whose policy silently reverts to "every ref
# allowed" was invisible to every one of them. That is not hypothetical: on 2026-09-07 `testpypi`
# was found with no policy at all (`deployment_branch_policy: null`) while BOTH `publish.yml`'s
# header and `docs/releasing.md` described the policy as a live control, so the tree asserted a
# gate that did not exist and nothing here could contradict it — this repo's recurring bug one,
# one layer up. A policy listed here is required to exist; extra policies are reported, not
# deleted, so a deliberate manual addition is never silently reverted.
#
# `pypi` is the real index: only a version tag may reach it. `testpypi` is the rehearsal index,
# and a dispatch builds an untagged commit on purpose, so `main` is allowed alongside the tags.
REQUIRED_ENVIRONMENTS: dict[str, tuple[tuple[str, str], ...]] = {
    "pypi": (("v*", "tag"),),
    "testpypi": (("main", "branch"), ("v*", "tag")),
}


def _ok(msg: str) -> None:
    print(f"\033[1;32m[ok]\033[0m   {msg}")


def _warn(msg: str) -> None:
    print(f"\033[1;33m[skip]\033[0m {msg}")


def _log(msg: str) -> None:
    print(f"\033[1;34m==>\033[0m {msg}")


def _gh(args: list[str], *, stdin: str | None = None) -> tuple[bool, str]:
    """Run ``gh <args>``; return (succeeded, the answer or the reason it failed).

    Never raises: a failed setting is reported (a warn), not fatal — matching the old script's
    ``set -uo pipefail`` (no ``-e``), which applied each setting independently.
    """
    result = subprocess.run(
        ["gh", *args], input=stdin, capture_output=True, encoding="utf-8", errors="replace"
    )
    if result.returncode == 0:
        return True, (result.stdout or result.stderr).strip()
    # On a failure `gh` puts the response body on stdout and its own one-line reason on stderr.
    return False, (result.stderr or result.stdout).strip()


def _first_line(out: str) -> str:
    """The part of a failed answer worth printing: its first line, cut to fit."""
    return (out.splitlines() or ["gh printed nothing"])[0][:140]


# ---------------------------------------------------------------------------------------------
# Deriving the required status-check contexts from the workflow files
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Triggers:
    """The slice of a workflow's `on:` block this script needs: can it run on a pull request?"""

    events: frozenset[str] = frozenset()
    pull_request_filtered: bool = False

    @property
    def on_pull_request(self) -> bool:
        return "pull_request" in self.events or "pull_request_target" in self.events

    @property
    def on_every_pull_request(self) -> bool:
        """True only if every pull request triggers this workflow — no `paths:` filter."""
        return self.on_pull_request and not self.pull_request_filtered

    def describe(self) -> str:
        return ", ".join(sorted(self.events)) or "no events at all"


@dataclass
class Job:
    """The slice of a workflow job this script needs: what GitHub will call its status check."""

    job_id: str
    workflow: str
    name: str
    conditional: bool = False
    matrix: dict[str, list[str]] = field(default_factory=dict)
    triggers: Triggers = field(default_factory=Triggers)

    @property
    def reports_on_every_pull_request(self) -> bool:
        """Whether this job produces a status check on EVERY pull request.

        Only such a job can be a required check: GitHub waits for a required context forever, and
        a job that is filtered out, skipped, or simply never triggered by a pull request never
        reports one.
        """
        return self.triggers.on_every_pull_request and not self.conditional

    def contexts(self) -> list[str]:
        """The status-check context(s) GitHub reports for this job.

        A plain job reports its `name:` verbatim. A matrix job reports one context per
        combination, with the matrix values in declaration order joined by ", " in parentheses.
        """
        if "${{" in self.name:
            raise ValueError(
                f"job {self.job_id!r} in {self.workflow} has a templated name ({self.name!r}), "
                "so its status-check context cannot be derived. Give the job a literal name."
            )
        if not self.matrix:
            return [self.name]
        return [
            f"{self.name} ({', '.join(combo)})"
            for combo in itertools.product(*self.matrix.values())
        ]


_JOB_ID = re.compile(r"^  ([A-Za-z0-9_][A-Za-z0-9_.-]*):\s*(?:#.*)?$")
_KEY_AT = re.compile(r"^(\s*)([A-Za-z0-9_-]+):\s*(.*)$")


def _scalar(raw: str) -> str:
    """A YAML scalar with any trailing comment and surrounding quotes removed."""
    value = re.sub(r"\s+#.*$", "", raw).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return value


def _parse_matrix(block: list[str]) -> dict[str, list[str]]:
    """The matrix dimensions of one job block, in declaration order.

    `include` / `exclude` change the set of combinations in ways this parser does not model, so
    they raise rather than silently producing a wrong — and therefore merge-blocking — context.
    """
    matrix: dict[str, list[str]] = {}
    in_strategy = False
    in_matrix = False
    dim: str | None = None
    for line in block:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.rstrip("\n").lstrip())
        match = _KEY_AT.match(line)
        if match and match.group(1) == "    ":
            in_strategy = match.group(2) == "strategy"
            in_matrix = False
            dim = None
            continue
        if in_strategy and match and match.group(1) == "      ":
            in_matrix = match.group(2) == "matrix"
            dim = None
            continue
        if in_matrix and match and match.group(1) == "        ":
            key, rest = match.group(2), _scalar(match.group(3))
            if key in ("include", "exclude"):
                raise ValueError(
                    f"matrix {key!r} is not modelled by this parser, so the derived status-check "
                    "contexts would be wrong — and a wrong required check blocks every PR."
                )
            dim = key
            if rest.startswith("[") and rest.endswith("]"):
                matrix[dim] = [_scalar(v) for v in rest[1:-1].split(",") if v.strip()]
                dim = None
            else:
                matrix[dim] = []
            continue
        if in_matrix and dim is not None and indent == 10 and line.lstrip().startswith("- "):
            matrix[dim].append(_scalar(line.lstrip()[2:]))
    return matrix


_ON = re.compile(r"^on:\s*(.*)$")


def parse_triggers(lines: list[str]) -> Triggers:
    """The events in a workflow's `on:` block, and whether its pull_request trigger is filtered.

    Handles the three forms GitHub accepts: `on: push`, `on: [push, pull_request]`, and the block
    mapping. A `paths:` / `paths-ignore:` under `pull_request:` means the workflow does not fire on
    every pull request, which disqualifies its jobs from being required checks.
    """
    events: set[str] = set()
    filtered = False
    index = 0
    while index < len(lines):
        match = _ON.match(lines[index])
        if not match:
            index += 1
            continue
        rest = _scalar(match.group(1))
        if rest.startswith("[") and rest.endswith("]"):
            return Triggers(frozenset(_scalar(v) for v in rest[1:-1].split(",") if v.strip()))
        if rest:
            return Triggers(frozenset({rest}))
        event: str | None = None
        for line in lines[index + 1 :]:
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            if re.match(r"^\S", line):
                break  # dedented back out of on:
            key = _KEY_AT.match(line)
            if key and key.group(1) == "  ":
                event = key.group(2)
                events.add(event)
            elif key and key.group(1) == "    " and event == "pull_request":
                filtered = filtered or key.group(2) in ("paths", "paths-ignore")
            elif line.startswith("  - "):
                events.add(_scalar(line[4:]))  # on:\n  - push
        return Triggers(frozenset(events), filtered)
    return Triggers()


def parse_workflow(path: pathlib.Path) -> dict[str, Job]:
    """Every job a workflow file defines, keyed by job id."""
    blocks: dict[str, list[str]] = {}
    in_jobs = False
    current: str | None = None
    block: list[str] = []

    lines = path.read_text(encoding="utf-8").splitlines()
    triggers = parse_triggers(lines)

    for line in lines:
        if re.match(r"^jobs:\s*$", line):
            in_jobs = True
            continue
        if in_jobs and line.strip() and re.match(r"^\S", line):
            in_jobs = False  # dedented back out of jobs:
        if not in_jobs:
            continue
        match = _JOB_ID.match(line)
        if match:
            if current is not None:
                blocks[current] = block
            current = match.group(1)
            block = []
            continue
        if current is not None:
            block.append(line)
    if current is not None:
        blocks[current] = block

    jobs: dict[str, Job] = {}
    for job_id, job_block in blocks.items():
        name = job_id
        conditional = False
        for line in job_block:
            match = _KEY_AT.match(line)
            if not match or match.group(1) != "    ":
                continue
            if match.group(2) == "name":
                name = _scalar(match.group(3))
            elif match.group(2) == "if":
                # `if: always()` runs unconditionally. Anything else can skip, and a skipped job
                # never reports a status, so it can never be a required check.
                conditional = _scalar(match.group(3)) != "always()"
        jobs[job_id] = Job(
            job_id=job_id,
            workflow=path.name,
            name=name,
            conditional=conditional,
            matrix=_parse_matrix(job_block),
            triggers=triggers,
        )
    return jobs


def all_jobs(workflows: pathlib.Path | None = None) -> dict[str, list[Job]]:
    """Every job defined across every workflow file, grouped by job id.

    A job id is unique within one workflow but NOT across workflows: this repo defines
    `secret-scan`, `selftest-godot` and `selftest-gut` in both `ci.yml` (the merge gate) and
    `publish.yml` (the release gate re-running them live on the released commit). Keeping every
    definition, rather than letting the last file parsed win, is what lets `required_contexts()`
    pick the one that can actually report on a pull request instead of silently reading a
    release-only job's triggers.
    """
    workflows = _workflows_dir(workflows)
    jobs: dict[str, list[Job]] = {}
    for wf in sorted(workflows.glob("*.yml")) + sorted(workflows.glob("*.yaml")):
        for job_id, job in parse_workflow(wf).items():
            jobs.setdefault(job_id, []).append(job)
    return jobs


def _cannot_be_required(job: Job) -> str | None:
    """Why this job can never report a status check on every PR, or None if it can."""
    if not job.triggers.on_pull_request:
        return (
            f"in {job.workflow}, which no pull request triggers "
            f"(it runs on: {job.triggers.describe()})"
        )
    if job.triggers.pull_request_filtered:
        return (
            f"in {job.workflow}, whose `pull_request` trigger is path-filtered, "
            "so it skips some pull requests"
        )
    if job.conditional:
        return f"in {job.workflow}, but the job is if:-gated, and a skipped job never reports"
    return None


def required_contexts(workflows: pathlib.Path | None = None) -> list[str]:
    """The status-check contexts for `REQUIRED_JOBS`, derived from the workflow files.

    Raises if a required job id is missing, lives in a workflow no pull request triggers, sits
    behind a `paths:` filter, or is `if:`-gated. Every one of those would require a context that
    nothing reports, which blocks every PR on the branch forever.
    """
    workflows = _workflows_dir(workflows)
    jobs = all_jobs(workflows)
    contexts: list[str] = []
    for job_id in REQUIRED_JOBS:
        candidates = jobs.get(job_id) or []
        if not candidates:
            raise ValueError(
                f"required job id {job_id!r} is defined in no workflow under {workflows}. "
                "It was renamed or removed, so update REQUIRED_JOBS - requiring a check that "
                "nothing reports blocks every PR."
            )
        eligible = [job for job in candidates if _cannot_be_required(job) is None]
        if not eligible:
            reasons = "; ".join(str(_cannot_be_required(job)) for job in candidates)
            raise ValueError(
                f"required job {job_id!r} can never report a status check on a pull request "
                f"({reasons}). GitHub waits for a required context forever, so requiring it "
                "leaves every PR on the branch pending. Either give the workflow a "
                "`pull_request` trigger, or drop the id from REQUIRED_JOBS - a check that runs "
                "locally instead of in CI is not a required check."
            )
        if len(eligible) > 1:
            where = ", ".join(job.workflow for job in eligible)
            raise ValueError(
                f"job id {job_id!r} is defined in more than one workflow that runs on every pull "
                f"request ({where}), so which job reports the required context is ambiguous. "
                "Rename one of them."
            )
        contexts.extend(eligible[0].contexts())
    return contexts


def producible_contexts(workflows: pathlib.Path | None = None) -> set[str]:
    """Every status-check context some job actually reports on EVERY pull request.

    This is the universe a required check may be drawn from. A job whose name cannot be predicted
    (a templated `name:`) is left out rather than guessed: it cannot vouch for a required context,
    and leaving it out can only cause a refusal to write, never a bad write.

    Workflow-derived only — deliberately excludes `REQUIRED_APP_CHECKS`, which no workflow file can
    vouch for. Callers that need to validate the full required set (workflow jobs + App checks) use
    `all_producible_contexts()` instead.
    """
    contexts: set[str] = set()
    for definitions in all_jobs(workflows).values():
        for job in definitions:
            if not job.reports_on_every_pull_request:
                continue
            try:
                contexts.update(job.contexts())
            except ValueError:
                continue
    return contexts


def all_required_contexts(workflows: pathlib.Path | None = None) -> list[str]:
    """Every context branch protection should require: workflow-derived jobs plus App checks.

    `required_contexts()` alone stays workflow-only and raises on a stale `REQUIRED_JOBS` entry;
    `REQUIRED_APP_CHECKS` is appended here, after that validation, so the two "how do we know this
    reports" stories — derived-and-checked vs. trusted literal — stay visibly separate in the code
    that produces each half, even though both end up in the one list GitHub is told to require.
    """
    return required_contexts(workflows) + list(REQUIRED_APP_CHECKS)


def all_producible_contexts(workflows: pathlib.Path | None = None) -> set[str]:
    """`producible_contexts()` plus the trusted `REQUIRED_APP_CHECKS` literals.

    This is the set the "would this required context ever report" ratchet checks against once
    `REQUIRED_APP_CHECKS` is folded into the required list — otherwise every App check would look
    unproducible forever (no workflow file can vouch for it) and permanently block the write meant
    to require it.
    """
    return producible_contexts(workflows) | set(REQUIRED_APP_CHECKS)


# ---------------------------------------------------------------------------------------------
# Reading live state
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class LiveRequiredChecks:
    """What branch protection requires on `main` today — as three states, not one list.

    "The branch requires no checks at all" and "the branch requires exactly these checks" are
    different facts with opposite consequences, and collapsing both to an empty list is how a
    report ends up reading as a match when nothing is gating anything. `configured` keeps them
    apart; `readable` keeps "we could not ask" apart from both.
    """

    readable: bool
    configured: bool
    contexts: tuple[str, ...] = ()
    error: str = ""

    def describe(self) -> str:
        # ASCII only: this string is printed, and a Windows console in cp1252 mangles anything else.
        if not self.readable:
            return f"UNREADABLE: {self.error}"
        if not self.configured:
            return "ABSENT: protection carries no `required_status_checks` at all"
        if not self.contexts:
            return "EMPTY: `required_status_checks` is present but lists no contexts"
        return f"{len(self.contexts)} context(s) required"

    @property
    def gates_nothing(self) -> bool:
        return self.readable and not self.contexts


def required_checks_of(protection: dict[str, Any]) -> LiveRequiredChecks:
    """Read the required-check state out of an already-fetched protection payload."""
    block = protection.get("required_status_checks")
    if not isinstance(block, dict):
        return LiveRequiredChecks(readable=True, configured=False)
    return LiveRequiredChecks(
        readable=True, configured=True, contexts=tuple(block.get("contexts") or [])
    )


#: What GitHub says, with a 404, about a branch that has no protection. A 404 alone also means a
#: wrong name or a token that may not look, so only these words count as an answer.
_NOT_PROTECTED = "Branch not protected"


def _checks_in(succeeded: bool, out: str) -> LiveRequiredChecks:
    """The required-check state in one answer from the protection endpoint."""
    if succeeded:
        return required_checks_of(json.loads(out))
    if _NOT_PROTECTED in out:
        return LiveRequiredChecks(readable=True, configured=False)
    return LiveRequiredChecks(readable=False, configured=False, error=_first_line(out))


def live_required_checks(repo: str) -> LiveRequiredChecks:
    """The required-check state of `main` today, fetched read-only."""
    return _checks_in(*_gh(["api", f"repos/{repo}/branches/main/protection"]))


@dataclass(frozen=True)
class LiveEnvironmentPolicy:
    """One environment's deployment branch policy today — as states, not just a list.

    Mirrors `LiveRequiredChecks`, and for the same reason: "this environment allows every ref"
    and "this environment allows exactly these refs" are opposite facts, and collapsing both to an
    empty set is precisely how a report reads as fine while nothing is gating anything. `absent`
    is the dangerous one (`deployment_branch_policy: null` — every ref may deploy); `readable`
    keeps "we could not ask" apart from both.
    """

    readable: bool
    absent: bool
    policies: frozenset[tuple[str, str]] = frozenset()
    error: str = ""

    def describe(self) -> str:
        # ASCII only: printed, and a Windows console in cp1252 mangles anything else.
        if not self.readable:
            return f"UNREADABLE: {self.error}"
        if self.absent:
            return "ABSENT: no policy at all, so EVERY ref may deploy to this environment"
        if not self.policies:
            return "EMPTY: custom policies are on but no ref pattern is allowed"
        return ", ".join(sorted(f"{name} ({kind})" for name, kind in self.policies))

    def missing(self, required: tuple[tuple[str, str], ...]) -> set[tuple[str, str]]:
        """Required ref patterns this environment does not currently allow."""
        return set(required) - set(self.policies)


def live_environment_policy(repo: str, name: str) -> LiveEnvironmentPolicy:
    """One environment's deployment branch policy today, fetched read-only."""
    succeeded, out = _gh(["api", f"repos/{repo}/environments/{name}"])
    if not succeeded:
        return LiveEnvironmentPolicy(readable=False, absent=False, error=_first_line(out))
    if json.loads(out).get("deployment_branch_policy") is None:
        return LiveEnvironmentPolicy(readable=True, absent=True)
    succeeded, out = _gh(["api", f"repos/{repo}/environments/{name}/deployment-branch-policies"])
    if not succeeded:
        return LiveEnvironmentPolicy(readable=False, absent=False, error=_first_line(out))
    listed = json.loads(out).get("branch_policies") or []
    return LiveEnvironmentPolicy(
        readable=True,
        absent=False,
        policies=frozenset((p["name"], p.get("type", "branch")) for p in listed),
    )


def immutable_releases_enabled(repo: str) -> bool | None:
    """Whether the repo's releases are immutable: True, False, or None when the API cannot say.

    The docs pin the action by release tag (`kphutt/gdmutant@vX.Y.Z`), which is only as safe as
    the tag and its release are fixed. The tag ruleset keeps the tag in place; this setting keeps
    the published release from being edited or its assets swapped. A failed or unparseable read is
    None, never False, so "could not ask" is not reported as a confirmed answer either way."""
    succeeded, out = _gh(["api", f"repos/{repo}/immutable-releases"])
    if not succeeded:
        return None
    try:
        enabled = json.loads(out).get("enabled")
    except (ValueError, AttributeError):
        return None
    return enabled if isinstance(enabled, bool) else None


@dataclass(frozen=True)
class WatchedSetting:
    """One repo setting that `--check` watches but this script never writes.

    `live` is None when the read failed or the field was missing or the wrong type: "could not
    ask" is its own state, never a value, so it can neither match the wanted value nor be
    mistaken for one. Both a mismatch and an unreadable answer count as drift."""

    label: str
    wanted: str
    live: str | None

    @property
    def drifted(self) -> bool:
        return self.live != self.wanted


# Today's values (read from the API 2026-12-06), watched rather than applied. The tag ruleset is
# what keeps the tags the docs pin by (`kphutt/gdmutant@vX.Y.Z`) from being deleted or moved.
WANTED_TAG_RULESET = "active; rules=deletion+non_fast_forward; include=~ALL; exclude=; bypass=0"
WANTED_PRIVATE_REPORTING = "on"
WANTED_ADMIN_BYPASS = ", ".join(f"{name}=on" for name in sorted(REQUIRED_ENVIRONMENTS))
WANTED_SHA_PINNING = "on"
WANTED_NON_PROVIDER_PATTERNS = "disabled"
WANTED_VALIDITY_CHECKS = "disabled"


def _get_json(repo: str, path: str) -> object | None:
    """GET `repos/<repo>/<path>` and parse it; None when the call fails or is not JSON."""
    succeeded, out = _gh(["api", f"repos/{repo}/{path}"])
    if not succeeded:
        return None
    try:
        parsed: object = json.loads(out)
    except ValueError:
        return None
    return parsed


def _on_off(value: object) -> str | None:
    return {True: "on", False: "off"}.get(value) if isinstance(value, bool) else None


def _str_list(value: object) -> list[str] | None:
    """`value` as a list of strings, or None when it is not one. Nothing is dropped or defaulted."""
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value
    return None


def tag_ruleset_state(repo: str) -> str | None:
    """A one-line fingerprint of every tag ruleset, or "none"; None when it cannot be read.

    Every field the fingerprint uses must be present and the right type. A malformed entry makes
    the whole read None: skipping or defaulting it would pass on an answer only half read."""
    listed = _get_json(repo, "rulesets")
    if not isinstance(listed, list):
        return None
    prints: list[str] = []
    for entry in listed:
        if not isinstance(entry, dict) or not isinstance(entry.get("target"), str):
            return None
        if entry["target"] != "tag":
            continue
        ruleset_id = entry.get("id")
        if not isinstance(ruleset_id, int) or isinstance(ruleset_id, bool):
            return None
        detail = _get_json(repo, f"rulesets/{ruleset_id}")
        if not isinstance(detail, dict):
            return None
        rules = detail.get("rules")
        conditions = detail.get("conditions")
        bypass = detail.get("bypass_actors")
        enforcement = detail.get("enforcement")
        ref_name = conditions.get("ref_name") if isinstance(conditions, dict) else None
        if not isinstance(rules, list) or not isinstance(ref_name, dict):
            return None
        if not isinstance(bypass, list) or not isinstance(enforcement, str):
            return None
        include = _str_list(ref_name.get("include"))
        exclude = _str_list(ref_name.get("exclude"))
        if include is None or exclude is None:
            return None
        types: list[str] = []
        for rule in rules:
            if not isinstance(rule, dict) or not isinstance(rule.get("type"), str):
                return None
            types.append(rule["type"])
        prints.append(
            f"{enforcement}; rules={'+'.join(sorted(types))}; "
            f"include={','.join(sorted(include))}; "
            f"exclude={','.join(sorted(exclude))}; bypass={len(bypass)}"
        )
    return " | ".join(sorted(prints)) or "none"


def private_reporting_state(repo: str) -> str | None:
    data = _get_json(repo, "private-vulnerability-reporting")
    return _on_off(data.get("enabled")) if isinstance(data, dict) else None


def admin_bypass_state(repo: str) -> str | None:
    """Whether repo admins may bypass each publish environment's rules, as `name=on|off`."""
    parts: list[str] = []
    for name in sorted(REQUIRED_ENVIRONMENTS):
        data = _get_json(repo, f"environments/{name}")
        state = _on_off(data.get("can_admins_bypass")) if isinstance(data, dict) else None
        if state is None:
            return None
        parts.append(f"{name}={state}")
    return ", ".join(parts)


def sha_pinning_state(repo: str) -> str | None:
    data = _get_json(repo, "actions/permissions")
    return _on_off(data.get("sha_pinning_required")) if isinstance(data, dict) else None


def _scanning_status(repo_data: dict[str, Any] | None, key: str) -> str | None:
    """One `security_and_analysis` feature's status, "enabled" or "disabled"; else None."""
    if repo_data is None:
        return None
    security = repo_data.get("security_and_analysis")
    block = security.get(key) if isinstance(security, dict) else None
    status = block.get("status") if isinstance(block, dict) else None
    return status if status in ("enabled", "disabled") else None


def watched_settings(repo: str, repo_data: dict[str, Any] | None) -> list[WatchedSetting]:
    """Read the settings `--check` watches without applying them (GM-33)."""
    return [
        WatchedSetting("tag ruleset", WANTED_TAG_RULESET, tag_ruleset_state(repo)),
        WatchedSetting(
            "private vulnerability reporting",
            WANTED_PRIVATE_REPORTING,
            private_reporting_state(repo),
        ),
        WatchedSetting("environment admin bypass", WANTED_ADMIN_BYPASS, admin_bypass_state(repo)),
        WatchedSetting("actions SHA pinning required", WANTED_SHA_PINNING, sha_pinning_state(repo)),
        WatchedSetting(
            "secret scanning non-provider",
            WANTED_NON_PROVIDER_PATTERNS,
            _scanning_status(repo_data, "secret_scanning_non_provider_patterns"),
        ),
        WatchedSetting(
            "secret scanning validity checks",
            WANTED_VALIDITY_CHECKS,
            _scanning_status(repo_data, "secret_scanning_validity_checks"),
        ),
    ]


def report_state(
    repo: str,
    contexts: list[str] | None = None,
    derivation_error: ValueError | None = None,
    check_watched: bool = True,
) -> bool:
    """Print live settings plus a two-way comparison against what this script would require.

    Returns whether immutable releases read back as enabled, branch protection and both publish
    environments could be read, and every watched setting read back at its wanted value. The docs
    pin the action by release tag and rely on the first, so both `--check` and a converge run fail
    when it is not confirmed. A gate never passes on an answer it did not get, so an unreadable one
    fails both too. The watched settings are check-only: a converge run never writes them, so only
    `--check` reads them.
    """
    succeeded, out = _gh(["api", f"repos/{repo}"])
    data: dict[str, Any] | None = None
    if succeeded:
        data = json.loads(out)
        _log("Live repo settings:")
        for key in (
            "private",
            "delete_branch_on_merge",
            "allow_squash_merge",
            "allow_merge_commit",
            "allow_rebase_merge",
            "allow_auto_merge",
        ):
            print(f"    {key:34} {data.get(key)}")
        security = data.get("security_and_analysis") or {}
        for key in ("secret_scanning", "secret_scanning_push_protection"):
            print(f"    {key:34} {(security.get(key) or {}).get('status')}")
    else:
        _warn("Could not read repo settings.")

    immutable = immutable_releases_enabled(repo)
    shown = {True: "enabled", False: "DISABLED", None: "?"}[immutable]
    print(f"    {'immutable releases':34} {shown}")
    if immutable is not True:
        _warn("Immutable releases are not confirmed on. The docs pin the action by release tag,")
        print("         which is only safe while a published release cannot be changed.")

    succeeded, out = _gh(["api", f"repos/{repo}/branches/main/protection"])
    checks = _checks_in(succeeded, out)
    shown = "ENABLED" if succeeded else "not set" if checks.readable else "?"
    print(f"    {'branch protection (main)':34} {shown}")
    if not checks.readable:
        _warn("Branch protection on 'main' could not be read, so this run fails.")
    if succeeded:
        protection = json.loads(out)
        for key in ("enforce_admins", "required_conversation_resolution"):
            print(f"    {key:34} {(protection.get(key) or {}).get('enabled')}")
    print(f"    {'required status checks':34} {checks.describe()}")

    live = set(checks.contexts)
    computed = set(contexts or [])

    _log("Required status checks  [live/spec]:")
    if derivation_error is not None:
        _warn(f"This spec cannot be derived from the workflow files: {derivation_error}")
        print("         The spec column below is therefore empty: nothing is proposed.")
    # The live column says ABSENT rather than "----" when protection carries no required-check
    # object at all, so an empty live set can never be read as a row of confirmed checks.
    absent = checks.readable and not checks.configured
    live_miss = "ABSENT" if absent else ("none" if checks.readable else "?")
    if not (live | computed):
        print(f"    (no contexts on either side. live: {checks.describe()})")
    for context in sorted(live | computed):
        left = "live" if context in live else live_miss
        right = "spec" if context in computed else "----"
        print(f"    [{left:>6}/{right}] {context}")

    if checks.gates_nothing:
        _warn(f"'main' requires NO status checks at all. Live state: {checks.describe()}.")
        print("         No CI result gates a merge on this branch today. If that is deliberate,")
        print(
            "         REQUIRED_JOBS must be empty: every id left in it would be ADDED by a write."
        )

    dropped = live - computed
    if dropped:
        _warn(f"Live checks this spec would DROP: {sorted(dropped)}")
        print("         Running this script would REDUCE protection. Fix REQUIRED_JOBS first.")
    added = computed - live
    if added:
        _warn(f"Checks this spec would ADD: {sorted(added)}")

    if computed:
        unproducible = sorted(computed - all_producible_contexts())
        if unproducible:
            _warn(f"Required contexts that NO job can report on a pull request: {unproducible}")
            print("         GitHub waits for a required context forever, so writing this spec")
            print("         would block every PR on 'main' permanently. Fix REQUIRED_JOBS first.")

    advisory = sorted(producible_contexts() - computed)
    if advisory:
        _log("Jobs that report on every PR but are not required checks (they cannot block):")
        for context in advisory:
            print(f"    {context}")

    _log("Deployment branch policies  [which refs may reach a publish index]:")
    gates_read = checks.readable
    for environment, required in sorted(REQUIRED_ENVIRONMENTS.items()):
        policy = live_environment_policy(repo, environment)
        gates_read = gates_read and policy.readable
        print(f"    {environment:34} {policy.describe()}")
        if policy.absent:
            _warn(f"'{environment}' has NO deployment branch policy: every ref may publish to it.")
            print("         publish.yml and docs/releasing.md both describe this as a live gate.")
        missing = policy.missing(required)
        if missing and policy.readable:
            _warn(f"Ref patterns this spec would ADD to '{environment}': {sorted(missing)}")
        extra = sorted(set(policy.policies) - set(required))
        if extra:
            # Reported, never written away: an extra pattern may be a deliberate manual addition,
            # and silently deleting one would make this script reduce a control it exists to hold.
            _log(f"    '{environment}' also allows (not managed here): {extra}")

    watched = watched_settings(repo, data) if check_watched else []
    if check_watched:
        _log("Watched settings  [read, never written; today's values are the wanted ones]:")
    for setting in watched:
        print(f"    {setting.label:34} {setting.live if setting.live is not None else '?'}")
        if setting.live is None:
            _warn(f"'{setting.label}' could not be read (wanted '{setting.wanted}').")
        elif setting.drifted:
            _warn(f"'{setting.label}' DRIFTED: read '{setting.live}', wanted '{setting.wanted}'.")
    return immutable is True and gates_read and not any(s.drifted for s in watched)


# ---------------------------------------------------------------------------------------------
# Applying settings
# ---------------------------------------------------------------------------------------------


def _apply(
    desc: str, args: list[str], payload: dict[str, Any] | None, on_fail: str, dry_run: bool
) -> bool:
    """Apply one setting via ``gh api``; return whether it succeeded.

    Never raises: a failed setting is reported (a warn), not fatal to the run — each setting is
    still applied independently, matching the old script's ``set -uo pipefail`` (no ``-e``). But
    "the run continues" is not "the failure is forgotten": the return value lets `main` track every
    attempted write, so a run where every write failed can no longer report success — `main`'s
    exit code is the operator's only signal, and a swallowed failure here left a bad run looking
    identical to a clean one.

    A dry run attempts nothing, so it cannot fail: it always returns True.
    """
    if dry_run:
        body = json.dumps(payload) if payload is not None else "(no body)"
        _warn(f"[dry-run] would set: {desc}")
        print(f"         gh api {' '.join(args)}  {body}")
        return True
    stdin = None
    if payload is not None:
        args = [*args, "--input", "-"]
        stdin = json.dumps(payload)
    succeeded, out = _gh(["api", *args], stdin=stdin)
    if succeeded:
        _ok(desc)
    else:
        _warn(on_fail)
        if out:
            print(f"         {_first_line(out)}")
    return succeeded


def _failure_count(results: list[bool]) -> int:
    """How many of `_apply`'s results were not a genuine success.

    Written as "not truthy" rather than ``results.count(False)`` on purpose. `_apply` is contracted
    to return a real ``bool``, but this must not depend on that contract holding at every call site
    forever: ``results.count(False)`` only catches a literal ``False`` — if some future edit ever
    made `_apply` return ``None`` (or any other falsy stand-in) on a real failure, ``count(False)``
    would silently treat it as a success, which is the exact failure mode this file exists to close.
    """
    return sum(1 for ok in results if not ok)


def protection_payload(workflows: pathlib.Path | None = None) -> dict[str, Any]:
    """The branch-protection spec for `main`.

    Solo repo => required approving reviews = 0 (self-approval is impossible, so a nonzero count
    would deadlock every PR). CODEOWNERS review stays advisory.
    """
    return {
        "required_status_checks": {"strict": True, "contexts": all_required_contexts(workflows)},
        "enforce_admins": True,
        "required_pull_request_reviews": {
            "required_approving_review_count": 0,
            "require_code_owner_reviews": False,
        },
        "restrictions": None,
        "allow_force_pushes": False,
        "allow_deletions": False,
        "required_conversation_resolution": True,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("repo", nargs="?", default=DEFAULT_REPO)
    parser.add_argument(
        "--check", action="store_true", help="report live settings and drift; write nothing"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print what would be sent; send nothing"
    )
    args = parser.parse_args(argv)

    if not shutil.which("gh"):
        print("[error] gh CLI not found. Install it, then `gh auth login`.", file=sys.stderr)
        return 1

    contexts: list[str] | None = None
    derivation_error: ValueError | None = None
    try:
        contexts = all_required_contexts()
    except ValueError as exc:
        derivation_error = exc

    # `--check` is the diagnostic, so it reports even when the spec cannot be derived — that
    # failure is exactly what the operator needs to see, and hiding the live state behind it
    # would leave them guessing at what protection actually looks like.
    if args.check:
        settings_confirmed = report_state(args.repo, contexts, derivation_error)
        return 1 if derivation_error is not None or not settings_confirmed else 0

    if derivation_error is not None or contexts is None:
        print(
            f"[error] cannot derive the required status checks: {derivation_error}", file=sys.stderr
        )
        return 1

    _log(f"Hardening {args.repo}{' (dry run)' if args.dry_run else ''}")
    _log(f"Required status checks (workflow-derived + App checks): {contexts}")

    # Every `_apply` call's success is tracked here so `main`'s exit code reflects whether the
    # writes actually landed — collecting failures, not just warning about them, is what lets a
    # run where every write failed be told apart from a clean one.
    applied: list[bool] = []

    applied.append(
        _apply(
            "Merge hygiene: squash-only, delete-branch-on-merge, auto-merge allowed.",
            ["-X", "PATCH", f"repos/{args.repo}"],
            {
                "delete_branch_on_merge": True,
                "allow_squash_merge": True,
                "allow_merge_commit": False,
                "allow_rebase_merge": False,
                "allow_auto_merge": True,
            },
            "Could not set merge hygiene (permissions?).",
            args.dry_run,
        )
    )

    applied.append(
        _apply(
            "Actions default token set read-only.",
            ["-X", "PUT", f"repos/{args.repo}/actions/permissions/workflow"],
            {"default_workflow_permissions": "read", "can_approve_pull_request_reviews": False},
            "Could not set Actions token permissions.",
            args.dry_run,
        )
    )

    applied.append(
        _apply(
            "Dependabot vulnerability alerts enabled.",
            ["-X", "PUT", f"repos/{args.repo}/vulnerability-alerts"],
            None,
            "Could not enable vulnerability alerts.",
            args.dry_run,
        )
    )
    applied.append(
        _apply(
            "Dependabot automated security fixes enabled.",
            ["-X", "PUT", f"repos/{args.repo}/automated-security-fixes"],
            None,
            "Could not enable automated security fixes.",
            args.dry_run,
        )
    )
    # The docs pin the action by release tag, so a published release must not be editable.
    applied.append(
        _apply(
            "Immutable releases enabled.",
            ["-X", "PUT", f"repos/{args.repo}/immutable-releases"],
            None,
            "Could not enable immutable releases.",
            args.dry_run,
        )
    )

    # Nested JSON, so it goes in on stdin via `--input -`: `--raw-field` expects key=value and
    # cannot round-trip a nested object.
    applied.append(
        _apply(
            "Native secret scanning + push protection enabled.",
            ["-X", "PATCH", f"repos/{args.repo}"],
            {
                "security_and_analysis": {
                    "secret_scanning": {"status": "enabled"},
                    "secret_scanning_push_protection": {"status": "enabled"},
                }
            },
            "Secret scanning/push protection unavailable (private repos need GitHub Advanced "
            "Security). gitleaks in CI is the backstop.",
            args.dry_run,
        )
    )

    # Environment policies converge BEFORE the branch-protection drift guards below, which can
    # `return 1`. They are genuinely independent controls -- one governs who may merge, the other
    # which refs may publish to an index -- so a branch-protection problem must not silently stop
    # the publish gate from converging. Placing this after those guards did exactly that, which a
    # reviewer caught: the failure fired precisely when the repo was already misconfigured, the
    # worst moment to also lose the supply-chain control. Each required pattern is applied on its
    # own -- POSTing one that already exists is an error GitHub reports, so the live set is read
    # first and only genuinely-missing patterns are written. Nothing is ever deleted here.
    for environment, required in sorted(REQUIRED_ENVIRONMENTS.items()):
        policy = live_environment_policy(args.repo, environment)
        if not policy.readable:
            # Counted as a failure, not merely warned about. Leaving it out of `applied` let a run
            # that never managed to READ an environment still exit 0 -- the operator's only signal
            # would say "converged" about a publish gate this run never even looked at. That is the
            # same pass-without-checking shape this script exists to close, so an unreadable
            # environment is a failed run, exactly as a failed write is.
            _warn(f"Could not read the '{environment}' environment; its policy was NOT verified.")
            print(f"         {policy.describe()}")
            applied.append(False)
            continue
        if policy.absent:
            applied.append(
                _apply(
                    f"'{environment}': custom deployment branch policies turned on.",
                    ["-X", "PUT", f"repos/{args.repo}/environments/{environment}"],
                    {
                        "deployment_branch_policy": {
                            "protected_branches": False,
                            "custom_branch_policies": True,
                        }
                    },
                    f"Could not turn on custom branch policies for '{environment}'.",
                    args.dry_run,
                )
            )
        for name, kind in sorted(policy.missing(required)):
            applied.append(
                _apply(
                    f"'{environment}': allow {name} ({kind}) to deploy.",
                    [
                        "-X",
                        "POST",
                        f"repos/{args.repo}/environments/{environment}/deployment-branch-policies",
                        "-f",
                        f"name={name}",
                        "-f",
                        f"type={kind}",
                    ],
                    None,
                    f"Could not add the {name} ({kind}) policy to '{environment}'.",
                    args.dry_run,
                )
            )

    # The ratchet, in both directions. Removing a live check and adding a check nothing reports are
    # equally destructive, and only one of them used to be caught.
    #
    # DROP direction: never trade a live required check away for a derived one. If protection
    # already requires something this spec does not, the spec is behind, and writing REDUCES
    # the gate.
    live = live_required_checks(args.repo)
    if not live.readable:
        _warn("Branch protection NOT written: the live checks could not be read, so this run can't")
        print("         tell whether the write would drop one. Fix the read, then re-run.")
        print(f"         {live.describe()}")
        return 1
    dropped = set(live.contexts) - set(contexts)
    if dropped:
        _warn(f"Branch protection NOT written: this spec would drop {sorted(dropped)}.")
        print("         Add the matching job ids to REQUIRED_JOBS, then re-run.")
        print("         Review with:  python scripts/harden_github.py --check")
        return 1

    # ADD direction: never require a context no job can report. The write is a whole-object PUT
    # with `strict: True`, so one unreportable context leaves every PR on `main` pending forever —
    # and the same PUT sets `enforce_admins: True`, which closes the escape hatch that would let
    # an admin merge past it. This is the failure that follows removing a workflow's pull_request
    # trigger: the required list stops matching anything CI can produce.
    unproducible = sorted(set(contexts) - all_producible_contexts())
    if unproducible:
        _warn(f"Branch protection NOT written: no job reports {unproducible} on a pull request.")
        print("         With strict: True that would block every PR on 'main' permanently, and")
        print("         the same write sets enforce_admins: True, removing the way back out.")
        print("         Fix REQUIRED_JOBS (or the workflow triggers), then re-run.")
        print("         Review with:  python scripts/harden_github.py --check")
        return 1

    if live.gates_nothing and contexts:
        _log(f"'main' currently requires no status checks; this write adds {len(contexts)}.")

    applied.append(
        _apply(
            "Branch protection on 'main': PR required, CI checks required, no force-push.",
            [
                "-X",
                "PUT",
                f"repos/{args.repo}/branches/main/protection",
                "-H",
                "Accept: application/vnd.github+json",
            ],
            protection_payload(),
            "Branch protection NOT set — private-repo protection needs a paid GitHub plan. "
            "Until then, PR discipline is convention-only. Upgrade, then re-run this script.",
            args.dry_run,
        )
    )

    if not args.dry_run:
        print()
        # The read-back counts as a setting: a PUT that "succeeded" but left releases mutable has
        # not converged, and the docs' tag pins depend on it.
        applied.append(report_state(args.repo, contexts, check_watched=False))

    failed = _failure_count(applied)
    if failed:
        _warn(
            f"{failed} of {len(applied)} setting(s) failed to apply — see the [skip] lines above. "
            "This run did NOT fully converge; exiting non-zero so that isn't mistaken for success."
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
