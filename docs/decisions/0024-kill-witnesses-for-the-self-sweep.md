---
type: decision
status: active
created: 2026-11-30
---

# Kill witnesses for gdmutant's own mutmut sweep

## Status
Proposed. This is a design for review, and nothing in it is built yet. Every step under
[Rollout](#rollout) is planned work (GM-69 in [`gdmutant-backlog.md`](../../gdmutant-backlog.md)),
and each one lands as its own pull request.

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

[speed.md](../speed.md) splits one cold sweep by verdict (CI run 46312995193, 8,919 mutants, one
4-core runner, 147.7 core-minutes of mutant time, the figure
[ADR-0023](0023-a-per-test-hang-guard-for-the-self-sweep.md) uses):

| Verdict | Mutants | Share of the time | Core-minutes |
|---|---|---|---|
| Killed | 7,746 | 27.0% | about 39.9 |
| Timeout | 23 | 24.8% | 36.7 |
| Everything else, nearly all survivors | about 1,150 | about 48% | about 71 |

The timeout row has since been cut by the per-test hang guard (15.0 core-minutes for 20 timeouts in
run 46374266097) and is GM-51's work. This ADR is about the killed row, and sets the rules the
survivor row will follow once GM-70 exists.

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

So a kill can be re-proved cheaply at the new commit by running one test, the one that killed it
last time. That test is the mutant's **kill witness**. A survival cannot be re-proved that way, and
needs GM-70's affected set.

speed.md's one-off check on 500 killed mutants from run 46312995193 (n=500) re-ran each one's
covering tests fastest first: all 500 were killed again, the killing test was the first one run for
37% of them, and the time to the kill was about 15% of what mutmut had recorded for that mutant.
That was an analysis run, not a built feature, and it used fastest-first order, not a remembered
witness.

### What mutmut 3.8.1 records, and what it does not
Read from the mutmut 3.8.1 source that `uv.lock` pins:

- **It does not record which test killed a mutant.** A worker sends back only the mutant's name and
  its exit code (`mutmut/workers/isolation.py`), and the `.meta` files keep only
  `exit_code_by_key` and `durations_by_key`. The run loop in `mutmut/__main__.py` carries a TODO
  that says as much: getting "information on which tests killed mutants" is not done.
- **It stops at the first failure.** Each mutant runs as `pytest -x -q -p no:randomly <tests>`
  (`mutmut/runners/harness.py`), so the run ends at the first failing test, and that test is the
  one that killed it.
- **It picks the tests per function, not per mutant.** The tests come from
  `tests_by_mangled_function_name` in `mutants/mutmut-stats.json`: every test that reached the
  mutant's function in the stats run.
- **Their order is not chosen.** mutmut builds the list from a Python set, so the order is not by
  speed or history and can differ from one mutmut process to the next. The first failing test is
  the first one in that order to fail, not the cheapest.
- **Its per-mutant time limit comes from the same list:** `(sum of those tests' clean seconds + 1)
  * 15`, with the hang guard of ADR-0023 adding an earlier per-test stop.

So the witness has to be recorded by the suite itself. The place is already there: inside a
mutant's run, `tests/conftest.py` drives the hang guard (`tests/hang_guard.py`), which sees every
test call and writes one line per mutant run to `mutmut-hang-guard.jsonl`. Each shard uploads that
log and the merge job already reads it.

## Decision

### The rule
**History chooses which test to try. The current commit decides the verdict.**

A mutant `m` that the last sweep scored killed, with a recorded witness `w`, is re-proved at the new
commit `C'` by running `w`, and only tests like it, against `m` at `C'`. It is scored killed at
`C'` only when all of these hold at `C'`:

1. `w` is still a test at `C'`, and the plan's own stats run at `C'` says `w` reaches `m`'s function.
2. `w` passed in that run's clean (unmutated) test run, which mutmut runs before any mutant.
3. `w` failed with `m` active, and the run's log line names that failing test.

Anything else is a **miss**: `m` is run cold, against all its covering tests, in the same shard and
the same sweep. A miss costs time, never correctness. A cold run gives the verdict, whatever it is.

### Why a re-run witness that still kills proves the kill
A cold sweep at `C'` scores `m` killed when, with `m` active, some test among `m`'s covering tests
fails, in a run whose clean tests passed. A witness kill gives exactly that: a test that reaches
`m`'s function at `C'` (rule 1), passes unmutated at `C'` (rule 2) and fails with `m` active at
`C'` (rule 3). Run cold, `m`'s run either stops earlier at another failing test, which is also a
kill, or reaches `w`, which fails. Either way the cold verdict is killed.

Every fact the proof uses is observed at `C'`. The old sweep only suggested which test to try. That
is why the proof does not care whether `w`'s code, `m`'s function or anything else changed since:
those change how likely a miss is, not whether a hit is true.

The argument rests on two assumptions about `w`, and a cold sweep rests on the same two:

- **`w` is not flaky:** it fails with `m` active because of `m`, not by chance.
- **`w` does not depend on what ran before it:** it fails the same way in a short run as in the
  longer, differently ordered run a cold sweep would give it.

A cold sweep makes these assumptions too. It accepts any failure in a run of one mutant's tests,
in an order mutmut never chose. The witness run changes which tests share the run, not what counts
as a kill. The cases below say what the design does when one of these assumptions, or the witness
itself, breaks.

### When it breaks, and what the design does

| Case | What can go wrong | What the design does |
|---|---|---|
| A flaky test fails by chance with `m` active | A false kill | The same exposure a cold sweep has. Contained by the audit and the cold sweeps below, and a witness whose kill an audit fails to repeat is dropped from the costs file, so its mutants run cold until a cold run records a new one. |
| A flaky test passes by chance | A miss | `m` runs cold. Costs time only. |
| `w` failed last time only because of what ran before it | A miss, since `w` now runs in a shorter run | `m` runs cold. Costs time only. |
| `w` fails in a short run even unmutated | A false kill, if mutmut's clean run of the shard's witnesses happens to pass | The clean run covers every witness of the shard in one session, which is the same kind of check a cold sweep's clean run gives. Contained by the audit. A clean run of each witness alone is an open question below. |
| `w` was edited since the last sweep | Nothing unsound: the proof uses `w` as it is at `C'` | Run it. A changed witness that still kills is still a proof. |
| `w` was deleted or renamed, or no longer reaches `m`'s function | `w` cannot be run, or a failure would not come from `m` | Rule 1 fails, so `m` runs cold. |
| `m`'s function changed, so the name `m` may now be a different mutation | Nothing unsound: the proof is about the mutant at `C'` | Keep the witness as a hint (see [The costs file](#the-costs-file)). |
| `m` times out, or the hang guard stops it, in the witness run | No proof | A miss: `m` runs cold. A real hang pays its limit twice, once short. |
| The run ends with exit 3 (pytest's internal error) or exit 1 with no failing test named | mutmut would count it a kill, but nothing names a witness | A miss: `m` runs cold. A kill proved by a repeat always names its test. |
| `w` fails in the clean run | The shard's baseline fails | The same as today: a red baseline fails the job, since `main` is meant to be green. |
| The costs file is lost | No witnesses | Every mutant runs cold, as today. Safe and slower. |

### Recording the witness
Planned. Under mutmut's run of one mutant (`MUTANT_UNDER_TEST` names one), a
`pytest_runtest_logreport` hook in `tests/conftest.py` keeps the first report that failed, in any
phase (setup, call or teardown). The hang guard's log line for that run gains one field:

```json
{"mutant": "...", "stopped": null, "closest": {...}, "failed": {"test": "tests/test_x.py::test_y", "when": "call", "secs": 0.41}}
```

`failed` is `null` for a run where no test failed. Because the run stops at the first failure
(`-x`), this is the test that killed the mutant. The line is written when the hang guard writes
its line, so the merge job's check that every mutant that ran tests left a line covers it too. The
merge job then joins each killed mutant's verdict to its `failed.test`.

### Where it runs: inside the shards
Planned. Each shard runs mutmut twice, at the same commit, on the plan's mutated tree:

1. **The witness pass.** `mutmut run <the shard's witness mutants>` with a stats file the plan made
   for this pass, in which each function's test list is cut down to the witnesses of that
   function's killed mutants that still reach it. `duration_by_test` stays whole, so the hang guard
   and mutmut's own test list checks see the same tests as the plan.
2. **The cold pass.** The plan's full stats are put back (and checked against the plan's hash, as
   today), the witness pass's misses get their verdicts cleared, and
   `mutmut run <the shard's cold mutants and the misses>` runs as today.

