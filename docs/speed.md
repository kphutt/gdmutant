---
type: explanation
status: active
created: 2026-11-29
---

# Making gdmutant's own checks fast

This is a report on the speed work done on gdmutant's own CI in late November 2026: what was slow,
what fixed it, what keeps it fixed, and what is still open. It is about the checks that test
gdmutant itself, not about how fast gdmutant runs on your project. The words in **bold** the first
time are in the [glossary](#glossary).

## The short version

Four of gdmutant's five CI **legs** got about four to five times faster on 2026-11-29 and 2026-11-30,
and each now has a check that fails when the work behind it grows. On `main`, the test suite went
from 260 s to 56 s on Linux and from 349 s to 65.5 s on Windows, and the two **live self-tests**
from 543 s to 113 s (GdUnit4) and from 417 s to 96 s (GUT). The full **mutation sweep** of
gdmutant's own code took 58 to 84 minutes on one runner, and split across runners it takes about
26 minutes, but that change is still an open pull request and is still over its 20-minute budget.
We also learned that reusing old mutation results safely is harder than it looks: on this code, the
one safe rule we tried re-tested 98% of the mutants on a typical push.

## Where each leg stands

"Before" and "now" are medians of runs on `main`, computed the same way for every leg (see
[How the numbers were measured](#how-the-numbers-were-measured)). The now figures rest on only two
runs each so far. The pull-request column is the median the fixing pull request measured on its
own branch, before it merged.

| Leg | Before, on `main` | Now, on `main` | Measured in the pull request | Budget | Floor | Fixed by |
|---|---|---|---|---|---|---|
| Test suite, Linux CI <!-- suite-linux --> | 260 s | 56 s (n=2) | 33 s, median of 5 (29 to 53 s) | 60 s | 5 to 12 s | [#410](https://github.com/kphutt/gdmutant/pull/410), [#420](https://github.com/kphutt/gdmutant/pull/420) |
| Test suite, Windows CI <!-- suite-windows --> | 349 s | 65.5 s (n=2) | 70 s, median of 5 (59 to 77 s) | 100 s | 5 to 12 s | [#410](https://github.com/kphutt/gdmutant/pull/410), [#420](https://github.com/kphutt/gdmutant/pull/420) |
| Live self-test, GdUnit4 <!-- selftest-gdunit4 --> | 543 s | 113 s (n=2) | 112 s, median of 5 (111 to 149 s) | 120 s | about 20 s | [#422](https://github.com/kphutt/gdmutant/pull/422) |
| Live self-test, GUT <!-- selftest-gut --> | 417 s | 96 s (n=2) | 82 s, median of 5 (71 to 83 s) | 120 s | about 20 s | [#422](https://github.com/kphutt/gdmutant/pull/422) |
| Full mutation sweep | 58 and 84 min (2 runs on one runner, on a branch) | not on `main` yet | 25.9 min, median of 5 (22.1 to 30.4 min), on the open pull request's branch | 20 min, at most 3 timeouts | about 13 min | [#423](https://github.com/kphutt/gdmutant/pull/423), open |

The **budget** for each leg is at most ten times its **floor**, the fastest that leg could run
under any design, as recorded on 2026-11-29 in the decisions section of
[`gdmutant-notes.md`](../gdmutant-notes.md). Every budget is checked against the median of at least
3 runs, and a slow run only warns.

Two things in this table are not settled:

- The Linux suite's two runs on `main` since [#420](https://github.com/kphutt/gdmutant/pull/420)
  took 58 s and 54 s, above the pull request's 33 s median and close to the 60 s budget. Two runs
  are too few to say whether `main` is slower than the branch was.
- One of the five GdUnit4 runs in [#422](https://github.com/kphutt/gdmutant/pull/422) took 149 s,
  over the 2-minute budget. The median is under it.

## Each leg

Each chart shows one leg's time for every CI run since 2026-10-01. A filled dot is a run that
passed, and a hollow dot one that failed or was cancelled (a newer push cancels an older run). The
dashed line is the budget, and a dotted line marks a pull request merging. The right panel zooms in
on the last 14 hours, when most of the fixes landed. Each chart's data is a CSV next to it.

### Test suite, Linux and Windows

![Test suite on Linux CI: about 40 s in October, rising to 200 to 370 s in November, then about 55 s after the fixes](images/speed-suite-linux.svg)

Data: [`data/speed-suite-linux.csv`](data/speed-suite-linux.csv)

![Test suite on Windows CI: about 76 s in October, rising to 250 to 440 s in November, then 51 to 80 s after the fixes](images/speed-suite-windows.svg)

Data: [`data/speed-suite-windows.csv`](data/speed-suite-windows.csv)

**What was slow.** In October the suite's step took a median of 39.5 s on Linux and 76 s on
Windows (26 passing runs each). It jumped twice in November, each time when a fix added **flood
tests**: [#333](https://github.com/kphutt/gdmutant/pull/333) on 2026-11-02 and
[#358](https://github.com/kphutt/gdmutant/pull/358) on 2026-11-14. A flood test pours megabytes
of output through a test runner to prove gdmutant keeps only a bounded tail of it.
[#350](https://github.com/kphutt/gdmutant/pull/350) shrank one of them in between.

**Why.** Nearly all the flood tests' time went to the coverage tracer, which watches every line
Python runs, not to what the tests check. Under that were the suite's process launches: 393 `git`
and 86 `python` launches in one run, which cost the most on Windows.

**What fixed it.**

- [#410](https://github.com/kphutt/gdmutant/pull/410) cut the floods to the size their checks
  need (for example 32 MiB down to 4 MiB against a 3 MiB bound) and paused coverage while the
  memory tests measure. Each changed test was checked by breaking the code it guards and watching
  it fail.
- [#420](https://github.com/kphutt/gdmutant/pull/420) cut 192 process launches, mostly a
  `git status` that always got the same "not a git repository" answer and is now asked once per
  process and reused. That alone left Windows at 114 s, so CI now also runs the suite on every
  core with pytest-xdist.

### Live self-tests with a real Godot, GdUnit4 and GUT

![Live self-test with GdUnit4: 400 to 640 s from October to late November, then 113 s after the fix](images/speed-selftest-gdunit4.svg)

Data: [`data/speed-selftest-gdunit4.csv`](data/speed-selftest-gdunit4.csv)

![Live self-test with GUT: 380 to 510 s from October to late November, then 85 and 107 s after the fix](images/speed-selftest-gut.svg)

Data: [`data/speed-selftest-gut.csv`](data/speed-selftest-gut.csv)

**What was slow.** These steps drive the gdmutant command line against a real Godot, once with
GdUnit4 and once with GUT. They took about 9 and 7 minutes and never got faster on their own: the
October medians were 538 s and 454 s.

**Why.** Almost all the time was Godot starting, one process at a time, on a 4-core runner. Godot's
import scan, which it runs when it opens a project, was nearly half the CPU time: 57 scans, about
210 CPU-seconds, in the GdUnit4 step.

**What fixed it.** [#422](https://github.com/kphutt/gdmutant/pull/422) runs the tests that start
Godot side by side, two per core and at most 8, slowest first. Each test's body and checks are
unchanged. Each kind of project is now imported once per session and copied, and work that several
tests repeated now runs once and is shared.

### The full mutation sweep

![Full mutation sweep: 10 to 70 minutes on main in October and November, many runs stopped early, then 58 and 84 minutes on one runner and 22 to 30 minutes across shards on a branch](images/speed-sweep.svg)

Data: [`data/speed-sweep.csv`](data/speed-sweep.csv)

**What it is.** gdmutant's own Python code is mutation-tested with mutmut (see
[mutation-testing.md](mutation-testing.md)). A full sweep makes 8,919 **mutants** and runs the
tests that reach each one. In this chart, blue is `main`: a filled dot tested every mutant, a
hollow dot stopped early (most were cancelled by a newer push), and a cross is a run whose log has
no mutant count at all. From [#369](https://github.com/kphutt/gdmutant/pull/369) on 2026-11-14
until [#407](https://github.com/kphutt/gdmutant/pull/407) on 2026-11-29, the sweep tested no
mutants: those 10-minute crosses are not sweeps. Orange is a branch: two sweeps on one runner, then
the sharded runs.

**What was slow.** As the code grew, a sweep stopped fitting in one runner's 90-minute job limit. On
2026-11-29 a sweep on `main` (run 46217335667) hit that limit after 8,521 of the 8,919 mutants. Two
full sweeps on a branch the same day took 58 min 24 s and 84 min (runs 46312995193 and
46318750461), each testing all 8,919 mutants.

**Why.** There are a lot of mutants, and a few of them are very slow. In one full sweep, 23
**timeouts** took 24.8% of the time, about as much as all 7,746 killed mutants (27.0%).

**What is changing it.** [#423](https://github.com/kphutt/gdmutant/pull/423), still open, splits
the sweep across several runners, called **shards**. A plan job makes the mutants and sizes each
shard from each mutant's measured time in the last sweep. Each shard tests its own slice from
scratch, at the same commit. A merge job then checks that every mutant got exactly one verdict
before it scores the whole. Mutants that timed out last time get shards of their own, so they start
at once instead of last. No verdict is reused from another commit.

The last five finished sharded runs took 30.2, 30.4, 22.1, 25.9 and 25.7 minutes, from the first
job starting to the last job ending. Each ran a different commit of the pull request, so the design
changed between them. Two other runs on that branch failed (5.3 and 23.7 minutes). Waiting for
free runners is not in those times, and it added 17.6 and 18.4 minutes to two of the runs.

What sets the time now is the slowest timeout itself, 11 to 15 minutes in one shard. Cutting that
changes which mutants count as timeouts, so it is its own piece of work (GM-51, under
[Open problems](#open-problems)).

## The guards that keep it fast

A slower CI step is a noisy signal: the same run can take 1.4 times as long on one runner as on
another. So each fixed leg also got a **work count**, a number that is the same on every run and
goes up when the work does. [#418](https://github.com/kphutt/gdmutant/pull/418) added them.

- **The launch ratchet.** Every whole `uv run pytest` counts the processes the suite started and
  fails above the committed number. On CI it also fails below it, and asks for the lower number,
  so a saving cannot be quietly spent again. The numbers live in `RATCHET_LOG` in
  `tests/test_speed_budget.py`, and changing one needs a dated line that says why.
- **The work log.** Some slow work starts no process: a bigger flood, a longer sleep, a longer
  timeout. `WORK_LOG` pins those sizes, read from the tests' source.
- **Runs per live session.** Each live self-test session counts its gdmutant runs and checks the
  count against `RUNS_LOG` in `tests/test_selftest_live.py`.

Each guard was replayed against a slowdown this project really had, and each tripped:

| Replayed slowdown | Guard | Result |
|---|---|---|
| Eight extra flood-test launches in a whole run | launch ratchet | 478 started, against 470 committed: fails |
| [#410](https://github.com/kphutt/gdmutant/pull/410)'s flood sizes, sleeps and timeout put back | work log | all five changed pins fail |
| One more corpus run per runner, as an earlier change once added | runs per live session | 18 against 16 (GUT) and 29 against 27 (GdUnit4): fails |

Each of those replays is also kept as a test in the normal gate, so a change that stops a guard
from tripping fails there too.

The fixes then moved the guards down, and they stayed exact:
[#420](https://github.com/kphutt/gdmutant/pull/420) took the ratchet from 470 test launches to
278, and kept it exact under pytest-xdist by adding up what each worker counted.
[#422](https://github.com/kphutt/gdmutant/pull/422) took the live sessions from 16 to 14 runs
(GUT) and from 27 to 24 (GdUnit4).

The sweep has no work count yet. Its guard, failing a sweep with more than 3 timeouts, is planned
(GM-47 part 2).

## What we learned about reusing mutation results

A full sweep on every push is the slow, safe choice. The tempting shortcut is to keep the last
sweep's **verdicts** and re-test only what a change could have affected. We measured how much six
such **reuse rules** would skip, and found the only safe one skips almost nothing.

**Setup.** This is a replay, not a live run. We took one full sweep (run 46312995193, commit
6e845d5, 2026-11-29, one 4-core runner, all 8,919 mutants and 1,461 tests) and the diffs of the
last 10 pushes to `main` that touched `gdmutant/`, with none dropped. For each push we worked out
which mutants each rule would have re-tested (replay run 46332986885). No rule ran live.

| Reuse rule | Re-tests | Median share of mutants re-tested | Range over 10 pushes |
|---|---|---|---|
| Strict (**sound**) | the changed file, every file that imports it, and every mutant a changed test reaches | 98.1% | 97.7 to 100% |
| Importers only | the changed file and every file that imports it | 75.5% | 44.7 to 86.1% |
| All callers | changed functions and every function that calls them, directly or not | 43.0% | 15.6 to 65.2% |
| Coverage-style | changed functions, plus mutants a changed test covers | 33.9% | 6.4 to 78.6% |
| Direct callers | changed functions and the functions that call them directly | 15.9% | 3.2 to 43.0% |
| Changed functions only | changed functions | 5.7% | 0 to 31.0% |

**Why the safe rule re-tests 98%.** The command-line entry point imports every module, and the
end-to-end command-line tests together reach 66.7% of all mutants, though no single test reaches
more than half. So a change to almost any file has a path to almost every mutant, and a rule that
follows imports has to re-test nearly everything.

**Why the cheaper rules are not safe.** They assume a change matters only near itself. Say a
helper's return value changes. A mutant in some other function was killed only because of the old
value, and now it may survive. A rule that looks only at the helper keeps the old "killed", which
is now a guess. A 2021 study of 288 commits in five Java projects (Ojdanic et al.,
[arXiv:2112.14566](https://arxiv.org/abs/2112.14566)) found that 81% of the mutants relevant to a
commit sat outside the lines it changed. We measured how much each rule skips here, not how often
its reused verdicts turn out wrong.

**Three sizes: Δ ≤ A ≤ n.**

- **Δ** ("delta") is the mutants inside the changed code.
- **A**, the **affected set**, is every mutant-and-test pair whose actual run touches the change.
- **n** is everything: every mutant with every test that reaches it.

Each sits inside the next. Re-running about Δ is fast but leaves the gap between Δ and A.
Re-running n leaves no gap but costs a full sweep. Re-running exactly A is the least any gap-free
method can do, and for a small change A is close to Δ. The strict rule overshoots A because it asks
what a change could reach through imports, not what each test actually ran. A 2012 technique,
Regression Mutation Testing (Zhang et al.,
[ISSTA 2012](https://lingming.cs.illinois.edu/publications/issta2012.pdf)), re-tests soundly and
hit the same wall: on one revision that changed a class nearly every test used, it saved 0.08%.

**The gap-free plan, and how much of it exists.**

| Part | What it does | State |
|---|---|---|
| Sharded full sweeps | split a full sweep across runners, sized from the last run's per-mutant times | built on a branch, [#423](https://github.com/kphutt/gdmutant/pull/423), not merged |
| **Kill witnesses** | remember the test that killed each mutant and run it first next time; a repeat kill is proof, and a miss falls back to the full run | planned (GM-69) |
| Affected-set re-runs | record which code each mutant-and-test pair ran, and after a change re-run only the pairs that touched it, which is A | planned (GM-70) |
| **Pending**, never stale | a result not yet re-proven shows as pending, never as its old verdict | designed into [#423](https://github.com/kphutt/gdmutant/pull/423)'s merge step, which defers nothing yet |

Witnesses look cheap. In a one-off check of 500 killed mutants picked at random from the same
sweep (n=500), re-running each one's tests fastest first killed all 500 again. The killing test was
the first one run for 37% of them, and the killing test took about 15% of the time mutmut recorded
per kill. That was an analysis in CI, not the built feature.

The two assumptions left: tests must behave the same on every run (a flaky test can fake a kill or
a survival), and a trace cannot follow some code, such as subprocesses, so that code is treated as
touching everything and always re-runs. That costs time, not correctness.

An earlier attempt, [#413](https://github.com/kphutt/gdmutant/pull/413), kept mutmut's results
between sweeps and re-tested only what a change could reach. It was closed unmerged once the replay
showed a sound rule re-tests 98% of mutants per push.

## Open problems

- **The sweep's slow timeouts (GM-51).** A sweep's time is now its slowest timeout, and on
  2026-11-29 a sweep had 22 of them. Earlier sweeps went from 3 timeouts to 11, and at one commit
  the last 7% of mutants took 62% of the mutation time. The fix starts by reading which mutants
  time out and why, and needs [#423](https://github.com/kphutt/gdmutant/pull/423) first.
- **No full sweep has finished on `main` since 2026-11-14 (run 43553107596, 69 minutes).** Some were cancelled by newer pushes,
  some tested nothing, and one stopped at the job limit. The sharded sweep is the plan to fix that
  (GM-46, GM-53).
- **The sweep has no work-count guard yet** (GM-47 part 2).
- **The now figures on `main` rest on two runs each.** The budgets are judged on a median of at
  least 3.
- **Two small fixes to the guard code** (GM-64): a helper that crashes instead of skipping outside
  a git repository, and a log reader that should parse the source instead of matching it with a
  regular expression.
- **mutmut's own speed settings are untried here** (GM-61): a type-check filter and a stack-depth
  limit, each worth keeping only if it saves time without lowering the score.
- **The local Windows suite has no measured time yet**, so its budget is not checked.

The GM numbers are rows in [`gdmutant-backlog.md`](../gdmutant-backlog.md).

## Glossary

| Term | Plain meaning |
|---|---|
| leg | One timed part of CI, such as the Linux test suite. Each leg has its own budget. |
| budget | The most time a leg should take, judged on a median of at least 3 runs. |
| floor | The fastest a leg could run under any design. Each budget is at most ten times its floor. |
| live self-test | A CI step that drives the gdmutant command line against a real Godot and a small sample project. |
| flood test | A test that sends megabytes of output through a test runner, to prove gdmutant keeps only a bounded part of it. |
| work count | A count of work done, such as processes started, that is the same on every run. It moves when the work changes, not when the runner is busy. |
| launch ratchet | The work count for processes the test suite starts. It may go down, never up, without a written reason. |
| mutant | A copy of the code with one small, deliberate bug, such as a `<` flipped to `<=`. |
| killed | At least one test failed on the mutant, so the tests caught the bug. |
| survived | Every test passed on the mutant, so the tests missed the bug. |
| timeout | The tests ran far longer than normal on the mutant and were stopped. |
| verdict | The result for one mutant: killed, survived, timeout, or no tests reach it. |
| mutation sweep | Running the tests against every mutant. A cold sweep reuses nothing from earlier runs. |
| shard | One slice of a sweep, run on its own runner at the same time as the others. |
| reuse rule | A rule that decides which old verdicts to keep after a change, and which mutants to re-test. |
| sound | A reuse rule is sound if it never keeps a verdict the change could have altered. |
| kill witness | The test that killed a mutant last time. Running it again is the cheapest way to re-prove the kill. |
| affected set (A) | Every mutant-and-test pair whose actual run touches the change. |
| pending | A result not yet re-proven since the last change. It shows as unknown, never as its old verdict. |

## How the numbers were measured

**Source.** Every time comes from GitHub Actions: the start and end times of one named step in
one job, from the Actions API, fetched on 2026-11-30 (UTC). The runners are GitHub-hosted:
`ubuntu-24.04` (4 cores) and `windows-2025`. The CSVs in [`data/`](data/) hold every completed run
on `main` from push and schedule events since 2026-10-01, including failed and cancelled ones,
and each row names its run so it can be checked on the run's page. The data was collected by a
one-off script that is not in this repository. One sharded run (46357366289) was still running at
the fetch and is not counted.

| Leg | Step timed |
|---|---|
| Test suite | `Tests + coverage` in `CI / Verify (ubuntu-24.04)` and `CI / Verify (windows-2025)` |
| Live self-tests | `Live self-test (real Godot)` and `Live self-test (real Godot + GUT)` in their `Self-test` jobs |
| Sweep on one runner | `Run mutmut (report mode)` in the `Mutation` workflow |
| Sharded sweep | first job start to last job end of a `Mutation` run dispatched on [#423](https://github.com/kphutt/gdmutant/pull/423)'s branch, without the wait for runners |

**Before and now.** For each leg on `main`: "before" is the median of the last 5 passing runs
before the first pull request that fixed the leg ([#410](https://github.com/kphutt/gdmutant/pull/410)
for the suite, [#422](https://github.com/kphutt/gdmutant/pull/422) for the self-tests). "Now" is the
median of the passing runs after the last fixing pull request merged, up to 5
([#420](https://github.com/kphutt/gdmutant/pull/420) for the suite). `uv run python
scripts/plot_speed_history.py --summary` prints these from the CSVs, and a test checks that this
page quotes them. The sweep has no such window: no full sweep finished on `main` in the days
before the work, so its before figure is the two one-runner sweeps on a branch.

**Pull-request figures** are each pull request's own measurements, on its branch, as its
description reports them. They are not the same runs as the `main` figures:
[#420](https://github.com/kphutt/gdmutant/pull/420) measured 5 runs at commit dfa4be9 (CI runs
46338653812, 46339893160, 46341096316, 46342408067 and 46343665270), and
[#422](https://github.com/kphutt/gdmutant/pull/422) measured 5 dispatched runs at commit b87323c
(46339957750, 46340471189, 46340931641, 46341397173 and 46341908987).

**Sweep figures.** The time split by verdict (24.8% for timeouts, 27.0% for kills), the six reuse
rules, the 66.7% reach and the 500-kill witness check all come from the sweep in run 46312995193,
read by CI runs 46332986885, 46334788203 and 46337764956 on 2026-11-29.

**The charts** are drawn by `scripts/plot_speed_history.py` from the CSVs, with no plotting
library, and `tests/test_plot_speed_history.py` fails if a committed chart differs from what the
data draws.

**Not shown.** Every number here is gdmutant's own CI, on GitHub-hosted runners whose speed
varies by about 1.4 times between runs. It says nothing about how fast gdmutant runs on a user's
GDScript project. The now figures on `main` are two runs each. The sharded sweep has only run on a
branch, and its five runs were five different commits. The reuse figures are a replay of 10 pushes
against one sweep, counting mutants re-tested, not minutes saved, and they do not measure how often
a cheaper rule's reused verdict is wrong.
