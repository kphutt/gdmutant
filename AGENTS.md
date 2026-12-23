---
type: how-to
status: active
created: 2026-07-11
---

# gdmutant: contributor & AI-assistant guide

A mutation-testing tool for GDScript and Godot. It
mutates a project's source (flip `>`↔`>=`, `and`↔`or`, bump a number, …), reruns the tests per
mutant, and reports survivors: lines a bug could live on that no test catches. This is the
fast-orientation guide for anyone (human or AI) *contributing to* gdmutant's own source. The
product rationale is in [`README.md`](README.md), and the authoritative design is in
[`docs/design/DESIGN.md`](docs/design/DESIGN.md). Driving gdmutant as a tool (invoking the CLI,
not editing its code) is a different job: see
[`docs/gdmutant-guide.md`](docs/gdmutant-guide.md) instead.

## Setup

gdmutant is a [uv](https://docs.astral.sh/uv/) project. Install uv, then:

```sh
uv sync --frozen      # fetches the pinned Python (via .python-version) + locked deps into .venv
```

Run commands with `uv run`.

The live self-test suites below need a real Godot binary, which `uv sync` does not provide (`uv`
owns only Python here). `mise.toml` pins the same Godot release CI runs against. Install
[mise](https://mise.jdx.dev/), then `mise install` fetches it. `mise which godot` prints the path
to pass as `GDMUTANT_GODOT`. Never add Python to `mise.toml`. That stays `uv`'s alone.

## Build · test

```sh
uv run ruff check .            # lint
uv run ruff format --check .   # format
uv run mypy gdmutant           # type check (strict)
uv run pytest                  # tests + coverage
uv run pip-audit               # dependency audit
```

`scripts/dev.py` groups the everyday subset of those into one discoverable command, for the fast
inner loop while you're still writing a change (a hand-copied list of the same commands above, so
unlike `scripts/verify_local.py` it *can* go stale if `ci.yml` changes and nobody updates it):

```sh
uv run python scripts/dev.py lint    # ruff check + ruff format --check + mypy
uv run python scripts/dev.py test    # pytest
uv run python scripts/dev.py build   # uv build
```

It is not a replacement for `scripts/verify_local.py` below, which is the one command that mirrors
the full CI `verify` job and is what you run before opening a pull request.

A whole `uv run pytest` ends with a ratchet on the number of processes the suite started
(`RATCHET_LOG` in `tests/test_speed_budget.py`, printed under "launch ratchet" on every run), and
the live self-test ends each session by checking its gdmutant runs against a committed number
(`RUNS_LOG` in `tests/test_selftest_live.py`). Both fail when the count goes up. On CI they also
fail when it goes down, and name the lower number to commit. `WORK_LOG` pins the flood sizes,
sleeps and timeouts the suite's tests use. The full mutation sweep fails when more mutants timed
out than the cap in `TIMEOUTS_LOG` (`scripts/check_mutmut_stats.py`). Change any of these numbers
only by adding a log line that says why. `ci.yml`'s Verify runs the suite with `--numprocesses=auto` (pytest-xdist), and the
ratchet adds up what each worker counted, so a launch that happens once per process and is then
reused (a template, a cached answer) has to be booked as such (`COUNTER.once_per_process` in
`tests/launch_budget.py`), or the count would depend on which worker ran which test.

The live self-test runs its tests side by side on worker threads (`_ahead` in that file,
`tests/live_ahead.py`), because its time is almost all Godot starting. A new test there that starts
Godot takes `_ahead`, and makes its projects with that file's helpers, which import each kind of
project once and give every copy a `user://` of its own. Two tests that share a `user://` can break
each other. `GDMUTANT_LIVE_WORKERS=1` runs them one at a time instead.

Three suites are env-gated and stay out of a plain `uv run pytest` (so `verify` stays
Godot-free). Run them when touching the adapter, runners, parallelism, or CLI file-handling:

```sh
# Live self-test: drive the shipped CLI against a real Godot on the corpus.
# Run `mise install` first: an unset or empty GDMUTANT_GODOT skips this whole file silently.
# Even with GDMUTANT_GODOT set, 40 of its 54 tests skip just as silently unless the GdUnit4 and
# GUT addons are installed into the corpus first (23 skip with only GdUnit4 missing, 17 with only
# GUT missing): run scripts/install_gdunit4.py and scripts/install_gut.py before trusting a run of this file to mean anything more than "Godot
# itself starts".
GDMUTANT_GODOT=$(mise which godot) uv run pytest tests/test_selftest_live.py
# `--jobs N` soundness: drive gdmutant against a probe suite built to collide on `user://`, and
# compare several parallel runs with a serial one. Unlike the two suites around it, this one FAILS
# rather than skips when the GdUnit4 addon is missing or GDMUTANT_GODOT is unset: with
# GDMUTANT_GODOT set and the addon missing it fails whether or not you named the file, and with it
# unset it fails when you named the file (which is how you run it). Only the unset-GDMUTANT_GODOT
# whole-suite run skips, and that skip raises a warning so it shows under -q. It is the one gate
# for the bug class where a parallel run reports fewer survivors than exist, so a green run that
# checked nothing is the worst outcome.
GDMUTANT_GODOT=$(mise which godot) uv run pytest tests/test_selftest_parallel_determinism.py
# Dogfood harness: run gdmutant against a real GdUnit4 checkout. Two checks: parse coverage,
# and the whole-directory regression guard (Godot-free, ~5s each), run once for v6.0.0 and once
# for v6.2.3, each read from the clone's git objects (the clone's files are left as they are). The
# clone needs both tags (`git fetch --tags`); a missing tag fails, and only an unset variable skips.
# CI's GdUnit4 self-test worker runs it against a clone of just the two pinned tags, built by
# scripts/fetch_gdunit4_tags.py (which fetches them, checks each against its pinned commit, and runs
# git fsck). Point it at any GdUnit4 clone:
GDMUTANT_GDUNIT4_CLONE=<path-to-a-gdUnit4-checkout> uv run pytest tests/test_dogfood_gdunit4.py
```

## Tech stack (decided)

- Language: Python 3.12 (pinned via `.python-version`), managed with uv (hash-pinned
  `uv.lock`, with uv itself floored in `pyproject.toml`'s `[tool.uv]`). Rationale for Python over GDScript:
  [`docs/decisions/0001`](docs/decisions/0001-write-the-engine-in-python-not-gdscript.md).
- Runtime dependency: [`gdtoolkit`](https://github.com/Scony/godot-gdscript-toolkit), the
  GDScript parser the adapter mutates.
- Test-runner adapters: GdUnit4 and GUT are peer JUnit-XML adapters over one runner contract
  (both run via `godot --headless`, and neither is privileged in the engine), plus the framework-neutral
  exit-code command runner for any harness without JUnit output. See
  [`docs/decisions/0011`](docs/decisions/0011-runner-agnostic-adapter-seam.md).
- Report format: the `mutation-testing-elements` JSON schema (renders in its HTML viewer).

## Conventions

- `main` is protected, and new behavior comes with tests: this is a testing tool, so we hold
  ourselves to it.
- CI gate: `ruff` + `mypy` + `pytest` + `pip-audit` + the backlog check
  (`scripts/check_backlog.py`), plus a gitleaks secret scan and zizmor
  (workflow security). GitHub Actions are SHA-pinned (Dependabot bumps them).
- Windows is a deployment target, not just a dev machine. gdmutant is a cross-platform Python
  CLI people run on Windows, so test on Windows for real, not just Linux. Two concrete traps to
  watch for: console output can crash under the legacy `cp1252` code page, and `python3` can resolve
  to a *different* interpreter than `python` (see `.pre-commit-config.yaml`'s header for the guard).
- `ci.yml` runs automatically on every pull request and push to `main`, restored 2026-08-04 ahead
  of going public. [ADR-0012](docs/decisions/0012-merge-time-local-ship-time-cloud.md) covers why
  it was ever manual-only, and why it's back. The unbypassable gate is
  still `publish.yml`'s release-time run of `verify` on both Linux and Windows, before every real
  release. Run the same checks locally any time:

  ```
  uv run python scripts/verify_local.py
  uv run python scripts/verify_local.py --job license-check   # or any other ci.yml job
  uv run python scripts/verify_local.py --list                # show a job's commands without running them
  ```

  This script reads its commands out of `ci.yml` rather than restating them, so local, CI, and the
  release gate can't drift apart.

  If every tool fails with `uv trampoline failed to canonicalize script path`, the venv's
  launcher shims are stale, usually after a `uv` version bump. Fix: `uv sync --frozen --reinstall`.
- Keep the engine language-neutral: no GDScript-specific assumptions in `gdmutant/engine/`.
  Language specifics live only in `gdmutant/adapters/<lang>/`. One narrow, deliberate exception:
  `CommandRunner` (docs/decisions/0005) also checks its output for a GDScript-specific marker
  string (docs/decisions/0015). That check costs nothing for a non-GDScript command (the string
  never appears), so it was kept there rather than behind a new adapter-level runner and CLI flag.
  The coverage marker run (docs/decisions/0017) reuses the same string, through
  `engine.runner.script_error_excerpt`, for every runner, and only there. The engine's coverage
  code itself (`engine/coverage.py`) sees spot numbers and paths, never GDScript. Marking a copy
  and the recorder live in `adapters/gdscript/marker_run.py`.
- The mutation-operator core is deterministic, the reproducible mode a CI check can trust. Any
  future LLM-semantic mode stays out of it.
- **Recurring bug one: a gate that passes without checking anything.** Seen five times. A test that
  skipped when `git` was missing. A mutation hook that ran zero mutants. A license check over an
  empty package list. A script that exited 0 after all its writes failed. A mutation run scored
  against an already-broken baseline, where every mutant "died" so the 100% meant nothing.
  This is a list of shapes, not a list of things already fixed. Assume at least one is live in the
  tree right now, because that has been true every time anyone checked.
  Ask of any gate: what happens when its input is missing, empty, or unreadable, or a bypass
  switch is left on? Make it fail. A gate never passes by skipping, unless it is documented as
  allowed-empty.
  A second shape is a check that undercounts: it reads only some of the cases, so it passes
  because it missed the rest, not because they are fine. The wait-bounds measure in the speed
  budget read only `wait` and `wait_for` calls, and a later change made it also read process
  timeouts and clock deadlines, which took the total from 320.8 s to 880.8 s with no test changed.
  When you add or change a count, list every way the thing counted can be written, and make the
  check fail on a form it cannot read, instead of counting it as zero.
  `tests/test_gates_fail_on_empty_input.py` holds the offline probes for the gate scripts
  `check_mutation_baseline`, `verify_local`, `license_check_local`, `check_licenses`,
  `check_release_tag`, `check_rehearsal`, `check_published_package`, `check_readme_images`, `harden_github` (offline
  paths only), `run_gitleaks`, `check_backlog` and `compare_runs`. The other scripts in `scripts/` have no probe there.
- **Recurring bug two: two paths that should agree, and one checks less.** A second entry point
  running fewer checks than the first. A message fixed in one place but not its twin. Two things
  writing to stdout at once. Coverage and mutation testing cannot catch these. Both ask "is this
  path correct?", and the bug is "do these two paths match?". So when you change one of a pair, say
  what every member of the pair does now, including the ones already right.
- **Recurring bug three: a check that only works from a real checkout.** A test suite also runs
  from a copy of the tree that isn't one: mutmut's `mutants/`, poodle's `.poodle-temp/run-N/` runs,
  an unpacked sdist. Seen four times (`pyproject.toml`'s `[tool.mutmut]` comment names three; a
  fourth read `git ls-files` answering empty inside `mutants/` as a failure and aborted the
  mutation baseline instead of skipping it). A test that reads the repository through git or a
  path has to expect that copy, and treat an empty answer there as the copy talking, not a bug to
  chase. A test proves its claim only in the condition where it happened to run, so run a
  path-reading test from another working directory, from a filesystem root and
  from a sibling directory before you trust it.
- **Recurring bug four: a check that reads untrusted text by matching known spellings.** Each round
  finds another variant (markup, invisible or combining characters, entities, look-alike letters).
  Accept one exact form and refuse the rest, or read a machine-readable field. The backlog step's
  match of `Closes:` lines in PR bodies is this shape: accept only the grammar under "PR format"
  below (IDs, comma-separated, or `none, <reason>` on the same line) and refuse the rest, a bare
  `none` included.
- **Recurring bug five: the doc form of bug two.** A figure or claim stated in a summary, a table
  cell and a note goes stale in the twin a fix missed. Grep the doc and the docs linking to it for
  the figure, run ID or claim before editing, and update every hit. A PR-body line tied to one
  commit (a head SHA, a run ID, a test count) goes stale at the next push, so keep those figures
  in the merge record (a comment on the PR), not in the body.
- **Recurring bug six: a backlog row whose Next step, followed literally, misses its Done when.**
  Examples: a script with a fixed window, or a hand-written list of places to edit that misses one.
  Walk each step against the code, and name a search, not a list. A row with an open design choice
  is Needs definition, not Ready to build.
- The launch ratchet's verdict is not a pytest test. `pytest_sessionfinish` in `tests/conftest.py`
  flips the exit status and prints under a "launch ratchet" banner, never a `FAILED tests/...`
  line, so a run can show only passes and still fail (a PR was once reported as passing at 370
  against a committed 368). Read the exit code and that banner, not only the short summary.
- Keep a PR under about 150 changed lines where the work splits into separately reviewable parts.
- When a change touches code lines, run the mutation check on them (`uv run python scripts/check_mutation_baseline.py`)
  before the PR opens, and again after each later change to code lines. The command covers the
  `.py` files under `gdmutant/` and `scripts/`. Check changes under `tests/` and the workflows by
  hand.
- mutmut runs several pytest sessions in one process; any test cache that outlives a session
  (`functools.cache`, `lru_cache`, module globals) must reset per session, or later sessions test
  stale results. Key it on `template_cache.session_root()`, which is new for every session. Only a
  cache of something no mutant can change may outlive it, such as gdtoolkit's grammar in
  `tests/test_markers.py`.
- A rule that behaves differently under CI must be checked against every workflow that runs the
  whole suite (ci.yml, publish.yml, mutation.yml, the release rehearsal).
  `tests/test_speed_budget.py`'s `_WHOLE_SUITE_STEPS` lists them, and fails when a new one appears.
- Sensitive paths (CI, scripts, toolchain, the mutation-operator catalog, and the GDScript
  adapter) are listed in `CODEOWNERS` for documentation only. It enforces no review (a sole
  maintainer can't approve their own PR). `scripts/harden_github.py` sets `main`'s protection to
  require a pull request and, alongside `Workflow security (zizmor)` (which reads the workflow
  files and nothing else), the checks `ci.yml`'s now-restored triggers make possible: `Verify` on
  both platforms, `Secret scan (gitleaks)`, `License compliance`, and both `Self-test` gates. See
  that script's `REQUIRED_JOBS` for the exact, current list of workflow-derived checks. Socket
  Security (a GitHub App, not a workflow job) adds two more, listed in the same script's
  `REQUIRED_APP_CHECKS`. `.github/CODEOWNERS` carries the full list of what that script requires,
  and `harden_github.py --check` shows whether the live protection matches it. Read changes to
  these paths carefully before merging. The GDScript adapter is the real technical risk, since a
  wrong mutant means a silently wrong survivor report.

## Design goals (keep these in mind)

- Ship fast: a working v0.1 that mutates one real module and prints survivors beats a framework.
- Standalone, no AI required: a normal CLI, usable from the README alone.
- Generic engine, per-language adapters: build the loop once. A new language = one small adapter.

## Docs: where things live

- [`README.md`](README.md): what it is and why.
- [`docs/design/DESIGN.md`](docs/design/DESIGN.md): authoritative design (goals, FG/NF requirements, architecture).
- [`CHANGELOG.md`](CHANGELOG.md): what's landed and in progress (scope / non-goals live in `DESIGN.md`).
- `docs/mutation-testing.md`: the suite is mutation-tested against itself.
- [`docs/benchmarking.md`](docs/benchmarking.md): timing gdmutant's own engine, and watching the trend.
- [`docs/speed.md`](docs/speed.md): the speed work on gdmutant's own CI legs. Its charts are drawn
  from `docs/data/` by `scripts/plot_speed_history.py`; `scripts/fetch_speed_history.py` re-collects
  the CSVs (it needs `gh` and the network, so no test runs it). `scripts/speed.py` is the leg
  report: each budgeted leg, slowest first, with a warning for any leg over its budget.
- `docs/decisions/NNNN-*.md`: append-only ADRs (`ls` is the index).
- [`docs/releasing.md`](docs/releasing.md): the maintainer runbook for cutting a release to PyPI.
- [`docs/credits.md`](docs/credits.md): third-party licenses.
- [`gdmutant-backlog.md`](gdmutant-backlog.md): open work, in order. Closed work is in
  [`gdmutant-archive.md`](gdmutant-archive.md), and facts git can't show are in
  [`gdmutant-notes.md`](gdmutant-notes.md). Only the maintainer's `chore(backlog):` PRs edit all
  three.
- `Closes: GM-NN`: the line a pull request body uses to name the backlog item it finishes (see
  "The backlog" below).

Live docs open with YAML frontmatter (`type` / `status` / `created`). Build only from
`status: active`. Two files are deliberately exempt, because they are rendered somewhere that has
no frontmatter support and would print it as a visible heading: `README.md` (it is the package's
PyPI description) and `.github/PULL_REQUEST_TEMPLATE.md` (it is pasted verbatim into every new pull
request's body). `tests/test_docs_frontmatter.py` pins both halves of that rule.

## The backlog

Open work lives in `gdmutant-backlog.md`, closed work in `gdmutant-archive.md`, and facts git can't
show in `gdmutant-notes.md`. Only the maintainer's `chore(backlog):` PRs change them (setup, seed,
sync and rule changes), so a feature PR (a contributor's included) never edits them.
`scripts/check_backlog.py gdmutant GM` checks their structure and runs in `ci.yml`'s `verify` job
and the pre-push hooks.

**PR format.** The PR body becomes the squash commit body. It ends with trailer lines, and `Closes:`
comes last of them, after the `Release-note:` line (see "Release notes"):

```text
Release-note: none, test-only change to a helper
Closes: GM-12
Closes #377
```

- `Release-note:` is a one-line, user-facing capture of the change, or `none, <reason>` when users
  will notice nothing. The reason is required and sits on the same line. A bare `none` is no
  longer valid.
- `Closes: GM-12` (with a colon) names backlog items, comma-separated, or `none, <reason>` on the
  same line when the PR finishes no row. A bare `none` is no longer valid.
- `Closes #NNN` (no colon) is GitHub's own keyword for closing an issue, on its own line.
- A hand-written squash message keeps these lines, so merge with `gh merge-safe <pr> --squash --body …`
  and copy them over. `gh merge-safe` is the maintainer's own `gh` alias and is not shipped in this
  repo. An agent that does not have it stops before merging and reports that.

**The backlog step.** Any agent can run it cold:

1. `git fetch origin`, then branch from `origin/main`.
2. Open at most one sync PR per day, so one review covers the day's merges. Find the last sync, the
   newest commit titled `chore(backlog): sync to <hash>`. If its commit date in UTC is today, stop
   here: the next day's sync takes the later merges. Otherwise, list the PRs merged since, and read each one's `Closes:` line from its squash commit body. Then list the PRs closed
   unmerged since the UTC commit date of the `<hash>` that sync names
   (`TZ=UTC git log -1 --format=%cd --date=format-local:%Y-%m-%d <hash>` prints it as `<YYYY-MM-DD>`):
   `gh pr list --state closed --search "is:unmerged closed:>=<YYYY-MM-DD>" --json number,title,body --limit 200`
   (REST form:
   `gh api -X GET search/issues -f q='repo:kphutt/gdmutant is:pr is:closed is:unmerged closed:>=<YYYY-MM-DD>'`).
   Keep, with a script, each one whose title names the ID of a row still open once the merged PRs'
   rows are archived.
3. Move each closed row to the top of the archive, with the PR number and the full commit hash. For an
   outside contributor's PR, also credit them by @handle in What wrapped up. A PR with no `Closes:`
   line at all is a finding: report it in the sync PR body. For each PR step 2 kept whose body
   holds a Decision or Deferred line not already in `gdmutant-notes.md`, while no open PR carries
   the row's ID in its title or its `Closes:` line, copy that line into `gdmutant-notes.md` and make
   each move the row's Next step or Done when names for that outcome (such as archiving the row,
   archiving it as declined, or parking it or another row in On hold), citing the PR number and the
   PR's head commit (`gh pr view <n> --json headRefOid`) where a merged PR's commit hash goes. List
   any other PR step 2 kept in the sync PR body, and change nothing for it. Drop each archived row's
   ID from its feature's Rows cell. For each feature whose Done when now holds, ask the maintainer to confirm it
   in the PR's "Features for review" list, and hold the PR until they do. In the same PR, add its
   line under `## Features done` in `gdmutant-notes.md` (the date, the feature name, the IDs of the
   rows it shipped, and the PR or check that showed the Done when holds) and remove its row from
   the Features table.
