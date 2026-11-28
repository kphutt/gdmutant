---
type: record
status: active
created: 2026-11-27
---
<!-- backlog-format: 3 -->

# gdmutant notes

What git can't show: facts that are neither a decision (those go in `docs/decisions/`) nor a how-to (those go in `AGENTS.md` or `CONTRIBUTING.md`). Written only by the maintainer's `chore(backlog):` PRs.

- **The validity re-parse got about 22% faster ([ADR-0016](docs/decisions/0016-local-validity-reparse.md)).** The `run` scenario on the 16-function synthetic file went from 22.2270 s to 17.4037 s median; that is `scripts/benchmark.py`'s synthetic workload driven by a fake test runner, not a real project, and it covers gdmutant's own engine time only. The ADR's When to revisit section holds the trigger to reopen it.
- **Per-file test selection met its bar on GdUnit4 and GUT, not yet on the command runner ([ADR-0017](docs/decisions/0017-markers-for-no-coverage-and-test-selection.md)).** GdUnit4 measured 6.1x mean (worst subset 3.8x) and GUT 2.7x mean. Step 4, the command runner, waits until a harness that loads only the files it is told to run has been measured against the same bar.
- **One Godot per mutant stays ([ADR-0019](docs/decisions/0019-one-godot-per-mutant-stays.md)).** The two fixtures with real work in them measured 1.9x and 1.42x for reusing one Godot. A measured ratio above about 3x on a real project is one of the three things its When to revisit section says would change the answer.
- **On a project whose mutants hang, the time budget is most of the run ([ADR-0020](docs/decisions/0020-a-measured-time-budget-and-a-confirmed-timeout.md)).** Eight timeouts accounted for four minutes of one six-minute-twenty-four run, so the budget is now built from measured parts and a timeout is re-run before it is recorded. Its When to revisit section names what would change that.
