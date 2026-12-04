"""scripts/dependabot_automerge.py: merge a Dependabot uv patch or minor update only after an
automated review covered its exact head and the lockfile changes only what the commit says, and
refuse on any doubt (GM-20)."""

from __future__ import annotations

import copy
import importlib.util
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "dependabot_automerge", REPO / "scripts" / "dependabot_automerge.py"
)
assert _spec and _spec.loader
am = importlib.util.module_from_spec(_spec)
sys.modules["dependabot_automerge"] = am  # a dataclass looks its module up here
_spec.loader.exec_module(am)

SHA = "0123456789abcdef0123456789abcdef01234567"
REPO_NAME = "kphutt/gdmutant"
REQUIRED = [("Verify (ubuntu-24.04)", "github-actions"), ("Socket Security: Project Report", "s")]

#: The summary shape the automated reviewer posts on this repository today, modelled on review
#: 6121506467 on #453 with every count at zero and a 5/5 verdict. It writes its counts twice: a
#: "Counts:" line and a "Round N of M:" line.
REVIEW_BODY = (
    "> [!NOTE]\n> Automated review. An AI wrote this, not a project maintainer. It's advisory only"
    " and never blocks or approves the merge.\n\n"
    f"Head {SHA[:7]}.\n\n"
    "## Operator review brief\n"
    "- Required checks at this head (read, not re-run): all passed.\n"
    "- Findings: none.\n"
    "- Hunks that need human eyes: the `ruff` block in `uv.lock`.\n\n"
    "## Summary\n"
    "Verdict: lockfile-only patch bump to a dev tool, consistent and clean; 5/5.\n\n"
    "Counts: P1 0, P2 0, P3 0 (grounded 0, opinion 0).\n"
    "Round 1 of 6: P1 0, P2 0, P3 0\n"
    "Self-check: suspected 0, proved 0, killed 0, demoted 0.\n"
    "Round: 1/6\n"
    "Security pass verdict: clean\n"
)

PYPI = {"registry": "https://pypi.org/simple"}
HOST = "https://files.pythonhosted.org"


def _message(*updates: tuple[str, str, str]) -> str:
    """A Dependabot grouped-update commit message naming `updates` as (name, old, new)."""
    lines = ["deps: bump the python group", ""]
    lines += [
        f"Updates `{name}` from {old} to {new}\n- [Commits](x)\n" for name, old, new in updates
    ]
    lines += ["---", "updated-dependencies:"]
    for name, _, new in updates:
        lines += [
            f"- dependency-name: {name}",
            f"  dependency-version: {new}",
            "  dependency-type: direct:development",
        ]
    lines += ["...", "", "Signed-off-by: dependabot[bot] <bot@example.com>"]
    return "\n".join(lines)


def _package(name: str, version: str, source: Any = None, host: str = HOST) -> dict[str, Any]:
    return {
        "name": name,
        "version": version,
        "source": PYPI if source is None else source,
        "sdist": {"url": f"{host}/{name}-{version}.tar.gz", "hash": f"sha256:{version}"},
        "wheels": [{"url": f"{host}/{name}-{version}.whl", "hash": f"sha256:w{version}"}],
    }


def _toml_value(value: Any) -> str:
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{k} = {_toml_value(v)}" for k, v in value.items()) + " }"
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if isinstance(value, int):
        return str(value)
    return f'"{value}"'


def _lock(packages: list[dict[str, Any]], revision: int = 3) -> str:
    out = ["version = 1", f"revision = {revision}", 'requires-python = ">=3.12"', ""]
    for package in packages:
        out.append("[[package]]")
        out += [f"{key} = {_toml_value(value)}" for key, value in package.items()]
        out.append("")
    return "\n".join(out)


BASE_PACKAGES = [_package("ruff", "0.17.5"), _package("mypy", "2.4.0"), _package("pytest", "9.1.1")]


def _head_packages(**versions: str) -> list[dict[str, Any]]:
    return [_package(p["name"], versions.get(p["name"], p["version"])) for p in BASE_PACKAGES]


def _run(name: str, app: str, conclusion: str | None = "success") -> dict[str, Any]:
    status = "completed" if conclusion else "in_progress"
    return {"id": 1, "name": name, "app": {"slug": app}, "status": status, "conclusion": conclusion}


def _snap(
    message: str | None = None, head: list[dict[str, Any]] | None = None, base: str | None = None
) -> Any:
    runs = [_run(name, app) for name, app in REQUIRED]
    return am.Snapshot(
        pr={
            "state": "open",
            "draft": False,
            "mergeable_state": "blocked",
            "user": {"login": "dependabot[bot]"},
            "head": {"sha": SHA, "ref": "dependabot/uv/python-abc", "repo": {"full_name": "a/b"}},
            "base": {"ref": "main", "repo": {"full_name": "a/b"}},
        },
        commits=[
            {
                "sha": SHA,
                "author": {"login": "dependabot[bot]"},
                "commit": {
                    "verification": {"verified": True},
                    "message": _message(("ruff", "0.17.5", "0.17.6"))
                    if message is None
                    else message,
                },
            }
        ],
        files=[{"filename": "uv.lock"}],
        reviews=[
            {
                "id": 9,
                "state": "COMMENTED",
                "user": {"login": "kphutt"},
                "commit_id": SHA,
                "body": REVIEW_BODY,
            }
        ],
        threads={
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviewThreads": {
                            "pageInfo": {"hasNextPage": False},
                            "nodes": [{"isResolved": True}],
                        }
                    }
                }
            }
        },
        check_runs=runs,
        check_total=len(runs),
        status={"total_count": 0, "statuses": []},
        base_lock=_lock(BASE_PACKAGES) if base is None else base,
        head_lock=_lock(_head_packages(ruff="0.17.6") if head is None else head),
        required=list(REQUIRED),
    )


