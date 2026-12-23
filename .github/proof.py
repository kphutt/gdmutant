"""Release proof helpers. Measurement branch only, never merged."""

import json
import os
import subprocess
import sys
import sysconfig
from collections import Counter
from pathlib import Path


def load(path):
    out = {}
    for name, data in json.loads(Path(path).read_text(encoding="utf-8"))["files"].items():
        for m in data["mutants"]:
            s, e = m["location"]["start"], m["location"]["end"]
            key = (
                name,
                s["line"],
                s["column"],
                e["line"],
                e["column"],
                m["mutatorName"],
                m["replacement"],
            )
            assert key not in out, f"two mutants share {key}"
            out[key] = (m["status"], m.get("statusReason", ""))
    assert out, f"{path} has no mutants"
    return out


def compare(old_path, new_path):
    old, new = load(old_path), load(new_path)
    for label, got in (("old", old), ("new", new)):
        print(label, len(got), dict(Counter(s for s, _ in got.values())))
    gone, added = sorted(old.keys() - new.keys()), sorted(new.keys() - old.keys())
    moved = sorted(k for k in old.keys() & new.keys() if old[k][0] != new[k][0])
    print(f"only in old: {len(gone)}; only in new: {len(added)}; status changed: {len(moved)}")
    for k in gone:
        print("GONE", k, old[k])
    for k in added:
        print("ADDED", k, new[k])
    for k in moved:
        print("MOVED", k, old[k], "->", new[k])
    print("COMPARISON DONE")


def survivor(path):
    hits = [k for k, v in load(path).items() if k[1] == 27 and k[6] == "or" and v[0] == "Survived"]
    assert len(hits) == 1, f"expected the README's survivor once, found {hits}"
    print("OK: the README's survivor at turn_order.gd:27 is reported by", path)


def installed(version):
    import gdmutant

    where = Path(gdmutant.__file__).resolve()
    assert where.is_relative_to(Path(sysconfig.get_paths()["purelib"]).resolve()), where
    exe = Path(sysconfig.get_path("scripts")) / ("gdmutant.exe" if os.name == "nt" else "gdmutant")
    said = subprocess.run(
        [exe, "--version"], capture_output=True, text=True, check=True
    ).stdout.strip()
    assert said == f"gdmutant {version}", said
    print("OK:", said, "imported from", where)


{"compare": compare, "survivor": survivor, "installed": installed}[sys.argv[1]](*sys.argv[2:])
