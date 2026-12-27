---
type: how-to
status: active
created: 2026-07-11
---

# The gdmutant guide

A one-read guide to running gdmutant and acting on the results correctly: invoking the CLI, reading
its output, fixing what goes wrong, and wiring it into GitHub Actions. Written for a human and an
AI agent alike, since both need the exact same facts. This is a *how-to-use-the-tool* guide for
consumers, distinct from [`AGENTS.md`](../AGENTS.md), which tells a contributor how to work *on*
gdmutant's own source, not how to run it.

**Contents**

- [CLI](#cli)
  - [Install](#install)
  - [Invoke](#invoke)
    - [Runner selection](#runner-selection)
    - [Scoping a run](#scoping-a-run)
    - [Failing tests](#failing-tests)
    - [Splitting a run across machines](#splitting-a-run-across-machines)
    - [Sharing one coverage map between slices](#sharing-one-coverage-map-between-slices)
    - [Merging the slices' reports](#merging-the-slices-reports)
    - [Parallelism](#parallelism)
    - [Resuming a stopped run](#resuming-a-stopped-run)
    - [Coverage analysis](#coverage-analysis)
    - [Why coverage analysis is off unless you ask for it](#why-coverage-analysis-is-off-unless-you-ask-for-it)
    - [What makes a run fast](#what-makes-a-run-fast)
    - [Which test files cost the most](#which-test-files-cost-the-most)
    - [Refusing a dirty tree](#refusing-a-dirty-tree)
    - [Job summary](#job-summary)
    - [Progress output](#progress-output)
  - [Keeping stdout parseable](#keeping-stdout-parseable)
  - [Project config (`.gdmutant.toml`)](#project-config-gdmutanttoml)
  - [Exit codes](#exit-codes-the-contract)
  - [How long a mutant gets](#how-long-a-mutant-gets)
  - [How gdmutant writes to your files](#how-gdmutant-writes-to-your-files)
  - [Output schema](#output-schema-mutation-testing-elements-v2)
  - [The survivor → killing-test loop](#the-survivor--killing-test-loop)
  - [Worked example](#worked-example-the-bundled-corpus)
    - [A killable survivor](#a-killable-survivor)
    - [A genuine equivalent](#a-genuine-equivalent)
- [Troubleshooting](#troubleshooting)
  - [GitHub Actions-specific failures](#github-actions-specific-failures)
- [GitHub Actions](#github-actions)
  - [Inputs](#inputs)
  - [Outputs](#outputs)
  - [Pinning](#pinning)

## CLI

### Install

gdmutant is a Python CLI (Python 3.12+):

```sh
pip install 'gdmutant==0.1.*'   # gdmutant is 0.x: pin the minor so a new one is a move you make on purpose
```

Want a global command instead of a project dependency? [`pipx install
'gdmutant==0.1.*'`](https://pipx.pypa.io/) or [`uv tool install
'gdmutant==0.1.*'`](https://docs.astral.sh/uv/guides/tools/) work the same way, each in its own
isolated environment, and the same pin applies.

The README's [Quickstart](../README.md#quickstart) has the full setup.

### Invoke

```sh
gdmutant run <file.gd> --project <godot-project-dir> --runner gdunit4 --json -
```

| Flag | Default | What it does |
|---|---|---|
| `--project <dir>` | the source's own directory | The Godot project directory. |
| `--runner {gdunit4,gut,command}` | *(required, no default)* | Which test harness runs the suite. See [Runner selection](#runner-selection) below. |
| `--command <cmd>` | *(none)* | The test command, for `--runner command`. |
| `--godot <path>` | `godot` | The Godot executable. |
| `--tests <res://...>` | `res://test` | The test directory (gdUnit4's `-a` / GUT's `-gdir`). |
| `--json [-\|path]` | off | Write the mutation-testing-elements JSON report. `-` streams to stdout, and a bare `--json` defaults to a timestamped filename. Put a bare `--json` after the script names. |
| `--html [path]` | off | Write a self-contained HTML report. A bare `--html` defaults to a timestamped filename. Put a bare `--html` after the script names. |
| `--report step-summary` | off | Also write survivors, and any invalid or errored mutants with their reasons, to the GitHub Actions job summary (or stdout, if that variable is unset). The reasons for errored mutants need a gdmutant newer than 0.1.13. |
| `--since <ref>` | mutate everything | Only mutate lines changed since a git ref: the per-PR mode. |
| `--shard k/n` | whole run | Run only the k-th of n slices of the mutants (for example `2/4`), so n machines can split one run. See [Splitting a run across machines](#splitting-a-run-across-machines). |
| `--save-baseline <file>` | off | Run the baseline (and coverage analysis's marker runs) once, save what they found in `<file>`, and stop without running any mutant. See [Sharing one coverage map between slices](#sharing-one-coverage-map-between-slices). |
| `--load-baseline <file>` | off | Take the coverage map from a file `--save-baseline` wrote, instead of running the marker runs. The baseline still runs and must pass. See [Sharing one coverage map between slices](#sharing-one-coverage-map-between-slices). |
| `--exclude <glob>` | *(none)* | Skip matching files when expanding a directory (repeatable). |
| `--exclude-tests <entry>` | *(none)* | Leave a test out of every run, as gdUnit4's `-i` takes it: a suite name, any part of a suite's `res://` path, or `suite:test` for one test (repeatable; `--runner gdunit4` only). |
| `--allow-failing-tests` / `--no-allow-failing-tests` | refuse | Run even when some of your tests already fail. Those tests are left out and listed. Needs a gdmutant newer than 0.1.13. See [Failing tests](#failing-tests). |
| `--jobs N` / `-j N` | `1` | Run N mutants in parallel, each in its own project copy. `auto` picks a worker count from your CPU count and throttles under load instead of a fixed N. |
| `--godot-file-logging` | off | Under `--jobs`, let each worker's Godot write `user://logs/godot.log`. See [Parallelism](#parallelism). |
| `--resume <file>` | off | Record each verdict in a journal file as it lands. Run the same command again after a run stops part way, and it picks up where that one stopped. See [Resuming a stopped run](#resuming-a-stopped-run). |
| `--timeout <seconds>` | derived from the baseline | Time limit for each mutant's test run. It also limits the unmutated suite and the coverage marker run, which get 600 seconds when it is unset. See [How long a mutant gets](#how-long-a-mutant-gets). |
| `--coverage-analysis {off,all,per-file}` | `off` | `all` finds the mutants no test reaches before any mutant runs, and reports them as `no coverage` without running them, apart from the self-check sample. `per-file` does that and runs every other mutant against only the test files that reach it, which is the setting that saves real time. See [Coverage analysis](#coverage-analysis). |
| `--coverage-self-check N\|all` | `3` | How many of coverage analysis's own decisions are re-run against the whole suite to confirm them. It is always at least one of each kind, even with `0`. `all` checks every mutant both ways. |
| `--require-clean` / `--no-require-clean` | warn only | Refuse to run on an uncommitted source file. |
| `--trust-config` | off | Act on `.gdmutant.toml`'s `command`/`godot`/`project` keys (a `project` naming the file's own folder needs no trust). |
| `--progress {auto,plain,none}` | `auto` | How much the run narrates itself while it works. |
| `--dry-run` | off | List the mutants without running any tests. |

The table above is the full flag set (`gdmutant run --help` shows the same list). One more
command joins the reports of a `--shard` run's slices: `gdmutant merge-reports <report>...
--json <path>`, see [Merging the slices' reports](#merging-the-slices-reports). The rest of this
section is the nuance behind the flags that have edge cases, grouped by topic.

#### Runner selection

`--runner` is required. There is no default. Godot has no built-in test runner, so
[GUT](https://github.com/bitwes/Gut) and [gdUnit4](https://github.com/godot-gdunit-labs/gdUnit4) are
addons, and the one you pick must already be installed in the project. `gdunit4` and `gut` are
first-class peer JUnit adapters (per-test detail). gdUnit4's usual layout matches the default
`--tests res://test`. GUT's does not, so a GUT run usually needs `--tests res://test/unit`. No JUnit
XML? `--runner command --command "<test cmd>"` takes any command that exits non-zero on failure
(e.g. a hand-rolled `godot --headless --script res://tests/run_tests.gd`). Under `--runner command`
the executable comes from `--command` itself. `--godot` is not read in that mode, so put the full
path inside `--command`. See [`docs/decisions/0011`](decisions/0011-runner-agnostic-adapter-seam.md)
(the runner seam) and [`docs/decisions/0005`](decisions/0005-exit-code-test-runner-convention.md)
(the exit-code fallback).

#### Scoping a run

- The path can be a file or a folder. For a folder, gdmutant mutates every `.gd` file under it,
  skipping `addons/`, folders whose names start with a dot, everything under a `test/` or `tests/`
  folder, and GUT and gdUnit4 test scripts elsewhere. Name a skipped file itself to mutate it.
- Without `--project`, gdmutant takes a lone folder you name as the project, or else the first
  file's own folder. So pass `--project` with the project's top folder unless the path you give is
  that folder.
- `--since <ref>` mutates only the lines that `git diff <ref>` shows as added or changed (e.g.
  `--since origin/main`), the fast per-PR mode for CI. If that ref has moved on since you branched,
  lines it changed count too. To leave them out, pass `--since $(git merge-base origin/main HEAD)`.
  A file git does not track yet counts as all new.
- When nothing in the given paths changed since that ref, gdmutant runs no tests, exits 0, and still
  writes the report and job summary you asked for (an empty `mutants` list, no score), so `--json -`
  never needs a special case for it. A PR that touches no `.gd` file hits this every time.
- `--dry-run` lists the mutants gdmutant *would* generate, without Godot and without running any
  tests: a fast, dependency-free preview, useful before wiring up `--exclude` or scoping a large
  file. Not a substitute for a real run: it can't tell you anything your tests would actually catch.
  `gdmutant example` (a separate subcommand that writes a small bundled demo file,
  `gdmutant-hello-world.gd`, to try things on without a project of your own) followed by
  `gdmutant run gdmutant-hello-world.gd --dry-run` shows the shape on that file.

#### Failing tests

gdmutant refuses to run when your unmutated suite fails. A test that already fails would seem to
catch every mutant. If you can't fix the tests yet, pass `--allow-failing-tests`. In the project
config, the key is `allow-failing-tests = true`. It works with gdUnit4 and GUT, and needs a
gdmutant newer than 0.1.13.

- gdmutant runs the unmutated suite twice. A test that fails either time is left out of every
  verdict. A mutant counts as caught only when a test that passed both times now fails.
- The start of the run and the summary name up to ten of the left-out tests. A `--json` or `--html`
  report lists them all.
- A mutant ends as `error`, not caught, when a test that passed before is now skipped or missing.
  It does too when the only new failure is in a test with no clear result from those two runs.
- gdUnit4 names each row of a test's `test_parameters` by its values. gdmutant lists a row by its
  number instead, such as `test_rows:0`, because those values can change from run to run.
- A failure outside any one test, such as in `after_all()`, isn't in your list of tests. A mutant
  also ends as `error` when a test file reports a different number of failures like that.
- While some tests are left out, a mutant that hangs or uses too much memory also ends as `error`.
  A left-out test may be the one that hung.
- When more than half of your tests are left out, gdmutant warns you. The left-out tests may be the
  ones that check your script, so a survivor may not be a gap in your tests.
- gdUnit4 normally stops at the first failure. With this option it runs every test, so a run is
  slower.

It can't be combined with these:

- `--runner command`
- `--coverage-analysis`, unless it is `off`
- `--shard`
- `--save-baseline`
- `--load-baseline`

The reasons are in
[`docs/decisions/0032`](decisions/0032-running-against-a-baseline-with-known-failing-tests.md).

#### Splitting a run across machines

`--jobs` scales to one machine's cores. To use several machines, give each one a slice:
`--shard k/n` runs only the k-th of n slices of the mutants, and the machines pass nothing to each
other. Start the same command on n machines with `--shard 1/n` to `--shard n/n`:

```sh
gdmutant run corpus/ --project corpus --runner gdunit4 --shard 1/3 --json shard-1.json
```

- How the slices are cut. gdmutant lists every mutant the run would test, sorts them by file
  (relative to `--project`), then position, then what the mutant changes, and deals them out like
  cards: the first to shard 1, the second to shard 2, and so on around again. So each mutant is in
  exactly one slice, and slices differ in size by at most one. The cut is made after `--since` and
  every other filter, so the slices share out what those left. Nothing a machine decides goes into
  the sort (a coverage verdict, a time), and files are named relative to `--project`, so the
  machines agree without talking. Because `--project` decides those names, pass the same one on
  every machine, in `--dry-run` too. A source that sits outside `--project` would be named by its
  full path on one machine's disk, so `--shard` refuses it and exits `2`. The cut does not change
  with `--jobs`, `--runner` or `--coverage-analysis`. A mutant that coverage analysis reports as
  `no coverage`, and one a `# gdmutant: ignore` comment suppresses (listed as ignored), is dealt
  like any other. Slices are by count, not by time, so one can run longer than another.
- A slice is a run of its own. Each machine runs the unmutated baseline first (and, with coverage
  analysis on, its own marker runs) unless it loads a saved one (next section), exits as any run
  does (`0` when it completes, even with
  survivors), and writes its own `--json` and `--html` reports, which list only its mutants. A
  slice with no mutants, because `n` is more than the mutants there are, still completes: exit `0`,
  score `n/a`.
- A slice's score covers only its slice. The first line of its summary, and the top of its job
  summary, says so:

  ```text
  Shard 1/3: 3 of 8 mutants. Its score covers only this shard.
  ```

  Do not average the slices' scores, since slices differ in how many scored mutants they hold.
  Merge their `--json` reports instead, which gives the whole run's report and score. See
  [Merging the slices' reports](#merging-the-slices-reports).
- `--dry-run` lists the slice's mutants, with the same closing line:

  ```text
  $ gdmutant run gdmutant-hello-world.gd --dry-run --shard 2/2
  4 mutants for gdmutant-hello-world.gd:
    gdmutant-hello-world.gd:2:13  numeric  0 -> -1
    gdmutant-hello-world.gd:3:10  numeric  0 -> 1
    gdmutant-hello-world.gd:3:3  statement-deletion  return 0 -> pass
    gdmutant-hello-world.gd:5:3  statement-deletion  return max_value -> pass

  Shard 2/2: 4 of 8 mutants. Its score covers only this shard.
  ```

- `--resume` journals belong to one slice: a journal written under `--shard 1/3` is refused by
  `--shard 2/3`, by a different `n`, and by a run with no `--shard`, so give each slice its own
  journal file. Within a slice, resuming works as it does for a whole run.
- `--shard` takes exactly `k/n`: two whole numbers written with digits, with `1 <= k <= n`, such as
  `2/4`. `0/4`, `5/4`, `1/0`, `-1/4`, `2`, `1/2/3` and ` 1/4` exit `2` before anything runs.
- Every slice runs the whole baseline, and without `--load-baseline` its marker runs too (two
  under `--coverage-analysis per-file`), so splitting a run saves the mutants' time and not that
  fixed cost. The next section pays for the marker runs once.
- A `--since` run with no changed lines runs no tests and writes the same empty report whatever the
  slice, apart from the slice details below, so there is nothing to split and no slice line is
  printed. The slices' reports still merge, into that same empty report.

#### Sharing one coverage map between slices

With coverage analysis on, the marker runs are the same work on every slice. Do them once and hand
the map to every slice:

```sh
# Once, on one machine: no mutant runs, no report is written.
gdmutant run corpus/ --project corpus --runner gdunit4 --coverage-analysis per-file --save-baseline baseline.json
# Then on each of n machines, with the file copied over:
gdmutant run corpus/ --project corpus --runner gdunit4 --coverage-analysis per-file --shard 1/3 --load-baseline baseline.json
```

- `--save-baseline <file>` runs the unmutated baseline and, with coverage analysis on, the marker
  runs, over every mutant of the run (not one slice), writes what they found to `<file>`, and exits
  `0`. A red baseline exits `1`, as a run does. It cannot be combined with `--shard`,
  `--load-baseline`, `--resume`, `--json`, `--html` or `--report`, which exit `2`, since it runs no
  mutant. Its baseline always runs in an isolated copy of the project, the copy every `--jobs`
  worker gets, so the file serves a slice with any `--jobs`.
- `--load-baseline <file>` runs no marker run. It still runs the unmutated baseline, with every
  check a run makes, because a suite green on the saving machine can be red on this one (an addon
  installed per machine, an environment variable, an import cache). A red baseline exits `1`, as a
  run does, and one that ran a different number of tests than the saved one exits `2`. Each slice
  takes its own self-check sample from the map, so every slice with a `no coverage` mutant still
  re-runs at least one. With `--coverage-analysis off` the file saves a slice nothing.
- The file is refused, with exit `2` and a list of what differs, when it was written by another
  gdmutant version, for different sources, after a script or shader in the project changed (tests
  included; scenes, resources, `project.godot` and other files are not checked, as for `--resume`), or under a
  different `--runner`, `--tests`, `--godot`, `--command`, `--coverage-analysis`, `--exclude-tests`
  or `--since`, or with another version of the Godot `--godot` names, when gdmutant runs Godot
  itself. `--shard`, `--timeout`, `--coverage-self-check` and `--jobs` may differ: each slice
  works out its own per-mutant time budget from its own baseline. A file whose map has no entry
  for one of the slice's mutants is refused too. Files are named relative to `--project`, so the
  file works on a checkout in any folder, and a source outside `--project` is refused.
- The file is JSON. It holds the baseline's test count, and for each mutant whether a test reaches
  it and which test files do. It also names any test files that failed only in the marker run. It
  holds no source code and no times.
- A `--since` run with no changed lines runs nothing, so `--save-baseline` writes no file then, and
  each slice, which has nothing to run either, never reads one.

#### Merging the slices' reports

A slice's score covers only its own mutants. To get the whole run's report and score, collect each
slice's `--json` report on one machine and merge them:

```sh
gdmutant merge-reports shard-1.json shard-2.json shard-3.json --json report.json --html report.html
```

- The merged report is the one an unsharded run of the same mutants writes, the same JSON key for
  key: the same files in the same order, each file's mutants in the order the run made them, with
  the same `id`s. The report holds no timings, so nothing in it is allowed to differ. It prints the
  whole run's score, counted as a run counts it:

  ```text
  Merged 3 shard reports: 37 mutants. Mutation score: 62.5% (20 detected / 32)
  ```

- Give the reports in any order. `--json -` writes the merged report to stdout and the score line
  to stderr. `--html` writes the merged page, which names each file as the reports do.
  At least one of the two is needed.
- Every slice's report says which slice it is and what it ran under (see
  [Output schema](#output-schema-mutation-testing-elements-v2)). The merge is refused, with exit
  `2`, every problem listed and nothing written, unless:
  - every file can be read and is a report a `--shard` run wrote. A whole run's report is refused;
  - every slice was written by this gdmutant version;
  - the slices are `k/n` of one `n`, with each `k` from 1 to `n` given exactly once;
  - every slice ran the same sources, named the same way, under the same settings: the runner,
    `--command`, `--godot`, `--tests`, `--timeout`, `--since`, `--coverage-analysis`,
    `--coverage-self-check` and `--exclude-tests`. Flags that change no verdict, such as `--jobs`,
    `--progress`, `--resume` and `--load-baseline`, may differ. The Godot version is not compared
    here: `--load-baseline` already refuses a file saved under another one, so slices that share a
    saved baseline ran the same Godot;
  - no mutant is in two slices, and together they hold every mutant the run has.
- Files are named in a report the way you named them on the command line. So run each slice from
  the same place in its checkout with the same paths, such as `gdmutant run corpus/ --project
  corpus` from the checkout's root, and the slices name their files the same way in any folder. A
  path that names the checkout's own folder (an absolute one) differs between machines that check
  out to different folders, and the merge refuses it.

#### Parallelism

`--jobs N` runs N mutants at once, each inside its own copy of the project. Your own file is never
touched (see [How gdmutant writes to your files](#how-gdmutant-writes-to-your-files)). One
restriction on an explicit `N`: every file to mutate must sit inside `--project`, or the run exits 2.

The workers take mutants costliest first, so one slow mutant does not end the run running alone
while the other workers sit idle. A mutant's cost is the baseline time of the test files it runs,
the same estimate behind [Which test files cost the most](#which-test-files-cost-the-most). That
only varies under `--coverage-analysis per-file`, where each mutant runs just the files that reach
it. Under `off` and `all` every mutant runs the whole suite, so the order stays the order mutants
were generated in. So it does under `--runner command`, which reports no per-file times, and for
mutants that tie. Under `--resume`, a mutant the journal already holds is not run, and the rest
keep this order. Under `--shard`, the order is within the slice that machine runs. Only the time
each mutant starts moves. Verdicts, the score, the exit code and the order of the report are the
same as with `--jobs 1`, which runs mutants one at a time in generation order.

The baseline run, the one that checks your suite passes before any mutant runs, happens in a
copy of the project too, the same kind of copy each worker gets. A copy holds everything inside
your project folder except every `.git` (folder or file, at any depth) and any link that can't be
followed, and none of the state a
run keeps outside it. For Godot that state is
`user://`, the folder Godot keeps a game's saved data in. So a suite that passes only because
some file already sits in your real `user://`, and that no test creates, now stops the run with a
message that names the isolated copy. A suite that reads git, such as a `--runner command`
harness that runs `git describe` or `test -d .git`, fails the same way, because the copy has no
`.git`; the message names it, and `--jobs 1` is the way out. Before, it passed the baseline and then failed in every
worker, which counts as a kill, so the run reported a better score than a serial run would. To
fix it, make the suite create what it reads, or pass `--jobs 1`, which runs the baseline and
every mutant in your own project folder. The baseline copy is made and removed before the
workers start, so it adds copy time but no extra disk at the peak.

On Windows, once a worker's test command finishes or times out, gdmutant stops every process
that command started, including one started on purpose to outlive it, such as a build server.
So a test command must not rely on a background server another worker started. If it did, that
server could stop partway through, and the mutant would count as killed for a reason unrelated
to it. Turn off build-server reuse (for example MSBuild's node reuse) when running with `--jobs`.

Each worker's copy also turns off Godot's log file, `user://logs/godot.log`. A mutant that loops
forever printing an error can grow that file until the disk is full, and a finished run deletes
each worker's `user://` anyway. To read a worker's log while the run is still going, pass
`--godot-file-logging`. A `--jobs 1` run keeps your project's own setting.

Each worker's `user://` is a folder under `gdmutant/` in Godot's data folder (`%APPDATA%` on
Windows, `~/.local/share` on Linux). A run that is killed outright, by `kill -9`, Task Manager or a
cancelled CI job, never gets to delete its folders, so the next parallel run deletes them. While
a run is going, it holds an operating-system lock on a `<folder>.lock` file beside each of its
folders, and the operating system drops that lock when the process ends, however it ends. The next
run deletes only the folders whose lock it can take, so it never touches a run that is still
going. A folder with no lock file beside it, such as one left by gdmutant 0.1.9 or earlier, is
never deleted this way. Delete those by hand once no gdmutant run is going.

This cleanup also leaves alone the live workers of its own run. Linux ties a `flock` lock to the
open file, so opening the lock file again and trying to lock it is refused. The same is true of a
data folder on NFS. Before the NFS client asks the server for the lock, it checks the locks it
already holds, over both
[NFSv3](https://github.com/torvalds/linux/blob/v6.12/fs/lockd/clntproc.c#L537-L541) and
[NFSv4](https://github.com/torvalds/linux/blob/v6.12/fs/nfs/nfs4proc.c#L7560-L7563). That check
[compares open files](https://github.com/torvalds/linux/blob/v6.12/fs/locks.c#L939-L949). This comes
from reading the kernel's source at v3.10, v5.10 and v6.12. It was not measured on an NFS server.

The live test for this runs GdUnit4. GUT and the exit-code command runner get the same isolation
from the same code, but no live run proves GUT's.

`--jobs auto` picks a worker ceiling from your CPU count instead of a fixed number, the same
default mutmut uses (poodle reserves one core instead). Before starting each worker past the
first, it checks the system's 1-minute load average and holds off starting it while the system is
already at or above that ceiling, the same technique GNU make's `-j`/`-l` combo uses. The wait is
bounded to 30 seconds, not indefinite, so a busy machine slows a run down rather than making it
look hung.
There's no load signal on Windows, so `auto` there just starts the CPU-based worker count
immediately, no throttling to get wrong. `auto` never errors on a file outside `--project`, it
falls back to running that file serially instead, unlike an explicit `--jobs N` above 1, which
still exits 2 there: `auto` picks its own count, so it shouldn't turn a working default into an
error over a layout an explicit N was allowed to reject. For that same file, `auto` runs the
baseline in your own project folder as well, because those mutants run there too.

The default stays `1` (serial) even though `auto` is available: the load-average throttle only
watches CPU/IO contention, never disk, and disk (a full project copy per worker) is this tool's
real binding constraint. Opt in with `--jobs auto` deliberately, especially on a machine with
plenty of cores but a small or shared disk.

#### Resuming a stopped run

gdmutant writes its report only when a run ends. On a large project a run can take hours, and a
run that stops part way (a killed process, a restarted machine) would otherwise lose every verdict
so far. `--resume <file>` writes each verdict to `<file>` as it lands. Run the same command again
and gdmutant skips every mutant the file already has a verdict for, runs the rest, and writes the
report for the whole run.

- The unmutated baseline runs again first, and so do coverage analysis's marker runs when it is
  on. A red suite is still refused, unless you pass `--allow-failing-tests`. The time budget is
  measured afresh.
- The file is refused, with exit 2, if it was written for different sources, or if anything that
  can change a verdict differs:
  - a source file being mutated
  - any other script or shader in the project, tests and C# included. Folders whose names start with `.`,
    such as `.godot`, are not checked. Scenes, resources and `project.godot` are not checked
    either, since suites and Godot itself rewrite them. C# files that a build or GdUnit4 writes are
    not checked: those in a folder with a `project.assets.json`, or in `gdunit4_testadapter_v5`. Nor is any other kind of file, such as a
    Python script your `--command` runs. Start a new journal after you change one of these.
  - the runner, `--command`, `--godot`, `--tests`, `--timeout`, `--since`, `--shard`,
    `--exclude-tests` or `--allow-failing-tests`
  - which tests failed or passed in the unmutated suite, with `--allow-failing-tests`
  - the version of Godot `--godot` names, when gdmutant runs Godot itself
  - the coverage analysis settings, or the gdmutant version

  `--jobs` may differ.
- A mutant whose run failed (an `error` verdict) runs again.
- A verdict is written only once the run after it has finished, and not at all once gdmutant has
  begun to stop. So a run that stops loses the last verdict of each worker, as well as the mutants
  still running, and a suite that Ctrl-C cut short is not written as a verdict.
- A serial run that is killed can leave a mutant in the file it was mutating (see
  [How gdmutant writes to your files](#how-gdmutant-writes-to-your-files)). That file then counts as
  changed, so restore it, for example with `git checkout -- <path>`, before you run again.
- Delete the file to start over. A finished run's file still works: running the command again
  runs no mutant and rewrites the report.

Why these inputs are checked and the others are not:
[`docs/decisions/0022`](decisions/0022-resume-journal-checks-scripts-and-settings.md).

#### Coverage analysis

`--coverage-analysis all` runs the whole suite once, before any mutant, on a throwaway copy of the
project with a small marker call in front of each mutated statement. Each marker records that the
suite reached it. A mutant whose statement no test reached gets the verdict `no coverage`
(`NoCoverage` in the JSON) and does not run, apart from the self-check sample (below): until that
statement runs, the mutant changes nothing, so no test could fail because of it. Every other mutant runs the whole suite exactly as with the
option off. The default, `off`, is what gdmutant has always done.

- The score does not move. A `no coverage` mutant counts as undetected, like a survivor (the usual
  convention for this schema), so the option only splits the undetected mutants into "nothing runs this line" and
  "something runs it but checks nothing", which call for different fixes.
- With the option off, a run that has survivors says so once, after the survivors, in the console
  summary and in `--report step-summary`: some of them may be lines no test reaches, and
  `--coverage-analysis all` tells the two apart. `all` and `per-file` already report those lines as
  `no coverage`, so neither prints it.
- If tests fail in the marker run, or no marker records a hit for any of the run's mutants, `all` and
  `per-file` can't tell which lines no test reaches. Both summaries then say `not reported` and the reason where the `no coverage`
  count would be, and the line after the survivors gives the same reason.
- Some mutants can never be `no coverage`: code that runs when a script loads (a class-level `var`,
  a `const`), a statement holding `await`, and a one-line lambda. No marker can say whether a test
  reaches those, so they always run the whole suite.
- The marker run must be clean, or the whole run stops (exit 1) and says which rule failed: no
  `SCRIPT ERROR` appears anywhere in the output, the hits file exists and parses,
  and the test count matches the baseline's. Turn the option off to run without it. A clean run in
  which no marker fired does not stop: every mutant then runs against the whole suite.
- A test can pass in the baseline and fail in the marker run, for example one that checks the list of
  folders in your project, because the marked copy has one more. The run goes on, but a failing test may
  stop before code it reaches, so no mutant is reported as `no coverage` and every mutant runs the whole
  suite. gdmutant prints a line that says so and names the test files that failed, or says that the
  runner named none.
- A few `no coverage` mutants (three by default, picked the same way every run) also run against
  the whole suite as a self-check. Each must survive there. If one does not, the map is wrong and
  the run stops (exit 1), naming the mutant and both verdicts. The console summary always says how
  many it compared, zero included.
- It needs `--godot` with every runner, `--runner command` included: gdmutant runs Godot once to
  register its recorder in the marked copy. The recorder adds a `_gdmutant/` directory, a global
  class `_GdmMarks` and an autoload `_GdmHitsWriter` to the copy. A project that already uses one
  of those names is refused rather than overwritten.
- With `--runner command`, the command must run the project in the directory it starts in (for
  example `--path .`), since the marked copy is where it starts. A command that names your project
  by an absolute path runs the unmarked original, writes no hits, and the run stops saying so.

`--coverage-analysis per-file` does all of that, and then runs each remaining mutant against only
the test files that reach it. It needs `--runner gdunit4` or `--runner gut`: an exit code cannot say
which tests ran, so a custom `--command` is refused rather than quietly run in full. To leave slow
suites out, use `--exclude-tests` with `--runner gdunit4`: an excluded suite never runs, so a line
only it reaches is reported as no coverage. gdUnit4 matches an entry against any part of a suite's
path, so `slow_test` also leaves out `slow_test_extra.gd`.

- The marker run becomes two passes instead of one: the suite forwards, then the same test files in
  the opposite order. The second pass stops the run if no marker fires in it, since one did in the
  first. Every clean-run rule above applies to both, plus two more: at least one test
  file must open a window, and the number of test files that opened one must match the number the
  run's own report names. A hook that never fires would otherwise make every line look unreached.
- With GUT, both passes run your project's own pre-run hook too, the `pre_run_script` in
  `res://.gutconfig.json`. If the hook doesn't load, or errors, the run stops and names it.
- A line is only run against a chosen few test files when both passes credit it to exactly the same
  ones. A line reached while no test file was running (code that runs when a script loads, a timer
  that fires after the suite's summary), and a line the two passes credit differently, both run the
  whole suite. The summary counts the second kind as order-dependent lines.
- A line reached only by test files with no tests to run, such as a GUT script that skips itself, runs
  the whole suite too.
- If tests fail in the forward pass, the files they are in run for every mutant, on top of the files that
  reach it. A mutant no test reached runs just those files, and is not reported as `no coverage`. The
  reverse pass must fail the same files. If it does not, every mutant runs the whole suite. If the
  report does not say which file a failing test is in, the run stops (exit 1).
- If the reverse pass has failing tests while the forward pass was clean, the suite depends on the
  order its files run in. gdmutant says so, names the files that failed, and runs without selection
  for the rest of that run. You still get the `no coverage` verdicts.
- The reverse pass also checks that your test runner ran the files it was given, and only those, in
  that order. If it did not, selection would run your whole suite for every mutant while the
  summary reported a saving, so gdmutant says so and runs without selection instead. The usual
  cause is a test framework reading a configuration file of its own: GUT reads
  `res://.gutconfig.json` unless told otherwise, and a `dirs` key there is *added* to whatever
  `-gtest=` names, so nothing is ever restricted. Move those directories onto `--tests` and out of
  the config file to get selection.
- A kill from a selected run is confirmed before it is believed: the same test files run once
  against your unmutated source. If they fail there too, the kill was not the mutant's, so the
  mutant is re-run against the whole suite and the summary counts it as an order-coupled kill. Each
  distinct set of files is confirmed once per run, not once per mutant.
- The self-check covers selected mutants as well. A sample of them (three by default) also runs
  against the whole suite, and the two verdicts must match. `--coverage-self-check all` checks
  every mutant both ways, which is the full equivalence check and costs a whole-suite run per
  mutant. The console summary always says how many it compared.
- The summary reports what the selection bought: how many mutants ran a subset, the mean share of
  the suite a mutant ran, and the order-dependent and order-coupled counts.

#### Why coverage analysis is off unless you ask for it

Both settings were measured on three real projects before the default was chosen, and the default
stayed `off`. Two of the three could not run them at all then: on one, a test asserts its own project's
top-level directory list and gdmutant's recorder adds a directory to it, and on the other, tests
produce Godot runtime errors on purpose, which the marker run refuses to trust. Neither is something
the project did wrong. A failing test like the first no longer stops a run. A runtime error still does.

When no test reaches any of the code being mutated, the run does not stop. It says so and runs every
mutant against the whole suite, as with coverage analysis off, so you see those mutants as survivors
and not as `no coverage`. A marker run that recorded nothing cannot show that its recorder worked, so
gdmutant reports nothing from it.

Where it does run, the two settings behave differently. `all` buys an honest verdict rather than
speed, and it costs a marker run plus its self-check runs, so it is a small loss on wall-clock
unless a large share of your mutants sit on lines no test reaches. `per-file` is the one that saves
real time, and only once a run has enough mutants to pay off two marker passes and up to six
whole-suite self-check runs. The numbers, and what would change the default, are in
[`docs/decisions/0018`](decisions/0018-coverage-analysis-stays-off-by-default.md).

The design is
[`docs/decisions/0017`](decisions/0017-markers-for-no-coverage-and-test-selection.md).

#### What makes a run fast

A run costs one test-suite run per mutant, and each one starts its own Godot process. Five things
change that cost. They are listed here once, with where each is explained.

- `--jobs N` runs N mutants at once, each in its own copy of the project. It is the lever that helps
  most runs, and it costs disk, one project copy per worker. See [Parallelism](#parallelism).
- `--coverage-analysis per-file` runs only the test files that reach a mutant's line, instead of the
  whole suite. It saves test time, not Godot startup time, so it helps most when the suite's cost is
  spread unevenly over many test files. It is slower than a plain run on a small run, because it
  first spends two marker passes and some self-check runs, and some projects cannot use it at all.
  See [Coverage analysis](#coverage-analysis) and
  [why it is off by default](#why-coverage-analysis-is-off-unless-you-ask-for-it).
- `--since <ref>` mutates only the lines changed since a git ref, so a pull request pays for its own
  diff and not the whole file. See [Scoping a run](#scoping-a-run).
- `--shard k/n` gives each of n machines its own slice of the mutants, so one run finishes in the
  time of its largest slice, plus a baseline each, and the marker runs each or once with
  `--save-baseline` and `--load-baseline`. See
  [Splitting a run across machines](#splitting-a-run-across-machines).
- `--resume <file>` keeps each verdict as it lands, so a run that stops part way restarts where it
  left off instead of from zero. It saves a restart, not a first run. See
  [Resuming a stopped run](#resuming-a-stopped-run).

#### Which test files cost the most

The end of a console run lists up to five test files that cost the run the most, so you know which
tests to speed up first:

```
Slowest test files (baseline time x mutants that ran the file, an estimate):
  1. res://tests/test_physics.gd: 4.00s x 120 mutants = 8m 0s  (62.1% of the estimate)
  2. res://tests/test_inventory.gd: 1.50s x 120 mutants = 3m 0s  (23.3% of the estimate)
  3. res://tests/test_save.gd: 0.94s x 120 mutants = 1m 53s  (14.6% of the estimate)
```

A file's cost is its time in the unmutated baseline run, taken from the test framework's report,
times the number of mutants that ran it. It is an estimate: it leaves out the extra whole-suite
runs the self-check and an order-coupled kill add, and a mutant resumed with `--resume` counts as
if it had run. What it shows depends on the settings:

- **`--coverage-analysis off` and `all`**: every mutant that ran used the whole suite, so each
  file is counted once per mutant that ran. The list is then your files ranked by their own time.
  Under `all`, a mutant on a line no test reaches is not counted: it did not run, apart
  from the self-check sample, whose whole-suite run is one of the extra runs the estimate leaves
  out.
- **`--coverage-analysis per-file`**: each mutant counts only for the files that reach its line, so
  a quick file that many mutants run can outrank a slow file that few do. A mutant re-run against
  the whole suite because its files did not pass alone counts for every file.
- **`--runner command`**: the command reports no per-file times, so the list is replaced by one
  line, `Slowest test files: unavailable, the baseline's report gave no per-file test times (the
  command runner never reports any).` GUT and GdUnit4 print the same line when their report carries no
  durations.
- If some files that selection chose are named differently in the report, they have no time to
  rank. The list is then headed "a partial estimate", shows no shares (they would add up to a whole
  the run never measured), and ends with a line counting those files. If none of the chosen files
  has a time, the list is replaced by one line saying the names differ.

With more than five files, the list ends with a line counting the rest. A run that tested no
mutant prints nothing. `--timeout` does not change the list. The job summary
and the HTML report do not carry it.

#### Refusing a dirty tree

`--require-clean` refuses to run unless git holds a copy of the source it could restore (exit 2 on
uncommitted changes, a gitignored file, a file outside any repository, or a machine with no git).
Without it, gdmutant only *warns* and proceeds: it never blocks on a prompt, so it's safe for a
headless agent. `--no-require-clean` overrides a `.gdmutant.toml` that sets `require-clean = true`,
for the one run that has to go ahead on a dirty tree anyway.

#### Job summary

`--report step-summary` writes survivors, with their explanations, as Markdown to the GitHub Actions job summary
(`$GITHUB_STEP_SUMMARY`), or to stdout when that variable is unset: see [Keeping stdout
parseable](#keeping-stdout-parseable) for how that interacts with `--json -`. `step-summary` is the
only value it takes, and repeating the flag changes nothing. Invalid mutants get their own list above the
survivors (the first 10, each with the reason it never ran, then a count of the rest). It's advisory: a failed write only warns,
and never changes the score or exit code. [GitHub Actions](#github-actions) covers the common case,
where the Action sets `$GITHUB_STEP_SUMMARY` itself.

With `--since`, the summary lists at most 7 survivors from each changed file, in the order the
survivors were found, so a noisy file cannot hide another file's survivors. It ends with one
`+K more survivors not shown` line, where K counts what was left out across all files (`+1 more survivor not shown` when K is 1). When the run
has the coverage-analysis pointer (see `--coverage-analysis`), it comes after that line. Only the
summary is trimmed. The score, the console summary and the JSON and HTML reports keep every
survivor. Without `--since` the summary lists them all. With `--shard`, each slice writes its own
summary and caps its own survivors per file, so a file whose survivors fall in several slices can
show up to 7 in each.

#### Progress output

Nothing predicts a finish time: before the run gdmutant states the mutant count, during it a
heartbeat reports what's finished, and the closing `Done in ...` line gives the real wall-clock:
parse that, not the opening line. `--progress plain` forces the heartbeat cadence otherwise chosen
automatically off a TTY or in CI. `--progress none` silences the whole stream, including that
closing line, so use it only when you don't need the duration.

### Keeping stdout parseable

With `--json -` the report is the only thing on stdout. The human summary and per-mutant progress
go to stderr. No flag can quietly append to it:

- `--html <path>` is safe to combine. The report goes to stdout, the page goes to the file, and the
  `Wrote HTML report to ...` note goes to stderr with the rest of the human text.
- `--report step-summary` is safe whenever `$GITHUB_STEP_SUMMARY` is set, which is always true on
  GitHub Actions. Unset, its Markdown would fall back to stdout, and gdmutant exits 2 with a message
  naming both flags rather than mixing two documents into one stream.
- `--dry-run` is the one case where stdout is not the report. It ignores `--json` and prints its
  plain-text mutant list there, and says on stderr that it is doing so. Do not pair it with a run
  you parse.

`--json <path>`, a real path rather than `-`, sidesteps the question entirely: the report goes to
that file and stdout carries only human text.

### Project config (`.gdmutant.toml`)

gdmutant reads `.gdmutant.toml` from the directory it runs in. Its keys seed the defaults of the
flags of the same name (an explicit flag on the command line still wins):

```toml
# project = "." (this file's own folder) needs no trust; any other project does, see below
project = "."
runner = "command"
# command and godot need --trust-config, see below
command = "godot --headless --script res://tests/run_tests.gd"
# godot = "/Applications/Godot.app/Contents/MacOS/Godot"
# exclude = ["*_generated.gd", "*/vendor/*"]
# exclude-tests = ["slow_test"]  # --runner gdunit4 only
# allow-failing-tests = true  # --runner gdunit4 or gut only, newer than 0.1.13
```

`gdmutant init` writes a starter version of that file for you, so the first one you ever see
doesn't have to be hand-typed. It sets `tests` to gdmutant's own default (`res://test`) and looks
for an installed `addons/gdUnit4` or `addons/gut` in the current directory, setting `runner` to
whatever it finds -- both uncommented. Every other key, including the three trust-required ones
below, is written as a commented example instead of a guess. It refuses to overwrite an existing
`.gdmutant.toml` unless you pass `--force`:

```sh
gdmutant init            # writes ./.gdmutant.toml, refusing if one is already there
gdmutant init --force    # overwrite an existing one
```

Three of those keys are trust-required: `command` and `godot` name a program gdmutant would
execute, and `project` names the directory every other operation is rooted in, the `cwd` of every
subprocess and, under `--jobs N`, a tree copied once per worker. In a checkout you did not write,
that file is somebody else's instruction about what runs and what gets read on your machine, so
gdmutant refuses to act on those three and exits 2 instead, even if you also pass the matching
flag yourself, since the file setting one of them at all is what needs your say-so, not just a
disagreement between the file and the flag. The refusal fires on any run, `--dry-run` included, and
it is the exit-2 cause most likely to surprise an agent working in a directory it did not create.

```sh
gdmutant run scripts --trust-config
```

`--trust-config` acts on the file's `command`, `godot`, and any other `project`. Use it only
where the checkout is trusted. Otherwise, remove those keys from `.gdmutant.toml` and pass them as
flags instead. Every other key is read normally: none of them can decide what gets executed or
read, so none of them ever need trust.

One `project` value needs no trust: the folder `.gdmutant.toml` itself sits in, which is the folder
you ran gdmutant from. `project = "."` is the usual way to write it, and any other spelling of that
same folder counts too (`./`, its absolute path, a symlink to it). gdmutant asks the operating
system whether the two are one folder rather than comparing text. Pointing gdmutant at the folder
you are already standing in reaches nothing you did not already choose. Every other `project`
still needs `--trust-config`, including `..`, a neighbouring folder, a subfolder, and a symlink that
leads anywhere else. `command` and `godot` always need it.

### Exit codes (the contract)

- `0`: the run completed. Survivors are normal output, not a failure. Parse them. Every exit-0 path
  except `--dry-run` writes the report you asked for, including `--since <ref>` with no changed
  lines: that one is an empty report, not an empty stdout. `--dry-run` writes no `--json`/`--html`
  report at all, says so on stderr, and prints its mutant list to stdout instead.
  `--save-baseline` runs no mutant and refuses the report flags; its exit `0` means its file was
  written.
  `gdmutant merge-reports` exits `0` once the merged report is written.
- `1`: the unmutated *baseline* suite failed. Fix your tests first, or leave the failing ones out
  with [`--allow-failing-tests`](#failing-tests). With `--coverage-analysis all` or `per-file`,
  also: a marker run was not clean, or the self-check found a mutant a real run does not agree with.
- `2`: a setup or input error. The stderr message says which one. The causes:
  - the source is unreadable or not valid GDScript, or no given path holds a parseable `.gd` file
  - `--project` does not name an existing directory
  - `--require-clean` was set and gdmutant could not confirm git holds a copy of the source: a
    dirty tree, a file git ignores, a file outside any repository, or a machine with no git
  - `.gdmutant.toml` sets `command`, `godot`, or a `project` other than its own folder, and
    `--trust-config` was not passed, or
    that file cannot be read or holds a value of the wrong type
  - the test-runner executable was not found: `godot`, or the program named by `--command`
  - `--runner command` with no `--command`, or a `--command` string that cannot be split into words
  - `--since` names a ref git cannot diff against
  - `--shard` is anything but `k/n` with `1 <= k <= n`, or a source sits outside `--project`
    (the same for `--save-baseline` and `--load-baseline`)
  - `--load-baseline` names a file that cannot be read, is not a saved baseline, or was saved for
    a different run, or this machine's baseline ran a different number of tests than the saved
    one; or `--save-baseline` is combined with a flag it cannot act on, or cannot write its file
  - `--resume` names a file that cannot be opened, is not a gdmutant journal, or was
    written for different sources or settings
  - `--jobs` above 1, or `--coverage-analysis all`, with a source file that does not sit inside
    `--project`
  - `--jobs` below 1
  - `--allow-failing-tests` with an option it can't be combined with (see
    [Failing tests](#failing-tests))
  - `--coverage-analysis per-file` with `--runner command`
  - `--json -` and `--report step-summary` together with `$GITHUB_STEP_SUMMARY` unset: two
    documents, one stdout
  - a report file could not be written, or the source file could not be rewritten or put back
  - `gdmutant merge-reports` was given neither `--json` nor `--html`, or reports that cannot be
    merged (see [Merging the slices' reports](#merging-the-slices-reports))
- `128` plus the signal's number: something stopped gdmutant before it finished, such as Ctrl-C
  (`130`) or a time limit that sends SIGTERM (`143`). Expect no summary and no report. A gdmutant
  newer than 0.1.13 ends Ctrl-C with one line, where earlier ones print a traceback.

### How long a mutant gets

A mutation can put your code in an infinite loop, so every mutant runs under a time budget. Run
out of it and the mutant counts as caught, the same as a failing test. That makes the budget
load-bearing in an uncomfortable way: set it too low and a suite that was merely slow gets
recorded as a hang, which is a kill that never happened, and your mutation score quietly goes up.

gdmutant sets it from your own baseline run, which it has to do anyway:

```
budget = 2 x (the time your tests took) + 8 seconds + (your framework's startup)
```

The split is the point. Your test framework's report says how long the tests themselves took.
Whatever is left of the baseline's wall-clock is Godot booting and the framework starting up, and
no mutation can make a process boot slower, so that part is added back as measured rather than
multiplied. On a small Godot suite the startup is most of the run, so multiplying all of it used
to inflate every budget several times over for no reason. The 8 seconds absorb run-to-run variance
and the cost of several suites running at once. The budget never drops below 10 seconds.

With `--coverage-analysis per-file`, a mutant that runs three of your thirty test files is
budgeted for those three files' time, not the whole suite's.

A mutant that runs out of budget is not called a hang on that evidence. It runs again, on its
own, under a much larger budget that allows the tests to take ten times as long. If it finishes,
it was never stuck, and its real verdict is what gets reported. Only the mutants that ran long pay
for this. The summary says what happened:

```
  timeout:  2  (counted as killed)
  reprieved: 1  (ran past the first budget, then finished: not hangs)
  of the timeouts, 2 confirmed by a second, longer run
```

`reprieved` is the number of kills you would have been handed by a tool that took the first budget
at its word.

`--jobs N` does not change the budget. Multiplying it by the worker count, which gdmutant used to
do, cancelled the parallelism on exactly the mutants that hang: N hanging mutants across N
workers, each allowed N times the budget, take as long as running them one at a time.

Setting `--timeout` yourself fixes the budget at that number and turns the second run off. You
named a number, so gdmutant uses it. The same number limits the unmutated suite and the coverage
marker run, so set it higher than your whole suite takes. Unset, those two get 600 seconds.

A loop that never ends can also fill your machine's memory before its time runs out. On Linux and
Windows, a gdmutant newer than 0.1.13 stops a mutant that uses more than four times the memory your
unmutated suite used, or more than 2 GiB if that is higher. It counts as a timeout, with no second
run, and `--timeout` does not turn this off. The summary counts these stops, and the JSON report's
`statusReason` says how much each one used. With `--jobs N`, each of the N workers can use that
much.

### How gdmutant writes to your files

What gdmutant does to the file you point it at depends on `--jobs`.

With `--jobs 1`, the default, gdmutant mutates the source file in place and writes the original back
in a `finally`, after every mutant and on a normal exit or Ctrl-C. A gdmutant newer than 0.1.13 also
does this when a time limit stops it (SIGTERM) or you close the terminal (SIGHUP). In 0.1.13 and
earlier, either one can leave a mutant in your file.

With `--jobs` above 1, each worker copies the whole project except every `.git` and any link that can't be followed, and mutates the file inside its own
copy. The file you point at is never written at all, so nothing in your working tree can change and
`--require-clean` guards against a risk this mode does not carry.

A serial run has two ways to leave a mutant on disk:

- A hard kill between the mutating write and the restore: SIGKILL, power loss, or on Windows, ending
  the process or closing its window.
- A failed restore. gdmutant writes through a temporary file and a rename, and keeps no degraded
  fallback: when that staged write cannot be made (no room for the temporary file, a failed flush
  to disk, a Windows lock that outlasts its retries) it refuses rather than write in a way that
  could truncate the file. On the *restore* write, that refusal ends the run with exit 2 and leaves
  the mutant in your file. No crash is involved.

So on a serial run, commit or stash first, or pass `--require-clean`. Treat exit 2 as a reason to
inspect the source file rather than only to retry: the message names the path gdmutant could not
write, and `git checkout -- <path>` puts the original back.

The restore is byte-exact, and a file that mixes line endings gets each one back. In 0.1.13 and
earlier, a file that holds any CRLF comes back entirely CRLF. If the file can't be read, or changes
after gdmutant reads it, gdmutant writes the whole file with one kind of ending.

### Output schema (`mutation-testing-elements`, v2)

`--json -` emits one report object, in the
[`mutation-testing-elements`](https://github.com/stryker-mutator/mutation-testing-elements) schema:

```json
{
  "schemaVersion": "2",
  "thresholds": {"high": 80, "low": 60},
  "files": {
    "corpus/turn_order.gd": {
      "language": "gdscript",
      "source": "<full file source>",
      "mutants": [
        {
          "id": "0",
          "mutatorName": "comparison",
          "replacement": ">=",
          "location": {"start": {"line": 8, "column": 17}, "end": {"line": 8, "column": 18}},
          "status": "Survived",
          "description": "Your tests pass whether this says `>` or `>=` ...",
          "statusReason": "Passing here is false confidence, not proof ... Add a test that ..."
        }
      ]
    }
  }
}
```

- `status` is one of `Killed`, `Survived`, `Timeout` (the mutation hung the suite or used too much
  memory: a detection, so it counts as killed), `Ignored` (a `# gdmutant: ignore` annotation suppressed it, excluded
  from the score), `CompileError` (the mutant didn't parse, or, under GdUnit4 and GUT, Godot
  could not compile it; never counted as killed), or
  `RuntimeError` (the runner failed to execute it, e.g. a Godot crash), or, only with
  `--coverage-analysis all` or `per-file`, `NoCoverage` (no test reaches it, so it did not run, apart from the self-check sample, and it is scored
  like `Survived`). The console summary and
  the job summary use different names for `CompileError` and `RuntimeError`: `invalid` is `CompileError`, `error` is
  `RuntimeError`. Same counts, same meaning, just spelled differently between the human-facing
  summary and the JSON `status` enum.
- A `CompileError` mutant carries `statusReason`: Godot's error message for the mutated file (for
  example a warning your project treats as an error), cut to 400 characters, or a plain note when
  the mutated source did not parse or the run gave no message for it. Read it as prose, not an
  interface.
- A `Timeout` mutant carries `statusReason` only when it was stopped for its memory: how much it
  used, and the limit.
- Every `Survived` mutant carries two prose fields, and they are the reason to read this report
  rather than only its locations: `description` states the gap, what no test pins, and
  `statusReason` states why that matters and where to start a test. Relay both to whoever writes
  the test. Read them, do not pattern-match on them: the wording is prose, not an interface.
- A `NoCoverage` mutant carries both fields too, saying that no test reaches the line and that a
  test calling it is where to start.
- An `Ignored` mutant reuses `statusReason` for the reason its annotation gave, if it gave one, and
  carries no `description`.
- Locations are 1-based. The `end` `column` is exclusive.
- Actionable survivors are the mutants with `"status": "Survived"`, and with coverage analysis
  on, `"status": "NoCoverage"` too. Those are the gaps a test should close.
- Mutant order is deterministic (fixed generation order), so `id`s and the survivor list are
  stable across runs and safe to diff between attempts.
- A `--shard` run's report adds a top-level `config` object, the schema's free-form record of how
  a run was made: `{"gdmutant": {"version": ..., "shard": "2/3", "mutants": <the whole run's
  count>, "settings": {...}}}`. Its mutant `id`s are the ones the whole run gives those mutants, so
  they skip numbers in a single slice. A run that left out
  [failing tests](#failing-tests) writes a `config` too. It holds only `knownFailingTests`, a list
  of `[file, suite, test]`. Any other run writes no `config`.
  `gdmutant merge-reports` reads both, and drops `config` from the merged report.
- `--html` is also machine-readable: the page embeds this same report in a
  `<script type="application/json" id="mutation-test-report">` block, so a report someone sent you as
  HTML can be parsed with no second file and no re-run. The embedded bytes differ from `--json`'s
  (packed onto one line, `</` escaped as `<\/` so it cannot end the `<script>` tag early, vs.
  `--json`'s pretty-printing), but parsed, the two are the same report.

### The survivor → killing-test loop

Same loop the [README's survivors section](../README.md#killing-survivors) walks a human through
(pick a target, kill or annotate every survivor, re-run, move on), driven from JSON instead of the
console:

1. Run with `--json -`, capture stdout, and read `files[<path>].mutants`.
2. For each `"Survived"` mutant: it gives you a `location`, the `replacement` (the exact change
   no test caught), and the `description` / `statusReason` pair explaining the gap. Write or
   strengthen a test that *fails* under that change, usually an assertion pinned to the boundary or
   value the mutation moves.
3. Re-run and confirm that mutant is now `"Killed"`.
4. If a survivor is a genuine equivalent mutant, one that *cannot* change observable behavior
   (e.g. a clamp whose boundary can't be reached), annotate its line so it becomes `Ignored`
   (excluded from the score):
   - `# gdmutant: ignore`: suppress every mutant on the line.
   - `# gdmutant: ignore[comparison]`: suppress only that operator's mutant(s) on the line, when a
     killed or timeout mutant shares the line (use the `mutatorName` from the report). Comma-list
     several: `ignore[comparison, numeric]`.
   - Trailing text is the reason (surfaced as `statusReason`): `# gdmutant: ignore[comparison]
     equivalent at the boundary`.
   - Put the comment at the end of the line of code. On a line of its own, or misspelled, it
     suppresses nothing. gdmutant warns about a comment on its own line and about common
     misspellings, such as `Ignore`, a missing colon or a missing `]`.

   Only suppress *proven* equivalents (or benign, brittle-to-kill mutants, with a reason). See
   [`docs/decisions/0004`](decisions/0004-equivalent-mutant-ignore-annotation.md) and
   [`0006`](decisions/0006-operator-scoped-ignore-and-ignored-status.md).
   gdmutant marks no mutant `Ignored` on its own. Lifecycle boilerplate (`_notification`, a field
   set to `null`, default parameter values) was checked and is not suppressed:
   [why](survivors/README.md#lifecycle-boilerplate-checked-for-automatic-suppression).
5. A survivor inside an `assert` is step 4's commonest case, and it needs no analysis to
   recognise: a failed `assert` aborts the Godot process, so no in-process test can pass on the
   original and fail on the mutant. Its `description` says so, and `gdmutant` counts them under the
   survivor list. Do not try to write a test for one. Annotate the line or leave it. Full
   reasoning: [the assert section](survivors/README.md#assert).

### Worked example (the bundled corpus)

`corpus/turn_order.gd` clamps an initiative value into `[0, max_value]`:

```gdscript
static func clamp_initiative(value: int, max_value: int) -> int:
	if value < 0:
		return 0
	if value > max_value:
		return max_value
	return value
```

The corpus suite tests `clamp_initiative(-3, 10) == 0`, `(12, 10) == 10`, `(6, 10) == 6`.

#### A killable survivor

The numeric mutant `0 -> -1` on `if value < 0` survives: at `value == -3`
both the original and the mutant return `0`, so the existing tests can't tell them apart. At
`value == -1` they differ: the original clamps to `0`, the mutant returns `-1`. The boundary test
kills it:

```gdscript
func test_clamp_initiative_lower_boundary() -> void:
	assert_int(TurnOrder.clamp_initiative(-1, 10)).is_equal(0)  # kills `< 0` -> `< -1`
```

#### A genuine equivalent

The comparison mutant `> -> >=` on the *upper* clamp
(`if value > max_value`) can never be caught: at `value == max_value` the original falls through to
`return value` (which is `max_value`) while the mutant returns `max_value` directly. Every other
input already agrees. Suppress it with a reason:

```gdscript
	if value > max_value:  # gdmutant: ignore  (>= is equivalent: value == max_value returns max either way)
		return max_value
```

Beware near-misses: the *lower* clamp's `< -> <=` looks equivalent but isn't. At
`value == 0, max_value == -1` the original returns `-1` while `<= 0` returns `0`, so a test kills it.
Suppress only a mutant you have *proven* equivalent across all inputs. If you're unsure whether a
mutant is killable, it usually is. Write the test.

## Troubleshooting

- `gdmutant run: error: argument --html: expected one argument` (or a `--runner` choice list
  missing `gut`, or any other flag behaving like an old version). `pip install .`/`pip install
  gdmutant` warns when its `gdmutant.exe` lands somewhere not on PATH ("The script gdmutant.exe is
  installed in ... which is not on PATH"). If an older `gdmutant` from a different Python install
  is earlier on PATH, that's the one your shell runs, silently. Check `gdmutant --version` first.
  If it names an older release than the one you meant to install, that is the mismatch. Same if a
  tool run from a checkout silently prefers a stale git-pinned dependency over the one you just
  installed (`tool.uv.sources` in `pyproject.toml`, if the project has one). If the version looks
  right, check the path instead: `Get-Command gdmutant` (PowerShell) or `which gdmutant` (bash/zsh)
  shows which `gdmutant.exe` actually answers, and compare it against the path pip's warning named.
  Fix by adding that directory to PATH, or by uninstalling the older `gdmutant` first.
- "GUT found no tests …" on the baseline run. Nothing is broken: `--tests` defaults to
  `res://test`, GUT's layout puts suites in `test/unit/`, and `-gdir` doesn't search
  subdirectories. Pass `--tests res://test/unit`. For a *tree* of suites, run GUT yourself with
  `-ginclude_subdirs` behind `--runner command`.
- "GUT ran 0 tests" partway through a run. That one is real: a mutant broke a test file badly
  enough that GUT skipped its suite and ran the rest green. Reported as an error, not a survivor.
- The addon isn't found. The actual message names the missing directory and the fix directly:
  `error: the GdUnit4 addon was not found in the project: addons/gdUnit4/ is missing under
  <project>. Install GdUnit4 (Godot Asset Library), or run without the addon via --runner command
  --command "<your headless test command>".` GUT's version reads the same way with `addons/gut/`.
  GUT or gdUnit4 must already be installed and enabled in the project `--project` names. gdmutant
  installs neither.
- Everything survives. Usually the tests never ran: run your suite by hand first. Godot exits `0`
  even on a harness that fails to *compile*, so gate a `--command` harness on `can_instantiate()`.
- It's slow. Godot boots once per mutant. Mutate one file at a time, and use `--jobs N`, real but
  sub-linear (~3× at `--jobs 4`), since the workers contend for CPU and RAM. Watch the closing line
  for how much of the time was timeouts. A few hanging mutants can outweigh every other mutant
  combined, and the per-mutant budget caps each one: see
  [How long a mutant gets](#how-long-a-mutant-gets).
- The first run goes quiet for minutes right after it starts. gdmutant does warn you first (the
  GUT/gdUnit4 runners print a "preparing the project" notice, and `--runner command` warns too when
  the project has no `.godot/` directory), but the wait itself is silent: that's Godot importing
  every asset in the project, once, which gdmutant can't see into or report on. Run `godot
  --headless --path <project> --import` yourself first so every later run starts in seconds.
- On Windows, gdmutant starts `godot.exe`, even when your shell finds a `godot.cmd` first. A gdmutant
  newer than 0.1.13 warns you and names both files. Pass the full path of the `.exe` you want with `--godot`, or inside
  `--command` under `--runner command`.
- No JUnit XML? Point the exit-code runner at any headless command that exits non-zero on failure.
  `--godot <path>` only applies to the GUT/gdUnit4 runners above. Under `--runner command`, gdmutant
  runs your `--command` string exactly as given and never edits it, so if `godot` isn't on your
  PATH, write its full path directly into the command yourself:

  ```sh
  gdmutant run ../my-project/src/module.gd --project ../my-project --runner command --command "godot --headless --script res://tests/run_tests.gd" --json
  ```

### GitHub Actions-specific failures

- The "Run gdmutant" step logs the fully-resolved CLI invocation inside a collapsible
  `gdmutant command` group before running it, expand it first: it shows exactly what
  `--project`/`--runner`/`--tests` and everything else resolved to, which is usually enough to spot
  a wrong input on its own.
- `addon-version: <anything other than installed>` fails the step immediately with
  `::error::addon-version='<value>' is not supported yet. Only 'installed'`. Cloning the addon at a
  ref instead of vendoring it is a planned fast-follow, not built yet.
- `since` set but the base commit isn't in your clone fails with `error: git diff for --since <ref>
  failed: <detail>`, or `error: could not run git for --since <ref>: <detail>` if git itself can't
  run. Add
  `fetch-depth: 0` to the workflow's `actions/checkout` step, its default fetches one commit, which
  usually doesn't include the base commit `since` needs.
- An invalid `godot-version` fails inside the underlying
  [`chickensoft-games/setup-godot`](https://github.com/chickensoft-games/setup-godot) step, before
  gdmutant itself ever runs, with whatever message that action produces. Check the version string
  against [Godot's release list](https://godotengine.org/download/archive/) first.
- `runner: command` set with no `command:` (or a blank one) fails the "Run gdmutant" step with
  `error: --runner command requires a non-empty --command`, exit code 2, the same message and exit
  code the CLI's `--command` flag gives for the identical mistake.

## GitHub Actions

gdmutant ships as a GitHub Action too (`kphutt/gdmutant`, wrapping the CLI). These examples are
bare steps to add into a workflow you already have. Starting from nothing instead? [The README's
GitHub Actions section](../README.md#github-actions) has a complete, standalone workflow file to
save as-is (see GitHub's [Quickstart for GitHub
Actions](https://docs.github.com/en/actions/quickstart) too, if you haven't written one before):

```yaml
- uses: kphutt/gdmutant@v0.1.13
  with:
    godot-version: "4.7.0"   # the only required input
    project-path: ./
```

This is the gdUnit4 default (`runner: gdunit4`): no `tests:` needed, since gdUnit4's usual layout
already matches gdmutant's own default, `res://test`. For GUT, whose stock layout puts suites in
`test/unit/` instead, set both `runner` and `tests` explicitly:

```yaml
- uses: kphutt/gdmutant@v0.1.13
  with:
    godot-version: "4.7.0"
    project-path: ./
    runner: gut
    tests: res://test/unit
```

It sets up Python and Godot, installs gdmutant, runs it, and writes every survivor (with its `gap`
/ `risk` / `start` explanation) to the workflow's job summary, where reviewers already look
(`job-summary: false` skips that). With `since`, the summary shows at most 7 survivors for each
changed file and counts the rest. The job summary reads like this (a real run against this repo's
own bundled corpus, trimmed to one survivor):

````markdown
## gdmutant: mutation report

**Mutation score: 61.1%**

11 killed · 0 timeout · **7 survived** · 0 ignored · 0 invalid · 0 error

### Surviving mutants (7)

Each is a line a bug could live on that no test catches. gdmutant explains the gap, not just the location:

#### `corpus/turn_order.gd:13` · comparison

```gdscript
    if value < 0:
```

Changed `<` to `<=`: every test still passed.

**The gap.** Your tests pass whether this says `<` or `<=`. No test checks this line with an
input the two decide differently, so what this comparison decides is untested.

**Why it matters, and where to start.**

Passing here is false confidence, not proof. A later refactor or merge that changes this
comparison slips through green. If it has a right answer, no test guards it.

Add a test where `value` equals `0`, and assert the result you expect. That input separates `<` from
`<=`. Only you know the right result.

[Explain the `comparison` operator](https://github.com/kphutt/gdmutant/blob/main/docs/survivors/README.md#comparison)
````

Every other survivor repeats that same shape (`path:line`, the changed source line, the gap, and
where to start). The `report-json` output holds the path to the `mutation-testing-elements`
report, ready to hand to an upload-artifact step (worked example under Outputs below). Survivors
are output, not failure: the step exits non-zero only on a real error, such as a red baseline
suite. The project and a suite that already passes must be there, plus the GUT or gdUnit4 addon if
you use either. The action installs none of that.

Godot itself is cached between runs (the underlying `chickensoft-games/setup-godot` step sets
`cache: true`), so only the first run on a given runner pays Godot's own download cost. What
caching does not touch is gdmutant's own per-mutant cost, Godot boots once per mutant either way,
the same real but sub-linear `--jobs N` scaling the CLI Troubleshooting section describes above
applies here too, budget CI minutes accordingly rather than assuming the cached step made the run
itself fast. No secrets and no elevated `permissions:` are needed, the action reads only the
checked-out code and writes a step output plus, optionally, the job summary.

OS support: the only workflow that exercises this action end to end
(`.github/workflows/action-smoke.yml`) runs on `ubuntu-24.04`, so that's the one platform actually
verified. Most of the action's steps run via `shell: bash` (the three that `run:` a script), which
GitHub-hosted Windows runners provide too (Git Bash), so it plausibly works there and on macOS
runners as well, but neither is independently tested today.

### Inputs

| Input | Required | Default | Description |
|---|---|---|---|
| `godot-version` | Yes | *(none)* | The Godot version to set up, e.g. `4.7.0`. |
| `project-path` | No | `./` | The Godot project directory (`--project`). |
| `paths` | No | the whole project | Source file(s)/directories to mutate, space-separated (gdmutant's positional targets). Quote a path that has a space in it. Excludes `addons/` and test files. |
| `runner` | No | `gdunit4` | Test runner: `gdunit4`, `gut`, or `command` (`--runner`). |
| `tests` | No | gdmutant's default, `res://test` | The test directory (`--tests`). |
| `command` | No | *(none)* | The test command, for `runner: command` (`--command`). Required when `runner` is `command`, ignored otherwise. |
| `since` | No | mutate the full target | Only mutate lines changed since this git ref (`--since`): the fast, per-PR diff-scoped mode. |
| `args` | No | *(none)* | Extra raw arguments appended to the invocation, verbatim. |
| `job-summary` | No | `true` | Write survivors (with explanations) to the job summary as Markdown (`--report step-summary`). Set `false` to skip. |
| `godot-use-dotnet` | No | `false` | Set up the .NET (Mono) build of Godot instead of the standard build. |
| `addon-version` | No | `installed` | How the test-runner addon is provided. Only `installed` (already vendored in your project) ships today. Cloning the addon at a ref is a planned fast-follow. |
| `ref` | No | *(none)* | Install gdmutant from this git ref (tag/branch/SHA) instead of PyPI: the escape hatch for testing an unreleased commit. Most consumers never need this. |
| `gdmutant-version` | No | *(none)* | Install this exact published PyPI version instead of deriving one from the pinned `uses:` ref. Rarely needed. |

Setting both `ref` and `gdmutant-version` is unusual, but if you do, `gdmutant-version` wins and
installs from PyPI, `ref` is ignored entirely for that run. You are very unlikely to hit this: pick
one or the other.

`runner: command` needs `command` set too, the same headless command the CLI's `--command` flag
takes:

```yaml
- uses: kphutt/gdmutant@v0.1.13
  with:
    godot-version: "4.7.0"
    project-path: ./
    runner: command
    command: godot --headless --script res://tests/run_tests.gd
```

`command` runs directly, not through a shell, same as `--command` on the CLI: a pipe or several
commands chained together needs an explicit shell to interpret them, wrap it yourself:

```yaml
    command: bash -c "godot --headless --script res://tests/run_tests.gd | tee test-output.log"
```

`args` is for flags this table doesn't model at all (`--trust-config`, `--jobs`, `--timeout`),
not a second way to reach a shell.

`since` reads the base commit out of your clone, so the workflow's `actions/checkout` step needs
`fetch-depth: 0`. Its default fetches one commit, the base commit is not among them, and the
gdmutant step then fails on a git error rather than mutating anything.

If your project's `.gdmutant.toml` sets `command`, `godot`, or a `project` other than `.`, add
`args: --trust-config`. Without
it gdmutant refuses to run at all and the step fails, for the reason given under [Project
config](#project-config-gdmutanttoml) above.

### Outputs

| Output | Description |
|---|---|
| `report-json` | Path to the mutation-testing-elements JSON mutation report the run wrote. |

Give the gdmutant step an `id` to reach its output from a later step:

```yaml
- uses: kphutt/gdmutant@v0.1.13
  id: gdmutant
  with:
    godot-version: "4.7.0"
    project-path: ./

- uses: actions/upload-artifact@043fb46d1a93c77aae656e7c1c64a875d1fc6a0a # v7.0.1
  with:
    name: mutation-report
    path: ${{ steps.gdmutant.outputs.report-json }}
```

### Pinning

Pin the exact release tag, such as `@vX.Y.Z` (the README's example names the latest
one). gdmutant's release tags cannot be moved or deleted, and releases from 0.1.8 on are also
immutable. There are no major-version tags such as `@v1`. If your policy requires commit IDs, pin the release's commit instead, with the tag as a
comment: `kphutt/gdmutant@<sha> # vX.Y.Z`.

Dependabot can keep the pin up to date, as PRs you review before taking:

```yaml
# .github/dependabot.yml
version: 2
updates:
  - package-ecosystem: github-actions
    directory: /
    schedule:
      interval: weekly
```