def _decide(snap: Any = None) -> tuple[str, str]:
    verdict, reason, _ = am.decide(snap or _snap())
    return verdict, reason


def test_a_clean_patch_update_reviewed_at_its_head_merges() -> None:
    assert _decide() == (am.MERGE, "")


def test_a_group_of_patch_and_minor_updates_merges() -> None:
    message = _message(("ruff", "0.17.5", "0.17.6"), ("pytest", "9.1.1", "9.2.0"))
    snap = _snap(message, _head_packages(ruff="0.17.6", pytest="9.2.0"))
    assert _decide(snap) == (am.MERGE, "")


# --- the version comparison ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("old", "new", "kind"),
    [
        ("0.17.5", "0.17.6", "patch"),
        ("11.0", "11.2", "minor"),
        ("9.1.1", "9.2.0", "minor"),
        ("1", "1.0.1", "patch"),
        ("1.9.9", "1.10", "minor"),
        ("1.2.3", "2.0.0", None),
        ("0.17.6", "0.17.5", None),
        ("1.2.3", "1.2.3", None),
        ("1.2.3", "1.2.4rc1", None),
        ("1.2.3", "1.2.3.post1", None),
        ("1.2.3", "1!1.2.4", None),
        ("1.2.3", "1.2.3.4", None),
        ("1.2.3", "1.2.4+local", None),
        ("v1.2.3", "v1.2.4", None),
        ("", "1.0", None),
    ],
)
def test_bump_names_only_upward_plain_release_moves(old: str, new: str, kind: str | None) -> None:
    assert am.bump(old, new) == kind


# --- what the commit claims ---------------------------------------------------------------------


def test_claims_read_grouped_and_single_update_messages() -> None:
    assert am.claims(_message(("Foo_Bar", "1.0", "1.1"))) == {"foo-bar": ("1.0", "1.1")}
    single = (
        "deps: bump wcmatch from 11.0 to 11.2\n\n"
        "Bumps [wcmatch](https://github.com/x/wcmatch) from 11.0 to 11.2.\n\n---\n"
        "updated-dependencies:\n- dependency-name: wcmatch\n  dependency-version: '11.2'\n...\n"
    )
    assert am.claims(single) == {"wcmatch": ("11.0", "11.2")}


@pytest.mark.parametrize(
    ("message", "words"),
    [
        ("deps: bump things\n\nnothing here\n", "names no update"),
        (_message(("ruff", "1.0", "1.1"), ("Ruff", "1.0", "1.1")), "twice"),
        (
            _message(("ruff", "1.0", "1.1")).replace("dependency-name: ruff", "dependency-name: x"),
            "other packages",
        ),
        (
            _message(("ruff", "1.0", "1.1")).replace(
                "dependency-version: 1.1", "dependency-version: 1.2"
            ),
            "metadata gives ruff 1.2",
        ),
        (_message(("ruff", "1.0", "1.1")).split("---")[0], "other packages"),
    ],
)
def test_a_message_that_does_not_name_its_updates_consistently_refuses(
    message: str, words: str
) -> None:
    reason = am.claims(message)
    assert isinstance(reason, str) and words in reason
    verdict, why = _decide(_snap(message))
    assert verdict == am.REFUSE and words in why


# --- what the lockfile changes ------------------------------------------------------------------


def _lock_reason(head: list[dict[str, Any]] | str, message: str | None = None) -> str:
    snap = _snap(message)
    snap.head_lock = head if isinstance(head, str) else _lock(head)
    verdict, reason = _decide(snap)
    assert verdict == am.REFUSE
    return reason


def test_a_transitive_package_the_commit_does_not_name_refuses() -> None:
    head = _head_packages(ruff="0.17.6", mypy="2.4.1")
    assert "but the commit names" in _lock_reason(head)


def test_a_named_package_that_did_not_change_refuses() -> None:
    message = _message(("ruff", "0.17.5", "0.17.6"), ("mypy", "2.4.0", "2.4.1"))
    assert "but the commit names" in _lock_reason(_head_packages(ruff="0.17.6"), message)


def test_a_version_other_than_the_commit_claims_refuses() -> None:
    assert "not as the commit says" in _lock_reason(_head_packages(ruff="0.17.7"))


