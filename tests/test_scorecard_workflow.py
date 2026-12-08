"""scorecard.yml stays a private, manual, read-only measurement (GM-34).

The workflow measures the repository's OpenSSF Scorecard score and keeps the JSON as a run
artifact. Publishing the score is a separate decision (GM-104), so the file must stay unable to
publish: it runs only on manual dispatch, sets ``publish_results: false``, holds no write scope
(``id-token`` and ``security-events`` included, since each exists only to publish or upload), reads
no secret, and pins every action by a full commit ID.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "scorecard.yml"
TEXT = WORKFLOW.read_text(encoding="utf-8")
DOC: dict[Any, Any] = yaml.safe_load(TEXT)

#: PyYAML reads the bare key `on` as the boolean True.
TRIGGERS = DOC.get("on", DOC.get(True))

FULL_COMMIT_ID = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")


def _steps() -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = [s for job in DOC["jobs"].values() for s in job["steps"]]
    return steps


def _permission_maps() -> list[dict[str, str]]:
    maps = [DOC["permissions"]]
    maps += [job["permissions"] for job in DOC["jobs"].values() if "permissions" in job]
    return maps


def test_it_runs_only_on_manual_dispatch() -> None:
    assert set(TRIGGERS) == {"workflow_dispatch"}


def test_it_never_publishes_the_result() -> None:
    (scorecard,) = [
        s for s in _steps() if str(s.get("uses", "")).startswith("ossf/scorecard-action@")
    ]
    assert scorecard["with"]["publish_results"] is False
    assert "publish_results: true" not in TEXT


def test_no_permission_is_a_write_scope() -> None:
    for granted in _permission_maps():
        assert granted["contents"] == "read"
        assert set(granted.values()) == {"read"}, granted
    assert "write-all" not in TEXT and "read-all" not in TEXT


def test_it_holds_neither_publish_nor_upload_scope() -> None:
    for granted in _permission_maps():
        assert "id-token" not in granted
        assert "security-events" not in granted


def _strings(node: Any) -> list[str]:
    if isinstance(node, dict):
        return [s for k, v in node.items() for s in _strings(k) + _strings(v)]
    if isinstance(node, list):
        return [s for v in node for s in _strings(v)]
    return [str(node)]


def test_it_reads_no_secret_and_uploads_no_sarif() -> None:
    # Read the parsed document, not the file text: YAML escapes and quoting styles decode here.
    assert not any(re.search(r"\bsecrets\b", s, re.IGNORECASE) for s in _strings(DOC))
    assert not any("upload-sarif" in s for s in _strings(DOC))


def test_every_action_is_pinned_by_a_full_commit_id() -> None:
    uses = [s["uses"] for s in _steps() if "uses" in s]
    assert uses
    for ref in uses:
        assert FULL_COMMIT_ID.match(ref), f"{ref} is not pinned by a 40-character commit ID"


def test_the_result_is_uploaded_as_an_artifact() -> None:
    (upload,) = [
        s for s in _steps() if str(s.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert upload["with"]["path"] == "results.json"
    assert upload["with"]["if-no-files-found"] == "error"
