"""Probe, never merged: peak memory of a normal Godot run, and what a memory limit does to a loop."""

import collections
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

GODOT = os.environ["GDMUTANT_GODOT"]
GB = 1 << 30
WINDOWS = sys.platform == "win32"


def run(label, args, limit=0, seconds=60):
    tail, lines = collections.deque(maxlen=6), [0, 0]
    command = [GODOT, "--headless", "--path", "corpus", *args]
    began = time.monotonic()
    peak = {}
    if WINDOWS:
        import ctypes

        from gdmutant.engine import process_tree as tree

        api = tree._windows()
        job = api._kernel32.CreateJobObjectW(None, None)
        limits = api._limits()
        limits.BasicLimitInformation.LimitFlags = 0x2000 | (0x200 if limit else 0)
        limits.JobMemoryLimit = limit
        size = ctypes.sizeof(limits)
        assert api._kernel32.SetInformationJobObject(job, 9, ctypes.byref(limits), size)
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=4
        )
        assert api.assign(job, int(process._handle))
        api.resume(int(process._handle))
    else:
        import resource

        def cap():
            if limit:
                resource.setrlimit(resource.RLIMIT_AS, (limit, limit))

        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, preexec_fn=cap
        )

    def read():
        for line in process.stdout:
            lines[0] += 1
            lines[1] += len(line)
            tail.append(line[:160])

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    ended = "itself"
    while process.poll() is None:
        if not WINDOWS:
            try:
                for line in Path(f"/proc/{process.pid}/status").read_text().splitlines():
                    name, _, value = line.partition(":")
                    if name in ("VmPeak", "VmHWM", "VmData"):
                        peak[name] = max(peak.get(name, 0), int(value.split()[0]) // 1024)
            except (OSError, ValueError):
                pass
        if time.monotonic() - began > seconds:
            ended = "stopped at the probe's own time limit"
            process.kill()
            break
        time.sleep(0.05)
    code = process.wait()
    took = time.monotonic() - began
    reader.join(5)
    if WINDOWS:
        import ctypes

        got = api._limits()
        api._kernel32.QueryInformationJobObject(
            ctypes.c_void_p(job), 9, ctypes.byref(got), ctypes.sizeof(got), None
        )
        peak = {
            "job commit": got.PeakJobMemoryUsed >> 20,
            "process": got.PeakProcessMemoryUsed >> 20,
        }
        api.close(job)
    print(f"PROBE {label} limit={limit / GB:g}GB code={code} {took:.1f}s ended={ended}")
    print(f"PROBE   peak MB {peak} lines={lines[0]} bytes={lines[1]}")
    for line in list(tail) if limit else []:
        print("PROBE   |", line.decode("utf-8", "replace").rstrip())
    sys.stdout.flush()


suite = [
    "-s",
    "-d",
    "res://addons/gdUnit4/bin/GdUnitCmdTool.gd",
    "--ignoreHeadlessMode",
    "-a",
    "test",
]
run("version-like quit", ["--quit"])
run("import", ["--import"], seconds=300)
run("suite", suite, seconds=300)
run("suite capped", suite, 2 * GB, seconds=300)
run("suite capped", suite, 4 * GB, seconds=300)
for kind in ("array", "nested", "string", "dict"):
    for limit in (2 * GB, 4 * GB):
        run(f"loop {kind}", ["-s", "res://probe/loop.gd", "--", kind], limit)