def test_an_old_version_other_than_the_commit_claims_refuses() -> None:
    message = _message(("ruff", "0.17.4", "0.17.6"))
    assert "not as the commit says" in _lock_reason(_head_packages(ruff="0.17.6"), message)


def test_a_major_bump_named_honestly_still_refuses() -> None:
    message = _message(("ruff", "0.17.5", "1.0.0"))
    assert "not a patch or minor" in _lock_reason(_head_packages(ruff="1.0.0"), message)


def test_a_hash_change_without_a_version_change_refuses() -> None:
    head = _head_packages(ruff="0.17.6")
    head[1]["sdist"]["hash"] = "sha256:tampered"
    assert "but the commit names" in _lock_reason(head)


def test_a_changed_source_refuses() -> None:
    head = _head_packages(ruff="0.17.6")
    head[0]["source"] = {"registry": "https://evil.example/simple"}
    assert "changes its source" in _lock_reason(head)


def test_a_download_from_a_new_host_refuses() -> None:
    head = _head_packages()
    head[0] = _package("ruff", "0.17.6", host="https://evil.example")
    assert "did not use before" in _lock_reason(head)


def test_an_added_or_removed_package_refuses() -> None:
    added = [*_head_packages(ruff="0.17.6"), _package("evil", "1.0")]
    assert "adds ['evil']" in _lock_reason(added)
    removed = _head_packages(ruff="0.17.6")[:2]
    assert "removes ['pytest']" in _lock_reason(removed)


def test_a_change_outside_the_package_list_refuses() -> None:
    head = _lock(_head_packages(ruff="0.17.6"), revision=5)
    assert "outside its package list" in _lock_reason(head)


@pytest.mark.parametrize(
    ("head", "words"),
    [
        ("this is [not toml", "does not parse"),
        ("version = 1\n", "lists no packages"),
        ("version = 1\npackage = []\n", "lists no packages"),
        (_lock([*_head_packages(ruff="0.17.6"), _package("Ruff", "0.17.6")]), "repeated"),
        (_lock([*_head_packages(ruff="0.17.6"), {"version": "1.0"}]), "missing or repeated"),
    ],
)
def test_a_lockfile_that_cannot_be_read_plainly_refuses(head: str, words: str) -> None:
    assert words in _lock_reason(head)


def test_an_unreadable_base_lockfile_refuses() -> None:
    snap = _snap(base="")
    verdict, reason = _decide(snap)
    assert verdict == am.REFUSE and "merge base" in reason


# --- who and what the pull request is ----------------------------------------------------------


def _edit(path: str, value: Any) -> Any:
    """A clean snapshot with the field at `path` (an attribute, then keys) set to `value`."""
    snap = _snap()
    attr, *keys = path.split(".")
    if not keys:
        setattr(snap, attr, value)
        return snap
    target: Any = getattr(snap, attr)
    for key in keys[:-1]:
        target = target[int(key) if key.isdigit() else key]
    target[int(keys[-1]) if keys[-1].isdigit() else keys[-1]] = value
    return snap


@pytest.mark.parametrize(
    ("path", "value", "words"),
    [
        ("pr.state", "closed", "not open"),
        ("pr.draft", True, "draft"),
        ("pr.draft", None, "draft"),
        ("pr.user", {"login": "kphutt"}, "not opened by"),
        ("pr.user", {"login": "dependabot"}, "not opened by"),
        ("pr.head.repo", {"full_name": "fork/b"}, "not in this repository"),
        ("pr.head.repo", None, "not in this repository"),
        ("pr.base.repo", None, "not in this repository"),
        ("pr.head.ref", "dependabot/github_actions/x", "does not start"),
        ("pr.head.ref", "feature/dependabot/uv/x", "does not start"),
        ("pr.base.ref", "release", "does not target"),
        ("commits", [], "0 commits"),
        ("commits.0.author", {"login": "kphutt"}, "not a verified commit"),
        ("commits.0.author", None, "not a verified commit"),
        ("commits.0.commit.verification", {"verified": False}, "not a verified commit"),
        ("commits.0.commit.verification", None, "not a verified commit"),
        ("commits.0.sha", "f" * 40, "not the head"),
        ("files", [], "one page"),
        ("files", [{"filename": "uv.lock"}, {"filename": "pyproject.toml"}], "pyproject.toml"),
        ("files", [{"filename": ".github/workflows/ci.yml"}], ".github"),
        ("pr.mergeable_state", "behind", "behind"),
        ("pr.mergeable_state", "dirty", "dirty"),
        ("pr.head.sha", SHA[:7], "head SHA"),
        ("pr.head.sha", None, "head SHA"),
    ],
)
def test_anything_but_a_plain_dependabot_lockfile_pull_request_refuses(
    path: str, value: Any, words: str
) -> None:
    verdict, reason = _decide(_edit(path, value))
    assert verdict == am.REFUSE and words in reason


def test_no_repository_on_either_side_refuses_rather_than_matching() -> None:
    snap = _snap()
    snap.pr["head"]["repo"] = None
    snap.pr["base"]["repo"] = None
    verdict, reason = _decide(snap)
    assert verdict == am.REFUSE and "not in this repository" in reason


