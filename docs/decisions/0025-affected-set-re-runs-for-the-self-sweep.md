---
type: decision
status: active
created: 2026-11-30
---

# Affected-set re-runs for gdmutant's own mutmut sweep

## Status
Proposed. Nothing here is built. This is the design for GM-70 in
[`gdmutant-backlog.md`](../../gdmutant-backlog.md), in three tiers:

1. **Incremental stats** (step 1): the plan job runs mutmut's stats only for the tests a push could
   have changed, and every mutant still runs cold.
2. **A file-level fast path** (step 2), for pushes that change nothing under `gdmutant/`: one job
   re-runs only the mutants whose covering tests a changed file could reach, and keeps the rest.
3. **A trace-based rule** that would also serve pushes touching `gdmutant/`: deferred. It has three
   known holes where a kept verdict would be wrong, listed under
   [Deferred: the trace rule](#deferred-the-trace-rule).

Each built step measures first, with no verdict change, and goes on only past written thresholds,
as [ADR-0024](0024-kill-witnesses-for-the-self-sweep.md) did for kill witnesses.

What the estimates say. No job shape we could promise reaches the 5-minute typical-push budget for
a push that touches `gdmutant/`, the kind the leg in `gdmutant-notes.md` names. For pushes outside
`gdmutant/`, the file-level rule as written fits the fast path on none of the last 10 sweep pushes
in a local replay; the deferred trace rule would have fit 7. So step 2's go is not expected on
today's suite without the narrowing in [What would make step 2 fit](#what-would-make-step-2-fit).
See [Can a push reach 5 minutes](#can-a-push-reach-5-minutes).

Like ADR-0024, this is about the self sweep only: mutmut mutating gdmutant's own Python source, as
[mutation-testing.md](../mutation-testing.md) describes. The method for users' GDScript projects
is GM-30's ADR. Nothing here changes how gdmutant judges a user's mutants.

## Context

### Where ADR-0024 left this
ADR-0024 measured kill witnesses and stopped at its step 3: a repeat kill still pays the fork,
pytest's start and its collection, so it cost about 59% of a cold kill against a bar of 20%. Its
section "After GM-70" assumed that a kill inside the affected set would be re-proved by its
witness. That no longer holds.
[What replaces ADR-0024's "After GM-70"](#what-replaces-adr-0024s-after-gm-70) says what does. Two
of its rules carry over unchanged: a timeout is never reused, and a verdict not re-proved is
pending, never its old verdict. Pending scoring is built
([#440](https://github.com/kphutt/gdmutant/pull/440)), and so is the record of each kill's witness
([#439](https://github.com/kphutt/gdmutant/pull/439)).

### The three sizes
[speed.md](../speed.md#what-we-learned-about-reusing-mutation-results) counts mutant-test pairs:

- **Δ**: the pairs whose mutant is inside the changed code;
- **A**, the affected set: the pairs whose actual run touches the change;
- **n**: every pair.

Δ ≤ A ≤ n. Re-running A is the least any gap-free method can do. The sound rule speed.md replayed
re-tested a median 98.1% of mutants, because it followed imports and the command-line entry point
imports every module. A rule that follows what each run actually executed should land nearer A.

### What one sweep holds
Read from the sweep of run 46466076189 (commit 6ce1bef, 2026-11-30, the newest sweep on `main`),
its plan artifact and its merged results. Measured:

| | Count | Core-minutes of mutant time |
|---|---|---|
| Mutants | 8,951 | 129.8 |
| Killed | 7,769 | 52.1 |
| Survived | 1,039 | 62.8 |
| Timeout | 20 | 14.8 |
| No tests | 122 | 0 |
| Other (one interrupted run) | 1 | 0.2 |
| Tests in the stats file | 3,193 | |
| Functions in the stats map | 309 | |
| Mutant-test pairs, n | 942,789 | |

A function in the stats map is reached by a median of 63 tests, and at most 563. Survivors are an
eighth of the mutants and nearly half the time, because a survivor runs every covering test and a
kill stops at its first failure. So whatever a reuse rule does with survivors decides most of its
saving.

### What mutmut 3.8.1 records
Read from the mutmut 3.8.1 source that `uv.lock` pins.

- **`tests_by_mangled_function_name`** is filled in the stats run, which runs the whole suite once
  in mutmut's main process with `MUTANT_UNDER_TEST=stats`. Each mutated function's trampoline
  calls `record_trampoline_hit`, and the stats plugin files every hit under the test that was
  running. So it is a map from test to function, at function level, for the 309 functions that have
  mutants, from an unmutated run, and only from code that ran in that process.
- **`function_dependencies`** (`track_dependencies`, on by default) is a caller graph between the
  same trampolined functions, from the same run.
- **Incremental stats.** When a stats file exists, mutmut lists the tests, drops names that are
  gone ("Removed N obsolete test names") and runs the stats only for names it has not seen ("Found
  N new tests"). A test whose code changed keeps its old map.
- **Its own reuse** re-tests mutants of functions whose hash changed, with the caller graph and a
  list of watched files for everything else. That is the cache
  [#413](https://github.com/kphutt/gdmutant/pull/413) used and ADR-0024 rejected.
- **No per-pair record.** A mutant's run returns only its exit code and its time. Nothing records
  what a test executed with a mutant active.

So mutmut's map can serve as the covering relation (which tests run for a mutant), not as the
trace. It misses test code, fixtures, helpers, functions with no mutants, module-level code, the
files a test reads, and everything a mutant changes about which code runs.

### Why the trace has to come from the mutant's own run
A mutant changes control flow. With mutant `m` active, test `t` can take a branch it never takes
unmutated and call code its clean run never reaches. If that code changes, the pair's result can
change. A clean trace of `t` would not show it. So a clean trace is not a sound record of a pair.
The trace that is sound is the one taken inside the run that produced the verdict.


### How a push's change reaches a verdict, at file level
mutmut runs a mutant's covering tests in one forked session. A push that changes nothing under
`gdmutant/` leaves every mutant the same, so it can change a verdict only by changing what a
covering test does. At file level, a changed file can reach a test in four ways:

- **It is the test's own module, or a module that module imports,** directly or not, among
  `tests/` and `scripts/`.
- **It is code every session runs:** `tests/conftest.py` and every module it imports, at its top or
  inside a hook. Today that is `hang_guard`, `launch_budget`, `template_cache`,
  `test_public_readiness`, `test_selftest_parallel_determinism` and `test_speed_budget`.
- **It is a file the test reads at run time:** `docs/`, `corpus/`, the root Markdown files,
  `.github/`, and scripts a test runs as a process. `tests/test_mutation_baseline_inputs.py`
  already scans every test module for the repository entries it reaches, to keep `also_copy`
  complete. It works per root entry, and its own docstring says it is not a proof.
- **It is read at import or collection time.** mutmut imports every test module and runs the clean
  tests in its main process, then forks each mutant's session from there. A test module that reads
  files at import keeps what it read in every fork. `tests/test_markers.py`'s `_SWEEP` reads every
  `corpus/*.gd` file at import, for example. Nothing inside the session reads the file again.

The environment reaches every test: `uv.lock`, `pyproject.toml`, the Python version, the versions of
git and node the tests start, the runner image, and the verdict-affecting settings in
`mutation.yml` (`GDMUTANT_HANG_GUARD` and mutmut's time limit).

## Decision

### Step 1: incremental stats, every mutant still cold
**The rule.** The plan job hands mutmut the last sweep's stats file with the tests a push could
have changed removed. mutmut 3.8.1 then runs the stats only for those, as "new" tests, with stock
`mutmut run`. Which tests count as changed:

- **A push that changes anything under `gdmutant/`, `tests/conftest.py` or a module it imports,
  `corpus/`, `pyproject.toml`, `uv.lock` or the environment key:** all of them, a full stats run as
  today. Without a trace, nothing says which tests' trampoline hits a code change moves.
- **Otherwise:** the tests in the changed test modules and in every module that imports one, and in
  every module the baseline-inputs scan says reads a changed root entry.

**What it saves.** In run 46466076189, the plan job took 4.37 minutes, and its generate-and-stats
step 243 s, of which generating the mutants took 45.9 s. mutmut recorded 150 s of CPU time for the
stats. So it saves up to about 3 minutes, on the sweeps it applies to, off a chain where every
sweep waits for the plan.

**Why it is not free of verdict risk.** Every mutant still runs cold, but the stats map decides
which tests run for it. A map that leaves a test out can turn a kill into a survivor. And mutmut
credits trampoline hits to a test only at that test's teardown, so hits made before the first
teardown, by a module- or session-scoped fixture or at import, go to whichever test ran first. An
incremental run starts with a different first test, so it can credit those hits differently from a
full run.

**Its go or no-go.** For at least 10 sweeps, the plan runs both the incremental stats and the full
stats, uses the full map, and compares. Go only if the two `tests_by_mangled_function_name` maps
are equal on every sweep. A difference is a no-go until its cause is fixed and the count restarts.

### Step 2: the file-level fast path
**Which pushes take it.** A push that changes nothing under `gdmutant/`, nothing every session
runs, nothing in `corpus/`, no import-time input and no part of the environment key. Any of those
takes the sharded sweep, cold. A file read at import is one any test module reads outside a
function; a static test lists them against a committed list (today `corpus/` through
`tests/test_markers.py`), so a new one is a failing test, not a silent gap. This closes the
import-time hole at file level, by sending every such push to a cold sweep.

**What it re-runs.** Every mutant with a covering test in a module that a changed file reaches by
the first or third way above, plus every timeout, crash and interrupted run. Everything else keeps
its verdict from the last sweep. A kept verdict is a verdict at the new commit, not a pending one.
The timeouts are left pending in the fast path rather than re-run: 20 of them cost 14.8
core-minutes, more than the fast path holds, until GM-51 brings them to at most 3.

**One job.** The fast path keeps the last sweep's mutated tree (`check-tree`), runs step 1's
incremental stats, runs a clean pass of the re-collected tests, runs the re-run mutants, writes the
kept verdicts from the costs file, and scores with pending counted as not killed. A push whose
re-run cost is above the fast path's capacity takes the sharded sweep, cold.

**Why a kept verdict is sound, at file level.** The mutant is unchanged. Every test in its session
lives in a module the push did not change and that imports nothing the push changed. No file it
reads at run time changed, by the scan, and nothing it read at import changed, because such a push
does not take the fast path. Every session runs the same `conftest.py`, and the environment is the
same. So the session runs the same code on the same inputs. The assumptions it rests on:

| | Assumption | Guard |
|---|---|---|
| 1 | The scan finds every root entry a test reads | None today: a read the scan misses, of an entry `also_copy` holds anyway, fails nothing. It sees only the usual path idiom (its docstring says so). The shadow step's planted changes test it per hazard. |
| 2 | Sessions are deterministic | Timeouts are never kept. A flaky test is GM-74's, by the flake rule below. |
| 3 | A test's verdict does not depend on which of the mutant's other tests ran first | The same assumption ADR-0024 made. CI runs the suite under pytest-xdist, which varies grouping and order. |
| 4 | Tests reach other test modules only by import | A test that loads another module by path or by name in a string is listed by a static test, and counts as importing it. |

**The daily baseline.** The scheduled sweep stays fully cold, and its costs file replaces the
fast path's as the baseline. So no kept verdict is more than a day older than the cold run that
last proved it. When a fast path already judged the scheduled sweep's commit, the scheduled run
compares every kept verdict with its cold one and fails on a disagreement, by ADR-0024's agreement
rule: killed agrees with killed, timeout or a crash.

**The flake rule.** A kept verdict that disagrees with a cold run is re-run cold twice more in a
fresh process. If the cold runs disagree with each other, the mutant is flaky: it is named in the
summary, scored as its cold majority, and handed to GM-74; the rule is not blamed. If they agree
with each other and not with the kept verdict, the rule kept a wrong verdict, and the job fails.

### What would make step 2 fit
The file-level rule is sound only as far as its map of what reaches what, and today's map is coarse.
On the local replay below, the cost of a fast-path push comes from three places:

- **conftest's imports.** `tests/conftest.py` imports six modules, three of them test modules, some
  inside hooks. A change to `tests/test_speed_budget.py` (e012fdb) therefore re-runs everything.
- **Root-entry reads.** Nine test modules read `docs/` per the scan; together they cover 1,275
  mutants and 17.0 core-minutes. A change to any file under `docs/` re-runs all of them.
- **Broad test modules.** `tests/test_loop.py`'s covering tests reach 2,399 mutants and 40.7
  core-minutes.

Moving conftest's helpers out of test modules, and scanning reads per file instead of per root
entry, are the two narrowings that would shrink the first two. Neither is in this ADR; step 2's
shadow step measures whether they are needed.

### Can a push reach 5 minutes
The budget leg in `gdmutant-notes.md`: a typical push to `main` touching `gdmutant/`, sound results
in at most 5 minutes, on ubuntu-24.04 with 4 cores.

**The fixed chain.** It is 9.5 minutes as configured (plan 6, shard setup 1.5, merge 2). In run
46466076189 it measured: plan 4.37 minutes, shard 0 3.4 minutes (185 s of it mutmut), merge 0.43
minutes with no drift re-test, and 10.8 minutes from the first job's start to the last job's end.

**For a push that touches `gdmutant/`, no shape we could promise reaches 5 minutes.** Such a push
needs a full stats run (step 1 cannot narrow it), so the plan stays at about 4.4 minutes. The
account runs at most 20 jobs at once on the Free plan. Even if the affected work fell to the trace
rule's estimated median of 82.8 core-minutes (below), 20 runners of 4 cores at the runner spread of
1.7 that `mutation.yml` uses would spend about 1.8 minutes on it, behind a plan of 4.4 and shard
setup of about 1.2: about 7.4 minutes before the merge. A single 4-core job would spend 15 to 49
minutes on the trace rule's estimated range of 34.6 to 114.9 core-minutes, at the same spread. And
the cold sweep re-runs everything.

**For a push outside `gdmutant/`, one job could.** The fast path's fixed work (setup, keeping the
tree, step 1's stats for a few tests, the clean pass, scoring) is estimated at about 2 minutes. That
leaves about 3 minutes of mutant time: about 7 core-minutes of measured cost on 4 cores at a
spread of 1.7. Whether pushes fit that is step 2's go or no-go.

### The estimates on real pushes
**Estimated, not measured,** by a one-off local replay against the stats map, verdicts, per-mutant
times and witnesses of run 46466076189. The replay scripts and the tracer prototype are not
committed; step 2's shadow step replaces them with the real rule on real pushes. Core-minutes leave
out the 20 timeouts and the one interrupted run, which always re-run or go pending; the cold total
without them is 114.9.

**Which way it is biased.** Both replays use today's code and tests for older pushes. The trace
replay uses clean traces where the rule needs mutant traces, and its tracer saw no import-time code
and no directory listings. A mutant can send a session into code its clean run never reaches, and
import-time code and listings would only add to what a change touches. The one effect the other
way, a mutant that cuts a session short, is small here, since a kill was modelled by its witness
test alone. So the trace replay's A is biased low: treat it as a floor. The file-level replay uses
the scan and the static import graph, which see only the usual path idiom and plain imports, so it
is a floor too.

**The last 10 pushes that started a sweep** (51573ad to 6ce1bef, 2026-11-30: anything under
`gdmutant/`, `tests/`, `corpus/`, `pyproject.toml` or `uv.lock`, as the workflow's scope step reads
it). None touched `gdmutant/`:

| Push | File-level rule (step 2) | Deferred trace rule |
|---|---|---|
| 6ce1bef (#442) | cold: changed `tests/hang_guard.py`, which conftest imports | 0 |
| 8165b29 (#440) | 27.6 | 0 |
| d22a3f2 (#439) | cold: changed `tests/conftest.py` | 114.9 |
| 9bf339e (#438) | 27.6 | 0 |
| e012fdb (#431) | cold: changed `tests/test_speed_budget.py`, which conftest imports | 17.7 |
| efd1337 (#432) | 90.2 | 0 |
| 2292568 (#429) | 27.6 | 0 |
| da86775 (#428) | 27.6 | 0 |
| ad0836e (#427) | cold: changed `tests/conftest.py` | 114.9 |
| 51573ad (#423) | 90.2 | 0 |
| **Fit in 7 core-minutes** | **0 of 10** | **7 of 10** |

Core-minutes re-run, timeouts left out. The file-level column counts a changed data file as
reaching every test module that names its file name, and every module that globs or lists its root
entry per the scan; a changed script as reaching the modules that import it or name it. Per root
entry instead, the six that do not go cold re-run 64.5 to 94.4 core-minutes.

**The last 10 pushes that touched `gdmutant/`** (3cbe0d8 to 123ab9c, 2026-11-14 to 2026-11-29), the
population speed.md replayed and the budget leg names. They take the sharded sweep cold under both
built steps. Under the deferred trace rule:

| | Median | Range |
|---|---|---|
| A / n (pairs) | 66.1% | 26.5% to 100% |
| Mutants re-run | 39.6% | 13.3% to 98.6% |
| Core-minutes re-run | 82.8 | 34.6 to 114.9 |

Survivors drive that. Most survivors are reached by some test that runs a wide part of the code,
the command-line tests above all (302 tests). On those 10 pushes, between 369 and 1,039 of the
1,039 survivors would have re-run, and survivors are 48% of the cold cost (62.8 of 129.8
core-minutes).

### What replaces ADR-0024's "After GM-70"
ADR-0024 set three limits on GM-70. This ADR keeps two and replaces one:

- **A timeout is never reused.** Kept: the fast path leaves timeouts pending.
- **A verdict not re-proved within the push's budget is pending.** Kept.
- **"A kill inside the affected set is re-proved by its witness."** Replaced: a kill inside the
  affected set runs cold, against all its covering tests, because step 3 of ADR-0024 measured a
  witness run at about 59% of a cold one. A kill outside it is kept.

### How it fits the sharded sweep, costs, drift and pending
- **The plan** gains a stats source (full or incremental) and, for step 2, a stage per mutant:
  `kept`, `cold` or `pending`. `PLAN_FORMAT` goes to 3. The sharded sweep itself keeps no
  verdict: every mutant it schedules runs cold, as today.
- **The costs file** goes to format 4 only for step 2: each mutant's verdict carried as an exit
  code, the commit it was proved at, and the environment key. A kept mutant carries its entry
  forward unchanged. The plan still reads formats 2 and 3, and a file with no verdicts sends every
  push to the sharded sweep.
- **The drift check** is unchanged. A kept survivor still survives; a kept verdict is checked by
  the per-push audit and the daily comparison instead.
- **Pending scoring** is unchanged: killed / (killed + survived + pending), printed as "at least"
  whenever anything is pending. The summary prints kept, re-run and pending counts.
- **The per-push audit.** The fast path re-runs a sample of kept verdicts cold, picked at random
  with the commit as the seed, and applies the flake rule to a disagreement. A sample of 100 costs
  about 1.5 core-minutes at today's mix of survivors and kills. Its power is low: with 100 of about
  8,800 kept verdicts, one wrong verdict is caught about 1 time in 88. The daily comparison is the
  complete check.

## Deferred: the trace rule
The rule this ADR first proposed: record, inside each mutant's forked session, the code units it
ran (with `sys.monitoring`), the files it opened and the directories it listed (with an audit
hook), and keep a verdict when every unit's "effective hash" (its source plus how each name it
reads resolves), every file and the environment key are unchanged. It is the only rule here that
could keep verdicts for a push touching `gdmutant/`, and it re-ran nothing beyond the timeouts on 7
of the 10 sweep pushes. It is not built, for these reasons:

**Three holes where a kept verdict is wrong (P1).**

1. **Import-time and collection-time code and reads.** mutmut forks every session after importing
   the test modules and running the clean tests, so nothing that ran or was read at import is in
   any session's trace. `tests/test_markers.py:554`'s `_SWEEP` reads `corpus/*.gd` at import; an
   edit to a corpus file would keep stale verdicts.
2. **Added special methods.** Adding `__post_init__`, `__eq__`, `__hash__` or another method that
   Python calls by itself changes behavior without changing any name the running code reads or any
   binding hash.
3. **Names evaluated at definition time.** Default argument values, decorator arguments and
   class-body constants are evaluated when the `def` or `class` runs, at import, not when the code
   runs. The effective hash of a `def` binding covers only its decorators, so a change to what a
   default reads is missed.

**Gaps that would also need closing (P2).**

- An attribute read on an object held in a module global (`obj.attr`), where the global itself is
  unchanged but the class behind it is.
- The mutant's own variant: a mutation can change which names its function reads (`deepcopy` to
  `copy`), and a `# pragma: no mutate` edit renumbers the mutants after it.
- Module-level containers mutated in place: 12 of them, which the session-state guard (functions
  with `functools.cache`, `lru_cache` or `global` writes) does not list.
- Introspection: `inspect.signature` and similar read a function's code without running it.
- The audit's power is low (see above), so it is not a backstop for a rule with known holes.

**What would have to be true to build it.**

- The tracer also records, per test module, what ran and was read at import and collection, and
  every session inherits that record.
- Effective hashes cover special methods by class (any change to a class's special methods counts
  as a change to every unit that reads the class), default values and decorator arguments, and the
  classes behind module-level objects.
- A static guard lists every in-place-mutated module-level container and every introspection site,
  and treats each as reading what it can reach.
- Step 2's shadow machinery, with a planted change per hazard above, shows each one re-runs.
- The survivors' reach is narrower, or the measured A on real pushes is small enough to matter.

## Decisions

- 2026-11-30 — re-scope GM-70: build incremental stats and a file-level fast path for pushes
  outside `gdmutant/`; defer the trace rule — data: the review of #444 at ebcfb71 → three P1
  holes in the trace rule (import-time reads, added special methods, definition-time names); the
  trace replay → 34.6 to 114.9 core-minutes re-run for the 10 pushes touching `gdmutant/`, beyond
  any shape we could promise in 5 minutes. When the call was made, the file-level rule was
  expected to fit the same 7 of 10 sweep pushes as the trace rule; the file-level replay since
  says 0 of 10 (4 go cold, 6 re-run 27.6 to 90.2 core-minutes), so step 2's reach is unproven
  and its shadow step decides.
- 2026-11-30 — step 1 is gated on map equality, not on a saving — judgment call: the saving is
  bounded by the stats run (150 s of CPU in run 46466076189) and a wrong map costs verdicts.
- 2026-11-30 — a push touching `corpus/`, `tests/conftest.py` or a module it imports, or any
  import-time input, takes the sharded sweep cold — data: `tests/test_markers.py:554` reads
  `corpus/*.gd` at import, and conftest imports six modules (three of them test modules) that every
  session runs.

## Alternatives considered

- **mutmut's own reuse** (function hashes, its caller graph, watched files). It keeps a verdict
  that a change elsewhere flipped, which is why #413's cache was dropped (ADR-0024).
- **The trace rule now.** See [Deferred: the trace rule](#deferred-the-trace-rule).
- **Clean traces as the pair's trace.** Unsound: a mutant changes which code runs.
- **mutmut's `tests_by_mangled_function_name` as the trace.** It sees only the 309 functions with
  mutants, from an unmutated run, and no tests, fixtures, data files or module-level code.
- **Re-prove a touched kill by its witness.** Measured by ADR-0024 at about 59% of a cold run.
- **Keep a timeout when nothing reaching it changed.** A timeout depends on timing, and the score
  leaves timeouts out, so a kept one could raise it (ADR-0024).
- **A fast path that runs what fits in 5 minutes and leaves the rest pending, for every push.** It
  meets the clock by showing pending results, which is not what the budget measures.
- **Keep a verdict for a fixed time or number of pushes.** That is a stale verdict with a timer.
  The daily baseline bounds a kept verdict's age, but only on top of a rule that proves it.

## Rollout
Each step is its own pull request. No verdict is kept before step 3, and step 1 changes which
stats map a sweep uses only after its equality bar holds.

1. **Incremental stats, shadowed.** The plan prepares the trimmed stats file, runs the incremental
   stats beside the full stats, uses the full map, and prints whether the maps are equal. Done
   when: 10 sweeps on `main` have run it; `gdmutant-notes.md` records each comparison and the time
   the incremental run took; and a test shows a trimmed stats file makes mutmut 3.8.1 collect
   exactly the removed tests. If all 10 are equal, a follow-up PR uses the incremental map (go);
   otherwise the cause is recorded and the step stops (no-go).
2. **The fast path, shadowed.** Every push sweep stays fully cold. The merge job also works out,
   from the previous sweep's verdicts, which mutants the file-level rule would have kept, and
   compares each with the cold verdict just measured, applying the flake rule. The summary prints
   kept, re-run, the projected re-run core-minutes and every disagreement. In the same PR: the
   static tests for import-time inputs and for modules loaded by path or name, and **planted-change
   tests**, one commit pair per hazard, each of which must send its mutants to re-run or the push to
   a cold sweep: a corpus file read at import, a data file read at run time, a test helper module, a
   conftest-imported module, a script a test runs as a process, a `pyproject.toml` setting and a
   `uv.lock` bump. It runs over a window of at least 10 sweep pushes to `main`. Go on to step 3
   only if all hold:
   - **Sound:** no kept verdict disagrees with the cold verdict at the same commit, after the
     flake rule; one disagreement is a no-go until its cause is closed and the window restarts.
     Every planted-change test passes.
   - **Reaches the fast path:** at least half of the window's pushes outside `gdmutant/` re-run
     at most 7 core-minutes, timeouts left out.

   Done when: `gdmutant-notes.md` records the window's pushes, the kept share, the re-run
   core-minutes, every disagreement and flaky mutant, each bar's number, and the go or no-go.
3. **The fast path, live.** As step 2 describes, in one job, with the per-push audit, the daily
   baseline and comparison, `docs/mutation-testing.md` and the header of
   `.github/workflows/mutation.yml`, and a gate that fails a fast-path push whose re-run count is
   above a committed number, changed only with a dated line that says why. Done when: on 3
   fast-path pushes to `main`, first job start to merged score is at most 5 minutes as a median;
   every audited kept verdict agrees; the scheduled sweep at a commit a fast path judged prints its
   comparison with no disagreement; and the summary prints kept, re-run and pending counts.

**A row to suggest at the next backlog sync, not added here:** narrow the tests that reach
survivors. Survivors are 48% of the cold cost and nearly all of the trace rule's A on pushes that
touch `gdmutant/`, because broad tests (the command-line tests above all) reach most of them.
Narrowing them is the lever for any push that touches `gdmutant/`, and for steps 2 and 3's reach.

### Risks
- **The file-level map misses a read.** Assumption 1. Nothing catches that today; the
  planted-change tests and the daily comparison are the checks.
- **Step 2 is a no-go on reach.** The replay predicts it. Then the work stops at step 1, and the
  narrowing in [What would make step 2 fit](#what-would-make-step-2-fit) comes first.
- **mutmut changes.** An upgrade changes `uv.lock`, so its first sweep is cold. A change to how
  incremental stats or teardown crediting work shows in step 1's comparison.

## Open questions

- **The 5-minute leg (operator's call; this ADR does not change it).** The review recommends
  splitting it: pushes outside `gdmutant/`, at most 5 minutes with sound results; pushes touching
  `gdmutant/`, tied to the sharded sweep's budget until A is measured. GM-70's Done when ("a push
  that touches one file … within the typical-push budget") would need rewording either way: on the
  estimates it holds only when that file is outside `gdmutant/`, and the file-level replay says not
  yet even then.
- **The leg's floor.** The notes give an any-design floor of 15 to 60 s for a typical push. A
  method that re-runs exactly A cannot go below A's cost, and on the estimate A is most of the
  sweep for a push that touches `gdmutant/`.

## When to revisit
- Step 1's or step 2's window ends: the go or no-go is recorded here.
- A kept verdict disagrees with a cold one, past the flake rule.
- Every condition listed under "What would have to be true to build it" in
  [Deferred: the trace rule](#deferred-the-trace-rule) holds: reopen the trace rule.
- Survivors fall well below half the cold cost, which changes what any fast path can hold.
- mutmut starts recording what a mutant's run executed, or credits stats hits per test phase.