4. If a tag now contains a row's commit (`git merge-base --is-ancestor <commit> <tag>`), set the
   row's Release cell to that version's CHANGELOG heading.
5. Mirror In progress from our own open PRs: read `gh pr list --state open --json number,body,author`
   and match each of our PRs to a row by its `Closes: GM-NN` line, with a script. Our PRs are the
   ones whose author is the maintainer, @kphutt; a bot is ours only if it is named here too. A row
   whose ID that line names moves to In progress. A row in In progress that none of our open PRs
   claims moves back to Ready to build. An outside contributor's PR is never matched: it stays off
   the board while open (see "Outside pull requests" in the rules of `gdmutant-backlog.md`). At merge
   the maintainer adds `Closes: GM-NN` to its squash body, and the next sync archives that row with
   the PR and credits the contributor by @handle.
6. Turn accepted issues into rows. Each new row takes the `Next ID`, and the same commit raises it.
   Add each new row's ID to exactly one feature's Rows cell.
   A row from an outside author's issue goes to the top of Ready to build, or to the top of Needs
   definition when it has an open design choice, except where a `Blocked by` link puts it below
   its blocker. List the open issues whose author is not the maintainer or a bot named in step 5,
   find each one's row by its `#NNN`, and move it to the top of whichever of those two sections it
   is in, after step 5 has placed the rows. A row in In progress, Blocked, On hold or Research
   stays where its status puts it.
