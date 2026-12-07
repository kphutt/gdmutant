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
import re
import sys
from datetime import datetime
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


#: Where the report quotes each sweep figure: a pattern for its own sentence, whose groups must
#: equal the figures `sweep_facts` gives, in order. A plain `figure in doc` check let a stale
#: `2.1` pass because `22.1` is on the page too, so each figure is read from its sentence instead.
_N = r"(\d[\d,]*(?:\.\d+)?)"
SWEEP_SENTENCES = {
    "one-runner finished": rf"2 finished, testing all 8,919 mutants: {_N} and {_N} minutes",
    "one-runner stopped": (
        rf"one was cancelled at {_N} minutes after 8,757 mutants, and two within about 2 "
        rf"minutes \({_N} and {_N}\)"
    ),
    "sharded finished": (
        rf"seven sharded runs finished on its branch: {_N}, {_N}, {_N}, {_N}, {_N}, {_N} and {_N} "
        r"minutes, from the first job starting to the last job ending"
    ),
    "sharded finished median": r"to the last job ending \(median " + _N + r"\)",
    "sharded current design": rf"The last five, {_N}, {_N}, {_N}, {_N} and {_N} minutes \(median",
    "sharded current design median": rf"The last five, [^()]* minutes \(median {_N}\)",
    "sharded failed": rf"Three other runs failed, at {_N}, {_N} and {_N} minutes",
    "sharded waits over 5 min": (
        rf"it was over 5 minutes for three runs: {_N}, {_N} and {_N} minutes"
    ),
    "main sharded finished": (
        rf"its five finished runs took {_N}, {_N}, {_N}, {_N} and {_N} minutes as three changes"
    ),
    "main sharded failed": rf"Two failed, at {_N} and {_N} minutes \(runs",
    "main sharded failed ids": rf"Two failed, at [^(]*\(runs {_N} and {_N}\)",
    "main sharded waits over 5 min": rf"Two `main` runs waited {_N} and {_N} minutes \(runs",
    "main sharded wait ids": rf"Two `main` runs waited [^(]*\(runs {_N} and {_N}\)",
    "main sharded other finished ids": (
        rf"minutes \(run {_N}, after #427\) and [\d.]+ minutes \(run {_N}, a scheduled run\)"
    ),
    "main change table": (
        rf"pull/423\) \| {_N} \| {_N} min \|.*?pull/427\) \| {_N} \| {_N} min \|"
        rf".*?pull/432\) \| {_N} \| {_N} min \|"
    ),
    "main time limit hits": (
        rf"show how far they got: ({_N} of {_N}), ({_N} of {_N}), and ({_N} of {_N}) mutants"
    ),
}


def _quoted(sentence: str, text: str) -> list[str]:
    match = re.search(sentence, text)
    assert match, f"the report no longer has the sentence {sentence!r}"
    groups = [g for g in match.groups() if g]
    # A "N of M" figure is captured whole and in parts; keep the whole one.
    return [g for g in groups if " of " in g] or groups


def test_the_report_quotes_the_sweep_figures_the_data_gives(plot: ModuleType) -> None:
    facts = plot.sweep_facts()
    # Each list must be non-empty, or the check below would pass while checking nothing.
    assert all(facts.values()), {name: v for name, v in facts.items() if not v}
    assert set(facts) == set(SWEEP_SENTENCES)
    text = " ".join(_doc().split())  # one line, so a sentence that wraps still matches
    for name, sentence in SWEEP_SENTENCES.items():
        assert _quoted(sentence, text) == facts[name], f"the report's {name} figures are stale"
    cell = _row("sweep")[3]
    assert re.fullmatch(
        rf"{_N} min, median of the 7 finished sharded runs; {_N} min, median of the 5 runs of "
        r"the current design",
        cell,
    ), cell
    assert re.findall(_N, cell)[0] == facts["sharded finished median"][0]
    assert re.findall(_N, cell)[2] == facts["sharded current design median"][0]


def test_a_figure_inside_a_longer_number_does_not_pass(plot: ModuleType) -> None:
    # The stale-figure case review found: `2.1` changed to `9.9` while `22.1` stays on the page.
    text = " ".join(_doc().split()).replace("(2.1 and 0.5)", "(9.9 and 0.5)")
    assert "22.1" in text
    sentence = SWEEP_SENTENCES["one-runner stopped"]
    assert _quoted(sentence, text) != plot.sweep_facts()["one-runner stopped"]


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


