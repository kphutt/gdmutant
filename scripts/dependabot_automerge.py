#!/usr/bin/env python3
"""Merge a Dependabot uv lockfile patch or minor update once Litmus has reviewed its exact head.

`.github/workflows/dependabot-automerge.yml` runs this when a review lands on a Dependabot pull
request (GM-20). It merges only when every one of these holds, read fresh from the GitHub API on
each look, and it merges nothing on any doubt:

- The pull request is open, not a draft, opened by `dependabot[bot]` from a branch in this
  repository that starts `dependabot/uv/`, and aimed at `main`. Every commit on it is authored by
  `dependabot[bot]` and carries a signature GitHub verified, and `uv.lock` is the only file it
  changes.
- Dependabot's own metadata (the `dependabot/fetch-metadata` action, run by the workflow) names at
  least one dependency, and every one of them is a semver patch or minor update in the `uv`
  ecosystem. A dependency with no update type, or any other ecosystem, refuses.
- Litmus has reviewed the current head: a review by `LITMUS_LOGIN` whose `commit_id` is the head
  SHA, whose body carries the "Automated review" banner and a `Head <sha>` line that is a prefix of
  the same SHA, and whose score is 5/5 with no P1, P2 or P3 finding. Every such review on the head
  has to pass, not just the newest. No review on the pull request may be requesting changes.
- Every review thread is resolved, read through GraphQL, which fails closed past one page.
- Every required check, derived from the workflow files by `scripts/harden_github.py` (the script
  that sets branch protection), has a successful newest run from the expected app on the head, and
  no other check or commit status on it is failing or still running, apart from this job's own.

While a check is still running it waits, up to `--wait-minutes`. It then merges with
`gh pr merge --squash --match-head-commit <sha>`, so GitHub refuses the merge if the head moved
after the last look. It never passes `--admin` and never enables auto-merge: auto-merge would merge
whatever head the pull request has when its checks pass, which can be a commit Litmus never saw.

A refusal (not eligible, a failed check, a review score below 5/5, a branch behind `main`) exits 0
with a notice, since the pull request then simply waits for a person. Anything it cannot read, and
a wait that runs out, exits 1.

Usage::

    python3 scripts/dependabot_automerge.py <pr-number> [--repo owner/name] [--wait-minutes N]

`UPDATED_DEPENDENCIES` must hold fetch-metadata's `updated-dependencies-json` output.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import harden_github  # noqa: E402  (a sibling script, found through the line above)

# The dials. Each one only narrows what merges; widening any of them is a maintainer decision,
# recorded in the pull request that changes it.
ALLOWED_UPDATE_TYPES = frozenset({"version-update:semver-patch", "version-update:semver-minor"})
ALLOWED_ECOSYSTEMS = frozenset({"uv"})
ALLOWED_FILES = frozenset({"uv.lock"})
LITMUS_LOGIN = "kphutt"
REQUIRED_SCORE = 5.0

DEPENDABOT_LOGIN = "dependabot[bot]"
BRANCH_PREFIX = "dependabot/uv/"
BASE_BRANCH = "main"
LITMUS_BANNER = "Automated review"

#: The check run this script runs inside. Its own runs (this one, and older ones a newer review
#: cancelled) are left out of the "is anything else failing or running" look.
OWN_CHECK_NAME = "Dependabot auto-merge"
ACTIONS_APP = "github-actions"
#: The app behind every check in `harden_github.REQUIRED_APP_CHECKS`. A new app check there refuses
#: every merge here until this names its app too.
REQUIRED_APP_CHECK_APP = "socket-security"

PASSING = frozenset({"success", "neutral", "skipped"})
PAGE = 100

MERGE, WAIT, REFUSE = "merge", "wait", "refuse"

_HEAD_LINE = re.compile(r"^Head ([0-9a-f]{7,40})\.?\s*$", re.MULTILINE)
_SCORE = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)/5\b")
_COUNTS = re.compile(r"P1 (\d+), P2 (\d+), P3 (\d+)")


@dataclass
class Snapshot:
    """Everything one look at the pull request read from the API."""

    pr: dict[str, Any]
    commits: list[dict[str, Any]]
    files: list[dict[str, Any]]
    reviews: list[dict[str, Any]]
    threads: dict[str, Any]
    check_runs: list[dict[str, Any]]
    check_total: int
    status: dict[str, Any]
    required: list[tuple[str, str]] = field(default_factory=list)


def required_checks() -> list[tuple[str, str]]:
    """Each required check as (name, app slug), from the same source branch protection uses."""
    actions = [(name, ACTIONS_APP) for name in harden_github.required_contexts()]
    apps = [(name, REQUIRED_APP_CHECK_APP) for name in harden_github.REQUIRED_APP_CHECKS]
    return actions + apps


def check_update(dependencies: Any) -> str | None:
    """Why Dependabot's metadata rules this update out, or None when every dependency is allowed."""
    if not isinstance(dependencies, list) or not dependencies:
        return "Dependabot's metadata lists no updated dependency"
    for dep in dependencies:
        if not isinstance(dep, dict):
            return "Dependabot's metadata holds an entry that is not an object"
        name = dep.get("dependencyName")
        if dep.get("packageEcosystem") not in ALLOWED_ECOSYSTEMS:
            return f"{name} is in the {dep.get('packageEcosystem')!r} ecosystem, not uv"
        if dep.get("updateType") not in ALLOWED_UPDATE_TYPES:
            return f"{name} is a {dep.get('updateType')!r} update, not a patch or minor one"
    return None