def test_exactly_one_commit_even_when_every_commit_is_dependabot_s() -> None:
    snap = _snap()
    snap.commits.append(copy.deepcopy(snap.commits[0]))
    verdict, reason = _decide(snap)
    assert verdict == am.REFUSE and "2 commits" in reason


def test_a_full_page_of_files_or_reviews_refuses_rather_than_guess() -> None:
    for attr, item in (
        ("files", {"filename": "uv.lock"}),
        ("reviews", {"state": "COMMENTED", "user": {"login": "x"}, "body": ""}),
    ):
        snap = _snap()
        # A full page that still holds the one good item, so only the page check can refuse it.
        keep = getattr(snap, attr)[:1]
        setattr(snap, attr, keep + [copy.deepcopy(item) for _ in range(am.PAGE - 1)])
        assert _decide(snap)[0] == am.REFUSE, attr


def test_candidates_are_dependabot_uv_branches_only() -> None:
    def pr(login: str, ref: str) -> dict[str, Any]:
        return {"user": {"login": login}, "head": {"ref": ref}}

    assert am.is_candidate(pr("dependabot[bot]", "dependabot/uv/python-1"))
    assert not am.is_candidate(pr("dependabot[bot]", "dependabot/github_actions/x"))
    assert not am.is_candidate(pr("kphutt", "dependabot/uv/python-1"))
    assert not am.is_candidate({})


# --- the automated review -----------------------------------------------------------------------


def _review(snap: Any, **over: Any) -> Any:
    snap.reviews[0].update(over)
    return snap


@pytest.mark.parametrize(
    "over",
    [
        {"user": {"login": "someone"}},
        {"user": None},
        {"commit_id": "f" * 40},
        {"commit_id": SHA[:7]},
        {"body": REVIEW_BODY.replace("Automated review", "Review")},
        {"body": REVIEW_BODY.replace(f"Head {SHA[:7]}", "Head fffffff")},
        {"body": REVIEW_BODY.replace(f"Head {SHA[:7]}.", "Head is the latest.")},
        {"body": REVIEW_BODY + f"\nHead {SHA[:8]}.\n"},
        {"body": REVIEW_BODY.replace(f"Head {SHA[:7]}.", f"Old head was {SHA[:7]}.")},
        {"body": None},
    ],
)
def test_a_review_that_does_not_name_this_head_from_the_reviewer_does_not_count(
    over: dict[str, Any],
) -> None:
    verdict, reason = _decide(_review(_snap(), **over))
    assert verdict == am.REFUSE and "no automated review" in reason


def test_the_full_head_sha_in_the_body_counts() -> None:
    body = REVIEW_BODY.replace(f"Head {SHA[:7]}.", f"Head {SHA}.")
    assert _decide(_review(_snap(), body=body))[0] == am.MERGE


@pytest.mark.parametrize(
    ("body", "words"),
    [
        (REVIEW_BODY.replace("5/5", "4/5"), "scores 4/5"),
        (REVIEW_BODY.replace("5/5", "4.5/5"), "scores 4.5/5"),
        (REVIEW_BODY.replace("5/5", "10/5"), "scores 10/5"),
        (REVIEW_BODY.replace("5/5", "6/5"), "scores 6/5"),
        (REVIEW_BODY.replace("5/5", "5.5/5"), "scores 5.5/5"),
        (REVIEW_BODY.replace("5/5", "five out of five"), "0 scores"),
        (REVIEW_BODY + "\nAn earlier round was 5/5.\n", "2 scores"),
        (REVIEW_BODY.replace("P3 0", "P3 1"), "lists findings"),
        (REVIEW_BODY.replace("P1 0", "P1 2"), "lists findings"),
        (
            REVIEW_BODY.replace("Round 1 of 6: P1 0, P2 0, P3 0", "Round 1 of 6: P1 0, P2 0, P3 1"),
            "lists findings (P1 0, P2 0, P3 1)",
        ),
        (
            REVIEW_BODY.replace("Counts: P1 0, P2 0, P3 0", "Counts: P1 0, P2 1, P3 0"),
            "lists findings (P1 0, P2 1, P3 0)",
        ),
    ],
)
def test_a_review_without_exactly_one_clean_5_of_5_refuses(body: str, words: str) -> None:
    verdict, reason = _decide(_review(_snap(), body=body))
    assert verdict == am.REFUSE and words in reason


