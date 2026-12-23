"""Throwaway: time the suite with a cold bytecode cache, with and without a parallel warm-up."""

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).parent


def clean() -> None:
    for top in (".venv", "tests", "scripts", "gdmutant"):
        for cache in list((ROOT / top).rglob("__pycache__")):
            shutil.rmtree(cache, ignore_errors=True)


def warm() -> float:
    start = time.perf_counter()
    count = os.cpu_count() or 1
    slices: list[list[str]] = [[] for _ in range(count)]
    sizes = [0] * count
    files = sorted((ROOT / "tests").glob("test_*.py"), key=lambda p: -p.stat().st_size)
    for path in files:
        least = sizes.index(min(sizes))
        slices[least].append(str(path))
        sizes[least] += path.stat().st_size
    base = [sys.executable, "-m", "pytest", "--collect-only", "-q", "--no-cov", "-p", "no:xdist"]
    children = [
        subprocess.Popen([*base, *part], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for part in slices
    ]
    codes = [child.wait() for child in children]
    took = time.perf_counter() - start
    print(f"  warm-up {took:.1f} s, exits {codes}", flush=True)
    return took


def suite() -> float:
    start = time.perf_counter()
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "--numprocesses=auto"], capture_output=True, text=True
    )
    took = time.perf_counter() - start
    print(f"  suite {took:.1f} s, exit {done.returncode}: {done.stdout.strip().splitlines()[-1]}")
    return took


for arm in ("cold", "warmed") * 3:
    clean()
    extra = warm() if arm == "warmed" else 0.0
    print(f"{arm}: {extra + suite():.1f} s in all", flush=True)
