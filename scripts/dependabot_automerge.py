#!/usr/bin/env python3
"""Merge Dependabot uv lockfile patch and minor updates once an automated review covers their head.

`.github/workflows/dependabot-automerge.yml` runs this on a schedule, from `main`'s copy of this
file (GM-20). Each run looks once at every open pull request on a `dependabot/uv/` branch and merges
one only when all of these hold, read fresh from the GitHub API. On any doubt it merges nothing,
and the next run looks again.

- The pull request is open, not a draft, opened by `dependabot[bot]` from a branch in this
  repository that starts `dependabot/uv/`, and aimed at `main`. It has exactly one commit, authored
  by `dependabot[bot]` with a signature GitHub verified, and `uv.lock` is the only file it changes.
- What `uv.lock` actually changes matches what the commit claims. Both lockfiles (at the merge base
  and at the head) are parsed. The set of packages is the same. Every package that changed is
  named in the commit message's `Updates`/`Bumps` lines with the same old and new versions, and
  every named package changed. Each change is a patch or minor bump by this script's own
  comparison of plain release versions (anything else, a pre-release included, refuses). No
  package's `source` changed, no download URL moved to a different host, and nothing outside the
  package list changed.
- An automated review covers the current head: a review by `REVIEW_LOGIN` whose `commit_id` is
  the head SHA, whose body carries the "Automated review" banner, exactly one `Head <sha>` line
  that is a prefix of the same SHA, exactly one score (`N/5`, which must be 5/5) and at least one
  `P1 n, P2 n, P3 n` line, every one of them all zero, exactly one `Security pass verdict: clean`
  line (any other verdict, or none, refuses), and no P1, P2 or P3 tag anywhere else in
  the body (any case, even inside other text). So a clean review that names a tag in prose
  ("no P1 or P2") waits for a person. Of the 88 real 5/5 reviews on #340 to #453, the tag rule
  alone passes 42 of the 56 clean ones and refuses all 32 others. None of the 88 has a security
  pass line, so the full rule passes none of them. Every such review on the head has to pass,
  not just the newest. No review on the pull request may be requesting changes.
- Every review thread is resolved, read through GraphQL, which refuses past one page.
- Every required check, derived from the workflow files by `scripts/harden_github.py` (the script
  that sets branch protection), has a successful newest run from the expected app on the head, and
  no other check or commit status on it is failing or still running.

It merges with `gh pr merge --squash --match-head-commit <sha>`, so GitHub refuses the merge if the
head moved after the look. It never passes `--admin` and never enables auto-merge, which would merge
whatever head the pull request has when its checks pass, possibly a commit no review saw.

A pull request that is not ready yet, or never will be, is reported and left alone. The run exits 1
only when an answer could not be read or a merge failed.

Usage::

    python3 scripts/dependabot_automerge.py [--repo owner/name]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))

import harden_github  # noqa: E402  (a sibling script, found through the line above)

# The dials. Each one only narrows what merges; widening any of them is a maintainer decision,
# recorded in the pull request that changes it.
ALLOWED_BUMPS = frozenset({"patch", "minor"})
BRANCH_PREFIX = "dependabot/uv/"  # the ecosystem: Dependabot names each branch after it
ALLOWED_FILES = frozenset({"uv.lock"})
REVIEW_LOGIN = "kphutt"
REQUIRED_SCORE = 5.0

DEPENDABOT_LOGIN = "dependabot[bot]"
BASE_BRANCH = "main"
REVIEW_BANNER = "Automated review"
LOCKFILE = "uv.lock"

ACTIONS_APP = "github-actions"
#: The app behind every check in `harden_github.REQUIRED_APP_CHECKS`. A new app check there refuses
#: every merge here until this names its app too.
REQUIRED_APP_CHECK_APP = "socket-security"

PASSING = frozenset({"success", "neutral", "skipped"})
PAGE = 100

MERGE, WAIT, REFUSE = "merge", "wait", "refuse"

_HEAD_LINE = re.compile(r"^Head ([0-9a-f]{7,40})\.?\s*$", re.MULTILINE)
_SCORE = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)/5\b")
#: A findings-count line: "P1 0, P2 0, P3 0", and the looser spellings a reviewer may drift to
#: ("P1 0 / P2 0 / P3 1", "**P1** 0, **P2** 0, **P3** 1", "P1: 0; P2: 0; P3: 0", and the
#: middle dot, U+00B7, as in "P1 0 U+00B7 P2 0 U+00B7 P3 1"), so a nonzero count written another
#: way is still read as one rather than skipped.
#: A count ends where no decimal follows, so "P3 0.5" and "P3 0,5" are not a zero count: they
#: stay in the body, and the leftover tag refuses it. A bare "0." or "0," at a sentence end is
#: still a plain zero.
_COUNT = r"(\d+(?![.,]?\d))"
_COUNTS = re.compile(
    rf"\bP1\b[\s*:]*{_COUNT}[\s*,/;|\u00b7]+P2\b[\s*:]*{_COUNT}[\s*,/;|\u00b7]+P3\b[\s*:]*{_COUNT}"
)
#: Any P1, P2 or P3 tag, any case, wherever it sits: inside markdown emphasis (`_P3_`,
#: `__P2__`), glued to other text (`1xP3`) or in a plural ("P3s"). Only a digit right before
#: or after it ("P10", "2P3") stops it being a tag. Once the strict all-zero counts lines are
#: cut out of a review, any tag left over refuses it.
_TAG = re.compile(r"(?<![0-9])P[123](?![0-9])", re.IGNORECASE)
#: The security-pass line every full review carries. Only `clean` passes; any other verdict, a
#: second verdict line, or no line at all refuses.
SECURITY_VERDICT = "clean"
_SECURITY_LINE = re.compile(r"^Security pass verdict:[ \t]*(.*?)[ \t]*$", re.MULTILINE)
#: The phrase in any case, matched on `_plain(body)`, with any run (zero or more) of non-word
#: characters or underscores between the words: spaces, hyphens, markup (`**`, `*`, `_`). Zero is
#: allowed because `_plain` drops an invisible character and leaves no separator behind. The one
#: strict verdict line holds the phrase once; any further mention anywhere refuses.
#: Out of scope: look-alike letters from other scripts (a Cyrillic S, say). NFKC folds full-width
#: forms but not those, and a confusables table is not worth building for a review the project's
#: own routine posts in a fixed format.
_SECURITY_PHRASE = re.compile(r"security[\W_]*pass[\W_]*verdict", re.IGNORECASE)
_MARKUP = re.compile(r"<[^<>]*>|&#?\w+;")


def _plain(body: str) -> str:
    """`body` as a reader sees it: Unicode format characters dropped, NFKC-folded, and HTML tags and
    entities replaced by a space."""
    text = "".join(c for c in body if unicodedata.category(c) != "Cf")
    return _MARKUP.sub(" ", unicodedata.normalize("NFKC", text))


_UPDATES = re.compile(r"^Updates `([^`\s]+)` from (\S+) to (\S+?)\.?$", re.MULTILINE)
_BUMPS = re.compile(r"^Bumps \[([^\]\s]+)\]\([^)\s]*\) from (\S+) to (\S+?)\.?$", re.MULTILINE)
_METADATA = re.compile(
    r"^- dependency-name: (\S+)\n  dependency-version: '?([^'\s]+)'?$", re.MULTILINE
)
_RELEASE = re.compile(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?")


@dataclass
class Snapshot:
    """Everything one look at a pull request read from the API."""

    pr: dict[str, Any]
    commits: list[dict[str, Any]]
    files: list[dict[str, Any]]
    reviews: list[dict[str, Any]]
    threads: dict[str, Any]
    check_runs: list[dict[str, Any]]
    check_total: int
    status: dict[str, Any]
    base_lock: str = ""
    head_lock: str = ""
    required: list[tuple[str, str]] = field(default_factory=list)


def clean(text: object) -> str:
    """`text` with every control character escaped, so an API string cannot start a new log line."""
    return "".join(c if c.isprintable() else f"\\x{ord(c):02x}" for c in str(text))


def required_checks() -> list[tuple[str, str]]:
    """Each required check as (name, app slug), from the same source branch protection uses."""
    actions = [(name, ACTIONS_APP) for name in harden_github.required_contexts()]
    apps = [(name, REQUIRED_APP_CHECK_APP) for name in harden_github.REQUIRED_APP_CHECKS]
    return actions + apps


def is_candidate(pr: dict[str, Any]) -> bool:
    """Whether an open pull request from the list is one this script judges at all."""
    return (pr.get("user") or {}).get("login") == DEPENDABOT_LOGIN and str(
        (pr.get("head") or {}).get("ref", "")
    ).startswith(BRANCH_PREFIX)


def normalize(name: str) -> str:
    """A package name in the form uv.lock writes it (PEP 503)."""
    return re.sub(r"[-_.]+", "-", name).lower()


def bump(old: str, new: str) -> str | None:
    """ "patch" or "minor" for an upward move between two plain release versions, else None.

    Only 1 to 3 numeric parts count as a plain release. A pre-release, post-release, dev, local or
    epoch version, or a fourth part, returns None, and so does a major bump or a downgrade.
    """
    a, b = _RELEASE.fullmatch(old), _RELEASE.fullmatch(new)
    if not a or not b:
        return None
    x = tuple(int(part or 0) for part in a.groups())
    y = tuple(int(part or 0) for part in b.groups())
    if y <= x or y[0] != x[0]:
        return None
    return "minor" if y[1] != x[1] else "patch"


def claims(message: str) -> dict[str, tuple[str, str]] | str:
    """The updates Dependabot's commit message names, as {name: (old, new)}, or why it can't tell.

    A grouped update lists each package on an "Updates `name` from A to B" line; a single update
    says "Bumps [name](link) from A to B." in its place. The `updated-dependencies` block must
    name the same packages, at the same new versions.
    """
    found = _UPDATES.findall(message) or _BUMPS.findall(message)
    if not found:
        return "the commit message names no update"
    named: dict[str, tuple[str, str]] = {}
    for name, old, new in found:
        key = normalize(name)
        if key in named:
            return f"the commit message names {name} twice"
        named[key] = (old, new)
    metadata = {normalize(name): version for name, version in _METADATA.findall(message)}
    if set(metadata) != set(named):
        return "the commit's metadata block names other packages than its Updates lines"
    for key, version in metadata.items():
        if version != named[key][1]:
            return f"the commit's metadata gives {key} {version}, its text {named[key][1]}"
    return named


def _packages(text: str, side: str) -> tuple[dict[str, Any], dict[str, dict[str, Any]]] | str:
    try:
        lock = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return f"uv.lock at the {side} does not parse: {exc}"
    packages = lock.pop("package", None)
    if not isinstance(packages, list) or not packages:
        return f"uv.lock at the {side} lists no packages"
    by_name: dict[str, dict[str, Any]] = {}
    for package in packages:
        name = normalize(str(package.get("name", "")))
        if not name or name in by_name:
            return f"uv.lock at the {side} has a missing or repeated package name {name!r}"
        by_name[name] = package
    return lock, by_name


def _hosts(package: dict[str, Any]) -> set[str]:
    entries = list(package.get("wheels") or [])
    if package.get("sdist"):
        entries.append(package["sdist"])
    parts = [urlsplit(str(entry.get("url"))) for entry in entries]
    return {f"{part.scheme}://{part.netloc}" for part in parts}


def check_lock(base: str, head: str, named: dict[str, tuple[str, str]]) -> str | None:
    """Why the lockfile change is not exactly the patch or minor updates named, or None."""
    before, after = _packages(base, "merge base"), _packages(head, "head")
    if isinstance(before, str):
        return before
    if isinstance(after, str):
        return after
    (base_top, old), (head_top, new) = before, after
    if base_top != head_top:
        return "uv.lock changes something outside its package list"
    if set(old) != set(new):
        added, removed = sorted(set(new) - set(old)), sorted(set(old) - set(new))
        return f"uv.lock adds {added} and removes {removed}"
    changed = {name for name in old if old[name] != new[name]}
    if changed != set(named):
        return f"uv.lock changes {sorted(changed)}, but the commit names {sorted(named)}"
    for name in sorted(changed):
        was, now = old[name], new[name]
        versions = (str(was.get("version")), str(now.get("version")))
        if versions != named[name]:
            return f"{name} moves {versions[0]} to {versions[1]}, not as the commit says"
        kind = bump(*versions)
        if kind not in ALLOWED_BUMPS:
            return f"{name} {versions[0]} to {versions[1]} is not a patch or minor bump"
        if was.get("source") != now.get("source"):
            return f"{name} changes its source"
        if not _hosts(now) <= _hosts(was):
            return f"{name} downloads from a host it did not use before"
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
    if len(commits) != 1:
        return f"the pull request has {len(commits)} commits, not exactly 1"
    author = (commits[0].get("author") or {}).get("login")
    verified = ((commits[0].get("commit") or {}).get("verification") or {}).get("verified")
    if author != DEPENDABOT_LOGIN or verified is not True:
        return f"its commit is not a verified commit by {DEPENDABOT_LOGIN}"
    if commits[0].get("sha") != head.get("sha"):
        return "its one commit is not the head"
    if not files or len(files) >= PAGE:
        return "the pull request's changed files could not be listed in one page"
    changed = {f.get("filename") for f in files}
    if not changed <= ALLOWED_FILES:
        extra = sorted(str(name) for name in changed - ALLOWED_FILES)
        return f"it changes files other than uv.lock: {', '.join(extra)}"
    return None


def _score_reason(body: str) -> str | None:
    scores = _SCORE.findall(body)
    if len(scores) != 1:
        return f"has {len(scores)} scores, not exactly 1"
    if float(scores[0]) != REQUIRED_SCORE:
        return f"scores {scores[0]}/5"
    # The reviewer writes its counts more than once (a "Counts:" line and a "Round N of M:" line).
    # At least one is required, and every one must say zero findings, so two that disagree refuse.
    counts = [tuple(int(n) for n in found) for found in _COUNTS.findall(body)]
    if not counts:
        return "has no finding counts line"
    for p1, p2, p3 in counts:
        if p1 or p2 or p3:
            return f"lists findings (P1 {p1}, P2 {p2}, P3 {p3})"
    verdicts = _SECURITY_LINE.findall(body)
    if len(verdicts) != 1:
        return f"has {len(verdicts)} 'Security pass verdict' lines, not exactly 1"
    if verdicts[0] != SECURITY_VERDICT:
        return f"has security pass verdict {verdicts[0]!r}, not {SECURITY_VERDICT!r}"
    if len(_SECURITY_PHRASE.findall(_plain(body))) != 1:
        return "mentions 'Security pass verdict' outside its one verdict line"
    return _tag_reason(body)


def _tag_reason(body: str) -> str | None:
    """Why `body` mentions a P1, P2 or P3 tag outside its counts lines, or None when it doesn't.

    This is the fail-closed half of the counts rule. The strict all-zero counts lines (what
    `_COUNTS` matches) are cut out, and any P1, P2 or P3 tag left anywhere in the body refuses the
    review, whatever is written next to it. Two review rounds found a nonzero count in a spelling
    the earlier per-spelling scan did not read, so the scan no longer tries to tell a count from
    prose: it refuses both. The cost is that a clean review mentioning a P-tag in prose ("no P1 or
    P2", "the round-1 P3 is fixed") waits for a person. On the 88 real 5/5 automated reviews on
    #340 to #453, 42 of the 56 with all-zero counts still pass, and all 32 that report a finding
    or have no counts line refuse.
    """
    left = _COUNTS.sub(" ", body)
    tag = _TAG.search(left)
    if tag:
        line = left[: tag.start()].count("\n") + 1
        return f"mentions {tag.group(0)!r} outside its counts lines (body line {line})"
    return None


def check_reviews(reviews: list[dict[str, Any]], head_sha: str) -> str | None:
    """Why no automated review has cleared `head_sha`, or None when one has.

    A review counts only when GitHub's own `commit_id` for it is exactly `head_sha`. A review that
    was posted on an older commit and later edited in place to name the new head keeps its old
    `commit_id`, so it never counts: the edit is text the reviewer wrote, while `commit_id` is data
    GitHub recorded, and a fresh review on the new head is what clears it.
    """
    if len(reviews) >= PAGE:
        return "the pull request has too many reviews to read in one page"
    for review in reviews:
        if review.get("state") == "CHANGES_REQUESTED":
            return f"{(review.get('user') or {}).get('login')!r} requested changes"
    reviewed = []
    for review in reviews:
        body = review.get("body") or ""
        if (review.get("user") or {}).get("login") != REVIEW_LOGIN or REVIEW_BANNER not in body:
            continue
        if review.get("commit_id") != head_sha:
            continue
        named = _HEAD_LINE.findall(body)
        if len(named) != 1 or not head_sha.startswith(named[0]):
            continue
        reviewed.append(review)
    if not reviewed:
        return f"no automated review names the current head {head_sha}"
    for review in reviewed:
        reason = _score_reason(review.get("body") or "")
        if reason:
            return f"automated review {review.get('id')} on {head_sha[:7]} {reason}"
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
        if run.get("status") == "completed" and run.get("conclusion") not in PASSING:
            return REFUSE, f"check {key[0]!r} ended {run.get('conclusion')!r}"
    waiting = []
    for name, app in required:
        req = newest.get((name, app))
        if req is None or req.get("status") != "completed":
            waiting.append(name)
        elif req.get("conclusion") != "success":
            return REFUSE, f"required check {name!r} ended {req.get('conclusion')!r}"
    waiting += [key[0] for key, run in newest.items() if run.get("status") != "completed"]
    for item in statuses:
        state = item.get("state")
        if state in ("failure", "error"):
            return REFUSE, f"status {item.get('context')!r} is {state}"
        if state != "success":
            waiting.append(str(item.get("context")))
    if waiting:
        return WAIT, f"waiting on {', '.join(repr(name) for name in sorted(set(waiting)))}"
    return MERGE, ""


def decide(snap: Snapshot) -> tuple[str, str, str]:
    """(verdict, reason, head sha) for one look at the pull request."""
    head_sha = str((snap.pr.get("head") or {}).get("sha", ""))
    if not re.fullmatch(r"[0-9a-f]{40}", head_sha):
        return REFUSE, "the pull request has no readable head SHA", head_sha
    reason = check_identity(snap.pr, snap.commits, snap.files)
    if reason:
        return REFUSE, reason, head_sha
    named = claims(str((snap.commits[0].get("commit") or {}).get("message", "")))
    if isinstance(named, str):
        return REFUSE, named, head_sha
    reason = check_lock(snap.base_lock, snap.head_lock, named)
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


def _gh_text(args: list[str]) -> str:
    return subprocess.run(
        ["gh", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="strict",  # a lockfile that is not UTF-8 is an error, never a guess
        check=True,
    ).stdout


def _gh(args: list[str]) -> Any:
    return json.loads(_gh_text(args))


def _lockfile(repo: str, sha: str) -> str:
    raw = "Accept: application/vnd.github.raw+json"
    return _gh_text(["api", "-H", raw, f"repos/{repo}/contents/{LOCKFILE}?ref={sha}"])


def list_candidates(repo: str) -> list[int]:
    """The numbers of the open pull requests this script judges. Raises on anything unreadable."""
    prs = _gh(["api", f"repos/{repo}/pulls?state=open&per_page={PAGE}"])
    if not isinstance(prs, list) or len(prs) >= PAGE:
        raise ValueError("could not read every open pull request in one page")
    return [int(pr["number"]) for pr in prs if is_candidate(pr)]


def fetch(repo: str, number: int) -> Snapshot:
    """One fresh look at the pull request. Raises on anything it cannot read."""
    owner, name = repo.split("/")
    pr = _gh(["api", f"repos/{repo}/pulls/{number}"])
    sha = pr["head"]["sha"]
    compare = _gh(["api", f"repos/{repo}/compare/{pr['base']['sha']}...{sha}"])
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
        base_lock=_lockfile(repo, compare["merge_base_commit"]["sha"]),
        head_lock=_lockfile(repo, sha),
        required=required_checks(),
    )


def merge(repo: str, number: int, sha: str) -> None:
    body = (
        f"Merged automatically after an automated review of head {sha} and every check passed "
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


_ERRORS = (
    OSError,
    subprocess.CalledProcessError,
    ValueError,
    LookupError,
    TypeError,
    AttributeError,
)


def sweep(
    repo: str,
    candidates: Callable[[str], list[int]] = list_candidates,
    look: Callable[[str, int], Snapshot] = fetch,
    do_merge: Callable[[str, int, str], None] = merge,
) -> int:
    """Judge every candidate once. 0 unless an answer was unreadable or a merge failed."""
    try:
        numbers = candidates(repo)
    except _ERRORS as exc:
        print(f"::error::could not list the open pull requests: {clean(exc)}")
        return 1
    print(f"{len(numbers)} open Dependabot uv pull request(s): {numbers}")
    code = 0
    for number in numbers:
        try:
            verdict, reason, sha = decide(look(repo, number))
        except _ERRORS as exc:
            print(f"::error::could not read pull request #{number}: {clean(exc)}")
            code = 1
            continue
        if verdict == REFUSE:
            print(f"::notice::not merging #{number}: {clean(reason)}")
        elif verdict == WAIT:
            print(f"#{number} not yet: {clean(reason)}")
        else:
            try:
                do_merge(repo, number, sha)
            except (OSError, subprocess.CalledProcessError) as exc:
                print(f"::error::merging #{number} at {clean(sha)} failed: {clean(exc)}")
                code = 1
                continue
            print(f"merged #{number} at {sha}")
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", args.repo):
        print("::error::need --repo owner/name (or GITHUB_REPOSITORY)")
        return 2
    return sweep(args.repo)


if __name__ == "__main__":
    sys.exit(main())
