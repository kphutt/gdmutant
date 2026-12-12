<h1 align="center">
  <img src=".github/assets/banner.png" alt="gdmutant: banner with Frank the Mutant, the project mascot" width="1200">
</h1>

<p align="center"><strong>Mutation testing for GDScript and Godot: find the bugs your green tests would miss.</strong></p>

<p align="center">
  <a href="https://github.com/kphutt/gdmutant/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/kphutt/gdmutant/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://pypi.org/project/gdmutant/"><img alt="PyPI" src="https://img.shields.io/pypi/v/gdmutant?cacheSeconds=300"></a>
  <a href="#compatibility"><img alt="Godot 4.5+" src="https://img.shields.io/badge/Godot-4.5%2B-478cbf?logo=godot-engine&logoColor=white"></a>
  <a href="https://github.com/bitwes/Gut"><img alt="GUT 9.x" src="https://img.shields.io/badge/GUT-9.x-478cbf"></a>
  <a href="https://github.com/godot-gdunit-labs/gdUnit4"><img alt="gdUnit4 6.x" src="https://img.shields.io/badge/gdUnit4-6.x-478cbf"></a>
  <a href="https://www.python.org/downloads/"><img alt="Python 3.12+" src="https://img.shields.io/badge/python-3.12%2B-blue?logo=python&logoColor=white"></a>
  <a href="https://github.com/kphutt/gdmutant/blob/main/LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-green"></a>
</p>

<p align="center"><sub>A community tool, not affiliated with or endorsed by the Godot Foundation.</sub></p>

## What it is

