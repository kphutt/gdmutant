---
type: decision
status: active
created: 2026-07-30
---

# Close the class-method mutation gap with a local poodle hook (mutmut can't reach it, or run on Windows)

## Status
Accepted, corrected 2026-07-31: the Context misstates *why* mutmut reaches none of these method
bodies. The gap and the decision both stand. See [Correction](#correction-2026-07-31).

## Context
`mutmut` (the tool CI dogfoods gdmutant with, see `docs/mutation-testing.md`) mutates module-level
functions only: it generates zero mutants inside class-method bodies. `docs/mutation-testing.md`
documents the resulting blind spot, where `Mutant.apply`, `Span.__post_init__`, the `GdUnit4Runner`
and `CommandRunner` methods, and others are unit-tested but never *mutation-measured*. This isn't
hypothetical. [ADR-0008][adr8] measured it directly: on `engine/mutants.py`, mutmut generates 0
mutants inside `Mutant.apply`/`describe_change` while a class-method-aware tool found 20 there, 5
surviving (25%) against the real suite. Real, uncaught survivors, sitting in a method mutmut can't
see.

ADR-0008 tried to close this with a manual, on-demand spot-check with a second Python tester, not wired into any
hook, just a documented recipe to run by hand. It was superseded four days later, removed as "unused
clutter": a check nobody has to run is a check nobody runs. The gap it measured never went away. The
mechanism for checking it did.

Separately, and this is *why* the tool changed rather than just the wiring, `mutmut` also has no
native Windows support. It depends on `os.fork()` to reuse an already-imported pytest process per
mutant, which is also why it's fast. Its own CLI tells Windows users to use WSL ([boxed/mutmut#397][397]
is open, and the draft fix ([#404][404]) was abandoned by its own author: reusing worker processes across
mutants is "brittle," since a mutant that corrupts global state poisons every mutant tested after it in
the same process, exactly what `fork()`-per-mutant was avoiding). So closing the method-body gap
locally (the maintainer's machine is Windows) was never going to be "run mutmut a second time." It
needed a different tool regardless.

That second tester was tried as that tool first (real Windows support, actively maintained).
It works, but measured on this machine it's architecturally much slower than mutmut per mutant, since every
mutant pays a fresh subprocess start, import, and test-collection cost that mutmut's fork model skips. Worse,
its `local` distributor is sequential by design, and its `http` distributor requires provisioning a
separate full code copy per worker ([its own tutorial][py-distributed] does this manually: `mkdir worker1; cp
mod.py worker1; ...`). Running several workers against one shared tree, as first tried here, is a
misconfiguration its own docs call out, and it is exactly what caused a real incident: an
interrupted or backgrounded run of it left a mutation applied and unreverted in
`gdmutant/engine/spans.py`, on disk, in the real working tree, twice. Git Bash's process tools
(`ps`/`jobs`/`kill`) couldn't even see the native Windows processes responsible, and `tasklist` plus
`taskkill /F` was required to stop them.

## Decision
CI keeps mutmut, unchanged (Linux runner, no fork() problem there, see `docs/mutation-testing.md`
for that job). A local, opt-in `gdmutant-mutation` pre-commit hook (manual stage) runs [poodle][poodle],
diff-scoped to files changed vs `origin/main`. Unlike mutmut, poodle's mutators visit the full AST
(`create_mutations` calls `self.visit(parsed_ast)`, no module-level restriction), so it reaches class
bodies. Reproduced directly: re-running it against the exact file ADR-0008 measured
(`engine/mutants.py`) found 21 mutants (against ADR-0008's 20), 16 caught, 5 surviving, including
mutating `@dataclass(frozen=True)` on the `Mutant` class itself and strings inside `Mutant.apply`'s
error message, both inside class bodies mutmut cannot see. Same gap, same rough numbers, now
reachable from a hook instead of a recipe.

poodle copies each mutant into a temp folder (`.poodle-temp/run-<id>/`, see `poodle/run.py`) and runs
the suite from *that* copy, so the real source tree is never the mutation target and a hard kill can't
corrupt it by construction rather than by discipline. (This is also what makes it viable as a routine hook
rather than a supervised one-off run, unlike ADR-0008's spot-check recipe.) Verified directly on this
machine: killed a live 6-worker poodle run mid-flight (`taskkill /F` on every python process) and
confirmed (a) `git status` was clean immediately, no restore step needed, and (b) no orphaned
pytest or python processes were left running.

Windows is why the tool had to change rather than just the wiring. mutmut can't run here at all
(`os.fork()`), so closing this gap locally could never have been "run mutmut a second time."

Two real config traps found getting a valid baseline, left here so they aren't rediscovered:
- `source_folders` must be poodle's *container* directory (`["."]`  here), not the package directory
  itself (`["gdmutant"]`). Set to the package name directly, poodle's runner never `cd`s into the
  temp copy (`run.py`'s `run_cwd` only switches when `source_folder.resolve() == cwd`), so pytest
  silently runs the real, unmutated tree and every mutant reports "not found."
- `file_copy_flags` needs `DOTGLOB` added to the default (`GLOBSTAR | DOTGLOB | NODIR` = `16704`).
  wcmatch's default glob skips dotfiles, so `.github/` never reaches the temp copy and any test
  reading it (`test_check_release_tag.py`) fails on a missing file, not the mutation.

`scripts/check_mutation_baseline.py` scopes poodle to files changed vs `origin/main` (`--only` per
file) rather than sweeping the whole package. A full `gdmutant/` sweep is ~2,600 mutants, which even
at poodle's real measured rate (~2.3s/mutant with 6 workers) is well over an hour, wrong for a manual
pre-push hook. Diff-scoping mutation testing is the mainstream answer to this exact tradeoff, used by
large-scale industrial practice ([a published study of one company's mutation testing][industry-study], ICSE-SEIP 2018) and by
one JavaScript tester ([its `--since` option][incremental-since]).

## Consequences
- Local mutation testing on Windows works again, at a real, sane score (spot-checked:
  87.8%, 72/82 caught, on `gdmutant/engine/spans.py`, a legitimate number, not the 0% or invalid
  >100%-parallel numbers from the two misconfigured tools above).
- Two mutation *tools* now exist in the repo (mutmut for CI, poodle for local) instead of one. They
  will not produce identical scores on the same file, because their operator sets differ, and that's
  accepted: the local run's job is "did my change just break test coverage," not "match CI's number."
- poodle is a small, single-maintainer project (~1,500 downloads/month), a real supply-chain tradeoff
  next to mutmut's much larger install base. Accepted for a dev-only, advisory tool, and worth
  revisiting if it goes quiet the way a third Python mutation tester did (evaluated and rejected here for exactly that
  reason, since it was last released 2022-02 and is incompatible with 3.11+ bytecode).
- The second tester is removed entirely, not kept as a fallback. Its dependency, config file
  (its config file), and the transitive `aiohttp`/`sqlalchemy`/etc. tree it pulled in are gone.
- The named risk this ADR carries: [ADR-0008][adr8] tried a manual method-body check on 2026-07-19
  and it was deleted four days later for being an unrun recipe. This hook is different in kind, not
  just in tool, because it's a named, invocable pre-commit hook (`gdmutant-mutation`) rather than a
  "run this by hand" instruction, but that alone doesn't guarantee it gets used. The trigger that's
  supposed to make it get run is already the standing definition of done for advisory mutation
  checks here: on any new or changed pure logic, run it before merge and drive survivors to zero.
  If this hook is still going unused at the next review, the honest move is the one considered and
  rejected tonight: drop the local leg, accept the class-method gap as documented-but-unmeasured,
  same as mutmut's own scope note already does for the rest of it.

## Correction (2026-07-31)

The Context opens on a claim about mutmut that this record inherited from [ADR-0008][adr8], that it

> mutates module-level functions only

Not so, and not when this was written either. mutmut 3.6.0 descends into a class body and mutates
its methods (`mutmut/mutation/file_mutation.py`). What it actually skips is a *decorated* class or
function, with `@staticmethod` and `@classmethod` excepted. gdmutant is built out of frozen
dataclasses, so nearly every class here is decorated, and the six that are not declare no methods
to mutate. [ADR-0008's correction](0008-method-body-mutation-manual-spotcheck.md#correction-2026-07-31)
carries the measurement in full.

The gap itself is unchanged, and so is this decision. Re-measured on 2026-07-31: mutmut generates
3,773 mutants across `gdmutant/` and 0 of them land in a class-method body, which is the same
condition this ADR was written to act on. A local poodle hook is still the thing that reaches those
bodies. And the Windows half of the argument never depended on the misstated reason at all, because
mutmut cannot run on this machine whatever it would mutate if it could.

[397]: https://github.com/boxed/mutmut/issues/397
[404]: https://github.com/boxed/mutmut/pull/404
[py-distributed]: https://cosmic-ray.readthedocs.io/en/latest/tutorials/distributed/
[poodle]: https://github.com/WiredNerd/poodle
[industry-study]: https://research.google/pubs/state-of-mutation-testing-at-google/
[incremental-since]: https://github.com/stryker-mutator/stryker-js/blob/master/docs/incremental.md
[adr8]: 0008-method-body-mutation-manual-spotcheck.md

## Correction (2026-11-29)

Names replaced with the technique where this ADR named other mutation testers or a company (a paper link label is now a plain description). Source links are unchanged. The decision stands.
