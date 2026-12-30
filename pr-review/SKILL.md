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
- Diff touches IAM/auth, secrets, CI workflows, `sudo`/root host scripts, or trust boundaries → also run a focused security pass (using `differential-review` when installed), verifying concrete attacker reachability and exploitability before reporting (skip for routine non-security diffs).
- Substantial or follow-up reviews → [ledger.md](references/ledger.md).
- Unattended / automated PR review runs → [auto-review.md](references/auto-review.md).

## 1. Establish the decision, contracts, and revision

Record the repository, PR URL, base/head SHAs, and relevant dirty state. Use a
suitable checkout or an isolated worktree; preserve existing edits. On a
follow-up, load [ledger.md](references/ledger.md) and recheck only conclusions
affected by the base/head delta—plus verify that the GitHub PR description still
matches HEAD (paths, changed files, flags) and that earlier fixes closed the
defect class across sibling call sites (`variant-analysis`) rather than only the
reported line.

When the repo defines a domain review or git-workflow skill, defer output
formatting, thread-dedup queries, and module-charter rules to those skills while
keeping this skill's operation trace and claim-evidence check as the underlying
engine.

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
that field, trace template/config inheritance into downstream consumers, check
surrounding sections of partially edited docs for newly contradictory guidance,
and trace stateful lifecycle paths (resume, relaunch, cached snapshots, and env
drift across runs), not just fresh startup. Whenever a diff adds a private
parser, normalizer, or path/key helper—even in a bugfix round—grep for an
existing canonical owner before accepting a second copy. **No universal claims
without `git grep`:** never assert or accept an uncited repo-wide claim (*"no
caller uses X"*, *"all configs inherit Y"*, *"Z writes nothing locally"*) from
partial file reads—run a repo-wide `git grep` first and cite the command, or
mark the claim `unverified`. For a fix, confirm the original failure and that
nearby valid behavior is preserved. Select checks that fit the change; do not
manufacture findings for every fault class.

At consequential handoffs, identify producer, consumer, concrete arguments or
stored rows, required state, and enforcing component. Verify external CLI,
service, protocol, peer-repo, and downstream contracts from authoritative docs,
upstream source, or one read-only live check when accessible rather than
accepting the diff's assumptions—check default flags, full state/reason domains
behind exact-match filters or catch-alls, hidden retries or redirects,
partial-failure success returns, lock semantics, timeouts, and missing-data
behavior. When neither authoritative source nor live host access is available in
the review environment, note the assumption under verification limits rather than
blocking on sandbox access.

Trace failures through the caller's next action: rejection, partial effects,
lost acknowledgement, retry, interruption, or concurrent change. Check
pre-mutation ordering (guards, lookups, and readiness before mutating or
exposing state), retry idempotency, rollback after forward side effects, and
omitted-input defaults (failing closed rather than silently disabling
protections). On any new or modified guard/validator, check precision, recall,
and **layer placement**—flag validation that simulates config, SDK, mount, or
shell state across process boundaries instead of checking once at the runtime
state owner. Hunt false-green paths and silent fallbacks (`or {}`, `else b""`,
empty sets, unchecked exits, swallowed `OSError`/JSON errors), numeric/time/size
boundaries, shared-surface regressions, split sources of truth, and weakened
security or protection gates.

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

Order every proposed fix strictly as: **(1) Delete** unneeded or out-of-contract
machinery, **(2) Close the class once at the single owning boundary** (reusing
existing persisted records before proposing any new sidecar file or multi-method
hooks), **(3) Smallest local change**. On follow-up rounds (when `prior_head` or
prior findings are supplied), **a finding on code added for an earlier finding
gets no second patch**—either replace the chain of patches with one small
single-owner check or drop non-blocking defensive hardening.

Lead with **`APPROVE`** (when `0 [blocking]` defects survive; `[should-fix]`,
`[nit]`, and sandbox inability to re-run host/CI commands do not withhold
`APPROVE`), **`REQUEST CHANGES`** (`≥1 [blocking]` defect or unmet required
sign-off), or **`INCOMPLETE`** (missing diff or source context needed to judge
correctness), and state the main reason. Explain motivation and design through
the concrete operation so someone unfamiliar with the conversation can follow.

When the design pass surfaces a material tradeoff, boundary shift, or cleaner
in-tree precedent without a concrete defect, include a brief assessment or
non-blocking **Design questions** note rather than inflating severity or writing
boilerplate praise when there are no design issues.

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
