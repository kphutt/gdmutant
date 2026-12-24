---
type: explanation
status: active
created: 2026-11-29
---

# Making gdmutant's own checks fast

This is a report on the speed work done on gdmutant's own CI (the checks GitHub runs on every
change) in late November 2026: what was slow, what fixed it, what keeps it fixed, and what is still
open. It covers the checks that test gdmutant itself, not how fast gdmutant runs on your project.
Terms in **bold** are in the [glossary](#glossary). All dates and times are UTC.

## The short version

In November, gdmutant's own checks got slow: two bug fixes added tests that took the Linux test
suite from about 40 s to over 200 s, and the full **mutation sweep** of gdmutant's own code grew
past what one machine could finish in its 90-minute limit. On 2026-11-29 and 2026-11-30, all five
checks got about four to six times faster, and each has a guard that fails when the work behind it
grows. On `main`, the test suite went from 260 s to 42 s on Linux and from 349 s to
76 s on Windows, and the two **live self-tests** went from 543 s to 113 s (GdUnit4) and from 417 s
to 98 s (GUT). The full sweep took 58 and 84 minutes on one machine. Split across machines on
`main`, its five finished runs took 26.2, 20.0, 18.8, 15.8 and 12.7 minutes as three changes
landed, and the last of those five is under the 20-minute budget. Of the 33 sweeps on `main` that have finished since
[#452](https://github.com/kphutt/gdmutant/pull/452), the first five took 12.5 minutes at the median, the fifth 12.4. The 20 sweeps on `main` from [#503](https://github.com/kphutt/gdmutant/pull/503) on 2026-12-06 to just before [#527](https://github.com/kphutt/gdmutant/pull/527) on 2026-12-07 took 25.2 to 44.2 minutes (median 33.0), over the budget; the one sweep since, on #527's own merge, took 25.0. Its other budget, at most 3 **timeouts**, is
met. Three sweeps with no saved shard costs (runs 47387771863, 47390162195 and 47392432665) had a
median of 12.95 min and 3, 3 and 0 timeouts, and five sweeps on `main` that used saved costs had a
median of 12.5 min and 0 to 4 timeouts. The sweep's guard fails a sweep with more than 3 timeouts. We also learned that reusing old mutation results safely is harder than it looks: on this
code, the one safe rule we tried re-tested 98% of the mutants on a typical **push**.

## Where each leg stands

Each **leg** is one timed part of CI. "Before" and "now" are **medians** of runs on `main`, computed
from the committed data by one rule for every leg (see
[How the numbers were measured](#how-the-numbers-were-measured)). The now figures rest on five
runs each. The four test legs' are all from one day, 2026-11-30, and the sweep's are from 2026-11-30 to 2026-12-04. The pull-request column is the median the fixing pull request measured on its
own branch before it merged: different runs, in a different window.

| Leg | Before, on `main` | Now, on `main` | Measured in the pull request | Budget | Floor | Fixed by |
|---|---|---|---|---|---|---|
| Test suite, Linux CI <!-- suite-linux --> | 260 s | 42 s (n=5) | 33 s, median of 5 (29 to 53 s) | 60 s | 5 to 12 s | [#410](https://github.com/kphutt/gdmutant/pull/410), [#420](https://github.com/kphutt/gdmutant/pull/420) |
| Test suite, Windows CI <!-- suite-windows --> | 349 s | 76 s (n=5) | 70 s, median of 5 (59 to 77 s) | 100 s | 5 to 12 s | [#410](https://github.com/kphutt/gdmutant/pull/410), [#420](https://github.com/kphutt/gdmutant/pull/420) |
| Live self-test, GdUnit4 <!-- selftest-gdunit4 --> | 543 s | 113 s (n=5) | 112 s, median of 5 (111 to 149 s) | 120 s | about 20 s | [#422](https://github.com/kphutt/gdmutant/pull/422) |
| Live self-test, GUT <!-- selftest-gut --> | 417 s | 98 s (n=5) | 82 s, median of 5 (71 to 83 s) | 120 s | about 20 s | [#422](https://github.com/kphutt/gdmutant/pull/422) |
| Full mutation sweep <!-- sweep --> | 58.4 and 84.0 min, the 2 of 5 one-runner sweeps on a branch that finished | 12.5 min, median of the 5 sharded runs on `main` since #452 (12.5, 12.8, 11.9, 12.6, 12.4) | 25.7 min, median of the 7 finished sharded runs; 24.9 min, median of the 5 runs of the current design | 20 min, at most 3 timeouts | about 13 min | [#423](https://github.com/kphutt/gdmutant/pull/423), [#427](https://github.com/kphutt/gdmutant/pull/427), [#432](https://github.com/kphutt/gdmutant/pull/432), [#452](https://github.com/kphutt/gdmutant/pull/452) |

Each **budget** is at most ten times the upper end of the leg's **floor**, the fastest that leg could
run under any design. Both were recorded on 2026-11-29 in the Speed budgets section of
[`gdmutant-notes.md`](../gdmutant-notes.md). A budget is judged on the median of at least 3 runs,
and a slow run only warns.

Notes on this table:

- Three budgets went up on 2026-12-24: the Linux suite to 80 s, the Windows suite to 120 s and the
  GdUnit4 self-test on Linux to 160 s. Slow runs turned out to follow the processor GitHub hands
  out, so each budget now sits just above the slowest common one. This table and the charts keep
  the budgets that applied when their runs were measured.
- Since the GdUnit4 self-test became a matrix over two Godot versions (the latest and 4.5.2), its
  leg times the latest version's cell, which is the job this table measured before the matrix.
  The 4.5.2 cell runs in parallel on its own runner and has no budget of its own.
- The Linux suite's 11 runs on `main` since [#420](https://github.com/kphutt/gdmutant/pull/420)
  took 33 to 59 s. The first five, which give the now figure, took 58, 54, 40, 33 and 42 s, so the
  first two were above the pull request's 33 s median and close to the 60 s budget.
- One of the five GdUnit4 runs in [#422](https://github.com/kphutt/gdmutant/pull/422) took 149 s,
  over the 2-minute budget, and one of the 10 runs on `main` since took 143 s. The median is under
  the budget.
- The sweep meets both budgets, at most 20 min and at most 3 **timeouts**. Three sweeps on a branch
  with no saved shard costs (runs 47387771863, 47390162195 and 47392432665) took 12.95 min at the
  median (12.95, 12.40 and 12.97) and had 3, 3 and 0 timeouts. Five sweeps on `main` after
  [#452](https://github.com/kphutt/gdmutant/pull/452), one on its push and four scheduled, used saved
  costs: runs 46521594173, 46617833248, 46852351776, 47077413787 and 47306832568 took 12.5 min at the
  median and had 3, 4, 1, 0 and 0 timeouts. One of those five had 4, one over the budget. The
  uncached runs are the stricter test, since they have no saved costs to size the shards from.

### Reading the legs now: the leg report

The table above is a record from the days of the fixes. For the legs as they stand today, run the
leg report:

```sh
uv run python scripts/speed.py           # every budgeted leg, slowest first
uv run python scripts/speed.py --suite   # also time this machine's local suite leg
```

It prints one line per leg that has a budget, slowest first: the leg, its budget, the median of 3
runs and `ok`, or `WARN` when the median is over the budget. The last line names the legs over
budget. It reads each budget from the leg table in
[`gdmutant-notes.md`](../gdmutant-notes.md), and fails (exit 2) when that table cannot be read or
has a budgeted leg the report has no source for.

- **CI legs** (both suites, the live self-tests, the sweep) come from GitHub Actions job timings
  on `main`: the newest 3 passing runs in which the leg ran, timed the way
  [How the numbers were measured](#how-the-numbers-were-measured) describes. This needs `gh` and
  the network. Without them, each CI leg prints as unavailable with the reason, and the report
  goes on.
- **Local suite legs** are measured on your machine, with no network, only with `--suite`: it runs
  the whole suite serially 3 times, which takes a few minutes. Only the leg for your platform is
  timed (the Windows dev machine leg on Windows, the serial Linux leg on Linux).
- **A local timed sample** from `scripts/benchmark.py` (the `run` and `run-jobs4` scenarios on
  the corpus file, repeat 3) is printed after the legs. It has no budget, so it is a trend signal,
  never judged.

A slow leg only warns: the report exits 0 whatever the times. It exits 1 only when a local run it
timed crashed or failed. CI runs the same command in `mutation.yml`'s first job on every run that
does not sweep, so a pull request's checks show the report in that job's log.

## Each leg

Each chart shows one leg's time for every CI run since 2026-10-01. A filled dot is a run that
passed, and a hollow dot one that failed or was cancelled (a newer push cancels an older run of the
same workflow). The dashed line is the budget, and a dotted line marks a pull request merging. The
right panel zooms in on 29 Nov 16:00 to 30 Nov 13:00, when most of the fixes landed. Each chart's
data is a CSV next to it, one row per run.

### Test suite, Linux and Windows

![Test suite on Linux CI: about 40 s in October, rising to 200 to 370 s in November, then 33 to 59 s after the fixes](images/speed-suite-linux.svg)

Data: [`data/speed-suite-linux.csv`](data/speed-suite-linux.csv)

![Test suite on Windows CI: about 76 s in October, rising to 250 to 440 s in November, then 51 to 84 s after the fixes](images/speed-suite-windows.svg)

Data: [`data/speed-suite-windows.csv`](data/speed-suite-windows.csv)

**What was slow.** In October the suite's `Tests + coverage` step took a median of 39.5 s on Linux
and 76 s on Windows (26 passing runs each). It jumped twice in November, each time when a bug fix
added **flood tests**: [#333](https://github.com/kphutt/gdmutant/pull/333) on 2026-11-02 and
[#358](https://github.com/kphutt/gdmutant/pull/358) on 2026-11-14.
[#350](https://github.com/kphutt/gdmutant/pull/350) shrank one of them in between.

**Why.** Nearly all the flood tests' time went to the coverage tracer, which watches every line of
Python that runs, not to what the tests check. Under that were the suite's process launches: 393
`git` and 86 `python` launches in one run.

**What fixed it.**

- [#410](https://github.com/kphutt/gdmutant/pull/410) cut the floods to the size their checks
  need (for example from 32 MiB to 4 MiB, against a 3 MiB limit) and paused coverage while the
  memory tests measure. Each changed test was checked by breaking the code it guards and watching
  it fail.
- [#420](https://github.com/kphutt/gdmutant/pull/420) cut 192 process launches, mostly a
  `git status` that always got the same "not a git repository" answer and is now asked once per
  process and reused. On the pull request's branch that took Linux from 71 s to 55 s, but Windows
  went from 113 s to 114 s (one run each after the cut). What brought Windows down was running the
  suite on every core at once with pytest-xdist: 70 s, median of 5.

### Live self-tests with a real Godot, GdUnit4 and GUT

![Live self-test with GdUnit4: 400 to 640 s from October to late November, then 109 to 143 s after the fix](images/speed-selftest-gdunit4.svg)

Data: [`data/speed-selftest-gdunit4.csv`](data/speed-selftest-gdunit4.csv)

![Live self-test with GUT: 380 to 510 s from October to late November, then 81 to 107 s after the fix](images/speed-selftest-gut.svg)

Data: [`data/speed-selftest-gut.csv`](data/speed-selftest-gut.csv)

**What was slow.** These steps drive the gdmutant command line against a real Godot, once with
GdUnit4 and once with GUT. They took about 9 and 7 minutes, and they never got faster on their own:
the October medians were 538 s and 454 s.

**Why.** Almost all the time was Godot starting, one process at a time, on a 4-core machine. Godot's
import scan, which it runs when it opens a project, was nearly half the CPU time: 57 scans, about
210 CPU-seconds, in the GdUnit4 step.

**What fixed it.** [#422](https://github.com/kphutt/gdmutant/pull/422) runs the tests that start
Godot side by side, two per core and at most 8, slowest first. Each test's body and checks are
unchanged. Each kind of project is now imported once per session and copied, and work that several
tests repeated now runs once and is shared.

### The full mutation sweep

![Full mutation sweep: 10 to 70 minutes on main in October and November, many runs stopped early, then one-runner sweeps of 58 and 84 minutes on a branch and sharded runs of 9 to 30 minutes on branches and on main, and on main in December 25 to 44 minutes between #503 and #527](images/speed-sweep.svg)

Data: [`data/speed-sweep.csv`](data/speed-sweep.csv)

**What it is.** gdmutant's own Python code is mutation-tested with mutmut (see
[mutation-testing.md](mutation-testing.md)). A full sweep makes every **mutant**, 8,919 of them in
the runs below (8,951 on `main` by 2026-11-30), and runs the tests that reach each one.

In this chart, blue is `main`. A filled dot tested every mutant (for a sharded run, the merge
job checked that every mutant got one verdict), a hollow dot stopped early or failed (most were
cancelled by a newer push), and a cross is a run whose log shows no mutant count at all. A line
joins only the finished sweeps of one kind, and never a one-runner sweep to a sharded one. From
[#369](https://github.com/kphutt/gdmutant/pull/369) on 2026-11-14 until
[#407](https://github.com/kphutt/gdmutant/pull/407) on 2026-11-29, the sweep tested no mutants, so
those 10-minute crosses are not sweeps. Then [#418](https://github.com/kphutt/gdmutant/pull/418)'s
new guard test stopped the next three sweeps on `main` before they tested a mutant, until
[#424](https://github.com/kphutt/gdmutant/pull/424) fixed the test. Orange is two branches: sweeps
on one machine, then the sharded runs. On `main`, the sweep ran on one machine until
[#423](https://github.com/kphutt/gdmutant/pull/423) and sharded after it. The dotted lines mark the pull requests that changed the sweep's time, including [#503](https://github.com/kphutt/gdmutant/pull/503), after which sweeps on `main` took 25 to 44 minutes, and [#527](https://github.com/kphutt/gdmutant/pull/527), which cut the merge-reports tests' work.

**What was slow.** As the code grew, a sweep stopped fitting in one machine's 90-minute job limit.
Four runs on `main` hit their job's time limit; three of them show how far they got: 6,257 of 7,684,
7,632 of 7,730, and 8,521 of 8,919 mutants. On a branch, 5 one-machine sweeps started on 2026-11-29
and 2026-11-30, and 2 finished, testing all 8,919 mutants: 58.4 and 84.0 minutes (runs 46312995193
and 46318750461). Of the other three, one was cancelled at 113.3 minutes after 8,757 mutants, and
two within about 2 minutes (2.1 and 0.5).

**Why.** There are a lot of mutants, and a few of them are very slow. In the sweep of run
46312995193, 23 **timeouts** took 24.8% of the time, about as much as all 7,746 killed mutants
(27.0%). The run on `main` that stopped at 8,521 mutants, about 19 hours earlier on the same
date, had 22 timeouts by then.

**What changed it.** [#423](https://github.com/kphutt/gdmutant/pull/423) split the sweep across
several machines at once, called **shards**. A plan job makes the mutants and
sizes each shard from each mutant's measured time in the last sweep. Each shard tests its own slice
from scratch, at the same **commit**. A merge job then checks that every mutant got exactly one
**verdict** before it scores the whole. Mutants that timed out last time get shards of their own,
so they start at once instead of last. No verdict is reused from another commit.

Before the merge, seven sharded runs finished on its branch: 30.2, 30.4, 22.1, 25.9, 25.7, 24.9 and
18.4 minutes, from the first job starting to the last job ending (median 25.7). They ran 6
different commits of the pull request. The last five, 22.1, 25.9, 25.7, 24.9 and 18.4 minutes
(median 24.9), use the current design, with timeouts in shards of their own. Three other runs
failed, at 5.3, 23.7 and 21.9 minutes. The time spent waiting for a free
machine is left out of those figures; it was over 5 minutes for three runs: 28.2, 17.6 and 18.4
minutes.

Three more changes then landed, each measured by a sweep on `main`, from the first job
starting to the last job ending:

| Change | Run on `main` | Time | What it did |
|---|---|---|---|
| [#423](https://github.com/kphutt/gdmutant/pull/423) | 46369586763 | 26.2 min | the first sharded sweep on `main`, cold |
| [#427](https://github.com/kphutt/gdmutant/pull/427) | 46379816778 | 20.0 min | stops a hung test at a per-test limit, so one hung mutant no longer holds a shard |
| [#432](https://github.com/kphutt/gdmutant/pull/432) | 46416767371 | 12.7 min | the plan hands its mutated tree to every shard and sizes the timeout shards by cost; the first finished sweep after both #432 and #431, and under the 20 min budget |

Two more sharded runs on `main` finished between them: 18.8 minutes (run 46383389650, after #427)
and 15.8 minutes (run 46391257761, a scheduled run). Two failed, at 18.4 and 12.8 minutes (runs
46381782090 and 46408171889), both in the merge job's re-test step. [#431](https://github.com/kphutt/gdmutant/pull/431)
fixed the flake behind three red sweeps (runs 46381782090, 46357366289 and 46392241180, as its
description lists them): the one test that bounded the pool's queue relied on a sleep, so one
mutant of it, mutant 48, died only some of the time. The test now waits on a full queue instead of
sleeping, and mutant 48 dies every run. We have not checked what failed run 46408171889.
The waits for a free machine are left out of these times as well. Two `main` runs waited 6.5 and
13.8 minutes (runs 46381782090 and 46383389650).

The timeout budget is met: three sweeps with no saved shard costs (runs 47387771863, 47390162195
and 47392432665) had 3, 3 and 0 timeouts, and five cached sweeps on `main` had 0 to 4. The timeouts
that remain are `_run_pool` mutants in `gdmutant/engine/loop.py` (`x__run_pool__mutmut_49`, `_149`
and `_154` in the uncached runs; `_59` and `_69` also timed out in cached runs 46617833248 and
46852351776), which are recorded under GM-38 (see [Open problems](#open-problems)). Killing the same mutants with
fewer test runs, by trying each mutant's killing test first (kill witnesses), was measured and is
not built (GM-69): a witness run still pays the fork and pytest's start, so a repeat kill cost about
59% of a cold one, against a bar of 20% ([ADR-0024](decisions/0024-kill-witnesses-for-the-self-sweep.md#step-3s-measurement-no-go)).

## The guards that keep it fast

A CI step's time is noisy. The Windows suite took 51 s and then 80 s on two runs in a row on
`main`, with no change to the tests between them. So each fixed leg also got a **work count**: a
number that is the same on every run and goes up only when the work does.
[#418](https://github.com/kphutt/gdmutant/pull/418) added three **guards** built on work counts,
and a fourth for the sweep came later.

- **The launch ratchet.** Every whole `uv run pytest` counts the processes the suite started and
  fails above the committed number. On CI it also fails below it and asks for the lower number,
  so a saving cannot be quietly spent again. The numbers live in `RATCHET_LOG` in
  `tests/test_speed_budget.py`, and changing one needs a dated line that says why.
- **The work log.** Some slow work starts no process: a bigger flood, a longer sleep, a longer
  timeout. `WORK_LOG` pins those sizes, read from the tests' source.
- **Runs per live session.** Each live self-test session counts its gdmutant runs and checks the
  count against `RUNS_LOG` in `tests/test_selftest_live.py`.
- **The sweep's timeout cap.** Each mutant that times out holds its runner until a time limit
  stops it, so the sweep counts them. `scripts/check_mutmut_stats.py`, which `mutation.yml`'s
  merge job runs after every sweep, fails when more than 3 mutants timed out and names each one.
  The cap is the last line of `TIMEOUTS_LOG` in that script, and changing it needs a dated line
  that says why. The count comes from each mutant's recorded exit code, so it is exact for a given
  set of verdicts, but a mutant near a time limit can time out on one run and not the next: the
  five cached sweeps after #452 had 0 to 4. The three sweeps since
  [#461](https://github.com/kphutt/gdmutant/pull/461), two on `main` and one on
  [#462](https://github.com/kphutt/gdmutant/pull/462)'s branch, had none (runs 47418049697,
  47428907839 and 47423729511).

Each guard was replayed against a slowdown this project really had, and each one tripped:

| Replayed slowdown | Guard | Result |
|---|---|---|
| Eight extra flood-test launches in a whole run | launch ratchet | 478 started, against 470 committed: fails |
| [#410](https://github.com/kphutt/gdmutant/pull/410)'s flood sizes, sleeps and timeout put back | work log | all five changed pins fail |
| One more corpus run per test framework, as an earlier change once added | runs per live session | 18 against 16 (GUT) and 29 against 27 (GdUnit4): fails |
| The 20 timeouts of run 46432870391, before [#452](https://github.com/kphutt/gdmutant/pull/452) | sweep timeout cap | 20 against 3: fails, naming all 20 |

Each replay is also kept as a test in the normal checks, so a change that stops a guard from
tripping fails there too.

The fixes then moved the numbers down, and the guards stayed exact.
[#420](https://github.com/kphutt/gdmutant/pull/420) took the ratchet from 470 test launches to
278, and kept it exact under pytest-xdist by adding up what each worker counted.
[#422](https://github.com/kphutt/gdmutant/pull/422) took the live sessions from 16 to 14 runs
(GUT) and from 27 to 24 (GdUnit4).

The sweep's guard came later (GM-47 part 2), after #452 brought its timeouts from 20 to a few.
It counts timeouts, not time, and fails a sweep with more than 3.

## What we learned about reusing mutation results

A full sweep on every push is the slow, safe choice. The tempting shortcut is to keep the last
sweep's verdicts and re-test only what a change could have affected. We measured how much six such
**reuse rules** would skip, and found that the only safe one skips almost nothing.

**Setup.** This is a replay, not a live run. We took one full sweep (run 46312995193, commit
6e845d5, 2026-11-29, one 4-core machine, all 8,919 mutants and 1,461 tests) and the changes in the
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
its kept verdicts turn out wrong.

**Three sizes: Δ, A and n.** Each counts pairs of one mutant and one test that reaches it.

- **Δ** ("delta") is the pairs whose mutant is inside the changed code.
- **A**, the **affected set**, is the pairs whose actual run touches the change.
- **n** is every pair.

Each sits inside the next: Δ ≤ A ≤ n. Re-running about Δ is fast but leaves the gap between Δ and
A. Re-running n leaves no gap but costs a full sweep. Re-running exactly A is the least any
gap-free method can do. How big A is here hasn't been measured; GM-70 will measure it. The strict
rule overshoots A because it asks what a change could reach through imports, not what each test
actually ran.

A sound technique has been published before: Regression Mutation Testing (Zhang et al.,
[ISSTA 2012](https://lingming.cs.illinois.edu/publications/issta2012.pdf)). Across 30 revisions of
six Java projects, it cut mutant-and-test runs by more than 90% on 12 revisions, and on one revision
that changed a class nearly every test used, it saved 0.08%. That is the same wall the strict rule
hits here.

**The gap-free plan, and how much of it exists.**

| Part | What it does | State |
|---|---|---|
| Sharded full sweeps | split a full sweep across machines, sized from the last run's per-mutant times | merged, [#423](https://github.com/kphutt/gdmutant/pull/423), with [#427](https://github.com/kphutt/gdmutant/pull/427) and [#432](https://github.com/kphutt/gdmutant/pull/432) after it; five runs on `main` after #452 at a median of 12.5 min (latest of the five 12.4 min, run 47306832568); over budget again from #503 to #527, see [Open problems](#open-problems) |
| Kill **witnesses** | remember the test that killed each mutant and run it first next time; a repeat kill is proof, and a miss falls back to the full run | measured and not built (GM-69): a repeat kill cost about 59% of a cold one; [ADR-0024](decisions/0024-kill-witnesses-for-the-self-sweep.md#step-3s-measurement-no-go) |
| Affected-set re-runs | record which code each mutant-and-test pair ran, and after a change re-run only the pairs that touched it, which is A | planned (GM-70) |
| **Pending**, never stale | a result not yet re-proven shows as pending, never as its old verdict | designed into [#423](https://github.com/kphutt/gdmutant/pull/423)'s merge step, which defers nothing yet |

Witnesses look cheap. In a one-off check of 500 killed mutants picked at random from the same
sweep (n=500), re-running each one's tests fastest first killed all 500 again. The killing test was
the first one run for 37% of them, and it took about 15% of the time mutmut recorded per kill. That
was an analysis run in CI, not the built feature.

Two assumptions remain. Tests must behave the same on every run, since a flaky test can fake a kill
or a survival. And a trace cannot follow some code, such as subprocesses, so that code is treated
as touching everything and always re-runs. That costs time, not correctness.

An earlier attempt, [#413](https://github.com/kphutt/gdmutant/pull/413), kept mutmut's results
between sweeps and re-tested only what a change could reach. The decision to drop it:

| Date | Decision | Data | Cost accepted | Revisit when |
|---|---|---|---|---|
| 2026-11-30 | Keep no verdict between sweeps: replace #413's reuse cache with sharded full sweeps (#423) | Replay run 46332986885: the sound rule re-tested a median of 98.1% of mutants over 10 pushes | Every sweep pays for every mutant, spread across machines | Affected-set re-runs (GM-70) measure A on real pushes |

## Open problems

- **The sweep's slow timeouts (recorded under GM-38).** Before #432 a sweep's time was its slowest timeout. Earlier sweeps
  went from 3 timeouts to 11, and at one commit the last 7% of mutants took 62% of the mutation
  time. [#423](https://github.com/kphutt/gdmutant/pull/423) and
  [#432](https://github.com/kphutt/gdmutant/pull/432) are merged, and the timeout budget is now met:
  three uncached sweeps (runs 47387771863, 47390162195 and 47392432665) had a median of 12.95 min
  and 3, 3 and 0 timeouts, and five cached sweeps on `main` had a median of 12.5 min and 0 to 4. The
  timeouts that remain are `_run_pool` mutants in `gdmutant/engine/loop.py`. The five runs on `main` are in
  `docs/data/speed-sweep.csv`. The three uncached runs are not: they ran on the branch
  `measure/gm51-uncached`, which the fetch script does not collect, so their figures come straight
  from the Actions runs.
- **The sweep went over its time budget between #503 and #527.** From the 31 sweeps on
  `main` between [#452](https://github.com/kphutt/gdmutant/pull/452) and
  [#503](https://github.com/kphutt/gdmutant/pull/503) (median 12.8 min, 9.1 to 17.9), the 20 sweeps
  from #503's own push (2026-12-06 13:42 UTC) to the run before
  [#527](https://github.com/kphutt/gdmutant/pull/527) merged took 25.2 to 44.2 min, a median of
  33.0, and 13 of the 20 ended in failure. The data marks both pull requests as sweep markers. The
  one sweep on `main` since, on #527's merge (run 47809274306), took 25.0 min, so the data does not
  yet show the fix on `main`; two branch sweeps (19.8 and 19.1 min) are outside it, since the fetch
  script does not collect that branch. The now figure above is the rule's, from the first five runs
  after #452, and does not move with this stretch.
- **The sweep's time budget now rests on 36 runs of the current design.** No full sweep finished on
  `main` between 2026-11-14 (run 43553107596, 69 minutes) and 2026-11-30, when a one-runner sweep
  took 50.8 minutes (run 46362460435) and then five sharded sweeps finished. Since #452, 33
  sweeps on `main` have finished in the data (the first five at a median of 12.5 min) and three on
  a branch with no saved costs (median 12.95 min), more than the 3 the budget needs (GM-46, GM-53).
- **The four test legs' now figures come from one day,** 2026-11-30, from five runs each.
  The sweep's come from the five sharded runs on `main` after #452, between 2026-11-30 and
  2026-12-04, all in the data.
- **The local Windows suite has no current time.** [#410](https://github.com/kphutt/gdmutant/pull/410)
  measured 434 s before and 225 s after on one Windows development machine, one run each, where each
  `git` launch costs about a second. Nothing has been measured there since, so its 100 s budget is
  unchecked.
- **Two small fixes to the guard code** (GM-64): a helper that crashes instead of skipping outside
  a git repository, and a log reader that should parse the source instead of matching it with a
  regular expression.
- **mutmut's two speed settings were measured on this sweep and both rejected** (GM-61). Each ran
  3 times on mutmut 3.8.1 in the sharded sweep, started by hand on a scratch branch with no saved
  shard costs, next to 3 runs of the same commit with no setting. Time is the first job's start to
  the last job's end; verdicts are read from the shard logs.

  | Setting | Runs | Median time | Killed | Survived | Score |
  |---|---|---|---|---|---|
  | none (baseline) | 47482277334, 47485535857, 47488772755 | 13.25 min (13.25, 12.33, 13.32) | 7942, 7942, 7941 | 1038 | 88.44% |
  | `type_check_command` (mypy) | 47480714770, 47483724017, 47486911629 | 20.30 min (17.68, 20.30, 20.75) | 3928, 3929, 3929 | 924 | 80.96% |
  | `max_stack_depth = 8` | 47483533258, 47486605522, 47490011620 | no sweep: the plan job failed in all 3 | n/a | n/a | n/a |

  The type-check filter marks a mutant it can prove is a type error as caught without running a
  test: 4127 of 9102 mutants. 4013 of those had been killed by a test and 114 had survived, so the
  killed count fell by 4014 and the score by 7.5 points. It also made the sweep slower: the plan job
  took 8.7 to 9.8 min instead of 6.2 to 6.8, and each shard ran the type check again. Nothing else
  moved: every other verdict matched the baseline's, and 0 mutants timed out in all 6 runs. The one
  interrupted mutant seen in a run of each kind, `x__join_workers__mutmut_1` in
  `gdmutant/engine/loop.py`, is the same mutant, killed in the other runs, so this is not
  an effect of the setting ([how the score counts it](mutation-testing.md#running-it)).

  The stack-depth limit never got to run. With it on, the baseline run of the tests stops with
  `FileNotFoundError: '<string>'`: mutmut looks up the file of every caller on the stack, and a
  dataclass's generated `__init__` has no file (seen in `tests/test_journal.py`, where
  `Span(...)`'s generated `__init__` calls the mutated `Span.__post_init__`). It failed the same way
  in all 3 runs, so no time or score exists for it. Making it run would take a change to mutmut or
  to how the code builds its objects.

  - 2026-12-04. Decision: reject mutmut's `type_check_command` for the self sweep. Data: runs
    47480714770, 47483724017 and 47486911629 against 47482277334, 47485535857 and 47488772755:
    median 20.30 min against 13.25 min, killed 3928 or 3929 against 7941 or 7942, score 80.96%
    against 88.44%. Cost accepted: the 114 survivors it would have skipped stay in the sweep, and
    mypy still runs on its own in the normal gate. Revisit: when a mutmut release changes the
    filter or its cost.
  - 2026-12-04. Decision: reject mutmut's `max_stack_depth` for the self sweep. Data: runs
    47483533258, 47486605522 and 47490011620 all failed in the plan job on `FileNotFoundError:
    '<string>'`, against 3 passing baselines with a median of 13.25 min. Cost accepted: no
    saving is tried, and the setting's score cost stays unmeasured. Revisit: when a mutmut
    release skips frames with no file, or the dataclasses that reach mutated code are written
    out by hand.
  - 2026-12-04. Deferred: max_stack_depth's sweep time and score. Reopens: a mutmut release that
    records trampoline hits from a dataclass's generated `__init__` (the `FileNotFoundError` on
    '<string>' in `stats.py`). Collect: 3 sweeps with the setting next to 3 of the same
    commit with no setting, none restoring saved shard costs.

The GM numbers are rows in [`gdmutant-backlog.md`](../gdmutant-backlog.md).

## Glossary

Leg, live self-test, flood test, work count, launch ratchet, guard, budget, floor, sweep, shard,
witness and pending are this project's own terms, with no outside source. The others are standard
terms, each with a source in the notes at the end.

One mutation sweep, and what happens on the next push:

```text
+--------+    +-----------+    +---------+
| mutate | -> | run tests | -> | verdict |
+--------+    +-----------+    +---------+
                                    |
                           next push changes code
                                    v
              +-------+   or   +----------+   out of time   +---------+
              | reuse |        | re-prove | --------------> | pending |
              +-------+        +----------+                 +---------+
```

### Where the checks run

| Term | Plain meaning |
|---|---|
| CI | Continuous integration: checks that run automatically on every change pushed to the shared repository.[^ci] |
| commit | One saved change to the code, with its own ID.[^commit] |
| push | Sending commits to the shared repository on GitHub.[^push] |
| pull request | A proposed change, reviewed and then merged into `main` or closed.[^pr] |
| runner | A machine GitHub lends to run CI. Here: `ubuntu-24.04` with 4 cores, and `windows-2025`.[^runner] |
| leg | One timed part of CI, such as the Linux test suite. Each leg has its own budget. |
| live self-test | A CI step that drives the gdmutant command line against a real Godot and a small sample project. |

### Measuring speed

| Term | Plain meaning |
|---|---|
| median | The middle value: half the runs took less time and half took more.[^median] |
| budget | The most time a leg should take, judged on a median of at least 3 runs. |
| floor | The fastest a leg could run under any design. Each budget is at most ten times the upper end of its floor. |
| flood test | A test that sends megabytes of output through a test framework, to prove gdmutant keeps only a bounded part of it. |
| work count | A count of work done, such as processes started, that is the same on every run. It moves when the work changes, not when the machine is busy. |
| launch ratchet | The work count for processes the test suite starts. It may go down, but never up without a written reason. |
| guard | A check that fails when a work count rises above its committed number. |

### Mutation testing

| Term | Plain meaning |
|---|---|
| mutant | A copy of the code with one small, deliberate bug, such as a `<` flipped to `<=`.[^mutant] |
| killed | At least one test failed on the mutant, so the tests caught the bug.[^killed] |
| survived | Every test passed on the mutant, so the tests missed the bug.[^survived] |
| timeout | The tests ran far longer than normal on the mutant and were stopped.[^timeout] |
| verdict | The result for one mutant: killed, survived, timeout, or no tests reach it.[^verdict] |
| sweep | Running the tests against every mutant, reusing nothing from earlier runs. |
| shard | One slice of a sweep, run on its own runner at the same time as the others. |

### Reusing results

| Term | Plain meaning |
|---|---|
| reuse rule | A rule that decides which old verdicts to keep after a change, and which mutants to re-test.[^reuse] |
| sound | A reuse rule is sound if it never keeps a verdict the change could have altered.[^sound] |
| Δ (delta) | The mutant-and-test pairs whose mutant is inside the changed code.[^delta] |
| affected set (A) | The mutant-and-test pairs whose actual run touches the change. The least a gap-free method must re-run.[^affected] |
| n | Every mutant-and-test pair.[^n] |
| witness | The test that killed a mutant last time. Running it again is the cheapest way to re-prove the kill. |
| pending | A result not yet re-proven since the last change. It shows as unknown, never as its old verdict. |

### Questions these terms answer

- How long does each check take, and how long should it take?
- What made a check slow, and what keeps it from getting slow again?
- What does a full mutation sweep cost, and how can it be split?
- When can an old mutation verdict be kept after a change, and when must it be re-proven?
- What does a result show while it waits to be re-proven?

## How the numbers were measured

**Source.** Every time comes from GitHub Actions: the start and end of one named step in one job,
read from the Actions API. The data covers 2026-10-01 to 2026-12-07 11:30, and holds every completed
run in which the step ran, on `main` from push and schedule events, including failed and cancelled
runs. Each row names its run, so it can be checked on that run's page.
`scripts/fetch_speed_history.py` re-collects every CSV with read-only `gh api` calls; run it, then
`scripts/plot_speed_history.py` to redraw the charts. The Linux runner has 4 cores; the Windows
runner's core count was not recorded.

| Leg | Step timed |
|---|---|
| Test suite | `Tests + coverage` in the jobs `Verify (ubuntu-24.04)` and `Verify (windows-2025)` |
| Live self-tests | `Live self-test (real Godot)` and `Live self-test (real Godot + GUT)` in their `Self-test` worker jobs |
| Sweep on one runner | `Run mutmut (report mode)` in the `Mutation` workflow, on `main` before [#423](https://github.com/kphutt/gdmutant/pull/423) and on the branch `gm53-mutmut-cache` |
| Sharded sweep | the first job's start to the last job's end, in `Mutation` runs started by hand on [#423](https://github.com/kphutt/gdmutant/pull/423)'s branch, `gm53-shard`, and in every `Mutation` run on `main` that has a plan job, except a run whose plan job was skipped, which did not sweep (a run whose plan job ran and failed is kept); the wait for a free runner, from the run's creation to its first job, is counted apart |

The sweep's mutant counts are the highest `tested/total` count in each job's log. A run counts as
stopped at its time limit when GitHub's own note on the job says it exceeded the maximum time.

**Before and now.** For each leg on `main`, "before" is the median of the last 5 passing runs
before the first pull request that fixed the leg ([#410](https://github.com/kphutt/gdmutant/pull/410)
for the suite, [#422](https://github.com/kphutt/gdmutant/pull/422) for the self-tests). "Now" is the
median of the passing runs after the last fixing pull request merged, up to 5
([#420](https://github.com/kphutt/gdmutant/pull/420) for the suite, [#452](https://github.com/kphutt/gdmutant/pull/452) for the sweep). The sweep has no "before" window,
because no full sweep finished on `main` in the days before the work. Its other figures are the finished
runs on the two branches, and the finished sharded runs on `main` since #423. `uv run python scripts/plot_speed_history.py --summary` prints every
figure above from the CSVs, and
`tests/test_plot_speed_history.py` checks that this page quotes them.

**Pull-request figures** are each pull request's own measurements on its branch, as its description
reports them. [#420](https://github.com/kphutt/gdmutant/pull/420) measured 5 runs at commit dfa4be9
(CI runs 46338653812, 46339893160, 46341096316, 46342408067 and 46343665270), and
[#422](https://github.com/kphutt/gdmutant/pull/422) measured 5 runs started by hand at commit
b87323c (46339957750, 46340471189, 46340931641, 46341397173 and 46341908987).

**Sweep breakdowns.** The time split by verdict (24.8% for timeouts, 27.0% for kills), the six
reuse rules, the 66.7% reach and the 500-kill witness check all come from the sweep in run
46312995193, read by CI runs 46332986885, 46334788203 and 46337764956 on 2026-11-29.

**The charts** are drawn by `scripts/plot_speed_history.py` from the CSVs, with no plotting
library, and `tests/test_plot_speed_history.py` fails if a committed chart differs from what the
data draws.

**Not shown.** Every number here is gdmutant's own CI, on GitHub's shared machines, whose speed
varies from run to run. It says nothing about how fast gdmutant runs on a user's GDScript project.
The now figures on `main` are five runs each, from one day. The sharded sweep has five finished runs
on `main`, on four commits. Runs 46383389650 and 46391257761 (a scheduled run) are the same commit,
at 18.8 and 15.8 minutes, so the set holds one repeat and shows the spread between runs; the other
three each followed a change to the sweep. Before the merge, its seven finished branch runs used 6
different commits. The reuse figures are a replay of 10 pushes against one
sweep, counting mutants re-tested, not minutes saved, and they do not measure how often a cheaper
rule's kept verdict is wrong.

[^ci]: Standard term. "Continuous integration (CI) is a software practice that requires frequently committing code to a shared repository." ([GitHub Docs, continuous integration](https://docs.github.com/en/actions/get-started/continuous-integration))
[^commit]: Standard term. "A commit, or "revision", is an individual change to a file (or set of files)." ([GitHub glossary](https://docs.github.com/en/get-started/learning-about-github/github-glossary))
[^push]: Standard term. "To push means to send your committed changes to a remote repository on GitHub.com." ([GitHub glossary](https://docs.github.com/en/get-started/learning-about-github/github-glossary))
[^pr]: Standard term. "Pull requests are proposed changes to a repository submitted by a user and accepted or rejected by a repository's collaborators." ([GitHub glossary](https://docs.github.com/en/get-started/learning-about-github/github-glossary))
[^runner]: Standard term. "Runners are the machines that execute jobs in a GitHub Actions workflow." ([GitHub Docs, GitHub-hosted runners](https://docs.github.com/en/actions/concepts/runners/github-hosted-runners))
[^median]: Standard term. "the median is the value of the point which has half the data smaller than that point and half the data larger than that point" ([NIST/SEMATECH e-Handbook of Statistical Methods, 1.3.5.1](https://www.itl.nist.gov/div898/handbook/eda/section3/eda351.htm))
[^mutant]: Standard term. In mutation analysis, "a set of faulty programs p′ called mutants, is generated by a few single syntactic changes into the original program p" ([Jia and Harman, An Analysis and Survey of the Development of Mutation Testing, IEEE TSE 2011](https://doi.org/10.1109/TSE.2010.62), quoted from its technical-report version)
[^killed]: Standard term. "When a test distinguishes the behaviour of a mutant (from that of the original program) we say that the mutant is ‘killed’ or ‘detected’" ([Papadakis et al., Mutation Testing Advances, 2019](https://mutationtesting.uni.lu/survey.pdf))
[^survived]: Standard term. "the mutant p′ is said to be “killed”, otherwise it is said to have “survived”" ([Jia and Harman, IEEE TSE 2011](https://doi.org/10.1109/TSE.2010.62), technical-report version)
[^timeout]: Standard term. "The most frequent practice adopted by mutation testing tools to terminate test execution is with predefined execution time thresholds" ([Papadakis et al., 2019](https://mutationtesting.uni.lu/survey.pdf))
[^verdict]: Closest standard idea: the mutant execution matrix, "a function M × T → {U, E, N, K} that maps a mutant m ∈ M and a test t ∈ T" to a result ([Zhang et al., ISSTA 2012](https://lingming.cs.illinois.edu/publications/issta2012.pdf))
[^reuse]: Closest standard idea: regression mutation testing, which aims to "incrementally calculate mutation testing results for the new program version based on the results from the old program version" ([Zhang et al., 2012](https://lingming.cs.illinois.edu/publications/issta2012.pdf))
[^sound]: Closest standard idea: a safe technique in regression testing. Regression Mutation Testing "uses a static analysis to check which results can be safely reused" ([Zhang et al., 2012](https://lingming.cs.illinois.edu/publications/issta2012.pdf))
[^delta]: Closest standard idea: the baseline of "analysis of only mutants within the program change" ([Ojdanic et al., 2021](https://arxiv.org/abs/2112.14566))
[^affected]: Closest standard idea: the complement of the pairs regression mutation testing reuses. It "identifies mutant-test pairs whose execution results ... on the current software version can be reused from the previous version without re-executing" ([Zhang et al., 2012](https://lingming.cs.illinois.edu/publications/issta2012.pdf))
[^n]: Closest standard idea: the full mutant-by-test cost. "given a program with n mutants and a test suite that contains m tests, we have to perform n× m program executions at maximum" ([Papadakis et al., 2019](https://mutationtesting.uni.lu/survey.pdf))
