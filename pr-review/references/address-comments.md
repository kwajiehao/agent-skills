# Addressing Existing PR Comments

Load only when the user asks to address, work through, or assess existing PR
comments.

1. Fetch the current PR head and review threads, including replies and
   resolution state. Use the user's GitHub client and paginate as needed.
2. Check each open concern against the current code, even if GitHub marks the
   original line outdated.
3. **Check contract & code-owner stance before expanding scope:** When an
   automated `COMMENTED` reviewer asks for a new guard that the code owner did
   not request, check the touched module's design/charter docs first. If the
   scenario is out-of-contract or fixing it touches a new package or `>50`
   non-test lines, **stop and ask the user** with (a) a cited pushback reply vs.
   (b) a `<40`-line single-owner fix before writing code. Never assert in a
   reply or design choice that *"nothing writes/reads X"* or *"all configs
   inherit Y"* without running a repo-wide `git grep` first.
4. For confirmed in-scope issues, close the defect class once at the runtime
   state owner—reuse existing persisted records rather than inventing new
   sidecar files, and never copy config/SDK/shell parsers across process
   boundaries. Enumerate the entry point's input × state table before coding; if
   a comment faults code added in an earlier round, **add no Round-3 patch**—
   either collapse to one `<40`-line single-owner check or escalate to a
   fresh-context worker with an explicit line budget. Exercise both the
   corrected effect and the caller-visible behavior the fix should preserve. If
   the defect can leave existing data in a bad state, also exercise the fix on
   that state before calling it fixed.
   Before pushing a fix commit:
   - **Check replaced guards:** before deleting an existing guard a reviewer
     says is superseded, verify every failure mode it rejected is still
     rejected by the replacement (keep both if they protect orthogonal cases).
   - **No compatibility backfills on unreleased schemas:** make new state/config
     fields required unless a concrete deployed artifact needs migration; avoid
     empty defaults or silent backfills that can bypass a safety check.
   - **Match docs to exact predicates:** verify every prose/README edit against
     the exact boolean condition in code.
   - **Bounded local gate (max 2 blind review passes):** run the touched
     module's full test targets and lint/typecheck suite (do not rely solely on
     narrow `-k` filters that skip sibling fixtures; fix incomplete synthetic
     fixtures rather than weakening production code) and at most 1–2 blind
     same-tier `/pr-review` passes (passing `prior_head` on Pass 2). Fix
     `[blocking]` defects and high-impact `[should-fix]` bugs within budget;
     reject scope-inflating `[should-fix]` hardening (new sidecar files or
     scattering checks across many methods) with a 1-line rationale.
5. After the last fix, and again before handing off, sync everything that
   describes the changed behavior. Search the PR's docs, code comments,
   diagrams, and PR description for stale claims—not only the files the fix
   touched—and check surrounding sections of partially edited docs for newly
   contradictory instructions. Edit the PR description in place: re-fetch it,
   change only the stale lines, then re-fetch to confirm.
6. For stale or inapplicable concerns, identify the evidence that settles them.
   Surface decisions where the intended behavior is unclear.
7. Group the results by thread with the evidence and exact proposed replies.
   Distinguish local fixes from fixes already pushed to the PR.
8. A request to assess comments ("are these comments valid?") ends with the
   findings.
9. Before posting or resolving, recheck the PR head and the thread for
   intervening changes. Post the approved replies, resolve addressed threads,
   and request another review only when authorized for those actions.