@pytest.mark.parametrize(
    ("body", "words"),
    [
        (REVIEW_BODY.replace("Security pass verdict: clean\n", ""), "0 'Security pass verdict'"),
        (REVIEW_BODY.replace("verdict: clean", "verdict: findings"), "'findings'"),
        (REVIEW_BODY.replace("verdict: clean", "verdict: clean-ish"), "'clean-ish'"),
        (REVIEW_BODY.replace("Security pass verdict: clean", "Security: clean"), "0 'Security"),
        (REVIEW_BODY.replace("verdict: clean", "verdict: Clean"), "'Clean'"),
        (REVIEW_BODY.replace("Security pass", "security pass"), "0 'Security pass verdict'"),
        (REVIEW_BODY.replace("Security pass", "- Security pass"), "0 'Security pass verdict'"),
        (REVIEW_BODY + "Security pass verdict: findings\n", "2 'Security pass verdict'"),
        (REVIEW_BODY + "- Security pass verdict: blocked\n", "outside its one verdict line"),
        (REVIEW_BODY + "**Security pass verdict: blocked**\n", "outside its one verdict line"),
        (REVIEW_BODY + "security pass verdict: blocked\n", "outside its one verdict line"),
        (REVIEW_BODY + "> Security pass verdict: blocked\n", "outside its one verdict line"),
        (REVIEW_BODY + "Security-pass verdict: blocked\n", "outside its one verdict line"),
        (REVIEW_BODY + "Security **pass** verdict: blocked\n", "outside its one verdict line"),
        (REVIEW_BODY + "Security pass **verdict**: blocked\n", "outside its one verdict line"),
        (REVIEW_BODY + "*Security* pass verdict: blocked\n", "outside its one verdict line"),
        (REVIEW_BODY + "Security\u200bpass verdict: blocked\n", "outside its one verdict line"),
        (REVIEW_BODY + "Security_pass_verdict: blocked\n", "outside its one verdict line"),
        (REVIEW_BODY + "Sec\u200burity pass verdict: blocked\n", "outside its one verdict line"),
        (REVIEW_BODY + "Sec\u00adurity pass verdict: blocked\n", "outside its one verdict line"),
        (REVIEW_BODY + "Security <b>pass</b> verdict: blocked\n", "outside its one verdict line"),
        (REVIEW_BODY + "Security&nbsp;pass verdict: blocked\n", "outside its one verdict line"),
        (REVIEW_BODY + "\uff33ecurity pass verdict: blocked\n", "outside its one verdict line"),
    ],
)
def test_a_review_without_exactly_one_clean_security_verdict_refuses(body: str, words: str) -> None:
    verdict, reason = _decide(_review(_snap(), body=body))
    assert verdict == am.REFUSE and words in reason


def test_a_clean_security_verdict_with_trailing_space_merges() -> None:
    body = REVIEW_BODY.replace("verdict: clean\n", "verdict: clean  \n")
    assert _decide(_review(_snap(), body=body)) == (am.MERGE, "")


def _without_counts(body: str) -> str:
    return "\n".join(line for line in body.splitlines() if "P1 0, P2 0, P3 0" not in line)


def test_the_current_summary_shape_with_two_zero_counts_lines_merges() -> None:
    assert REVIEW_BODY.count("P1 0, P2 0, P3 0") == 2
    assert _decide(_review(_snap(), body=REVIEW_BODY)) == (am.MERGE, "")


@pytest.mark.parametrize(
    ("counts", "words"),
    [
        ("", "has no finding counts line"),
        ("Counts: none.", "has no finding counts line"),
        ("Counts: `P1 n, P2 n, P3 n`", "has no finding counts line"),
        ("Counts: xP1 0, P2 0, P3 0", "has no finding counts line"),
        ("Counts: P10 0, P2 0, P3 0", "has no finding counts line"),
        ("Counts: P10, P2 0, P3 0", "has no finding counts line"),
        ("Counts: P1 0 / P2 0 / P3 1", "lists findings (P1 0, P2 0, P3 1)"),
        ("Counts: **P1** 0, **P2** 0, **P3** 1", "lists findings (P1 0, P2 0, P3 1)"),
        ("Counts: P1: 0; P2: 2; P3: 0", "lists findings (P1 0, P2 2, P3 0)"),
        ("Counts: P1 0, P2 0, P3 0.5", "has no finding counts line"),
        ("Counts: P1 0, P2 0, P3 0,5", "has no finding counts line"),
        ("Counts: P1 0.5, P2 0, P3 0", "has no finding counts line"),
    ],
)
def test_a_missing_or_nonzero_counts_line_in_any_spelling_refuses(counts: str, words: str) -> None:
    body = _without_counts(REVIEW_BODY) + "\n" + counts + "\n"
    verdict, reason = _decide(_review(_snap(), body=body))
    assert verdict == am.REFUSE and words in reason


#: The middle dot (U+00B7) the reviewer has used between counts, kept as an escape so this
#: file stays ASCII.
DOT = "\u00b7"


def test_a_nonzero_middle_dot_counts_line_beside_a_zero_round_line_refuses() -> None:
    body = _without_counts(REVIEW_BODY) + (
        f"\nCounts: P1 0 {DOT} P2 0 {DOT} P3 1 (grounded 1, opinion 0).\n"
        "Round 3 of 6: P1 0, P2 0, P3 0\n"
    )
    verdict, reason = _decide(_review(_snap(), body=body))
    assert verdict == am.REFUSE and "lists findings (P1 0, P2 0, P3 1)" in reason


