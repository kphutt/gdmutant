---
type: decision
status: active
created: 2026-11-29
---

# A per-test hang guard for gdmutant's own mutmut sweep

## Status
Accepted. Inside mutmut's run of one mutant, each test call gets a time limit sized from that
test's own clean duration. A call that passes it ends the run with mutmut's timeout status. Two
tests whose command sleeps for a minute now also assert that the command was stopped in time.

This is about the self sweep only: mutmut mutating gdmutant's Python source. gdmutant's own
per-mutant budget for GDScript projects is [ADR-0020](0020-a-measured-time-budget-and-a-confirmed-timeout.md),
and nothing here changes it.

## Context

### How mutmut times a mutant
mutmut 3.8.1 gives each mutant one wall-clock limit for all of its covering tests together:
`(their clean seconds + timeout_constant) * timeout_multiplier`, which is `(sum + 1) * 15` by
default, with a CPU limit at twice that. The limit grows with how many tests reach a function, not
with how long the test that hangs would take.

### What timed out
The cold reference sweep (CI run 46312995193, 8,919 mutants, one 4-core runner) recorded 23
timeouts, which took 36.7 core-minutes, a quarter of the sweep's 147.7. Every one was diagnosed
from the sweep's results and the mutated source, and the pool group was reproduced test by test.

| Group | Mutants | Each took | Why it does not end |
|---|---|---|---|
| A line splitter that never shrinks the line | `_StreamTail._feed` 59 (`keep = None`) | 699 s | A loop that never ends: the overlap cut keeps all 4,000 characters, so a long line stays long and the reader thread spins. 198 tests reach `_feed` (45.4 s clean), so mutmut allowed it 696 s. |
| The pool's end-of-work signal is lost | `_run_pool` 52, 59, 124 | 82 to 84 s | No end marker reaches the workers (the feeder has no target, `range(None)` raises, or `put` without its item raises before the first marker), so the workers poll an empty queue for good. |
| The pool's join retries for good | `_run_pool` 4, 125, 149, 154, 157, 158 | 82 to 84 s | `_join_workers` catches every exception and tries again. A `None` where the stop event, the thread list or a thread should be raises on every try, so it never leaves the loop. |
| Workers are never told to stop | `_run_pool` 69, 156, 159, 162; `_join_workers` 4 | 81 to 85 s | On an error or a Ctrl-C the workers are not stopped (the stop flag is never passed, or `work.get` blocks with no timeout), and the join waits for workers that wait for work. |
| A bounded wait whose bound was removed | `_wait_for_load_capacity` 3 (`or`), 4 | 34 s, 35 s | 3 polls forever. 4 polls while the load is low, for the full 30 s cap, so it is slow and finite, and its test fails once the wait ends. |
| A survivor timed out by a test's own wait | `with_setting` 29, 30, 32; `_wait_for_load_capacity` 6 | 26 to 28 s | None of these changes behavior (`split("=", 2)[0]` is `split("=", 1)[0]`). A covering test waited on the machine's real load average for up to 30 s, longer than mutmut's 16 to 18 s limit for these functions. `main` has since made that test independent of the load (#420), so these four are expected to survive now. |

The last group is the danger this decision has to avoid, already happening without it: a survivor
recorded as a timeout, which mutmut scores as detected.

## Decision

### The limit
Under mutmut's run of a mutant (`MUTANT_UNDER_TEST` names one), `tests/conftest.py` times each test
call against `30 s + 5 x` that test's clean call duration, read from the `duration_by_test` mutmut
records in its stats run. A call past its limit writes every thread's stack and a log line next to
mutmut's stats, then exits with status 36, which mutmut records as a timeout. A test mutmut has no
clean duration for, and every run that is not a mutant's, is left exactly as before. The limit is
an extra, earlier stop: mutmut's own limit still applies, so no mutant runs longer than it did.

It is in `tests/` rather than in mutmut's settings because mutmut has no per-test limit, and a
lower `timeout_multiplier` would cut every mutant's limit by the same share (see below).

### Why it cannot inflate the score
A timeout counts as detected, the same as a kill, so the only verdict this can get wrong is a
survivor recorded as a timeout. That needs a test that passes under the mutant but takes longer
than its limit. Three things rule that out or show it:

