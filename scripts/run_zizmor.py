#!/usr/bin/env python3
"""Run zizmor, and survive a GitHub API outage without letting a real finding through.

zizmor's online audits (ref-version-mismatch, known-vulnerable-actions, and others) call the
GitHub API. When that API answers 5xx, zizmor stops with exit code 1 and "fatal: no audit was
performed", which failed the whole check for a fault that is not in the repo. Exit codes are
documented at https://docs.zizmor.sh/usage/ : 0 clean, 1 audit error, 11-14 findings by severity.

This wrapper takes the full zizmor command after ``--``, so the pinned version stays in the
workflow file:

    python scripts/run_zizmor.py -- uvx zizmor@1.14.2 --persona=pedantic .

It runs the command, and only when it exits 1 with a GitHub API 5xx in the output does it retry
(twice, after a short wait). If the API is still down, it runs once more with ``--offline`` so
the offline audits still gate, and prints a ``::warning::`` naming the skipped online audits.
Findings (exit 11-14) and every other failure pass straight through.
"""

from __future__ import annotations

import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence

RETRIES = 2
WAIT_SECONDS = 20

# The shape zizmor prints for a failed API call, e.g.
#   request error while accessing GitHub API
#   HTTP status server error (502 Bad Gateway) for url (https://api.github.com/...)
_API_5XX = re.compile(
    r"request error while accessing GitHub API.*?HTTP status server error \(5\d\d", re.DOTALL
)

Runner = Callable[[Sequence[str]], "tuple[int, str]"]


def is_api_outage(exit_code: int, output: str) -> bool:
    """True only for a zizmor audit error (exit 1) caused by a GitHub API 5xx."""
    return exit_code == 1 and _API_5XX.search(output) is not None


def run_command(command: Sequence[str]) -> tuple[int, str]:
    """Run ``command``, echo its output as it finishes, and return (exit code, output)."""
    done = subprocess.run(  # noqa: S603 - the command is the workflow's own pinned argv
        list(command),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    # zizmor prints emoji; a console that cannot encode them must not crash the wrapper.
    encoding = sys.stdout.encoding or "utf-8"
    sys.stdout.write(done.stdout.encode(encoding, "replace").decode(encoding))
    sys.stdout.flush()
    return done.returncode, done.stdout


def run_with_fallback(
    command: Sequence[str],
    runner: Runner = run_command,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Return the exit code the job should finish with."""
    code, output = runner(command)
    attempts = 0
    while is_api_outage(code, output) and attempts < RETRIES:
        attempts += 1
        print(f"zizmor: GitHub API 5xx, retry {attempts} of {RETRIES} in {WAIT_SECONDS}s")
        sleep(WAIT_SECONDS)
        code, output = runner(command)
    if not is_api_outage(code, output):
        return code
    print(
        "::warning title=zizmor online audits skipped::The GitHub API kept answering 5xx, so the "
        "online audits (known-vulnerable-actions, stale-action-refs, impostor-commit, "
        "ref-confusion, ref-version-mismatch) did NOT run. Running the offline audits only."
    )
    code, _ = runner([*command, "--offline"])
    return code


def main(argv: Sequence[str]) -> int:
    if "--" not in argv or argv.index("--") == len(argv) - 1:
        print("usage: run_zizmor.py -- <zizmor command...>", file=sys.stderr)
        return 2
    return run_with_fallback(argv[argv.index("--") + 1 :])


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main(sys.argv[1:]))
