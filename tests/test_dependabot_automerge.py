"""scripts/dependabot_automerge.py: merge a Dependabot uv patch or minor update only after Litmus
reviewed its exact head, and refuse on any doubt (GM-20)."""

from __future__ import annotations

import copy
import importlib.util
import json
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

LITMUS_BODY = (
    "> [!NOTE]\n> Automated review. An AI wrote this, not a project maintainer.\n\n"
    f"Head {SHA[:7]}.\n\n**Verdict: safe-looking patch bump, 5/5.**\n\n"
    "Counts: P1 0, P2 0, P3 0 (grounded 0, opinion 0).\n"
)


def _dep(**over: Any) -> dict[str, Any]:
    return {
        "dependencyName": "ruff",
        "packageEcosystem": "uv",
        "updateType": "version-update:semver-patch",
        **over,
    }


def _run(name: str, app: str, conclusion: str | None = "success") -> dict[str, Any]:
    status = "completed" if conclusion else "in_progress"
    return {"id": 1, "name": name, "app": {"slug": app}, "status": status, "conclusion": conclusion}


def _snap() -> Any:
    runs = [_run(name, app) for name, app in REQUIRED]
    runs.append(_run(am.OWN_CHECK_NAME, am.ACTIONS_APP, None))
    return am.Snapshot(
        pr={
            "state": "open",
            "draft": False,
            "mergeable_state": "unstable",
            "user": {"login": "dependabot[bot]"},
            "head": {"sha": SHA, "ref": "dependabot/uv/python-abc", "repo": {"full_name": "a/b"}},
            "base": {"ref": "main", "repo": {"full_name": "a/b"}},
        },
        commits=[
            {
                "sha": SHA,
                "author": {"login": "dependabot[bot]"},
                "commit": {"verification": {"verified": True}},
            }
        ],
        files=[{"filename": "uv.lock"}],
        reviews=[
            {
                "id": 9,
                "state": "COMMENTED",
                "user": {"login": "kphutt"},
                "commit_id": SHA,
                "body": LITMUS_BODY,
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
        required=list(REQUIRED),
    )


def _decide(snap: Any = None, deps: Any = None) -> tuple[str, str]:
    verdict, reason, _ = am.decide(snap or _snap(), [_dep()] if deps is None else deps)
    return verdict, reason


def test_a_clean_patch_update_reviewed_at_its_head_merges() -> None:
    assert _decide() == (am.MERGE, "")


def test_a_minor_update_merges_and_a_group_needs_every_entry_allowed() -> None:
    minor = _dep(updateType="version-update:semver-minor")
    assert _decide(deps=[_dep(), minor])[0] == am.MERGE
    major = _dep(dependencyName="gdtoolkit", updateType="version-update:semver-major")
    verdict, reason = _decide(deps=[_dep(), major])
    assert verdict == am.REFUSE and "gdtoolkit" in reason


@pytest.mark.parametrize(
    "deps",
    [
        [],
        None,
        {"updateType": "version-update:semver-patch"},
        ["ruff"],
        [_dep(updateType=None)],
        [_dep(updateType="")],
        [_dep(packageEcosystem="github_actions")],
        [_dep(packageEcosystem="pip")],
        [_dep(), _dep(packageEcosystem="github_actions")],
    ],
)
def test_metadata_that_is_missing_unknown_or_outside_uv_refuses(deps: Any) -> None:
    assert am.check_update(deps) is not None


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


def test_a_second_commit_by_someone_else_refuses() -> None:
    snap = _snap()
    snap.commits.append(
        {
            "sha": "f" * 40,
            "author": {"login": "kphutt"},
            "commit": {"verification": {"verified": True}},
        }
    )
    assert _decide(snap)[0] == am.REFUSE


def test_a_full_page_of_commits_files_or_reviews_refuses_rather_than_guess() -> None:
    for attr, item in (
        ("commits", _snap().commits[0]),
        ("files", {"filename": "uv.lock"}),
        ("reviews", {"state": "COMMENTED", "user": {"login": "x"}, "body": ""}),
    ):
        snap = _snap()
        # A full page that still holds the one good item, so only the page check can refuse it.
        keep = getattr(snap, attr)[:1]
        setattr(snap, attr, keep + [copy.deepcopy(item) for _ in range(am.PAGE - 1)])
        assert _decide(snap)[0] == am.REFUSE, attr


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
        {"body": LITMUS_BODY.replace("Automated review", "Review")},
        {"body": LITMUS_BODY.replace(f"Head {SHA[:7]}", "Head fffffff")},
        {"body": LITMUS_BODY.replace(f"Head {SHA[:7]}.", "Head is the latest.")},
        {"body": LITMUS_BODY + f"\nHead {SHA[:8]}.\n"},
        {"body": LITMUS_BODY.replace(f"Head {SHA[:7]}.", f"Old head was {SHA[:7]}.")},
        {"body": None},
    ],
)
def test_a_review_that_does_not_name_this_head_from_litmus_does_not_count(
    over: dict[str, Any],
) -> None:
    verdict, reason = _decide(_review(_snap(), **over))
    assert verdict == am.REFUSE and "no Litmus review" in reason


