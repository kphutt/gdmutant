---
type: decision
status: active
created: 2026-12-11
---

# Running against a baseline with known failing tests

## Status
Accepted, and built with the changes in the
[2026-12-24 amendment](#amendment-2026-12-24-two-unmutated-runs-and-a-warning) and the
[2026-12-27 amendment](#amendment-2026-12-27-rows-whose-names-change-and-failures-no-list-covers).
It amends FG-3.3 for the two JUnit runners, behind an opt-in. Without the opt-in nothing changes.

## Context

FG-3.3 refuses a red baseline: `_run_baseline` in `gdmutant/engine/loop.py` raises
`BaselineFailed` (exit 1) when the unmutated suite has any failure. That rule is right by default. A
test that already fails "kills" every mutant, so the score means nothing. But it shuts out a project
with one broken test it cannot fix today. Its only way in is to leave the test out by hand, and
`--exclude-tests` works only with GdUnit4.

What the code reads today, and what this has to fit:

- `parse_junit_xml` (`gdmutant/engine/runner.py`) sums each `<testsuite>`'s counts into one
  `SuiteResult`. It never reads a `<testcase>`. A mutant is `KILLED` when the summed result has any
  failure or error (`_run_one` in `loop.py`).
- Both frameworks write one `<testcase>` per test, with `name` and `classname`, and a `<failure>`
  child for a failed test (GdUnit4 also writes `<error>`, and both write `<skipped>`), per GdUnit4's
  `JUnitXmlReportWriter.gd` and GUT's `junit_xml_export.gd`.
- `ReportedSuite.file` already names each suite's test file as a `res://` path, for GdUnit4 from
  the suite's `package` and `name` attributes (empty when `package` is missing) and for GUT from
  the suite name with any inner class taken off (`_gut_reported_file`). A `res://` path is the same in the
  project and in every `--jobs` copy.
- GdUnit4 stops at the first failing test unless it gets `-c`. gdmutant passes `-c` only on the
  coverage marker run (`GdUnit4Runner.command`). GUT always runs every test (ADR-0026).
- The coverage marker run must be green (`clean_run_problems` in `gdmutant/engine/coverage.py`), and
  under `per-file` a selected set that fails on the unmutated project is read as order coupling
  (`_Trust` in `loop.py`).
- The exit-code command runner has no per-test names. It reports one pass or one fail.

## Decision

### The opt-in

The flag is `--allow-failing-tests`, with `--no-allow-failing-tests` to turn off a config value. The
`.gdmutant.toml` key is `allow-failing-tests = true`. Keys mirror flag names (`_CONFIG_KEY_TO_DEST`),
and the pair copies `--require-clean` / `--no-require-clean`. It is not a trust-required key: it
runs nothing, the summary names every test it leaves out, and `exclude-tests`, which also leaves
tests out, is not one either. `_verdict_settings` always records it, as `allow-failing-tests` =
`"true"` or `"false"`, so a `--resume` journal is resumed only under the same value. An older
journal is already refused by its gdmutant version.

The flag is refused (exit 2, before any run) with `--runner command`, with `--coverage-analysis`
other than `off`, and with `--shard`, `--save-baseline` or `--load-baseline`.

### How a test is named across runs

A test is the triple (file, suite, test): `ReportedSuite.file`, the `<testsuite>`'s `name`, and the
`<testcase>`'s `name`. The suite name keeps inner classes apart. Nothing in it depends on where the
project sits, so the baseline, every mutant run and every `--jobs` copy name a test the same way.
The engine compares whole triples and never reads their parts (NF-3). The JUnit parser fills them;
the command runner fills none.

A test is failing when its `<testcase>` has a `<failure>` or `<error>` child, even if it also has
`<skipped>`. It is skipped when it has only `<skipped>`, and passing when it has none of the three.
A report is **unreadable per test** when a triple has an empty part or two test cases share a
triple.

### The baseline under the opt-in

With the flag on, the GdUnit4 runner passes `-c` on every run, the baseline included. Without it,
GdUnit4 stops at the first failure and every test after it goes missing from the report.

The baseline must still run, write a report, run more than zero tests and compile every file to
mutate, as today. Whether it is red is decided as today, by its counts (`SuiteResult.failed`).

- **Green**: the run is a normal run. No triple is read, and every verdict follows the default
  rules, with only `-c` added.
- **Red**: the failing tests are the **known-failing tests**, and the passing tests are the
  **baseline-passing tests**. Skipped tests are in neither set. The baseline is refused
  (`BaselineFailed`, exit 1), checked in this order, when the report is unreadable per test; when no
  test case is failing, so gdmutant cannot name the failure; or when no test is passing, since then
  nothing could catch a mutant.

### Verdicts under the opt-in, when the baseline was red

What `_prepare`, `_run_one` and `_Evaluation.once` do today stays, up to the point where a run
returns a result:

- A mutant that did not parse is `INVALID` and never runs (`_prepare`). In `_run_one`, a run that
  raises `CompileFailed` naming the mutated file is `INVALID`, and any other run that raises (a
  Godot crash, a missing report, GUT's drop guard) is `ERROR`.
- A `TIMEOUT` that `_Evaluation.once` returns, after the confirmation run it already makes, becomes
  `ERROR`, with the reason "timed out, and a known-failing test may be the one that hung". The run
  writes no report, so gdmutant cannot tell which test hung, and counting it as caught could be a
  kill no baseline-passing test made.

A result that comes back is first checked as today: `INVALID` when its `uncompiled` names the
mutated file, and `ERROR` when it ran zero tests with no failures. Only then is it judged per test,
in this order:

1. `ERROR` when the report is unreadable per test.
2. `ERROR` when any baseline-passing test is missing from the report or skipped in it. That test
   did not show it still passes.
3. `KILLED` when any baseline-passing test is failing.
4. `SURVIVED` otherwise.

A known-failing test never makes a mutant killed or survived, whether it fails, passes, or is
missing. It cannot show the mutant was caught, and counting a change in it would inflate the score.
A test the baseline never named is left out the same way. The one place a known-failing test still
counts is GUT's drop guard, which compares the whole test count with the baseline's: a GUT run that
loses a known-failing test is `ERROR`, as it is today. That errs toward `ERROR`, never toward a kill.

### What the user sees

When the baseline was red, the console summary says how many tests were known to fail, then lists
each triple, sorted by its three parts, one per line, as `file :: suite :: test`. The JSON report
gains a top-level `config` object (today only a `--shard` report has one, and the opt-in refuses
`--shard`) holding the same sorted list as `knownFailingTests`, an array of three-string arrays. A
green baseline adds nothing to either.

Under `--resume`, right after the baseline, the journal holds one `baseline-tests` line: the
known-failing and the baseline-passing triples, both empty for a green baseline. A resumed run
whose baseline gives different sets is refused (exit 2), since the earlier verdicts were scored
against the old ones. So is a journal with mutant verdicts and no such line, or with more than one.

## Prior art

| Source | What it does | What we take, or leave |
|---|---|---|
| [A Java tester's `skipFailingTests`](https://github.com/hcoles/pitest/pull/528) | Off by default. When on, failing tests are left out of the analysis. Its author's concern ([issue 514](https://github.com/hcoles/pitest/issues/514)): a failing test that still runs would seem to kill every mutant it reaches. | We take the opt-in and leaving the tests out. Our tests still run, so we compare per test instead. |
| [A C# tester's option list](https://stryker-mutator.io/docs/stryker-net/configuration/) | [Allows failing tests](https://stryker-mutator.io/blog/2021-30-10-announcing-stryker-net-1/) by default and [ignores their results](https://github.com/stryker-mutator/stryker-net/discussions/3237). `break-on-initial-test-failure` restores the refusal. A user [found the default misleading](https://github.com/stryker-mutator/stryker-net/discussions/1898). | We take ignoring their results. We leave the default: ours stays a refusal. |
| [A JavaScript tester's initial run](https://cdn.jsdelivr.net/npm/@stryker-mutator/core@10.0.0/src/process/3-dry-run-executor.ts) | Refuses a red first run and lists the failing tests. | Listing each failing test by name. |
| [A Rust tester's baseline page](https://mutants.rs/baseline.html), [a PHP tester's options](https://infection.github.io/guide/command-line-options.html) | Each can skip its first run, and warns that failing tests then read as caught mutants. | The hazard this ADR guards against. |

## Alternatives considered

- **Leave known-failing tests out of the mutant runs.** GdUnit4 could take them as `-i` entries,
  but GUT has no way to leave out one test, so the two runners would differ. Rejected for one rule
  over both.
- **Count a timeout as caught.** Rejected: it can credit a hang in a known-failing test.
- **Allow `--coverage-analysis all` with a per-test clean rule.** It needs a new rule for the marker
  run, and a known-failing test that stops part way would hide code it reaches. Left for later.
- **Allow `--shard`.** Each slice would find its own list, and a flaky test could make the slices
  disagree. `merge-reports` would need a rule for that. Left for later.
- **On by default.** Rejected: a red suite would no longer stop a run. The C# tester's user shows
  why.
- **A trust-required config key.** Rejected: the key runs nothing, and the summary names every
  test it leaves out.

## Consequences

- With the flag on, a GdUnit4 kill no longer stops at the first failure, so GdUnit4 runs are slower.
- Hangs read as `ERROR` while known-failing tests exist, so they leave the score. Fixing the tests
  brings them back.
- `SuiteResult` gains the per-test triples and outcomes. The command runner's results stay without
  them.

## When to revisit

- When a project needs the opt-in with coverage analysis or `--shard`.
- When many mutants under the opt-in end as `ERROR` from timeouts.

## Amendment 2026-12-24: two unmutated runs, and a warning

- Under the opt-in the unmutated suite runs twice, green or red, because a test may fail only
  sometimes. The baseline is red when either run is. A test that failed in either run is
  known-failing. A test is baseline-passing only if it passed in both. A test that failed in neither
  and was skipped or missing in one is in neither set. The time budget and the test count still come
  from the first run, and the memory limit from the larger of the two peaks. Either run is refused as
  a single one would be, and so is a red run that names no failing test.
- When more than half of the tests with a known result are left out, gdmutant warns, at the start
  and in the summary: "using X of Y tests".
- A mutant stopped for its memory (ADR-0033) is `ERROR` while a known-failing test exists, for the
  same reason as a timeout: that test may be the one that used it.
- The start of the run names the left-out tests too. There and in the summary, gdmutant names ten and
  counts the rest, because one public game had 339. The JSON and HTML reports list them all.
- When every mutant survives, the warning says the left-out tests may be the ones that check the
  script.
- Both frameworks count a failed assertion in a suite hook, such as `after_all()`, on the
  `<testsuite>`, and write no failing `<testcase>` for it. So gdmutant also compares, per suite, the
  failures no test case shows, with the larger count of the two unmutated runs. When a mutant has
  some, but not that many, and no baseline-passing test failed, it is `ERROR`, a step between 3 and
  4 above. GUT shows only a test's first failed assertion. So a known-failing test that now fails
  more or fewer assertions ends as `ERROR` too. One gap stays: when that test loses exactly as many
  as a hook adds, the counts match and the mutant is `SURVIVED`. The start of the run names each suite with such
  failures at baseline, and the journal's `baseline-tests` line holds the counts.
- The job summary lists the left-out tests and gives the same warning as the console. Both
  summaries list the errored mutants with their reasons, because this option makes errors common.

## Amendment 2026-12-27: rows whose names change, and failures no list covers

Under the rules above, GdUnit4 rows built by a function could turn a caught mutant into `SURVIVED`.
GdUnit4 names such a row `test_rows:0 (<values>)`, and an object's printed value holds an id that
changes on every run. So the row was in neither baseline set, and its failure was ignored.

- The GdUnit4 runner now keeps only the test's name and the row's number, `test_rows:0`. That part is
  the same on every run in [4.5.0](https://github.com/godot-gdunit-labs/gdUnit4/blob/v4.5.0/addons/gdUnit4/src/core/parse/GdUnitTestParameterSetResolver.gd#L134)
  and in [6.2.3](https://github.com/godot-gdunit-labs/gdUnit4/blob/v6.2.3/addons/gdUnit4/src/core/discovery/GdUnitTestCase.gd#L122).
  A mutant that changes a row's values no longer makes that row look missing.
- A failing test in neither baseline set now makes the mutant `ERROR` when no baseline-passing test
  failed, right after step 3. It was left out before. The mutant may have caused that failure, so
  `SURVIVED` would be a guess.
- Cost accepted: if a test that fails has a new name on every run, no mutant can be `SURVIVED`.
  Those mutants are `ERROR`, and the reason names the test.