def test_the_report_quotes_the_sweeps_before_and_now_figures(plot: ModuleType) -> None:
    """The sweep follows the same rule as the other legs, within its own kinds of run: the
    finished one-runner sweeps are its "before" and the sharded runs on `main` after #452 its
    "now", never a mix (GM-83)."""
    before, n_before, now, n_now = plot.summary()["sweep"]
    assert n_before == 2  # the two one-runner sweeps that tested every mutant
    assert n_now == 5
    cells = _row("sweep")
    facts = plot.sweep_facts()
    assert cells[1].startswith(" and ".join(facts["one-runner finished"]) + " min, ")
    fives = [f"{float(r['seconds']) / 60:.1f}" for r in _now_rows(plot)]
    assert cells[2] == (
        f"{now / 60:.1f} min, median of the 5 sharded runs on `main` since #452 "
        f"({', '.join(fives)})"
    )


def _now_rows(plot: ModuleType) -> list[dict[str, str]]:
    """The first five finished sharded runs on `main` after #452, read from the CSV."""
    merged = next(m["merged_utc"] for m in plot.read_markers() if m["pr"] == "452")
    rows = [
        r
        for r in plot.read_rows("sweep")
        if r["source"] == "main-sharded"
        and r["run_conclusion"] == "success"
        and r["date_utc"] > merged
    ]
    return rows[:5]


def test_the_sweeps_history_figures_stop_where_the_data_stopped_before_gm_83(
    plot: ModuleType,
) -> None:
    """Runs added after 2026-11-30 13:00 UTC must not change the report's story of the runs on
    `main` up to then (`sweep_facts` reads only up to `HISTORY_END`)."""
    late = [
        r
        for r in plot.read_rows("sweep")
        if r["source"] == "main-sharded" and r["date_utc"] > plot.HISTORY_END
    ]
    assert late, "the CSV should hold sharded runs on main after the old end"
    assert len(plot.sweep_facts()["main sharded finished"]) == 5
    assert plot.WINDOW[1] > max(plot._when(r["date_utc"]) for r in late)


def test_every_marker_is_drawn_in_the_panel_that_covers_its_time(plot: ModuleType) -> None:
    """A marker inside the zoomed panel's hours is drawn there; every other one is drawn in the
    whole-window panel, including the ones after the zoomed hours (#452, #503, #527)."""
    charts = {path.name: text for path, text in plot.render_all().items()}
    for marker in plot.read_markers():
        for name in marker["charts"].split():
            title = f"<title>#{marker['pr']}: {marker['what']}</title>"
            assert charts[f"speed-{name}.svg"].count(title) == 1, (name, marker["pr"])


def test_the_plot_window_ends_where_the_fetch_window_does(plot: ModuleType) -> None:
    """The two files each write the window's end, in their own format; they must not drift."""
    path = REPO / "scripts" / "fetch_speed_history.py"
    spec = importlib.util.spec_from_file_location("fetch_speed_history", path)
    assert spec and spec.loader
    fetch = importlib.util.module_from_spec(spec)
    sys.modules["fetch_speed_history"] = fetch
    spec.loader.exec_module(fetch)
    assert plot.WINDOW[1] == datetime.fromisoformat(fetch.UNTIL)


def test_the_report_counts_the_finished_sweeps_on_main_since_452(plot: ModuleType) -> None:
    """The count the report states (heading and bullet) is the one the CSV gives."""
    merged = next(m["merged_utc"] for m in plot.read_markers() if m["pr"] == "452")
    count = sum(
        1
        for r in plot.read_rows("sweep")
        if r["source"] == "main-sharded"
        and r["run_conclusion"] == "success"
        and r["date_utc"] > merged
    )
    text = " ".join(_doc().split())
    bullet = re.search(r"Since #452, (\d+) sweeps on `main` have finished in the data", text)
    assert bullet, "the report no longer states the count of finished sweeps since #452"
    assert int(bullet.group(1)) == count
    heading = re.search(r"time budget now rests on (\d+) runs of the current design", text)
    assert heading, "the report no longer states the run count its time budget rests on"
    assert int(heading.group(1)) == count + 3  # plus the 3 branch runs with no saved costs
    intro = re.search(r"Of the (\d+) sweeps on `main` that have finished since \[#452\]", text)
    assert intro, "the intro no longer says how many finished sweeps it draws from"
    assert int(intro.group(1)) == count