Each mutant still gets exactly one verdict, from the shard it was assigned to, so the merge keeps
its rules. The shard also stamps which of its mutants were proved in the witness pass, with each
one's witness and time.

mutmut picks tests per function, not per mutant, so a mutant in the witness pass runs against the
witnesses of every killed mutant of its function, not only its own. Any of them that fails is a
valid proof, by the same argument, and the shard records whichever one did. The cost is that a
mutant may run a few other witnesses before its own; the measurement step records how much.

Three checks that read a shard's log need to know about the two passes:

- the flat-stretch check (`scripts/check_mutmut_progress.py`) reads only the cold pass, since a
  witness pass is meant to be all kills, and 640 kills in a row would trip it;
- `check-run` checks each pass against its own stats file;
- the hang-guard check accepts two lines for a miss, one from each pass.

### The plan and the costs
The plan gives each killed mutant with a usable witness the stage `witness`, and every other mutant
the stage `cold`. Its cost in the plan is its measured witness cost when it has one, and otherwise
its witness's clean duration plus mutmut's per-mutant overhead, which the measurement step
measures. A miss rate from the last sweep is added on top: each witness mutant also counts that
share of its cold cost, so a shard with a burst of misses still fits. The shards are then packed
as today, longest first onto the least loaded shard.

### The costs file
Planned, as costs format 3. Each mutant's entry keeps its cold `seconds`, `class` and `hash`, and a
killed mutant also gets `witness` (a test ID) and `witness_seconds`. Two rules differ from the cost
and class:

- **A witness survives a change to its function.** The class and the cold cost carry over only
  while the function's hash matches, as today. The witness carries over by name alone, because a
  witness is only a hint and the proof is made at `C'`. Dropping it would lose the witness exactly
  where a change makes a re-test likely.
- **A witness survives a pending sweep.** A mutant that ends a sweep pending keeps its previous
  witness, so the next sweep can still try it.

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
  would raise it (ADR-0023). Timeouts are few (the budget is at most 3), so this is cheap.
- **A kill outside the affected set may be kept without running its witness,** since its witness's
  pair is unchanged. A kill inside it is re-proved by its witness as above.
- **A verdict GM-70 cannot re-prove within the push's budget is pending,** never its old verdict.

**Scheduled and manual sweeps stay cold.** The daily scheduled sweep and a manual dispatch run
every mutant cold, with no witness pass. That keeps a full cold result at least once a day, and
when the scheduled sweep's commit already had a push sweep, the two are compared verdict by
verdict.

### Pending
**What it is.** A mutant the plan defers to a later stage, or that a stage could not re-prove in
the time it had. It has no verdict from this sweep, and it is never shown with an older one. The
merge already keeps a deferred mutant "not checked" (mutmut's name for no verdict), and the summary
already counts it ([#423](https://github.com/kphutt/gdmutant/pull/423)).

With witnesses alone, nothing is pending: every miss runs cold in the same shard. Pending first
becomes real when a stage defers work to stay inside a budget, which is GM-70's case.

**How it is shown.** The job summary prints the pending count, with the first names, beside the
score. A pending mutant is listed as pending, never as killed, survived or timed out.

**How it is scored, and why it never inflates the score.** The score
`scripts/check_mutmut_stats.py` prints today is killed / (killed + survived). A "not checked"
mutant falls out of both counts. That is harmless only while nothing is pending: if the pending
mutants include survivors, leaving them out raises the score. So, planned, once anything can be
pending:

- the score counts each pending mutant as not killed: killed / (killed + survived + pending);
- that number is printed as a lower bound ("at least"), with the pending count beside it;
- it equals today's score when nothing is pending, so a sweep with no pending mutant reads exactly
  as before;
- the drift check skips a pending mutant, as it already does for a deferred one;
- no number is copied into the notes, the README or a badge while anything is pending.

### The audit
Planned. A kill proved by a witness is compared with nothing else in its own sweep. So the merge job
re-tests a sample of them cold, in a fresh process, with the same machinery as the drift re-test:
a fixed number per sweep (50 to start), picked at random with the commit as the seed so a re-run
picks the same ones. One that survives the cold re-test is a kill the sweep should not have
scored, so it fails the job, by the same rule as the drift check (2026-11-30, option (c)): the
sweep called it killed and a fresh run did not. Whether such a mutant is quarantined instead of
failing every sweep is GM-74's open decision, and this follows whatever GM-74 decides.

### What a push costs, from the measured data
From the cold sweep in the [table above](#what-a-sweep-pays-for-today), if the witness run costs
what the 500-kill sample measured (about 15% of a kill's cold time):

| | Cold, today | With witnesses |
|---|---|---|
| Kills | about 39.9 core-minutes | about 6.0 core-minutes, plus misses run cold |
| Survivors and the rest | about 71 | about 71, until GM-70 |
| Timeouts | 15.0 since the hang guard | 15.0, GM-51's work |

That is about 34 core-minutes less per sweep, roughly a third of a sweep since the hang guard (ADR-0023
measured 102.2 core-minutes for one whole sweep). Spread over 10 normal shards of 4 cores, it is
about a minute off each shard's mutant phase, less the cost of the second mutmut pass (its
collection, the clean run of its witnesses and mutmut's forced-fail check), which has not been
measured.

So witnesses mainly cut runner minutes. On their own they do not bring a push near the 5-minute
typical-push budget in the notes: the survivors still run cold, and the plan job alone takes about
6 minutes (`MUTATION_PLAN_MINUTES`, run 46387726905). The budget needs GM-70 and a cheaper plan
too.

The 15% is an estimate with three gaps: the sample used fastest-first order, not a remembered
witness, so the real hit rate is unmeasured; it was one sweep; and a witness pass also runs other
witnesses of the same function. The measurement step below replaces it with a measured number
before anything changes a verdict.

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
- **A separate witness job before the shards.** It needs its own runner setup (about 1.5 minutes
  measured per shard) and a second plan for its misses, in series with the shards. Inside the
  shards, a miss runs where its witness ran, and the merge keeps its one-verdict rule.
- **Run the misses in the merge job, as the drift re-test does.** One runner would hold every miss,
  and a change to a function many tests reach can turn hundreds of witnesses into misses at once.
- **A runner of our own that runs one test per mutant.** It would give each mutant only its own
  witness, but it would also rebuild mutmut's fork server, time limits and exit codes beside
  mutmut's. A cut-down stats file keeps the stock `mutmut run` that every shard relies on.
- **Fix mutmut's test order** (for example a fixed hash seed), so the witness is repeatable. It does
  not change soundness, and the order would still not be by speed. Left out.
- **Score pending mutants by their old verdict, marked stale.** That shows a number no run at `C'`
  produced, which is what pending exists to prevent.

## Rollout
Each step is its own pull request, and none changes a verdict until the third.

1. **Record the witness, use it for nothing.** The conftest hook and the `failed` field; costs format
   3 with `witness` and `witness_seconds`; the merge summary prints how many kills named a test.
   Done when: a sweep on `main` records a witness for at least 99% of its kills, lists the kills
   with none, and a test shows a mutant run that fails at its second test records that test, and
   one where nothing fails records `null`.
2. **Measure, still with no verdict change.** A dispatched run that, after an ordinary cold sweep,
   runs the witness pass on every killed mutant of the same commit and compares. Done when:
   `gdmutant-notes.md` records the witness hit rate, the witness pass's core-minutes against the
   same kills' cold core-minutes, and the second pass's extra time per shard, for one sweep at the
   same commit and one at the next commit.
3. **Turn the witness pass on for pushes.** The plan's `witness` stage, two passes per shard, the
   three log checks, the audit, and a summary line with the number of kills proved by a repeat.
   Done when: on 3 pushes to `main`, re-proving the kills that witnesses cover costs at most 20% of
   those kills' full cold cost, every re-proven kill matches a cold run's verdict at the same
   commit, and the summary prints how many kills were proved by a repeat (GM-69's Done when).
4. **Score pending as not killed.** `check_mutmut_stats.py` counts pending mutants in the
   denominator and says "at least" when any are pending. It lands before anything can be deferred,
   which is GM-70's first need. Done when: a test with one pending survivor shows the printed score
   is lower than the score with that mutant left out, and a sweep with nothing pending prints the
   same score as before.

### Risks
- **The hit rate is lower than the sample suggests.** The sample re-ran every covering test, fastest
  first; a witness is one recorded test in an order mutmut never chose. Step 2 measures it before
  step 3 turns it on, and a low hit rate shows as misses, which cost time, not correctness.
- **The second pass eats the saving.** A second mutmut start per shard has a fixed cost. Step 2
  measures it; if it is larger than the saving on a typical shard, witness mutants get shards of
  their own instead.
- **Flaky or order-dependent witnesses.** Both give false kills, the same way they do in a cold
  sweep. The audit and the daily cold sweep are the checks, and GM-74 decides what a failed one
  does.
- **A witness pass makes a slow kill a timeout.** The cut-down test list gives a smaller mutmut time
  limit. A kill that now times out is a miss and runs cold: slower, not wrong.
- **mutmut changes.** An upgrade can rename mutants or record killing tests itself. Renamed mutants
  are misses. A recorded killing test from mutmut would replace the conftest hook.

## Open questions
- Should each witness be run alone and unmutated once per sweep, so a test that fails only in a
  short run cannot fake a kill? It closes a gap a cold sweep also has, at the cost of one short
  pytest run per distinct witness.
- How large should the audit be? 50 per sweep is a starting guess, not a measured number.
- When mutants of one function have several witnesses, is running all of them per mutant cheap
  enough, or should the plan cap them?
- The 5-minute typical-push budget is below the plan job's measured 6 minutes. Does that budget
  need a cheaper plan, a different budget, or both?

## When to revisit
- Step 2 measures a hit rate or a cost that makes the witness pass slower than running those kills
  cold.
- An audit or the daily cold comparison finds a kill proved by a witness that a cold run does not
  repeat.
- mutmut starts recording which test killed a mutant, or lets a run choose its tests per mutant.
- GM-70's ADR is written: its affected set changes which kills need a witness at all.
