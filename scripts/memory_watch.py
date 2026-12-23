"""GM-169 probe: print free memory and the largest Godot, and stop Godot before the runner dies."""

import os
import signal
import time
from pathlib import Path

LOW_KB = 1_500_000


def godots():
    found = []
    for folder in Path("/proc").iterdir():
        if not folder.name.isdigit():
            continue
        try:
            if "godot" not in (folder / "comm").read_text().lower():
                continue
            status = dict(
                line.split(":", 1) for line in (folder / "status").read_text().splitlines()
            )
            found.append((int(status.get("VmRSS", "0 kB").split()[0]), int(folder.name)))
        except (OSError, ValueError):
            continue
    return sorted(found, reverse=True)


last = 0.0
while True:
    memory = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
    free = int(memory["MemAvailable"].split()[0])
    swap = int(memory["SwapFree"].split()[0])
    running = godots()
    largest = running[0][0] if running else 0
    now = time.time()
    if now - last >= 5 or largest > 2_000_000:
        stamp = time.strftime("%H:%M:%S")
        print(
            f"MEM {stamp} free {free // 1024} MB swap {swap // 1024} MB godot {largest // 1024} MB",
            flush=True,
        )
        last = now
    if free < LOW_KB and running:
        print(f"MEM LOW: stopping Godot {running[0][1]} at {largest // 1024} MB", flush=True)
        os.kill(running[0][1], signal.SIGKILL)
    time.sleep(0.5)
