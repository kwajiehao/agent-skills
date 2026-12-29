---
name: pr-review
description: Review a PR or local diff for correctness, performance, design fit, and operational risk by tracing the operation and challenging consequential failure paths. Use for findings-oriented reviews and requests to work through PR comments; use dep-review for dependency upgrades and pr-walkthrough for visual explanations.
---

# PR Review

Decide whether the change is ready and identify consequential issues. Follow the
user's scope and repository instructions. Review alone never authorizes source
edits, external comments, production actions, or costly experiments. Apply
[technical-writing](../technical-writing/SKILL.md) to explanations.

Load references only when they apply:
- Addressing or assessing existing PR comments → [address-comments.md](references/address-comments.md).
- Diff adds or modifies tests → [test-gate.md](references/test-gate.md) (skip if no tests changed).
- Diff touches shell, Ansible/config-mgmt, deploys, CI, auth/secrets, telemetry/monitors, or runbooks → [ops-and-infra-hazards.md](references/ops-and-infra-hazards.md).
- Diff touches IAM/auth, secrets, CI workflows, `sudo`/root host scripts, or trust boundaries → also run a focused security pass using [differential-review](../differential-review/SKILL.md) and verify every suspected security bug with [fp-check](../fp-check/SKILL.md) before reporting (skip for routine non-security diffs).
- Substantial or follow-up reviews → [ledger.md](references/ledger.md).
- Unattended / automated PR review runs → [auto-review.md](references/auto-review.md).

## 1. Establish the decision, contracts, and revision

Record the repository, PR URL, base/head SHAs, and relevant dirty state. Use a
suitable checkout or an isolated worktree; preserve existing edits. On a
follow-up, load [ledger.md](references/ledger.md) and recheck only conclusions
affected by the base/head delta—plus verify that the GitHub PR description still
matches HEAD (paths, changed files, flags) and that every Round 1 fix was swept
across sibling call sites (`variant-analysis`), not only the reported line.

When the repo defines a domain review skill or posting format (e.g.,
`ml-pr-review`, `github-flow`), defer output formatting, thread-dedup queries,
and module-charter rules to those skills while keeping this skill's operation
trace and claim-evidence check as the underlying engine.

From the changed paths alone—**before reading diff hunks**—walk ancestor
charter docs (`AGENTS.md`, `CLAUDE.md`, `ownership.md`, `extension-points.md`,
module `design.md`) into a checklist. Treat charter docs as binding contracts
the diff cannot silently rewrite; treat ordinary `README.md` or runbooks as
potentially stale outside CI-validated doc trees. On wide mechanical renames,
walk the owning surface rather than every leaf folder.

Establish who encounters the problem, the evidence for it, and whether an
existing mechanism or smaller change solves it. Explain material compatibility,
operational, or cost tradeoffs. Missing context is a question, not proof that
the change is unnecessary.

## 2. Trace operations, failure paths, and boundaries

Follow an affected operation from its real entry point to the caller-visible
result and any promised durable effect, including relevant unchanged callers and
consumers. When a config, flag, or schema default changes, grep every reader of
that field and trace stateful lifecycle paths (resume, relaunch, cached
snapshots, and shell/env drift across runs), not just fresh startup. For a fix,
confirm the original failure and that nearby valid behavior is preserved.
Select checks that fit the change; do not manufacture findings for every fault
class.

At consequential handoffs, identify producer, consumer, concrete arguments or
stored rows, required state, and enforcing component. Verify external CLI,
service, protocol, peer-repo, and downstream contracts from authoritative docs
or source rather than accepting the diff's assumptions—check default flags, full
state/reason domains behind exact-match filters or catch-alls, hidden retries or
redirects, partial-failure success returns, lock semantics, timeouts, and
missing-data behavior. **Live read-only CLI/API gate:** whenever a diff parses
or asserts against external CLI or service output (e.g., `scontrol`, `sinfo`,
`dmesg`, Datadog API), never treat a unit-test mock/stub as proof of the
format—run one read-only live command on a target host (or cite upstream source)
to verify exact field names and syntax, or mark the contract `unverified` and do
not `APPROVE` if consequential.

