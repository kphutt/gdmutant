---
type: how-to
status: active
created: 2026-07-23
---

# Releasing gdmutant

How gdmutant's distributions reach PyPI. Publishing uses Trusted Publishing (OIDC), so no API
token is stored in the repo. Design and rationale:
[`docs/decisions/0010-pypi-trusted-publishing.md`](decisions/0010-pypi-trusted-publishing.md).

Two workflows split the work, with a human standing between them:

- [`.github/workflows/release.yml`](../.github/workflows/release.yml) triggers on a pushed version
  tag (`v*.*.*`). It checks the tag against the version in `pyproject.toml` and the tagged commit
  against `main`, then creates a draft GitHub Release with auto-generated notes. It never creates
  or moves a tag (`gh release create --verify-tag` fails if the tag is missing), and it uploads
  nothing.
- [`.github/workflows/publish.yml`](../.github/workflows/publish.yml) triggers on a published
  Release. It builds the sdist + wheel with `uv build`, validates them with `twine check`, runs the
  full release gate, and uploads via `pypa/gh-action-pypi-publish` using a short-lived OIDC
  credential.

A draft Release does not fire `release: published`, so pushing a tag stages a release and stops
there. The upload waits for a maintainer to open the draft on GitHub and press Publish, the
deliberate, auditable human act ADR-0010 gates a real upload on.

## Prerequisite: the one-time manual seed (maintainer)
Every publish (dry-run or real) depends on a trusted publisher registered on each index. Registering
one is a web-login step only the account owner can do. Values (full table in the ADR):

- https://pypi.org and https://test.pypi.org -> Account settings -> Publishing -> add a
  GitHub publisher: Owner `kphutt`, Repository `gdmutant`, Workflow `publish.yml`, Environment `pypi`
  (on PyPI) / `testpypi` (on TestPyPI), PyPI Project Name `gdmutant`.
- Create the GitHub Environments `pypi` and `testpypi` under repo Settings -> Environments.
- Give each environment a deployment branch policy. This is the half of the publish posture that
  lives in repository configuration rather than in `publish.yml`, so nothing in the workflow file
  can show you whether it is set. Without one, an environment accepts a deployment from *any* ref,
  which means any ref can reach a public index under this project's trusted-publishing identity.
  `pypi` allows only version tags. `testpypi` also allows `main`, because a rehearsal builds an
  untagged commit on purpose:

  ```sh
  # Read what is set today. `null` means no policy: every ref is allowed.
  gh api repos/kphutt/gdmutant/environments/testpypi --jq .deployment_branch_policy
  gh api repos/kphutt/gdmutant/environments/testpypi/deployment-branch-policies --jq '.branch_policies[].name'

  # Set it. The first call turns on custom policies; the next two say what they are. The nested
  # body goes in on stdin, because `-f key=value` cannot express a nested object.
  echo '{"deployment_branch_policy":{"protected_branches":false,"custom_branch_policies":true}}' \
    | gh api -X PUT repos/kphutt/gdmutant/environments/testpypi --input -
  gh api -X POST repos/kphutt/gdmutant/environments/testpypi/deployment-branch-policies \
    -f name=main -f type=branch
  gh api -X POST repos/kphutt/gdmutant/environments/testpypi/deployment-branch-policies \
    -f 'name=v*' -f type=tag
  ```

  *Pass:* the first read prints an object rather than `null`, and the second prints `main` and `v*`.
  The same two reads against `pypi` print an object and `v*`. A `POST` for a policy that already
  exists is rejected, so the reads are how you check this, not a re-run of the writes.

A publish that fails at the publish step with an OIDC-trust error means this registration is
missing or does not match the workflow, environment and repository it names.

### The publisher moves after an index's first upload
An index that has never received a `gdmutant` upload has no project to hang a publisher on, so the
registration above is a pending publisher, held against the *account*. The first successful
upload creates the project and [converts the pending publisher into a normal
one](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/), which then lives
under the *project's* Settings -> Publishing and is gone from the account-level pending list.

That relocation is the trap. After a release the account page that used to list the publisher is
empty, and adding a pending publisher there again does nothing, because the project exists now.
Look at the *project's* publishing settings instead, and confirm the entry is there. If it isn't,
add it there with the same five values. Otherwise the *next* release fails at the OIDC step with a
trust error whose real cause, an earlier upload that succeeded, appears nowhere in the log.