1. The limit only ever adds a stop to a test that is still running at its limit. A test that ends
   earlier is untouched, so kills, survivors and "no tests" verdicts from runs under the limit stay
   what they were.
2. A test's limit is never below 30 s, and the suite's own waits are bounded below that. In the
   reference sweep every survivor's whole run, all its tests together, took under 47 s except one,
   `_wait_bounded` 34 (157 s), and that one is closed here: two tests start a command that sleeps a
   minute with a timeout of 1 or 2 s, and with the mutant (`process.wait(timeout=None)`) they waited
   the minute out and still passed, because the output readers then timed out instead. Both now
   assert the command was stopped within 30 s, like the other minute-long tests in that file
   already do, so this mutant is killed rather than passing slowly.
3. Every run logs the passing test that came closest to its limit (`mutmut-hang-guard.jsonl`), so a
   sweep shows its margin, not only its verdicts. A closest call near 1 is the sign the limit is
   too tight, before a survivor is misread.

What it measures: per mutant, whether a test was stopped (which, how long it ran, its clean time and
limit), and the closest passing call as a share of its limit.

### What was considered and left out
- **A lower `timeout_multiplier`.** It cuts every mutant's limit by the same share, and the margin
  it leaves is thin: in the reference sweep, survivors ran up to 10.8 times `(sum + 1)` (the load
  wait above) and `_wait_bounded` 34 3.4 times. A multiplier of 4 would have recorded at least one
  more survivor as a timeout, and the 11-minute mutant would still have taken about 3 minutes.
- **A confirmation re-run before a timeout is recorded.** gdmutant does this for GDScript projects
  (ADR-0020), where the budget is a guess about a suite it has not measured. Here a real hang would
  pay its full limit twice, which is the cost this decision exists to cut. The closest-call log is
  the cheaper check on the same risk.
- **pytest-timeout.** Its signal method raises inside the test, so a hang becomes a test failure,
  a kill rather than a timeout, and its thread method exits with a status mutmut reads as a kill
  too. It would also be a new dependency for a few dozen lines.

## Consequences
Measured on two cold sweeps of the same code on one 4-core runner, with the guard off (CI run
46356446500) and on (CI run 46365374571):

| | Guard off | Guard on |
|---|---|---|
| Timeouts | 18 | 22 |
| Core-minutes spent on timeouts | 33.6 | 12.3 |
| Longest single mutant | 732 s (`_StreamTail._feed` 59) | 76 s (`_run_pool` 131, stopped by mutmut's own limit) |
| Core-minutes for the whole sweep | 159.9 | 102.2 |
| Mutmut step, wall clock | 57 min | 37 min |

- The guard stopped 19 runs, every one after about 30 to 35 s, and wrote each one's thread stacks.
  The passing test that came closest to its limit used a third of it (10.0 s of 30.0 s), and 8,512
  of the 8,557 runs that logged a passing test stayed under a tenth.
- Four verdicts changed, none of them a survivor turned detected by the guard alone. Three were
  kills that now end as timeouts sooner (`_wait_bounded` 34 and `run_bounded` 11, whose tests assert
  a stop within 30 s; `_run_pool` 131, a kill in 0.3 s before that this time waited on the runner's
  real load average past mutmut's own limit, with no single test past the guard's). One survivor
  became a timeout: `_run_pool` 69 (`work.get(timeout=None)`), whose stacks show a worker blocked in
  `queue.get` and the join waiting on it. It is a race the mutant opens: it timed out in the
  reference sweep too (84 s) and survived the guard-off sweep in 5 s.
- The timeout count does not fall on its own: a hang is still a timeout, only a shorter one.
- A hang leaves its thread stacks in `mutants/mutmut-hang-guard/`, so the next diagnosis starts
  from where it hung instead of from the mutated source.

## When to revisit
- A sweep's closest call goes above half its limit, or a survivor of an earlier sweep comes back as
  a timeout without stacks that show a hang: raise the floor or the factor.
- mutmut gains a per-test limit of its own.
- A test whose command or wait runs longer than 30 s without asserting how long it took: either
  give it that assertion or raise the floor above its wait.