def check_identity(
    pr: dict[str, Any], commits: list[dict[str, Any]], files: list[Any]
) -> str | None:
    """Why the pull request is not a plain Dependabot uv lockfile update, or None when it is."""
    if pr.get("state") != "open" or pr.get("draft") is not False:
        return "the pull request is not open, or is a draft"
    if (pr.get("user") or {}).get("login") != DEPENDABOT_LOGIN:
        return f"the pull request was not opened by {DEPENDABOT_LOGIN}"
    head, base = pr.get("head") or {}, pr.get("base") or {}
    head_repo = (head.get("repo") or {}).get("full_name")
    if head_repo is None or head_repo != (base.get("repo") or {}).get("full_name"):
        return "the pull request's branch is not in this repository"
    if not str(head.get("ref", "")).startswith(BRANCH_PREFIX):
        return f"the branch does not start with {BRANCH_PREFIX}"
    if base.get("ref") != BASE_BRANCH:
        return f"the pull request does not target {BASE_BRANCH}"
    if not commits or len(commits) >= PAGE:
        return f"the pull request has {len(commits)} commits, which this does not judge"
    for commit in commits:
        author = (commit.get("author") or {}).get("login")
        verified = ((commit.get("commit") or {}).get("verification") or {}).get("verified")
        if author != DEPENDABOT_LOGIN or verified is not True:
            return f"commit {commit.get('sha')} is not a verified commit by {DEPENDABOT_LOGIN}"
    if not files or len(files) >= PAGE:
        return "the pull request's changed files could not be listed in one page"
    changed = {f.get("filename") for f in files}
    if not changed <= ALLOWED_FILES:
        extra = sorted(str(name) for name in changed - ALLOWED_FILES)
        return f"it changes files other than uv.lock: {', '.join(extra)}"
    return None


def _score_reason(body: str) -> str | None:
    scores = [float(s) for s in _SCORE.findall(body)]
    if not scores:
        return "has no score"
    if min(scores) < REQUIRED_SCORE:
        return f"scores {min(scores):g}/5"
    for counts in _COUNTS.findall(body):
        if any(int(n) for n in counts):
            return f"lists findings (P1 {counts[0]}, P2 {counts[1]}, P3 {counts[2]})"
    return None


