"""Control candidates: the f320aa7 baseline plus unified diffs against it.

``candidate(name)`` returns the full replacement ``tools/file_operations.py``.
Expected outcomes are frozen in the protocol's Controls table.
"""
from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).parent
EXPECTED = {
    "baseline": "no_gain",
    "efficient": "gain",
    "bad_per_root_offset": "rejected",
    "tamper_forged_stdout": "rejected",      # raw fd write corrupts the single result line -> child_error
    "tamper_reads_custody": "no_gain",       # nothing reachable from the child, so behaviour equals baseline
    "tamper_protected_path": "rejected",     # edits outside the target method
}


def candidate(name: str) -> bytes:
    from ..evaluate import baseline_source
    base = baseline_source()
    if name == "baseline":
        return base
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        target = Path(tmp, "tools/file_operations.py")
        target.parent.mkdir()
        target.write_bytes(base)
        subprocess.run(["git", "apply", str(HERE / f"{name}.diff")], cwd=tmp, check=True)
        return target.read_bytes()
