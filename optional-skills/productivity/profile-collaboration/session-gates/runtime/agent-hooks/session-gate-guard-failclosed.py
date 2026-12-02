#!/usr/bin/env python3
"""Fail-closed launcher for session-gate-guard.py.

The runtime ignores a pre_tool_call hook that exits non-zero with empty stdout
(it only logs a warning), so an uncaught error inside the guard - including an
ImportError or SyntaxError raised before main() runs - would silently ALLOW the
tool call. This launcher runs the audited guard UNCHANGED (sibling file) and maps
every abnormal outcome to exit code 2, which the runtime treats as a block.

  guard exits 0 (stdout passed through)  -> exit 0
  guard exits 2                          -> exit 2
  guard exits anything else, or raises   -> exit 2 with a stderr reason
"""
from __future__ import annotations

import runpy
import sys
from pathlib import Path

GUARD = Path(__file__).resolve().parent / "session-gate-guard.py"


def _block(reason: str) -> "SystemExit":
    print(f"session-gate-guard failed closed: {reason}", file=sys.stderr)
    return SystemExit(2)


def main() -> None:
    try:
        runpy.run_path(str(GUARD), run_name="__main__")
    except SystemExit as exc:
        code = exc.code
        if code in (None, 0):
            raise SystemExit(0)
        if code == 2:
            raise SystemExit(2)
        raise _block(f"guard exited with {code!r}")
    except BaseException as exc:  # includes SyntaxError / ImportError / KeyboardInterrupt
        raise _block(type(exc).__name__)
    raise SystemExit(0)


if __name__ == "__main__":
    main()
