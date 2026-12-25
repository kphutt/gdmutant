---
type: explanation
status: active
created: 2026-07-11
---

# Mutation testing gdmutant itself

This page is about gdmutant's own development: how the maintainer holds gdmutant's Python source
to the standard the tool exists to enforce. Looking for how to run gdmutant on *your* project
instead? See [the gdmutant guide](gdmutant-guide.md).

gdmutant is a mutation tester, so its own Python suite is held to the standard it exists to enforce:
a test suite should not just *cover* a line, it should *catch a bug* on that line. We dogfood this
with [mutmut](https://github.com/boxed/mutmut), which mutates `gdmutant/` and re-runs the suite
against each mutant. A surviving mutant is a change no test objected to: a gap.

## Running it

```sh
uv run mutmut run        # mutate gdmutant/ and run the suite against each mutant
uv run mutmut results    # list survivors
uv run mutmut show <id>  # show one mutant's diff
```

Configuration lives in `pyproject.toml` under `[tool.mutmut]`. mutmut runs the suite from a copied
`mutants/` tree, so the corpus fixture and `docs/` (read by the end-to-end and guide-consistency
tests) are copied in via `also_copy`, and coverage is turned off for those runs (pure per-mutant
overhead).

Two ordinary-looking things a new test can do will abort that baseline, so mutmut evaluates zero
mutants and the score stops existing rather than going down. `tests/test_mutation_baseline_inputs.py`
catches both before a merge, on every platform (including Windows, where mutmut itself cannot run).

The first is reading a repository file that `also_copy` does not name. A test that reads a file at the repository root
passes a normal `pytest` run and raises `FileNotFoundError` inside the copied tree, which fails the
baseline, so mutmut aborts and evaluates zero mutants, and the score stops existing rather than
going down. Nothing about writing that test hints at it. `tests/test_mutation_baseline_inputs.py`
closes the loop: it reads every test module, works out which repository entries the suite reaches
for, and fails naming the one that is missing from `also_copy`. It is a plain test, so it runs in
`verify` on every platform (including Windows, where mutmut itself cannot run) before a merge
rather than after one. The second is changing the working directory. mutmut resolves `source_paths` (the relative path
`gdmutant`) against the live working directory every time a mutated module-level function runs, so a
test that chdirs into a temporary directory and then calls into `gdmutant` fails inside mutmut's own
trampoline. Point the code under test at an absolute path instead. For a `.gdmutant.toml` fixture,
set `cli._CONFIG_FILENAME` to the file rather than standing in its directory.

Neither scan is a proof: the first sees only paths built from the suite's usual
`Path(__file__).resolve().parent.parent` idiom, and the second only the `chdir` spellings it lists.
The zero-mutant check below is what catches everything else.

CI runs mutmut in report mode as a non-blocking job (not a required status check): it
surfaces the score on the run summary and never fails the build over survivors or a low score. But
a *baseline* failure (the suite not running cleanly unmutated, so mutmut evaluates zero mutants)
is a different thing entirely: that's a real defect, not an advisory signal, so it fails the job (and
the run) for real. A sweep where more mutants timed out than the cap in `TIMEOUTS_LOG`
(`scripts/check_mutmut_stats.py`) fails the merge job too: that is the sweep's speed guard, not a
judgment of the score. See `.github/workflows/mutation.yml`'s header comment for why that split exists
and why the job deliberately has no job-level `continue-on-error`. Each shard also fails when its
survivor count stays flat for 640 or more mutants in a row, but a shard of about 1,100 mutants can
barely produce a stretch that long, so that check is only a backstop. The per-shard guard is the
merge job's drift re-test: every mutant that survived the last sweep and does not survive this one
is tested again in a fresh process (`scripts/mutmut_shards.py drift`). A sweep whose restored
costs match no survivor in an unchanged function (every entry stale, none survived, or every one
deferred to a later stage) compares nothing and only warns, since a red sweep would save no costs
and the next one could never compare again. The re-test guards a shard only through the
survivors it compares there, so the merge summary names every normal shard that compared none,
and warns when a restored costs file is in use yet some normal shard compared none. A first sweep,
or the first after the costs cache is lost, warns that it has no drift guard at all. Each of these
only warns, never fails: a shard can hold no survivor only when there are fewer last-run
survivors than normal shards. One the sweep called
killed that survives there fails the job. One it called a timeout, suspicious or a crash that
survives is listed in the job summary as unconfirmed and scored survived, so it cannot raise the
score; the `_run_pool` mutants that still time out are recorded under GM-38. A kill that only happens
under load follows the rule stated after the kill-witness paragraph below. A flat stretch or a failed re-test usually means mutmut counted
surviving mutants as killed and the score is wrong. The other cause is a jump in the suite's kill
rate, so re-measure before raising the limit (`scripts/check_mutmut_progress.py` has the
measurement behind it). It complements the coverage gate:
coverage says a line *ran*, mutation says a bug there would be *caught*.