Trace failures through the caller's next action: rejection, partial effects,
lost acknowledgement, retry, interruption, or concurrent change. Check
pre-mutation ordering (guards, lookups, and readiness before mutating or
exposing state), retry idempotency, **rollback / reverse-migration** (reverting
a flag `true → false` *after* forward side effects such as removing local state
or shadow accounts), and **omitted-flag / default-var invocations** (running a
playbook or CLI without optional `-e` vars must fail closed, never silently
uninstall or disable live protections). Hunt false-green paths (empty sets,
unchecked exits, swallowed errors), numeric/time/size boundaries, shared-surface
regressions, split sources of truth, and weakened security or protection gates.

Challenge added flags, helpers, guards, and orchestration against a concrete
unmet need—sweep multi-iteration diffs for dead flags/vars, stale tests on
untouched files, and PR description drift. Prefer reuse and the smallest sound
change; separate demonstrated consequences from optional simplification.

## 3. Assess consequential design decisions

Run this pass when the user asks for design review or the diff materially changes
an interface, ownership boundary, persisted state, orchestration, or extension
point. Use the operation trace to select up to three decisions that matter.

- Identify the governing contract or closest in-tree precedent. Name the owner of
  each rule, where it is enforced, and the callers that rely on it. Look for
  duplicated rules and for validation placed where it cannot see all relevant inputs.
- Compare the proposal with the closest existing mechanism or a smaller viable
  change against the same requirements. Explain the tradeoff that decides the fit.
- Walk a concrete caller, migration, failure, or plausible next variant through the
  proposed design. Identify what would have to change. Raise a finding when the
  trace shows a concrete consequence. Use a question for material ambiguity.

## 4. Verify consequential claims and performance

Map each consequential claim: `claim → enforcing component → distinguishing case
& expected result → evidence (executed / traced / unverified)`. Start with the
enforcing component—a passing helper test cannot prove a guarantee enforced
elsewhere. Compare fixtures and permissions (least-privilege vs. broad test
roles) against real callers, check newly added guards by ablation against real
failure outcomes, and name omitted setup, transport, startup, or recovery
boundaries.

Run the smallest credible reproduction or check when feasible, choosing
contrasting cases (existing caller, rejected input, interrupted or retry path)
under the conditions implicated by the failure. Record commands, observed
results, covered revision, and limits. Reuse CI or prior results only when the
changed path and conditions remain covered. Before reporting a defect, check
actual callers, existing guards, and contrary evidence. Missing access or
measurement is an evidence gap, not automatically a defect; state the smallest
check that settles it. Do not modify product code merely to make a review check
pass.

**Performance (skip if no hot or bounded path changed):** compare work per call
× invocation/retry fan-out, allocations, I/O, and remote calls, and check
whether bounds (pagination, indexes, caches, pools) actually constrain this
workload's scale. Report a performance defect only with a concrete trigger and a
traced mechanism or bounded measurement on matching state; keep missing
benchmarks as a gap and speculative tuning separate.

## 5. Deliver the verdict

Classify findings by consequence with `[blocking]` (breaks supported behavior,
safety, or a documented guarantee), `[should-fix]` (meaningful practical or
architectural impact without blocking merge), or `[nit]` (small concrete
optional improvement). Keep **evidence status** (`executed`, `traced`,
`unverified`) orthogonal to severity.

Lead with **`APPROVE`**, **`REQUEST CHANGES`**, or **`INCOMPLETE`** and the main
reason. Never `APPROVE` while a consequential requirement is unmet or
unverified. Explain motivation and design through the concrete operation so
someone unfamiliar with the conversation can follow.

When the design pass applies, include a brief design assessment in the verdict
or repository-required format. State which decisions fit and why, and identify
any unresolved tradeoff that affects the verdict. Give a reason even when there
are zero design findings. Report design findings with the existing severities.
When a cleaner in-tree precedent exists without a concrete defect in the current
diff, surface it in an optional, non-blocking **Design questions** note rather
than inflating severity or dropping it silently.

For each finding, give location, trigger, consequence, evidence status, and
smallest correction. Usually lead with at most three; disclose additional
blockers rather than hiding them. Separate confirmed defects, evidence gaps, and
optional suggestions. On a PR, check existing review threads (per repo workflow
when present) so findings are neither duplicated nor dropped. Draft comments
only when requested; posting requires explicit user approval of the specific
message.

Summarize executed/reused checks, reviewed SHA, performance conclusions, and
remaining limits. Stop when the requested requirements are supported, or name
the specific access, evidence, or scope blocker and next action; do not prolong
review for optional redesign or count repeated reviewer agreement as independent
evidence.
