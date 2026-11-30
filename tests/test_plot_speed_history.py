"""The speed report's charts and figures cannot drift from their data.

`scripts/plot_speed_history.py` draws `docs/images/speed-*.svg` from `docs/data/speed-*.csv` and
computes each leg's before and now figures, which `docs/speed.md` quotes. These tests redraw every
chart and compare it with the committed file, and check that the doc quotes the figures the data
gives. No process is started: the script is loaded by path and called in-process.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
_SCRIPT = REPO / "scripts" / "plot_speed_history.py"
_spec = importlib.util.spec_from_file_location("plot_speed_history", _SCRIPT)
assert _spec and _spec.loader
plot = importlib.util.module_from_spec(_spec)
sys.modules["plot_speed_history"] = plot
_spec.loader.exec_module(plot)

DOC = REPO / "docs" / "speed.md"


def test_every_committed_chart_matches_its_data() -> None:
    charts = plot.render_all()
    assert len(charts) == len(plot.CHARTS) == 5
    for path, text in charts.items():
        assert path.exists(), f"{path.name} is missing: run scripts/plot_speed_history.py"
        assert path.read_text(encoding="utf-8") == text, (
            f"{path.name} does not match its CSV: run scripts/plot_speed_history.py"
        )


def test_every_chart_is_linked_from_the_report() -> None:
    doc = DOC.read_text(encoding="utf-8")
    for chart in plot.CHARTS:
        assert f"images/speed-{chart.name}.svg" in doc
        assert f"data/speed-{chart.name}.csv" in doc


def _seconds(value: float) -> str:
    return f"{value:g} s"


@pytest.mark.parametrize(
    "leg", ["suite-linux", "suite-windows", "selftest-gdunit4", "selftest-gut"]
)
def test_the_report_quotes_the_figures_the_data_gives(leg: str) -> None:
    before, n_before, now, n_now = plot.summary()[leg]
    # The rule asks for five runs before; fewer would mean the window or the data shrank.
    assert n_before == 5
    assert n_now >= 1
    row = next(
        line for line in DOC.read_text(encoding="utf-8").splitlines() if f"<!-- {leg} -->" in line
    )
    assert _seconds(before) in row, f"{leg}: the report's before figure is not {before:g} s"
    assert _seconds(now) in row, f"{leg}: the report's now figure is not {now:g} s"
    assert f"n={n_now}" in row


def test_check_fails_on_a_missing_chart_and_passes_once_drawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(plot, "REPO", tmp_path)
    monkeypatch.setattr(plot, "IMAGES", tmp_path / "images")
    assert plot.main(["--check"]) == 1
    assert "out of date" in capsys.readouterr().out
    assert plot.main([]) == 0
    assert plot.main(["--check"]) == 0
    (tmp_path / "images" / "speed-sweep.svg").write_text("<svg/>\n", encoding="utf-8")
    assert plot.main(["--check"]) == 1
