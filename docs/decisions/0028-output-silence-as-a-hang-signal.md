---
type: decision
status: active
created: 2026-12-05
---

# Output silence as a hang signal: deferred until Godot's piped output is measured

## Status
Deferred. Nothing is built. A gap in a suite's output may later shorten the wait before a hang is
confirmed, but only after the measurement below has run on Linux and on Windows. This record says
what is already known, what is not, the rules any build must follow, and what reopens it.

The Linux measurement has since run, and the idea is rejected: see the
[2026-12-22 update](#update-2026-12-22-measured-on-linux-and-rejected).

This is about `gdmutant run` on a user's GDScript project. The hang guard for gdmutant's own mutmut
sweep is [ADR-0023](0023-a-per-test-hang-guard-for-the-self-sweep.md), and nothing here changes it.

## Context

### How a hang is called today
A hang is called by the clock alone. Each mutant gets a first budget of
`2.0 x netTime + 8 s + measuredOverhead`, and a mutant past it is run again under
`10.0 x netTime + 8 s + measuredOverhead` before it is recorded as `Timeout`
([ADR-0020](0020-a-measured-time-budget-and-a-confirmed-timeout.md);
[`gdmutant/engine/loop.py`](../../gdmutant/engine/loop.py), lines 85 to 96 for the factors and
lines 151 to 181 for `first`, `confirmation` and `_with`). The process wait itself is one
`process.wait(timeout=timeout)` in `_wait_bounded`
([`gdmutant/engine/runner.py`](../../gdmutant/engine/runner.py), line 712), shared by every runner:
GdUnit4, GUT and `--runner command`.

ADR-0020 ruled out watching the coverage markers for a hang, because the recorder writes only at
process exit and a mutant's run uses an unmarked copy. It said a hang signal would need a different
channel. Godot's own stdout and stderr are that channel, and gdmutant already reads both, chunk by
chunk, on two threads while the suite runs (`_StreamTail.drain` and `_feed`, `engine/runner.py`,
lines 504 to 552). Nothing reads the time between chunks today.

### What the measured cost of a hang is
From ADR-0020's run on a private game project (one file, 41 mutants, 10 of them hangs, GdUnit4,
Windows 11, gdmutant at `7e9e601`): the first budget was 17.96 s and the confirmation budget
46.35 s, so a hang cost 64.3 s. The serial run took 1127.9 s, and the same run at `--jobs 4` took
303.0 s. On the bundled corpus no mutant hangs, so the budget never fired there and a hang signal
would save nothing.

### What the sources say about buffering, unmeasured
The row's first question is whether Godot's piped output arrives as it is printed, or in blocks.
Read from the Godot 4.7.2 source (the version CI pins), not measured:

* Both `print()` and `printraw()` go through `OS::print` to the platform logger
  ([`core/string/print_string.cpp`, lines 97 and 330](https://github.com/godotengine/godot/blob/4.7.2-stable/core/string/print_string.cpp#L97)).
* Linux: the logger (`UnixTerminalLogger`, a `StdLogger`) writes stdout with `vprintf` and calls `fflush(stdout)` only when
  `application/run/flush_stdout_on_print` is on
  ([`core/io/logger.cpp`, lines 224 to 238](https://github.com/godotengine/godot/blob/4.7.2-stable/core/io/logger.cpp#L224-L238)).
  That setting defaults to off, with a `.debug` override that defaults to on
  ([`main/main.cpp`, lines 1082 to 1085](https://github.com/godotengine/godot/blob/4.7.2-stable/main/main.cpp#L1082-L1085)),
  and it is read from the project's settings at startup (line 2378). So with the defaults in a
  debug build, each print should reach the pipe at once. A project that sets the override to off
  goes back to the C library's buffering, which for a pipe is block buffering. Stderr is written
  with `vfprintf(stderr, ...)` and is not affected by the setting.
* Windows: the logger writes each message with `WriteFile` straight to the standard handle, with no
  C-library buffer in between, whatever the setting
  ([`platform/windows/windows_terminal_logger.cpp`, lines 68 to 74](https://github.com/godotengine/godot/blob/4.7.2-stable/platform/windows/windows_terminal_logger.cpp#L68-L74)).

What each framework prints while it runs, read from the versions the installers pin:

* GdUnit4 v6.2.3: the command-line runner builds its console reporter in detailed mode
  ([`GdUnitTestCIRunner.gd`, line 108](https://github.com/godot-gdunit-labs/gdUnit4/blob/f2e4f8679ebd28e27ef523a4fb7b09e8337bfce9/addons/gdUnit4/src/core/runners/GdUnitTestCIRunner.gd#L108)),
  which prints a line when each suite starts and a `STARTED` line before each test, then its status
  after it
  ([`GdUnitConsoleTestReporter.gd`, lines 49 to 84](https://github.com/godot-gdunit-labs/gdUnit4/blob/f2e4f8679ebd28e27ef523a4fb7b09e8337bfce9/addons/gdUnit4/src/reporters/console/GdUnitConsoleTestReporter.gd#L49-L84)),
  all through `printraw`.
* GUT v9.7.1: each test logs its name as it starts
  ([`gut.gd`, lines 608 and 609](https://github.com/bitwes/Gut/blob/aeb5d4f3f7f0a6c9b5e178876d6c99b791fda605/addons/gut/gut.gd#L608-L609)),
  through `printraw` on the terminal. At log level 0 GUT prints fewer test names (line 347). Exactly
  what it still prints at level 0 was not read.
* `--runner command`: anything at all, or nothing. Its output is the user's harness
  ([ADR-0005](0005-exit-code-test-runner-convention.md)).

So, on paper, both JUnit runners print at least one line per test, and Godot passes each line on at
once on Windows and, with default settings, on Linux. None of that has been timed.

### Why no measurement is recorded here
The row asks for a measured run on both platforms. This change ran no Godot. CI does not hold the
answer either: gdmutant keeps Godot's output off the console
([`gdmutant/adapters/gdscript/runner.py`](../../gdmutant/adapters/gdscript/runner.py), lines 430 to
441), so a CI log has no per-line Godot output to time. The latest passing `ci.yml` run on `main`
when this was written, run 47554523030, has no line containing `Godot Engine v`,
`Run Test Suite` or `STARTED` in its 3,039 log lines.

The row's Next step also needs one change before it can answer. The corpus tests take about 31 ms
in all (ADR-0020's GdUnit4 baseline: 0.031 s of tests), so every line arrives within a blink
whether the stream is buffered or not. The probe needs a test that waits, so a buffered stream
shows as a gap between print and arrival.

## Decision

### Not built now
Silence does not call a hang in any runner, under any coverage mode (`off`, `all` or `per-file`).
The clock budget and its confirmation stay the only way a mutant is recorded as `Timeout`.

Two reasons. The measurement that decides whether the channel works has not run. And even with a
perfect stream, silence can only replace the first budget, never the confirmation (below), so its
ceiling is small: at most the 17.96 s first budget of each 64.3 s hang on the one hanging project
measured, 28% of a hang's cost and at most 179.6 s of that 1127.9 s serial run (16%). On a project
whose mutants do not hang it saves nothing.

### Why silence cannot replace the confirmation
Silence says "no byte arrived for N seconds". Three things it cannot see:

1. **A slow test that is not stuck.** ADR-0020 measured six of 41 mutants on the game project that
   needed three to seven times the baseline and then finished. That slowdown was measured for the
   whole run. How much of it sat inside one silent test was not recorded, so a silence limit sized
   from one test's time has no data under it yet. A silent stretch that long would look like a
   hang, which is the false kill ADR-0020 exists to stop.
2. **A hang that prints.** A mutant that loops on a `print`, `push_error` or a repeated engine
   error is never silent. Silence would never fire, so the clock budget must stay as the backstop.
3. **A project that buffers its output.** A project with `flush_stdout_on_print.debug` off, or a
   GUT project at log level 0, may be silent for long stretches while it works. gdmutant does not
   read either setting today.

So silence can only be an earlier trigger for the existing confirmation, the same job the first
budget does now.

### The rules a build must follow
If the measurement reopens this, the build follows these rules, and they apply equally under every
coverage mode because they only touch a mutant's own run:

* **Runner opt-in.** A runner says it streams progress through a new protocol next to `Preparable`
  and `FileSelecting` (`engine/runner.py`, lines 247 to 327). GdUnit4 and GUT opt in only on the
  platforms the measurement covers. `--runner command` never opts in by default, because its
  output is unknown.
* **Bytes, not lines.** The gap is measured between `os.read` chunks on either stream, in
  `drain`, before they are decoded. A line is not the unit, because `printraw` can print a line in
  parts, and a line may arrive across several chunks. GdUnit4's command-line runner ends each
  `STARTED` line before its test runs.
* **The clock starts at the first byte.** Godot's boot and the framework's startup print little or
  nothing, and ADR-0020 measured that fixed cost at 2.6 to 3.7 s on the game project.
* **The limit comes from the baseline.** The baseline records the longest gap it saw. A mutant's
  silence limit is sized from that gap the way ADR-0020 sizes the first budget, and is never longer
  than the first budget. A baseline that printed nothing between its first and last byte gives no
  limit, and the mutant keeps the clock alone.
* **Silence only starts the confirmation.** It never records `Timeout` by itself. The confirmation
  stays a clock budget of `10.0 x netTime + 8 s + measuredOverhead`.
* **Off when the user names a number.** An explicit `--timeout` turns it off, as it turns off the
  confirmation today.
* **Counted.** The run reports how many mutants silence sent to confirmation and how many of those
  then finished. That second number is the tripwire, like `reprieved` is for the first budget.
* **The baseline and the marker run never use it.** They are what the limit is measured from.
* **One shared wait changes.** `_wait_bounded` moves from one `process.wait` to a loop that also
  checks the last-byte time. That path is shared by all three runners, so a runner that has not
  opted in must behave exactly as today, with a test that shows it.

### The measurement that reopens it
On Linux and on Windows, with Godot 4.7.2 and the pinned GdUnit4 and GUT, run a small project whose
suite has a test that waits about 2 s between two prints, with stdout and stderr piped, and stamp
each `os.read` chunk with `time.monotonic()`. Run it once with the default settings and once with
`application/run/flush_stdout_on_print.debug=false`. Record each chunk's arrival time against when
it was printed, and the longest gap between chunks in a passing run. Then run the same on one
project whose mutants hang, and record for each reprieved mutant the longest silent stretch it had.

## What was considered and left out
* **Silence as a verdict on its own.** It would turn every slow silent test into a false kill, for
  the reasons above.
* **Silence in the confirmation as well.** It would make the confirmation stricter than ten times
  the suite's test time, on per-test slowdown data that does not exist yet.
* **A fixed silence limit.** It would ignore how long a project's slowest test really runs, the
  mistake ADR-0020 fixed for the budget.

## Consequences
* No behaviour changes. Verdicts, the score, exit codes and the report schema are the same.
* The next step is a measurement, not code. If both platforms stream with default settings and the
  hanging project's reprieved mutants show silent stretches well below the first budget, a build
  row can follow these rules. If either platform buffers, or reprieved mutants sit silent near the
  first budget, the idea is rejected.

## When to revisit
* The measurement above has run on both platforms.
* A user's project shows hangs taking most of a run even at `--jobs N`, the case where the first
  budget's share is worth cutting.
* Godot changes its stdout flushing default, or either framework stops printing per test.

## Update, 2026-12-22: measured on Linux, and rejected

The idea is rejected. Silence does not tell a hung mutant from a slow one, and nothing will be
built. The clock budget and its confirmation stay the only way a mutant is recorded as `Timeout`.

The measurement was `gh workflow run real-project.yml --ref measure/gm24-output-gaps`, a branch that
timed each chunk of output. It ran [bitbrain/beehave](https://github.com/bitbrain/beehave) at the
commit that workflow pins, with Godot 4.7.2 and GdUnit4 v6.2.3:
[run 51212581329](https://github.com/kphutt/gdmutant/actions/runs/51212581329).
[PR #626](https://github.com/kphutt/gdmutant/pull/626), closed without merging, holds the code and
the figures for each mutant. The saving below is worked out from those, and the run's length is from
its log.

### Buffering

With the default settings, output arrives as it is printed: four prints 2 s apart
each arrived within a millisecond. With `flush_stdout_on_print` and its `.debug` override off, all
four arrived together when Godot exited, the first 8.06 s late.

### Gaps in a passing run

The longest gap between chunks in the baseline was 2.04 s.

### Reprieved mutants

Five mutants ran past the first budget and then finished. When the first
attempt was stopped, each had been silent for most of it:

| Mutant | First budget | Longest silent stretch |
|---|---|---|
| `sequence.gd:19:20` comparison | 18.25 s | 15.64 s |
| `sequence.gd:38:25` numeric | 18.25 s | 15.64 s |
| `sequence.gd:71:21` numeric | 18.25 s | 15.59 s |
| `sequence.gd:71:2` statement-deletion | 18.25 s | 15.58 s |
| `sequence.gd:58:5` statement-deletion | 17.78 s | 14.17 s |

The rule in Consequences was to reject the idea if reprieved mutants sit silent near the first
budget, and they do. Two more figures point the same way:

* Two of the three real hangs printed right up to the end of the first budget, so silence would
  have missed them.
* The saving is small. A silence limit of twice the baseline's longest gap plus 8 s is 12.08 s.
  It would have ended six first attempts sooner, by 21.6 s in total across the workers, in a run
  that took 14 min 54 s.

### Not measured

Windows, GUT, and any project but beehave.

### When to look again

This replaces the list above. Look again if a project shows two things: most of its timeouts are real
hangs that go silent, and the first budget is a large share of the run.
