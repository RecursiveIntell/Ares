# Specialist hard gates

Per-profile `pre_tool_call` deny rules for the Ares specialist roster, enforced
through a shell hook configured fail-closed. A rule written here blocks a tool
call at dispatch; it is not an instruction in a role prompt.

## What this is

Each specialist profile is configured with its own session-gate journal and a
`pre_tool_call` hook whose store environment points at that journal. The
intended scope is per-profile: a rule in state `global` is global for that
profile. The evidence in this repository covers the stated tests and witnesses;
it does not establish isolation in every runtime configuration.

`specialist-gates.json` is generated from the installed journals and records
their declared rules. It describes the reported configuration, not a proof that
every rule is enforced in every runtime situation.

## Layout

```
session-gates/
  specialist-gates.json        declarative policy (10 profiles, 28 rules)
  install_specialist_gates.py  dry-run-by-default installer
  runtime/
    session-gates/             engine: journal, fold, promotion, tests
    agent-hooks/               guard + fail-closed launcher
```

`runtime/` mirrors the runtime layout (`~/.ares/session-gates`,
`~/.ares/agent-hooks`) so the guard's sibling import resolves unchanged.

## Enforcement model

| Layer | What it does |
|---|---|
| `pre_tool_call` hook | Configured to inspect tool calls and return a `block` decision. |
| `fail_closed: true` | Configured so a crashed, timed-out, or malformed hook blocks instead of allowing. |
| `SESSION_GATES_RULES` | Points the guard at the profile's own journal. |
| Tool coverage | Deny by exact tool name, and by argument regex (e.g. `git push`, `curl`, `rm -rf`, absolute-path writes). |
| Global state | Reachable only through two digest-bound confirmations at least 60 s apart. |

The launcher is designed to map abnormal outcomes to exit 2, including an import
error before `main()` runs. The evidence in this repository covers the engine's
journal/fold/promotion tests and the dispatcher witnesses listed below; it does
not establish behaviour for every tool call or every abnormal launcher outcome.

On the operator host, read-only tools were deliberately left outside the root
hook matcher so a broken guard does not lock the operator out of reading the
repair instructions. That is a local configuration choice, not part of this
artifact.

## Install

`python3 install_specialist_gates.py` is a dry run; `--apply` writes journals and
hooks. The installer is idempotent: existing rule ids and an existing hook block
are skipped. It backs up each `config.yaml` before editing and never promotes a
rule to global; it prints the promotion commands.

## Verify

```bash
# Per profile: is the hook registered, allowlisted, and healthy?
HERMES_HOME=~/.ares/profiles/<profile> python -m hermes_cli.main hooks doctor

# Does a covered tool block?
HERMES_HOME=~/.ares/profiles/<profile> python -m hermes_cli.main hooks test \
  pre_tool_call --for-tool write_file --payload-file /tmp/p.json
```

`hermes` (the wrapper) forces `HERMES_HOME=~/.ares`; use the module invocation
above when checking a specific profile.

## Rollback

- Remove the profile's `hooks:` block: the gate stops firing.
- Revoke a rule: two content-bound revocations (`revoke:<digest>`), same 60 s gap.
- Restore the `config.yaml.bak-gates-*` backup written by the installer.

## What this does not enforce

- **Reasoning correctness.** A wall can refuse an effect; it cannot stop a
  fabricated estimate, an unsupported score interpretation, or a mechanism claim
  inferred from output. Those need output-contract validation and independent
  verification.
- **Arbitrary code.** A profile that keeps `execute_code` or `terminal` can
  perform effects those tools allow. Argument matchers narrow the path; they do
  not sandbox the interpreter.
- **Heuristic matchers.** A browser-action regex such as `click|submit` is a
  deterrent, not a proof. Removing the browser toolset is the only complete wall.
- **Tamper resistance.** The promotion actor is an unauthenticated CLI string;
  the gate prevents accidental promotion, not a local attacker who can write the
  journal.

## Evidence reported for this change

- Root test `tests/skills/test_specialist_gates_skill.py`: 8 passed.
- Vendored engine tests: 68 passed.
- `ruff check` on the added paths: clean.
- Operator host, outside CI: `hooks doctor` healthy on 10 profiles; 30 synthetic
  dispatcher witnesses (allow and block, including matcher cases); one real
  one-shot `write_file` refused with the rule id in the error.

These cover the reported cases. Universal enforcement, launcher failure modes,
and runtime isolation were not tested here.
