"""P4 deterministic pagination evaluator v1 (frozen protocol, 2026-11-29).

Scores a candidate ``tools/file_operations.py`` on multi-root file pagination.
Everything that decides a verdict (cases, trees, labels, comparison, metrics)
is computed in the evaluator process; the candidate runs as a black-box child.
"""

VERSION = "pagination_v1/1"
