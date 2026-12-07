"""Draw the speed report's charts, `docs/images/speed-*.svg`, from the CSVs in `docs/data/`.

Each chart shows one CI leg's time against the date, its budget as a dashed line, and the pull
requests that changed it as labelled vertical lines. The left panel is the whole window. The right
panel zooms in on 29 Nov 16:00 to 30 Nov 13:00 UTC, the 21 hours in which most of the fixes landed.

The SVG is written by hand, with no plotting library, so the output depends only on the CSVs and
this file. `tests/test_plot_speed_history.py` redraws every chart and compares it with the
committed file, so a chart cannot drift from its data.

    uv run python scripts/plot_speed_history.py            # rewrite the SVGs
    uv run python scripts/plot_speed_history.py --check    # exit 1 if any SVG is out of date
    uv run python scripts/plot_speed_history.py --summary  # print the figures the report quotes

"Before" and "now" follow one rule for every main-branch leg: the median of the last 5 successful
main runs before the pull request that fixed the leg, and the median of the successful main runs
after the last one (up to 5). The sweep follows it within its own kinds of run: its "before" is
the one-runner sweeps on a branch that finished, as the report's Before cell says, and its "now"
is the sharded runs on `main` after #452. `docs/speed.md` quotes those figures, and the sweep
figures from `sweep_facts`. `scripts/fetch_speed_history.py` re-collects the CSVs.
"""

from __future__ import annotations

import argparse
import csv
import statistics
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from xml.sax.saxutils import escape

REPO = Path(__file__).resolve().parent.parent
DATA = REPO / "docs" / "data"
IMAGES = REPO / "docs" / "images"

# Colours. Every chart sits on its own light box, so it reads the same on GitHub's light and dark
# themes. Blue and orange are a pair that stays apart under the common kinds of colour blindness.
SURFACE = "#fcfcfb"
BORDER = "#d6d5cf"
INK = "#0b0b0b"
INK_2 = "#52514e"
MUTED = "#898781"
GRID = "#e1e0d9"
BLUE = "#2a78d6"
ORANGE = "#eb6834"

WIDTH, HEIGHT = 820, 390
TOP, BOTTOM = 104, 304
LEFT_X = (64, 478)
RIGHT_X = (522, 800)
# The window ends where `fetch_speed_history.UNTIL` does.
WINDOW = (datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 12, 7, 11, 30, tzinfo=UTC))
# Where the data ended before GM-83 added the runs since. The report's sweep history (its runs on
# `main` up to the 20 min budget, in `sweep_facts`) is the story up to here and does not move.
HISTORY_END = "2026-11-30T13:00:00Z"
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
# The sharded runs from this one on keep the known timeouts in shards of their own: the design the
# pull request now proposes. Earlier runs tried other designs.
CURRENT_SHARD_DESIGN = "2026-11-30T03:18:00Z"
ZOOM = (datetime(2026, 11, 29, 16, tzinfo=UTC), datetime(2026, 11, 30, 13, tzinfo=UTC))


@dataclass(frozen=True)
class Chart:
    """One leg's chart: which CSV feeds it and how it is labelled."""

    name: str
    title: str
    subtitle: str
    budget: float
    unit: str  # "s" or "min": the y axis unit; the CSVs always hold seconds
    fixing_prs: tuple[int, ...] = ()  # the PRs that fixed the leg, for the before/now rule
    # The sweep's runs come in kinds (`source`) that must not be mixed: its "before" is the finished
    # one-runner sweeps, and its "now" is the sharded runs on `main`. "" means every run.
    before_source: str = ""
    now_source: str = ""
    # Direct labels in the zoomed panel: (run id, text, dx, dy, anchor) from that run's point.
    notes: tuple[tuple[str, str, int, int, str], ...] = ()