## Dry-run -> TestPyPI (`workflow_dispatch`)
Rehearse the full OIDC + upload path against the throwaway index without cutting a release:

- GitHub -> Actions -> Publish -> Run workflow, on `main` or on a version tag.
- Or from the CLI: `gh workflow run publish.yml`.

This runs `build` and `secret-scan`, then `publish-testpypi` (uploading to
`https://test.pypi.org/legacy/`). Verify the result at https://test.pypi.org/p/gdmutant.

TestPyPI is a public index and the upload happens under this project's own trusted-publishing
identity, so this path is guarded, not open. Two things constrain it, and they answer different
questions. The secret scan is in `publish-testpypi`'s `needs:`, exactly like every guard on the
real release, so a leaked credential anywhere in the history reachable from the commit being
rehearsed stops the upload. The `testpypi` environment's deployment branch policy is what decides
which refs may reach the environment at all: dispatch from some other branch and the run stops at
the environment gate with a deployment-rejected error, which is the policy working rather than a
broken workflow. Set it (or read it back) with the commands under
[the one-time seed](#prerequisite-the-one-time-manual-seed-maintainer).

The tag-shaped guards do not run here and cannot: `provenance`'s two checks and `readme-images`
need a tag, and a rehearsal builds an untagged commit on purpose. Nor does `verify` re-run, since
the dry-run exists to rehearse the upload path rather than to repeat what `ci.yml` already ran on
the pull request. A green TestPyPI run is a rehearsal of the OIDC + upload mechanics, and it is not
a release gate.

## Real release -> PyPI (push a tag, then press Publish)

Every merge to `main` rehearses the steps below on a throwaway copy
([`.github/workflows/rehearse-release.yml`](../.github/workflows/rehearse-release.yml), running
[`scripts/rehearse_release.py`](../scripts/rehearse_release.py)). It makes the step 1 and 2 edits,
runs the suite on the version-bump commit, tags it locally, and then on the tagged commit runs what
`publish.yml` gates the upload on: the tag guard, the whole of `ci.yml`'s `verify` job through
`scripts/verify_local.py`, the build, `twine check` and the image check, with `ci.yml`'s
`license-check` job last. Its `origin` is a bare repo in a temp
directory, so nothing it does can reach GitHub or an index. A red rehearsal means this runbook would
fail today, found weeks before the release that would have hit it. A changelog with no
`## [Unreleased]` section is normal between releases, and the rehearsal handles it by dating a new
section above the last release in its throwaway copy.

A release needs a green rehearsal on the exact commit it ships. Start step 1 only when the latest
run on `main` is green (`gh run list --workflow rehearse-release.yml --branch main -L 1`). Steps 5
and 7 enforce it: `scripts/check_rehearsal.py` refuses a commit with no successful run, and waits
up to 20 minutes for one still going. A later merge cancels a run still going. If that happened
to the tagged commit's run, the refusal names it: re-run it with `gh run rerun <run-id>`, which
keeps its commit, then re-run the failed job. With no run at all, rehearse the tag with
`gh workflow run rehearse-release.yml --ref vX.Y.Z`. Either way the rehearsal sees a commit that
carries its own version's tag and rehearses it as that release. You can also run it by hand:

```sh
uv run python scripts/rehearse_release.py            # what CI runs
uv run python scripts/rehearse_release.py --quick    # release-shaped tests only, under a minute
```

Four parts of the gate it cannot reach, so a green rehearsal does not clear them: the ancestry
guard's authenticated fetch, `verify` on Windows and the two Godot self-tests, `secret-scan`'s
full-history `gitleaks` pass, and the OIDC upload with the `verify-published` install that follows
it. `ci.yml` does run the Windows and Godot legs on every pull request, just never on a tagged
commit.

Two states worth knowing before you read a report:

- **It refuses to start rather than guess.** No `v*` tag in the checkout (a tagless fetch) means it
  cannot tell which version a release would cut, and guessing would rehearse a version that already
  shipped -- every edit a no-op, and a green run that walked nothing. It prints `NOTRUN` and exits
  2. Same for a tree that is not a git checkout at all.
- **Once a release PR has merged, steps 1 and 2 have nothing left to do.** That holds before the
  tag is pushed and on the tagged commit itself. The rehearsal says so (`nothing left to edit: a
  release of vX.Y.Z is already in progress`) and carries on walking the rest of the path. It does
  not read that as a failure. If the packaged version is tagged on an earlier commit, though, those
  edits had real work to do, and a tree they left unchanged is a failure: one of them no longer
  edits the file it names.

The release PR merges only once the maintainer has said yes to publishing that version. Steps 4 to
7, from the tag push to the upload, follow in the same sitting. Until the upload, the README and the
guide on `main` pin a version PyPI does not have, and the action fails for anyone who copies that
pin.

If a step fails before the upload and you cannot fix it in that sitting, revert the release PR. That
puts the old pins back. If the tag was already pushed, its version number is spent, so the next
release takes the version after it. If the spent version is the next patch, the rehearsal on `main`
fails with `tag 'vX.Y.Z' already exists` until that release PR merges. That one failure does not
block starting step 1, but it hides the steps after it, so wait for a green rehearsal on the merged
release commit before you push its tag.

1. Set the version in `pyproject.toml`. The tag must match it exactly.
   `scripts/check_release_tag.py` fails the release if it doesn't.

   Two things move with that number, in the same commit. Miss either and the release PR goes
   red, or ships a wrong page to PyPI.

   *`uv.lock` records gdmutant's own version too.* Run `uv lock` after editing `pyproject.toml` and
   commit the result. Every CI job that installs dependencies uses `uv sync --frozen`, which refuses
   a lockfile that disagrees with the manifest, so a bump without a re-lock fails before a single
   test runs. A local `uv run` quietly re-locks for you, which is why this is easy to miss until CI
   says no. After `uv lock`, the `uv.lock` diff should be only gdmutant's own version line. With
   uv 0.11.30, `uv lock` also rewrote `revision = 5` near the top to `revision = 3`. If that line
   changes, put it back as it was, then check with `uv lock --check`.

   *Point every action pin at the new tag.* Run `uv run python scripts/bump_action_pins.py` after
   editing `pyproject.toml`, and commit what it changed. The pins are the
   `kphutt/gdmutant@vX.Y.Z` lines in the files its `PIN_FILES` lists (`README.md`, `action.yml`,
   `docs/gdmutant-guide.md` and `.github/workflows/action-published.yml`). It rewrites each one to the version `pyproject.toml` now
   declares, and needs no network. It writes nothing and says why when a listed file has no pin, a
   pin is not an exact release tag (a commit ID, a branch, a major-only tag such as `@v1`), or a
   pin names a later version. The release commit can name the tag before the tag exists, because
   the name is known in advance. It still never names anything a tag has to exist for first,
   such as the tagged commit's SHA: a commit cannot hold its own hash. So the docs pin the tag,
   never the commit, and the PyPI page for each release shows that release's own `uses:` line.

   `tests/test_action_pin.py` holds the pins to that rule on every commit: each pin must read
   `@v` plus the packaged version, exactly. A commit ID, a branch, a floating tag or any other
   version fails it, so a release PR that bumps the version without the pins goes red. A doc that
   gains a pin must be added to `PIN_FILES`: the same test scans every tracked file and fails
   until it is, so no pin can be left out of the bump.
2. Date the changelog. Change `CHANGELOG.md`'s bare `## [Unreleased]` heading (Keep a Changelog's
   own convention: no version number yet, since nothing under it has shipped) to
   `## [X.Y.Z] - YYYY-MM-DD`, using the date you expect to publish: one rename adds both the
   version number and the date together. `scripts/check_release_tag.py` now refuses a release whose
   changelog is still `## [Unreleased]`, names a different version, or carries no date, and both
   `release.yml` and `publish.yml` run it. It still has to happen before the tag: the tag ships the
   commit it points at, so tagging first publishes a changelog that calls the shipped version
   unreleased. Before you rename it, check that every entry for an outside contributor's pull
   request names them by GitHub handle, after the issue or PR number the entry already cites:
   "(#NNN, thanks @handle)".
