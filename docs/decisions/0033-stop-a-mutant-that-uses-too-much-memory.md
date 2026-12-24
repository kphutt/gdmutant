---
type: decision
status: active
created: 2026-12-23
---

# Stop a mutant that uses too much memory

## Status
Accepted.

## Context

A mutant can turn a loop into one that never ends. The time budget stops it, but a loop that also
adds to an array on every turn can use up the machine's memory first. On a real project one such
mutant grew to about 13.6 GB in 89 to 150 seconds. The unmutated suite used 777 MB there, and an
ordinary mutant 739 MB. At that point the operating system stops a program of its own choosing, and
the whole run can go with it.

A [probe on GitHub's Linux and Windows runners](https://github.com/kphutt/gdmutant/actions/runs/51470271664)
with Godot 4.7.2 asked whether the operating system could hold Godot to a limit instead. It can't be
relied on. With a hard limit set, Godot crashed in 11 of 16 tries, with several different exit
codes. In the other 5 it kept running at the limit. Neither tells gdmutant what happened.

## Decision

gdmutant reads the memory of each mutant's run every half second and stops the run when it passes a
limit.

- **What is measured.** The Godot command and everything it started. On Windows it is the most the
  run's Job Object has ever committed. On Linux it is the resident memory of every process in the
  command's process group, added up. Elsewhere, macOS included, nothing is measured, and only the time budget applies.
- **The limit.** Four times what the unmutated suite used in the same run, and never under 2 GiB.
  - 2026-12-23. Dial (calibrate, then fix): mutant memory limit = 4 x the baseline's peak, at least
    2 GiB. Lives: `_MEMORY_FACTOR` and `_MEMORY_FLOOR` in `gdmutant/engine/loop.py`. Moves on: a
    mutant stopped for its memory that would have finished, or a machine that runs out before the
    limit is reached. Adjusted by: a person. Fixes when: ten projects have run with it and neither
    was reported.
- **What has no limit.** The unmutated suite, the project import and the coverage marker run. They
  are the user's own code, and the first of them sets the limit.
- **The verdict.** `Timeout`, which already means the mutant hung the suite and counts as detected.
  The console and HTML reports say it was stopped for its memory. Its `statusReason` in the JSON
  report adds how much it used and what the limit was. The second, longer run that confirms a hang is skipped, since it would
  fill the memory again.
- A runner says it can be held to a limit by having a `memory_limit` attribute
  (`MemoryLimited` in `gdmutant/engine/runner.py`). The engine never learns what the runner starts.

## What was considered and left out

- **A hard limit from the operating system.** The probe above is why.
- **Stopping when the machine's free memory runs low.** Then another program could change a
  mutant's verdict, and the same run could give two scores.
- **A new verdict or a new option.** The mutant is detected either way, and the reason is in the
  report. Nobody has asked to set the limit.

## Consequences

- A mutant that needs more than the limit but would have finished with every test passing is counted
  as detected. That is a kill that never happened, and it raises the score, so the limit is generous
  and the reason is in the report.
- With `--jobs`, each worker's mutant has the whole limit, so several runaway mutants at once can
  still fill a small machine.
- A mutant can pass the limit before the next reading. A loop that adds a little on each turn passes
  it by tens of megabytes. One that doubles a value on each turn can pass it by gigabytes.
- On Linux, a peak shorter than half a second can be missed. If that happens to the unmutated suite,
  the limit is less than four times what it really used, though never under 2 GiB.
- `--timeout` does not turn the limit off.
- Memory that two processes share is counted twice on Linux. The baseline is counted the same way.

## When to revisit

When the dial above moves, when somebody needs to set the limit, or when macOS users report a mutant
that used up their memory.
