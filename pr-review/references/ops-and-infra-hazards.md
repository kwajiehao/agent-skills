# Ops, Shell, and Infra Hazards

Load when the diff touches shell scripts, Ansible/config management, deploys,
CI/workflows, auth/secrets, telemetry/monitors, or operator runbooks. Skip for
pure application or ML diffs.

## Ordering, convergence, and live state

- Guards, lookups, readiness checks, and consumer/routing updates must run
  before stopping, deleting, overwriting, or exposing new state.
- Trace a stop between every write, stage, or delete and its reload, restart,
  upgrade, or verification.
- Flag steps gated on "did this run change the file?" that skip convergence on
  retry, repeat runs from a fresh checkout that regenerate live credentials, and
  rollbacks that leave retired protections deleted or existing sessions
  un-reverted.
- **Rollback & omitted-input safety:** For config toggles or migrations, trace
  (1) reverting the toggle (`true → false`) *after* forward cleanup has already
  run, and (2) running without optional flags/vars (destructive disable/teardown
  paths must fail closed rather than defaulting to uninstall).
- Check that verification inspects **live/loaded runtime state** rather than
  on-disk artifacts, stale state from an earlier process, or partial startup
  before the first full cycle succeeds.
- **Shared-path idempotency & CI step conditions:** When adding a writer to a
  shared directory or config file, check existing writers' existence guards so
  creating the path early cannot make a retry skip setup. In multi-step
  workflows, trace step failure before and after side effects across downstream
  conditions (`success()` vs. `!cancelled()`) and retries.

## False-green paths and boundary drift

- Check how a failing, partial, or no-op path can still exit 0 or report
  healthy: empty target/host/file sets after filtering, shell constructs that
  defeat `set -e` (e.g., the left side of `&&`), summaries scanning outputs
  instead of planned inputs, dry-run/check modes failing on fresh hosts, and
  cursors/checkpoints advancing before all outputs persist.
- Probe numeric, time, and size boundaries: `[start, end)` inclusivity, rounding
  direction, zero/negative/non-finite inputs, counter resets, aggregate vs.
  per-item limits, hardcoded dates/counts that drift, and batch sizes exceeding
  target counts.

## Shared surfaces and byte stability

- Whenever the diff touches a shared template, default variable, inventory
  group, assertion, or config schema, check every caller, inventory, backend,
  and mode that inherits it—including disabled/default paths (byte stability
  where unchanged bytes avoid restarts), alternative backends, special stateful
  nodes, mixed-version windows, and symmetric paths (e.g., local vs. peer).
- Flag split sources of truth where two config lists or checks govern the same
  invariant.

## Security, secrets, and protection gates

- Inspect every task, command, log, diff, verbose path, and temp file touching
  secrets for leakage (`no_log`/`diff: false`, `0600`/`0640` secret files, and
  `mktemp` cleanup traps on shared hosts).
- Newly exposed endpoints/ports must require TLS/auth before binaries shipping
  them can deploy.
- Least-privilege RBAC/policies/trust boundaries must match actual commands and
  peers (not a broader test role); policy/grant settings must pair with
  enforcement and revocation.
- Flag any edit that weakens review, ownership, checksum, or security gates
  (e.g., `CODEOWNERS` last-match-wins overrides or docs bypassing wrapper
  checks).
- For CI `workflow_dispatch` or scheduled jobs holding privileged secrets, keep
  secrets in protected-branch environments (avoiding unpinned package installs in
  secret-bearing steps), and keep privileged credentials off shared multi-tenant
  hosts when CI or a control plane can push read-only data instead.
- For root/`sudo` operations touching untrusted or world-writable paths: enforce
  symlink/mount/hardlink safety (`O_NOFOLLOW`, ancestor ownership, regular-file
  and `st_nlink == 1` checks), preserve SSH host-key verification and bounded
  timeouts below caller deadlines, and never trust user-mutable metadata or
  ambient env as identity proof.

## Runbooks, docs, and analytical claims

- Step through runbooks and operator procedures in execution order for
  chicken-and-egg prerequisites, missing steps, wrong execution identity, or
  premature alert suppression.
- Verify documented commands, flags, outputs, warm-up windows, rollback, and
  re-add steps match the code.
- Check deleted docs for dropped safety warnings, grep companion docs and
  enumerations for stale lists, and verify analytical claims against upstream
  data caveats and discretization effects.
