# Ares attention: local review inbox

The local attention tick joins the existing event receipt/cursor store, Watch matcher and wake policy. Given a bounded metadata page, it commits the cursor and any mandatory review records in one SessionDB transaction. A failed write commits neither. A duplicate page returns its stored review references rather than re-running old data under new Watches. A duplicate event with the same match in a stream reuses its review. Distinct gap pages are retained as distinct observations; this is not a notification deduplication policy.

A complete batch with no matches records no review. Incomplete coverage records a gap and retains the previous opaque cursor token. Neither the cursor token nor provider payloads are printed by the CLI. Review entries are historical observations, not authorizations; a future delivery worker would need to check active Watch and recipient scope again.

Use an existing **disposable** SessionDB, with the WorkItem and Watch set up through the existing SessionDB methods. Supply a local JSON serialization of `PageRequestV1.to_dict()`, bounded to 1 MiB. The module has no provider, model, notifications, or worker loop.

```sh
python -m ares_runtime.attention --db ./fixture.db tick --page ./page.json
python -m ares_runtime.attention --db ./fixture.db inbox \
  --provider synthetic --account acct-a --stream inbox
```

The inbox is per stream. When paginating use the response's `next_after`; it is a lexical review ID, not a snapshot or a delivery checkpoint. Review records share SessionDB's retention model and are capped; reaching the cap refuses the whole write rather than advancing the cursor. A page already accepted via the lower-level cursor-only API cannot be retroactively supervised by replay, because its original Watch view is unknown.

Not included: scheduling, a live source adapter and real coverage evidence, UI, delivery acknowledgement, retention/compaction policy, or worker dispatch. No model calls are made on either quiet or review paths.

## Read one exact GitHub CI run

The opt-in `github-ci` command is a one-shot read, not a background service.
Select the repository, PR, exact 40-character PR head, numeric workflow ID,
and numeric run ID. A private repository can use an existing `GH_TOKEN` with
read access to pull requests and Actions. No token is needed for public reads
within GitHub's unauthenticated limits. The command never puts the token or
provider response body in the review. It will not follow redirects.

```sh
python -m ares_runtime.attention --db ./fixture.db github-ci \
  --repository OWNER/REPO --pr PR_NUMBER --head EXACT_HEAD_SHA \
  --workflow-id WORKFLOW_ID --run-id RUN_ID
```

Configure the existing WorkItem/Watch with provider `github`, repository in
lowercase as the account, object type `actions_run`, event type
`github_actions_completed`, and facts `pr`, `head`, `workflow`, and `run` set
to the exact selection. First valid observation establishes a baseline without
a retrospective wake. A terminal transition can match once per attempt.
Known-terminal repetitions neither advance the cursor nor re-enqueue. A new
attempt after a known terminal state can match again. If an attempt is missed
or the GitHub response is incomplete or inconsistent, a gap is recorded
without advancing the prior cursor. Persistent gaps that cannot be closed
require explicit reconciliation; the command does not silently rebaseline.
A closed PR or changed head is not retargeted.

