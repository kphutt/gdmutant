"""The speed report's charts and figures cannot drift from their data.

`scripts/plot_speed_history.py` draws `docs/images/speed-*.svg` from `docs/data/speed-*.csv` and
computes the figures `docs/speed.md` quotes. These tests redraw every chart and compare it with the
committed file, and check that the report quotes the figures the data gives, including the sweep
figures no chart draws (waits for runners, mutant counts). No process is started: the script is
loaded by path and called in-process.

`scripts/` is deliberately left out of the sdist, so the whole module skips when it runs from an
unpacked source distribution.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "plot_speed_history.py"
DOC = REPO / "docs" / "speed.md"

pytestmark = pytest.mark.skipif(
    not SCRIPT.is_file(), reason="scripts/ is not in the sdist, so there is nothing to load"
)


@pytest.fixture(scope="module")
def plot() -> ModuleType:
    spec = importlib.util.spec_from_file_location("plot_speed_history", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["plot_speed_history"] = module  # dataclasses look their module up
    spec.loader.exec_module(module)
    return module


def _doc() -> str:
    return DOC.read_text(encoding="utf-8")


def test_every_committed_chart_matches_its_data(plot: ModuleType) -> None:
    charts = plot.render_all()
    assert len(charts) == len(plot.CHARTS) == 5
    for path, text in charts.items():
        assert path.exists(), f"{path.name} is missing: run scripts/plot_speed_history.py"
        assert path.read_text(encoding="utf-8") == text, (
            f"{path.name} does not match its CSV: run scripts/plot_speed_history.py"
        )


def test_every_chart_is_linked_from_the_report(plot: ModuleType) -> None:
    doc = _doc()
    for chart in plot.CHARTS:
        assert f"images/speed-{chart.name}.svg" in doc
        assert f"data/speed-{chart.name}.csv" in doc


def _row(leg: str) -> list[str]:
    """The cells of the report's table row tagged `<!-- leg -->`."""
    line = next(line for line in _doc().splitlines() if f"<!-- {leg} -->" in line)
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


@pytest.mark.parametrize(
    "leg", ["suite-linux", "suite-windows", "selftest-gdunit4", "selftest-gut"]
)
def test_the_report_quotes_the_figures_the_data_gives(plot: ModuleType, leg: str) -> None:
    before, n_before, now, n_now = plot.summary()[leg]
    # The rule asks for five runs before; fewer would mean the window or the data shrank.
    assert n_before == 5
    assert n_now >= 1
    cells = _row(leg)
    assert cells[1] == f"{before:g} s", f"{leg}: the report's before cell should be {before:g} s"
    assert cells[2] == f"{now:g} s (n={n_now})", f"{leg}: the report's now cell is out of date"


def test_the_report_quotes_the_sweep_figures_the_data_gives(plot: ModuleType) -> None:
    facts = plot.sweep_facts()
    # Each list must be non-empty, or the check below would pass while checking nothing.
    assert all(facts.values()), {name: v for name, v in facts.items() if not v}
    doc = _doc()
    for name, figures in facts.items():
        for figure in figures:
            assert figure in doc, f"the report does not quote the sweep's {name} figure {figure}"
    sweep_row = _row("sweep")
    assert facts["sharded finished median"][0] in sweep_row[3]
    assert facts["sharded current design median"][0] in sweep_row[3]


def test_check_fails_on_a_missing_chart_and_passes_once_drawn(
    plot: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(plot, "REPO", tmp_path)
    monkeypatch.setattr(plot, "IMAGES", tmp_path / "images")
    assert plot.main(["--check"]) == 1
    assert "out of date" in capsys.readouterr().out
    assert plot.main([]) == 0
    assert plot.main(["--check"]) == 0
    (tmp_path / "images" / "speed-sweep.svg").write_text("<svg/>\n", encoding="utf-8")
    assert plot.main(["--check"]) == 1


def test_month_names_do_not_follow_the_locale(plot: ModuleType) -> None:
    from datetime import UTC, datetime

    assert plot._day(datetime(2026, 11, 3, tzinfo=UTC)) == "3 Nov"
