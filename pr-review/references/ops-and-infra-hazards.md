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
- **Mandatory rollback & omitted-flag trace:** For any Ansible/config toggle or
  migration, explicitly trace (1) reverting the toggle (`true → false`) *after*
  forward cleanup has run (e.g., deleting a local `/etc/passwd` shadow must not
  make `ansible.builtin.user` / `usermod` fail before revoking grants or
  restoring safe config), and (2) running the playbook with the toggle omitted
  (destructive disable/uninstall paths must `assert: <var> is defined` rather
  than defaulting to uninstall).
- Check that verification inspects **live/loaded runtime state** rather than
  on-disk artifacts, stale state from an earlier process, or partial startup
  before the first full cycle succeeds.

## False-green paths and boundary drift

- Check how a failing, partial, or no-op path can still exit 0 or report
  healthy: empty target/host/file sets after filtering, comment-only inputs,
  shell constructs that defeat `set -e` (e.g., the left side of `&&`), summaries
  scanning outputs instead of planned inputs, dry-run/check modes failing on
  fresh hosts, and split-sink writes that advance baselines or drop original
  event timestamps before all outputs persist.
- Probe numeric, time, and size boundaries: `[start, end)` inclusivity, rounding
  direction, zero/negative/non-finite inputs, equal-value counter resets (not
  only smaller readings), aggregate vs. per-item limits, hardcoded dates/counts
  that drift, and loop/batch sizes exceeding target counts.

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
  secrets or secret-bearing configs for leakage (`no_log`/`diff: false`,
  `mktemp` plus cleanup trap on shared hosts).
- When config-management code reads back and parses a rendered config file or
  suppresses `diff` on non-secret config to preserve secrets across reapplies,
  check sibling tasks in the same directory for a dedicated secret-file
  precedent (`0640`/`0600` file written only when supplied).
- Newly exposed endpoints/ports must require TLS/auth before binaries shipping
  them can deploy.
- Least-privilege RBAC/policies/trust boundaries must match actual commands and
  peers (not a broader test role); policy/grant settings must pair with
  enforcement and revocation.
- Flag any edit that weakens review, ownership, checksum, or security gates
  (e.g., `CODEOWNERS` last-match-wins overrides or docs bypassing wrapper
  checks).
- For GitHub Actions `workflow_dispatch` or scheduled jobs holding privileged
  secrets, verify secrets live in `main`-only GitHub Environments (not
  repo-level secrets) so an untrusted feature branch cannot bypass step-level
  allowlists via `workflow_dispatch --ref`; avoid unpinned `pip`/`npm` installs
  inside steps that hold secrets.
- Never ship high-privilege control-plane or backup-capable tokens onto shared
  multi-tenant cluster/login nodes when the CI runner can call the API directly
  and ship read-only data snapshots instead.
- For root/`sudo` host operations touching user-controlled paths or metadata:
  step component-by-component from `/` with `O_NOFOLLOW | O_DIRECTORY | O_NONBLOCK`
  and verify `st_uid == 0` when opening beneath world-writable (`01777`) parents,
  enforce mount-boundary checks beyond `st_dev` (catching same-filesystem bind
  mounts), verify regular file + owner + link count (`st_nlink == 1`), preserve
  default OpenSSH host-key verification when no explicit `known_hosts` override
  is configured, bound SSH and remote command timeouts (strictly below caller
  timeouts), restrict SSH targets to Tailnet/expected hosts,
  and never trust user-editable GECOS fields (`chfn` fields 1+) as identity
  proof.

## Runbooks, docs, and analytical claims

- Step through runbooks and operator procedures in execution order for
  chicken-and-egg prerequisites, missing steps, wrong execution identity, or
  premature alert suppression.
- Verify documented commands, flags, outputs, warm-up windows, rollback, and
  re-add steps match the code.
- Check deleted docs for dropped safety warnings, grep companion docs and
  enumerations for stale lists, and verify analytical claims against upstream
  data caveats and discretization effects.
