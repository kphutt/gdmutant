---
type: record
status: active
created: 2026-07-18
---

# Changelog

All notable changes to gdmutant are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- `--allow-failing-tests` runs gdmutant when some of your tests already fail, with GdUnit4 or GUT.
  Those tests are left out of every verdict and listed. Before, one failing test stopped the whole
  run, and it still does without the option.
- On Linux and Windows, gdmutant now stops a mutant that uses too much memory. The limit is four
  times what your unmutated suite used, and at least 2 GiB. Before, an endless loop could fill the
  machine's memory before its time limit. The mutant counts as a timeout, and its `statusReason` in
  the JSON report says why.

### Changed

- Logic written with symbols is now mutated like the words: `&&` against `||`, and a dropped `!`.
  Before, gdmutant made no mutants for them and did not say so. Code that uses them gets more
  mutants, so its score can change.
- Statements inside a property's `set` and `get` blocks are now deleted too, like those in a
  function. Before, gdmutant made no such mutants for them and did not say so. Code that uses them
  gets more mutants, so its score can change.
- When your tests fail before any mutant is made, the error now names the test files that failed.
  Before, a GdUnit4 or GUT run said only that the suite failed.
- The summary and the GitHub job summary now list the mutants that ended as `error`, each with its
  reason. Before, they gave only the count.
- Ctrl-C now ends gdmutant with one line and exit code 130 instead of a traceback.

### Fixed

- The GitHub Action now works on Windows runners. Before, it stopped with "executable 'godot' not
  found", and a backslash in `paths` or `args` was dropped.
- `--exclude "*/vendor/*"` now also skips a `vendor` folder at the top of the project when you run
  `gdmutant run .`. Before, that folder was still mutated and counted in your score. The same goes
  for any pattern that starts with `*/`. If every file in the folder you name matches, as with
  `gdmutant run vendor`, the run now stops with an error, as it already did with a full path.
- `--json a.gd b.gd` no longer writes the report over `a.gd`. The name right after `--json`, `--html`
  or `--save-baseline` is the file it writes, and gdmutant now refuses a script there. It also
  refuses a folder before the run, where a whole run used to end without its report.
- `--since` now finds the changed lines whatever your git diff settings are. Before,
  `color.ui=always`, an external diff tool or a file marked as binary hid them, so the run said
  nothing had changed, tested nothing and exited 0.
- `# gdmutant: ignored in tests` no longer hides every mutant on its line. Only the exact word
  `ignore` does, and a `[` after it has to be closed. A dash or an underscore right after the word,
  as in `ignore-- reason`, needs a space before it now. gdmutant now warns about an ignore comment
  that has a common misspelling or sits on a line of its own. Warnings about these comments name the
  file.
- gdmutant now stops when your suite skips every test. Before, it ran on and listed every mutant as a
  survivor, though no test had checked anything. Tests that need a window can skip themselves this
  way, because gdmutant runs Godot without one.
- A survivor outside every function no longer names the function above it, in the terminal or the
  HTML report. That happened for a variable, an inner class field or a property's accessor that came
  after a function.
- A run that a time limit or a closed terminal stops now puts your source file back first, and stops
  the tests it started. Before, SIGTERM or SIGHUP could leave a mutant in the file you pointed
  gdmutant at.
- With GUT, `--coverage-analysis per-file` no longer reports an error for some mutants. They were on
  lines reached only by a test script with no tests to run, such as one that skips itself. If the
  self-check picked one, the whole run stopped. Every test runs for such a mutant now.
- A file that mixes line endings now gets back each one it had. Before, a run left every line ending
  in CRLF, and tested the mutants that way too.
- On Windows, `--command` now reads quotes inside a word, as in `--path="C:/My Game"`. Before, the
  word was split at the space, and the run ended with "the unmutated test suite failed". A word that
  needs a double quote of its own now goes in single quotes, as in `'--json={"a":1}'`.
- On Windows, gdmutant now warns when it runs a different Godot from your shell. That happens when a
  `godot.cmd` comes before a `godot.exe` on your PATH. The warning names both files. Before, a run
  could use another Godot version without saying so.
- With `--jobs`, each worker now gets its own save folder (`user://`) even when your project names one
  for a single platform, such as `config/custom_user_dir_name.windows`. Before, the workers shared
  that folder, so tests that write files there could break each other. A name set in `override.cfg`,
  in the file that `config/project_settings_override` names, or below a project description with a
  line that starts with `[`, had the same effect.
- The GitHub job summary no longer says your tests caught every mutant when no test judged one.
  That happened when a run had no mutants, or when no test reached any of them.
- When you leave out `--project` and name a script in a folder inside your project, gdmutant now
  tells you which `--project` to pass. Before, it said that the GdUnit4 or GUT addon was missing.
- With GUT, gdmutant now runs a project whose `res://.gutconfig.json` sets `junit_xml_timestamp`.
  Before, every run stopped with `GUT wrote no report`. The report GUT writes for gdmutant is now
  `reports/gut_results`, with no `.xml`, so update any `.gitignore` line or CI step that names the
  old file or matches `*.xml`.
- A script that starts with a byte-order mark now gets mutated, as Godot runs it too. Some Windows
  editors write that mark. Before, gdmutant stopped with "not valid GDScript" when you named the
  file, and left it out of a directory run.
- A `.gdmutant.toml` that starts with a byte-order mark is now read, where a run stopped with
  "Invalid statement". One that is not UTF-8 now gets an error that names the file and exit code 2.
  Before, it ended with a traceback and exit code 1.
- `--resume` and `--load-baseline` now refuse their file when a C# script in the project has changed
  since it was written. Before, you could edit a C# test, resume, and get the old verdicts back.
- With GUT, `--coverage-analysis per-file` now runs your project's own pre-run hook, the
  `pre_run_script` in `res://.gutconfig.json`, while gdmutant records which lines your tests reach.
  Before, that recording left the hook out, so a line only the hook reaches could read as `no
  coverage`. A hook that fails to load or errors stops the run, and the error names it.
- The HTML report now marks the right characters on a line that has an emoji before the change.
  Before, the marks after the emoji sat too far left.
- The GitHub Action now works when `project-path` has a space in it and `paths` is empty. Before, it
  stopped with `cannot read` and part of the path.

## [0.1.13] - 2026-12-23

