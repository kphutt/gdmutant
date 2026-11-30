---
type: record
status: active
created: 2026-11-27
---
<!-- backlog-format: 4 -->

# gdmutant archive

Closed work, newest first. Open work is in [gdmutant-backlog.md](gdmutant-backlog.md). Written only by the maintainer's `chore(backlog):` PRs.

| # | Closed | Item | What wrapped up | Shipped in | Release |
|---|---|---|---|---|---|
| <a id="gm-72"></a>GM-72 | 2026-11-30 | Re-size the timeout-only shards for timeouts that now cost about 45 s | Timeout-only shards are sized by each timeout's measured cost, at most 2 of them, so run 46396195727 put its 21 known timeouts into two shards of 7.7 and 7.9 core-minutes behind about 1 min of setup each. The same PR hands the plan's mutated tree to every shard. Four branch sweeps took 10.6 to 12.9 min, a median of about 12.2, against 18.8 min on `main` before (run 46383389650), and none was slower than before; the 10.6 min run failed its drift re-test on mutant 48 (fixed later by #431), so the three green runs (12.9, 12.2 and 12.3 min) carry the Done when on their own; the figures are in `gdmutant-notes.md`. | [#432](https://github.com/kphutt/gdmutant/pull/432) ([efd1337](https://github.com/kphutt/gdmutant/commit/efd133778db72a4a4e4d35797e9a499491ff75d8)) | Unreleased |
| <a id="gm-73"></a>GM-73 | 2026-11-30 | Drop the deferred-survivor error branch in the drift check and say what an empty comparison means | `cmd_drift` now warns and returns 0 when every matched survivor is deferred, and the error branch is gone. Tests cover an all-deferred case and a mixed one, and `docs/mutation-testing.md` says when a sweep compares nothing and why that is allowed. | [#429](https://github.com/kphutt/gdmutant/pull/429) ([2292568](https://github.com/kphutt/gdmutant/commit/229256823c931081ce9d9f086a09d68401aff25e)) | Unreleased |
| <a id="gm-53"></a>GM-53 | 2026-11-30 | Run the full self mutation sweep as cost-balanced shards | The full self sweep now runs as cost-balanced shards with a merge job, and a sweep uploads its `mutants/` folder as an artifact. The first sweep on `main`, with no saved costs, took 26.2 min (run 46369586763); a PR-branch sweep with costs took 18.4 min (run 46364626973). Meeting the 20 min budget with at most 3 timeouts is GM-51's job. | [#423](https://github.com/kphutt/gdmutant/pull/423) ([51573ad](https://github.com/kphutt/gdmutant/commit/51573adba59158196938f72317b44f8df34c14ee)) | Unreleased |
| <a id="gm-54"></a>GM-54 | 2026-11-30 | Cut the suite's git and Python subprocess launches, and add pytest-xdist if still needed | The suite starts 192 fewer processes and runs under pytest-xdist, with a median of 33 s on Linux and 70 s on Windows over 5 runs. | [#420](https://github.com/kphutt/gdmutant/pull/420) ([bc4d43d](https://github.com/kphutt/gdmutant/commit/bc4d43db251828c93c044fbd019164da89ded7e5)) | Unreleased |
| <a id="gm-50"></a>GM-50 | 2026-11-30 | Cut the real-Godot self-test legs | The two real-Godot self-test steps went from about 9 and 7 minutes to a median of 112 s (GdUnit4) and 82 s (GUT) over 5 runs. | [#422](https://github.com/kphutt/gdmutant/pull/422) ([8d6ffcb](https://github.com/kphutt/gdmutant/commit/8d6ffcb62c86528aebe9acb3ef6ad5e64b9838bf)) | Unreleased |
| <a id="gm-49"></a>GM-49 | 2026-11-30 | Cut the suite's slow tests | Met by GM-54 rather than as written: the flood tests shrank in #410, and the suite is within its budgets with pytest-xdist. The process-tree real waits left are GM-65. | [#410](https://github.com/kphutt/gdmutant/pull/410) ([583a752](https://github.com/kphutt/gdmutant/commit/583a752352926b757a37dca11f66e21b406a2284)), [#420](https://github.com/kphutt/gdmutant/pull/420) ([bc4d43d](https://github.com/kphutt/gdmutant/commit/bc4d43db251828c93c044fbd019164da89ded7e5)) | Unreleased |
| <a id="gm-62"></a>GM-62 | 2026-11-29 | Correct prior-art citations and drop rival names from docs | ADR-0017, ADR-0019 and ADR-0020 now carry dated correction notes, and the docs describe techniques instead of naming other mutation tools. | [#414](https://github.com/kphutt/gdmutant/pull/414) ([e9ff696](https://github.com/kphutt/gdmutant/commit/e9ff6968d26bbff727962c5cae5b8b969429e291)) | Unreleased |
| <a id="gm-52"></a>GM-52 | 2026-11-29 | Measure each leg's theoretical floor | The floors are measured and recorded in `gdmutant-notes.md` with a budget for each leg, each within 10x of the floor's upper end. | [#409](https://github.com/kphutt/gdmutant/pull/409) ([f18c283](https://github.com/kphutt/gdmutant/commit/f18c2838b2980ca195db24a43233a38672b9a55f)) | Unreleased |
| <a id="gm-10"></a>GM-10 | 2026-11-28 | Fail the mutmut sweep when its survivor count goes flat | A step after `mutmut run` in `mutation.yml` now fails the sweep when the survivor count stays flat for 640 or more mutants in a row, or when its log has no progress lines. | [#405](https://github.com/kphutt/gdmutant/pull/405) ([d6e7660](https://github.com/kphutt/gdmutant/commit/d6e76609b9243cea548abe6ea7cc6d6697c35e51)) | Unreleased |
| <a id="gm-37"></a>GM-37 | 2026-11-28 | Make the zizmor gate require a SHA pin for every action | The zizmor gate now requires a SHA pin for every action, first-party `actions/*` ones included, through a hash-pin policy in `.github/zizmor.yml`. | [#404](https://github.com/kphutt/gdmutant/pull/404) ([a8540e1](https://github.com/kphutt/gdmutant/commit/a8540e1d6dbf13e2cb6717ccf65db10d99215daf)) | Unreleased |
| <a id="gm-35"></a>GM-35 | 2026-11-28 | Stop the release rehearsal failing on every push to `main` between releases | The rehearsal now passes on `main` between releases; the first run after the merge, 46199888877, went green. | [#401](https://github.com/kphutt/gdmutant/pull/401) ([f9773bf](https://github.com/kphutt/gdmutant/commit/f9773bf042bdc7b029ffbfa5d3adf387cf07efaa)) | Unreleased |
| <a id="gm-9"></a>GM-9 | 2026-11-28 | Keep a record of what the speed work bought and what is left | The notes now hold the measured results of ADR-0016, 0017, 0019 and 0020, each with its ADR link and its figure as that ADR states it. | [#403](https://github.com/kphutt/gdmutant/pull/403) ([2d84adb](https://github.com/kphutt/gdmutant/commit/2d84adbd64a7157138ec4999fdacc6acf7bb29a8)) | n/a (not shipped) |
| <a id="gm-17"></a>GM-17 | 2026-11-28 | Add an llms.txt once a public docs site exists | Not planned: it pays off only with a hosted docs site, and no row plans one, since the docs are in-repo Markdown. Reopen if a docs site is planned. | Not built | n/a (not built) |
| <a id="gm-7"></a>GM-7 | 2026-11-28 | Confirm private vulnerability reporting works for an outside visitor | The settings API reads enabled, and a signed-out visitor's Security tab shows the 'Report a vulnerability' button, which sends them to sign in, so any GitHub account can file. | Repository settings, read back on 2026-11-28 | n/a (repository setting) |
| <a id="gm-3"></a>GM-3 | 2026-11-28 | Stop a timed-out command's whole process tree on Windows | On Windows, a timed-out command's process tree now stops, including a child left behind by a command that already finished. Thanks to @normanthesquid. | [#368](https://github.com/kphutt/gdmutant/pull/368) ([14f3e48](https://github.com/kphutt/gdmutant/commit/14f3e48aa8cb3d889f04a9ab4f873cb2110b5f2a)) | [0.1.9](CHANGELOG.md#019---2026-11-28) |
| <a id="gm-2"></a>GM-2 | 2026-11-28 | Score a mutant invalid when Godot cannot compile its file | A mutant whose file Godot cannot compile now scores `invalid` instead of `error`. Thanks to @normanthesquid. | [#373](https://github.com/kphutt/gdmutant/pull/373) ([2e87d9b](https://github.com/kphutt/gdmutant/commit/2e87d9b04e4217cfb4058f49753b75df94acb7d0)) | [0.1.9](CHANGELOG.md#019---2026-11-28) |
| <a id="gm-1"></a>GM-1 | 2026-11-28 | Start the backlog | The three backlog files were set up and seeded with the open work. | [#391](https://github.com/kphutt/gdmutant/pull/391) ([62f4024](https://github.com/kphutt/gdmutant/commit/62f40242d547d73d0027e19a4fa59f91c6fc3d98)) | [0.1.9](CHANGELOG.md#019---2026-11-28) |

<!-- sample
Sample row (copy it for the first closed item; its anchor is the lowercase ID):

| <a id="gm-1"></a>GM-1 | YYYY-MM-DD | Move the backlog into the repository | One plain line on what changed. | [#NNN](https://github.com/kphutt/gdmutant/pull/NNN) ([abc1234](https://github.com/kphutt/gdmutant/commit/<full-hash>)) | Unreleased |

Release is optional, for a repo that tags releases. It reads Unreleased until a tag contains
the row's commit (`git merge-base --is-ancestor <commit> <tag>`), then links that version's
CHANGELOG heading. The CHANGELOG stays the release record; this file links to it and never
copies its text.

For an outside contributor's PR, the What wrapped up line also credits them by @handle.

Work with no PR names where the change can be seen, for example "Repository settings,
read back on YYYY-MM-DD".
-->
