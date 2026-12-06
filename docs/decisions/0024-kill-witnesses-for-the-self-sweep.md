---
type: decision
status: active
created: 2026-11-30
---

# Kill witnesses for gdmutant's own mutmut sweep

## Status
Stopped at step 3. Of the steps under [Rollout](#rollout), steps 1 and 2 are built and stay: the
score counts a pending mutant as not killed, and the sweep records each kill's witness and uses it
for nothing. Step 3 measured the witness pass on 3 sweeps and it missed both of its thresholds (see
[Step 3's measurement](#step-3s-measurement-no-go)), so steps 4 and 5 are not built. Whether GM-69
in [`gdmutant-backlog.md`](../../gdmutant-backlog.md) closes or is re-scoped is the backlog's call.

This is about the self sweep only: mutmut mutating gdmutant's own Python source, as
[mutation-testing.md](../mutation-testing.md) describes. The same idea for users' GDScript projects
is GM-57, and the user-facing reuse method is GM-30's ADR. Nothing here changes how gdmutant judges a
user's mutants.

## Context

### What a sweep pays for today
Every sweep on `main` judges every mutant from scratch, spread over shards
([#423](https://github.com/kphutt/gdmutant/pull/423)). No verdict crosses from one commit to the
next. The only thing carried over is each mutant's measured cost, which decides where it runs and
never what it is judged to be.

[speed.md](../speed.md) splits one cold sweep by verdict: CI run 46312995193, 8,919 mutants, one
4-core runner, 147.7 core-minutes of mutant time (the figure
[ADR-0023](0023-a-per-test-hang-guard-for-the-self-sweep.md) uses). Every row is that one run:

| Verdict | Mutants | Share of the time | Core-minutes |
|---|---|---|---|
| Killed | 7,746 | 27.0% | about 39.9 (about 0.31 s per kill) |
| Timeout | 23 | 24.8% | 36.7 |
| Everything else, nearly all survivors | about 1,150 | about 48% | about 71 |

The timeout row is GM-51's work and has moved since, in other runs: the per-test hang guard brought
it to 15.0 core-minutes for 20 timeouts (run 46374266097). This ADR is about the killed row, and
sets the rules the survivor row will follow once GM-70 exists.

### Why the cheap reuse rules were dropped
speed.md replayed six rules for keeping old verdicts over the last 10 pushes to `main`. The only
sound one, which follows imports, re-tested a median 98.1% of mutants, because the command-line
entry point imports every module. The cheaper rules keep verdicts that a change elsewhere could
have flipped. On 2026-11-30 the reuse cache of
[#413](https://github.com/kphutt/gdmutant/pull/413) was dropped for that reason, in favour of
sharded full sweeps.

### Why a kill is different
A kill and a survival are different kinds of claim.

- **Killed** means *some* covering test fails on the mutant. One failing test is the whole proof.
  Nothing about the other tests matters.
- **Survived** means *every* covering test passes. No single test can prove that. Only running all
  of them, or knowing exactly which of them a change could reach, can.

So a kill can be re-proved at the new commit by running one test, the one that killed it last
time. That test is the mutant's **kill witness**. A survival cannot be re-proved that way, and
needs GM-70's affected set.

### What mutmut 3.8.1 records, and what it does not
Read from the mutmut 3.8.1 source that `uv.lock` pins. The self sweep uses mutmut's default
`process_isolation`, `fork` (`[tool.mutmut]` in `pyproject.toml` does not set it):

- **It does not record which test killed a mutant.** A run's result is only the mutant's name, its
  exit code and its time (`mutmut/workers/isolation.py`), and the `.meta` files keep only
  `exit_code_by_key` and `durations_by_key`. The run loop in `mutmut/__main__.py` carries a TODO
  that says as much: getting "information on which tests killed mutants" is not done.
- **It picks the tests per function, not per mutant.** The tests come from
  `tests_by_mangled_function_name` in `mutants/mutmut-stats.json`: every test that reached the
  mutant's function in the stats run.
- **It runs them fastest first, and stops at the first failure.** In fork mode,
  `ForkRunner.submit` sorts the mutant's tests by their clean duration, and each forked run is
  `pytest -x -q -p no:randomly <tests>` (`mutmut/runners/harness.py`). So the first failing test
  in fastest-first order is the one that killed it, and the next sweep would try the same order.
- **The clean run and the forced-fail run happen in mutmut's main process,** before any mutant is
  forked, and every mutant's run is forked from that process.
- **Its per-mutant time limit comes from the same test list:** `(sum of those tests' clean seconds
  + 1) * 15`, with the hang guard of ADR-0023 adding an earlier per-test stop.

So the witness has to be recorded by the suite itself. The place is already there: inside a
mutant's run, `tests/conftest.py` drives the hang guard (`tests/hang_guard.py`), which sees every
test call and writes one line per mutant run to `mutmut-hang-guard.jsonl`. Each shard uploads that
log and the merge job already reads it.

### What the one measurement says, and does not
speed.md quotes a one-off check of 500 killed mutants from run 46312995193 (n=500, CI run
46334788203). It re-ran each one's covering tests in mutmut's own order, fastest first, with `-x`,
and read each test's time from pytest's JUnit report. All 500 were killed again, and the killing
test was the first one run for 37% of them.

Its "about 15%" compares the witness test's own pytest call time (mean 0.036 s) with mutmut's whole
recorded time per kill (mean 0.237 s). The whole time includes the fork, pytest's start and its
collection, which a witness run pays too and which is most of a typical kill: the median kill took
0.203 s in all, and its witness's call took 0.003 s. Scaled to the 7,746 kills, the sample's
recorded times come to 30.6 core-minutes, not the 39.9 of the table above, which is a share of the
whole sweep's time.

So the measured data bounds the saving; it does not give it:

- A witness run skips only the passing tests that mutmut ran before the witness. It still pays the
  fork, the start and the collection. For 37% of kills the witness was already first, so nothing
  is skipped.
- The whole killed row is 30.6 to 39.9 core-minutes. Over 10 normal shards of 4 cores, that is about
  a minute of wall time per shard, so even a witness run that cost nothing would take about a
  minute off a sweep.
- What a kill costs with only its witness run has not been measured.

The payoff may be small. Step 3 of the rollout measures it and decides whether to go on.

## Decision

### The rule
**History chooses which test to try. The current commit decides the verdict.**

A mutant `m` that the last sweep scored killed, with a recorded witness `w`, is re-proved at the new
commit `C'` by running `m`'s function's cut-down witness list against `m` at `C'`: `w` and the
witnesses of the function's other killed mutants (see [Where it runs](#where-it-runs-inside-the-shards)).
Call `t` the test the run's log line names as failing; it is `w` or another witness in that list.
`m` is scored killed at `C'` only when all of these hold at `C'`:

1. `t` is still a test at `C'`, and the plan's own stats run at `C'` says `t` reaches `m`'s function.
   Every test in the cut-down list is chosen that way.
2. `t` passed in that pass's clean (unmutated) test run, which mutmut runs before any mutant.
3. `t` failed with `m` active, and the run's log line names it.
4. The shard's negative controls all survived (see [Negative controls](#negative-controls)).

Anything else is a **miss**: `m` is run cold, against all its covering tests, in the same shard and
the same sweep. A miss costs time, never correctness. A cold run gives the verdict, whatever it is.

### Why a re-run witness that still kills proves the kill
A cold sweep at `C'` scores `m` killed when, with `m` active, some test among `m`'s covering tests
fails, in a run whose clean tests passed. A witness kill gives exactly that: a test that reaches
`m`'s function at `C'` (rule 1), passes unmutated at `C'` (rule 2) and fails with `m` active at
`C'` (rule 3). Run cold, `m`'s run either stops earlier at another failing test, which is also a
kill, stops earlier as a timeout or a crash because a faster test hangs or brings the run down
with `m` active, or reaches `t`, which fails. So the cold verdict is killed, timeout or a crash
(mutmut's "segfault" or "suspicious"), never survived. That is why the audit and the daily
comparison count any of those as agreement. The timeout and crash cases can move the score a
little; see
[Pending](#pending).

Every fact the proof uses is observed at `C'`. The old sweep only suggested which test to try. That
is why the proof does not care whether `w`'s code, `m`'s function or anything else changed since:
those change how likely a miss is, not whether a hit is true.

The argument rests on two assumptions about `w`, and a cold sweep rests on the same two:

- **`w` is not flaky:** it fails with `m` active because of `m`, not by chance.
- **`w` does not depend on what ran before it:** it fails the same way in a short run as in the
  longer run a cold sweep would give it.

A cold sweep accepts any failure in a run of one mutant's tests. The witness run changes which tests
share the run, not what counts as a kill. Rule 4 is not about `w` at all: it guards against many
runs of the pass going wrong together, which the argument above cannot see.

### When it breaks, and what the design does

| Case | What can go wrong | What the design does |
|---|---|---|
| A window of runs in the pass all fail, or a share of them fail, as in GM-10's fault. In run 41665692646 the survivor count stayed flat at 394 from mutant 2,691 to 4,302 (20.8% of the run), where a clean replay of the same commit found 278 survivors, and after the window it found 70 survivors where the clean replay found 215 | Every witness mutant in the window, and some after it, look killed, which is what a witness pass expects | Negative controls sit at the first and last place in the pass's run order with at most 49 witness mutants between two controls, so any all-fail window of 50 or more witness mutants holds one, and a partial fault meets several. A control that comes back killed voids the pass, and its mutants run cold. |
| A flaky test fails by chance with `m` active | A false kill | The same exposure a cold sweep has. Contained by the audit and the daily cold sweep below. |
| A flaky test passes by chance | A miss | `m` runs cold. Costs time only. |
| `w` failed last time only because of what ran before it | A miss, since `w` now runs in a shorter run | `m` runs cold. Costs time only. |
| `w` fails in a short run even unmutated | A false kill, if the pass's clean run of the shard's witnesses happens to pass | The negative controls run in the same short runs, and one that fails voids the pass. The audit and the daily cold sweep catch the rest. |
| `w` was edited since the last sweep | Nothing unsound: the proof uses `w` as it is at `C'` | Run it. A changed witness that still kills is still a proof. |
| `w` was deleted or renamed, or no longer reaches `m`'s function | `w` cannot be run, or a failure would not come from `m` | Rule 1 keeps `w` out of the cut-down list. `m` runs against the function's other witnesses, if any, and otherwise runs cold. |
| `m`'s function changed, so the name `m` may now be a different mutation | Nothing unsound: the proof is about the mutant at `C'` | Keep the witness as a hint (see [The costs file](#the-costs-file)). |
| `m` times out, or the hang guard stops it, in the witness pass | No proof | A miss: `m` runs cold. |
| `m`'s last cold run took longer than the witness pass would allow it | It would time out in the witness pass and then run cold, paying twice | The plan sends it straight to the cold pass. |
| The run ends with exit 3 (pytest's internal error) or exit 1 with no failing test named | mutmut would count it a kill, but nothing names a witness | A miss: `m` runs cold. A kill proved by a repeat always names its test. |
| A witness fails the witness pass's clean run | mutmut exits with status 1 before any mutant runs. That clean run is only the union of the shard's witness lists in one short session, so an order-dependent witness can fail it while `main` is green under the full lists | The pass is void and its mutants run cold, and the summary names the failing witness. The cold pass's own clean run, over the shard's full test lists, stays the real baseline, and a red one fails the job as today. |
| The costs file is lost | No witnesses | Every mutant runs cold, as today. Safe and slower. |

### Negative controls
A witness pass expects every mutant to die. So a fault that makes runs fail for no reason looks
exactly like success there. GM-10's fault had two parts. In run 41665692646, against a clean replay
of the same commit (the progress lines in `tests/fixtures/`), the survivor count was close to
normal up to mutant 2,691 (394 against 408), then flat at 394 up to mutant 4,302, a window of 1,611
mutants (20.8% of the run) where the clean replay found 278 survivors. After the window the run
found 70 survivors where the clean replay found 215, so about two in three survivors there still
read as killed. The sweep's other guards cannot see either part in this pass: the drift check
compares only last sweep's survivors, which run cold; the flat-stretch check needs 640 mutants in a
row, and a cold pass of about 117 mutants per shard can never reach that; and the audit of about
500 would catch any one flipped mutant about 6.5% of the time.

**Rule 3 does not settle it.** Rule 3 checks each mutant on its own: its log line has to name the
failing test. If every GM-10 false kill had ended with no named failure (a crash, a worker error,
an exit code with no failing test report), rule 3 would catch windows and partial tails alike, and
the controls would only be a backstop. That cannot be shown. The only record of the fault is the
progress lines, which count verdicts and keep no exit code or failing test, and GM-38 records that
its trigger is a guess no public run shows. A false kill from state one run leaves for the next,
such as a stray process or a busy machine, is an ordinary failing test with a name. So the controls
are sized to catch the fault themselves, by density.

So each witness pass carries **negative controls**. Planned:

- **Where they run.** A control is a last-sweep survivor of a function that has witnesses in the
  pass, in an unchanged function where the plan can find one. It runs in the witness pass against
  that function's cut-down test list, the same shape of run as the witness mutants it guards.
- **No borrowing.** A survivor of a function with no witnesses has an empty test list in the
  cut-down stats, so mutmut would score it "no tests", never survived. Giving it its full test list
  instead would make it a different shape of run, at a full survivor's cost. So a control always
  comes from a function with witnesses, and a stretch of the order no control can cover is handled
  below instead.
- **Where they sit, exactly.** mutmut submits a pass's mutants in a stable sort by
  `estimated_worst_case_time`, which is per function (the sum of its tests' clean durations in the
  pass's stats), over its own file and key order. So within a function's group the order is file
  order, and a control's place is fixed by its function and its key. The shard computes that exact
  order on its own runner, right before the pass, with mutmut's own functions on its own tree and
  the pass's stats, and a test pins that computation against mutmut 3.8.1's sort. Then:
  - the first and the last mutant in the order must be controls;
  - no run of 50 or more witness mutants in a row may lack a control;
  - witness mutants that no placement covers (before the first control, after the last, or in a
    gap no available survivor can fill) leave the pass and run cold.

  Parallel workers blur the order a little, but a fault in time still covers a stretch of it.
- **What that catches.** Any window of 50 or more consecutive witness mutants that all fail holds
  a control. GM-10's window, 20.8% of a run, is about 160 mutants of a shard's witness pass of
  about 775 (7,746 kills over 10 shards), so it holds at least 3. A partial fault that fails two in
  three runs, as after GM-10's window, meets about 6 controls in a tail of that run's share (44%,
  about 340 mutants), and misses all of them with chance about (1/3)^6, near 0.1%, per shard.
  What it does not catch: a partial fault that starts after the second-to-last control meets only
  the last one, so a two-in-three fault there escapes 1 time in 3, for up to 49 witness mutants.
  That case is left to the audit and the daily cold sweep.
- **What it costs.** About 17 controls per shard (16 gaps of at most 49 in about 775). Each runs its function's cut-down list in full,
  since a survivor never stops early, so it costs at most a survivor's cold run: about 3.7 s on
  average in run 46312995193 (about 71 core-minutes over about 1,150 mutants). That is up to about
  1 core-minute per shard and up to about 10 across 10 shards, against a killed row of 30.6 to 39.9
  core-minutes in all, which bounds any saving. Step 3 counts it in its go-or-no-go measure. It also needs about 170 last-sweep
  survivors in functions with witnesses; where they run short, more witness mutants go cold.
- **What a control's verdict means.** Each control must come back survived. If any does not, the
  whole pass is void: none of its verdicts count, every one of its mutants runs in the cold pass,
  and the job summary names the control. A control killed for a real reason, such as a new test,
  costs a void pass, never a wrong verdict. A pass with no possible control at all is not run, and
  its mutants run cold.
- The controls are survivors, so they run cold anyway. Their witness-pass verdicts are cleared
  before the cold pass, which gives each its one real verdict.

### Recording the witness
Built (rollout step 2). A `pytest_runtest_logreport` hook in `tests/conftest.py` keeps the first
report that failed, in any phase (setup, call or teardown):

- It records only while a mutant is active (`MUTANT_UNDER_TEST` names a mutant), never in the clean
  run, the stats run or the forced-fail run.
- It resets at the start of every pytest session. mutmut forks every mutant's run from its main
  process, which has already run the forced-fail session; without the reset, that session's failing
  test would be inherited by every fork.
- Its record joins the hang guard's line for that run, with a tag naming the pass, set by the shard
  step:

```json
{"mutant": "...", "pass": "witness", "stopped": null, "closest": {...}, "failed": {"test": "tests/test_x.py::test_y", "when": "call", "secs": 0.41}}
```

`failed` is `null` for a run where no test failed. Because the run stops at the first failure
(`-x`), it is the test that killed the mutant. The merge job's existing check that every mutant
that ran tests left a line covers it too, and the merge job joins each killed mutant's verdict to
its `failed.test`.

### Where it runs: inside the shards
Planned. Each shard runs mutmut up to twice, at the same commit, on the plan's mutated tree:

1. **The witness pass.** `mutmut run <the shard's witness mutants and controls>` with a stats file
   the plan made for this pass, and checked against the hash the plan records for it, as the full
   stats are today, in which each function's test list is cut down to the witnesses of
   that function's killed mutants that still reach it. `duration_by_test` stays whole, so the hang
   guard and mutmut's own test list checks see the same tests as the plan.
2. **The cold pass.** The plan's full stats are put back (and checked against the plan's hash, as
   today), the misses' and the controls' verdicts are cleared, and
   `mutmut run <the shard's cold mutants, the controls and the misses>` runs as today.

`mutmut run` with no names tests every mutant. So a pass whose name list is empty is skipped, never
run, and a test pins that for both passes.

Each mutant still gets exactly one counted verdict, from the shard it was assigned to, so the merge
keeps its rules. The shard also stamps which of its mutants were proved in the witness pass, with
each one's witness and time, and whether its controls held.

mutmut picks tests per function, so a mutant in the witness pass runs against the witnesses of
every killed mutant of its function, fastest first. Any of them that fails is a valid proof, by the
same argument, and the shard records whichever one did. The cost is that a mutant may run other
witnesses before its own; step 1 records how many witnesses each function has.

Four checks need to know about the two passes:

- the flat-stretch check (`scripts/check_mutmut_progress.py`) reads only the cold pass's log;
- `check-stats` checks each pass's stats file against the hash the plan records for that pass,
  before the pass runs. mutmut quietly collects its own stats when the file it finds is unreadable,
  and a witness pass that did that would run full test lists: still sound, since a kill by a test
  outside the witness list is a miss, but the saving would be lost with no signal;
- `check-run` reads each pass's log, so a pass that added or removed test names, or did not finish,
  fails as it does today;
- the hang-guard check accepts two lines for a miss or a control, told apart by their pass tag.

### The plan and the costs
The plan gives each killed mutant with a usable witness the stage `witness`, and every other mutant
the stage `cold`. A killed mutant whose last cold time is above the time limit its witness pass
would give it goes to `cold` too. A witness mutant's cost in the plan is its measured witness cost
when it has one, and otherwise its witness's clean duration plus mutmut's per-mutant overhead,
which step 3 measures. Each witness mutant also counts the last sweep's miss rate times its cold
cost, so a shard with a burst of misses still fits. The shards are then packed as today, longest
first onto the least loaded shard.

### The costs file
Planned, as costs format 3. Each mutant's entry keeps its cold `seconds`, `class` and `hash`, and a
killed mutant also gets `witness` (a test ID) and `witness_seconds`. The plan reads format 2 as
well: a format-2 file gives costs and classes with no witnesses, so its first sweep runs every
mutant cold. Two rules differ from the cost and class:

- **A witness survives a change to its function.** The class and the cold cost carry over only
  while the function's hash matches, as today. The witness carries over by name alone, because a
  witness is only a hint and the proof is made at `C'`. Dropping it would lose the witness exactly
  where a change makes a re-test likely.
- **A witness survives a pending sweep.** A mutant that ends a sweep pending keeps its previous
  witness, so the next sweep can still try it.

A sweep that fails any check saves no costs, as today. So a witness that a failed audit caught is
still in the last saved file, and the next push may try it again. Each later sweep's audit, and the
daily cold sweep, check it again.

### When survivors and timeouts are re-tested

**Before GM-70.** Every mutant that is not a killed mutant with a usable witness runs cold, on
every sweep: survivors, timeouts, no-tests mutants, new mutants and anything else mutmut reports.
A sweep runs when the workflow's scope step finds a change to `gdmutant/`, `tests/`, `corpus/`,
`pyproject.toml` or `uv.lock`, and on every scheduled or manual run, as today. Nothing about a
survivor is reused.

**After GM-70.** GM-70 records a trace for each mutant and test pair: what that test ran with the
mutant active. A survivor's verdict may then be kept only when its own pairs are all outside the
affected set: no covering test touched the changed code, no covering test changed, the set of
covering tests is the same, and nothing the trace cannot follow (a subprocess, a file read, an
environment value) changed. Otherwise it runs cold against every covering test. GM-70's own ADR
decides how a trace is recorded and what counts as touching a change. This ADR sets three limits
on it:

- **A timeout is never reused.** It is left out of the score, so a survivor kept as a timeout
  would raise it (ADR-0023). Today that is about 15.0 core-minutes for 20 timeouts (run 46374266097); GM-51's budget of at most 3 timeouts would make it cheap, but it is not met yet.
- **A kill outside the affected set may be kept without running its witness,** since its witness's
  pair is unchanged. A kill inside it is re-proved by its witness as above.
- **A verdict GM-70 cannot re-prove within the push's budget is pending,** never its old verdict.

**Scheduled and manual sweeps stay cold.** Planned. The daily scheduled sweep and a manual dispatch
run every mutant cold, with no witness pass. That keeps a full cold result at least once a day, and
it is the complete audit: when the scheduled sweep's commit already had a push sweep with a witness
pass, the two are compared mutant by mutant. A mutant the push sweep scored killed by its witness
that the cold sweep scores survived fails the scheduled run, which names it, the same rule as the
drift check (2026-11-30, option (c)). A cold verdict of killed, timeout or a crash (mutmut's
"segfault" or "suspicious") counts as agreement, the same verdicts the drift rule groups together.

### Pending
**What it is.** A mutant the plan defers to a later stage, or that a stage could not re-prove in
the time it had. It has no verdict from this sweep, and it is never shown with an older one. The
merge already keeps a deferred mutant "not checked" (mutmut's name for no verdict), and the summary
already counts it ([#423](https://github.com/kphutt/gdmutant/pull/423)).

With witnesses alone, nothing is pending: every miss runs cold in the same shard. Pending first
becomes real when a stage defers work to stay inside a budget, which is GM-70's case.

**How it is shown.** The job summary prints the pending count, with the first names, beside the
score. A pending mutant is listed as pending, never as killed, survived or timed out.

**How it is scored, and why pending never inflates the score.** The score
`scripts/check_mutmut_stats.py` printed before step 1 is killed / (killed + survived). A "not
checked" mutant falls out of both counts. That is harmless only while nothing is pending: if the
pending mutants include survivors, leaving them out raises the score. So, built in step 1, before
anything can be pending:

- the score counts each pending mutant as not killed: killed / (killed + survived + pending);
- that number is printed as a lower bound ("at least"), with the pending count beside it;
- it equals today's score when nothing is pending, so a sweep with no pending mutant reads exactly
  as before;
- the drift check skips a pending mutant, as it already does for a deferred one;
- no number is copied into the notes, the README or a badge while anything is pending.

**One case that can raise a push sweep's score a little.** A witness kill whose cold run would have
ended as a timeout or a crash (a faster test that is not a witness hangs or brings the run down
with the mutant active) is scored killed by the push sweep, while a cold sweep at the same commit
leaves it out of the score, as `scripts/check_mutmut_stats.py` scores only killed and survived.
Each such mutant adds one kill to roughly 8,800 scored mutants, which raises a score of 88 to 89%
(about 7,746 kills in run 46312995193) by about 0.001 percentage points; 20 of them, as many as the
latest cold sweep's timeouts and crashes in all (run 46374266097: 20 timeouts, and no "segfault" or
"suspicious" in its `mutmut-cicd-stats.json`), would add about 0.03. The daily cold comparison
counts these cases at every commit it shares with a push sweep and prints the count, so the gap is
measured, not assumed. The scheduled cold sweep's score stays the reference.

### The audit
Planned. A kill proved by a witness is compared with nothing else in its own sweep. So the merge job
re-tests a sample of them cold, in the same fresh-process mutmut run as the drift re-test: about
500 per sweep to start, picked at random with the commit as the seed so a re-run picks the same
ones. At about 0.31 s per kill that is about 2.6 core-minutes, well under a minute on the merge
job's 4 cores. The re-test's verdicts mean:

- **Killed, timeout or a crash (mutmut's "segfault" or "suspicious"):** agreement. A cold run may
  reach a faster test first that hangs or brings the run down.
- **Survived:** the sweep scored a kill that a fresh cold run did not repeat. It fails the job, by
  the same rule as the drift check (2026-11-30, option (c)). Whether such a mutant is quarantined
  instead of failing every sweep is decided: it fails, until the test is deterministic. See the
  rule in [Running it](../mutation-testing.md#running-it) that begins "A kill that only happens
  under load fails every sweep".

### What a push costs
Measured in step 3 (see [Step 3's measurement](#step-3s-measurement-no-go)). Before that, what the
data bounded, from
[What the one measurement says](#what-the-one-measurement-says-and-does-not):

- The most a witness pass can save is the time of the passing tests mutmut runs before each
  witness. The fork, pytest's start and its collection stay, and they are most of a typical kill.
- The whole killed row is 30.6 to 39.9 core-minutes, about a minute of wall time per shard. The
  saving is a part of that, minus the second mutmut pass's own start, its clean run of the
  witnesses and its forced-fail check, which has not been measured.
- Survivors (about 71 core-minutes in run 46312995193) still run cold until GM-70.

So witnesses alone cannot bring a push near the 5-minute typical-push budget in the notes, and the
saving may not repay the second pass. Step 3's thresholds decided it: no-go.

## Step 3's measurement: no-go
Measured 2026-11-30 on three sweeps of the branch `gm69-witness-measure` at commit `3538a2e`,
dispatched with `gh workflow run Mutation`. That branch's workflow changes are not merged. Each
shard ran its cold pass exactly as `main` does and uploaded its results first. Then, in its own copy
of the plan's tree, it ran the shape step 4 would build and timed it: the witness pass on every
last-sweep kill with a usable witness, with negative controls placed in mutmut's own computed order
(first and last place, at most 49 witness mutants between two controls), then the cold pass on
everything that was not a hit. No verdict from that second shape was scored.

| | Run 46450756140 | Run 46454480790 | Run 46458106322 |
|---|---|---|---|
| Witnesses recorded at | `d22a3f2` (main) | `3538a2e` (run 1) | `3538a2e` (run 2) |
| Witness mutants tried | 7,474 | 7,424 | 7,342 |
| Hits | 7,472 (99.97%) | 7,423 (99.99%) | 7,340 (99.97%) |
| Hits whose cold verdict was killed | all | all | all |
| Controls that survived | 204 of 204 | 203 of 203 | 203 of 203 |
| Void passes | 0 | 0 | 0 |
| Witness mutants left out (no control could cover them) | 296 | 345 | 428 |
| The same kills, cold | 42.76 core-min | 49.78 core-min | 41.37 core-min |
| Witness pass, its mutants only | 25.14 (58.8%) | 29.63 (59.5%) | 24.31 (58.8%) |
| Witness pass with its controls and its start (wall times 4 cores) | 37.23 (87.1%) | 43.28 (86.9%) | 35.79 (86.5%) |
| Median hit, witness run against cold run | 0.166 s against 0.266 s | 0.204 s against 0.313 s | 0.164 s against 0.263 s |
| Sweep wall time, cold | 824.0 s | 759.0 s | 715.0 s |
| Sweep wall time, both passes | 800.3 s | 729.8 s | 681.9 s |
| Saving | 23.7 s | 29.2 s | 33.1 s |

Both thresholds missed:

- **Core-minutes:** 58.8% to 59.5% of the same kills' cold core-minutes counting only the witness
  pass's mutants, and 86.5% to 87.1% with its controls and its start, against a bar of at most 20%.
- **Wall time:** a median saving of 29.2 s over the 3 paired runs, against at least 1 minute.

**Why.** A witness run is still a forked mutmut run of pytest. The fork, pytest's start and its
collection stay, and they are most of a kill's time, as
[What the one measurement says](#what-the-one-measurement-says-and-does-not) predicted. So a hit
costs about 60% of its cold run, not 20%. The second pass then pays its own start before any
mutant (listing the tests, the clean run of the witnesses and the forced-fail check: 11 to 23 s per
shard, and 45 to 100 s for the whole witness pass), and the controls run on top. Per shard, both
passes together saved 10 to 37 s.

**How the figures were taken.** The core-minutes are mutmut's own per-mutant times
(`durations_by_key`) from the witness pass and from the scored cold pass of the same sweep; a pass's
start is counted as its wall time times the runner's 4 cores. A shard's cold time is its job less
the measurement's own steps, and its two-pass time replaces its cold pass with the measured witness
pass and reduced cold pass; the plan, the merge and each runner's setup are shared. The shards were
packed by cold costs, not repacked for witness costs as step 4's plan would; the core-minute
threshold fails whatever the packing. The witness mutants no control could cover (296, 345 and
428, 3.8% to 5.5% of the witness mutants) are left out of both sides of the core-minute ratio. That
cannot flip the verdict: counting their cold time in the denominator at no witness cost would bring
the ratio down only to 55.2% to 56.0%, and counting it on both sides would raise it to 60.7% to
61.9%, against a bar of 20%. Each sweep's witnesses were recorded at the same or nearly the
same code, so the hit rates are close to the best a push could get; a real push would miss more,
which only adds cost. Every hit's cold verdict was killed, no control was killed, and the reduced
cold pass agreed with the scored cold pass on every mutant both ran. The measurement code is
`scripts/witness_measure.py` on that branch.

## Decisions

- 2026-11-30 — step 3: no-go; steps 4 and 5 are not built — data: runs 46450756140, 46454480790 and
  46458106322 → the witness pass cost 58.8% to 59.5% of the same kills' cold core-minutes (86.5% to
  87.1% with its controls and its start), against a bar of at most 20%, and the median wall saving
  over the 3 paired runs was 29.2 s, against at least 1 minute.
- 2026-11-30 — no clean run of each witness alone, unmutated — judgment call: the negative controls
  run in the same short runs as the witnesses, so they check the real setup, at no extra pytest
  start per witness. They cover only the functions they are drawn from; a witness that fails
  unmutated in its own function's short run is left to the audit and the daily cold comparison.
- 2026-11-30 — audit about 500 witness-proved kills per sweep, in the drift re-test's mutmut run;
  step 3 compares every hit once, and the daily cold sweep is the complete audit — judgment call:
  50 would catch any one flipped mutant about 0.65% of the time (n=7,746 kills, run 46312995193).
- 2026-11-30 — no cap on witnesses per function in version 1; step 1 records the per-function count,
  and a cap by summed clean duration follows only if the tail is bad — judgment call, no data yet.
- 2026-11-30 — keep the 5-minute typical-push budget; a single-job fast path belongs in GM-70's ADR —
  data: the fixed chain of `mutation.yml` is already 9.5 minutes as configured (plan 6, shard
  overhead 1.5, merge 2, from `MUTATION_PLAN_MINUTES`, `MUTATION_SHARD_OVERHEAD_MINUTES` and
  `MUTATION_MERGE_MINUTES`; 9.2 to 9.4 measured in run 46387726905), so no reuse rule reaches 5
  minutes with this job shape.
- 2026-11-30 — negative controls sized by density (first and last place in the exact computed
  order, then at most 49 witness mutants between two controls, never borrowed), not left to rule 3 — data:
  GM-10's only record is progress lines (`tests/fixtures/mutmut_progress_faulty_run_41665692646.txt`
  against the clean replay's): a window of 1,611 mutants, 20.8% of the run, then 70 survivors where
  the clean replay found 215. No exit code or failing test of a false kill was recorded, so rule 3
  cannot be shown to catch it. At most 49 between controls puts at least 3 controls in a GM-10-sized window of a shard's
  pass of about 775, at most about 1 core-minute per shard. A borrowed control from a function with
  no witnesses would score "no tests" and void every pass.

- 2026-11-30 — step 2: `witness_seconds` is the pytest duration of the witness's failing phase in
  the cold run that recorded it — judgment call: nothing measures a witness run's cost before step
  3, and step 4's plan may replace it with a measured witness cost.
- 2026-11-30 — step 2: the pass tag is `GDMUTANT_SWEEP_PASS`, set to `cold` by the shard step, and
  `null` in a line from any other run — judgment call. A line is still written only where the hang
  guard is on, so the drift re-test (`GDMUTANT_HANG_GUARD=0`) records no witness.
- 2026-11-30 — step 2: the merge job's guard step fails a sweep whose kills named no witness at all,
  and only prints the share otherwise; the 99% of step 2's Done when is read from a sweep, not
  gated — judgment call: a kill by pytest's internal error (exit 3) or a collection error names no
  test, so a per-kill gate would fail sound sweeps, while none at all means the hook did not run.
- 2026-11-30 — step 2: the session reset also clears the hang guard's closest call; the costs file
  records a witness only from this sweep's kills, and the carry-over rules of
  [The costs file](#the-costs-file) wait for step 4, the first step whose plan reads a witness —
  judgment call: no plan reads one before then, and nothing is pending.
- 2026-11-30 — step 1: a pending mutant is one whose exit code is `None` in the merged `.meta`
  files (mutmut's "not checked"), and both `check_mutmut_stats.py`'s score and the merge summary
  count it with one function, `pending_mutants` in `scripts/mutmut_shards.py`; the summary names
  the first 10 — judgment call: the merge fails unless every scheduled mutant has a verdict, so in
  a sweep only a deferred mutant is left without one, and a partial local run that leaves more is
  scored lower, never higher. Not mutmut's `total` less the stats file's buckets: mutmut 3.8.1
  adds a mutant its type check caught (exit 37) to `total` but writes no bucket for it, so that
  subtraction would score a caught mutant as pending.
- 2026-11-30 — step 1: `check_mutmut_stats.py` reads the `.meta` files in the stats file's own
  directory, and when they hold a different number of mutants than the stats file's `total`
  (none at all included), it prints no score and fails, rather than printing the score marked
  unverified — judgment call: mutmut's `total` is the number of mutants in those files, so a
  mismatch means the results are missing, half written or another tree's, and a pending count
  read from them may be too low, so the score may be too high. A failed step also saves no costs,
  the same as any other failed check, and a printed number marked unverified could still be copied
  into the notes. Run 46432870391's files hold 8,951 mutants, its `total`.

## Alternatives considered

- **Keep mutmut's own cache, or any reuse rule that follows code instead of runs.** mutmut 3.8.1
  re-tests only mutants in functions whose source changed, and has a watched-file list for
  everything else. That keeps a kill or a survival that a change elsewhere flipped, which is why
  #413's cache was dropped. Of the six rules speed.md replayed, the only sound one re-tested 98%.
- **Keep a kill when its witness's test file did not change.** The code the test runs may have
  changed, so the old failure says nothing about `C'`. A witness has to be re-run, not looked up.
- **Witnesses for survivors.** A survival is a claim about every covering test, so one test
  cannot re-prove it.
- **Key the witness by its function's hash, like the cost.** Safe, but it throws the hint away for
  exactly the mutants a change makes worth re-testing, and soundness does not need it.
- **Trust the witness pass with no negative controls.** A fault that fails every run is
  indistinguishable from success in a pass that expects every mutant to die.
- **Run each witness alone, unmutated, before the pass.** Decided against (see Decisions).
- **A separate witness job before the shards.** It needs its own runner setup (1.2 to 1.4 minutes
  measured per shard in run 46387726905, 1.5 as configured) and a second plan for its misses, in series with the shards. Inside the
  shards, a miss runs where its witness ran, and the merge keeps its one-verdict rule.
- **Run the misses in the merge job, as the drift re-test does.** One runner would hold every miss,
  and a change to a function many tests reach can turn hundreds of witnesses into misses at once.
- **A runner of our own that runs one test per mutant.** It would give each mutant only its own
  witness, but it would also rebuild mutmut's forking, time limits and exit codes beside mutmut's.
  A cut-down stats file keeps the stock `mutmut run` that every shard relies on.
- **Score pending mutants by their old verdict, marked stale.** That shows a number no run at `C'`
  produced, which is what pending exists to prevent.

## Rollout
Each step is its own pull request, and none changes a verdict until step 4. Steps 1 and 2 are done
and step 3 is measured: it was a no-go, so steps 4 and 5 are not built.

1. **Score pending as not killed.** `check_mutmut_stats.py` counts pending mutants in the
   denominator and says "at least" when any are pending. It can land first, since nothing is
   pending yet. Done when: a test with one pending survivor shows the printed score is lower than
   the score with that mutant left out, and a sweep with nothing pending prints the same score as
   before.
2. **Record the witness, use it for nothing.** The conftest hook, its reset and its pass tag; costs
   format 3 with `witness` and `witness_seconds`, read alongside format 2; the merge summary prints
   how many kills named a test and how many witnesses each function has. Done when: a sweep on
   `main` records a witness for at least 99% of its kills and lists the kills with none; a test
   shows a mutant run that fails at its second test records that test, one where nothing fails
   records `null`, and a failure in the forced-fail session is not recorded in a later run.
3. **Measure, then go or no-go, still with no verdict change.** Dispatched runs that, at the same
   commit as an ordinary cold sweep, run the witness pass with its controls on every killed mutant
   and compare every hit with the cold verdict. Go on only if both hold:
   - the witness pass's core-minutes are at most 20% of the same kills' cold core-minutes (GM-69's
     own bar), and
   - the sweep's wall time with both passes, first job start to last job end, is at least 1 minute
     below the cold sweep's, as a median of 3 paired runs at the same commit.

   Done when: `gdmutant-notes.md` records the hit rate, every hit's agreement with its cold verdict,
   both measures, the second pass's extra time per shard, and the go or no-go. A no-go stops the
   work: GM-69 is closed with the numbers or re-scoped, and steps 4 and 5 are not built.

   **Measured 2026-11-30: no-go** (see [Step 3's measurement](#step-3s-measurement-no-go)), and
   step 3 is done once the next backlog sync copies the numbers into the notes.
4. **Not built: step 3 was a no-go.** **Turn the witness pass on for pushes.** The plan's `witness` stage, two passes per shard, the
   negative controls, the four pass-aware checks (with the witness stats hash in the plan), the empty-list skip, the audit, and a summary line with
   the number of kills proved by a repeat. In the same PR, `docs/mutation-testing.md` and the
   header of `.github/workflows/mutation.yml` say what the witness pass is, and a gate fails a push
   sweep whose count of mutants run cold is above a committed number, changed only with a dated
   line that says why, like the suite's launch ratchet. Done when: on 3 pushes to `main`,
   re-proving the kills that witnesses cover costs at most 20% of those kills' full cold cost, the
   median sweep wall time is at least 1 minute below the cold sweeps' at those commits, every
   re-proven kill's cold verdict at the same commit is killed, timeout or a crash, a replay of GM-10's two
   parts in a witness pass's computed order voids the pass each time (controls placed at the rule's
   maximum spacing of 49, an all-fail window of 50 witness mutants that starts just after one
   control, an all-fail fault from after the second-to-last control on, and a fault that fails two
   in three runs over the pass's last 44%, about 340 witness mutants, as after GM-10's window), a
   witness pass
   whose clean run fails is voided and its mutants run cold, and the summary prints how many kills were proved by a repeat
   (GM-69's Done when, plus the wall time; its "matches a cold run's verdict" is read as killed,
   timeout or a crash, the same agreement the audit and the daily comparison use).
5. **Not built: step 3 was a no-go.** **Keep the cold sweeps, and compare.** Scheduled and manual sweeps skip the witness pass, compare
   with the push sweep at the same commit as described above, and the shard settings
   (`MUTATION_SHARD_OVERHEAD_MINUTES`, `MUTATION_RUNNER_SPREAD`, `MUTATION_TARGET_MINUTES`, and
   `MUTATION_MERGE_MINUTES`, which step 4's audit grows) are
   measured again for both kinds of sweep. Done when: a scheduled sweep at a commit a push already
   swept prints the comparison, a test shows a disagreement fails it and names the mutant, and the
   re-measured settings are committed with the runs they came from.

### Risks
- **The saving is too small.** Most of a kill's time is the fork and pytest's start, which a
  witness run pays too. This is what happened: step 3 measured a hit at about 60% of its cold run,
  and stopped the work.
- **The second pass eats the saving.** A second mutmut start per shard has a fixed cost. This
  happened too: step 3 measured 11 to 23 s of start per shard, out of a saving of 10 to 37 s.
- **Flaky or order-dependent witnesses.** Both give false kills, the same way they do in a cold
  sweep. The controls, the audit and the daily cold sweep are the checks. A failed control voids
  its shard's pass (next item), and a kill the audit or the cold sweep does not repeat fails the
  sweep (see the audit paragraph).
- **A control is killed for a real reason.** A new test can kill a last-sweep survivor, which voids
  that shard's pass. Correct, but slow; the summary names the control so it is easy to see.
- **mutmut changes.** An upgrade can rename mutants, change the test order or record killing tests
  itself. Renamed mutants are misses. A recorded killing test from mutmut would replace the
  conftest hook.

## When to revisit
- Met 2026-11-30: step 3 measured a cost that missed both thresholds (see
  [Step 3's measurement](#step-3s-measurement-no-go)). Revisit the no-go only if the fixed cost of a
  mutant's run (the fork, pytest's start and its collection) falls well below its tests' own time.
- A negative control, an audit or the daily cold comparison finds a kill proved by a witness that a
  cold run does not repeat.
- mutmut starts recording which test killed a mutant, or lets a run choose its tests per mutant.
- GM-70's ADR is written: its affected set changes which kills need a witness at all.