A full mutmut sweep on one CI runner took 58 and 84 minutes in the two of five runs that finished,
both started on 2026-11-29, and a sweep on `main` the same day hit the 90-minute job limit before it
finished; [speed.md](speed.md) has the measurements. mutmut keeps what it has done in `mutants/`: a
hash of each function's source and each mutant's result. Per its README (the version pinned in
`uv.lock`, 3.10.0), between runs it re-tests only the mutants whose function changed, or whose tests
were edited, added or deleted. CI does not reuse that: a changed helper module or data file that a
test reads would leave old verdicts standing, and a reuse rule that catches those re-tested a median
98% of mutants over the last ten pushes to `main` anyway. Instead, CI shards the sweep.
A plan job generates the mutants and collects
mutmut's stats once, several runners each run stock `mutmut run` on their own slice at the same
commit, and a merge job checks that every mutant got exactly one verdict from the shard it was
assigned to before it scores the whole. The only thing kept between runs is each mutant's measured
cost, which decides where it runs and never what it is judged to be. The plan picks the fewest
shards that should finish within a target wall time, capped at a runner limit, and balances them by
cost. Known timeouts get shards of their own, as few as hold their measured cost, so one sweep can
use up to 18 runners. GitHub runs a limited number of an account's jobs at once (20 on the Free
plan, 40 on Pro) and queues the rest. The plan also hands its mutated copy of the source, and the
bytecode compiled for it, to every shard, which checks each file against the plan's record and keeps
it rather than generating and compiling it again. `scripts/mutmut_shards.py` has the details,
including the classes and the pending state that later stages can use. A pending mutant has no
verdict from the sweep, and `scripts/check_mutmut_stats.py` counts it as not killed: the score is
killed / (killed + survived + pending), printed as "at least" with the pending count beside it, and
no number from such a sweep goes into the notes, the README or a badge. It counts pending from the
`.meta` files beside the stats file, and fails with no score when they hold a different number of
mutants than the stats file counts. With nothing pending or interrupted, that is killed / (killed +
survived) ([ADR-0024](decisions/0024-kill-witnesses-for-the-self-sweep.md#pending)). A mutant whose
test run is interrupted (pytest exit 2, which mutmut calls "check was interrupted by user") also
counts as not killed. The summary names it, and it does not fail the sweep. The run stopped without
an ordinary test failure, but the mutant may still have caused that, so look into a named one. The
only one seen so far was a caught mutant: a `KeyboardInterrupt` got out of one case of a test and
stopped pytest, so which case ran first decided how it was filed. That test now fails in the
ordinary way. The script also fails the sweep when more mutants timed out than the cap in its
`TIMEOUTS_LOG` (3 today), naming each one ([speed.md](speed.md#the-guards-that-keep-it-fast)). A
pull request never gets a sweep, even when the diff touches `gdmutant/` or `tests/`: a PR is pushed
to repeatedly during review, and paying that cost on every push for a number that mostly doesn't
move isn't worth it. Only a push to `main` (a change that already landed) can trigger the full
sweep, and even then only if that diff touches `gdmutant/`, `tests/`, `corpus/`, `pyproject.toml`,
or `uv.lock`. Those are the only paths that can move the score at all. Every other push or PR gets a
plain `pytest` run instead, which still catches a doc file (`also_copy` in `pyproject.toml`)
breaking a test that reads it.

A mutant that hangs one test no longer holds a worker for mutmut's whole limit, which grows with
how many tests reach the function (11 minutes for one of them). Inside mutmut's run of a mutant,
`tests/hang_guard.py` stops any test call that runs past 45 s plus five times its clean duration,
and records it as mutmut's timeout. It never turns a survivor into a timeout as long as no passing
test needs that long, and each run logs its closest passing call to show the margin. The merge
job fails when a mutant that ran tests left no line in that log, or when the log timed no call at
all, and re-tests a lost survivor with the guard off (`GDMUTANT_HANG_GUARD=0`).
[ADR-0023](decisions/0023-a-per-test-hang-guard-for-the-self-sweep.md) has the diagnosis of every
timeout it was built from and the soundness argument.

Each line of that log also names the first test that failed in the run, which under mutmut's `-x`
is the test that killed the mutant: its kill witness. The merge job prints how many kills named one
and how many witnesses each function has, fails when kills named none at all, and keeps each
kill's witness in the costs file for the next plan. Nothing uses a witness to judge a mutant:
[ADR-0024](decisions/0024-kill-witnesses-for-the-self-sweep.md) planned a witness pass, and its
measurement stopped it ([step 3](decisions/0024-kill-witnesses-for-the-self-sweep.md#step-3s-measurement-no-go)).

A kill that only happens under load fails every sweep until its test is deterministic, as long as
the last sweep that passed scored the mutant survived and its function has not changed since. A
test that catches a mutant only by timing kills it when a shard is busy and lets it survive on a
quiet run. When a sweep kills such a mutant, the drift re-test above runs it again in a fresh
process, the two disagree, and the job fails. The failure names the mutant, and `mutmut run <name>`
locally reproduces the survive. A red sweep saves no costs, so the next sweep compares it again. A
load-only kill of any other mutant (new, in a changed function, or killed last time) is never
re-tested, since the planned audit of kills was not built. There is no automatic quarantine,
because one that hid the mutant would hide a real gap in the tests. Fix the test so it kills the
mutant by what the code does, not by how long it takes. The worked example is mutant 48 of
`_run_pool` (the queue bound `2 * worker_count` changed to `3 * worker_count`): its test caught the
change only by timing, and #431 rewrote it to hold the workers until the feeder waits on a full
queue and then count exactly. A second instance reopens the question of whether to quarantine.

A second, narrower mutation run happens locally: the manual pre-commit hook (`gdmutant-mutation`)
runs [poodle](https://github.com/WiredNerd/poodle), scoped to the lines changed vs `origin/main`.
It runs locally by default partly because mutmut can't run on the maintainer's Windows
machine at all (`os.fork()`), and partly because it's a targeted, on-demand check rather than a
standing cost. See `docs/decisions/0013-windows-local-mutation-testing.md` for the full reasoning,
and `poodle.toml` / `scripts/check_mutation_baseline.py` for the config. The two tools will not
report identical scores on the same file (different operator sets). The local run's job is "did this
change just go untested," not "match CI's number."

The local run covers the `.py` files under `gdmutant/` and `scripts/`. A change under `tests/` or
in a workflow is not mutated, so check those by hand.

The local run keeps only the mutants on lines the diff adds or changes (committed, staged,
unstaged and untracked together), and applies its 50-mutant cap to that count. A one-line edit to a
large file therefore runs its few mutants instead of being dropped with the whole file. A change
that adds no line (it only deletes lines, or renames a file without editing it) has no mutants, and
the hook fails it as a run that measured nothing. A change with no changed file at all passes.

Run it as `uv run python scripts/check_mutation_baseline.py`. Started through `pre-commit run`,
it fails unless the tree still shows an unstaged change, `--all-files` or not: without
`--all-files`, pre-commit sets unstaged changes aside before a hook runs, and the hook cannot
tell whether that happened. An unstaged change still in the tree proves nothing was set aside.

`mutation-changed.yml` runs the same check on a GitHub runner, with no cap, so no changed file is
skipped. Start it on a pushed branch with `gh workflow run mutation-changed.yml --ref <branch>`.
Survivors do not fail it: they are listed at the end of its log. The run stops after 350 minutes,
which is about 1,000 mutants, and a run stopped there lists no survivors.

`mutation-scripts.yml` mutates every line of `scripts/`, which the sweep leaves out. It runs only
when you start it, with `gh workflow run mutation-scripts.yml`. Each script runs against only the
test files that load it, and one that runs every script. Survivors are listed in the logs and do not
fail the run.

## Current result

A score on this page would be a snapshot the moment it was written, and stale the moment `main`
moves without anyone re-measuring it. That is every commit after this one. So this doc does not
pin one. Run it yourself:

```sh
uv run mutmut run        # rebuild the score
uv run mutmut results    # list current survivors
```

CI measures the same thing on every push to `main` that touches `gdmutant/`, `tests/`, `corpus/`,
`pyproject.toml`, or `uv.lock`, and prints the score to the job summary as a non-blocking signal
(see [Running it](#running-it) above), so the current number is always one merged, score-relevant
change away rather than a hand-updated line in this doc.

Survivors are not triaged as a full set. Working through them and deciding which are real gaps and
which are equivalents is outstanding work. The 23 below are the ones already confirmed equivalent:
changes that cannot alter observable behavior, so no test *can* catch them (the well-known
[equivalent mutant problem](https://en.wikipedia.org/wiki/Mutation_testing#Equivalent_mutants)).
That finding holds regardless of what the current total is, because each was verified against the
code doing the mutating, not against a score. What they do *not* do is account for the rest: they were
enumerated over a run whose own mutant total is withdrawn as unreproducible ([ADR-0008's
correction](decisions/0008-method-body-mutation-manual-spotcheck.md#correction-2026-07-31)). Read
whatever score you measure as that measurement only, never as a claim that every behavioral mutant
is killed.

### Scope: the method bodies this run never reaches

Two claims get run together here, and only the first one is about mutmut.

The first: mutmut 3.6.0 is not module-level-only. It walks into a `ClassDef` and builds a trampoline
for each method it finds (`mutmut/mutation/file_mutation.py`), so an ordinary class method is
mutated like any other function. What it refuses is a *decorated* class or function, with
`@staticmethod` and `@classmethod` the only exemptions, because copying a decorated definition for
the trampoline can re-run the decorator. An earlier version of this page said mutmut generated
nothing inside method bodies at all, which was never right. See [ADR-0008's
correction](decisions/0008-method-body-mutation-manual-spotcheck.md#correction-2026-07-31), which
also records that mutmut has been pinned at 3.6.0 for every run this project has ever measured.

The second: whether the run therefore spans this package. It does not. gdmutant is built almost
entirely out of frozen dataclasses, so nearly every class here carries a decorator and nearly every
method body here is skipped. Measured on 2026-07-31, mutmut generates 3,773 mutants across
`gdmutant/` and none of them lands inside a class-method body.

That is 425 lines mutmut will not enter, about 12% of every line inside a function or method
definition in the package. (Counted as the physical lines from each `def` to the end of its
definition, which is the count that reproduces the per-file figures below.) It is also the wrong
12%:

| lines skipped | file | what is in them |
|---|---|---|
| 244 | `adapters/gdscript/runner.py` | the whole GdUnit4 and GUT runner: Godot command construction, JUnit XML parsing, the addon-prepare step. The file holds three `@dataclass` classes and no module-level function, so none of its 413 lines yields a mutant. |
| 94 | `engine/loop.py` | `MutationRun`'s ten counters and the mutation score, plus `_Progress` |
| 36 | `engine/runner.py` | `CommandRunner.run`, `SuiteResult.passed` / `.failed`, and the runner protocols' method stubs |
| 28 | `engine/mutants.py` | `Mutant.apply`, `Mutant.describe_change` |
| 16 | `engine/operators/__init__.py` | `TableOperator.replacements`, `NumericBumpOperator.replacements` |
| 7 | `engine/spans.py` | `Span.__post_init__` |

The mutation-operator catalog that `AGENTS.md` names as a sensitive path produces three mutants in
the whole run. The tables that define what a mutation *is* are all but unmeasured, and so is every
line that decides whether a test suite passed. A score computed over the rest of the package says
nothing about either.

This is the gap [`docs/decisions/0013`](decisions/0013-windows-local-mutation-testing.md) reaches
for a second, local tool to cover. Both that record and `0008` reached the right conclusion from a
wrong explanation, and both now carry a correction saying so.

### The 23 known equivalent mutants

| # | Mutation | Where | Why no black-box test can catch it |
|---|---|---|---|
| 13 | `encoding="utf-8"` → `None` / omitted / `"UTF-8"` | `engine/loop.py` `_run_one` (writing + restoring the mutated file), `cli.py` `_load_gdscript` (reading source), `run_mutation` (writing the JSON report); `"UTF-8"` only in `adapters/gdscript/project_settings.py` `_write_isolation` (reading and writing `project.godot`), where `None` and omitted are killed by a test that simulates a non-UTF-8 default | `"UTF-8"` is a codec *alias* of `"utf-8"` (byte-identical), so those are equivalent everywhere. `None` / omitted is *environment*-equivalent, not universal: it falls back to the platform default text encoding, which is UTF-8 on the Linux runners the mutation sweep uses, so no test there sees a difference unless it simulates a non-UTF-8 default, as `tests/test_project_settings.py` does. On a non-UTF-8 default (Windows without UTF-8 mode) these would be real gaps, and the explicit `encoding="utf-8"` is what keeps the bytes the same there. |
| 3 | `gather_metadata=True` → `False` / omitted | `adapters/gdscript/_parse` | `gather_metadata` attaches source spans to *Tree nodes*. The token line/column positions the adapter reads are set by lark's lexer regardless of the flag (verified directly). Toggling it changes no value the adapter uses. |
| 3 | defensive `assert` `and` → `or` | `adapters/gdscript/_span_of`: `assert line and col and end_line and end_col` | A type-narrowing guard for the `Optional[int]` token positions. lark always populates them (each `>= 1`, i.e. truthy), so every `and`/`or` re-association of always-truthy operands evaluates identically: the guard never trips, and no test can observe a difference. |
| 2 | `split("=", 1)` → `split("=")` / `split("=", 2)` | `adapters/gdscript/project_settings.py` `with_setting` | Only element `[0]` of the split is used, and a split limit never changes the text before the first `=`. Asserted in `test_the_premises_behind_the_recorded_equivalent_mutants_hold`. |
| 1 | default `""` → `"XXXX"` | `adapters/gdscript/project_settings.py` `godot_data_path` (`XDG_DATA_HOME` fallback) | The value is used only if it starts with `/`, and neither `""` nor `"XXXX"` does, so both fall through to the same default path. Asserted in the same test. |
| 1 | `"git"` → `"GIT"` | `cli._git_backup` (shells out to `git status --porcelain`) | *Environment*-equivalent, not universal. On a case-insensitive filesystem (the macOS default, where this dogfood runs) the OS resolves `GIT` to the same `git` binary, so no test can catch it. On case-sensitive Linux CI, `GIT` isn't found, the helper reports that git could not be run (`backed_up=None`) rather than that the file is dirty, and the dirty-tree test kills it. The other mutations of that argument list (`status`, `--porcelain`, and the `--` separator, the last pinned by a dash-prefixed-filename test) are all killed. |

If any of these stops being equivalent (e.g. a future code path reads `Tree` node metadata, making
row 2 observable), it resurfaces as a survivor and gets a real test.