gdmutant puts small, deliberate bugs into your GDScript and checks whether your tests notice. It
runs on top of the test runner you already use: [GUT](https://github.com/bitwes/Gut),
[gdUnit4](https://github.com/godot-gdunit-labs/gdUnit4), or any headless test command that exits
non-zero on failure. Say your code has this line:

```gdscript
if damage > armor:
```

gdmutant changes a copy of it to `>=` (the flip from `a > b` to `a >= b`):

```gdscript
if damage >= armor:
```

and runs your tests again. Each changed copy is a *mutant*. If a test now fails, your tests caught
the change, and the mutant is *killed*. If every test still passes, the mutant *survived*: a real
bug like it could sit on that line and your tests would not notice. Here, a survivor means no test
checks the result when `damage` equals `armor`.

Coverage tells you a line *ran*. A survivor shows you a change on that line that got past every
test.

gdmutant shows where your tests would miss these kinds of bug:

- an off-by-one boundary: `>` against `>=`, `<` against `<=`
- wrong logic: `and` against `or`, a dropped `not`
- wrong math: `+` against `-`, `*` against `/`, `%` swapped for `*` or `/`
- a wrong value: a number bumped one step, `true` against `false`
- a missing line: a statement deleted, where no test checks what it did

The [survivor reference](docs/survivors/README.md) lists every kind of change it makes.

It is a plain command-line tool with no AI inside, and it makes the same mutants every time, so you
can also use it to check tests an AI wrote.

The `--html` report, open on `turn_order.gd`. A survivor in the source, `and` marked on line 27:

<p align="center">
  <img src=".github/assets/html-report-survivor-code.png" alt="turn_order.gd:27, return alive and not stunned, with and marked as a survivor" width="580">
</p>

and its detail card: what it means, why it's risky, and how to close it.

<p align="center">
  <img src=".github/assets/html-report-survivor-card.png" alt="The detail card: survived, boolean, turn_order.gd:27, func can_act. Gap: tests pass whether this needs both sides or just one. Risk: a change that loosens or tightens the guard would pass every test. Start: add a test where exactly one side is true and the other false, and assert the outcome" width="760">
</p>

gdmutant is at 0.x. Issues are welcome, and [CONTRIBUTING.md](CONTRIBUTING.md) says how to help.

## Prerequisites

- [Godot](https://godotengine.org/) 4.5+ with gdUnit4 6.x or the command runner, or 4.7+ with GUT
  (see [Compatibility](#compatibility) for exact versions). gdUnit4 6.x refuses Godot older than
  4.5. Godot must be on your PATH so a plain `godot --version` works, or pass `--godot <full-path>`
  on every gdmutant command instead.
- [GUT](https://github.com/bitwes/Gut) or [gdUnit4](https://github.com/godot-gdunit-labs/gdUnit4),
  already installed and enabled in your project, if you use either. A different test runner works
  too, via `--runner command`: any headless command that exits non-zero on failure.
- [Python](https://www.python.org/downloads/) 3.12+ (check with `python --version`).
- A test suite that already passes. gdmutant reruns your tests once per mutant and reports the
  ones they miss, so it needs a green baseline to compare against, not a red one.

## Quickstart

This copies `corpus/`, a small real Godot project kept in this repo for this, and mutates the
copy: one script and its real gdUnit4 suite, to try gdmutant on before your own project. Run it
in an empty folder. It takes about a minute once Godot and Python are installed. The commands
are for a POSIX shell such as bash (on Windows, Git Bash).

```sh
git clone https://github.com/kphutt/gdmutant      # for corpus/ and the gdUnit4 installer
python gdmutant/scripts/install_gdunit4.py        # gdUnit4 isn't in git: this fetches it into gdmutant/corpus/
cp -r gdmutant/corpus corpus                      # your own copy of the example project
pip install 'gdmutant==0.1.*'                     # the released CLI, from PyPI (0.x: pin the minor)
gdmutant run corpus/turn_order.gd --project corpus --runner gdunit4 --html
```

The last command reruns the copy's tests once per mutant. It goes quiet for a bit right after it
starts: that's Godot importing the project, a one-time cost, not a hang. What it looks for is a
**survivor**: a mutant whose test run still passed, a line where a real bug could hide and
nothing would catch it. (`gdmutant run corpus/turn_order.gd --dry-run` lists the mutants without
Godot or a test run.)

Output, shortened (`...` marks the cut):

```
...

  corpus/turn_order.gd:27   func can_act

     27 |     return alive and not stunned
        |                  ^  changed  and  to  or: every test still passed

  gap    Your tests pass whether this needs both sides (`and`) or just one
         (`or`). No test covers the case that tells them apart: the
         operands disagreeing (one true, one false).

  risk   Your tests can't tell 'needs both' from 'needs either.' A change
         that loosens or tightens this guard would pass every test.

  start  Add a test where exactly one side is true and the other false,
         and assert the outcome.

  more   https://github.com/kphutt/gdmutant/blob/main/docs/survivors/README.md#boolean
──────────────────────────────────────────────────────────────────────────

Some of these survivors may be lines no test reaches. `--coverage-analysis all` tells the two apart.

Results

Mutation score: 61.1%
  killed:   11
  timeout:  0  (counted as killed)
  survived: 7
  ignored:  0  (suppressed, excluded from score)
  invalid:  0
  error:    0

Wrote HTML report to gdmutant-report-turn_order-<timestamp>.html. Open it in a browser.
```

`survived: 7` means seven mutants got past every test. `--coverage-analysis all` also runs the
suite once on a marked copy of the project, to find the lines no test reaches, and reports those
mutants as "no coverage" instead of running each one (it still runs a few to check itself).

## Point it at your own project

```sh
pip install 'gdmutant==0.1.*'   # gdmutant is 0.x: pin the minor so a new one is a move you make on purpose
```

Pick your test runner with `--runner` (required): [GUT](https://github.com/bitwes/Gut) or
[gdUnit4](https://github.com/godot-gdunit-labs/gdUnit4). Godot has no built-in test runner, so both
ship as addons: a plugin folder (`addons/gut/` or `addons/gdUnit4/`) that lives inside a Godot
project. Whichever you pick needs to already be installed there, in the project you're pointing
gdmutant at. Godot itself needs to be on PATH, or point at it with `--godot <path>`.
gdUnit4's usual test layout matches gdmutant's default `--tests res://test`, so a gdUnit4 command
needs no `--tests` flag. GUT needs it spelled out: its stock layout puts suites in `test/unit/`
instead, and GUT's own `-gdir` doesn't search subdirectories.

```sh
# GUT
gdmutant run ../my-project/src/module.gd --project ../my-project --runner gut --tests res://test/unit --json
```

```sh
# gdUnit4
gdmutant run ../my-project/src/module.gd --project ../my-project --runner gdunit4 --json
```

For a runner of your own, pass `--runner command --command "<your test command>"`.

The path can also be a folder: gdmutant then mutates every `.gd` file under it, skipping
`addons/`, folders whose names start with a dot, and GUT and gdUnit4 test scripts. Without
`--project`, gdmutant takes a lone folder you name as the project, or else the first file's own
folder. So pass `--project` with the project's top folder unless the path you give is that folder.

A run costs about one run of your test suite per mutant. `--since main` mutates only the lines
that `git diff main` shows as added or changed, and a file git does not track yet counts as all
new. `--jobs N` runs up to N mutants at once, each worker on its own copy of the project
(`--jobs auto` picks N from your processor count). See
[the guide](docs/gdmutant-guide.md#parallelism) before you raise it: each copy takes disk space.

Typing those flags every run gets old. [`gdmutant init`](docs/gdmutant-guide.md#project-config-gdmutanttoml) writes a starter
`.gdmutant.toml` in the current directory so you don't have to. gdmutant reads that file from the folder you run it in. It
sets `tests` to `res://test` and, if it finds a gdUnit4 or GUT addon already installed, sets
`runner` to match. Every other setting it knows is listed as a commented example. The keys that
name a program or another folder (`command`, `godot`, and a `project` other than the folder the
file is in) stop the run unless you pass `--trust-config`. It won't overwrite a config you already
have unless you pass `--force`.

```sh
gdmutant init                   # writes .gdmutant.toml; set its keys, then drop those flags
```

`--json` writes a report in the
[`mutation-testing-elements`](https://github.com/stryker-mutator/mutation-testing-elements) schema,
for scripts and other tools to read. A bare `--json` writes it to a file with a timestamp in its
name, and `--json -` prints it to stdout. The
[survivor reference](docs/survivors/README.md) explains the summary's `ignored`, `invalid` and
`error` counts.

A run exits `0` when it completes, survivors or not: there is no score that fails it. It exits `1`
when your tests fail before any mutant runs, or a coverage-analysis check fails, and `2` on a
setup or input error, with the reason on stderr.
[The guide](docs/gdmutant-guide.md#exit-codes-the-contract) lists every cause.

## Killing Survivors

1. Pick one file to work on.
2. For each survivor, read the `gap` and `start` lines under it in the output, and write a test
   that fails on the changed code and passes on yours.
3. If a change cannot alter what the code does (an *equivalent* mutant), mark its line instead,
   naming the kind of change and your reason, as in
   `# gdmutant: ignore[comparison] equal case cannot happen`. A bare `# gdmutant: ignore` hides
   every mutant on the line
   ([annotation syntax](docs/gdmutant-guide.md#the-survivor--killing-test-loop)).
4. Run gdmutant again on that file, and move on when every survivor is killed or marked.

A mutation score isn't a target to hit, it's a direction to watch. There's no universal "good"
number.

## GitHub Actions

gdmutant also ships as a GitHub Action, so a pull request can report its own survivors. This is a
complete, standalone workflow file. Save it as `.github/workflows/mutation.yml`. Already have a
workflow and just want to add gdmutant as one more step in it? See [the guide's GitHub Actions
section](docs/gdmutant-guide.md#github-actions) instead, which shows the bare step on its own.

```yaml
name: Mutation testing
on:
  pull_request:
  push:
    branches: [main]

jobs:
  gdmutant:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          fetch-depth: 0        # `since` below needs the base commit in the clone
      - uses: kphutt/gdmutant@v0.1.11
        with:
          godot-version: "4.7.0"   # the only required input
          paths: src                # what to mutate (default: the whole project)
          runner: gdunit4            # or gut, or command
          # A PR diffs against its base commit. A merge to main diffs against the commit
          # it replaced. Either way, only the code that actually changed gets mutated.
          since: ${{ github.event_name == 'pull_request' && github.event.pull_request.base.sha || github.event.before }}
```

It sets up Godot, installs gdmutant, and writes each survivor's `gap` / `risk` / `start` explanation
into the job summary. The step only fails on a real error, like an already-red suite, not on
survivors. Your project's existing GUT or gdUnit4 addon, and a suite that already passes, are all
it needs.

The same `since` scoping works locally too. Adding `--since origin/main` to a run checks only your
latest changes, for fast iteration before you commit. The Action runs it the same way in CI, so
every PR gets checked automatically, even one you didn't run gdmutant against yourself.

Every input and output, and how to pin a version, is in
[the guide](docs/gdmutant-guide.md#github-actions).

## Compatibility

| | Verified at every release | Expected to work |
|---|---|---|
| Godot | 4.7.2 (gdUnit4 and GUT), 4.5.2 (gdUnit4) | 4.5+ with gdUnit4 or the command runner, 4.7+ with GUT |
| Runner | GUT 9.7.1, gdUnit4 6.2.3 | GUT 9.x, gdUnit4 6.x, any headless command |

## How changes are made

Every change lands as a reviewed pull request. The maintainer's own pull requests get an automated
review, which checks each one against its stated intent, and against the backlog row it cites when
it cites one. Each finding is fixed before merge, deferred to a follow-up, or declined,
and the PR's thread says which. A few of the times review caught something real:

- [#417](https://github.com/kphutt/gdmutant/pull/417) (merged as
  [#421](https://github.com/kphutt/gdmutant/pull/421)): the suite's work-count check missed a new
  test's sleep hidden in a conditional expression. The test now uses a fake clock and never sleeps.
- [#423](https://github.com/kphutt/gdmutant/pull/423): a failed drift check also skipped saving the
  costs file, so every later sweep would fail. A stale costs file now warns for one sweep.
- [#427](https://github.com/kphutt/gdmutant/pull/427): the hang-guard check passed when the guard
  ran but timed no test call. That case now fails the check.
- [#431](https://github.com/kphutt/gdmutant/pull/431): replacing a timing test left two retry
  branches in the worker pool untested. A new test forces each timeout path at once.
- [#440](https://github.com/kphutt/gdmutant/pull/440): a mutant caught by the type check would
  be counted as pending, so two summaries would disagree. Both now share one definition of pending.

## Documentation

- [Survivor reference](docs/survivors/README.md): every operator explained, the score formula, how to kill or justify each.
- [Design & architecture](docs/design/DESIGN.md): the engine and the "Saboteur & the Jury" design.
- [The gdmutant guide](docs/gdmutant-guide.md): the CLI, troubleshooting, and the GitHub Action, in one place.
- [Contributing](CONTRIBUTING.md) (dev loop: `uv run python scripts/dev.py lint|test|build`) · [Changelog](CHANGELOG.md) · [Credits](docs/credits.md)

## License

[MIT](LICENSE), © 2026 kphutt.