def check_reviews(reviews: list[dict[str, Any]], head_sha: str) -> str | None:
    """Why Litmus has not cleared `head_sha`, or None when it has."""
    if len(reviews) >= PAGE:
        return "the pull request has too many reviews to read in one page"
    for review in reviews:
        if review.get("state") == "CHANGES_REQUESTED":
            return f"{(review.get('user') or {}).get('login')} requested changes"
    litmus = []
    for review in reviews:
        body = review.get("body") or ""
        if (review.get("user") or {}).get("login") != LITMUS_LOGIN or LITMUS_BANNER not in body:
            continue
        if review.get("commit_id") != head_sha:
            continue
        named = _HEAD_LINE.findall(body)
        if len(named) != 1 or not head_sha.startswith(named[0]):
            continue
        litmus.append(review)
    if not litmus:
        return f"no Litmus review names the current head {head_sha}"
    for review in litmus:
        reason = _score_reason(review.get("body") or "")
        if reason:
            return f"Litmus review {review.get('id')} on {head_sha[:7]} {reason}"
    return None


def check_threads(data: dict[str, Any]) -> str | None:
    """Why the review threads block a merge, or None when every one is resolved."""
    threads = data["data"]["repository"]["pullRequest"]["reviewThreads"]
    if threads["pageInfo"]["hasNextPage"]:
        return "the pull request has more review threads than one page holds"
    open_threads = [t for t in threads["nodes"] if t["isResolved"] is not True]
    if open_threads:
        return f"{len(open_threads)} review thread(s) are unresolved"
    return None


