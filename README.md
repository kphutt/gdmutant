<h1 align="center">
  <img src=".github/assets/banner.png" alt="gdmutant: banner with Frank the Mutant, the project mascot" width="1200">
</h1>

<p align="center"><strong>Mutation testing for GDScript and Godot: find the bugs your green tests would miss.</strong></p>

<p align="center">
  <a href="https://github.com/kphutt/gdmutant/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/kphutt/gdmutant/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://pypi.org/project/gdmutant/"><img alt="PyPI" src="https://img.shields.io/pypi/v/gdmutant?cacheSeconds=300"></a>
  <a href="#compatibility"><img alt="Godot 4.3+" src="https://img.shields.io/badge/Godot-4.3%2B-478cbf?logo=godot-engine&logoColor=white"></a>
  <a href="https://github.com/bitwes/Gut"><img alt="GUT 9.x" src="https://img.shields.io/badge/GUT-9.x-478cbf"></a>
  <a href="https://github.com/godot-gdunit-labs/gdUnit4"><img alt="gdUnit4 6.x" src="https://img.shields.io/badge/gdUnit4-6.x-478cbf"></a>
  <a href="https://www.python.org/downloads/"><img alt="Python 3.12+" src="https://img.shields.io/badge/python-3.12%2B-blue?logo=python&logoColor=white"></a>
  <a href="https://github.com/kphutt/gdmutant/blob/main/LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-green"></a>
</p>

<p align="center"><sub>A community tool, not affiliated with or endorsed by the Godot Foundation.</sub></p>

## What it is

Coverage tells you a line *ran*. Mutations tell you if a bug there would be *caught*: a killed
mutant means yes, a survivor means no. A standalone CLI, no AI required. You can use it to check whether AI-generated tests catch deliberately introduced bugs.

The same idea exists for other languages, such as [mutmut](https://github.com/boxed/mutmut) for Python.

gdmutant mutates your GDScript (flips `>`↔`>=`, `and`↔`or`, bumps a number, deletes a statement),
reruns your tests once per change, and reports the survivors.

The `--html` report, open on `turn_order.gd`. A survivor in the source, `and` marked on line 27:

<p align="center">
  <img src=".github/assets/html-report-survivor-code.png" alt="turn_order.gd:27, return alive and not stunned, with and marked as a survivor" width="580">
</p>

and its detail card: what it means, why it's risky, and how to close it.

<p align="center">
  <img src=".github/assets/html-report-survivor-card.png" alt="The detail card: survived, boolean, turn_order.gd:27, func can_act. Gap: tests pass whether this needs both sides or just one. Risk: a change that loosens or tightens the guard would pass every test. Start: add a test where exactly one side is true and the other false, and assert the outcome" width="760">
</p>

## Prerequisites

- [Godot](https://godotengine.org/) 4.3+ with GUT or the command runner, or 4.5+ with gdUnit4 6.x,
  which refuses older Godot (see [Compatibility](#compatibility) for exact versions). It must be
  on your PATH so a plain `godot --version` works, or pass `--godot <full-path>` on every gdmutant
  command instead.
- [GUT](https://github.com/bitwes/Gut) or [gdUnit4](https://github.com/godot-gdunit-labs/gdUnit4),
  already installed and enabled in your project, if you use either. A different test runner works
  too, via `--runner command`: any headless command that exits non-zero on failure.
- [Python](https://www.python.org/downloads/) 3.12+ (check with `python --version`).
- A test suite that already passes. gdmutant reruns your tests once per mutant and reports the
  ones they miss, so it needs a green baseline to compare against, not a red one.

## Quickstart

This mutates `corpus/`, a small real Godot project bundled in this repo just for this: a real
script and a real GUT/gdUnit4 suite to try gdmutant against before pointing it at your own.

```sh
git clone https://github.com/kphutt/gdmutant   # for corpus/, the sample project you'll mutate

cd gdmutant                                # corpus/ lives right here, at the repo root

pip install 'gdmutant==0.1.*'              # the released CLI, from PyPI (0.x: pin the minor)

gdmutant run corpus/turn_order.gd --dry-run
# preview: lists the mutants gdmutant would try. No Godot needed, no test run, no survivors yet.
```

That's a preview, not the payoff: `--dry-run` only lists mutants, it never runs a test against
them. The actual point of gdmutant is the **survivor**: a mutant whose test run still passed,
meaning it marks a line where a real bug could hide and nothing would catch it. Seeing one for
real means rerunning `corpus/`'s actual GUT/gdUnit4 suite:

```sh
python scripts/install_gdunit4.py          # gdUnit4 is a Godot addon that isn't vendored in git. This fetches it

# The first run below goes quiet for a bit right after it starts: that's Godot importing every
# asset in the project, a one-time cost, not a hang.
gdmutant run corpus/turn_order.gd --project corpus --runner gdunit4 --html
# mutates one file, reruns corpus/'s real GdUnit4 tests against each mutant
```

Output:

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

Typing those flags every run gets old. `gdmutant init` writes a starter `.gdmutant.toml` in the
current directory so you don't have to. It sets `tests` to the usual default and, if it finds a
gdUnit4 or GUT addon already installed, sets `runner` to match. Every other setting is listed as a
commented example. It won't overwrite a config you already have unless you pass `--force`.

```sh
gdmutant init                   # writes .gdmutant.toml, then edit it and drop the flags
```

On a project big enough for the run to take a while, `--jobs auto` picks a worker count for you
instead of making you choose. It uses the machine's processor count as a ceiling, and on Linux and
macOS it also watches the load average (a rolling measure of how busy the machine is) and waits
up to 30 seconds before starting each extra worker while that is high, so a long run shares the
machine rather than taking it over. After 30 seconds it starts the worker anyway. Windows has no
load average, so there it just uses the ceiling.

`--json` follows the
[`mutation-testing-elements`](https://github.com/stryker-mutator/mutation-testing-elements) schema

See the [survivor reference](docs/survivors/README.md) for what
`ignored`, `invalid` and `error` mean.

## Killing Survivors

Kill each survivor with a real test, or mark a genuine equivalent with `# gdmutant: ignore` and a
reason ([annotation syntax](docs/gdmutant-guide.md#the-survivor--killing-test-loop)). Re-run until nothing survives. A mutation score
isn't a target to hit, it's a direction to watch. There's no universal "good" number.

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
      - uses: kphutt/gdmutant@v0.1.10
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
| Godot | 4.7.2 (gdUnit4 and GUT), 4.5.2 (gdUnit4) | 4.3+ (4.5+ with gdUnit4 6.x) |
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