def test_number_first_findings_line_with_a_finding_refuses() -> None:
    # The reviewer's own proof from round 4 on #453.
    body = _without_counts(REVIEW_BODY) + (
        "\n- Findings: 0 P1, 0 P2, 1 P3. It is grounded by a text check, not opinion.\n"
        "Counts: P1 0, P2 0, P3 0 (grounded 0, opinion 0).\n"
        "Round 4 of 6: P1 0, P2 0, P3 0\n"
    )
    verdict, _ = _decide(_review(_snap(), body=body))
    assert verdict == am.REFUSE


@pytest.mark.parametrize(
    "mention",
    [
        # The reviewer's six round-5 lines on #453, each of which merged under the old scan.
        "- P3 GROUNDED, `scripts/x.py:12`: off-by-one in the loop.",
        "- P2 OPINION, `scripts/x.py:3`: rename this.",
        "- `P3`: 1 open",
        "- P3 (1): stale docstring.",
        "- P3, 1 open.",
        "- p3: 1",
        # Spellings earlier rounds named.
        "- Findings: 0 P1, 0 P2, 1 P3.",
        "- There is one P3 opinion note.",
        "- Findings: **P3** 2",
        "- P3 x1 on the lockfile comment.",
        "- two P3s, both small.",
        "- 1 P1 open.",
        # Round 6: a tag inside markdown emphasis or glued to other text is still a tag.
        "- _P3_ GROUNDED: off-by-one in the loop.",
        "- __P2__ OPINION: rename this.",
        "- 1xP3 left open.",
        "- The log names it xP3 2.",
    ],
)
def test_any_tag_outside_the_counts_lines_refuses(mention: str) -> None:
    verdict, reason = _decide(_review(_snap(), body=REVIEW_BODY + mention + "\n"))
    assert verdict == am.REFUSE and "outside its counts lines" in reason


@pytest.mark.parametrize(
    "prose",
    [
        "- Findings: none; no P1 or P2, and nothing at P3.",
        "- The round-1 P3 (a stale comment) is fixed in abc1234.",
        "- P1 = blocks the merge, P2 = should fix, P3 = optional.",
        "- Findings: 0 P1, 0 P2, 0 P3 open.",
    ],
)
def test_a_clean_review_that_names_a_tag_in_prose_waits_for_a_person(prose: str) -> None:
    # The intended cost of failing closed: the rule cannot tell this prose from a finding.
    verdict, reason = _decide(_review(_snap(), body=REVIEW_BODY + prose + "\n"))
    assert verdict == am.REFUSE and "outside its counts lines" in reason


@pytest.mark.parametrize(
    "text", ["- P4 is not a tag here.", "- P10", "- Version 2P30.", "- Part 12P3x."]
)
def test_a_digit_next_to_it_is_all_that_stops_a_tag(text: str) -> None:
    assert _decide(_review(_snap(), body=REVIEW_BODY + text + "\n")) == (am.MERGE, "")


def test_a_lowercase_counts_line_is_not_a_strict_one_so_it_refuses() -> None:
    body = REVIEW_BODY + "Also: p1 0, p2 0, p3 0\n"
    verdict, reason = _decide(_review(_snap(), body=body))
    assert verdict == am.REFUSE and "'p1'" in reason


def test_an_all_zero_middle_dot_review_merges() -> None:
    body = _without_counts(REVIEW_BODY) + (
        f"\nCounts: P1 0 {DOT} P2 0 {DOT} P3 0 (grounded 0, opinion 0).\n"
        f"Round 3 of 6: P1 0 {DOT} P2 0 {DOT} P3 0\n"
    )
    assert len(am._COUNTS.findall(body)) == 2
    assert _decide(_review(_snap(), body=body)) == (am.MERGE, "")


def test_a_nonzero_count_beside_zero_lines_still_refuses() -> None:
    body = REVIEW_BODY + "Also: **P1** 0, **P2** 0, **P3** 1\n"
    verdict, reason = _decide(_review(_snap(), body=body))
    assert verdict == am.REFUSE and "P3 1" in reason


def test_every_automated_review_on_the_head_has_to_pass_not_just_the_newest() -> None:
    snap = _snap()
    older = dict(snap.reviews[0], id=3, body=REVIEW_BODY.replace("5/5", "3/5"))
    snap.reviews.insert(0, older)
    assert _decide(snap)[0] == am.REFUSE


def test_a_low_score_on_an_older_head_does_not_block_the_new_one() -> None:
    snap = _snap()
    old = dict(snap.reviews[0], id=3, commit_id="f" * 40, body=REVIEW_BODY.replace("5/5", "2/5"))
    snap.reviews.insert(0, old)
    assert _decide(snap)[0] == am.MERGE


def test_a_request_for_changes_from_anyone_refuses() -> None:
    snap = _snap()
    snap.reviews.append({"id": 11, "state": "CHANGES_REQUESTED", "user": {"login": "x"}})
    verdict, reason = _decide(snap)
    assert verdict == am.REFUSE and "requested changes" in reason


def test_an_unresolved_thread_or_a_second_page_of_threads_refuses() -> None:
    snap = _snap()
    threads = snap.threads["data"]["repository"]["pullRequest"]["reviewThreads"]
    threads["nodes"].append({"isResolved": False})
    assert "unresolved" in _decide(snap)[1]
    snap = _snap()
    threads = snap.threads["data"]["repository"]["pullRequest"]["reviewThreads"]
    threads["pageInfo"]["hasNextPage"] = True
    assert "one page" in _decide(snap)[1]


