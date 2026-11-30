---
type: decision
status: active
created: 2026-11-30
---

# Affected-set re-runs for gdmutant's own mutmut sweep

## Status
Proposed. Nothing here is built. This is the design for GM-70 in
[`gdmutant-backlog.md`](../../gdmutant-backlog.md): keep a mutant's verdict across a push only
when a record of what its own run executed shows that nothing it depended on changed, and re-run
everything else. Step 3 under [Rollout](#rollout) measures it with no verdict change and decides
go or no-go against written thresholds, as [ADR-0024](0024-kill-witnesses-for-the-self-sweep.md)
did for kill witnesses.

The short answer from the estimate below: this saves most of a push's work when the push does not
touch `gdmutant/`, and about a third of it when the push does. A single-job fast path could bring
the first kind of push under the 5-minute typical-push budget. No job shape reaches 5 minutes for
the second kind, which is the kind the budget's leg in `gdmutant-notes.md` names. See
[Can a push reach 5 minutes](#can-a-push-reach-5-minutes).

Like ADR-0024, this is about the self sweep only: mutmut mutating gdmutant's own Python source, as
[mutation-testing.md](../mutation-testing.md) describes. The method for users' GDScript projects
is GM-30's ADR. Nothing here changes how gdmutant judges a user's mutants.

## Context

### Where ADR-0024 left this
ADR-0024 measured kill witnesses and stopped at its step 3: a repeat kill still pays the fork,
pytest's start and its collection, so it cost about 59% of a cold kill against a bar of 20%. Its
section "After GM-70" assumed that a kill inside the affected set would be re-proved by its
witness. That no longer holds.
[What replaces ADR-0024's "After GM-70"](#what-replaces-adr-0024s-after-gm-70) says what does. Two of its rules carry over unchanged: a timeout is never reused, and a verdict
not re-proved is pending, never its old verdict. Pending scoring is built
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

## Decision

### The rule
**A verdict is kept only when the run that produced it would run the same way at the new commit.**

A verdict for mutant `m` at commit `C` came from one forked pytest session: mutmut ran `m`'s
covering tests in its order, with `-x`, until the first failure or the end. Its **trace** is a
record of that one session:

- the code units it executed, each with its *effective hash* (below);
- the repository files it opened, each with its content hash, and the directories it listed,
  each with a hash of the listing;
- its covering test set, by test ID;
- the own hash of `m`'s function, which fixes which mutation `m` names;
- the environment key (below).

At the new commit `C'`, `m`'s verdict is **kept** when every recorded hash equals the one
computed at `C'`, the covering test set mutmut would use at `C'` is the same set, and none of the
exclusions under [What is never kept](#what-is-never-kept) applies. Anything else is **re-run**
cold, against all its covering tests, at `C'`. A re-run costs time, never correctness.

Because the trace is a fact about a whole session, not one test, the rule is per mutant: a
survivor is kept only when its whole session is untouched, and a kill only when its session up to
and including the test that failed is untouched. Re-running only the touched pairs of a survivor
is left for later (see [Alternatives](#alternatives-considered)).

### Code units and effective hashes
A **code unit** is a function or method, including the nested functions, lambdas and
comprehensions inside it, or a module's top level: everything in a file that is not inside a
`def`. Units are named by file and qualified name. A code object maps to its unit by cutting its
qualified name at `.<locals>`. The trace covers every unit in `gdmutant/`, `tests/` and `scripts/`.

A unit's **own hash** covers its source, decorators included. Its **effective hash** also covers
how the names it reads resolve:

- for each global name it reads, the **binding hash** of that name in its module;
- for each attribute it reads on an imported repository module (`loop.X`), the binding hash of `X`
  in that module;
- for each attribute it reads on anything else (`obj.run`), the list of every class attribute and
  method of that name in the repository.

A name's **binding hash** covers the top-level statement that binds it. An import takes the
binding hash of the name in the module it comes from. An assignment takes its own text and the
binding hashes of the names it reads, to a fixed point. A `def` takes only its decorators and the
fact that it exists, not its body: a body matters only if it runs, and then its own unit is in the
trace. A class takes its header and the statements in its body that are not methods. A module
docstring binds `__doc__`. A changed top-level statement that binds nothing (a bare call) changes
every unit of its module.

So a change to a constant re-runs only the sessions that ran code reading that constant, and a
new method named `run` re-runs every session that ran code reading `.run` on an object, because
that code may now reach the new method.

### Why a kept verdict is sound
Python runs the same code on the same inputs the same way. By induction over the session's steps:
every unit the session executed at `C` has, at `C'`, the same source and the same resolution of
every name it reads; every file it read has the same bytes and every directory it listed the same
entries; the tests are the same set and the environment is the same. So each step at `C'` does
what it did at `C`, and a unit the session never ran at `C` cannot start running at `C'`, since
only an executed unit could have called it. The session ends the same way, so mutmut gives it the
same exit code.

For a kill this means its first failing test still fails. mutmut orders a mutant's tests by
their clean durations, which differ from sweep to sweep, so at `C'` the session may run another
test first. That other test may fail, hang or crash. As in ADR-0024, a cold run's verdict is then
killed, timeout or a crash, never survived, and those count as agreement.

The argument rests on these assumptions. Each has a guard, and each break is caught by the audit
and the daily cold sweep:

| | Assumption | What breaks it | Guard |
|---|---|---|---|
| 1 | The session is deterministic: its result depends only on the code it runs, the files it reads and the environment | Time, randomness, thread timing, the machine's load | Timeouts and near-timeouts are never kept. A cold sweep makes the same assumption about a flaky test. |
| 2 | Code finds other code only through names the effective hash covers | `getattr` with a computed name, `globals()[...]`, `importlib`, registries keyed by strings | A static test lists every such site in `gdmutant/`, `tests/` and `scripts/` against a committed list. Each listed site's unit hashes the whole top level of the modules it can reach. |
| 3 | State the session inherits was built by code the trace covers | mutmut forks every mutant's run from a process that has run the clean tests. A cache filled there is read in the session without running the code that filled it | `AGENTS.md` already requires a test cache to reset per session. A static test lists every session-outliving holder (`functools.cache`, `lru_cache`, `global` writes; today one cache in `gdmutant/engine/process_tree.py` and `_stopping` in `gdmutant/engine/runner.py`), and a reader's effective hash includes the units its holder's clean trace ran. |
| 4 | A test's verdict does not depend on which of the mutant's other tests ran before it | A test that relies on state an earlier test left | The same assumption ADR-0024 made for witnesses. The normal suite runs under pytest-xdist in CI, which varies the grouping and order on every run. |
| 5 | A test learns about repository files only by opening them or listing their directory | A bare existence or `stat` check on a path the test never opens | An added or removed file also changes the trace of every session that opened any file in the same directory. A bare probe of a never-opened path is not seen; this is the one residual gap, left to the audit and the daily cold sweep. |
| 6 | Child processes are covered | A test starts a process that runs repository code | A Python child inherits the tracer through an environment start hook and adds its trace to the session's. A non-Python child (git, node, a shell) is part of the environment, and every repository path on its command line counts as a file read. Any other child makes the session opaque, and an opaque session is never kept. |

### What is never kept
- **A timeout,** as ADR-0024 decided: the score leaves timeouts out, so a survivor kept as a
  timeout would raise it. Today that is 20 mutants and 14.8 core-minutes per sweep, until GM-51
  meets its bar of at most 3.
- **A crash or "suspicious" verdict,** and an interrupted run.
- **A mutant whose session came within half of the hang guard's limit** in any test
  ([ADR-0023](0023-a-per-test-hang-guard-for-the-self-sweep.md)'s closest call). Its verdict may
  hang on timing. The largest closest call in run 46374266097 was 0.223 of the limit, so this is
  expected to exclude nothing today.
- **A mutant with no trace,** an opaque session, or a new mutant.
- **A mutant whose function's own hash changed:** the name may now be a different mutation.
- **A mutant whose covering test set changed.** A new test, or an existing test whose clean trace
  touched the change and now reaches the function, can kill a survivor.

A **no tests** verdict needs no trace: it holds while the covering set at `C'` is still empty.

### What forces a full cold sweep
Every mutant runs cold, as today, when any of these hold:

- **The environment key changed.** It covers `uv.lock` (which pins mutmut, pytest and every
  plugin), `pyproject.toml` (mutmut's and pytest's settings, `also_copy`), the full Python version
  (`setup-python` takes the newest 3.12, so a patch release changes it), the versions of git and
  node the tests run, the runner's operating system image, the tracer's own source, and the
  workflow settings that change a verdict (`GDMUTANT_HANG_GUARD` and mutmut's time limit).
- **There is no usable trace file:** missing, unreadable, of an unknown format, saved by a sweep
  that failed any check, or recorded at a commit that is not an ancestor of `C'`.
- **The change cannot be classified:** a Python file in `gdmutant/`, `tests/` or `scripts/` that
  does not parse at either commit.
- **The last push sweep's audit failed.**
- **The run is scheduled or dispatched by hand.** The daily sweep stays fully cold. It is the
  reference score and the complete audit (see [The audit](#the-audit-and-the-daily-comparison)).

A change to `tests/conftest.py`'s hooks, `tests/hang_guard.py` or an autouse fixture needs no rule
of its own. Every session runs that code, so its trace re-runs everything.

### How the trace is collected, and what it costs
Planned. One module in `tests/`, driven from `tests/conftest.py` beside the hang guard:

- **Code units:** Python 3.12's `sys.monitoring`, the `PY_START` event only. The callback records
  the code object's file and qualified name and returns `DISABLE`, so each code object costs one
  callback per test. `sys.monitoring.restart_events()` re-arms it at each test's start. Fixture
  setups are recorded apart and added to every test that uses the fixture, so a module- or
  session-scoped fixture is credited to every test that reads it, not only the first.
- **Files and processes:** one `sys.addaudithook` hook for the `open`, `os.listdir`, `os.scandir`
  and process-start events. Opens made by the import system are skipped: a module's top level is a
  code unit already.
- **Where it records.** In the plan's stats run, one clean trace per test, used for the
  incremental stats and the clean-run check below. In each shard's mutant runs, one trace per
  mutant session, written beside the hang guard's line for that run, which the merge job already
  collects. The plan's stats run cannot record the pair traces: they exist only inside each
  mutant's forked run.
- **Effective hashes** are computed by a script from the source at each commit, with Python's
  `ast`, in seconds. Nothing about them needs a run.

What it costs, measured where possible:

| | Value | How it was taken |
|---|---|---|
| Suite wall time with the tracer, against without | 47.2 and 47.6 s against 46.7 and 47.1 s, about 1% | Measured locally: a prototype of the tracer above, the whole suite at 3ba0808 with `-n 4`, `--no-cov`, two runs each, on the Windows development machine. Not CI, and a clean run, not mutant runs |
| Distinct code units the suite runs | 3,446 | Measured, same runs |
| Units per test | median 19, at most 168 | Measured, same runs |
| Units per survivor's session | median 312, at most 976 | Estimated: the union of its covering tests' clean traces |
| Clean per-test traces, stored | 716 KiB as JSON, 78 KiB compressed | Measured, same runs |
| Session traces for every mutant, stored | a few MB compressed | Estimated from the sizes above |
| Tests that start a process | 166; 8 of them start one that runs repository code or a shell | Measured, same runs: the rest start git, an inline `python -c`, node, or a binary that does not exist |

A mutant's run is a short session, so the per-test re-arming is a larger share of it than of a
whole suite run. Step 1 measures the overhead on real sweeps.

### The affected set on real pushes
**Estimated, not measured.** A one-off local replay, like speed.md's: the per-test clean traces
above, taken at 3ba0808, stand in for the pair traces, against the stats map, verdicts, per-mutant
times and witnesses of run 46466076189. For each push, its own diff decides what changed, and the
rule above, minus the never-kept list's timing and opaque cases, decides what re-runs. A kill
counts as touched when its witness's trace is; a survivor when any covering test's is. The
replay's weaknesses: it uses today's traces for older code, clean traces for mutant runs, and
verdicts from one sweep, and it does not model directory listings. Step 3 replaces it with real
traces.

Two sets of 10 pushes to `main`, none dropped. Shares of mutants include the 21 timeouts and the
interrupted run, which always re-run. Core-minutes leave the timeouts out (cold: 114.9).

**The last 10 pushes that touched `gdmutant/`** (3cbe0d8 to 123ab9c, 2026-11-14 to 2026-11-29),
the population speed.md replayed and the budget leg names:

| Push | A / n | Mutants re-run | Core-minutes re-run |
|---|---|---|---|
| 123ab9c (#421) | 68.6% | 40.9% | 87.6 |
| e9ff696 (#414) | 72.4% | 39.5% | 74.8 |
| 14f3e48 (#368) | 53.1% | 34.5% | 79.7 |
| 2e87d9b (#373) | 72.3% | 49.3% | 91.1 |
| 457a11b (#382) | 26.5% | 13.3% | 34.6 |
| 818b73a (#379) | 100% | 98.6% | 114.9 |
| c2f8556 (#370) | 48.9% | 31.5% | 78.2 |
| 369a0a5 (#361) | 65.9% | 40.9% | 85.8 |
| 8722c1f (#366) | 57.7% | 28.6% | 68.3 |
| 3cbe0d8 (#367) | 66.3% | 39.8% | 86.8 |
| **Median** | **66.1%** | **39.6%** | **82.8** |

**The last 10 pushes that started a sweep** (51573ad to 6ce1bef, 2026-11-30: anything under
`gdmutant/`, `tests/`, `corpus/`, `pyproject.toml` or `uv.lock`, as the workflow's scope step
reads it):

| Push | A / n | Mutants re-run | Core-minutes re-run |
|---|---|---|---|
| 6ce1bef (#442), 8165b29 (#440), 9bf339e (#438), efd1337 (#432), 2292568 (#429), da86775 (#428), 51573ad (#423) | 0% | 0.2% (the timeouts) | 0 |
| e012fdb (#431) | 0.4% | 1.9% | 17.7 |
| d22a3f2 (#439), ad0836e (#427) | 100% | 98.6% | 114.9 |
| **Median** | **0%** | **0.2%** | **0** |

What the numbers say:

- **Survivors are the floor.** Most survivors are reached by some test that runs a wide part of
  the code, the command-line tests above all (302 tests). On the 10 pushes that touched `gdmutant/`,
  between 369 and 1,039 of the 1,039 survivors re-ran, and survivors are half the cold cost.
- **The sound trace rule re-runs about as much as an unsound rule does.** A median 39.6% of mutants,
  against speed.md's 98.1% for the sound import rule and 33.9% for the unsound coverage-style rule,
  on nearly the same pushes.
- **The binding rule is what makes it work at all.** The cruder form, where any change outside a
  function re-runs everything, would have re-run everything on all 10 pushes that touched
  `gdmutant/` and on 8 of the 10 sweep pushes. Nearly every real change adds an import, a
  constant or a function.
- **A push outside `gdmutant/` usually re-runs nothing.** Tests of `scripts/` reach no mutant. The
  two that re-ran everything changed `tests/conftest.py` or `tests/hang_guard.py`, which every test
  runs. e012fdb changed tests in 142 survivors' covering sets; re-running only those tests would
  have cost 0.9 core-minutes instead of 17.7.

### Can a push reach 5 minutes
The budget leg in `gdmutant-notes.md`: a typical push to `main` touching `gdmutant/`, sound results
in at most 5 minutes, on ubuntu-24.04 with 4 cores.

**The sharded sweep cannot.** Its fixed chain is 9.5 minutes as configured (plan 6, shard setup
1.5, merge 2). In run 46466076189 it measured: plan 4.37 minutes, of which 243 s generated the
mutants (45.9 s) and ran the stats; shard 0 took 3.4 minutes, 185 s of it mutmut; merge 0.43
minutes with no drift re-test; 10.8 minutes from the first job's start to the last job's end. An
incremental stats run could cut the plan to about 2 minutes, but a plan, a shard and a merge in
series still take about 4 minutes before the first mutant. No re-run rule fixes that.

**A single job could, for a small affected set.** Planned, as the **fast path**: one job that keeps
the last sweep's mutated tree for unchanged files, runs the stats only for touched tests, runs a
clean pass of those tests, runs the re-run mutants, carries the kept verdicts over, leaves the
timeouts pending, and scores. Estimated at about 2 minutes of fixed work, which leaves about 3
minutes of mutant time: about 7 core-minutes of measured cost on 4 cores at the runner spread of
1.7 that `mutation.yml` uses. On the estimate, 7 of the 10 recent sweep pushes fit.

**Neither reaches 5 minutes for a push that touches `gdmutant/`.** The estimated median re-run is
82.8 core-minutes, and the smallest of the 10 is 34.6. On one 4-core runner that is about 9 to 29
minutes of mutant time; spread over 10 shards, it still sits behind the 9.5-minute chain. A fast
path that re-ran what fits in 5 minutes and left the rest pending would meet the clock with most
of the results missing, which is not what the budget is for.

So GM-70 can deliver the fast path for pushes outside `gdmutant/`, and a cheaper sharded sweep
for the rest, if step 3 says it pays. It cannot deliver the 5-minute budget for the leg as written.
Making that possible needs a smaller A, mostly by narrowing which tests reach survivors, which is
test-suite work outside this ADR. Whether the leg is re-scoped is the backlog's call (see
[Open questions](#open-questions)).

### How it fits the sharded sweep
Planned, and only after step 3's go:

- **The plan** gives each mutant a stage: `kept` (verdict and trace carried from the costs file, no
  shard), `cold` (re-run in a shard, as today), or `pending` (deferred, today only timeouts in the
  fast path). `PLAN_FORMAT` goes to 3. The plan prepares the stats file for mutmut's incremental
  stats: the old stats with every touched test removed, so mutmut runs the stats for exactly those
  as "new" tests, with stock `mutmut run`.
- **The merge** writes each kept verdict into the merged `.meta` files and checks every mutant has
  exactly one verdict: from its shard, kept, or none (pending). A kept verdict is a verdict at `C'`,
  not a pending one. The summary prints kept, re-run and pending counts, and A as a share of pairs
  and of mutants.
- **The costs file** goes to format 4. Beside format 3's cost, class, hash and witness, each mutant
  gets its trace as indexes into one table of units and files, with their hashes, plus the
  environment key, the commit it was recorded at and each test's clean trace and covering
  functions. A kept mutant carries its trace forward unchanged. The plan still reads formats 2 and
  3; a file with no traces runs every mutant cold.
- **The drift check** is unchanged. It compares last sweep's survivors that no longer survive, and
  a kept survivor still survives. A kept verdict is never re-tested by the drift check, so it gets
  its own audit.
- **Pending scoring** is unchanged: killed / (killed + survived + pending), printed as "at least"
  whenever anything is pending.
- **The clean-run check.** A cold sweep fails when a test fails unmutated. The fast path runs every
  touched test clean. An untouched test passes by the same argument as a kept verdict, from its
  clean trace.

### The audit and the daily comparison
Planned. A kept verdict is compared with nothing in its own sweep, so:

- **Per push:** the merge job re-runs a sample of kept verdicts cold, in the same fresh-process
  mutmut run as the drift re-test, picked at random with the commit as the seed. A disagreement
  fails the job and names the mutant, by the drift rule (2026-11-30, option (c)): a kept survivor
  that dies, or a kept kill that survives. A sample of 100 costs about 1.5 core-minutes at today's
  mix of survivors and kills. Whether a flaky mutant is quarantined instead is GM-74's call.
- **Daily:** the scheduled sweep stays fully cold and, when a push sweep already judged the same
  commit, compares every kept verdict with its cold one, by the same agreement rule as ADR-0024
  (killed agrees with killed, timeout or a crash). A disagreement fails the scheduled run.

### What replaces ADR-0024's "After GM-70"
ADR-0024 set three limits on GM-70. This ADR keeps two and replaces one:

- **A timeout is never reused.** Kept.
- **A verdict not re-proved within the push's budget is pending.** Kept.
- **"A kill inside the affected set is re-proved by its witness."** Replaced: a kill inside the
  affected set runs cold, against all its covering tests, because step 3 of ADR-0024 measured a
  witness run at about 59% of a cold one. A kill outside it is kept, as ADR-0024 allowed. The
  recorded witness keeps one job: it marks where the kill's session stopped, so its trace is
  the session up to and including that test.

## Decisions

- 2026-11-30 — keep or re-run per mutant session, not per pair, in version 1 — judgment call:
  intra-session state makes a per-pair rule rest on assumption 4 for every kept pair, while the
  estimated saving of a per-pair rule for survivors is 82.8 against 69.8 core-minutes median on
  the 10 pushes that touched `gdmutant/`. Step 3 measures it again on real traces.
- 2026-11-30 — function-level units with effective hashes, not line-level coverage — judgment call:
  every change is classified per function either way, and name resolution is what line coverage
  cannot see. Line-level precision is unmeasured; see When to revisit.
- 2026-11-30 — the binding rule, not "any change outside a function re-runs everything" — data:
  the local replay → the cruder rule re-runs everything on 10 of 10 pushes that touched `gdmutant/`
  and on 8 of 10 sweep pushes; the binding rule re-runs a median 39.6% and 0.2% of mutants.
- 2026-11-30 — the 5-minute budget is not claimed for pushes that touch `gdmutant/` — data: the
  replay → median 82.8 core-minutes re-run (34.6 to 114.9) against about 7 that a 5-minute single
  job holds, and run 46466076189 → a 10.8-minute sweep with a 4.37-minute plan.

## Alternatives considered

- **mutmut's own reuse** (function hashes, its caller graph, watched files). It keeps a verdict
  that a change elsewhere flipped, which is why #413's cache was dropped (ADR-0024).
- **Clean traces as the pair's trace.** Unsound: a mutant changes which code runs, so a pair's run
  can reach code the test's clean run never does.
- **Clean traces plus everything reachable from the mutant's function.** Sound, but reachability
  here runs through the command-line entry point, which imports every module: close to speed.md's
  98.1%.
- **mutmut's `tests_by_mangled_function_name` as the trace.** It sees only the 309 functions with
  mutants, from an unmutated run, and no tests, fixtures, data files or module-level code.
- **Any change outside a function re-runs everything.** Simple and sound, but it re-runs
  everything on nearly every push (see Decisions).
- **Re-run only a survivor's touched tests.** Cheaper for survivors (see Decisions), and it rests on
  test-order independence for every kept pair, not only for the session as a whole. Not in version
  1; step 3 records what it would save.
- **Re-prove a touched kill by its witness.** Measured by ADR-0024 at about 59% of a cold run.
- **Keep a timeout when its trace is untouched.** A timeout depends on timing, and the score leaves
  timeouts out, so a kept one could raise it (ADR-0024).
- **A fast path that runs what fits in 5 minutes and leaves the rest pending, for every push.** It
  meets the clock by showing pending results, which is not what the budget measures.
- **Keep a verdict for a fixed time or number of pushes.** That is a stale verdict with a timer.

## Rollout
Each step is its own pull request. No verdict changes before step 4.

1. **Record traces, use them for nothing.** The tracer module and its conftest hooks; the
   environment start hook for Python children; clean per-test traces in the plan's stats run and
   a session trace per mutant run in the shards; the effective-hash script; costs format 4 with
   traces, still read alongside formats 2 and 3. Done when: a sweep on `main` records a trace for at
   least 99% of the mutants that ran tests, and the merge job fails a sweep where a mutant that ran
   tests has none, as the hang-guard check does; a test shows a mutant session that reaches a
   function only through a branch its clean run never takes records that function; and the traced
   sweep's mutant core-minutes are within 5% of the untraced ones, as a median of 3 paired
   dispatched runs at one commit.
2. **The static guards.** The list of computed-name lookups (assumption 2), the list of
   session-outliving state holders (assumption 3), and the child-process classes (assumption 6),
   each pinned by a test. Done when: each test fails on a planted example of its case, and passes
   on the tree.
3. **Shadow comparison, then go or no-go, still with no verdict change.** Every push sweep stays
   fully cold. The merge job also works out, from the previous sweep's traces, which verdicts the
   rule would have kept, and compares each with the cold verdict just measured. The summary prints
   kept, re-run, A in pairs and the re-run core-minutes, and a disagreement fails the job and names
   the mutant. It runs over a window of at least 10 sweep pushes to `main`, at least 3 of them
   touching `gdmutant/`. Go on to step 4 only if all hold:
   - **Sound:** no kept verdict disagrees with the cold verdict at the same commit (killed agrees
     with killed, timeout or a crash; survived with survived; no tests with no tests). One
     disagreement is a no-go until its cause is closed in the design, and the window restarts.
   - **Cheap to record:** step 1's overhead bar holds, and the plan job grows by at most 30 s.
   - **Reaches the fast path:** at least half of the window's sweep pushes re-run at most 7
     core-minutes, timeouts left out.

   Go on to step 5 only if, in addition, the median wall time of 3 paired dispatched runs at
   commits that touch `gdmutant/`, first job start to last job end, is at least 2 minutes below
   the cold sweep's. The estimate says this misses: about a third of the core-minutes saved, behind
   a 9.5-minute chain.

   Done when: `gdmutant-notes.md` records the window's pushes, the kept share, A in pairs, the
   re-run core-minutes, every disagreement, each bar's number and the go or no-go.
4. **The fast path.** For a push whose re-run cost fits, one job runs it as
   [Can a push reach 5 minutes](#can-a-push-reach-5-minutes) describes; anything bigger takes the
   sharded sweep cold, as today. In the same PR, the per-push audit, the daily comparison,
   `docs/mutation-testing.md` and the header of `.github/workflows/mutation.yml`, and a gate that
   fails a push sweep whose re-run count is above a committed number, changed only with a dated
   line that says why, like the suite's launch ratchet. Done when: on 3 qualifying pushes to
   `main`, first job start to merged score is at most 5 minutes as a median; every audited kept
   verdict agrees; the scheduled sweep at a commit a fast path judged prints its comparison, with
   no disagreement; and the summary prints kept, re-run and pending counts.
5. **Kept verdicts in the sharded sweep,** only if step 3's extra bar held. The plan's `kept` stage,
   the merge's kept verdicts, and the shard settings measured again. Done when: on 3 pushes that
   touch `gdmutant/`, the median wall time is at least 2 minutes below the cold sweeps' at those
   commits, and every audited kept verdict agrees.

### Risks
- **A gap in the trace keeps a wrong verdict.** Each known gap has a guard above; the audit and the
  daily cold sweep are the net for the rest. The shadow step finds the gaps before any verdict
  depends on them.
- **The tracer slows every mutant run.** A mutant's session is short, so the re-arming per test
  costs a larger share than in the suite. Step 1 measures it.
- **The estimate is optimistic or pessimistic.** It uses clean traces for mutant runs and today's
  code for older pushes. Step 3 measures the real thing.
- **mutmut changes.** An upgrade changes the environment key, so its first sweep is cold. A new
  mutant naming scheme makes every mutant new once.

## Open questions

- **The 5-minute leg.** Re-scope it to pushes that do not touch `gdmutant/`, which the fast path
  can meet, and give pushes that do touch it a budget tied to the sharded sweep's, with A reported?
  Or keep it as written and record that GM-70 does not reach it? GM-70's Done when asks for the
  budget on a push that touches one file; on the estimate, that holds only when the file is not in
  `gdmutant/`.
- **The leg's floor.** The notes give an any-design floor of 15 to 60 s for a typical push. A
  method that re-runs exactly A cannot go below A's cost, and on the estimate A is most of the
  sweep for a push that touches `gdmutant/`.
- **Narrowing the tests that reach survivors.** Survivors set the floor. Which survivors are
  reached by the command-line tests, and whether narrower tests could cover them, is a question for
  its own row.

## When to revisit
- Step 3's window ends: the go or no-go is recorded here.
- A kept verdict disagrees with a cold one, in the audit, the daily comparison or the shadow step.
- Survivors fall well below half the cold cost (GM-51's timeouts gone, or narrower tests), which
  changes what the fast path can hold.
- mutmut starts recording what a mutant's run executed, or lets a run choose its tests per mutant.
- A measurement shows line-level traces would keep many more verdicts than function-level ones.
