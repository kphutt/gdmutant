---
type: decision
status: active
created: 2026-12-05
---

# A GUT mutant run does not stop at its first failure

## Status
Accepted. The answer is no: gdmutant does not end a GUT mutant run early through GUT's pre-run
hook. GUT 9.7.1 has no supported way to stop at the first failure and still write the report
gdmutant reads, and the unsupported ways each change a verdict.

This ruling reads GUT's source at v9.7.1, the version `scripts/install_gut.py` pins (commit
`aeb5d4f3f7f0a6c9b5e178876d6c99b791fda605`). No Godot run was made for it. Links below to GUT's
source point at that commit.

## Context

### What a kill costs today
A GUT mutant run is one Godot process that runs the whole suite, or the selected files under
`--coverage-analysis per-file`, and writes a JUnit report. gdmutant reads only that report
(`GutRunner.command` and `_GodotJUnitRunner._execute` in
[`gdmutant/adapters/gdscript/runner.py`](../../gdmutant/adapters/gdscript/runner.py)). Once one
test fails, the mutant is already killed, but GUT keeps running every test after it.

GM-23 measured what that costs ([#421](https://github.com/kphutt/gdmutant/pull/421)). On GUT 9.7.1,
a 46 s suite of 57 of GUT's own test scripts, a killed mutant took a median 33.16 s (n=15) and a
survived one 32.23 s (n=2): a kill costs about 1.03 times a survive. So a kill pays for the whole
suite. How much of that an early stop would save depends on where the first failing test sits in
the run, and that was not measured. The saving is at most the time after the first failure, and
nothing when it is the last test.

### How gdmutant reads a GUT verdict
Three rules in `runner.py` decide what a run means. Any early stop has to keep all three.

1. **The report must be fresh.** gdmutant deletes the old report before each run (line 429) and
   raises when none appears (line 451). The loop scores that as `ERROR`
   ([`gdmutant/engine/loop.py`](../../gdmutant/engine/loop.py), line 2772), and `ERROR` is left
   out of the score (line 2781).
2. **The report must count at least the baseline's tests.** GUT skips a test file that fails to
   compile, runs the rest and exits 0. So `GutRunner._result_from_report` raises when a mutant run
   counts fewer tests than the healthy baseline (line 864). That is how a compile-broken suite
   reads as error rather than as a false survivor.
3. **A compile error in the mutated file makes the mutant invalid.** gdmutant scans the run's
   output for `SCRIPT ERROR: Parse Error` or `Compile Error`, and a mutant whose own file is named
   there is `INVALID` whatever the tests said (`loop.py`, line 2774). When the run also has no
   report or fails the drop guard, `_execute` raises `CompileFailed` instead (`runner.py`, lines
   455 to 458), and the loop still reads that as `INVALID` (`loop.py`, lines 2767 to 2768).

### What GUT 9.7.1 offers
GUT has no stop-at-first-failure option. Its command-line options are listed in
[`cli/gut_cli.gd`](https://github.com/bitwes/Gut/blob/aeb5d4f3f7f0a6c9b5e178876d6c99b791fda605/addons/gut/cli/gut_cli.gd#L113-L151),
lines 113 to 151. The nearest is `-gexit_on_success`, which only decides whether the window closes
at the end.

A pre-run hook is a `GutHookScript` that GUT runs once, before the first test, and hands the
running `gut` object
([`gut.gd`](https://github.com/bitwes/Gut/blob/aeb5d4f3f7f0a6c9b5e178876d6c99b791fda605/addons/gut/gut.gd#L762-L766),
lines 762 to 766). gdmutant already uses one for the coverage marker run (`runner.py`, line 749).
From there, a hook has three ways to try to stop a run.

- **`abort()`.** It only works before the run starts. GUT checks it once, right after the hook
  returns, then ends the run without running a test and without writing a report
  ([`hook_script.gd`](https://github.com/bitwes/Gut/blob/aeb5d4f3f7f0a6c9b5e178876d6c99b791fda605/addons/gut/hook_script.gd#L50-L57),
  lines 50 to 57, and `gut.gd`, lines 763 to 766). It cannot stop a run at a failure.
- **Quit Godot from a signal.** A hook can connect to `gut.end_test` (emitted after every test,
  `gut.gd`, line 844), see the test failed, and call `get_tree().quit()`. But GUT writes the JUnit
  report only in `_end_run`, after the last script
  ([`gut.gd`](https://github.com/bitwes/Gut/blob/aeb5d4f3f7f0a6c9b5e178876d6c99b791fda605/addons/gut/gut.gd#L471-L480),
  lines 471 to 480, and `_export_junit_xml` at line 493). Quitting first leaves no report, so rule 1
  turns every early-stopped kill into `ERROR`. That takes kills out of the score.
- **Skip the rest of the tests.** `gut.unit_test_name` is a public filter
  (`gut.gd`, lines 152 to 156). GUT checks it before every test (line 822), so a hook that sets it
  to a name no test has, after the first failure, makes GUT skip every later test and still end
  normally and write the report. But GUT's exporter leaves out every test that did not run
  ([`result_exporter.gd`](https://github.com/bitwes/Gut/blob/aeb5d4f3f7f0a6c9b5e178876d6c99b791fda605/addons/gut/result_exporter.gd#L10-L14),
  lines 10 to 14). The report then counts fewer tests than the baseline, and rule 2 turns the kill
  into `ERROR` again. GUT still makes an instance of each later script and runs its `before_all`
  and `after_all` (`gut.gd`, lines 793, 813 and 859), so some of the time is still spent.

### What making the third way work would change
The skip way gives a kill only if rule 2 changes to "a failing test outranks a short count". That
change has three costs.

- **It weakens the guard that catches GUT's skip-and-continue.** Today a mutant that breaks one
  test file's compile and makes a test in another file fail reads as `ERROR`. It would read as
  `KILLED`. A test did fail, so that kill is arguably right, but it is a change to the guard this
  adapter's crash-safety rests on, and the full run would no longer give the verdict it gives
  today.
- **It leans on GUT's internals mid-run.** gdmutant does not ship GUT; it runs whatever GUT
  version the user's project has. `unit_test_name` is public, but GUT does not document changing
  it while a run is going. A GUT release that reads the filter once, up front, would quietly
  turn the hook into a no-op. The run would then be a full run again, which is safe but silent.
- **It replaces the user's own pre-run hook.** GUT takes one pre-run hook, and a command-line value
  wins over `.gutconfig.json`
  ([`cli/gut_cli.gd`](https://github.com/bitwes/Gut/blob/aeb5d4f3f7f0a6c9b5e178876d6c99b791fda605/addons/gut/cli/gut_cli.gd#L10-L25),
  lines 10 to 25). gdmutant does not pass `-gconfig=`, so a project's `.gutconfig.json` is read.
  A project whose own hook sets up its tests, for example with `register_inner_classes` for
  doubles (`hook_script.gd`, line 37), would lose it on every mutant run. If its tests then fail
  without it, every mutant reads as killed: a score that checks nothing. A hook that loads and
  runs the user's hook first would avoid this, at the cost of reading and running their config.
  The marker run already passes `-gpre_run_script` today, so it already drops a user's hook.

Rule 3 is not at risk. GUT loads every test script while it collects tests, before the first one
runs (`test_collector.gd`, lines 33 to 39, 72 and 104 to 125), so a test file that preloads the mutated
file prints its compile error before any test. A file loaded later, inside a test, prints it when
loaded, which is before any failure that load could cause.

Some verdict labels would shift with any early stop, without changing the score. A mutant whose
first failing test comes before a test it would hang would read `KILLED` instead of `TIMEOUT`.
The engine already treats the two as one answer when it checks a selected run (`_DETECTED`,
`loop.py`, line 1865).

## Decision
gdmutant does not stop a GUT mutant run at its first failure. Every GUT mutant run keeps running
the whole suite, or its selected files, and its verdict keeps coming from GUT's full report under
the three rules above.

The reasons, in order:

1. With GUT 9.7.1, every way a pre-run hook can stop a run mid-way either writes no report or
   writes one the drop guard refuses. Each turns a kill into `ERROR`, so neither gives the same
   verdict as a full run.
2. The only way to make one of them give `KILLED` loosens the guard that catches a compile-broken
   suite, relies on GUT behaviour it does not document, and replaces a user's own hook.
3. The saving is not measured. GM-23 shows a kill pays for the whole suite, but not how much of
   the suite comes after the first failure.

## Alternatives considered

### Quit from a hook and read the verdict from the hook's own output
The hook could print a line such as "first failure in <file>" before it quits, and gdmutant could
read that instead of the report. This is a second way to reach a verdict beside the report. It
would skip the drop guard and the fresh-report rule, and both exist to stop a false result. It is
rejected for that reason.

### Run the last killing test file first (GM-57)
GM-57 runs the test file that killed a mutant last time on its own first, and falls back to a
normal run when it does not kill. It uses `-gtest`, which `GutRunner` already passes for selected
runs, and keeps every rule above. It cuts the same cost, a kill paying for the whole suite, through
a supported path. GM-23's data already reads go for it. It is the better route to this saving, and
this record does not block it.

### Run each mutant's selected files fastest first (GM-59)
Under `--coverage-analysis per-file`, a faster file that kills runs before a slow one. That shortens
nothing on its own, because GUT still runs every selected file, but it pairs with GM-57.

## Consequences
- GUT mutant verdicts and the score do not change. A kill keeps costing about as much as a survive
  on GUT.
- No new hook runs during mutant runs, so a user's `.gutconfig.json` pre-run hook still runs on
  them.
- The speed goal for kills on GUT rests on GM-57 and per-file selection, not on stopping early.
- This record found that the coverage marker run replaces a user's `.gutconfig.json` pre-run hook
  with gdmutant's own. That is a separate question and is not changed here.

## When to revisit
- GUT ships a supported option or hook call that stops a run at its first failure and still writes
  the JUnit report. That removes reasons 1 and 2.
- GM-57 is declined or built, and a measurement on a real GUT project shows kills still cost most of
  a full run. Measure where the first failing test sits in the run before reopening this.

## Evidence an implementing PR must bring
If this is reopened and built, the PR must show, on a live Godot run:

- On the corpus GUT suite, every mutant's verdict matches a full run's, with `TIMEOUT` and `KILLED`
  counted as one answer.
- A mutant that breaks one test file's compile, with no other test failing, still reads as
  `ERROR`.
- A mutant whose own file does not compile still reads as `INVALID`.
- A project with its own `.gutconfig.json` pre-run hook still runs that hook on every mutant run.
- The report the run leaves is parsed by `parse_junit_xml`, never skipped.