def test_a_thread_answer_that_cannot_be_read_raises_so_the_run_fails() -> None:
    snap = _snap()
    snap.threads = {"errors": [{"message": "nope"}]}
    with pytest.raises(LookupError):
        _decide(snap)


# --- checks -------------------------------------------------------------------------------------


def test_a_required_check_still_running_or_missing_waits() -> None:
    snap = _snap()
    snap.check_runs[0] = _run(*REQUIRED[0], None)
    assert _decide(snap)[0] == am.WAIT
    snap = _snap()
    del snap.check_runs[1]
    snap.check_total -= 1
    verdict, reason = _decide(snap)
    assert verdict == am.WAIT and "Socket Security" in reason


def test_a_required_check_from_the_wrong_app_does_not_count() -> None:
    snap = _snap()
    snap.check_runs[0]["app"] = {"slug": "someone-else"}
    assert _decide(snap)[0] == am.WAIT


@pytest.mark.parametrize("conclusion", ["skipped", "neutral", "failure", "cancelled", "timed_out"])
def test_a_required_check_has_to_succeed(conclusion: str) -> None:
    snap = _snap()
    snap.check_runs[0]["conclusion"] = conclusion
    assert _decide(snap)[0] == am.REFUSE


def test_the_newest_run_of_a_check_is_the_one_that_counts() -> None:
    snap = _snap()
    snap.check_runs[0] = dict(snap.check_runs[0], id=5, conclusion="failure")
    snap.check_runs.append(dict(snap.check_runs[0], id=6, conclusion="success"))
    snap.check_total += 1
    assert _decide(snap)[0] == am.MERGE
    snap.check_runs[-1]["id"] = 4
    assert _decide(snap)[0] == am.REFUSE


def test_any_other_failing_or_running_check_blocks_but_a_skipped_one_does_not() -> None:
    snap = _snap()
    snap.check_runs.append(_run("Mutation sweep", "github-actions", "skipped"))
    snap.check_total = len(snap.check_runs)
    assert _decide(snap)[0] == am.MERGE
    snap.check_runs.append(_run("License compliance", "github-actions", "failure"))
    snap.check_total += 1
    assert _decide(snap)[0] == am.REFUSE
    snap.check_runs[-1] = _run("License compliance", "github-actions", None)
    assert _decide(snap)[0] == am.WAIT


def test_check_runs_or_statuses_not_all_read_refuse() -> None:
    snap = _snap()
    snap.check_total += 1
    assert "check runs" in _decide(snap)[1]
    snap = _snap()
    snap.check_total = am.PAGE
    assert _decide(snap)[0] == am.REFUSE
    snap = _snap()
    snap.status = {"total_count": 2, "statuses": [{"state": "success", "context": "c"}]}
    assert "commit status" in _decide(snap)[1]
    snap.status = {}
    assert _decide(snap)[0] == am.REFUSE


@pytest.mark.parametrize(
    ("state", "verdict"),
    [("success", "merge"), ("pending", "wait"), ("failure", "refuse"), ("error", "refuse")],
)
def test_commit_statuses_count_too(state: str, verdict: str) -> None:
    snap = _snap()
    snap.status = {"total_count": 1, "statuses": [{"state": state, "context": "legacy"}]}
    assert _decide(snap)[0] == verdict


def test_an_empty_required_check_list_refuses() -> None:
    snap = _snap()
    snap.required = []
    assert _decide(snap)[0] == am.REFUSE


def test_the_required_checks_come_from_the_branch_protection_source() -> None:
    required = am.required_checks()
    names = [name for name, _ in required]
    assert "Verify (ubuntu-24.04)" in names and "Workflow security (zizmor)" in names
    socket = [app for name, app in required if name.startswith("Socket Security")]
    assert socket and set(socket) == {am.REQUIRED_APP_CHECK_APP}
    assert "Dependabot auto-merge" not in names


# --- the sweep ----------------------------------------------------------------------------------


def _sweep(
    looks: dict[int, Any], numbers: Any = None, merge_error: bool = False
) -> tuple[int, list[Any]]:
    merged: list[Any] = []

    def candidates(repo: str) -> list[int]:
        if isinstance(numbers, Exception):
            raise numbers
        return list(looks) if numbers is None else numbers

    def look(repo: str, number: int) -> Any:
        item = looks[number]
        if isinstance(item, Exception):
            raise item
        return item

    def do_merge(repo: str, number: int, sha: str) -> None:
        if merge_error:
            raise subprocess.CalledProcessError(1, ["gh"])
        merged.append((number, sha))

    code = am.sweep(REPO_NAME, candidates=candidates, look=look, do_merge=do_merge)
    return code, merged


def test_the_sweep_merges_ready_ones_and_leaves_the_rest() -> None:
    waiting = _snap()
    waiting.check_runs[0] = _run(*REQUIRED[0], None)
    refused = _edit("pr.base.ref", "release")
    assert _sweep({1: waiting, 2: _snap(), 3: refused}) == (0, [(2, SHA)])


