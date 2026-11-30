---
type: record
status: active
created: 2026-11-27
---
<!-- backlog-format: 4 -->

# gdmutant notes

What git can't show: facts, and dated decisions, that are not a how-to (those go in `AGENTS.md` or `CONTRIBUTING.md`). A design decision with long reasoning still gets its own decision record, and its line here links to it. Written only by the backlog step.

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
| Full mutation sweep, uncached reference run, one 4-core runner | 90+ min: 1 run, CI run 46217335667, push to main, ubuntu-24.04 (4 cores), 2026-11-29. It hit the 90-minute job limit at 8,521 of 8,919 mutants, with 1,003 survived and 22 timed out | about 13 min after the slow-test cuts (about 26 before) | at most 20 min and at most 3 timeouts | 1.5x | planned (GM-47 part 2): `scripts/check_mutmut_stats.py` fails above 3 timeouts, run by `mutation.yml` (it does not check timeouts yet) |
| Typical push to main touching `gdmutant/`: sound results in at most 5 min, re-proving kills via witnesses (GM-69) and re-running only the affected mutant-test pairs (GM-70), with results not yet re-proven shown as pending, never as an old verdict (ubuntu-24.04, 4 cores, and the budget is measured over 3 such pushes) | not built yet (GM-69, GM-70) | 15 to 60 s | at most 5 min | 5x | planned (GM-69/GM-70): the count of re-proven and re-run pairs per push |
| Test suite, Linux CI (ubuntu-24.04) | 71 s to 33 s after #420 (bc4d43d): median of 5 runs (29 to 53 s), CI runs 46338653812, 46339893160, 46341096316, 46342408067 and 46343665270 at dfa4be9 (1 PR run and 4 dispatched), `Tests + coverage` step, 2026-11-30, within the 60 s budget (before: median of 3 runs, CI runs 46303930662, 46306513937 and 46307709415) | 5 to 12 s | at most 60 s | 5x | the launch ratchet at the end of every whole `uv run pytest` run, with sizes pinned in `tests/test_speed_budget.py` (GM-47 part 1, #418) |
| Test suite, Windows CI (windows-2025) | 113 s to 70 s after #420 (bc4d43d): median of 5 runs (59 to 77 s), the same five runs, `Tests + coverage` step, 2026-11-30, and 75 s on the final head 129b537 (run 46348056420), within the 100 s budget (before: median of 3 runs, the same earlier CI runs) | 5 to 12 s | at most 100 s | 8x | the launch ratchet at the end of every whole `uv run pytest` run, with sizes pinned in `tests/test_speed_budget.py` (GM-47 part 1, #418) |
| Test suite, local (serial, Linux) | 60.5 s: 1 serial run on the Linux review runner, cores not recorded, not a CI run, 2026-11-29, not yet a median of 3 | 5 to 12 s | at most 60 s | 5x | the launch ratchet at the end of every whole `uv run pytest` run, with sizes pinned in `tests/test_speed_budget.py` (GM-47 part 1, #418) |
| Test suite, local (Windows dev machine, cores recorded with its first run) | not recorded yet | 5 to 12 s | at most 100 s, the same as Windows CI, which keeps it within 10x of the 12 s floor | 8x | the launch ratchet at the end of every whole `uv run pytest` run, with sizes pinned in `tests/test_speed_budget.py` (GM-47 part 1, #418) |
| Real-Godot self-test, GdUnit4 (ubuntu-24.04) | 543 s to 112 s after #422 (8d6ffcb): median of 5 runs (111 to 149 s) of the worker's `Live self-test (real Godot)` step, dispatched CI runs 46339957750, 46340471189, 46340931641, 46341397173 and 46341908987 at b87323c, 2026-11-30, within the 2 min budget on the median, and one run reached 149 s (before: median of 3 runs, 46305251102, 46307709415 and 46326847295) | about 20 s, or 0 on a PR that does not touch the runners | at most 2 min | 6x | gdmutant runs per live test session, checked against a committed number in the live suite's session-end check (GM-47 part 1, #418) |
| Real-Godot self-test, GUT (ubuntu-24.04) | 414 s to 82 s after #422 (8d6ffcb): median of 5 runs (71 to 83 s) of the worker's `Live self-test (real Godot + GUT)` step, the same five dispatched runs, 2026-11-30, within the 2 min budget (before: median of 3 runs, the same earlier runs) | about 20 s, or 0 on a PR that does not touch the runners | at most 2 min | 6x | gdmutant runs per live test session, checked against a committed number in the live suite's session-end check (GM-47 part 1, #418) |
| Product cost per mutant, GdUnit4 (real Godot, one Godot per mutant) | 1.35 s: no traceable CI run; carried over from an earlier benchmark, environment recorded by GM-55 | not measured on the same workload yet (GM-55) | measurement only, not a budgeted leg (GM-55) | n/a: no budget, so no ratio | none: measurement only |
| Product cost per mutant, GUT (real Godot, one Godot per mutant) | 1.7 s: no traceable CI run; carried over from an earlier benchmark, environment recorded by GM-55 | not measured on the same workload yet (GM-55) | measurement only, not a budgeted leg (GM-55) | n/a: no budget, so no ratio | none: measurement only |
