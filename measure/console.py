"""Windows only: run one command in this process's console, and press a key in it when told to."""

import ctypes
import json
import signal
import subprocess
import sys
import time
from pathlib import Path

plan = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.SetConsoleCtrlHandler(None, False)  # a parent may have turned Ctrl-C off
with open(plan["log"], "wb") as out:
    child = subprocess.Popen(plan["argv"], cwd=plan["cwd"], stdout=out, stderr=out)
    for each in (signal.SIGINT, signal.SIGBREAK):
        signal.signal(each, signal.SIG_IGN)
    while not Path(plan["go"]).exists() and child.poll() is None:
        time.sleep(0.02)
    for _ in range(plan["times"]):
        if not kernel32.GenerateConsoleCtrlEvent(0 if plan["key"] == "c" else 1, 0):
            out.write(f"no key: {ctypes.get_last_error()}\n".encode())
        time.sleep(0.03)
    code = child.wait()
Path(plan["ended"]).write_text(str(code), encoding="utf-8")