def test_the_full_head_sha_in_the_body_counts() -> None:
    body = LITMUS_BODY.replace(f"Head {SHA[:7]}.", f"Head {SHA}.")
    assert _decide(_review(_snap(), body=body))[0] == am.MERGE


@pytest.mark.parametrize(
    ("body", "words"),
    [
        (LITMUS_BODY.replace("5/5", "4/5"), "scores 4/5"),
        (LITMUS_BODY.replace("5/5", "4.5/5"), "scores 4.5/5"),
        (LITMUS_BODY.replace("5/5", "five out of five"), "no score"),
        (LITMUS_BODY + "\nAn earlier round was 3/5.\n", "scores 3/5"),
        (LITMUS_BODY.replace("P3 0", "P3 1"), "lists findings"),
        (LITMUS_BODY.replace("P1 0", "P1 2"), "lists findings"),
    ],
)
def test_a_litmus_review_below_5_of_5_or_with_findings_refuses(body: str, words: str) -> None:
    verdict, reason = _decide(_review(_snap(), body=body))
    assert verdict == am.REFUSE and words in reason


def test_every_litmus_review_on_the_head_has_to_pass_not_just_the_newest() -> None:
    snap = _snap()
    older = dict(snap.reviews[0], id=3, body=LITMUS_BODY.replace("5/5", "3/5"))
    snap.reviews.insert(0, older)
    assert _decide(snap)[0] == am.REFUSE


def test_a_low_score_on_an_older_head_does_not_block_the_new_one() -> None:
    snap = _snap()
    old = dict(snap.reviews[0], id=3, commit_id="f" * 40, body=LITMUS_BODY.replace("5/5", "2/5"))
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


def test_any_other_failing_or_running_check_blocks_but_skipped_and_own_runs_do_not() -> None:
    snap = _snap()
    snap.check_runs += [
        _run("Mutation sweep", "github-actions", "skipped"),
        _run(am.OWN_CHECK_NAME, am.ACTIONS_APP, "cancelled"),
    ]
    snap.check_total = len(snap.check_runs)
    assert _decide(snap)[0] == am.MERGE
    snap.check_runs.append(_run("License compliance", "github-actions", "failure"))
    snap.check_total += 1
    assert _decide(snap)[0] == am.REFUSE
    snap.check_runs[-1] = _run("License compliance", "github-actions", None)
    assert _decide(snap)[0] == am.WAIT


def test_a_check_named_like_this_job_from_another_app_still_counts() -> None:
    snap = _snap()
    snap.check_runs.append(_run(am.OWN_CHECK_NAME, "someone-else", "failure"))
    snap.check_total += 1
    assert _decide(snap)[0] == am.REFUSE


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
    assert am.OWN_CHECK_NAME not in names


# --- the loop -----------------------------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        assert self.now < 10**6, "the loop never gave up"


