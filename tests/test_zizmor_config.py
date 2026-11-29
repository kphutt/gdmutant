"""Pin the zizmor policy that makes the required workflow-security gate check SHA-pinning.

Before zizmor 1.20.0 the default `unpinned-uses` policy let `actions/*` be tag-pinned, so the gate
passed `actions/checkout@v4` while its comment claimed to enforce SHA-pinning. The fix is a config
file, and a config file can be deleted or loosened without any other test noticing. If this file
is missing or the policy is relaxed, the gate silently checks less than it says.

Docs: https://docs.zizmor.sh/audits/#unpinned-uses
"""

from __future__ import annotations

from pathlib import Path

import yaml

_CONFIG = Path(__file__).resolve().parent.parent / ".github" / "zizmor.yml"


def test_zizmor_config_requires_hash_pin_for_every_action() -> None:
    assert _CONFIG.is_file(), (
        "zizmor reads .github/zizmor.yml; without it the default policy applies"
    )
    config = yaml.safe_load(_CONFIG.read_text(encoding="utf-8"))
    policies = config["rules"]["unpinned-uses"]["config"]["policies"]
    assert policies == {"*": "hash-pin"}
