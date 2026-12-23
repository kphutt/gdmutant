"""GM-24 measurement: does Godot's piped output arrive as it is printed, or in blocks?

Runs a tiny Godot project headless with its output piped. Its script prints the time, waits two
seconds and prints the time again, with `print` and then with `printraw`. Each chunk's arrival is
logged against the times printed in it. Everything goes to stderr, which the job log keeps.
"""

import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

SCRIPT = """extends SceneTree

func _init() -> void:
	print("AT print %.3f" % Time.get_unix_time_from_system())
	OS.delay_msec(2000)
	print("AT print %.3f" % Time.get_unix_time_from_system())
	OS.delay_msec(2000)
	printraw("AT printraw %.3f\\n" % Time.get_unix_time_from_system())
	OS.delay_msec(2000)
	printraw("AT printraw %.3f\\n" % Time.get_unix_time_from_system())
	OS.delay_msec(2000)
	quit()
"""
OFF = "run/flush_stdout_on_print=false\nrun/flush_stdout_on_print.debug=false\n"


def log(text: str) -> None:
    print(f"GM24 probe {text}", file=sys.stderr, flush=True)


def read(name: str, setting: str, pipe: int) -> None:
    while chunk := os.read(pipe, 65536):
        now = time.time()
        printed = re.findall(r"AT (\w+) ([0-9.]+)", chunk.decode("utf-8", "replace"))
        for how, at in printed:
            log(f"{setting} {name} {how} arrived {now - float(at):.3f} s after it was printed")
        log(f"{setting} {name} chunk of {len(chunk)} bytes holding {len(printed)} of the 4 prints")


def probe(setting: str, lines: str) -> None:
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        (root / "project.godot").write_text(
            f'config_version=5\n\n[application]\n\nconfig/name="probe"\n{lines}', encoding="utf-8"
        )
        (root / "probe.gd").write_text(SCRIPT, encoding="utf-8")
        process = subprocess.Popen(
            ["godot", "--headless", "--path", folder, "--script", "res://probe.gd"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        assert process.stdout is not None and process.stderr is not None
        threads = [
            threading.Thread(target=read, args=(name, setting, pipe.fileno()))
            for name, pipe in (("stdout", process.stdout), ("stderr", process.stderr))
        ]
        for thread in threads:
            thread.start()
        try:
            code: int | str = process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            process.kill()
            code = "stopped after 60 s"
        for thread in threads:
            thread.join()
        log(f"{setting} exit {code}")


def main() -> None:
    probe("default-flush", "")
    probe("flush-off", OFF)


if __name__ == "__main__":
    main()
