"""`real-project.yml` runs third-party code, so its trigger, permissions and pins are held here,
and `scripts/real_project_summary.py`, which writes its figures, is tested on a made-up report."""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path
from types import ModuleType

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "real_project_summary.py"
_WORKFLOW = (REPO / ".github/workflows/real-project.yml").read_text(encoding="utf-8")
_JOB = yaml.safe_load(_WORKFLOW)
_RUN = _JOB["jobs"]["run"]
_NAMED = {s["name"]: s for s in _RUN["steps"] if "name" in s}


@pytest.fixture(scope="module")
def rps() -> ModuleType:
    if not SCRIPT.is_file():
        pytest.skip("scripts/ is not in the sdist, so there is nothing to load")
    spec = importlib.util.spec_from_file_location("real_project_summary", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_job_only_reads_runs_on_demand_and_pins_what_it_runs() -> None:
    # PyYAML reads the bare `on:` key as True.
    assert _JOB[True] == {"workflow_dispatch": None}
    assert _JOB["permissions"] == {"contents": "read"}
    assert "permissions" not in _RUN
    assert "secrets." not in _WORKFLOW
    assert 0 < _RUN["timeout-minutes"] <= 120
    uses = {s["uses"].split("@")[0]: s for s in _RUN["steps"] if "uses" in s}
    for name, step in uses.items():
        assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", step["uses"]), name
    assert uses["actions/checkout"]["with"] == {"path": "gdmutant", "persist-credentials": False}
    assert uses["actions/upload-artifact"]["with"]["path"] == "report.json"
    assert uses["actions/upload-artifact"]["with"]["if-no-files-found"] == "error"
    # The project is pinned by full commit, and the clone fails unless HEAD is that commit.
    assert _RUN["env"]["PROJECT_SHA"] == "fe589153fa780a3f88989578ceb5f539afffb7c2"
    clone = _NAMED["Clone the pinned project"]["run"].splitlines()
    assert clone[-1] == 'test "$(git -C project rev-parse HEAD)" = "$PROJECT_SHA"'
    assert "--json report.json" in _NAMED["Run gdmutant"]["run"]


def _report(*statuses: str) -> dict[str, object]:
    return {"files": {"a.gd": {"mutants": [{"status": status} for status in statuses]}}}


def test_the_summary_counts_every_mutant_and_scores_like_gdmutant(rps: ModuleType) -> None:
    report = _report("Killed", "Timeout", "Survived", "NoCoverage", "Ignored", "CompileError")
    # Caught is killed plus timeout; scored adds survived and no coverage, as the score does.
    assert rps.summary(report, 75, ["x/bad.gd"]).splitlines()[2:] == [
        "| 6 | 50.0% (2 of 4 scored) | 75 s | 1 |",
        "- `x/bad.gd`",
    ]
    assert "| n/a (0 of 0 scored) |" in rps.summary(_report("Ignored"), 1, [])
    with pytest.raises(ValueError, match="no mutants"):
        rps.summary(_report(), 1, [])


def test_main_names_the_files_gdmutant_skips_for_not_parsing(
    rps: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "src" / "addons").mkdir(parents=True)
    (tmp_path / "src" / "good.gd").write_text("func f():\n\treturn 1\n", encoding="utf-8")
    (tmp_path / "src" / "bad.gd").write_text("func (:\n", encoding="utf-8")
    (tmp_path / "src" / "addons" / "skipped.gd").write_text("func (:\n", encoding="utf-8")
    report = tmp_path / "report.json"
    report.write_text(json.dumps(_report("Killed")), encoding="utf-8")
    assert rps.main([str(report), "9", str(tmp_path / "src")]) == 0
    assert capsys.readouterr().out.splitlines()[2:] == [
        "| 1 | 100.0% (1 of 1 scored) | 9 s | 1 |",
        f"- `{(tmp_path / 'src' / 'bad.gd').as_posix()}`",
    ]