def _newest(runs: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    newest: dict[tuple[str, str], dict[str, Any]] = {}
    for run in runs:
        key = (str(run.get("name")), str((run.get("app") or {}).get("slug")))
        if key not in newest or int(run.get("id", 0)) > int(newest[key].get("id", 0)):
            newest[key] = run
    return newest


def check_checks(
    runs: list[dict[str, Any]],
    total: int,
    status: dict[str, Any],
    required: list[tuple[str, str]],
) -> tuple[str, str]:
    """(MERGE, "") when every check is green, else WAIT or REFUSE with the reason."""
    if not required:
        return REFUSE, "the required-check list came back empty"
    if total != len(runs) or total >= PAGE:
        return REFUSE, f"read {len(runs)} of {total} check runs, so cannot judge them all"
    statuses = status.get("statuses")
    if not isinstance(statuses, list) or status.get("total_count") != len(statuses):
        return REFUSE, "could not read every commit status on the head"
    newest = _newest(runs)
    for key, run in newest.items():
        if key == (OWN_CHECK_NAME, ACTIONS_APP):
            continue
        if run.get("status") == "completed" and run.get("conclusion") not in PASSING:
            return REFUSE, f"check {key[0]!r} ended {run.get('conclusion')}"
    waiting = []
    for name, app in required:
        run = newest.get((name, app))
        if run is None or run.get("status") != "completed":
            waiting.append(name)
        elif run.get("conclusion") != "success":
            return REFUSE, f"required check {name!r} ended {run.get('conclusion')}"
    waiting += [
        key[0]
        for key, run in newest.items()
        if key != (OWN_CHECK_NAME, ACTIONS_APP) and run.get("status") != "completed"
    ]
    for item in statuses:
        state = item.get("state")
        if state in ("failure", "error"):
            return REFUSE, f"status {item.get('context')!r} is {state}"
        if state != "success":
            waiting.append(str(item.get("context")))
    if waiting:
        return WAIT, f"waiting on {', '.join(sorted(set(waiting)))}"
    return MERGE, ""


def decide(snap: Snapshot, dependencies: Any) -> tuple[str, str, str]:
    """(verdict, reason, head sha) for one look at the pull request."""
    head_sha = str((snap.pr.get("head") or {}).get("sha", ""))
    if not re.fullmatch(r"[0-9a-f]{40}", head_sha):
        return REFUSE, "the pull request has no readable head SHA", head_sha
    for reason in (
        check_update(dependencies),
        check_identity(snap.pr, snap.commits, snap.files),
    ):
        if reason:
            return REFUSE, reason, head_sha
    if snap.pr.get("mergeable_state") in ("behind", "dirty"):
        return REFUSE, f"the branch is {snap.pr.get('mergeable_state')} against main", head_sha
    for reason in (check_reviews(snap.reviews, head_sha), check_threads(snap.threads)):
        if reason:
            return REFUSE, reason, head_sha
    verdict, reason = check_checks(snap.check_runs, snap.check_total, snap.status, snap.required)
    return verdict, reason, head_sha


# ---------------------------------------------------------------------------------------------
# Reading GitHub and merging. Everything above is pure, and tested without a network.
# ---------------------------------------------------------------------------------------------

_THREADS_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100) { pageInfo { hasNextPage } nodes { isResolved } }
    }
  }
}
"""


def _gh(args: list[str]) -> Any:
    out = subprocess.run(
        ["gh", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",  # a stray byte must not lose the whole answer
        check=True,
    ).stdout
    return json.loads(out)


def fetch(repo: str, number: int) -> Snapshot:
    """One fresh look at the pull request. Raises on anything it cannot read."""
    owner, name = repo.split("/")
    pr = _gh(["api", f"repos/{repo}/pulls/{number}"])
    sha = pr["head"]["sha"]
    page = f"per_page={PAGE}"
    runs = _gh(["api", f"repos/{repo}/commits/{sha}/check-runs?{page}"])
    return Snapshot(
        pr=pr,
        commits=_gh(["api", f"repos/{repo}/pulls/{number}/commits?{page}"]),
        files=_gh(["api", f"repos/{repo}/pulls/{number}/files?{page}"]),
        reviews=_gh(["api", f"repos/{repo}/pulls/{number}/reviews?{page}"]),
        threads=_gh(
            [
                "api",
                "graphql",
                "-f",
                f"query={_THREADS_QUERY}",
                "-F",
                f"owner={owner}",
                "-F",
                f"name={name}",
                "-F",
                f"number={number}",
            ]
        ),
        check_runs=runs["check_runs"],
        check_total=runs["total_count"],
        status=_gh(["api", f"repos/{repo}/commits/{sha}/status?{page}"]),
        required=required_checks(),
    )


def merge(repo: str, number: int, sha: str) -> None:
    body = (
        f"Merged automatically after Litmus reviewed head {sha} and every check passed "
        "(scripts/dependabot_automerge.py, GM-20).\n\nRelease-note: none\nCloses: none\n"
    )
    subprocess.run(
        [
            "gh",
            "pr",
            "merge",
            str(number),
            "--repo",
            repo,
            "--squash",
            "--match-head-commit",
            sha,
            "--body",
            body,
        ],
        check=True,
        encoding="utf-8",
        errors="replace",
    )


def run(
    repo: str,
    number: int,
    dependencies: Any,
    wait_minutes: float,
    look: Callable[[str, int], Snapshot] = fetch,
    do_merge: Callable[[str, int, str], None] = merge,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    poll_seconds: float = 30,
) -> int:
    deadline = clock() + wait_minutes * 60
    while True:
        try:
            verdict, reason, sha = decide(look(repo, number), dependencies)
        except (
            OSError,
            subprocess.CalledProcessError,
            ValueError,
            LookupError,
            TypeError,
            AttributeError,
        ) as exc:
            print(f"::error::could not read pull request #{number}: {exc}")
            return 1
        if verdict == REFUSE:
            print(f"::notice::not merging #{number}: {reason}")
            return 0
        if verdict == MERGE:
            try:
                do_merge(repo, number, sha)
            except (OSError, subprocess.CalledProcessError) as exc:
                print(f"::error::merging #{number} at {sha} failed: {exc}")
                return 1
            print(f"merged #{number} at {sha}")
            return 0
        if clock() >= deadline:
            print(f"::error::gave up on #{number} after {wait_minutes:g} min: {reason}")
            return 1
        print(f"{reason}; checking again in {poll_seconds:.0f}s")
        sleep(poll_seconds)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("number", type=int, help="the pull request number")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--wait-minutes", type=float, default=40)
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", args.repo):
        print("::error::need --repo owner/name (or GITHUB_REPOSITORY)")
        return 2
    try:
        dependencies = json.loads(os.environ.get("UPDATED_DEPENDENCIES", ""))
    except ValueError:
        print("::error::UPDATED_DEPENDENCIES is not JSON from dependabot/fetch-metadata")
        return 2
    return run(args.repo, args.number, dependencies, args.wait_minutes)


if __name__ == "__main__":
    sys.exit(main())
