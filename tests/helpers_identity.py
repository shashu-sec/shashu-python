"""Mint sample passes from the gateway identity harness (read-only).

Imported via a subprocess so this repo's ``tests`` package does not shadow
the gateway's ``tests.identity_harness``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

_DEFAULT_ROOTS = [
    Path(os.environ["IDENTITY_HARNESS_ROOT"])
    if os.environ.get("IDENTITY_HARNESS_ROOT")
    else None,
    Path(r"D:\Trustgate\_agent\wt-identity-m2"),
    Path(r"D:\Trustgate\_agent\wt-integrate-resume"),
    Path(r"D:\Trustgate\Trustgate-ai"),
]


def _harness_root() -> Path:
    for root in _DEFAULT_ROOTS:
        if root is None:
            continue
        if (root / "tests" / "identity_harness" / "harness.py").is_file():
            return root
    raise RuntimeError("identity harness not found (set IDENTITY_HARNESS_ROOT)")


def mint_pass(profile: str, lifetime_s: int = 300) -> dict:
    root = _harness_root()
    script = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
from tests.identity_harness.harness import IdentityHarness
profile, lifetime = sys.argv[2], int(sys.argv[3])
h = IdentityHarness()
m = h.mint(profile, lifetime_s=lifetime)
print(json.dumps({"token": m.token, "iat": m.claims["iat"], "exp": m.claims["exp"]}))
"""
    proc = subprocess.run(
        [sys.executable, "-c", script, str(root), profile, str(lifetime_s)],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(proc.stdout.strip().splitlines()[-1])
