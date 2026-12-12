"""ADR-0027's reuse key: what a mutant's verdict depends on, as one hash.

Two runs give a mutant the same key only when its five parts are equal: the mutant itself, its
file's source, its covering test files, the scripts reached from that file and from those test
files, and the settings that can change a verdict. Which scripts are reached is the language
adapter's to say, so the caller passes them in, as it passes `--resume` the project's scripts.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence

from gdmutant.engine.coverage import CoverageAnalysis
from gdmutant.engine.journal import mutant_key, run_identity, source_key
from gdmutant.engine.loop import MutantPlan, _plan_entry
from gdmutant.engine.mutants import Mutant

#: Settings left out of the key. `since` only picks which mutants a run has, and `shard` which
#: slice, while parts 1 and 2 pin each mutant and its source. The Godot version recorded there is
#: replaced by the one passed in, because the recorded one is `not used` unless a flag asked for it.
_LEFT_OUT = frozenset({"since", "shard"})


def covering_test_files(
    coverage: CoverageAnalysis, plan: MutantPlan, selected: Sequence[str], *, set_passes: bool
) -> tuple[str, ...]:
    """The test files a mutant's verdict reads: every file the run selects (`selected`), or under
    ``per-file`` the files its plan names, when it names any and they pass on the unmutated
    project on their own (`set_passes`). When they do not, the verdict came from a whole-suite
    re-run (`MutantOutcome.order_coupled`), which every selected file can decide."""
    if coverage is CoverageAnalysis.PER_FILE and plan.files is not None and set_passes:
        return plan.files
    return tuple(selected)


def reuse_key(
    project_dir: str,
    mutant: Mutant,
    source: str,
    *,
    coverage: CoverageAnalysis,
    plan: MutantPlan,
    selected: Sequence[str],
    set_passes: bool,
    scripts: Iterable[str],
    settings: Mapping[str, str],
    gdmutant_version: str,
    godot_version: str,
) -> str:
    """`mutant`'s reuse key. `source` is its file's text, `selected` every test file the run
    selects, `scripts` what the adapter's walk reached from the file and its covering test files,
    and `settings` what `cli._verdict_settings` records. `set_passes` is false for a mutant whose
    plan's files did not pass on their own (`covering_test_files`): a run looking a verdict up
    before it knows passes true, and so only reuses a verdict its plan's files decided alone."""
    tests = covering_test_files(coverage, plan, selected, set_passes=set_passes)
    # `set_passes` is recorded only where it picks the covering files, so a value that cannot
    # change them cannot change the key either.
    decides = set_passes or coverage is not CoverageAnalysis.PER_FILE or plan.files is None
    files = None if plan.files is None else sorted(source_key(f, project_dir) for f in plan.files)
    kept = {name: value for name, value in settings.items() if name not in _LEFT_OUT}
    kept |= {"gdmutant": gdmutant_version, "godot-version": godot_version}
    record = {
        "mutant": mutant_key(project_dir, mutant),
        "plan": _plan_entry(plan) | {"files": files, "set_passes": decides},
        "tests": run_identity(project_dir, {}, {}, tests)["scripts"],
        **run_identity(project_dir, {mutant.path: source}, kept, scripts),
    }
    return hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()