def test_the_sweep_with_nothing_to_do_exits_0() -> None:
    assert _sweep({}) == (0, [])


@pytest.mark.parametrize(
    "error",
    [subprocess.CalledProcessError(1, ["gh"]), ValueError("bad json"), KeyError("head")],
)
def test_an_unreadable_answer_fails_the_run_but_the_others_are_still_judged(
    error: Exception,
) -> None:
    assert _sweep({1: error, 2: _snap()}) == (1, [(2, SHA)])
    assert _sweep({}, numbers=error) == (1, [])


def test_a_failed_merge_fails_the_run() -> None:
    assert _sweep({1: _snap()}, merge_error=True) == (1, [])


def test_api_text_cannot_start_a_new_log_line(capsys: pytest.CaptureFixture[str]) -> None:
    hostile = "x\n::error::forged\r\x1b[31m"
    waiting = _snap()
    waiting.check_runs[0] = _run(hostile, "github-actions", None)
    waiting.check_total = len(waiting.check_runs)
    refused = _snap()
    refused.reviews.append({"id": 2, "state": "CHANGES_REQUESTED", "user": {"login": hostile}})
    _sweep({1: waiting, 2: refused, 3: ValueError(hostile)})
    out = capsys.readouterr().out
    assert "\n::error::forged" not in out and "\r" not in out and "\x1b" not in out
    assert am.clean("a\nb\tc") == "a\\x0ab\\x09c"


@pytest.mark.parametrize("verdict", ["refuse", "wait"])
def test_every_reason_printed_is_escaped(
    verdict: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(am, "decide", lambda snap: (verdict, "x\n::error::forged\r", SHA))
    assert _sweep({1: _snap()}) == (0, [])
    out = capsys.readouterr().out
    assert "\n::error::forged" not in out and "\r" not in out
    assert "x\\x0a::error::forged\\x0d" in out


def test_main_needs_a_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    assert am.main(["--repo", "not a repo"]) == 2
    calls: list[Any] = []
    monkeypatch.setattr(am, "sweep", lambda repo: calls.append(repo) or 0)
    assert am.main(["--repo", REPO_NAME]) == 0
    assert calls == [REPO_NAME]


def test_merge_passes_the_head_and_never_admin_or_auto(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []
    monkeypatch.setattr(am.subprocess, "run", lambda cmd, **kw: seen.append(cmd))
    am.merge(REPO_NAME, 7, SHA)
    (cmd,) = seen
    assert cmd[:4] == ["gh", "pr", "merge", "7"]
    assert cmd[cmd.index("--match-head-commit") + 1] == SHA
    assert "--squash" in cmd and "--admin" not in cmd and "--auto" not in cmd
    body = cmd[cmd.index("--body") + 1]
    assert body.rstrip().endswith("Release-note: none\nCloses: none")


# --- the workflow -------------------------------------------------------------------------------

WORKFLOW = REPO / ".github" / "workflows" / "dependabot-automerge.yml"


def _workflow() -> dict[Any, Any]:
    loaded = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def test_the_workflow_runs_only_from_main_s_copy_of_itself() -> None:
    wf = _workflow()
    triggers = wf[True]  # PyYAML reads the bare key `on` as True
    # Neither trigger takes the workflow file, or any input, from a pull request.
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert triggers["workflow_dispatch"] is None
    assert triggers["schedule"] == [{"cron": "11,41 * * * *"}]
    assert wf["permissions"] == {}
    assert wf["concurrency"]["cancel-in-progress"] is False


def test_the_write_token_job_runs_no_action_and_no_pull_request_input() -> None:
    (job,) = _workflow()["jobs"].values()
    assert job["name"] == "Dependabot auto-merge"
    assert job["if"] == (
        "github.repository == 'kphutt/gdmutant' && github.ref == 'refs/heads/main'"
    )
    assert job["permissions"] == {
        "contents": "write",
        "pull-requests": "write",
        "checks": "read",
        "statuses": "read",
    }
    steps = job["steps"]
    assert all("uses" not in step for step in steps)
    for step in steps:
        assert "${{" not in step["run"], step["name"]
    assert steps[-1]["env"] == {"GH_TOKEN": "${{ secrets.GITHUB_TOKEN }}"}
    assert steps[-1]["run"] == "python3 scripts/dependabot_automerge.py"
    assert "GH_TOKEN" not in steps[0].get("env", {})


@pytest.mark.parametrize(
    "counts",
    [
        "Counts: P1 0, P2 0, P3 0.",
        "Counts: P1 0 / P2 0 / P3 0.",
        f"Counts: P1 0 {DOT} P2 0 {DOT} P3 0.",
        "Counts: P1 0, P2 0, P3 0, then prose.",
    ],
)
def test_a_zero_count_ending_a_sentence_still_reads_as_zero(counts: str) -> None:
    body = _without_counts(REVIEW_BODY) + "\n" + counts + "\n"
    assert _decide(_review(_snap(), body=body)) == (am.MERGE, "")
