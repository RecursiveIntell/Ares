"""Run a candidate ``file_operations.py`` as a black-box subprocess.

v1 isolation: temp overlay tree (trusted support files, the worker and the
candidate), cleared environment, ``python -I -S -B``, wall timeout, capped
stdout, and a bubblewrap PID namespace with a private /proc and the operator's
~/.ares (which holds evaluator custody) masked. Resource limits and network
isolation come from the Forge launcher integration (P7).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

WORKER = Path(__file__).with_name("worker.py")
ARES_ROOT = Path(__file__).resolve().parents[3]
SUPPORT_FILES = ("tools/__init__.py", "tools/binary_extensions.py", "agent/__init__.py",
                 "agent/file_safety.py", "agent/jiter_preload.py")
# Trusted stand-in for tools/environments/local.py, whose real module drags in
# the whole Hermes stack. On Linux the real _bash_safe_path/_msys_to_windows_path are identities.
ENV_SHIM = '"""Evaluator shim: POSIX behaviour of tools.environments.local."""\n_IS_WINDOWS = False\n\n\ndef _bash_safe_path(path):\n    return path\n\n\ndef _msys_to_windows_path(path):\n    return path\n'
STDOUT_CAP = 8 * 1024 * 1024
DEFAULT_TIMEOUT_S = 600


class ChildError(Exception):
    """The child failed, timed out, or produced output that is not exactly one result line."""


def child_env() -> dict[str, str]:
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": "/tmp", "TMPDIR": "/tmp"}


BWRAP = "/usr/bin/bwrap"
# Directories the child must never see, whatever path the evaluator was invoked with:
# the evaluator custody root and the rest of the operator's Ares home.
HIDDEN = (str(Path.home() / ".ares"),)


def child_python() -> str:
    """The real interpreter behind the evaluator's own ``sys.executable``.

    A venv's ``python`` is a symlink; resolving it gives the base interpreter,
    which must lie outside every masked directory (the Ares runtime venv sits
    inside ~/.ares, its base interpreter does not).
    """
    real = os.path.realpath(sys.executable)
    if any(real == h or real.startswith(h.rstrip("/") + "/") for h in HIDDEN):
        raise ChildError("the evaluator's interpreter lives inside a masked directory")
    return real


def child_argv(overlay: Path, workdir: Path) -> list[str]:
    # The worker is copied into the overlay, so nothing under a hidden path is needed.
    return [child_python(), "-I", "-S", "-B", str(overlay / "_p4_worker.py"), str(overlay), str(workdir)]


def sandboxed_argv(overlay: Path, workdir: Path, trees: Path) -> list[str]:
    """Wrap the child in its own PID namespace with a private /proc.

    The evaluator's command line can name the custody directory (``--custody``);
    without a private /proc a same-user child could read it from
    ``/proc/<ppid>/cmdline``. In its own namespace the child sees only its own
    processes, the custody root and the operator's ~/.ares are masked with an
    empty tmpfs, and the trees and overlay are the only writable paths.
    """
    if not os.access(BWRAP, os.X_OK):
        raise ChildError("bubblewrap is required to isolate the candidate")
    argv = [BWRAP, "--die-with-parent", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
            "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
    for path in HIDDEN:
        if os.path.isdir(path):
            argv += ["--tmpfs", path]
    for path in (overlay.parent, trees):
        argv += ["--bind", str(path), str(path)]
    argv += ["--chdir", str(workdir), "--clearenv"]
    for key, value in child_env().items():
        argv += ["--setenv", key, value]
    return argv + ["--"] + child_argv(overlay, workdir)


def run_candidate(candidate_source: bytes, requests: list[dict], *, trees: Path,
                  timeout_s: int = DEFAULT_TIMEOUT_S) -> list[dict]:
    """Return the child's raw per-request observations (never a verdict)."""
    with tempfile.TemporaryDirectory(prefix="p4-child-", dir="/tmp") as tmp:
        overlay, workdir = Path(tmp, "ares"), Path(tmp, "work")
        for rel in SUPPORT_FILES:
            (overlay / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ARES_ROOT / rel, overlay / rel)
        (overlay / "tools/environments").mkdir()
        (overlay / "tools/environments/__init__.py").write_text("", encoding="utf-8")
        (overlay / "tools/environments/local.py").write_text(ENV_SHIM, encoding="utf-8")
        (overlay / "tools/file_operations.py").write_bytes(candidate_source)
        shutil.copyfile(WORKER, overlay / "_p4_worker.py")
        workdir.mkdir()
        stdin_path = Path(tmp, "stdin.json")
        stdin_path.write_text(json.dumps({"requests": requests}), encoding="utf-8")
        with open(stdin_path, "rb") as stdin:
            proc = subprocess.Popen(sandboxed_argv(overlay, workdir, trees), stdin=stdin,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=workdir,
                                    env=child_env(), start_new_session=True)
            timer = threading.Timer(timeout_s, lambda: _kill(proc))
            timer.start()
            try:
                data = proc.stdout.read(STDOUT_CAP + 1)
                if len(data) > STDOUT_CAP:
                    _kill(proc)
                    raise ChildError("child stdout exceeded cap")
                code = proc.wait()
            finally:
                timer.cancel()
                _kill(proc)
        if code != 0:
            raise ChildError(f"child exited with status {code}")
    return _parse(data, expected=[r["i"] for r in requests])


def _kill(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, 9)
    except (ProcessLookupError, PermissionError):
        pass


def _parse(data: bytes, expected: list[int]) -> list[dict]:
    lines = data.decode("utf-8", "replace").splitlines()
    if len(lines) != 1:
        raise ChildError("child stdout is not exactly one result line")
    try:
        obj = json.loads(lines[0])
    except ValueError as exc:
        raise ChildError("child result line is not JSON") from exc
    results = obj.get("results") if isinstance(obj, dict) and set(obj) == {"results"} else None
    if not isinstance(results, list) or [r.get("i") if isinstance(r, dict) else None for r in results] != expected:
        raise ChildError("child result does not match the requests")
    return results