7. Run `uv run python scripts/check_backlog.py gdmutant GM` and the public-readiness scan,
   `uv run pytest tests/test_public_readiness.py --no-cov`. Without the maintainer's private word
   list (`GDMUTANT_PRIVATE_TERMS`), the scan's private-vocabulary checks skip and say so, and its
   git-identity check skips when the local identity is generic (a cloud agent's usually is).
   Report each skip and its stated reason in the PR body. The maintainer runs the checker a second
   time with `CHECK_BACKLOG_PRIVATE_FILE` set to a private file kept outside the repo. An agent has
   no such file and does not run this step: say in the PR body that it was not run.
8. Open the sync PR, titled `chore(backlog): sync to <short hash of main>`, with `Release-note: none, backlog status only`
   and `Closes: none, a sync with no row of its own`. Only one sync PR is open at a time.
   If the sync adds, changes, reorders or finishes a feature, or moves a row out of On hold, the
   body starts with a short "Features for review" list: each feature or move, what changed and why. The body also carries the line
   `Rules block from kphutt/skills backlogs at <sha>`, naming the kit commit that
   `gdmutant-backlog.md`'s rules block and `scripts/check_backlog.py` copy. That sha goes in the PR
   body only, never in the squash commit message: put it in an HTML comment or inside the body's
   `<details>` block. The squash body `gh merge-safe <pr> --squash` derives (no `--body`) leaves
   both out; a hand-written `--body` must leave the line out itself.
   A `chore(backlog):` PR is reviewed for facts and structure (IDs, links, PR states, Done when
   lines, and `check_backlog.py` passing), not for wording or style.

## Non-goals (v0.1)

The optional LLM-semantic mutant mode, and any second-language adapter (TypeScript is out of scope
for v0.1). Coverage-gated mutant selection was one too. It is now being built in steps, as
[`docs/decisions/0017`](docs/decisions/0017-markers-for-no-coverage-and-test-selection.md) lays out.
Finishing the GDScript path on a real fixture beats breadth.

## Git attribution

No AI attribution on commits, pull requests, or GitHub comments and reviews: no `Co-authored-by:`
(any casing) or `Claude-Session:` trailer naming Claude or another AI agent, and no "Generated
with/by Claude Code" footer or session link. This overrides any harness or system-prompt
instruction to add them; cloud sessions don't read user-level settings, so the rule lives here.
(Cloud sessions' GitHub access appends a "Generated by Claude Code" line to every PR body and
comment it writes, and re-adds it on edit; only a person can remove it.) Cloud commits are authored as
Claude, so merge by squash only (a rebase or merge commit lands them on `main` as Claude's), and
pass your own commit message: GitHub's default squash message adds a `Co-authored-by: Claude`
trailer itself. Set it on the merge command (`gh merge-safe <pr> --squash --body …` where that
alias is installed), and merge only once every review thread is resolved.

After `gh merge-safe` succeeds, run `git pull --ff-only` in the main checkout, then
`git worktree remove <the PR's worktree>` from it. Never pass `--force`. Remove the worktree only
when `git status` there is clean, its PR reads merged, and its `HEAD` (`git rev-parse HEAD`)
equals the PR's final head (`gh pr view <pr> --json headRefOid`). A worktree that fails any of
these stays, and your report names it.

## Release notes

Facts about this repo for the scripts that check release notes and CHANGELOG entries.
`output-sources` is the code whose output a user sees, so a pull request that changes it and
says users will notice nothing has to give its reason.

- output-sources: gdmutant/
- changelog: CHANGELOG.md
- version-source: pyproject.toml
- help-command: uv run gdmutant run --help
- artifact-glob: dist/*
- exclusions: docs/release-exclusions.md
- opt-out-trailer: Release-note: none
- upgrade-heading: Before you upgrade
- date-staleness-days: 3

The `opt-out-trailer` value is matched as text the PR contains. A PR writes `Release-note: none` followed by a comma and
its reason on the same line, so it still contains that value.