When your tests miss a changed comparison or boolean operator, gdmutant 0.1.13 suggests a test that
uses the expressions in your own code. A `--coverage-analysis` run can now go on when a test fails
only while gdmutant records which lines your tests reach. A symlink loop or a broken link in a
project no longer crashes a parallel run, a coverage run or `--save-baseline`.

### Changed

- The README now asks for GUT 9.4 or later. The five older GUT 9 releases tried, 9.0.1 to 9.3.1,
  don't load in Godot 4.7.2.
- A surviving comparison or boolean now names your own code in its `start` line: "Add a test where
  `a_speed` equals `b_speed`", not "with two equal operands". For `and` or `or`, it asks for a test
  where exactly one of the two sides is true. The terminal, the HTML and JSON reports and the job
  summary all show it. On a line gdmutant can't read with certainty, the general advice stays.
- A test that passes in the baseline but fails in the `--coverage-analysis` marker run no longer
  stops the run, when that is the only problem. With `per-file`, the test files that failed run for
  every mutant, along with the files that reach it. With `all`, every mutant runs the whole suite.
  Neither reports a mutant as `no coverage` in such a run, and gdmutant prints a line that says so
  and names up to 10 of the files that failed. `per-file` still stops when it can't match a failing
  test to a file it ran.
- When the marker run can't tell which lines no test reaches, the console summary and the job
  summary now say `not reported` and why, where they gave a `no coverage` count of 0. That is when
  tests failed in it, or no marker recorded a hit for any of the run's mutants.
- The summary line for `per-file` now says mutants ran only the test files chosen for them, because
  a file that failed in the marker run is added to the ones that reach a mutant.
- When a marker run stops for another reason and tests failed in it too, the error now names their
  test files, up to 10. The message for a suite that depends on the order of its files names them
  the same way, so two files with the same name in different folders read apart.
- On Windows, the error for a missing `godot` now says that the .exe in the download is named after
  its version, and shows how to pass it with `--godot`. `--runner command` doesn't show this hint.

### Fixed

- `--coverage-analysis per-file` no longer reports `no coverage` for a line that a test reaches only
  when the test files run in reverse order. Every test runs for such a mutant now.
- On Python 3.12, a script or project folder in a symlink loop no longer ends a command with a
  `RuntimeError` traceback. Naming one as the code to mutate gives a plain error instead. With
  `--jobs 1`, a run whose report file is in a symlink loop stops before it deletes anything, with an
  error that says so.
- A surviving comparison's explanation no longer says your tests run the line. It now says no test
  checks the line with an input the two operators decide differently, which is also true when no
  test reaches it. The explanation for a removed `not` and the survivor reference are corrected the
  same way.
- A project that holds a symlink loop, a link to a missing file, or a link to a folder above it no
  longer ends a run with a `shutil.Error` traceback under `--jobs` above 1, `--coverage-analysis` or
  `--save-baseline`. The copies of the project leave such a link out, and a warning names it.

## [0.1.12] - 2026-12-12

gdmutant 0.1.12 finishes `--coverage-analysis` runs that used to stop with an error: a change with
nothing to mutate, one whose lines cannot be marked, and one that no test reaches. When a time limit
stops a run, the error now names the limit and the setting that raises it.

### Changed

- The guide now says that the few no coverage mutants in the self-check sample do run, against the whole
  suite, and that the console and job summary spell `CompileError` as `invalid` and `RuntimeError`
  as `error`.
- The README now opens with a before-and-after example of one mutant, names the kinds of bug
  gdmutant finds and the test runners it builds on, and says what `--json` writes, what each
  exit code means, and how to work through survivors.
- The README now tells you above the Quickstart that gdmutant is at 0.x, that issues are welcome and where
  to read how to help (`CONTRIBUTING.md`). Its `gdmutant init` paragraph links to the guide's Project
  config section.
- `CONTRIBUTING.md` no longer lists coverage-gated mutant selection as out of scope. It links the
  non-goals in `AGENTS.md` instead of copying them, and points to `AGENTS.md` for the individual
  commands. It now asks for the mutation check on any change to code lines, before the PR opens and
  again after each later change, not only for pure logic.
- The README no longer claims Godot 4.3. It now says Godot 4.5+ for gdUnit4 and the command runner and
  4.7+ for GUT, the oldest versions CI runs each one on, and a test keeps it that way.
- The guide's Contents now lists every section, including splitting a run across machines, resuming,
  coverage analysis and how long a mutant gets, and a test keeps it that way. "What makes a run fast"
  now says five things change a run's cost, which is how many it lists.
- The guide and the survivor reference now say that `--coverage-analysis per-file` reports `no coverage`
  too, not only `all`. The survivor reference's title is now "Survivor reference", the name the README
  links it by. A test keeps both changes.
- The survivor reference now lists the lifecycle boilerplate checked for automatic suppression
  (`_notification`, a field set to `null`, default parameter values on `_init` and on helpers), and
  says why each is still mutated and scored: no Godot documentation page guarantees a test cannot
  see the change. Scores do not change. A test checks that gdmutant suppresses none of them.
- When the unmutated suite or the coverage marker run runs past its time limit, the error now
  names the limit in seconds and says to raise `--timeout` or the `timeout` key in `.gdmutant.toml`.
  `--help`, the guide and the file `gdmutant init` writes now say that `--timeout` limits those two
  runs as well as each mutant.

### Fixed

- A `--coverage-analysis` run no longer stops when no test reaches any of the code being mutated, for
  example a `--since` change inside a function no test calls. It says so and runs every mutant
  against the whole suite, as with coverage analysis off, so each one no test catches is reported as
  survived and not as no coverage. The score is the same either way.
- A run that stops on an error now prints the GUT runner's warning "warning: test collection was
  non-deterministic. ..." on stderr first, as a finished run does. This covers a baseline error (for
  example coverage analysis that cannot be trusted, after a marker run collected more tests than
  the baseline) and a source file that cannot be written mid-run, a journal or saved baseline that is
  refused, or a source outside the project. The exit code is unchanged.
- `--save-baseline` now prints the GUT runner's warning on stderr when it writes the saved baseline
  and when it cannot write it, as it already did when it stops on a baseline error. Stdout and the
  exit codes are unchanged.
- A project script in a symlink loop no longer stops a run that writes or reads a `--resume` journal
  or a saved baseline with a `RuntimeError`.
- In the GitHub Actions job summary, a file name or a changed line that holds a backtick now shows as
  one code span in the "No coverage" list and in each surviving mutant's heading and change note, as
  the Invalid list already did.
