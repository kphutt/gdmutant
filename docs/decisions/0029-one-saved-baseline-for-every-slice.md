---
type: decision
status: active
created: 2026-12-05
---

# One saved baseline and coverage map for every `--shard` slice

## Status
Accepted, and built with `--save-baseline` and `--load-baseline`.

## Context

`--shard k/n` splits a run's mutants across n machines. Before this, every slice still ran its own
unmutated baseline and, with coverage analysis on, its own marker runs: one pass for
`--coverage-analysis all`, two for `per-file`. Those runs are the same work on every machine. They
describe the project, not a slice, so n machines paid for them n times.

Three things a slice takes from that work:

- From the baseline: the test count (a marker run must match it), and the wall-clock, the reported
  test time and the time per test file, from which the per-mutant time budget is worked out
  (`_baseline_budget` in `gdmutant/engine/loop.py`).
- From the marker runs: for each mutant, whether any test reaches it, and which test files do.
- The self-check sample, which picks a few of those decisions to re-run against the whole suite.

## Decision

### Two flags, and a separate save step

`--save-baseline FILE` runs the baseline and the marker runs over every mutant of the run, writes
what they found to FILE, and exits without running a mutant. `--load-baseline FILE` makes a run
take both from FILE and run neither. The save step is its own command, not a side effect of a
slice: one slice cannot save for the others while they wait, and n slices started at once would
each find no file and all compute it.

The save step refuses `--shard`, `--load-baseline`, `--resume`, `--json`, `--html` and `--report`
(exit 2), since it runs no mutant and so has nothing for any of them to act on.

### What the file holds, and how it is checked

One JSON object, format 1. Its header is the journal's own (`journal.run_identity`): a hash of each
source, a hash of every other `.gd`, `.gdshader` and `.gdshaderinc` file in the project (tests
included, hidden folders skipped), and the settings that can change a verdict. Loading compares it
with `journal.identity_differences`, the function the journal uses, so the two refuse a changed
project for the same reasons and say so in the same words. A different gdmutant version or format
is refused first.

The settings are the journal's less three a slice may set for itself: `shard`, `timeout` (the
budget is worked out again from the saved times, so a slice's `--timeout` still applies) and
`coverage-self-check` (see below).

The baseline part holds the test count, the wall-clock, the reported test time, the time per test
file and the files that did not compile. A count below one is refused, the same rule a run holds
its own baseline to. The coverage part holds the mode, whether a per-file map was built, the test
file count, the order-dependent spots, and one entry per mutant: its spot, whether a test reaches
it, and its test files. Entries are keyed by `journal.mutant_key`, the file relative to the project
plus span and change, so any checkout folder finds them.

### A slice that loads the map decides what one that computed it would

Both paths produce one `_Classified` value (`_coverage_pass` from a marker run,
`_saved_classification` from the file), and everything after it is one function, `_plans`. The
self-check sample is taken there, over the slice's own mutants, so each slice samples what it would
have sampled alone, and keeps at least one when it has one to keep. A sample saved for the whole
run could fall entirely in other slices. The order-dependent count is of the slice's own spots, for
the same reason.

A mutant the map has no entry for is refused (`SavedBaselineRefused`, exit 2), and so is a map made
under another coverage mode. Reading either as "run the whole suite" would look like a run that
worked.

### The save step's baseline always runs isolated

A slice may run with any `--jobs`, and a `--jobs` run needs a baseline taken in an isolated copy,
the copy every worker gets. So `--save-baseline` always takes it there. That is the stricter of the
two, and the direction `_baseline_needs_isolation` already prefers: a suite red only in a copy is
refused with a message, never scored. A source outside `--project` is refused, as under `--shard`.

### What a loading slice still does

It still calls the runner's one-time `prepare` (for Godot, the import scan), because that is about
the machine's own checkout, not the suite. It still prints the warning about files that did not
compile.

## Alternatives considered

- One flag that writes the file when it is missing and reads it when present, like `--resume`.
  Rejected: n slices started together all find it missing.
- Saving only one slice's map. A slice's marker run marks only its own mutants, so its map cannot
  answer for another slice's.
- Saving the self-check sample. Rejected for the reason above.

## Consequences

- n slices run one baseline and one set of marker runs between them, plus the save step's
  machine time. The file must reach every slice machine (a CI artifact, for example).
- Scenes, resources and `project.godot` are not hashed, the known gap a journal has
  ([ADR-0022](0022-resume-journal-checks-scripts-and-settings.md)).
- A slice's budget comes from the saving machine's times. A slower slice machine gets the same
  budget as a faster one, which the confirmation pass for timeouts
  ([ADR-0020](0020-a-measured-time-budget-and-a-confirmed-timeout.md)) already covers.

## When to revisit

- If the save machine and the slice machines differ enough that the saved times cause false
  timeouts.
- When merging slice reports (GM-43) needs a field from the file.
