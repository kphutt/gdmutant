---
type: decision
status: active
created: 2026-12-06
---

# Merging the `--shard` slices' reports into the whole run's

## Status
Accepted, and built as `gdmutant merge-reports`.

## Context

`--shard k/n` splits a run's mutants across n machines, and each machine writes its own
mutation-testing-elements JSON report. A slice's score covers only its slice. The score that means
something is the one over every mutant, and the slices' scores cannot be averaged, since slices
hold different numbers of scored mutants.

Before this, a slice's report could not be merged at all with confidence:

- Mutant ids were each mutant's place in the slice's own list (`_file_entry` in
  `gdmutant/engine/report.py` numbered `enumerate(run.outcomes)`), so slice 1's mutant `0` and slice
  2's mutant `0` were different mutants, and neither was the whole run's mutant `0`.
- The report said nothing about which slice wrote it, out of how many, under what settings or by
  which gdmutant version. A merge could not tell a full set from a partial one, so a missing slice
  would have produced a clean-looking report with a score for a run that never happened. That is
  the gate that passes without checking, the first recurring bug in `AGENTS.md`.

## Decision

### A subcommand, not a `run` flag

`gdmutant merge-reports <report>... --json <path> --html <path>`. A merge runs no tests and needs no
project, runner or Godot, which is what `run` exists to take, so a flag on `run` would sit next to
every one of its flags and mean nothing to any of them. `example` and `init` are subcommands for the same
reason. It is dispatched before `.gdmutant.toml` is read, as `init` is, because a merge reads
nothing from the project.

At least one of `--json` and `--html` is required. They write through the same `_write_reports` the
run paths use, so `--json -` and the confirmation lines behave the same. There is no bare `--json`
with a timestamped default: a merge job names its output.

### What a slice's report carries

Two changes, both only under `--shard`:

1. Each mutant's `id` is its place in the whole run's list of mutants for its file
   (`engine.shard.positions`), which is the id an unsharded run gives it. The schema describes the
   id as "Unique id, can be used to correlate this mutant across reports", which is exactly this
   use. A merge then sorts each file's mutants back by id and gets the whole run's order and ids.
2. A top-level `config` object: `{"gdmutant": {"version", "shard", "mutants", "settings"}}`. The
   schema defines `config` as a "Free-format object that represents the configuration used to run
   mutation testing", typed only as `object`, and sets no `additionalProperties: false` at the top
   level, so the report stays valid. `mutants` is the whole run's count, so a set missing its last
   mutants is caught. `settings` is the run's `--resume` settings (what can change a verdict) less
   the slice itself and the Godot version (below).

A run without `--shard` writes neither, so its report is unchanged. `--shard` has not been released,
so no released report changes shape either.

### What makes a set mergeable

`engine.merge.merge` refuses, naming every problem rather than the first, unless:

- every file reads as JSON in the shape a `--shard` run writes. A whole run's report has no
  `config` and is refused. A mutant id must be ASCII digits with no leading zero, the one form a
  report writes, and anything else is refused rather than read charitably (the fourth recurring
  bug in `AGENTS.md`);
- every slice was written by the merging gdmutant's version, as a saved baseline and a journal are;
- the slices are k/n of one n, with each k from 1 to n exactly once;
- every slice has the same settings, mutant count, `schemaVersion`, `thresholds`, file names in the
  same order, and the same language and source for each file;
- no mutant (file and id) is in two slices, and after merging every file's ids run 0, 1, 2 with no
  gap and add up to the run's count.

The Godot version is left out of the settings compared. `_verdict_settings` measures it only when
`--resume`, `--save-baseline` or `--load-baseline` is given, so two slices of one run, one resumed
and one not, would disagree on it for no reason. Slices that share a saved baseline are already
held to one Godot version, since `--load-baseline` refuses a file saved under another.

Files are compared by the names the reports give them, which are the paths as typed on the command
line. Slices run from the same place in their checkouts with the same relative paths agree in any
folder. Absolute paths differ between machines that check out to different folders, and the merge
refuses them by name rather than guessing which files are the same.

### What "equal" means

The merged report is the unsharded run's report key for key, and the test compares the written
files byte for byte. The report holds no wall-clock field (no timing, no date), so nothing is
excepted. Key order follows the first report given, whose files are in the order every slice and
the whole run list them, and the merge refuses slices whose file order differs. The `config` object
is dropped, since the whole run's report has none.

### The other two report paths

A `--since` run with no changed lines writes its report from `_no_changes_report`, not from the two
run paths. Under `--shard` it now carries the same `config` (a mutant count of 0), so its slices
merge into the same empty report a whole run writes. Without that, a slice whose diff was empty
would have been refused as "not a --shard report", the second recurring bug in `AGENTS.md`.
`run_mutation` and `run_mutation_paths` both build their ids and `config` in one helper,
`_shard_report_parts`.

## Alternatives considered

- Renumbering in the merge, from each mutant's location and change. The schema's report does not
  carry a mutant's original text, so the sort the slicing uses (`engine.shard._sort_key`) cannot be
  rebuilt from a report, and two mutants that differ only in the original text would tie.
- Keying files by their name relative to `--project` in the report, so absolute paths would merge.
  That changes the keys of every report, including the whole run's, for a case relative paths
  already cover. Revisit if a merge is refused for it in practice.
- Allowing reports from another gdmutant version. The report's shape is not pinned between versions,
  and a merge across versions has nothing to equal.

## Consequences

- A slice's report now has gaps in its ids, which a reader of one slice may notice. The guide says
  so.
- The merged score is the whole run's, computed with the run's own formula: detected (killed plus
  timeout) over detected plus survived plus no coverage.
- A merge has no project, so the HTML page names each file as the reports do, where a run's page
  shows paths relative to its project.

## When to revisit

- When a merge is refused for absolute paths in real use.
- When the report gains a field that differs between machines (a time, a host name). The merge would
  then need a rule for it, and "equal" a stated exception.
