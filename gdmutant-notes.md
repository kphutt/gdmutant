---
type: record
status: active
created: 2026-11-27
---
<!-- backlog-format: 3 -->

# gdmutant notes

What git can't show: facts that are neither a design decision (those go in `docs/decisions/`) nor a how-to (those go in `AGENTS.md` or `CONTRIBUTING.md`). Dated entries under Decisions record maintainer calls about the backlog, such as budgets. Written only by the maintainer's `chore(backlog):` PRs.

- **The validity re-parse got about 22% faster ([ADR-0016](docs/decisions/0016-local-validity-reparse.md)).** The `run` scenario on the 16-function synthetic file went from 22.2270 s to 17.4037 s median; that is `scripts/benchmark.py`'s synthetic workload driven by a fake test runner, not a real project, and it covers gdmutant's own engine time only. The ADR's When to revisit section holds the trigger to reopen it.
- **Per-file test selection met its bar on GdUnit4 and GUT, not yet on the command runner ([ADR-0017](docs/decisions/0017-markers-for-no-coverage-and-test-selection.md)).** GdUnit4 measured 6.1x mean (worst subset 3.8x) and GUT 2.7x mean. Step 4, the command runner, waits until a harness that loads only the files it is told to run has been measured against the same bar.
- **One Godot per mutant stays ([ADR-0019](docs/decisions/0019-one-godot-per-mutant-stays.md)).** The two fixtures with real work in them measured 1.9x and 1.42x for reusing one Godot. A measured ratio above about 3x on a real project is one of the three things its When to revisit section says would change the answer.
- **On a project whose mutants hang, the time budget is most of the run ([ADR-0020](docs/decisions/0020-a-measured-time-budget-and-a-confirmed-timeout.md)).** Eight timeouts accounted for four minutes of one six-minute-twenty-four run, so the budget is now built from measured parts and a timeout is re-run before it is recorded. Its When to revisit section names what would change that.

## Decisions

- 2026-11-29 — speed budgets bound to the any-architecture floor (budget ≤ 10x the floor's upper end) — data: floor study + sweep run 46217335667. Each budget is within 10x of the fastest the leg could run under any design, not just today's.

Rules for every budget:

- Timing uses the median of at least 3 runs and only warns.
- A work-count check runs before the timing.
- Each leg names its environment.
- Accepting a regression needs a ratchet change and a recorded justification.

| Leg | Now | Any-design floor | Budget | Ratio (budget to floor's upper end) | Guarded by |
|---|---|---|---|---|---|
| Full mutation sweep, uncached reference run, one 4-core runner | 90+ min: 1 run, CI run 46217335667, push to main, ubuntu-24.04 (4 cores), 2026-11-29. It hit the 90-minute job limit at 8,521 of 8,919 mutants, with 1,003 survived and 22 timed out | about 13 min after the slow-test cuts (about 26 before) | at most 20 min and at most 3 timeouts | 1.5x | planned (GM-47): `scripts/check_mutmut_stats.py` fails above 3 timeouts, run by `mutation.yml` (it does not check timeouts yet) |
| Sweep on a typical push, using the persisted cache (ubuntu-24.04, 4 cores). A typical push is a push to main that touches `gdmutant/`; the budget is measured over 3 such pushes | no such mode yet | 15 to 60 s | at most 5 min | 5x | planned (GM-53): the count of mutants re-tested on a push, failing when a cached push re-tests everything |
| Test suite, Linux CI (ubuntu-24.04) | 71 s: median of 3 runs (62 to 73 s) after #410, CI runs 46303930662, 46306513937 and 46307709415, `Tests + coverage` step, 2026-11-29; not yet within the 60 s budget, and GM-47's guard is pending (before #410: 260 s, median of 5 runs, CI runs 46203917745 to 46217335627) | 5 to 12 s | at most 60 s | 5x | planned (GM-47): the subprocess-launch ratchet in `tests/test_speed_budget.py` |
| Test suite, Windows CI (windows-2025) | 113 s: median of 3 runs (86 to 118 s) after #410, the same three CI runs, `Tests + coverage` step, 2026-11-29; not yet within the 100 s budget (before #410: 297 s, median of 5 runs, the same earlier CI runs) | 5 to 12 s | at most 100 s | 8x | planned (GM-47): the subprocess-launch ratchet in `tests/test_speed_budget.py` |
| Test suite, local (serial, Linux) | 60.5 s: 1 serial run on the Linux review runner, cores not recorded, not a CI run, 2026-11-29, not yet a median of 3 | 5 to 12 s | at most 60 s | 5x | planned (GM-47): the subprocess-launch ratchet in `tests/test_speed_budget.py` |
| Test suite, local (Windows dev machine, cores recorded with its first run) | not recorded yet | 5 to 12 s | at most 100 s, the same as Windows CI, which keeps it within 10x of the 12 s floor | 8x | planned (GM-47): the subprocess-launch ratchet in `tests/test_speed_budget.py` |
| Real-Godot self-test, GdUnit4 (ubuntu-24.04) | 522 s: median of 4 runs (range 451 to 605 s) of the worker's `Live self-test` step, CI runs 46203917745 to 46217335627 where it ran | about 20 s, or 0 on a PR that does not touch the runners | at most 2 min | 6x | planned (GM-47): gdmutant runs per live test session, checked against a committed number in the live suite's session-end check |
| Real-Godot self-test, GUT (ubuntu-24.04) | 412 s: median of 4 runs (range 410 to 417 s), the same CI runs | about 20 s, or 0 on a PR that does not touch the runners | at most 2 min | 6x | planned (GM-47): gdmutant runs per live test session, checked against a committed number in the live suite's session-end check |
| Product cost per mutant, GdUnit4 (real Godot, one Godot per mutant) | 1.35 s: no traceable CI run; carried over from an earlier benchmark, environment recorded by GM-55 | not measured on the same workload yet (GM-55) | measurement only, not a budgeted leg (GM-55) | n/a: no budget, so no ratio | none: measurement only |
| Product cost per mutant, GUT (real Godot, one Godot per mutant) | 1.7 s: no traceable CI run; carried over from an earlier benchmark, environment recorded by GM-55 | not measured on the same workload yet (GM-55) | measurement only, not a budgeted leg (GM-55) | n/a: no budget, so no ratio | none: measurement only |

## Progress

One dated line per merged speed pull request, with the leg's before and after. Every backlog sync appends a line.

- 2026-11-29 - #410 (583a752), Linux suite 260 s to 71 s and Windows suite 297 s to 113 s (medians of the `Tests + coverage` step: before, 5 runs; after, 3 runs of #410's code, CI runs 46303930662, 46306513937 and 46307709415).