def _loop(looks: list[Any], deps: Any = None, merge_error: bool = False) -> tuple[int, list[Any]]:
    merged: list[Any] = []
    clock = _Clock()
    queue = list(looks)

    def look(repo: str, number: int) -> Any:
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return item

    def do_merge(repo: str, number: int, sha: str) -> None:
        if merge_error:
            raise subprocess.CalledProcessError(1, ["gh"])
        merged.append((repo, number, sha))

    code = am.run(
        REPO_NAME,
        7,
        [_dep()] if deps is None else deps,
        wait_minutes=10,
        look=look,
        do_merge=do_merge,
        sleep=clock.sleep,
        clock=clock,
        poll_seconds=60,
    )
    return code, merged


def test_the_loop_waits_for_checks_then_merges_the_exact_head() -> None:
    waiting = _snap()
    waiting.check_runs[0] = _run(*REQUIRED[0], None)
    code, merged = _loop([waiting, waiting, _snap()])
    assert code == 0 and merged == [(REPO_NAME, 7, SHA)]


def test_the_loop_refuses_without_merging_and_exits_0() -> None:
    code, merged = _loop([_snap()], deps=[_dep(updateType="version-update:semver-major")])
    assert (code, merged) == (0, [])


def test_the_loop_gives_up_with_an_error_when_checks_never_finish() -> None:
    waiting = _snap()
    waiting.check_runs[0] = _run(*REQUIRED[0], None)
    assert _loop([waiting]) == (1, [])


@pytest.mark.parametrize(
    "error",
    [subprocess.CalledProcessError(1, ["gh"]), ValueError("bad json"), KeyError("head")],
)
def test_an_unreadable_answer_fails_the_run_without_merging(error: Exception) -> None:
    assert _loop([error]) == (1, [])


def test_a_failed_merge_fails_the_run() -> None:
    assert _loop([_snap()], merge_error=True) == (1, [])


def test_main_needs_a_repo_and_json_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UPDATED_DEPENDENCIES", json.dumps([_dep()]))
    assert am.main(["7", "--repo", "not a repo"]) == 2
    monkeypatch.setenv("UPDATED_DEPENDENCIES", "")
    assert am.main(["7", "--repo", REPO_NAME]) == 2
    calls: list[Any] = []
    monkeypatch.setenv("UPDATED_DEPENDENCIES", json.dumps([_dep()]))
    monkeypatch.setattr(am, "run", lambda *args: calls.append(args) or 0)
    assert am.main(["7", "--repo", REPO_NAME, "--wait-minutes", "3"]) == 0
    assert calls == [(REPO_NAME, 7, [_dep()], 3.0)]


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


def test_the_workflow_runs_on_reviews_only_and_never_on_pull_request_target() -> None:
    wf = _workflow()
    triggers = wf[True]  # PyYAML reads the bare key `on` as True
    assert set(triggers) == {"pull_request_review"}
    assert wf["permissions"] == {}


def test_the_workflow_job_is_dependabot_scoped_and_runs_main_s_code() -> None:
    (job,) = _workflow()["jobs"].values()
    assert job["name"] == am.OWN_CHECK_NAME
    assert "dependabot[bot]" in job["if"] and "github.repository" in job["if"]
    assert set(job["permissions"]) == {"contents", "pull-requests", "checks", "statuses"}
    steps = job["steps"]
    assert steps[0]["uses"].startswith("dependabot/fetch-metadata@")
    checkout = next(s for s in steps if str(s.get("uses", "")).startswith("actions/checkout@"))
    assert checkout["with"]["ref"] == "${{ github.event.pull_request.base.sha }}"
    assert checkout["with"]["persist-credentials"] is False
    for step in steps:
        if "uses" in step:
            ref = step["uses"].split("@", 1)[1]
            assert len(ref) == 40 and all(c in "0123456789abcdef" for c in ref), step["uses"]
    run = steps[-1]["run"]
    assert "dependabot_automerge.py" in run and "${{" not in run
    assert "--admin" not in run and "--auto" not in run
