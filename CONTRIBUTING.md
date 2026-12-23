---
type: how-to
status: active
created: 2026-07-10
---

# Contributing to gdmutant

gdmutant's engine, GDScript adapter, runners, reporter, and CLI are built and tested. The most
useful contributions are issues: bug reports, GDScript patterns that should be mutated, and
real-world use cases. Pull requests are welcome too, especially small, well-scoped fixes. The
workflow below covers the whole process.

Taking part here (issues, pull requests, discussion) means agreeing to the
[Code of Conduct](CODE_OF_CONDUCT.md).

Before writing any code, read [`AGENTS.md`'s "Non-goals (v0.1)"](AGENTS.md#non-goals-v01) for what
is out of scope right now. For anything nontrivial that isn't already covered there, open an issue
first to talk it through, before sinking real time into a PR that might not fit.

## Development setup

gdmutant is a [uv](https://docs.astral.sh/uv/) project. Follow [`AGENTS.md`](AGENTS.md) under
"Setup" to install uv and sync the pinned toolchain (`uv sync --frozen`), then run commands with
`uv run` (e.g. `uv run pytest`).

### Install the local checks: fast, optional feedback

`ci.yml` runs automatically on every pull request and push to `main`: lint, types, tests, audit,
license, and a secret scan, all in the cloud, whether or not you set anything up locally. That's
the real gate. The git hooks in `.pre-commit-config.yaml` exist to catch the same problems earlier,
on your own machine, before you even push, not because the cloud check is otherwise missing.
Installing them is optional but saves a round trip to the cloud run. Install them:

```sh
uv run pre-commit install --hook-type pre-commit --hook-type pre-push
```

Once installed, a secret scan runs on every commit, and lint, format, GDScript lint, types, audit
and the license check run before every push. That takes a few seconds.

The test suite is deliberately not in that set. It is the only slow leg, and a push hook that takes
minutes gets bypassed with `--no-verify`, which silently skips every other hook too, secret scan
included. Run it yourself before you open a pull request, with the command in the next section.

Install `gitleaks` too. Every other hook runs out of the synced virtualenv, but `gitleaks` is a
standalone binary that `uv sync` does not provide, and `scripts/run_gitleaks.py` prints a skip
message and exits 0 when it is not on `PATH`. Left uninstalled, the hook is green and scanning
nothing. Get it from [the gitleaks install
instructions](https://github.com/gitleaks/gitleaks#installing), then confirm with `uv run pre-commit
run gitleaks`.

The one check nothing, local or cloud, skips is the release-time gate (`publish.yml`), which
re-runs everything live before a real release, not on every merge. See
[ADR-0012](docs/decisions/0012-merge-time-local-ship-time-cloud.md) for why merge-time and
release-time are held to different rigor.

## Before you open a PR

Run this whether or not you installed the hooks. It is the only local command that runs the whole
Verify job, the test suite included:

```sh
uv run python scripts/verify_local.py
```

That script reads its commands out of `ci.yml` rather than restating them, so it cannot drift from
CI or the release-time gate. [`AGENTS.md`'s "Build · test"](AGENTS.md#build--test) spells out the
individual commands, a faster loop for while you write, and the live self-test that needs a real
Godot.

Run the mutation check on any change to code lines, before you open the PR and again after each
later change to code lines. It covers the `.py` files under `gdmutant/` and `scripts/`. Check
changes under `tests/` and the workflows by hand:

```sh
uv run python scripts/check_mutation_baseline.py
```

It is not part of `verify_local.py`. It is the same standard
[`docs/mutation-testing.md`](docs/mutation-testing.md) holds this project's own suite to: green
tests prove they don't fail, a mutation pass shows whether a bug on that line would be caught.

## Pull request guidelines

- One focused change per PR, with a clear description of what and why.
- Lint, types, tests, audit, and secret scan all pass. `ci.yml` checks all of this in the cloud on
  every PR regardless, so it's covered either way. The pre-commit and pre-push hooks just surface
  the same failures locally, sooner (see "Install the local checks" above).
- New behavior comes with tests. This is a testing tool, and we hold ourselves to it.
- Larger design changes are recorded as an ADR in `docs/decisions/` (append-only, see the
  existing records for the format) and, where relevant, reflected in `docs/design/`.
- Commits and PRs carry no AI co-author trailer.
- Add any new third-party dependency to `docs/credits.md` with its license.
- Note any change users will notice in `CHANGELOG.md`, under `[Unreleased]`.
- The maintainer keeps [`gdmutant-backlog.md`](gdmutant-backlog.md),
  [`gdmutant-archive.md`](gdmutant-archive.md) and [`gdmutant-notes.md`](gdmutant-notes.md), so
  a PR never edits them. Name the issue your PR fixes with `Closes #NNN`.

## License

By contributing, you agree that your contributions are licensed under the project's
[MIT License](LICENSE).
