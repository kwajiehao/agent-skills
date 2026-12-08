# Addressing Existing PR Comments

Load only when the user asks to address, work through, or assess existing PR
comments.

1. Fetch the current PR head and review threads, including replies and
   resolution state. Use the user's GitHub client and paginate as needed.
2. Check each open concern against the current code, even if GitHub marks the
   original line outdated.
3. For confirmed issues, fix narrowly. Exercise both the corrected effect and
   the caller-visible behavior the fix should preserve. If the defect can leave
   existing data in a bad state, also exercise the fix on that state before
   calling it fixed.
   Before pushing a fix commit:
   - **Check replaced guards:** before deleting an existing guard a reviewer
     says is superseded, verify every failure mode it rejected is still
     rejected by the replacement (keep both if they protect orthogonal cases).
   - **No compatibility backfills on unreleased schemas:** make new state/config
     fields required unless a concrete deployed artifact needs migration; avoid
     empty defaults or silent backfills that can bypass a safety check.
   - **Match docs to exact predicates:** verify every prose/README edit against
     the exact boolean condition in code.
4. After the last fix, and again before handing off, sync everything that
   describes the changed behavior. Search the PR's docs, code comments and
   diagrams, in the repo and in the PR description, for the old claim, not only
   the files the fix touched. A diagram that appears in both places stays
   identical apart from highlight classes; update its legend when later
   commits change what a highlight means. Edit the PR description in place:
   re-fetch it, change only the stale lines, then re-fetch to confirm.
5. For stale or inapplicable concerns, identify the evidence that settles them.
   Surface decisions where the intended behavior is unclear.
6. Group the results by thread with the evidence and exact proposed replies.
   Distinguish local fixes from fixes already pushed to the PR.
7. A request to assess comments ("are these comments valid?") ends with the
   findings.
8. Before posting or resolving, recheck the PR head and the thread for
   intervening changes. Post the approved replies, resolve addressed threads,
   and request another review only when authorized for those actions.