The recorded time is when this poll first observed the terminal state. The
conclusion refers to the selected workflow, not merge eligibility or the
applicable branch-required checks. No logs or job-level coverage are queried.
This command reads GitHub only when invoked and never sends notifications.
For endpoint semantics, see the [GitHub Actions REST documentation](https://docs.github.com/en/rest/actions/workflow-runs).

## Stage one local CI notice

For a **disposable** local database, opt in before the first poll, while the run is still pending.
The existing Watch must match the same PR, head, workflow and run, and both
revisions must be current. Replace the example names, revisions and selectors
with the exact local records:

```sh
python -m ares_runtime.attention --db ./fixture.db github-ci-arm \
  --repository OWNER/REPO --pr PR_NUMBER --head EXACT_HEAD_SHA \
  --workflow-id WORKFLOW_ID --run-id RUN_ID \
  --watch-id ci-watch --watch-revision 1 \
  --work-item-id ci-work --work-item-revision 1 --recipient-id local-owner

python -m ares_runtime.attention --db ./fixture.db github-ci \
  --repository OWNER/REPO --pr PR_NUMBER --head EXACT_HEAD_SHA \
  --workflow-id WORKFLOW_ID --run-id RUN_ID

python -m ares_runtime.attention --db ./fixture.db github-ci-notice \
  --repository OWNER/REPO --pr PR_NUMBER --head EXACT_HEAD_SHA \
  --workflow-id WORKFLOW_ID --run-id RUN_ID
```

Only a stream with no cursor can be armed. Once armed, the exact GitHub
adapter owns that stream; local uploaded pages cannot advance its cursor.
Existing opt-ins cannot be retargeted or replaced. Pausing or changing the
WorkItem or Watch revision prevents new staging under the old opt-in.
Only an unambiguous new match stages the first local notice in that exact
stream; past reviews, missing coverage, and uploaded `tick` pages never
stage one. The notice and review commit together with the cursor, so the
notice remains readable after a restart even if the next poll is quiet.
The stored digest binds the observed event metadata, not the bytes of a
future rendered message. The recipient is just a local label, not a delivery
address. Reading an existing notice does not authorize dispatch. Staging itself does not contact a destination.

## Write to a local notice journal

For an end-to-end **local** test, explicitly initialize a separate SQLite
journal for the armed recipient label. This does not modify an existing
unrecognized database. Keep the returned journal ID; a renamed or recreated
file is not accepted unless its stored identity matches the selected ID.

```sh
python -m ares_runtime.attention --db ./fixture.db journal-init \
  --journal ./notice-journal.db --recipient-id local-owner

python -m ares_runtime.attention --db ./fixture.db github-ci-deliver-local \
  --repository OWNER/REPO --pr PR_NUMBER --head EXACT_HEAD_SHA \
  --workflow-id WORKFLOW_ID --run-id RUN_ID \
  --journal ./notice-journal.db --journal-id JOURNAL_ID --recipient-id local-owner
```

The one-shot command checks the current PR and exact terminal run/attempt,
then claims one immutable attempt under the current Watch and WorkItem
revisions. GitHub checks are observations immediately before the local claim,
not an atomic lock on GitHub. The attempt binds its recipient, journal, notice,
and the hash of the locally rendered message. The journal stores a receipt
independently from SessionDB. Use `github-ci-notice` to inspect the notice and
the attempt state.

`sink_accepted` means the local journal has a matching commit receipt, not
that a person read an alert. A lost reply or process failure may leave the
attempt `in_flight` or `unknown`. Running the same command against the same
journal looks for its receipt without starting a second attempt. A missing
receipt is not permission to resend, reroute, or fall back to another
destination. This does not install a scheduler or send to any external
channel.

## Run a bounded local supervisor

After explicitly arming the fresh target and initializing the local journal,
run the same fixed selectors in a foreground process:

```sh
python -m ares_runtime.attention --db ./fixture.db github-ci-loop-local \
  --repository OWNER/REPO --pr PR_NUMBER --head EXACT_HEAD_SHA \
  --workflow-id WORKFLOW_ID --run-id RUN_ID \
  --journal ./notice-journal.db --journal-id JOURNAL_ID --recipient-id local-owner \
  --deadline-ms UTC_UNIX_EPOCH_MILLISECONDS --interval-ms 10000 --max-cycles 18
```

The absolute deadline must be within 24 hours of the first run; the interval
is 1 second to 1 hour, with 1–360 reserved cycles. Each cycle can make up to
six read-only GitHub requests: three to observe the PR/run and up to three
to verify a pending result before claiming delivery. Waiting and settling a
previous attempt locally make no provider requests. Restart with the same
arguments: reservations are charged before polling and a lost process does
not reset the budget. A changed plan for that exact stream is refused.

Run only one supervised loop per session database on a trusted local file
system. A second loop returns `LOCAL_WORKER_ALREADY_RUNNING` before opening
the database or charging a cycle. The empty `<database>.attention-worker.lock`
file is a persistent lock location, not a PID or a sign the process is running.
Do not delete it or move, replace, or restore the database while a worker is
running. The OS releases ownership when the process exits. Keep the journal
at its own path. One-shot commands are not covered by the supervisor lock.

A deadline prevents starting new requests and ignores replies that arrive
after it; this is not a process kill timer for a request already in flight.
A claimed local effect may still settle. The loop stops on an accepted or
unknown attempt, inactive Watch, changed head, or exhausted window/budget.
It reports the last observed source state separately from why it stopped.
No scheduler is installed and no external message is sent.

The supervised loop checks the exact armed Watch and WorkItem around each
provider read. A pause, cancellation, expiry, or revision change detected
at that boundary stops further reads and discards the just-returned reply.
An already-issued request cannot be recalled; there is no atomic lock
between local authorization and remote dispatch. Checking does not reserve
another cycle. Previously committed local receipts remain available for
reconciliation without another provider request or a fresh send.
