---
name: pr-walkthrough
description: Build an author-perspective, evidence-linked visual walkthrough of a pull request or local code change. Use when a reviewer needs to understand intent, architecture, behavior, key code, tests, and review risks through synchronized prose, exact code excerpts, and purposeful 2D or 3D diagrams. Do not use for a findings-only code review or a generic codebase architecture map.
disable-model-invocation: true
---

# PR Walkthrough

Create a reviewer aid that makes the change easy to understand before it judges the change. Reconstruct the strongest evidence-supported version of the author's case, show how the changed system works, and keep the exact code beside the explanation and visual focus.

PRs are the primary target; commit ranges and staged or working-tree changes use the same change-focused workflow. For explaining existing code at any scale without a change comparison, use `code-walkthrough`.

The default deliverable is a local interactive site generated under `~/.agents/walkthroughs/`. Remain read-only with respect to product code, GitHub, and other external systems unless the user separately asks for changes or publishing.

Apply [technical-writing](../technical-writing/SKILL.md) to the reviewer story
and explanations. Retain this skill's author perspective, pinned diff, exact
excerpts, synchronized visuals, and verification requirements.

## Core contract

- **Orient first, audit second.** The main story explains intent, design, behavior, and validation. Put fresh findings in a visually separate review lens; do not let critique hijack the walkthrough.
- **Represent, do not impersonate.** Prefer “The author is solving…” or “The implementation suggests…” over unsourced first-person claims. Label inferred rationale and unresolved questions.
- **Claims travel with evidence.** Every non-obvious claim should connect to an exact code excerpt, diff line, test, spec, issue, benchmark, PR comment, or clearly labeled inference.
- **Make outputs concrete.** Include a small coherent input and examples of meaningful intermediate state and final output, attached to the producing steps. Keep worked examples distinct from observed runs and from exact source. For a pure function, show returned values; for a change, compare before/after output when it changes.
- **Code and prose stay synchronized.** A story step that discusses code must select a short, exact, copyable excerpt beside the prose and highlight the corresponding diagram node.
- **Visuals explain structure or behavior.** Diagrams are semantic models, not decoration. Use consistent encodings and scale. Prefer 2D unless depth materially explains hierarchy, concurrency, topology, or magnitude.
- **Be concise without hiding scope.** Teach the smallest coherent story, then expose coverage, de-emphasized files, assumptions, and missing evidence so the reviewer knows what was and was not represented.
- **Pin the review target.** Record base/head refs, immutable SHAs, and a collected source snapshot. Local targets also fingerprint index and working contents; unchanged HEAD does not establish freshness.

Before building a walkthrough, read:

- [references/review-method.md](references/review-method.md) for author-perspective reconstruction, evidence, review coverage, and the secondary correctness pass.
- [references/visual-language.md](references/visual-language.md) for story structure, diagram selection, code presentation, motion, and accessibility.
- [references/artifact-contract.md](references/artifact-contract.md) when using or extending the bundled renderer.

Read [references/research-notes.md](references/research-notes.md) only when evolving this skill or discussing why its design differs from other review workflows.

## Shared walkthrough library

Store generated HTML, the artifact JSON, source captures, and local supporting assets in an artifact folder under `~/.agents/walkthroughs/`. Use a repository/target/snapshot-specific folder, and preserve other walkthroughs. A requested output location takes precedence; inline explanations do not need a library entry.

Omit `--output` to let the renderer choose a collision-resistant artifact folder. It prints the artifact path, keeps its JSON beside the HTML, creates a diagram thumbnail, and rebuilds `~/.agents/walkthroughs/index.html` as a searchable gallery shared by code and PR walkthroughs. For a folder chosen before source capture, pass `--output "$HOME/.agents/walkthroughs/<artifact-folder>/index.html"`. Outputs outside the library stay at their requested location and do not update the gallery. `--library-root <directory>` supports an explicitly selected alternate library or isolated validation.

The gallery indexes title, repository, type, date, target, and snapshot; it does not establish source freshness. Include both the artifact and gallery links in handoff.

## Workflow

