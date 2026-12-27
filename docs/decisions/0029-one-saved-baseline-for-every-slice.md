---
type: decision
status: active
created: 2026-12-05
---

# One saved coverage map for every `--shard` slice

## Status
Accepted, and built with `--save-baseline` and `--load-baseline`. Since 2026-12-26 the header also
holds `.cs` files
([ADR-0022](0022-resume-journal-checks-scripts-and-settings.md#c-files-count-too)).

## Context

`--shard k/n` splits a run's mutants across n machines. Before this, every slice ran its own
unmutated baseline and, with coverage analysis on, its own marker runs: one pass for
`--coverage-analysis all`, two for `per-file`. The marker runs are the same work on every machine.
They describe the project, not a slice, so n machines paid for them n times.

Three things a slice takes from that work:

- From the baseline: proof that the unmutated suite is green where the mutants will run (FG-3.3),
  the test count (a marker run must match it), and the times the per-mutant budget is worked out
  from (`_baseline_budget` in `gdmutant/engine/loop.py`).
- From the marker runs: for each mutant, whether any test reaches it, and which test files do.
- The self-check sample, which picks a few of those decisions to re-run against the whole suite.

## Decision

### Two flags, and a separate save step

`--save-baseline FILE` runs the baseline and the marker runs over every mutant of the run, writes
what they found to FILE, and exits without running a mutant. `--load-baseline FILE` makes a run take
the coverage map from FILE instead of running the marker runs. The save step is its own command, not
a side effect of a slice: one slice cannot save for the others while they wait, and n slices started
at once would each find no file and all compute it.

The save step refuses `--shard`, `--load-baseline`, `--resume`, `--json`, `--html` and `--report`
(exit 2), since it runs no mutant and so has nothing for any of them to act on.

### Every slice still runs its own baseline

A slice that loads the map still runs the unmutated suite, through the same `_run_baseline` every
run uses, with every check it makes: prepare the runner, refuse a red suite (exit 1), refuse zero
tests, refuse a source that did not compile, warn about other files that did not compile. Its budget
comes from that run, on its own machine.

A green suite on the save machine says nothing about a slice machine. An addon installed per
machine, `user://` state, an environment variable a `--command` harness reads or a broken import
cache can each make the slice's suite red, and neither the header hash nor `godot-version` sees
them. Without its own baseline, such a slice scored every mutant killed and exited 0: the "scored
against an already-broken baseline" gate AGENTS.md names. A first version of this change took the
saved baseline instead, and review showed exactly that with a scratch test.

The slice's baseline must also run as many tests as the save machine's did, or the file is refused
(`SavedBaselineRefused`, exit 2). The map was made from that suite; a suite of another size is
another suite, the same reason a marker run must match its own baseline's count.

So the saving is the marker runs alone: one pass under `all`, two under `per-file`. Under
`--coverage-analysis off` the file saves a slice nothing.

### What the file holds, and how it is checked

One JSON object, format 1. Its header is the journal's own (`journal.run_identity`): a hash of each
source, a hash of every other `.gd`, `.gdshader` and `.gdshaderinc` file in the project (tests
included, hidden folders skipped), and the settings that can change a verdict. Loading compares it
with `journal.identity_differences`, the function the journal uses, so the two refuse a changed
project for the same reasons and say so in the same words. A different gdmutant version or format
is refused first.

The settings are the journal's less three a slice may set for itself: `shard`, `timeout` (the
slice measures its own budget) and `coverage-self-check` (see below).

Besides the header the file holds the save machine's baseline test count (below one is refused, the
rule a run holds its own baseline to) and the coverage part: the mode, whether a per-file map was
built, the test file count, the order-dependent spots, and one entry per mutant: its spot, whether a
test reaches it, and its test files. Entries are keyed by `journal.mutant_key`, the file relative to
the project plus span and change, so any checkout folder finds them. No times are saved: each slice
measures its own.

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

A slice may run with any `--jobs`, so `--save-baseline` takes its baseline in an isolated copy, the
copy every `--jobs` worker gets. That is the stricter of the two, and the direction
`_baseline_needs_isolation` already prefers: a suite red only in a copy is refused with a message,
never scored. A source outside `--project` is refused, as under `--shard`.

## Alternatives considered

- Take the saved baseline and run none on the slice. Rejected: a red slice machine scores every
  mutant killed and exits 0 (above).
- Fail a run in which every mutant that ran was killed while a map was loaded. Rejected: it guesses
  from the verdicts instead of checking the cause, and a slice with one or two mutants that a good
  suite kills would trip it.
- One flag that writes the file when it is missing and reads it when present, like `--resume`.
  Rejected: n slices started together all find it missing.
- Saving only one slice's map. A slice's marker run marks only its own mutants, so its map cannot
  answer for another slice's.
- Saving the self-check sample. Rejected for the reason above.

## Consequences

- n slices run one set of marker runs between them, plus the save step's machine time, and each
  still runs one unmutated suite: the same number of suite launches as before for the baseline,
  and one or two fewer marker runs per slice. The file must reach every slice machine (a CI
  artifact, for example).
- With `--coverage-analysis off` the flags save nothing.
- Scenes, resources and `project.godot` are not hashed, the known gap a journal has
  ([ADR-0022](0022-resume-journal-checks-scripts-and-settings.md)). The slice's own baseline now
  catches a change there that turns the suite red or changes its test count.

## When to revisit

- If a project's marker runs are cheap next to its baseline, so the flags save too little to be
  worth a second command.
- When merging slice reports (GM-43) needs a field from the file.
