"""The template cache survives a second pytest session in the same process.

mutmut runs this suite in more than one pytest session inside one Python process: once for its
stats, once for the clean run, then once per batch of mutants. pytest loads `conftest.py` again for
each session, but a test module loaded for the first one stays cached. If the template cache lives
in `conftest.py`, the cached module reads the old conftest and builds templates in the first
session's temporary folder. mutmut's clean run then fails, and it tests no mutants at all.

The two sessions run in a child process so they cannot disturb this one's own temporary folders.
"""

import subprocess
import sys
import textwrap
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

_TWO_SESSIONS = textwrap.dedent(
    """
    import sys
    import pytest

    args = ["--no-cov", "-p", "no:cacheprovider", "-q", "-x", "tests/test_conftest.py"]
    codes = [int(pytest.main(args)) for _ in range(2)]
    sys.exit(max(codes))
    """
)


def test_two_sessions_in_one_process_both_find_their_templates() -> None:
    done = subprocess.run(
        [sys.executable, "-c", _TWO_SESSIONS],
        cwd=REPO,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.count(" passed") == 2, done.stdout
