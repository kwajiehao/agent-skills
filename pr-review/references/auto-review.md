# Auto-Review Policy

Load only when invoked by an unattended or automated PR review runner (e.g.,
Cursor Automations, GitHub Actions, or a local review wrapper).

`SKILL.md` remains strictly read-only. The runner/automation configuration—never
prompt prose in `SKILL.md`—owns permission to post reviews or comments.

## Mechanical escalation gates

Enforce these outside the LLM in the runner/automation config whenever possible,
and also check them explicitly in the review output. Tripping any gate clamps
the maximum allowed GitHub review event to `COMMENT` (never `APPROVE`) and
flags the PR for human review:

- **Protected paths:** `CODEOWNERS`, `.github/workflows/**`, `**/AGENTS.md`,
  protected doc trees (e.g., `docs/**`), auth/secrets/RBAC configs,
  shared cluster/Ansible vars, or schema/checkpoint migrations.
- **Diff size:** `>400` changed lines (insertions + deletions) or `>8` files.
- **Checks:** any failing or pending required CI check.

## Affirmative semantic escalation checklist

Before recommending `APPROVE`, answer `yes` or `no` explicitly for every axis
(do not rely on open-ended "escalate if major"). Any `yes` clamps the
disposition to `COMMENT` + human escalation:

- `public_api`: changes a public API, CLI contract, config schema, or cross-repo
  surface?
- `persisted_state`: changes checkpoint format, storage/DB schema, or
  migration/rollback semantics?
- `default_or_metric_shift`: alters evaluation/benchmark methodology, core
  protocol behavior, or silent defaults?
- `security_or_gates`: touches auth, secrets, permissions, CI gates, or
  ownership rules?
- `open_design_question`: introduces a non-trivial architectural tradeoff not
  settled by repo docs?

## Three-way disposition (stricter than interactive `SKILL.md`)

- **`APPROVE`:** `0 [blocking]`, `0` unresolved `INCOMPLETE` evidence gaps, `0`
  mechanical or semantic escalations, and `≤1 [should-fix]`.
- **`COMMENT` (+ escalate to human):** any mechanical or semantic escalation is
  `yes`, verdict is `INCOMPLETE`, or `≥2 [should-fix]` with `0 [blocking]`. The
  author gets inline findings immediately without spending `APPROVE` authority
  or blocking on uncertain calls.
- **`REQUEST CHANGES`:** `≥1 [blocking]` confirmed defect.

## Cross-push idempotency and deduplication

- Track reviewed `(head_sha, policy_version)` so re-runs or unchanged pushes do
  not post duplicate top-level reviews.
- Before posting inline comments, inspect existing PR review threads (using the
  repo's workflow query when present). Reference
  matching unresolved threads instead of duplicating them; re-flag a defect on
  the current head if only a resolved thread covered it.
