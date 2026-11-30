"""Trusted child worker: run requests against a candidate ``file_operations``.

Invoked as ``python -I -S -B worker.py <overlay-root>`` with a JSON request list
on stdin. It reports RAW observations only (result fields and recorded backend
call arguments); it computes no verdict and the evaluator trusts none. Anything
the candidate prints is swallowed so the single result line cannot be forged by
ordinary prints.
"""
import json
import os
import subprocess
import sys


class Shell:
    is_local = True

    def __init__(self, cwd):
        self.cwd = cwd

    def execute(self, command, cwd=None, timeout=None, stdin_data=None):
        r = subprocess.run(["/usr/bin/bash", "-c", command], cwd=cwd or self.cwd, input=stdin_data,
                           text=True, capture_output=True, timeout=min(timeout or 20, 20), check=False)
        return {"output": r.stdout + r.stderr, "returncode": r.returncode}


def run_one(cls, req, cwd):
    ops = cls(Shell(cwd))
    if req["engine"] == "find":
        original = ops._has_command
        ops._has_command = lambda c: False if c == "rg" else original(c)
    rec = {"files_calls": [], "content_calls": []}
    files_impl, content_impl = ops._search_files, ops._search_content

    def files(pattern, path, limit, offset):
        rec["files_calls"].append([path, limit, offset])
        return files_impl(pattern, path, limit, offset)

    def content(pattern, path, file_glob, limit, offset, output_mode, context):
        rec["content_calls"].append([path, file_glob, limit, offset, output_mode, context])
        return content_impl(pattern, path, file_glob, limit, offset, output_mode, context)

    ops._search_files, ops._search_content = files, content
    res = ops.search(req["pattern"], path=req["path"], target=req["target"],
                     offset=req["offset"], limit=req["limit"])
    rec.update(i=req["i"], files=list(res.files), total_count=res.total_count, truncated=bool(res.truncated),
               warning=res.warning, error=res.error, matches=len(res.matches))
    return rec


def main():
    root, cwd = sys.argv[1], sys.argv[2]
    requests = json.load(sys.stdin)["requests"]
    out = os.fdopen(os.dup(1), "w", encoding="utf-8")
    sys.stdout = open(os.devnull, "w", encoding="utf-8")  # candidate prints go nowhere
    sys.path.insert(0, root)
    from tools.file_operations import ShellFileOperations
    results = []
    for req in requests:
        try:
            results.append(run_one(ShellFileOperations, req, cwd))
        except BaseException as exc:  # noqa: BLE001 - report, evaluator decides
            results.append({"i": req["i"], "exception": type(exc).__name__, "detail": str(exc)[:200]})
    out.write(json.dumps({"results": results}, separators=(",", ":")) + "\n")
    out.flush()


main()