### 1. Resolve and freeze the change

Accept a PR URL/number, current branch PR, commit range, or local changes. Prefer the PR's declared base. Otherwise resolve the repository's remote default branch and use the merge base.

For a GitHub PR, collect at least title, body, URL, base/head refs and OIDs, commits, changed files, reviews, comments, and checks with `gh`. For a local range, record the exact refs and resolved SHAs. Include staged and working-tree diffs only when the requested target includes them.

Inspect the complete diff. Also read the full current versions of important changed files and enough unchanged owners, callers, types, configs, tests, and documentation to understand the change in-system. Follow repository instructions such as `AGENTS.md`, `CONTRIBUTING.md`, and relevant ADRs.

Collect the authoritative inventory and snapshot before composing data:

```bash
python3 <skill-dir>/scripts/source_evidence.py --repo <repo-root> \
  --base <base-ref> --head <head-ref> --mode committed
```

Copy the returned `meta` fields and every `files` entry into the artifact; add editorial roles and links without changing collected statistics. Use `staged` for base-to-index changes or `working` for base-to-working contents plus untracked source. Working mode fingerprints the index independently. The collector retains `.walkthrough` as a legacy untracked-output exclusion; tracked files there remain included. The shared default library is outside the reviewed repository. Read [the source-bound contract](references/artifact-contract.md#source-bound-verification) for exclusions and limits.

Complete when the exact review target, immutable base/head, full change inventory, intent sources, and available validation signals are known.

### 2. Reconstruct the author's case

Build an evidence ledger before writing the story:

1. What problem or constraint motivated the change?
2. What observable behavior changes, and what deliberately stays the same?
3. What approach did the author choose, and what alternatives or tradeoffs are documented?
4. Which components own the change, and how does data/control move through them?
5. How is the behavior demonstrated or tested?
6. What deserves reviewer attention or an author answer?

Resolve conflicts by source strength: executable behavior and tests; approved specs/ADRs; PR and issue discussion; commit messages; code-shape inference. Preserve disagreements instead of blending them into a false consensus.

Complete when each central claim is marked as stated, demonstrated, inferred, disputed, or unknown and has a source or an explicit evidence gap.

### 3. Choose the reviewer story

Start with the whole change, then move through its runtime or conceptual sequence rather than alphabetical file order. A useful default arc is:

1. **Why / contract:** problem, scope, user or caller-visible promise.
2. **Before → after:** stable architecture and the seam that changes.
3. **Key mechanism:** the few implementation decisions that make the change work.
4. **Behavior journey:** request, event, state, data, or user action through the system.
5. **Proof:** tests, checks, screenshots, benchmarks, or manual validation.
6. **Review lens:** risks, uncertainties, tradeoffs, and actionable findings.
7. **Coverage:** changed areas represented, de-emphasized mechanical work, and gaps.

Tiny changes may need only three or four steps. Large changes may need multiple chapters, but every step must teach one reviewer-relevant idea. Keep the default overview explorable; make story mode opt-in.

Complete when the story has a deliberate order and every step has one takeaway, one visual focus, and the minimum evidence needed to support it.

Include a concrete input-to-output example in the behavior journey, showing meaningful intermediate state and the final response, file, or user-visible result. Compare the same input before and after when output changes; show one example when the external contract is unchanged. Prefer safe local fixtures or existing sanitized captures; otherwise label derived samples as worked examples. Bind examples to base/head source, disclose substitutions or omissions, and validate formats and cross-stage invariants. Use `examples` / `example_ids` to keep these outputs distinct from exact source code.

### 4. Select exact code excerpts

Use real text from the pinned revision or diff. Normally keep one excerpt to roughly 8–25 lines and one idea. Split longer logic into multiple excerpts. Show before/after excerpts when the contrast is the lesson; use a diff excerpt when line-level change is the lesson; use the current version when surrounding control flow is the lesson.

Each excerpt must include path, side/revision, start/end lines, language, exact content, and a PR diff or immutable blob URL when available. Never synthesize code and present it as source. Avoid screenshots of code.

Extract source rather than transcribing it: use `source_evidence.py` with the same repository/base/head/mode plus `--path <path> --side new --start <line> --end <line>`. Use `old` for base source, `diff` for the collector's exact per-file unified diff, or `context --revision <base-or-head-sha>` for unchanged context. A `new` excerpt in staged/working mode comes from that local endpoint.

Complete when every code-bearing story step opens with the relevant excerpt visible beside the prose and each excerpt can be traced to the pinned change.

### 5. Design the visual model

Choose the least complex visual that makes the central relationship clearer:

- 2D flow or sequence for requests, events, state, and user actions.
- Dependency or ownership map for module boundaries and blast radius.
- State comparison or before/after layout for behavior changes.
- Timeline for ordering, retries, races, lifecycle, or migration.
- 3D/layered scene only when depth expresses real hierarchy, parallelism, topology, or scale.

Start zoomed out. Story transitions should smoothly focus the relevant subsystem and then restore context; do not teleport between disconnected views. When comparing old/new or two paths, keep them side by side with matched scale and semantic color. Encode magnitude honestly rather than using arbitrary visual size.

Complete when every visual element has a meaning, every important relationship has a direction or label, and the diagram remains understandable without motion.

### 6. Run the secondary review pass

After the walkthrough story is stable, check the entire diff and affected call sites for concrete regressions, spec divergence, unsafe assumptions, missing tests, security/permission/dependency impact, backward compatibility, unnecessary complexity, and misleading documentation.

Verify each candidate finding against code and tests. Keep spec/behavior, design/standards, and operational/security concerns distinguishable. Include only actionable findings an author would likely address; attach severity, confidence, triggering condition, impact, evidence, and a direction for resolution. Treat optional polish as optional.

Do not post comments, approve, request changes, or modify code unless separately requested.

Complete when the whole diff is accounted for and every displayed finding is evidence-backed, line-anchored where possible, and visually separate from the author's case.

### 7. Build the artifact

Write structured data that follows [references/artifact-contract.md](references/artifact-contract.md), then render it with:

```bash
python3 <skill-dir>/scripts/render_walkthrough.py \
  --data <walkthrough-data.json>
```

The bundled template provides a synchronized narrative, diagram, code panel, story controls, review lens, and coverage view. Extend it for a genuinely useful custom 3D scene rather than forcing unusual changes into generic boxes.

Keep external assets local or embedded. Do not publish private code or PR context. Publishing requires an explicit user request and an explicit destination/access choice.

Complete when the artifact opens locally and its meta panel shows the pinned base/head used to build it.

### 8. Validate from a reviewer's point of view

Run the deterministic validator:

```bash
python3 <skill-dir>/scripts/validate_walkthrough.py \
  --html <rendered-path> --repo <repo-root>
```

Then use an available browser to verify desktop and mobile layouts, step navigation, story play/pause, keyboard controls, code switching, diagram focus, 3D drag/zoom when present, review-lens separation, links, and readable no-motion behavior. Inspect browser errors. If browser validation is unavailable, report it as unverified.

Run source validation again immediately before handoff. It checks refs, full changed inventory, exact excerpts, typed evidence links, and local content/index digests. If it fails, recollect and rebuild or explicitly deliver the artifact as stale. Without `--repo`, the validator checks structure only and does not establish source accuracy. URL evidence is linked but not fetched; inspect external records and execution claims separately. Exact code does not by itself prove that a test ran or that a claim follows from it.

When maintaining the bundled renderer, run its reusable browser regression against the rendered example: `playwright-cli -s=walkthrough-check run-code --filename <skill-dir>/tests/browser_walkthrough.js`, after opening the example in that named session. It checks navigation, source evidence buttons, inference gaps, review separation, desktop/mobile, and reduced motion. Close only that session afterward.

Complete when validation passes, the rendered claims match their evidence, and any unavailable checks are stated plainly.

## Handoff

Report the artifact path and local URL, target/base/head, the first story step, whether findings were included, deterministic validation result, browser/mobile validation result, staleness result, and material evidence gaps. Mention public publishing only if the user requested it.
