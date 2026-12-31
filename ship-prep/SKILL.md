---
name: ship-prep
description: Prepare an open draft pull request for human review in one pass—run full package verification and diff-budget checks, run one cold blind review pass, sync the PR title and description against the final diff, subscribe to PR activity, and present a single Sign-Off Card with the ready command and reviewer message draft.
---

# Ship Prep (Draft PR -> Ready Sign-Off)

Turn a finished draft pull request into a single owner sign-off turn instead of
separate turns for test verification, blind review, PR description updates, CI
watching, `gh pr ready`, and reviewer Slack outreach.

## Prerequisites

- Work runs in an isolated git worktree (`~/.paseo/worktrees/<slug>` or
  equivalent), never in a primary reference checkout.
- An open `--draft` PR already exists (or is created during Step 3 after
  checking `gh pr list --author @me --state open` for duplicates).
- Never run `gh pr ready`, `gh pr merge`, or external message sends before
  explicit owner approval for that specific PR.

## Procedure

1. **Run the full target suite and check the diff budget:**
   - Run the touched package's full unit, lint, and typecheck suite (never `-k`
     subsets).
   - Inspect `git diff origin/main...HEAD --stat` (excluding lockfiles and
     ignored personal paths). Confirm additions stay minimal (`<= 80` non-test
     lines and `<= 300` total lines unless the owner already approved a larger
     diff) and prune redundant red-green example tests per
     `pr-review/references/test-gate.md`.

2. **Run 1 cold blind `/pr-review` pass (`0 [blocking]`):**
   - Delegate one cold review pass at same-or-higher model tier (`pr-review` +
     `software-design`), passing only the worktree path, base/head SHAs, and PR
     number—no `"Specifically verify..."` confirmation checklists.
   - If the parent session runs on a mid-tier model where native subagent model
     aliases resolve to an older model family, launch the configured high-tier
     reviewer profile via Paseo (`list_profiles` -> `create_agent`) instead.
   - Fix any `[blocking]` defects, reject speculative `[should-fix]` hardening
     that adds files or exceeds the diff budget, re-run the suite, and push
     with `git push --force-with-lease`.

3. **Sync PR metadata and subscribe to checks:**
   - Compare `gh pr view <pr-number> --json title,body` against
     `git diff origin/main...HEAD`. Update the title and body (using
     `pr-description` when needed) so what changed, why, validation output,
     scope, and remaining risk match the final commit.
   - When Paseo MCP is available, call `subscribe_change_request` on the PR URL
     so CI completion, comments, and reviews wake the session without polling.

4. **Present one consolidated Sign-Off Card:**
   - If a colleague or channel should be notified once the PR is ready, follow
     `draft-slack-message` first to research recipient history and match the
     owner's voice (draft only; send nothing).
   - Output one compact Sign-Off Card and stop:
     - **PR & diffstat:** Clickable PR URL + files changed and `+insertions/-deletions`
       (non-test vs. test split).
     - **Verification & blind review:** Exact suite command + result, current CI
       check summary, and blind-review verdict (`0 [blocking]`).
     - **Exact ready command:** `GH_ALLOW_PR_READY=1 gh pr ready <pr-number> && gh pr edit <pr-number> --add-reviewer <handle>`
       (omit `&& gh pr edit ...` if reviewers are already assigned, and add `CHORE_ALLOW_EXECUTE=1` on each command inside `CHORE_TICKET=1` sessions).
     - **Reviewer message draft (when applicable):** Exact Slack DM or channel
       draft ready for approval.
   - End with: **Reply `"ship"` to mark this PR ready (and confirm whether to send or save the message draft).**