CHARTS = (
    Chart(
        "suite-linux",
        "Test suite, Linux CI",
        "Tests + coverage step, ubuntu-24.04, pushes and schedules on main",
        60,
        "s",
        (410, 420),
    ),
    Chart(
        "suite-windows",
        "Test suite, Windows CI",
        "Tests + coverage step, windows-2025, pushes and schedules on main",
        100,
        "s",
        (410, 420),
    ),
    Chart(
        "selftest-gdunit4",
        "Live self-test with real Godot, GdUnit4",
        "Live self-test (real Godot) step, ubuntu-24.04, pushes and schedules on main",
        120,
        "s",
        (422,),
    ),
    Chart(
        "selftest-gut",
        "Live self-test with real Godot, GUT",
        "Live self-test (real Godot + GUT) step, ubuntu-24.04, pushes and schedules on main",
        120,
        "s",
        (422,),
    ),
    Chart(
        "sweep",
        "Full mutation sweep of gdmutant's own code",
        "mutmut step on one runner, or start to score across shards; ubuntu-24.04",
        20 * 60,
        "min",
        (423, 427, 432, 452),
        before_source="branch-one-runner",
        now_source="main-sharded",
        notes=(
            ("46318750461", "one runner", -8, 4, "end"),
            ("46342472675", "sharded", 0, -10, "middle"),
        ),
    ),
)


