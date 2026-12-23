---
type: decision
status: active
created: 2026-12-05
---

# Reusing a user's earlier mutant results without a gap

## Status
Accepted as a design. Nothing here is built. It sets the method that later work builds: GM-57
builds the kill witnesses, and the backlog step files the rest as its own rows. Each built step
brings the evidence listed under
[Evidence an implementing PR must bring](#evidence-an-implementing-pr-must-bring).

Building it is deferred since 2026-12-23, because it would save little today: see
[Whether to build reuse now](#whether-to-build-reuse-now).

This is about `gdmutant run` on a user's GDScript project. The same question for gdmutant's own
mutmut sweep is [ADR-0024](0024-kill-witnesses-for-the-self-sweep.md) (kill witnesses, measured and
stopped) and the affected-set design draft in
[#444](https://github.com/kphutt/gdmutant/pull/444) (GM-70, deferred). Nothing here changes how the
self sweep works.

## Context

### What a user can reuse today
One thing: `--resume FILE` ([ADR-0022](0022-resume-journal-checks-scripts-and-settings.md)). It is
built for a run that stopped part way, with nothing changed since. The journal's first line holds a
hash of each mutated source, a hash of every other script and shader in the project, and the
settings that can change a verdict (`Journal.open`,
[`gdmutant/engine/journal.py`](../../gdmutant/engine/journal.py), lines 110 to 124; the settings
are built in [`gdmutant/cli.py`](../../gdmutant/cli.py), lines 2325 to 2345). Any difference
refuses the whole journal (`_check_header`, `journal.py`, lines 231 to 271).

That is right for a resume, and it is all or nothing. Edit one line of one script, and every
mutant in the project runs again. The user who would gain most from reuse, someone re-running after
a small edit, gains nothing.

### What a verdict depends on
A mutant's verdict is what its run of the tests reported. That run reads:

- the mutated file;
- the test files that run (the whole suite under `--tests`, or the files coverage analysis picked
  for the mutant under `--coverage-analysis per-file`,
  [ADR-0017](0017-markers-for-no-coverage-and-test-selection.md));
- every script those files and the mutated file load: by a `preload` or `load` path, an `extends`
  path, a `class_name` the code names, or an autoload, which runs before any test;
- scenes, resources, `project.godot`, imported assets in the hidden `.godot` folder, anything in
  `user://`, and the environment;
- the settings ADR-0022 records, and the Godot that runs it;
- for a timeout, the time budget, which is measured from this run's baseline
  (`_baseline_budget`, [`gdmutant/engine/loop.py`](../../gdmutant/engine/loop.py), lines 1087 to
  1100), so it can differ between two runs of the same code.

If none of these changed, and the tests behave the same on every run, a re-run gives the same
verdict. If one changed, the old verdict may be wrong, in either direction.

### Which way a stale verdict moves the score
The score is `detected / (detected + survived + no coverage)`, where detected is killed plus timeout
(`MutationRun.mutation_score`, `loop.py`, lines 438 to 446). Invalid and error are left out.

- A stale **kill** or **timeout** that a fresh run would score survived raises the score. So does a
  stale **invalid** that hides a survivor, since it drops an undetected mutant from the denominator.
  These are the verdicts that make a score look better than the tests are.
- A stale **survived** that a fresh run would kill lowers the score. The user sees a survivor that
  is not one. That costs them time, and never hides a gap in their tests.

GM-30's ask is that no stale verdict inflates the score. So the two groups get different rules.

### Why kill witnesses may pay here when they did not for the self sweep
A kill and a survival are different claims (ADR-0024, "Why a kill is different"). A kill needs one
failing test, so it can be re-proved by running the test that killed it last time: the mutant's
kill witness. A survival is a claim about every covering test, so no single test re-proves it.

For the self sweep, a repeat kill cost about 59% of a cold one, because the fork, pytest's start and
its collection are most of a kill's time (ADR-0024, step 3: runs 46450756140, 46454480790 and
46458106322). A user's project has a different shape:

- Starting Godot and a framework with one small test file took 1.3 to 2.1 s, against 126 to 139 s
  for the whole suite of GdUnit4's and GUT's own repositories (ADR-0017, Step 0).
- On GUT, a kill costs about as much as a survive: a median 33.16 s against 32.23 s on a 46 s suite,
  because GUT runs every test after the first failure (GM-23,
  [#421](https://github.com/kphutt/gdmutant/pull/421);
  [ADR-0026](0026-a-gut-mutant-run-does-not-stop-at-its-first-failure.md)).

So the fixed cost that sank the self sweep's witnesses is small here next to a whole-suite run. That
is a bound, not a measurement: what a witness run costs on a real project is GM-57's to measure.

The data a witness needs is already in each run. A JUnit runner's result names each test file and
whether it failed (`ReportedSuite` and `SuiteResult.suites`,
[`gdmutant/engine/runner.py`](../../gdmutant/engine/runner.py), lines 82 to 96 and 149 to 156).
A GdUnit4 mutant run stops at its first failing test
([`gdmutant/adapters/gdscript/runner.py`](../../gdmutant/adapters/gdscript/runner.py), lines 517
to 519), so its one failing file is the one that killed the mutant. The exit-code command runner
names no files, so it has no witness.

### How much an affected set can save
For gdmutant's own Python, the one sound rule replayed over 10 pushes re-tested a median 98.1% of
mutants, because the command-line entry point imports every module
([speed.md](../speed.md#what-we-learned-about-reusing-mutation-results)). A published method of the
same kind, Regression Mutation Testing (Zhang et al.,
[ISSTA 2012](https://lingming.cs.illinois.edu/publications/issta2012.pdf)), cut mutant-and-test
runs by more than 90% on 12 of 30 revisions of six Java projects, and by 0.08% on one that changed a
class nearly every test used. How a GDScript project's dependencies spread is not measured. The
saving is the build's to measure, and it may be small.

## Decision

### The rule
**A kept verdict may only be one a fresh run could not score lower.** Every verdict that raises the
score is re-proved in this run, unless everything gdmutant can see about it is unchanged. A survivor
may be kept when its key matches, because if it is stale it can only lower the score.

This is the method GM-30 names: kill witnesses for kills, and affected-set re-runs for survivors.
Everything else runs as it does today.

### What a run does with each earlier verdict

| Earlier verdict | Kept when | Otherwise |
|---|---|---|
| Survived | The mutant's key matches (see [The key](#the-key)) | Run normally, against its covering test files |
| Killed | The key matches, **and** no other file in the project changed: scenes, resources, `project.godot` and every other file outside hidden folders | Re-proved by its witness (see [Kill witnesses](#kill-witnesses)); a miss runs normally |
| Invalid | The same as killed | Run normally |
| Timeout | Never | Run normally |
| Error | Never, as `--resume` already does (`_resumed`, `loop.py`, lines 1714 to 1715) | Run normally |
| No coverage | Never kept: coverage analysis's marker runs run again every time, as on a resume (ADR-0022) | Decided by this run's marker runs |
| Ignored | Never kept: read from the source's annotations every run | Read from the source |

A timeout is never kept because it is not a function of the code alone: its budget comes from this
run's baseline, and [ADR-0020](0020-a-measured-time-budget-and-a-confirmed-timeout.md) confirms a
timeout by re-running it before recording it. That is the same rule ADR-0024 set for the self sweep.

### The key
A verdict is stored with these five parts. A mutant's key matches only when all five are equal.

1. **The mutant.** The journal's identity: its file, its span (line and column, start and end), its
   operator, and the text before and after (`_mutant_key`, `journal.py`, lines 51 to 64). An edit
   that moves a mutant to another line makes it a new mutant, which runs. That costs time, never a
   verdict.
2. **Its file's source.** A hash of the whole mutated file. Any edit to a file runs all its
   mutants' survivors again. A finer unit, such as the function, needs to know which functions of
   the file call each other, and is left to a later decision.
3. **The covering test files.** Which files, and a hash of each. With coverage analysis `off` or
   `all`, that is every test file the run's settings select. With `per-file`, it is the mutant's
   plan from this run's marker runs, compared the way a resume compares it (`_resumed`, `loop.py`,
   lines 1694 to 1700). A new test file that reaches the mutant changes the set, so the mutant runs.
4. **The scripts the file depends on.** A hash of each script reached from the mutated file **and
   from each covering test file**: through `preload` and `load` with a literal path, an `extends`
   path, any identifier that names a project `class_name`, and every autoload in `project.godot`.
   The walk repeats from each script it reaches. Any `load` whose path is not a literal, or any
   path to a scene or resource, stops the walk: the set is then every script in the project, the
   same set ADR-0022 hashes (`_project_scripts`, `cli.py`, lines 1048 to 1059).
5. **ADR-0022's settings, less `--since`.** The names `--resume` records (`cli.py`, lines 2325 to
   2345): the runner, `--tests`, `--godot` and its version, `--command`, `--timeout`, the coverage
   analysis settings and `--exclude-tests`. The gdmutant version is in it too, as in the journal
   header. `--since` is left out, because it only picks which mutants a run has, and parts 1 and 2
   already pin each mutant and its file's source. The Godot version is read whenever `--reuse` is
   given, under the same runner and coverage condition `--resume` uses (`cli.py`, lines 2329 to
   2333), so it is recorded whenever gdmutant runs Godot itself. Under `--runner command` with
   coverage analysis off it stays `not used`, and the command's Godot is unseen (see
   [What goes unseen](#what-goes-unseen)).

Part 4 starts from the covering test files as well as from the mutated file. A test can kill a
mutant through a helper script that only tests load. If that helper changes, the mutant's result
can change, yet the mutated file does not depend on it. So the file alone is not enough.

The walk follows what the code could load, not what one clean run did load. A mutant changes
control flow, so with it active a test can reach code its clean run never reaches (the draft in
#444 makes the same point about traces). A static walk covers that path too, as long as the path
is written in the code. Where it is not (a computed path), the walk gives up and takes every script.

### Kill witnesses
GM-57 builds this. A run records, for each kill, one test file that failed: its witness. It is the
first file in the run's report order that failed or errored (`SuiteResult.suites` is in report
order, and `ReportedSuite.failed` covers both, `engine/runner.py`, lines 107 to 110 and 149 to
156). A GUT run, or a `per-file` run, can fail several files, and only the first is kept: one file
keeps a re-proof to one run, and report order makes the pick the same on every run. On a later
run, a kill whose verdict is not kept is re-proved by running its witness alone against the mutant.
It counts as killed in this run only when all of these hold in this run:

1. The witness still exists, and is still one of the mutant's covering test files.
2. The witness passes on the unmutated project. This is the check per-file selection already makes
   for a chosen set of files (`_Trust`, `loop.py`, lines 1800 to 1847).
3. The witness fails with the mutant active, under every check a normal run makes: a fresh report,
   GUT's guard against a report with fewer tests than the baseline (using the witness's own test
   count, as per-file selection does), and the compile check that makes a mutant invalid.

Anything else is a miss, and the mutant runs normally. A miss costs time, never a verdict. Every
fact the proof uses is observed in this run; the earlier run only chose which file to try. So a
witness that still kills proves the kill, whatever else changed, under the same two assumptions a
normal run makes: the test is not flaky, and it does not depend on a file that ran before it. Check
2 catches a witness that fails without the files before it. It cannot catch one that an earlier
file would make pass, so a witness can keep a kill that a normal run, with the files before it,
would score survived (see [What goes unseen](#what-goes-unseen)).

A witness kill whose normal run would have hung on another file first reads killed rather than
timeout. Both count as detected, and the engine already treats them as one answer (`_DETECTED`,
`loop.py`, line 1865), so the score does not move.

### Pending
A result not yet re-proven is **pending**, and is never shown as its old verdict. Under the rules
above, a run that ends normally leaves nothing pending: every mutant is either kept or run. Pending
appears wherever a report holds a mutant that this run neither kept nor finished, such as a run
stopped part way, or a later budget or split of the work. Then:

- the report gives it the `Pending` status, which the mutation-testing-elements schema already
  defines, and never the old verdict;
- the score counts it as undetected, the same as a survivor, and prints as a lower bound ("at least
  N%") with the pending count beside it, as the self sweep already does (ADR-0024, step 1);
- a run with nothing pending prints the score exactly as today.

### Where the results live, and how a user forces a fresh run
Reuse is opt-in and lives in its own file, not in the `--resume` journal. `--resume` keeps its
meaning and its all-or-nothing refusal, which is the right check for a stopped run. This record
calls the new option `--reuse FILE`; the build PR names it.

A user forces a fresh run in any of three ways, and each is a normal, complete run:

- run without `--reuse`, which is today's behaviour and stays the default;
- pass `--fresh` with `--reuse FILE`: every mutant runs, and the file is rewritten with the new
  results, so the next run can reuse them;
- delete the file.

A user should force a fresh run after changing anything listed below as unseen, and a scheduled
fresh run in CI is the full check, as the daily cold sweep is for the self sweep. The summary
prints how many verdicts were kept, how many kills a witness re-proved, how many mutants ran, and
how many are pending, zeros included, so a run that reused nothing says so.

### What goes unseen
These can change a verdict, and the key does not see them:

- **Scenes, resources and `project.godot`, for a survivor.** They are left out of the survivor key
  for the reason ADR-0022 gives: suites and Godot rewrite them, so a hash would change between two
  runs of the same project and nothing would ever be kept. That reason is stated, not measured. A
  kept survivor can therefore be stale after a scene or resource edit. It can only lower the score.
  For a kill or an invalid mutant they are seen: any change re-proves it.
- **Hidden folders**, such as `.godot` with its imported assets and its class cache, for every
  verdict. ADR-0022 skips them the same way.
- **`user://`**, environment variables, the time of day and randomness. A fresh run is exposed to
  these too.
- **The Godot binary beyond its version string**, and for `--runner command`, whatever the command
  itself runs beyond its own text.
- **Flaky tests.** A flaky test can fake a kill or a survival, in a fresh run as in a kept one.
- **A test file that hides a mutant from a later one**, for a kill re-proved by its witness. The
  witness runs alone, without the files that ran before it in a normal run: the earlier files of
  the whole suite under coverage analysis `off` or `all`, and the earlier files of the mutant's
  selected set under `per-file`. So a kill that an earlier file would have masked is kept.

## Alternatives considered

- **Keep every verdict when its key matches, kills included.** Simpler, and it skips even the
  witness run. But scenes and resources are not in the key, so a scene edit could leave a stale
  kill that raises the score. Rejected for that reason; a kill is kept only when every visible file
  is unchanged.
- **Put scenes and resources in every key.** Gap-free for what is on disk, but if ADR-0022's reason
  holds, every run rewrites them, and no survivor would ever be kept. Left for the build to measure.
- **Extend the `--resume` journal to keep verdicts across edits.** It would change what a refused
  journal means for every user who resumes a stopped run, and mix two jobs in one file.
- **A key with only the mutated file's own dependencies.** It misses a helper only the tests load.
- **Follow what one clean marker run executed, not what the code could load.** Coverage analysis
  records only which test files reach each spot, not which scripts ran, and Godot's debugger cannot
  report executed code in a headless run (ADR-0017, the debugger spike). A clean trace also misses
  code that only the mutant's own run reaches.
- **Show a stale verdict marked as old.** That shows a number no run of the current code produced,
  which is what pending exists to prevent. ADR-0024 rejected the same for the self sweep.

## Consequences
- A user can re-run after a small edit and repeat only the mutants whose inputs changed, plus a
  witness run per kill whose inputs changed.
- A run that keeps verdicts never prints a score higher than a fresh run of the same code would,
  apart from flaky tests and a change to something listed under "What goes unseen", which a kept
  kill or invalid mutant does not see either.
- A kept survivor can be stale after an edit to a scene, a resource or `project.godot`. The guide
  must say so, and say to force a fresh run.
- Timeouts always run again. On a project whose mutants hang, that is most of a rerun's cost
  (ADR-0020 measured eight timeouts as four minutes of a six-minute-twenty-four run).
- A computed `load` path, or a scene or resource load, anywhere in a mutant's walk makes its key
  depend on every script. On a project that loads scenes from its tests, that can be most mutants,
  and reuse then saves little for survivors.
- The command runner gets survivor reuse but no witnesses, since it cannot say which file failed.

## When to revisit
- The build measures, on the corpus and one real project, which scenes and resources a plain test
  run rewrites. If it is none, scenes and resources join the survivor key.
- GM-57 measures what a witness run costs on a real project. If it is not well under a normal run,
  kills are re-run normally and only survivor reuse is built.
- The build measures what share of mutants' walks fall back to every script on a real project. If
  most do, reuse saves little and the walk needs to follow scenes.
- A fresh run disagrees with a kept verdict on any mutant: that is a gap in the key, and it stops
  reuse until the key is fixed.
- Godot gains a way to report executed scripts in a headless run, which would replace the static
  walk with a recorded one.

## Evidence an implementing PR must bring
- A test where a script loaded only by a test file changes, and the mutant it decides runs again.
- A test where a scene changes: a kill is re-proved, and a survivor is kept.
- A test where a witness fails on the unmutated project, and the mutant runs normally.
- A test where a run stops part way, and the report shows `Pending`, never the old verdict, with the
  score printed as a lower bound.
- On the corpus, a run with `--reuse` after an edit gives every mutant the same verdict as a fresh
  run, with killed and timeout counted as one answer.
- `--fresh` and a deleted file each give a full run, and `--resume` behaves as before.

## Amendment: the walk, the framework addon and unparseable scripts

2026-12-23. Part 4 of the key walks from a mutated file and its covering test files to the scripts they
can load. The walk gives up, and takes every script in the project, whenever it meets something it
can't follow. Measured on the corpus and on one real project, today it always gives up. This section
says how to fix that, and why the fix alone doesn't make reuse worth building.

### What was measured
[Run 51280392213](https://github.com/kphutt/gdmutant/actions/runs/51280392213) walked from each script
outside the test framework's folder: 6 in the corpus, and 95 in beehave at `fe589153`. It used GdUnit4
v6.2.3, and in the corpus GUT 9.7.1 too. It started no Godot. The command was
`gh workflow run real-project.yml --ref measure/gm152-script-walk`, on a branch that isn't merged.

One script in each project doesn't parse: GdUnit4's own `GdUnitClassDoubler.gd`. GUT has none.

Each row of this table keeps the change in the row above it:

| Walk | Corpus: GdUnit4 tests that fall back | Corpus: GUT tests that fall back | Beehave: scripts that fall back |
|---|---|---|---|
| Today | 2 of 2 | 2 of 2 | 95 of 95 |
| Leave out the script that doesn't parse | 2 of 2 | 2 of 2 | 95 of 95 |
| Don't walk into the framework's folder | 0 of 2 | 0 of 2 | 95 of 95 |
| Look up a `uid://` autoload | 0 of 2 | 0 of 2 | 79 of 95 |

The 16 beehave scripts that no longer fall back are not test files. All 29 of its test files still do.
Most of them call `load` on a constant, which the walk doesn't follow. Following it would not be enough:
beehave's `leaf.gd` uses `Expression`, which can run code from text, and 38 other walks already stop
there.

### Decisions
**The framework's folder is hashed as a whole and not walked.** 2026-12-23. Decision: `addons/gdUnit4`
or `addons/gut` adds one hash of all its scripts to the key. Data: the table's third row. Cost accepted:
updating the framework runs every mutant again. Some calls that load a path also take an object, such
as GUT's `stub(my_double, ...)` and GdUnit4's `spy(my_instance)`. A test that passes one an object takes
every script too, because the walk can't tell it from a path. The table doesn't show that cost for these
two calls, because neither project makes them. Revisit: when a framework loads project code in a way the
three rules below miss.

- A walk that starts inside that folder, because the folder is being mutated, takes every script.
- The framework can load a project script that no test names. GdUnit4 does so for its `session_hooks`
  setting. GUT does so for four keys in `.gutconfig.json`: `pre_run_script`, `post_run_script`, `tests`
  and `dirs`. The walk starts from those scripts too, and takes every script when it can't read the
  setting.
- A test can hand the framework a path to load, as in GdUnit4's `scene_runner(path)`, `mock(path)` and
  `assert_file(path).is_script()`, or GUT's `stub(path, ...)`. The walk reads the framework's code
  today, so it falls back there. Once it stops reading it, such a call must fall back by itself. The
  exception is an argument that is a project class name, or a literal path the walk can follow. GUT's
  `double` isn't such a call, because it refuses a path. These are examples, and a missed call would
  leave a script out of the key without a sign. So GM-149 finds the full list first. It
  searches the framework's folder for every name in the walk's `_RISKY` list, except a `load` of a
  literal. Then it traces each one back to the calls a test can make.

**A script that doesn't parse affects only the walks that reach it.** 2026-12-23. Decision: a walk that
reaches such a script takes every script, and other walks don't. The walk finds its `class_name` by
searching its text, so a script that uses that name still reaches it. A script that can't be read at
all still makes every walk fall back. Data: one such script, in the framework, makes all 101 walks fall
back today. Cost accepted: a second, simpler way to read `class_name`. Revisit: when the parser reads
every script in both projects.

**A `uid://` autoload is looked up in the project's `.gd.uid` files.** 2026-12-23. Decision: an ID found
in exactly one file names that script, and any other ID takes every script. Data: the table's last row.
Cost accepted: the walk reads one more kind of file. Revisit: when Godot stores these IDs elsewhere.

### Whether to build reuse now
A mutant's walk includes each test file that covers it. So on beehave, each mutant a test covers would
still depend on every script, and an edit to any script would run it again. This is the case the
section "When to revisit" names. When most walks fall back, reuse saves little.

2026-12-23. Deferred: building `--reuse` (GM-149 and GM-150). Reopens: a real project where most test
files don't fall back under the three decisions above, or a user who asks for reuse. Collect: this
section's counts, on the next real project gdmutant is run on.

### What changes in GM-149's tests
If GM-149 is built, it makes these changes in `tests/test_reuse_key.py`:

- `test_a_script_that_does_not_parse_takes_every_script` splits in two. A walk that reaches the script
  by path or by `class_name` takes every script. A walk that doesn't reach it stays narrow.
- `test_an_autoload_the_walk_cannot_follow_takes_every_script` keeps its `uid://` case, where no file
  holds the ID. New cases cover an ID in one file, which is followed, and an ID in two, which isn't.
- New tests cover the framework's folder. A changed script there changes the key. A start inside it
  takes every script. Each script named by a setting above is reached, and a setting that can't be
  read takes every script. A computed path handed to the framework takes every script.
- A new test covers a script that can't be read at all, which takes every script even when no walk
  reaches it. No test covers that today.