- In the GitHub Actions job summary, a changed line with a very long run of spaces no longer
  slows the report: the time was growing with the square of the run's length (0.9 s for 16,000 spaces) and now grows
  with the length.
- A run with `--coverage-analysis all` or `per-file` no longer stops on "the coverage marker run
  was not clean ... no marker recorded a single hit" when there was nothing to mark. A run with
  nothing to mutate, such as a `--since` run whose changed lines hold no mutant, now ends with 0
  mutants and a clean exit. A run whose mutants all sit where no marker can go, such as a changed
  `const` line, now runs each of them against the whole suite, as with `--coverage-analysis off`.

## [0.1.11] - 2026-12-11

gdmutant 0.1.11 lists each invalid mutant and the reason it never ran, where 0.1.10 printed only
their count. A project that treats a Godot warning such as `unused_variable` as an error is where
they show up.

### Changed

- The README Quickstart now copies the example project and mutates the copy. A CI job checks that
  it still reports the survivor the README shows. (#551)

### Fixed

- Invalid mutants are now listed with their file and line, the change and why each never ran, as
  survivors are. (#562)
  - The console summary lists them under `Invalid (N):`, shows the first ten and counts the rest.
  - The GitHub Actions job summary (`--report step-summary`) lists them under `### Invalid (N)`, also the first ten.
  - In the JSON report each `CompileError` mutant carries the reason as `statusReason`.

## [0.1.10] - 2026-12-07

gdmutant 0.1.10 helps long runs finish sooner and shows where their time goes. A run can now be
split across parallel CI jobs and merged back into one report. Parallel runs also start faster on
projects with a long git history. Each run now reports time per result and its slowest test files.

### Before you upgrade

Parallel runs now copy your project without a `.git` folder or file, for the baseline and
every worker. This makes `--jobs` runs start faster on projects with large histories. Only a
test run that reads the git history from the project folder breaks: its baseline now fails,
so run it with `--jobs 1`. Tests that do not read the git history work as before. (#482)

### Added

- `--shard k/n` runs slice k of n of a run's mutants, so CI jobs can split a run.
  `gdmutant merge-reports REPORT...` merges the slices' `--json` reports into the whole run's
  report and score, and refuses an incomplete or mixed set. It takes `--json JSON_PATH` and
  `--html HTML_PATH`. [See the guide](docs/gdmutant-guide.md#splitting-a-run-across-machines).
  (#491, #503)
- With `--coverage-analysis` on, `--save-baseline FILE` works out once which tests reach which
  lines, and `--load-baseline FILE` gives that to each `--shard` slice so no slice repeats it. Each
  slice still runs your tests once on the unchanged project first. (#501)
- The run summary shows how long mutants took for each result (killed, survived, timeout) as a
  median and a 90th percentile, in lines such as `time per killed mutant:`. A mutant carried over
  from a `--resume` file has no time in this run and is left out. (#421)
- A run ends with a `Slowest test files` list, or a line saying per-file times are unavailable.
  (#490)

### Changed

- With `--since`, `--report step-summary` lists at most 7 survivors for each changed file and
  ends with a `+K more survivors not shown` line. The score and the JSON and HTML reports are
  unchanged. [See the guide](docs/gdmutant-guide.md#job-summary). (#525)
- With survivors and coverage analysis off, a run now says some survivors may be lines no test
  reaches, and that `--coverage-analysis all` tells the two apart. (#524)
- `gdmutant --help` points to `gdmutant run --help` for the run options and to the README
  Quickstart. (#523)
- With `--coverage-analysis per-file`, each mutant runs only the test files that reach it. Under
  `--jobs` there, the costliest mutants now start first, so a slow mutant no longer finishes the
  run alone. (#493)
- gdmutant is now verified against Godot 4.5.2 with gdUnit4 at every release, alongside Godot
  4.7.2 with gdUnit4 and GUT. (#510)

### Fixed

- Two gdmutant processes starting at the same time on a machine with no gdtoolkit grammar cache
  no longer crash with `FileExistsError`. (#514)
- A `--jobs` run deletes the workers' save-data folders (Godot's `user://`) that a killed earlier
  run left behind, and never a running one's. (#468)

## [0.1.9] - 2026-11-28

Two fixes, both from @normanthesquid. A mutant whose file Godot cannot compile is now scored
`invalid`, and on Windows a test command no longer leaves processes running.

### Changed

- On Windows, once a test command finishes or times out, gdmutant stops every process it started.
  That includes one meant to outlive it, such as a build server. Under `--jobs`, turn off
  build-server reuse (for example MSBuild's node reuse).
  [See the guide](docs/gdmutant-guide.md#parallelism). (#368, thanks @normanthesquid)
- Under GdUnit4 and GUT, a file that fails to compile in the baseline run, and is not being
  mutated, now gets a warning. It starts
  `warning: in the unmutated project, these files did not compile:` (#373, thanks
  @normanthesquid)

### Fixed

- Under GdUnit4 and GUT, a mutant whose own file Godot cannot compile is now scored `invalid`,
  where before it could score `error` or count as killed. A baseline run in which a file to
  mutate does not compile is now refused. (#373, thanks @normanthesquid)
- On Windows, a timed-out test command's child processes are now stopped even if the command
  itself has already exited. (#368, thanks @normanthesquid)

## [0.1.8] - 2026-11-26

Resumable runs with `--resume`, and two cases that 0.1.7's temporary-folder fix missed. Nothing
changes how runs are scored.

### Added

- `--resume FILE` saves verdicts to FILE, so running the same command again finishes a stopped
  run. FILE is refused if a project script or shader, a setting that can change a verdict, or the
  gdmutant version changed. Scenes, resources and `project.godot` are not checked.
  [See the guide](docs/gdmutant-guide.md#resuming-a-stopped-run). (#379, thanks @normanthesquid)

### Changed

- The GitHub Action examples use the release tag, such as `@v0.1.8`, instead of a commit ID.
  Commit-ID pins still work. (#377)

### Fixed

- A temporary folder gdmutant can't delete no longer ends the run in two cases 0.1.7 missed. They
  are Linux with Python older than 3.12.16, and a folder whose permissions can't be reset.
  gdmutant prints `warning: could not delete the temporary folder <path> (something may still be
  using it). Delete it once nothing is.` and carries on. (#382)

## [0.1.7] - 2026-11-14

Fixes for parallel runs and noisy test output.

### Changed

- `--jobs` workers no longer write Godot's log file. `--godot-file-logging` turns it back on.
  (#370, thanks @normanthesquid)
- A mutant scored `error` now says why in the report. (#361, thanks @normanthesquid)
- Verified against GdUnit4 6.2.3. (#372, thanks @normanthesquid)
- On Linux and macOS, each test command now runs in its own session, so it keeps running if
  gdmutant itself is killed. (#367, thanks @normanthesquid)

### Fixed

- A mutant that floods GdUnit4 or GUT output no longer runs gdmutant out of memory. (#358,
  thanks @normanthesquid)
- A timed-out test command now stops its child processes too, such as a Godot started by a
  wrapper. (#367, thanks @normanthesquid)
- A temporary folder gdmutant can't delete no longer costs you the run's report. (#366,
  thanks @normanthesquid)

## [0.1.6] - 2026-11-09

This release changes no code. It corrects the GitHub Action example on the PyPI project page.
Apart from that and the version number, the package is the same as 0.1.5.

### GitHub Action example

- The 0.1.5 PyPI page shows 0.1.4's commit labeled as v0.1.5. PyPI keeps each version's page as
  uploaded, so that page stays wrong. This release's page pins `bf611f7`, the real v0.1.5 commit,
  with the matching label. That action runs the same code as 0.1.6. (#360)
- From now on, each release's page pins the release before it, with that release's own commit. A
  release cannot pin its own commit, because a commit cannot contain its own hash. (#360)

## [0.1.5] - 2026-11-08

This release makes parallel runs faster and more accurate, and lets you skip slow GdUnit4 tests.
Three of these changes come from @normanthesquid. Thank you.

### Before you upgrade

`--jobs N` now runs your tests in an empty `user://` (the folder Godot keeps a game's saved data
in). If your tests rely on files already sitting in your real `user://`, the run now stops with a
message. Have the tests create those files, or use `--jobs 1`. (#318)

### Parallel runs (`--jobs N`, which tests N mutants at a time)

- Workers are now shared across all source files, so they no longer wait between files. This change
  alone doesn't change any score. (#334, thanks @normanthesquid)
- Each worker now gets its own `user://`, so tests that write there no longer collide. Before, that
  could make a mutant your tests missed count as caught, so the score could be too high. If you used
  `--jobs N` and your tests write to `user://`, run again to get the right score. (#318)
- A file outside `--project` is now refused before any tests run, even when it has no mutants.
  (#346)

### Skipping slow tests (GdUnit4)

- The new `--exclude-tests <entry>` flag leaves tests out of a run. An entry is a suite name, part
  of a `res://` path, or `suite:test`. You can also set `exclude-tests` in `.gdmutant.toml`. GUT and
  command runs refuse the flag, and ignore the setting with a note. (#335, thanks @normanthesquid)

### Other changes

- A test command that floods its output (`--runner command`) no longer runs gdmutant out of memory.
  (#333, thanks @normanthesquid)
- `.gdmutant.toml` can now set `project` to its own folder, such as `project = "."`, without
  `--trust-config`. Any other folder still needs it. (#324)
- The progress line now ends on the right count, and prints it once. (#345)

## [0.1.4] - 2026-10-03

### Added

- `--coverage-analysis all`, a new verdict for mutants no test reaches. Before any mutant runs,
  gdmutant runs your whole suite once on a throwaway copy of the project with a small marker in
  front of each mutated statement, and records which markers fired. A mutant whose statement no
  test reached is reported as `no coverage` (`NoCoverage` in the JSON report) without running it.
  Every other mutant runs exactly as before. It is scored like a survivor, so the mutation score
  does not change. It is listed apart from the survivors in the console, the JSON and HTML reports
  and the job summary, because "no test runs this line" and "a test runs it but checks nothing"
  need different fixes. The marker run must be clean or the run stops and says why: every test
  passes, no `SCRIPT ERROR` anywhere, the markers' record exists and holds at least one hit, and
  the test count matches the unmarked run. A few `no coverage` mutants are also run for real as a
  check on every run, and a disagreement stops the run. It is off by default, and stays off: all
  three settings were measured on three real projects first, and the guide's "Why coverage analysis
  is off unless you ask for it" says what that found. It works with all three runners, and needs
  `--godot` even with `--runner command`.
- `--coverage-analysis per-file`, which does all of that and then runs each remaining mutant
  against only the test files that reach it. This is the setting that saves time. The marker run
  becomes two passes, the suite forwards and then the same test files in the opposite order, and a
  line is only run against a chosen few test files when both passes credit it to exactly the same
  ones. A line reached while no test file was running, and a line the two passes credit
  differently, both run the whole suite as before. It needs `--runner gdunit4` or `--runner gut`:
  an exit code cannot say which tests ran, so a custom `--command` is refused rather than quietly
  run in full.

  Three things keep it honest, because a map that drops the one test file that could kill a mutant
  would turn a kill into a survivor and nothing else in the run would say so. A kill from a
  selected run is confirmed by running the same test files once against your unmutated source; if
  they fail there too, the kill was not the mutant's, so it is re-run against the whole suite and
  counted as order-coupled. A sample of selected mutants also runs against the whole suite and the
  two verdicts must match, with the new `--coverage-self-check` flag setting how many (`all`
  checks every mutant both ways). And if the reverse pass has failing tests while the forward one
  was clean, the suite depends on the order its files run in, so gdmutant says so, names the files
  that failed, and runs without selection for the rest of that run. The summary reports what the
  selection bought: how many mutants ran a subset, the mean share of the suite a mutant ran, and
  the order-dependent and order-coupled counts.
- `--coverage-self-check N|all`, how many of coverage analysis's own decisions are re-run against
  the whole suite to confirm them. Three of each kind by default, as before.

### Changed

- A mutant's time budget is now built from measured parts instead of one multiplier on the whole
  baseline run, and a mutant that runs out of it is re-run before it counts as a hang. The budget
  used to be ten times the baseline's wall-clock, multiplied again by the worker count under
  `--jobs N`. It is now `2 x (the time your tests took) + 8 seconds + (your framework's startup)`,
  with the same 10 second floor and 10 minute cap, and no worker multiplier at all. Your test
  framework's report says how long the tests themselves took, and whatever is left of the baseline
  is Godot booting and the framework starting up. No mutation can make a process boot slower, so
  that part is now added back as measured rather than multiplied. On a small Godot suite it was
  98% of what was being multiplied by ten. The worker multiplier also cancelled the parallelism on
  exactly the mutants that hang: N hanging mutants across N workers, each allowed N times the
  budget, took as long as running them one at a time. Eight concurrent Godot processes were
  measured to cost 28%, not 700%, so that allowance moved into the constant. With
  `--coverage-analysis per-file`, a mutant is budgeted for the time its own test files take rather
  than the whole suite's.

  A tighter budget on its own would just move the risk: a slow suite recorded as a hang is a kill
  that never happened, and the mutation score goes up for nothing. So a mutant that runs past its
  budget is now run once more, on its own, under a much larger one that lets the tests take ten
  times as long. If it finishes, it was never stuck and its real verdict is what gets reported.
  Only the mutants that ran long pay for this. The summary says what happened: `reprieved` counts
  the mutants that would have been false kills, and a run with timeouts always states how many of
  them a second run confirmed, including when the answer is none. `--timeout` still overrides
  everything, and now also turns the second run off: you named a number, so gdmutant uses it. The
  measurement, the chosen numbers and the verdict-by-verdict comparison against the old budget are
  in [ADR-0020](docs/decisions/0020-a-measured-time-budget-and-a-confirmed-timeout.md).
- gdmutant's own work per mutant is faster. Every mutant is re-parsed to check it is still valid
  GDScript, and that check now skips gathering position data it never used. Over 54,677 mutants
  from three real GDScript projects, it gave the same valid or invalid answer every time. On the
  largest benchmark workload, the engine loop went from 22.2 to 17.4 seconds (median), about 22%
  faster. The run behind that, and what it does not cover, is recorded in
  [docs/benchmarking.md](docs/benchmarking.md#measurements-a-release-note-quotes). Time spent
  inside Godot running your tests is unchanged.

### Fixed

- Captured child-process output is decoded as UTF-8, not the machine's code page. A whole stream
  could vanish silently, `SCRIPT ERROR` line included, so a mutant could get the wrong verdict. My
  stopgap was `PYTHONUTF8=1`, which no user of the published CLI should need.
- The HTML report's "survived" filter no longer includes mutants no test reaches. A `no coverage`
  mutant shares the survivor's red color, but it is a different problem ("no test runs this line"
  rather than "a test ran and missed it"), and filtering to survivors now shows only the second
  kind.
- The HTML report's file index now sorts and displays each file's survived and no-coverage mutants
  added together, not survived alone. A file whose only undetected mutants are no-coverage ones
  used to sort, and read, as if it had none, even though its score already counted them.

## [0.1.3] - 2026-09-20

### Added

- The GitHub Action's `runner: command` mode now has its own `command` input, matching the
  first-class inputs `gdunit4` and `gut` already get (`tests`, etc.). Previously the only way to
  supply the test command was through the generic `args` passthrough (`args: --command "..."`),
  undocumented until recently.
- `gdmutant init`, a new subcommand that writes a starter `.gdmutant.toml` so nobody has to
  hand-write the first one. It sets `tests` to the usual default and, when a test addon (the plugin
  folder a Godot project installs, gdUnit4 or GUT) is already present, sets `runner` to match. Every
  other config key is written as a commented example. It refuses to overwrite an existing
  `.gdmutant.toml` unless you pass
  `--force`, because silently replacing a hand-tuned config is the one genuinely destructive thing
  this command could do.
- `--jobs auto`, which picks a worker count instead of making you choose one. The ceiling is the
  machine's processor count, and it is only a ceiling: before starting each additional worker,
  `auto` checks the system load average (a rolling measure of how busy the machine is) and holds
  off while that number is high, for up to 30 seconds before starting the worker anyway, so a
  mutation run shares a machine rather than taking it over.
  Windows has no load average, so there `auto` sets the ceiling and starts workers freely. An
  explicit `--jobs N` never throttles, which is unchanged.
- The HTML report's masthead and footer now say what produced the report and link to the project's
  GitHub page. A report often reaches someone who has never heard of gdmutant, and previously the
  page gave them nothing to follow. Frank, the project mascot, appears in the masthead. Hovering
  over him or giving him keyboard focus makes him wink, and he also winks on his own every 9 to 23
  seconds while the page is open.

### Changed

- `--json`/`--html` report-written confirmations now print the resolved absolute path, not the
  relative string typed on the command line, so the report is findable regardless of the process's
  working directory. A write-error message still echoes the literal path as typed, so a mistyped
  path's typo stays visible.
- User-facing paths are now normalized to forward slashes on every operating system, instead of
  following the host's own separator. That covers the console `--dry-run` mutant listing, the
  survivor blocks, the per-file score lines, the per-file "mutating ..." progress line, the list of
  directory files skipped because they did not parse, the warning printed when every mutant
  survives, the warnings and errors that name a file about to be mutated (uncommitted changes,
  `--require-clean`, a source outside `--project` under `--jobs`), the GitHub Actions job-summary
  Markdown, and the JSON/HTML report's `files` map keys. A Windows run previously showed
  `corpus\turn_order.gd` in some of those places and `corpus/turn_order.gd` in others, so a single
  report disagreed with itself. Reports generated on Windows and on Linux for the same source tree
  now read identically and share the same keys. Only the separators change: a path keeps the case
  and the relative or absolute form it was given in. Diagnostics that echo a path the caller typed
  for something gdmutant could not find or write (a config error, a write failure) still print it
  literally, so a mistyped path's typo stays visible.

### Removed

- The `--report-path` CLI flag and `.gdmutant.toml`'s `report-path` key. GdUnit4 always forces
  `-rc 1`, so it only ever writes its report to one fixed location. A user-set read path could only
  diverge from that hardcoded write path and break the run. gdmutant now locates the report
  internally on both the GdUnit4 and GUT paths, with no override.

### Fixed

- The numeric operator now mutates every numeric literal form, not just bare decimal integers. A
  float, a hex or binary literal, and a digit-separated form (`0.5`, `0xFF`, `0b1010`, `1_000_000`)
  each used to produce zero mutants while the score read as though the line were covered, which is
  the wrong direction for a testing tool to be wrong in. Floats were the costly half: on a Godot
  codebase, deltas, speeds, damping, thresholds and tween durations are almost all floats. The rule
  is one bump of the literal's last written digit, so an integer moves by 1 and `0.016` moves to
  `0.017` rather than to a `1.016` that any test reaching the line would kill. A mutant keeps the
  shape it was written in: zero padding, digit separators, hex digit case, a bare or trailing
  decimal point, and an exponent suffix all survive the bump. A float bump the IEEE-754 double
  cannot represent is skipped: past roughly 17 significant digits, ±1 in the last written place
  lands on the same value, which would be an identical program no test could ever kill.
  `0.0174532925199432957`, a degrees-to-radians constant real Godot code carries, would otherwise
  yield two of those. Only the unrepresentable side is dropped, so a literal with one representable
  bump still yields it.
- gdmutant no longer treats the `/` in a Godot node path (`$Sprite2D/Label`) as a division, or the
  `%` of a unique node name (`%HealthBar`) as modulo. Sites were selected by token text alone, so
  every path separator became an arithmetic mutation site. The mutant is not a changed program: it
  addresses a different node. The re-parse check could not catch it either, because
  `$Sprite2D*Label` is valid GDScript. Measured over three real projects, these were 20% of all
  arithmetic mutants generated, each one either a fake kill inflating the score or a survivor
  pointing at a `/` that was never arithmetic.
- A very long decimal literal (over 4300 digits, past Python's limit on converting a string to an
  integer) no longer aborts the whole run with an unhandled error. That site simply yields no
  mutant instead.
- The line printed before a parallel run no longer announces more workers than the file has
  mutants. A 3-mutant file under `--jobs 16`, or under `--jobs auto` on a 16-core machine, said
  "Running 16 at a time" while only 3 workers ever started. It now says "Running up to 3 at a
  time". It stays "up to" because a mutant that fails the re-parse check is only discovered after
  that line prints, and needs no worker.

## [0.1.2] - 2026-08-07

### Fixed

- The GitHub Action's "Install gdmutant" step now installs the real, published PyPI package
  (`pip install gdmutant==X.Y.Z`, derived from a consumer's pinned version tag) instead of a git
  clone of gdmutant's own source. gdmutant has been on PyPI since v0.1.0, but the Action kept
  installing from git the whole time — a `TODO(launch)` comment left unaddressed since then. A
  git-install escape hatch (`ref:`) still exists for testing an unreleased commit, and a
  SHA/branch-pinned `uses:` line still falls back to it automatically, since PyPI has no notion of
  an arbitrary commit.
- The README banner (`.github/assets/banner.png`) no longer renders squished on PyPI's narrower
  description column: it set a fixed `height="320"` alongside `width="1200"`, so `max-width:100%`
  shrinking the display width left the literal height unchanged while stretching the pixel content.
  Dropped the `height` attribute, matching the README's other two screenshots. v0.1.1's PyPI
  description is already frozen and can't be fixed retroactively; this applies starting with this
  release.

## [0.1.1] - 2026-08-06

### Added

- A "GitHub Actions" section on the README: the Action shipped in 0.1.0, but nothing on the
  README told a visitor it existed.

### Fixed

- `--runner command` now catches a Godot runtime `SCRIPT ERROR` in the test command's output and
  reports it as a failure regardless of exit code. GDScript has no exceptions, so a runtime error
  mid-test previously could leave a hand-rolled harness's own exit code at 0 even though the test
  never finished, reading as a false survivor. See `docs/decisions/0015`.
- `action.yml` and the CLI guide's `uses:` example both still carried a literal, never-filled-in
  `REPLACE_WITH_THE_RELEASE_COMMIT_SHA` placeholder after the real 0.1.0 release. Filled in with
  the actual `v0.1.0` tag commit.

## [0.1.0] - 2026-08-04

gdmutant mutates real GDScript and reports survivors end-to-end via the standalone `gdmutant run`
CLI.

### Added

- AST-based mutation of GDScript via [gdtoolkit](https://github.com/Scony/godot-gdscript-toolkit),
  with a re-parse validity guard so invalid mutants are never run.
- Operators: comparison, boolean, arithmetic, constant, numeric-literal, compound assignment,
  modulo, unary-not, and statement-deletion.
- Generation-time exclusions for token positions the language itself rules out as meaningful
  mutants, so they never reach the report as survivors: a `%` used for string formatting, a `+` that
  is string concatenation (GDScript's `String` defines no `-`), a `+=` that appends to a string (same
  reason), and a property declaration's initializer whose stored value no getter can read back.
  These change the mutation score, and upward: an excluded mutant leaves the denominator instead
  of counting as a survivor. That is deliberate and is the honest direction: the language already
  settles all four, so none is a gap a test could ever have closed. The first three are invalid
  GDScript, and the property initializer is valid GDScript whose mutant is inert, because the value
  it stores can never be read back. It does mean, though, that a score is not comparable across a
  version that added an exclusion. Each is recognised from the parse tree only
  where the shape is certain (a `String`-typed *variable* is still mutated), because reporting noise
  is a smaller failure than hiding a real gap. `docs/survivors/README.md` states the full list and
  its effect on the score for users.
- Framework-agnostic test runners over one shared runner contract (a runner-agnostic adapter seam):
  GdUnit4 and GUT as first-class peer JUnit-XML adapters (`--runner gdunit4` / `--runner gut`,
  neither privileged in the engine), plus an exit-code runner (`--runner command`) for any headless
  harness without JUnit output, no addon required. Every runner upholds a crash-safety guarantee: a
  load/compile crash surfaces as a kill or error, never a silent zero-test pass. A whole-run
  `tests == 0` check catches the empty-report shape, but GUT needs more: it skips a suite that fails
  to compile, runs the rest green, and exits 0, so the adapter also treats any run whose test count
  drops below the healthy baseline's as an error, with a non-determinism canary that warns (never
  errors) when a later run reports more tests than the baseline.
- Multi-file and directory targets: mutate several files or a whole directory in one pass with a
  per-file breakdown and one aggregate mutation score.
- `--jobs N` runs N mutants in parallel, each on its own copy of the project so in-place mutation
  can't collide: same verdicts as a serial run (process isolation, the per-mutant timeout is scaled
  by N so contention can't cause a false timeout), just faster (measured ~3× at `--jobs 4` on a real
  GdUnit4 module).
- Test suites are skipped by default on directory targets (by `test/`/`tests/` folder, `test_*.gd` /
  `*_test.gd` / `*Test.gd` name, or `extends GdUnitTestSuite` / `GutTest`), with an `--exclude` glob
  (and a `.gdmutant.toml` `exclude` list) to skip anything else.
- Reports: a console survivor summary that explains each gap (what's untested, why it matters, where
  to start a test), the
  [`mutation-testing-elements`](https://github.com/stryker-mutator/mutation-testing-elements) JSON
  schema (`--json`), and a genuinely self-contained HTML report (`--html`): one file with every
  style, script and image inlined, so it opens with no network at all and works as a CI artifact or
  an email attachment. It marks the exact changed characters in your source, groups mutants into
  findings (one spot, one operator, the unit of work a single test closes), and inlines the
  per-operator survivor reference so an offline reader can still look up what an operator means. A
  multi-file run opens on a file index ordered by survivors. Replaces an earlier page that inlined
  the report JSON but loaded the generic viewer from a CDN, and so rendered blank offline.
- Every finding in the HTML report has an address: `path:line:column:operator`, the tuple it
  was grouped by, so it is the same string every time the report is regenerated from source that has
  not moved. The selected finding lives in the URL, so a reload keeps your place and "look at this
  survivor" is a link you can send. A link that no longer resolves falls back to the file it named,
  or to the file index, and never to the wrong finding.
- The HTML report shows each file by its project-relative path. A report is made to travel, and an
  absolute path from the machine that produced it carries that machine's username and directory
  layout into every row while telling a reader nothing they can act on. A file genuinely outside the
  project keeps its absolute path, because there is no shorter honest name for it. This changes what
  the page *displays*, and the displayed path is what a deep link is keyed on. Note the limit: the
  `--json` report and the copy of it embedded in the HTML file are both unchanged, because their
  keys are identifiers other tooling resolves. A report file still contains the absolute paths, it
  just no longer shows them.
- The embedded report is downloadable from the page, so the JSON in a report someone mailed you is
  reachable without View Source. No request and no new data, the bytes are the page's own. The
  toolbar button now says `JSON`, not just a bare down-arrow, and the download itself is indented
  (`json.dumps(..., indent=2)`), matching what `--json <path>` writes to disk instead of one
  unreadable line.
- The file index sorts on any column (score, file, survived, caught, mutants), ascending or
  descending. Most survivors first stays the default, because it is the only order that answers
  "where do I start". Score would rank 1 survivor in 5 mutants level with 100 in 500.
- The header's rare-status counts are clickable, and reach the mutants behind them through the
  filter the file view already has. The three stay three things: a timeout is a kill and only a
  performance signal, a compile error is the re-parse guard working, and a runtime error is the
  actionable one, a valid mutant that ran and measured nothing because the harness fell over.
- The browser's back button returns to the file index instead of leaving the report. Structural
  moves (opening a file, going back to the index) get a history entry. Stepping between findings
  still does not, so a long file cannot bury the reader under a back press per finding.
- `.gdmutant.toml` for persisted per-project flags, and `--dry-run` to list mutants without running
  Godot.
- Live self-test against real Godot in CI, pinning both runner paths to exact per-mutant outcomes.
- A GitHub Action, so a consumer's CI runs gdmutant from a few lines of `uses:` YAML instead of a
  hand-rolled install step: it sets up Python and Godot, installs gdmutant, runs it against the
  consumer's project, and writes the surviving mutants (with their explanations) to the job
  summary, right where a reviewer already looks.
- `gdmutant example` writes a small bundled GDScript file (`gdmutant-hello-world.gd`) to try
  `--dry-run` on, so the Quickstart no longer asks a first-time reader to hand-copy a snippet into
  a file themselves. Refuses to overwrite an existing file of the same name.

### Changed

- `--progress none` now silences the whole progress stream, not just the heartbeat: the plan
  line, the heartbeat, the per-mutant lines, the closing wall-clock line, and the "preparing the
  project" / "running the unmutated (baseline) suite" notices are all gone. `auto` and `plain`
  still print all of it. The console summary, survivor blocks, and the reports themselves are
  unaffected.
- `--since <ref>` with no lines changed now writes a valid, empty report instead of leaving
  stdout empty. The exit code and the stderr explanation are unchanged: still 0, still the same
  "nothing to mutate" note, still no tests run and no Godot booted. New: the `--json` or `--html`
  report is written (every given file listed, an empty `mutants` list, no score key), the job
  summary is emitted if `--report step-summary` was asked for, `--project` and the report targets
  are validated the same as on a real run, and a malformed `# gdmutant: ignore[...]` pragma warns.
- The HTML report now opens in dark mode by default. The toggle to switch to light is unchanged.
- The count badge on a mark with multiple findings sits further outside the mark's border, so it
  no longer covers part of the character underneath.

### Fixed

- Six survivor explanations stated something that is not true. The text reaches every user on every
  run, through the console block, the JSON report and the HTML report, and the docs page and the
  shipped copy of it were pinned to each other, so all three said the same wrong thing in sync.
  - Modulo blamed a clean multiple ("where `%`, `*`, and `/` can produce indistinguishable
    results"). A clean multiple is where those three differ most: `6 % 3` is 0, `6 * 3` is 18,
    `6 / 3` is 2. A reader was told the test that works cannot work. The reason is arithmetic's,
    which is what the entry's own "assert the exact result" advice already implied: nothing pins
    the result.
  - Comparison said the swapped operators "differ on exactly one input", which is false for the
    `==` ↔ `!=` pair the operator also produces, and which the entry names in its own example.
    Those two are complements and differ on every input.
  - The list of shapes that are never generated called all four "code GDScript rejects". Three
    are, resting on `String` having no `-`. The fourth, a property initializer no getter can read
    back, is valid GDScript that is merely inert, so an auditor was sent hunting a syntax error
    that is not there.
  - Numeric said "a numeric literal", but only bare decimal integers are mutated: `0.5`, `0xFF`
    and `1_000` produce nothing, so a float bound was never covered.
  - Enum member described only a `numeric` mutant on a member's value, though any mutant inside
    an `enum` block is explained there, including an arithmetic one on `A = 1 + 0`.
  - Compound assign said a string `+=` is "not mutated at all". It gets no compound-assign
    mutant, but the line still gets a statement deletion.
- `# gdmutant: ignore[statement-deletion]` no longer draws a warning that it "suppresses nothing".
  The annotation always worked. The validator checked names against the token operator catalog
  alone, and statement deletion is structural, so it lives in the GDScript adapter instead. The
  tool was contradicting its own documented advice to scope an ignore with the `mutatorName` from
  the report.
- The "executable not found" message is mode-aware. Under `--runner command` the executable
  comes from the `--command` string, not from `--godot`, so the message now says that, states that
  `--godot` has no effect in that mode, and shows the user's own command back with the path slot
  marked. It previously recommended `--godot`, which that mode does not read: setting it returned
  the byte-identical error.
- `--runner command` says up front when the project has no Godot import cache (`.godot/`). On a
  fresh checkout Godot imports every asset before it will run anything, minutes of silence that
  reads as a hang. The JUnit runners do that warm-up themselves (and the "preparing the project"
  notice now says it can take minutes). The exit-code runner cannot, so it names the one command
  that fixes it instead.
- Survivors that are unkillable by where they sit explain themselves, instead of handing out
  advice nobody can follow. Two places qualify:
  - inside an `assert`: a failed assert aborts the Godot process, so no in-process test can
    pass on the original and fail on the mutant. On defensive code these can be most of a file's
    survivors.
  - on an `enum` member's value: code that names the member moves with it, so nothing observes
    the number. The generic numeric advice ("add a test at the boundary this number sets") is
    meaningless for a tag that has no boundary.

  Nothing is skipped and no score changes. Every one of these mutants is still generated, still
  run, and still counted. Enum values are deliberately *not* suppressed: bitflag enums and any enum
  that is serialised have values that really are read as numbers, and gdmutant reads one file at a
  time, so it cannot see a numeric use in another file, a save format, or engine code. Suppressing
  them would hide exactly the bugs that matter most. The reference explains what would make one
  killable and leaves the call to you.

  Every surface agrees: the console block, the JSON report, the HTML page and the job summary all
  resolve their explanation and their link through one rule, so the page can never offer an
  operator's reference beside a contradicting explanation. The `statement-deletion` reference also
  now names the redundant initializer (`_cells = PackedByteArray()` where the declaration
  already default-initialises it) as its commonest legitimate equivalent, with the check that
  confirms one.
- Progress is measured, not predicted. The up-front `estimated ≈ 24s` figure is gone. It was
  wrong in both directions at once: 1.7–3.4× *under* on a real project (it counted neither
  gdmutant's own per-mutant work nor timeouts, which were four minutes of one 6m24s run) and, since
  it never took `--jobs` into account, roughly N× *over* under `--jobs N`. In its place, three
  lines that `--progress {auto,plain,none}` controls together (`none` silences all three, `auto`
  and `plain` print all three):
  - before, the facts: `18 mutants to run. Baseline suite 1.4s; each mutant is capped at 30s.`
    The cap is the part that paces the wait, and it says how long silence is normal.
  - during, a heartbeat: `… 7/18 done in 1m 12s — 2 survived, 1 timed out.` Every 30s on a
    terminal, every 60s or 10% of mutants (whichever is rarer) in a log or under `CI=true`, and
    always once at the end of each file.
  - after, the wall-clock every other test runner prints and gdmutant did not:
    `Done in 6m 32s — 18 mutants, 8 timed out (4m 0s of that). Baseline suite 1.4s.` The timeout
    cost is broken out because it is the cost nobody can see.

  No finish time is forecast anywhere. One was built and measured against a real Godot project
  first: on an even workload it tracked the true finish to within 5%, but on the shape that
  actually matters (hanging mutants arriving after the rate has settled), it read 3.2s at 25%
  done for a run that took 58.0s, so it was dropped.
- `--json -` combined with `--html` no longer writes the `Wrote HTML report to ...`
  confirmation into the JSON stream. It goes to stderr instead, so stdout stays valid JSON.
- `--json -` combined with `--report step-summary` and no `$GITHUB_STEP_SUMMARY` set is now
  refused up front with exit 2, naming both flags and how to fix it, instead of printing the
  report to stdout and poisoning the JSON.
- `--report-path` (or a cloned project's own `.gdmutant.toml`) could resolve outside `--project`
  via an absolute override or `../` traversal. Every run deletes whatever sits at that path first,
  so this was a delete-anything-on-disk primitive reachable with no flags at all. Now refused
  unless the resolved path stays inside the project.
- `.gdmutant.toml`'s `project` key now requires `--trust-config`, alongside the existing
  `command`/`godot` gate: it roots every subprocess's cwd and, under `--jobs`, what gets copied
  once per worker, the same "this file decides what happens on your machine" shape those two keys
  already guarded against.
- The HTML report's script-embedding escape only rewrote `</`, missing `<!--<script` (needs no
  slash) which could push a browser's HTML parser into a state that swallows the report's own
  closing tag, blanking the page past that point. Every `<` is escaped now.

### Safety

- Mutations are applied in place and restored after each mutant and on exit. gdmutant warns on
  uncommitted changes, and `--require-clean` makes that a hard stop.
- `--require-clean` refuses anything it could not confirm, not just changes it could see. A file
  git ignores, a file outside any repository, a machine with no git, and a symlink whose target
  is unbacked all used to pass the check silently (the ignored file and the symlink being the
  worst of them, since git holds no copy of either). Without the flag, a file gdmutant cannot
  judge still says nothing. A gitignored one now warns, which it did not before, because that is
  the case gdmutant can positively tell has no copy anywhere.
- A git command that fails for a reason other than "no repository here" (dubious ownership, a
  corrupted repository) now reports what git actually said, including the fix it suggests,
  instead of a generic "not inside a git working tree". When the source is a symlink, the message
  names the file git was actually asked about, so a report about a target outside every repository
  does not read as a report about the link.
- A source file is never left half-written. Each rewrite is staged in a temporary file beside the
  target and renamed over it, so the path always holds one whole version or the other, never
  something truncated or cut off mid-token. If that cannot be done (no room for the temporary
  file, a failed flush, a lock that will not clear, or a file marked read-only), gdmutant stops
  and says so instead of attempting a write that could truncate the file. That promise is about
  the write, not the run: the same write happens twice per mutant, once to apply it and once to
  restore the original, and a failure on the restore leaves the mutant on disk, not your
  original. Every message names which of the two is actually there and points at git to recover
  it.
- Under `--jobs N`, a worker only ever writes inside its own copy of the project. A source file
  that is not under `--project` has no copy to mutate, so the run is refused with an explanation
  instead of writing outside the copy, which used to report every mutant as a survivor because
  the mutation never reached the project the tests ran against.
- `.gdmutant.toml` cannot decide what gdmutant executes. Its `command` and `godot` keys name a
  program to run, and the file is read from the project directory, so in a project you cloned,
  somebody else wrote it. Either key makes gdmutant refuse the whole run, with an explanation, and
  exit 2 without running anything, unless you add `--trust-config` or name the program on the
  command line yourself, which always wins over the file. The refusal fires only where the file
  would change what happens, so a key repeating a value you already passed, or the one gdmutant
  would have used anyway, goes through in silence.
