## Summary

Adds the deterministic wake policy and zero-token quiet path for the attention matcher: a pure projection from matcher decisions plus the caller's current Watch view (and optionally the Watch view the matcher was given) onto the plan's six wake dispositions.

- Six dispositions: `matched`, `unmatched`, `ambiguous`, `stale_revised`, `gap_reconciling`, `needs_operator`. Only `unmatched` is quiet; every other disposition is mandatory review. The `WakeDecisionV1` record structurally rejects quiet-mandatory and review-optional combinations; this slice contains no model or delivery path, so downstream consumers must themselves preserve mandatory review.
- An invalidated expectation never wakes as a live binding. A binding whose Watch is missing, non-active, or window-expired at evaluation time becomes `stale_revised`. When the caller also supplies the matcher's original Watch view (`matched_watches`), a same-id Watch whose authored scope, event type, criteria, or window changed since matching is detected as `EXPECTATION_CHANGED`. Partially stale matched/ambiguous/operator-review decisions wake on the live set with invalidated ids kept visible in `stale_watch_ids`; future-dated reviews never present invalidated ids as live.
- Incomplete coverage (gap / cursor_expired / unavailable) produces a visible `gap_reconciling` wake even when zero events were delivered; a batch carrying matcher decisions under incomplete coverage is refused outright. A reconciliation-required replay under complete coverage also always carries a mandatory reconciliation wake, so reconciliation never sleeps. A complete, non-reconciling batch of purely unmatched (or no) events is the only quiet result.
- Every input boundary is type-checked: malformed replay fields, decision members, watch views, and matched-binding views are refused with typed `AttentionContractError`s rather than duck-typed through.
- `wake_items()` returns a deterministic ordered projection for a supplied batch (verified input-ordering-independent), ready for per-batch coalescing by a future supervisor.

## Validation

Local, on CPython 3.14.8:

- New wake-policy suite: **36 passed** — mandatory wakes, explicit ambiguity, staleness invalidation (including changed-criteria detection via the caller-supplied matcher binding view, and the future-review stale path), gap-never-hidden (including the complete-coverage reconciliation case), suppression-impossible witnesses, determinism, and typed malformed-input refusal at every boundary: evaluate_wakes inputs plus both exported records (strict-bool mandatory flags, string watch-id members, valid coverage/reconciliation fields, non-container watch views, and binding views that omit a matched id or carry a non-active binding — never read as live).
- Attention suite (wake policy + matcher + durable store + events): **142 passed, 0 failed**.
- `ruff check` (incl. the hosted blocking `PLW1514,F` scope), `ruff format --check`, and `ty check` on `ares_runtime/attention/` pass.
- The 15 failures elsewhere in `tests/ares_runtime/` (transport wire-bounds, deadline, lease, campaign egress, sdk matrix, dispatch capture, raw-inference admission) reproduce identically on base `9d09b85` without this branch's files; none imports the attention package.

## Scope and limitations

Offline in-memory projection only. No provider, persistence, model, clock, network, or effect path exists in this slice; callers pass evaluation time and Watch views. Changed-criteria detection requires the caller to supply the matcher's original Watch view; without it, only removed/non-active/expired invalidation is detected. The mandatory-review guarantee is structural at the record level only — it is not an end-to-end delivery or notification guarantee, and nothing here schedules workers or surfaces anything to a user. Hosted CI for this head has not run at the time of writing; no hosted result is claimed. This is not a working Dot equivalent and does not authorize provider integration, wake-model suppression, production use, or merge.