3. Once the maintainer has said yes to publishing this version, merge both to `main` through the
   usual PR. A tag whose commit is not an ancestor of `main` is refused.
4. Push the tag: `git tag vX.Y.Z <commit>` then `git push origin vX.Y.Z`. Get it right the first
   time. The repo's tag ruleset blocks deleting and re-pointing tags for anyone acting normally
   (`current_user_can_bypass: never`, confirmed via the API), so a tag naming the wrong version or
   commit cannot be fixed in place through the ordinary push/delete path. The default recovery is
   to burn the version number and cut a new one. A repo admin *can* still disable the ruleset
   itself (a separate, deliberate config change, not a bypass of the active rule), delete the tag,
   and re-enable it. Treat that as a rare, considered override, only for a tag nothing external
   has ever referenced (nothing published, no clone or consumer could have pinned to it), never as
   a routine fix. The ruleset is why the docs can pin a tag rather than a commit. Releases from
   0.1.8 on are also immutable: once published, [the tag and the assets are locked, and the title
   and notes stay
   editable](https://docs.github.com/en/code-security/supply-chain-security/understanding-your-software-supply-chain/immutable-releases).
   That is a repo setting, which `scripts/harden_github.py` turns on and checks, failing when it does not
   read back as enabled.
   Before pushing the tag, do three things right after the merge, and stop if any of them fails:

   - Run `uv run python scripts/harden_github.py kphutt/gdmutant --check`.
   - *Compare with the last release on a real project.* Run
     `gh workflow run real-project.yml --ref main` while `main` is the commit you will tag, and
     `gh workflow run real-project.yml --ref <last tag>` if that tag has no run yet. For
     0.1.12 each took under 20 minutes. *Pass:* the two job summaries give the same number of
     mutants and of each result, or you can explain every difference: a changelog entry does, or a
     mutant moved between killed and timed out. This finds a change in results that the test suite
     does not pin. Equal totals can hide two mutants that swapped results, so download each report
     with `gh run download <run> --name real-project-report --dir <dir>`, then run
     `uv run python scripts/compare_runs.py <old>/report.json <new>/report.json`. It exits 1 and
     names each mutant that changed result or is in only one report. The job on `main` also fails
     when the run takes more than 1.7 s per mutant that ran. Run it once more, and if it fails
     again, find what made gdmutant slower before you tag.
   - *Try the changelog on the built wheel.* Run `uv build`, install the wheel from `dist/` into a
     fresh virtualenv outside the checkout, and do what each entry under this version's
     `CHANGELOG.md` heading describes.
     *Pass:* the output is what the entry says, and every sentence printed on the way is true. For
     0.1.12 this found a survivor's explanation that was wrong, which no test had caught.
5. *Automatic.* `release.yml` runs its three guards (the tag matches the packaged version, the
   tagged commit is on `main`, and the release rehearsal passed on it) and then stages a draft
   Release with generated notes. A guard
   that fails leaves no Release at all, so nothing has shipped.
6. Review the draft on GitHub and press Publish, in the same sitting as the merge. The generated
   notes are a raw commit list. Edit them into something worth reading, with this version's
   `CHANGELOG.md` entry as the source.
   Keep the generated `New Contributors` section, which names anyone whose first merged pull
   request is in this release. Publishing is what fires `publish.yml`, and only then does anything
   reach PyPI.
7. *Automatic.* `publish.yml` runs the release gate. Remember the structure rather than a list of
   job names: every job in `publish-pypi`'s `needs:` is a guard, each one is a hard dependency with
   no `if: always()` to soften it, and GitHub skips a job whose `needs:` failed or was itself
   skipped, so a red guard stops the upload before the OIDC token is minted and no guard can be
   waved through ([ADR-0012](decisions/0012-merge-time-local-ship-time-cloud.md)). The workflow's
   header comment names each guard and says what it is for, and
   `gh run list --workflow publish.yml` finds the run, and `gh run view <run-id>` shows the live
   set with the result of each. Real Godot runs in there, so this is a slow run, not a quick one. A
   guard that fails stops the upload while leaving the Release published. Fix the cause and re-run
   the failed jobs from the Actions tab (a re-run replays the same `release: published` event), or
   cut a new version if the fix needs a code change.
8. *Automatic, and after the upload.* `verify-published` installs the released version from the
   index and runs it. It sits outside the gate on purpose, so a red result there reports on a
   version that is already public rather than stopping a release. Details are under
   [Recurring](#recurring-every-release), item 1.
9. Verify what shipped. The project page is at https://pypi.org/p/gdmutant, and the checklist
   below covers what a green upload does not prove.

## After the release
Almost everything that can be wrong with a release is invisible from the inside. The maintainer's
browser is signed in, their machine already has the source, and their clone already has the tag, so
the page 404s for a stranger, the install pulls files nobody else receives, and the `uses:` line
resolves to a ref only this account can see. A green publish run proves more than a successful
upload. It proves the package installs from the index and runs there, and that every image in the
long description resolves. What it cannot prove is what a stranger sees: a signed-out project page,
a published action ref resolving from somebody else's repository, and the links and badges on the
repository front page.

Each item below is one action and the result that counts as a pass. Recurring items belong to
every release. One-time items are setup: do them once, confirm them once, and never re-check them
at release time. Where a job in `publish.yml` already answers an item, the item says so and the
manual version becomes the way to reproduce a failure by hand.

Publishing a release starts three workflows: `publish.yml`, `action-published.yml` and
`quickstart.yml`, which follows the README's own steps.
`gh run list --event release --branch vX.Y.Z` lists that release's runs. *Pass:* it lists all
three, and all three are green.

### Recurring: every release

1. Install from the index on a machine that has never held the source.

   ```sh
   pip install gdmutant         # in a fresh virtualenv
   gdmutant --version
   ```

   *Pass:* the printed version is the one just tagged, and running `gdmutant example` followed by
   `gdmutant run gdmutant-hello-world.gd --dry-run` in an empty folder lists mutants. That proves
   the entry point, the declared dependencies, the packaged example file, and the parser all
   arrived.

   An editable install, a `pip install dist/*.whl`, or any command run from a checkout proves none
   of it, because each reads files a stranger never receives. The install has to resolve by name,
   from the index. Index propagation takes a few minutes, so a `404` straight after the upload means
   wait, not fail. *Automated:* `publish.yml`'s `verify-published` job does this for every release.
   It installs the released version from the index into a throwaway virtualenv outside the
   workspace, retries while the index propagates, asserts the version, asserts that `gdmutant`
   imported from that virtualenv rather than from a checkout on the path, and mutates a scratch file
   with `--dry-run`. Run the commands above by hand when that job goes red and you want to watch the
   failure yourself. It is not a gate and no ordering can make it one: it has to run after the
   upload, because the only way to ask what the index serves is to publish first, and by then the
   version number is spent. Its own comment in `publish.yml` says exactly that, so nobody reads the
   green check as permission.

2. Open the project page signed out. https://pypi.org/p/gdmutant in a private window.

   *Pass:* the banner image renders rather than showing a broken-image icon, the description is
   formatted Markdown rather than raw text, the version shown is the new one, and every entry in the
   sidebar's project links (Homepage, Repository, Issues, Changelog) opens.

   PyPI renders the description with its own renderer and fetches images through its own proxy, so a
   banner that is fine on the repo front page can still fail here. A release's description is
   frozen at upload, so the only fix for a broken one is another version number. `twine check`, in
   the build job, proves the description *renders*. It never fetches an image. *Automated:*
   `publish.yml`'s `readme-images` job pulls the image URLs out of the built distribution's
   long-description metadata, not out of `README.md`, which deliberately differs because the build
   rewrites the banner into a tag-pinned absolute URL. A non-200 fails the job, and the job is in
   `publish-pypi`'s `needs:`, so this half really is a gate. The rest of the pass line above, the
   formatting and the version and the sidebar links, is still a look.

3. Run the action from a consumer's seat. In a *separate* repository, add a workflow that pins
   the published ref the action's documentation tells consumers to use, passes the documented inputs,
   and appends `--html report.html` through the `args` input, then upload that file as an artifact.

   *Pass:* the ref resolves (a `uses:` naming a ref that does not exist fails the run before any
   step executes), the run completes, the job summary carries the survivor block, and the downloaded
   `report.html`, opened on a machine with the network switched off, shows every survivor with its
   explanation.

   The in-repo smoke workflow cannot answer this. It consumes the action as `uses: ./` and installs
   gdmutant from the commit under test, so it exercises the composite steps while proving nothing
   about a published ref resolving for somebody else, or about what the published package renders.

   *Automated:* `action-published.yml` does this when the release is published, and on
   `workflow_dispatch`. It names `kphutt/gdmutant@<the release tag>` once, in its `PUBLISHED`
   setting (the release commit moves that pin with the others, through
   `scripts/bump_action_pins.py`), waits for the version to reach the index, checks the tag out as
   `refs/tags/<tag>`, runs the action from that checkout on the corpus with
   `args: --html report.html`, checks that the installed version is the release, the survivor block,
   and that `report.html` loads nothing from the network, and uploads `report.html`. It runs the
   checkout rather than `uses: kphutt/gdmutant@<tag>` because this repository's Actions policy
   runs a remote action only when it is pinned by commit, and the release commit cannot name its
   own. Two things differ from a consumer's run: the step passes `gdmutant-version` itself, since
   a local path gives the action no ref to read the version from, and nothing here proves that
   GitHub resolves the tag for somebody else's repository. What it leaves to you: a
   failed run, and opening the uploaded `report.html` with the network switched off to read the
   survivors' explanations.

   *Automated, and separate from "does it resolve":* `tests/test_action_pin.py` checks that every
   documented `uses:` pin names *this* release's tag, not just some real tag. A pin that resolves
   and runs can still be stale: `v0.1.0` stayed pinned through two later releases before anyone
   noticed, and every one of those runs would have passed the resolves-and-completes check above
   while installing an old version. The release commit moves the pins with the version (step 1),
   so the check holds on every commit, the tagged one included.

4. Look at the repository the way a stranger does. Front page, private window.

   *Pass:* the banner renders, every badge shows a real value rather than "no status", "invalid" or
   "not found", the README's documentation links all open, and Issues -> New issue offers its
   contact links, each of which opens.

   Then take the `more` URL out of a survivor block the CLI actually printed and paste it into the
   same private window. *Pass:* it lands on the survivor reference, at that operator's section. Every
   user sees that URL on every run, which makes it the most-read link the project has.

   A badge reading "no status" would mean `ci.yml`'s automatic triggers are gone, not that a check
   failed. That would be a regression: `ci.yml` has run on every pull request and push to `main`,
   plus a weekly schedule, since 2026-08-04 (the last item under
   [One-time](#one-time-setup-confirmed-once) has the details). If the badge ever reads that way,
   check the workflow's `on:` block first, rather than assuming a check simply failed.

### One-time: setup, confirmed once

- The trusted publisher moved. The first upload to an index converts the pending publisher and
  relocates it to the project's own publishing settings. Right after that first upload, separately
  for each index, confirm the entry is there:
  [The publisher moves after an index's first upload](#the-publisher-moves-after-an-indexs-first-upload).
  *Pass:* the five registration values are listed under the project's settings. Skipping this is
  invisible now and surfaces at the *next* release as an OIDC trust error whose real cause, an upload
  that succeeded, appears nowhere in the log.

- Private vulnerability reporting is on. `SECURITY.md` sends reporters to GitHub's private
  advisory form, and that form exists only where the setting is enabled. It is an option for public
  repositories, found in the repository's settings among the security options. *Pass:*
  `gh api repos/<owner>/<repo>/private-vulnerability-reporting --jq .enabled` prints `true`, and the
  repository's Security tab offers "Report a vulnerability". Judge the body, never the status code.
  On a public repository that endpoint answers either way, returning `{"enabled": false}` when the
  setting is off, so treating any non-404 as a pass reports success whether the form exists or not.
  A `404` there is a different fact altogether, that the repository is private. Nothing ever signals
  this is broken: a reporter who finds no form does not fall back to email, they give up quietly.
  *Automatable:* `scripts/harden_github.py` already converges repository settings through `gh api`,
  and this belongs in it.

- Discussions are enabled. The issue chooser's community-support link points at the repository's
  Discussions and 404s while they are off. *Pass:* `gh api repos/<owner>/<repo> --jq .has_discussions`
  prints `true`, and the link in the chooser opens a Discussions page. *Automatable:* same script,
  because `has_discussions` is a plain repository field.

- Description, topics, social preview. *Pass:* the repository header carries the one-line
  description and topics, and pasting the repository URL into a chat client produces a card showing
  the project's own image rather than a generic avatar. Topics are how a search for mutation testing
  or Godot reaches the project at all. Without them it is findable only by people who already know
  its name. *Automatable:* description and topics are repository settings `scripts/harden_github.py`
  can converge. The social-preview image is uploaded by hand and stays a one-time click. The
  source SVG and the exact PNG uploaded are `.github/assets/social-preview.svg`/`.png` -- committed
  so the design survives if the machine that made it doesn't.

  Both this and the README banner (`.github/assets/banner.svg`/`.png`) are baked to PNG rather than
  embedded live, and that choice is load-bearing, not cosmetic: the underline rule under "gdmutant"
  was hand-tuned against live SVG `<text>` three separate times (issues traced through PRs #228,
  #229, #234) and kept getting re-broken, because the actual rendered width depends on which font a
  viewer's browser resolves from the `font-family` fallback stack -- confirmed directly by rendering
  the same text with only the font varied and watching the measured width swing by ~90px. A PNG has
  no fallback stack: it is fixed pixels, rendered once, identical for every viewer forever. The SVGs
  stay as the editable source. The PNGs are what's actually embedded in `README.md` and uploaded to
  GitHub's Social Preview setting.

  To regenerate a PNG after an SVG edit: render it with a tool that resolves real system fonts (a
  real browser, or a native renderer such as `resvg`) rather than eyeballing a live-SVG measurement
  by hand -- that hand-measurement is exactly what broke three times. Whatever renderer is used,
  re-verify the underline rule against the actual rendered text in that same output (a pixel scan
  restricted to the heading's own row, not just "looks about right"), since the same fallback-stack
  instability that broke the live SVG is just as capable of baking in a wrong measurement permanently
  if the render used to produce the PNG resolves a different font than most real viewers would.

- `ci.yml` runs automatically again. The README's CI badge reports on `ci.yml`, and a workflow
  with no automatic trigger has no result to report, which is why item 4 above ever saw "no status".
  This was fixed 2026-08-04, ahead of going public: the reason the triggers were ever removed,
  billed Actions minutes on a private repository, stopped applying once Actions became free and
  unlimited here. Full history and the reasoning for reversing it live in
  [ADR-0012](decisions/0012-merge-time-local-ship-time-cloud.md)'s two Correction sections, and
  AGENTS.md records the restored state for contributors. *Pass:* `ci.yml`'s `on:` block carries
  `pull_request`, `push` to `main`, `workflow_dispatch` and a weekly `schedule` cron, and signed
  out, the badge on the repository front page shows a real result, passing or failing, instead of
  "no status". One knock-on worth knowing about: this changes which checks report on a pull
  request, and `scripts/harden_github.py` converges branch protection off the back of that. The
  script carries no hand-written list. It reads the workflow files, derives each context string
  including the matrix suffixes GitHub appends, and refuses to require a job whose workflow no pull
  request triggers, so the usual version of this mistake is caught for you. Run
  `uv run python scripts/harden_github.py --check` after any future change here and read what it
  reports anyway, because the stake is worth a second look: a required check that nothing reports
  blocks every pull request forever.

- Secret scanning and push protection are on. Both are GitHub Advanced Security features that are
  free on a public repository but unavailable while it stays private, so they cannot be turned on
  ahead of time, only right after the flip. *Pass:* `uv run python scripts/harden_github.py --check`
  reports `secret_scanning` and `secret_scanning_push_protection` both `enabled`.
  *Automatable:* `scripts/harden_github.py` (no `--check`) already converges both.

### What is still fixable afterwards
- The GitHub Release's title and notes: editable at any time.
- The repository's docs, including the survivor-reference URL the CLI prints. It tracks `main`, so a
  fix there reaches every copy already installed.
- A published distribution and the description on its project page: not editable. A release can be
  yanked, which hides it from resolvers without deleting it, and replaced under a new version number.
  Nothing else.

## Notes
- Nothing is stored. There is no token secret, and the index mints a one-shot credential per upload.
- The build backend runs only in the low-privilege `build` job. The OIDC token is granted only to the
  publish jobs, each gated behind a GitHub Environment.
- On a release, `build` checks out the commit `provenance` resolved, the same one every guard
  verifies, and refuses to build anything else. So "the gate passed" and "this is what was
  packaged" are statements about one commit, not two that happen to agree.
- Creating *and* publishing a Release straight from the GitHub web UI skips `release.yml` entirely.
  `publish.yml`'s gate still runs, which is why it repeats the provenance guards rather than trusting
  that the tag path already ran them.
- To reproduce the build locally: `uv build` then `uv run --with twine twine check dist/*`.
