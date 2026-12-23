"""Throwaway: mutate one whole script with poodle, running only the tests that name it."""

import os
import re
import subprocess
import sys
import time
from pathlib import Path

name = sys.argv[1]
if name == "count":
    sys.path.insert(0, "scripts")
    import check_mutation_baseline as cmb

    files = sorted(p.as_posix() for p in Path("scripts").glob("*.py") if "gm91" not in p.name)
    counts = cmb.count_mutants_per_file(files)
    print("COUNTS", counts)
    raise SystemExit
tests = sorted(
    p.as_posix()
    for p in Path("tests").glob("test_*.py")
    if re.search(
        rf'["/]{name}(\.py)?"|^import {name}\b|^from {name} import',
        p.read_text(encoding="utf-8"),
        re.M,
    )
)
text = Path("poodle.toml").read_text(encoding="utf-8")
assert text.count("pytest -x -q ") == 1
Path("poodle-one.toml").write_text(
    text.replace("pytest -x -q ", f"pytest {' '.join(tests)} -x -q "), encoding="utf-8"
)
print("TESTS", tests, flush=True)
start = time.monotonic()
command = ["uv", "run", "poodle", "-c", "poodle-one.toml", "--only", f"scripts/{name}.py"]
code = subprocess.run(command, env={**os.environ, "PYTHONUTF8": "1"}).returncode
print(f"DONE {name} exit {code} in {time.monotonic() - start:.0f} s")
