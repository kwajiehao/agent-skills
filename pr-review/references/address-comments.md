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
4. For stale or inapplicable concerns, identify the evidence that settles them.
   Surface decisions where the intended behavior is unclear.
5. Group the results by thread with the evidence and exact proposed replies.
   Distinguish local fixes from fixes already pushed to the PR.
6. A request to assess comments ("are these comments valid?") ends with the
   findings.
7. Before posting or resolving, recheck the PR head and the thread for
   intervening changes. Post the approved replies, resolve addressed threads,
   and request another review only when authorized for those actions.
