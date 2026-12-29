---
name: pr-description
description: Draft or improve a pull request title and description from a PR, branch, or local diff. Use for author-facing PR writing, not findings-oriented code review.
---

# PR Description

Help a reviewer understand the problem, judge the change, and verify it.

## Ground the draft

Read repository instructions, the applicable PR template, and available issue
context. For an existing PR, read its current title and body first as the
starting point. Inspect the intended base-to-head diff and relevant code,
distinguishing committed changes from uncommitted work; do not assume the base
is `main`. Ask only when missing intent or scope materially changes the draft.

## Preserve an existing description

Unless the user explicitly requests a rewrite, preserve the existing title,
structure, wording, links, checklists, and unrelated sections. Requests to
update, improve, or correct a description do not authorize replacing or
reformatting it.

Make the smallest factual edits, fix or remove stale contradictions, and apply
the writing rules below only to new or revised text. If accuracy requires a
wholesale rewrite, explain the mismatch and ask first. Before an authorized remote update, reread the live body in a separate step,
merge any human edits into your local file (stripping `\r` before diffing), and
apply `--body-file` to that merged version—never fetch-and-overwrite in a single
blind command. After pushing commits to the owner's open PR, sync stale
description sections/diagrams in the same turn and state what changed.

## Write for the reviewer

Apply [technical-writing](../technical-writing/SKILL.md) to new or revised
prose for clear mechanisms, concrete examples, and reader-focused structure.

- **Title:** Name the specific action and affected behavior; follow local
  conventions.
- **Problem and approach:** Lead with the problem and resulting behavior (for
  bugs: trigger → failure → fix). Ground in the motivating workflow, incident,
  or measured baseline when available, and trace one concrete operation.
  Summarize by behavior and key tradeoffs rather than listing files; keep
  essential rationale in the body even when linking elsewhere.
- **Size to the change:** Keep simple PRs to one or two short paragraphs plus
  validation. For larger changes, **Why / What changed / Validation** is an
  adaptable shape. For design-bearing PRs, include a brief **Alternatives
  considered** section (each option + one line on why it was rejected). Honor
  required template fields; omit optional empty sections.
- **Multi-part PRs and migrations:** Give a short review map (what each area
  does, why the parts belong together, and where to start). When the PR is one
  piece of a larger migration or stack, add a brief table mapping this PR
  against sibling PRs or follow-ups and state explicit non-goals.
- **Diagrams (complex PRs only):** When cross-system boundaries, multi-step
  sequences, or stateful lifecycles are clearer visually than in prose, add 1–3
  single-responsibility GitHub Mermaid diagrams (`flowchart`, `sequenceDiagram`,
  `stateDiagram-v2`)—one question per diagram. Omit diagrams on small PRs.
- **Validation:** Report executed checks, results, and coverage, distinguishing
  added tests, local runs, and CI status. Disclose failures, gaps, and
  unverified assumptions; never invent evidence or safety guarantees. Drafting
  alone need not run tests.
- **Adoption and review focus:** State material compatibility, configuration,
  rollout, or rollback constraints, plus before/after evidence when visible.
  Call out specific uncertainties or feedback questions where reviewer judgment
  matters.

## Check and deliver

Recheck every claim against the final diff and evidence. For a new PR or
explicit rewrite, strip stale revision history, promotional phrasing, and
conversation artifacts. Flag unrelated work or readiness gaps without modifying
code.

Return a paste-ready title and body for a new PR or rewrite, or localized
passages/diff for a targeted update (keep the existing title unless a
correction affects it). Keep author questions outside the body. Draft by
default; posting or editing a remote PR requires explicit authorization. Use a
body file for multiline CLI updates.

Read [research and examples](references/research.md) when revising this
guidance or needing an example; routine drafting needs only this file.