def _when(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def read_rows(name: str) -> list[dict[str, str]]:
    """One leg's runs, oldest first."""
    with (DATA / f"speed-{name}.csv").open(encoding="utf-8", newline="") as handle:
        return sorted(csv.DictReader(handle), key=lambda row: row["date_utc"])


def read_markers() -> list[dict[str, str]]:
    with (DATA / "speed-markers.csv").open(encoding="utf-8", newline="") as handle:
        return sorted(csv.DictReader(handle), key=lambda row: row["merged_utc"])


def _nice_top(value: float) -> tuple[float, float]:
    """A round axis top at or above `value`, and its tick step (at most 6 ticks)."""
    magnitude = 1.0
    while magnitude * 10 <= value:
        magnitude *= 10
    for step in (magnitude / 10 * m for m in (1, 2, 5, 10, 20, 50)):
        top = step * -(-value // step)
        if top / step <= 6:
            return top, step
    return value, value  # pragma: no cover - the loop always finds a step


def _f(value: float) -> str:
    return f"{value:.1f}"


def _style(row: dict[str, str], chart: Chart) -> tuple[str, str]:
    """(series, shape) for one run. Shape is "full", "hollow" or "cross"."""
    if chart.name != "sweep":
        return "main", "full" if row["run_conclusion"] == "success" else "hollow"
    series = "main" if row["source"].startswith("main") else "branch"
    if row["source"] != "main":
        # A sharded run (on main or a branch): its merge job checks that every mutant got exactly
        # one verdict, and a one-runner sweep fails its job when it does not reach N/N, so a
        # success is whole.
        return series, "full" if row["run_conclusion"] == "success" else "hollow"
    if not row["mutants_tested"]:
        return series, "cross"
    whole = row["mutants_tested"] == row["mutants_total"]
    return series, "full" if whole and row["run_conclusion"] == "success" else "hollow"


def _point(x: float, y: float, colour: str, shape: str, label: str) -> str:
    title = f"<title>{escape(label)}</title>"
    if shape == "cross":
        d = 3.5
        return (
            f'<path d="M{_f(x - d)} {_f(y - d)}L{_f(x + d)} {_f(y + d)}M{_f(x - d)} {_f(y + d)}'
            f'L{_f(x + d)} {_f(y - d)}" stroke="{colour}" stroke-width="2">{title}</path>'
        )
    fill = colour if shape == "full" else SURFACE
    return (
        f'<circle cx="{_f(x)}" cy="{_f(y)}" r="4" fill="{fill}" stroke="{colour}" '
        f'stroke-width="1.5">{title}</circle>'
    )


def _day(moment: datetime) -> str:
    """`30 Nov`, the same on every machine (`%b` follows the locale)."""
    return f"{moment.day} {MONTHS[moment.month - 1]}"


def _x_ticks(panel: str) -> list[tuple[datetime, str]]:
    if panel == "left":
        days = [datetime(2026, m, d, tzinfo=UTC) for m, d in ((10, 1), (10, 15), (11, 1), (11, 15))]
        days.append(datetime(2026, 12, 7, tzinfo=UTC))
        return [(day, _day(day)) for day in days]
    ticks = []
    moment = ZOOM[0]
    while moment <= ZOOM[1]:
        text = moment.strftime("%H:%M")
        if moment.hour == 0:
            text = f"{_day(moment)} {text}"
        ticks.append((moment, text))
        moment += timedelta(hours=4)
    return ticks


def render(chart: Chart, rows: list[dict[str, str]], markers: list[dict[str, str]]) -> str:
    """The chart as SVG text. Pure: the same rows always give the same bytes."""
    scale = 60.0 if chart.unit == "min" else 1.0
    values = [float(row["seconds"]) / scale for row in rows]
    budget = chart.budget / scale
    y_top, y_step = _nice_top(max([*values, budget]))

    def y_of(value: float) -> float:
        return BOTTOM - (BOTTOM - TOP) * value / y_top

    panels = {"left": (LEFT_X, WINDOW), "right": (RIGHT_X, ZOOM)}

    def x_of(panel: str, when: datetime) -> float:
        (x0, x1), (t0, t1) = panels[panel]
        return x0 + (x1 - x0) * (when - t0) / (t1 - t0)

    unit_word = "minutes" if chart.unit == "min" else "seconds"
    desc = (
        f"{chart.title}: {len(rows)} CI runs, time in {unit_word} against the date (UTC), "
        f"with a budget line at {budget:g} {chart.unit}. Data: docs/data/speed-{chart.name}.csv."
    )
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{HEIGHT}" '
        f'viewBox="0 0 {WIDTH} {HEIGHT}" role="img" aria-labelledby="t d" '
        'font-family="-apple-system, Segoe UI, Helvetica, Arial, sans-serif">',
        f'<title id="t">{escape(chart.title)}</title>',
        f'<desc id="d">{escape(desc)}</desc>',
        f'<rect x="0.5" y="0.5" width="{WIDTH - 1}" height="{HEIGHT - 1}" rx="8" '
        f'fill="{SURFACE}" stroke="{BORDER}"/>',
        f'<text x="20" y="28" font-size="16" font-weight="600" fill="{INK}">'
        f"{escape(chart.title)}</text>",
        f'<text x="20" y="48" font-size="12" fill="{INK_2}">{escape(chart.subtitle)}</text>',
    ]
    for name, ((x0, x1), _) in panels.items():
        out.append(
            f'<clipPath id="clip-{name}"><rect x="{x0 - 6}" y="{TOP - 6}" '
            f'width="{x1 - x0 + 12}" height="{BOTTOM - TOP + 12}"/></clipPath>'
        )
    # The zoomed stretch, shaded in the left panel.
    z0, z1 = x_of("left", ZOOM[0]), x_of("left", ZOOM[1])
    out.append(
        f'<rect x="{_f(z0)}" y="{TOP}" width="{_f(z1 - z0)}" height="{BOTTOM - TOP}" '
        f'fill="{GRID}" opacity="0.6"/>'
    )
    out.append(
        f'<text x="{RIGHT_X[0]}" y="{BOTTOM + 36}" font-size="11" fill="{MUTED}">'
        "Right: 29 Nov 16:00 to 30 Nov 13:00 (shaded at left)</text>"
    )
    # Y grid and labels, shared by both panels.
    tick = 0.0
    while tick <= y_top + 1e-9:
        y = y_of(tick)
        for (x0, x1), _ in panels.values():
            out.append(
                f'<line x1="{x0}" y1="{_f(y)}" x2="{x1}" y2="{_f(y)}" stroke="{GRID}" '
                'stroke-width="1"/>'
            )
        out.append(
            f'<text x="{LEFT_X[0] - 8}" y="{_f(y + 4)}" font-size="11" fill="{MUTED}" '
            f'text-anchor="end">{tick:g}</text>'
        )
        tick += y_step
    out.append(
        f'<text x="18" y="{(TOP + BOTTOM) // 2}" font-size="11" fill="{MUTED}" '
        f'transform="rotate(-90 18 {(TOP + BOTTOM) // 2})" text-anchor="middle">{unit_word}</text>'
    )
    # X ticks.
    for name in panels:
        for when, text in _x_ticks(name):
            x = x_of(name, when)
            out.append(
                f'<line x1="{_f(x)}" y1="{BOTTOM}" x2="{_f(x)}" y2="{BOTTOM + 4}" '
                f'stroke="{MUTED}"/>'
            )
            # The tick at each panel's inner edge is anchored inward, so the two never touch.
            anchor = "middle"
            if name == "left" and when == WINDOW[1].replace(hour=0, minute=0):
                anchor = "end"
            elif name == "right" and when == ZOOM[0]:
                anchor = "start"
            out.append(
                f'<text x="{_f(x)}" y="{BOTTOM + 18}" font-size="11" fill="{MUTED}" '
                f'text-anchor="{anchor}">{escape(text)}</text>'
            )
    out.append(
        f'<text x="{LEFT_X[0]}" y="{BOTTOM + 36}" font-size="11" fill="{MUTED}">'
        "Dates and times are UTC</text>"
    )
    # PR markers, labels staggered so close ones do not overlap.
    for name, (_, (t0, t1)) in panels.items():
        last_in_row = [-1e9, -1e9, -1e9]
        for marker in markers:
            if chart.name not in marker["charts"].split():
                continue
            when = _when(marker["merged_utc"])
            if not t0 <= when <= t1 or (name == "left" and ZOOM[0] <= when <= ZOOM[1]):
                continue
            x = x_of(name, when)
            row = next((i for i, last in enumerate(last_in_row) if x - last > 34), 0)
            last_in_row[row] = x
            label_y = TOP - 8 - 12 * row
            out.append(
                f'<line x1="{_f(x)}" y1="{TOP}" x2="{_f(x)}" y2="{BOTTOM}" '
                f'stroke="{MUTED}" stroke-width="1" stroke-dasharray="2 3">'
                f"<title>{escape('#' + marker['pr'] + ': ' + marker['what'])}</title></line>"
            )
            # A short solid tick joins a staggered label to the top of its line.
            out.append(
                f'<line x1="{_f(x)}" y1="{label_y + 3}" x2="{_f(x)}" y2="{TOP}" '
                f'stroke="{MUTED}" stroke-width="1"/>'
            )
            out.append(
                f'<text x="{_f(x + 3)}" y="{label_y}" font-size="11" fill="{INK_2}">'
                f"#{escape(marker['pr'])}</text>"
            )
    # Runs: a thin line through each source of runs, never joining two kinds of sweep and, on the
    # sweep chart, only through whole sweeps, then every point.
    colours = {"main": BLUE, "branch": ORANGE}
    sources = sorted({row.get("source", "main") for row in rows})
    for name in panels:
        out.append(f'<g clip-path="url(#clip-{name})">')
        for source in sources:
            group = [
                (row, value)
                for row, value in zip(rows, values, strict=True)
                if row.get("source", "main") == source
                and (chart.name != "sweep" or _style(row, chart)[1] == "full")
            ]
            coords = [
                f"{_f(x_of(name, _when(row['date_utc'])))},{_f(y_of(value))}"
                for row, value in group
            ]
            if len(coords) > 1:
                colour = colours[_style(group[0][0], chart)[0]]
                out.append(
                    f'<polyline points="{" ".join(coords)}" fill="none" stroke="{colour}" '
                    'stroke-width="1.5" stroke-opacity="0.45"/>'
                )
        for row, value in zip(rows, values, strict=True):
            series, shape = _style(row, chart)
            label = f"run {row['run_id']} at {row['head_sha']}: {value:g} {chart.unit}"
            out.append(
                _point(
                    x_of(name, _when(row["date_utc"])), y_of(value), colours[series], shape, label
                )
            )
        out.append("</g>")
    # A few direct labels, in the zoomed panel only.
    by_id = {row["run_id"]: value for row, value in zip(rows, values, strict=True)}
    by_when = {row["run_id"]: _when(row["date_utc"]) for row in rows}
    for run_id, text, dx, dy, anchor in chart.notes:
        x, y = x_of("right", by_when[run_id]), y_of(by_id[run_id])
        out.append(
            f'<text x="{_f(x + dx)}" y="{_f(y + dy)}" font-size="11" fill="{INK_2}" '
            f'text-anchor="{anchor}">{escape(text)}</text>'
        )
    # Budget line across both panels.
    yb = y_of(budget)
    for (x0, x1), _ in panels.values():
        out.append(
            f'<line x1="{x0}" y1="{_f(yb)}" x2="{x1}" y2="{_f(yb)}" stroke="{INK}" '
            'stroke-width="1.5" stroke-dasharray="6 4"/>'
        )
    out.append(
        f'<text x="{LEFT_X[0] + 4}" y="{_f(yb - 5)}" font-size="11" fill="{INK}">'
        f"budget {budget:g} {chart.unit}</text>"
    )
    out.extend(_legend(chart))
    out.append("</svg>")
    return "\n".join(out) + "\n"


def _legend(chart: Chart) -> list[str]:
    if chart.name == "sweep":
        items = [
            (BLUE, "full", "main, every mutant tested"),
            (BLUE, "hollow", "main, stopped early"),
            (BLUE, "cross", "main, no mutant count in log"),
            (ORANGE, "full", "branch, finished"),
            (ORANGE, "hollow", "branch, failed or cancelled"),
        ]
    else:
        items = [(BLUE, "full", "run passed"), (BLUE, "hollow", "run failed or cancelled")]
    # Two rows: main runs, then branch runs (the suite charts need only the first).
    out = []
    for row, y in ((0, HEIGHT - 26), (1, HEIGHT - 10)):
        x = 20.0
        for colour, shape, text in items:
            if (colour == ORANGE) != bool(row):
                continue
            out.append(_point(x + 4, y - 4, colour, shape, text))
            out.append(
                f'<text x="{_f(x + 14)}" y="{y}" font-size="11" fill="{INK_2}">{text}</text>'
            )
            x += 24 + 6.2 * len(text)
    return out


def render_all() -> dict[Path, str]:
    """Every chart's path and SVG text."""
    markers = read_markers()
    return {
        IMAGES / f"speed-{chart.name}.svg": render(chart, read_rows(chart.name), markers)
        for chart in CHARTS
    }


def _median(values: list[float]) -> float:
    return statistics.median(values)


def summary() -> dict[str, tuple[float, int, float, int]]:
    """For each main-branch leg: (before, n, now, n) in seconds, by the module docstring's rule."""
    merged = {int(m["pr"]): _when(m["merged_utc"]) for m in read_markers()}
    result = {}
    for chart in CHARTS:
        if not chart.fixing_prs:
            continue
        ok = [r for r in read_rows(chart.name) if r["run_conclusion"] == "success"]
        first = min(merged[pr] for pr in chart.fixing_prs)
        last = max(merged[pr] for pr in chart.fixing_prs)
        before = [
            float(r["seconds"])
            for r in ok
            if _when(r["date_utc"]) < first and chart.before_source in ("", r.get("source"))
        ][-5:]
        now = [
            float(r["seconds"])
            for r in ok
            if _when(r["date_utc"]) > last and chart.now_source in ("", r.get("source"))
        ][:5]
        result[chart.name] = (_median(before), len(before), _median(now), len(now))
    return result


def _minutes(seconds: str) -> str:
    return f"{float(seconds) / 60:.1f}"


def sweep_facts() -> dict[str, list[str]]:
    """The sweep figures `docs/speed.md` quotes, in minutes to one decimal, oldest run first.

    These are the columns the sweep chart does not draw (waits, mutant counts) and the medians the
    report computes from it, so a test can check the report against the CSV.
    """
    rows = read_rows("sweep")
    one = [r for r in rows if r["source"] == "branch-one-runner"]
    sharded = [r for r in rows if r["source"] == "branch-sharded"]
    done = [r for r in sharded if r["run_conclusion"] == "success"]
    current = [r for r in done if r["date_utc"] >= CURRENT_SHARD_DESIGN]
    stopped = [r for r in rows if r["source"] == "main" and r["timed_out"] == "yes"]
    on_main = [r for r in rows if r["source"] == "main-sharded" and r["date_utc"] <= HISTORY_END]
    main_done = [r for r in on_main if r["run_conclusion"] == "success"]
    return {
        "one-runner finished": [
            _minutes(r["seconds"]) for r in one if r["run_conclusion"] == "success"
        ],
        "one-runner stopped": [
            _minutes(r["seconds"]) for r in one if r["run_conclusion"] != "success"
        ],
        "sharded finished": [_minutes(r["seconds"]) for r in done],
        "sharded finished median": [_minutes(str(_median([float(r["seconds"]) for r in done])))],
        "sharded current design": [_minutes(r["seconds"]) for r in current],
        "sharded current design median": [
            _minutes(str(_median([float(r["seconds"]) for r in current])))
        ],
        "sharded failed": [
            _minutes(r["seconds"]) for r in sharded if r["run_conclusion"] != "success"
        ],
        "sharded waits over 5 min": [
            _minutes(r["wait_seconds"]) for r in sharded if float(r["wait_seconds"] or 0) > 300
        ],
        "main sharded finished": [_minutes(r["seconds"]) for r in main_done],
        "main change table": [
            text
            for r in (main_done[0], main_done[1], main_done[-1])
            for text in (r["run_id"], _minutes(r["seconds"]))
        ],
        "main sharded other finished ids": [r["run_id"] for r in main_done[2:-1]],
        "main sharded failed ids": [
            r["run_id"] for r in on_main if r["run_conclusion"] != "success"
        ],
        "main sharded waits over 5 min": [
            _minutes(r["wait_seconds"]) for r in on_main if float(r["wait_seconds"] or 0) > 300
        ],
        "main sharded wait ids": [
            r["run_id"] for r in on_main if float(r["wait_seconds"] or 0) > 300
        ],
        "main sharded failed": [
            _minutes(r["seconds"]) for r in on_main if r["run_conclusion"] != "success"
        ],
        "main time limit hits": [
            f"{int(r['mutants_tested']):,} of {int(r['mutants_total']):,}"
            for r in stopped
            if r["mutants_tested"]
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="fail if any SVG is out of date")
    parser.add_argument("--summary", action="store_true", help="print each leg's before and now")
    args = parser.parse_args(argv)
    if args.summary:
        for name, (before, nb, now, nn) in summary().items():
            print(f"{name}: before {before:g} s (n={nb}), now {now:g} s (n={nn})")
        for name, figures in sweep_facts().items():
            print(f"sweep, {name}: {', '.join(figures)}")
        return 0
    stale = []
    for path, text in render_all().items():
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current == text:
            continue
        if args.check:
            stale.append(path.relative_to(REPO).as_posix())
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
            print(f"wrote {path.relative_to(REPO).as_posix()}")
    if stale:
        print("out of date, run scripts/plot_speed_history.py: " + ", ".join(stale))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
