---
name: chore-intake
description: Set up, customize, test, or operate event-driven Slack emoji and self-DM chore intake into local Paseo agent sessions with modular link/shared-state pre-hydration, deterministic skill and Gemini model routing, and mechanical Turn-1 read-only sign-off gates.
---

# Slack-to-Paseo Chore Intake

Turn ad-hoc Slack requests and self-DM notes into isolated, unattended local
Paseo agent sessions that pre-hydrate linked context, load the right skills and
model tier, complete read-only preflights or `--draft` PRs without interactive
permission popups, and pause at a concise plain-English Sign-Off Card.

```text
Slack 🎫 reaction or self-DM `:ticket:` tag
  -> SQLite queue (<5 ms Socket Mode ACK + wake catch-up)
  -> Modular Context Hydrators (GitHub PR/Issue, Slack permalinks, SQLite/CLI shared state)
  -> Deterministic Skill & Model Router (Helium / Neon / Carbon + sidebar folder)
  -> Paseo unattended session (`--mode full-access` + `CHORE_TICKET=1` PreToolUse gate)
  -> Turn-1 Sign-Off Card -> Owner reply in Paseo -> Turn-2 execution
```

## Configuration and privacy boundary

Keep all organization IDs, internal domains, repository paths, and credentials
outside version control in `0600` local files:

- `~/.config/chore-intake/config.json` (`0600`): workspace/app/owner IDs,
  sidebar `folders_file`, skill search directories, hydrator specs, routing
  rules, and Turn-1 guard overrides. Start from
  [assets/config.example.json](assets/config.example.json).
- `~/.config/chore-intake/slack-credentials.json` (`0600`): `user_token`
  (`xoxp-...` with `reactions:read`, `channels:history`, `groups:history`,
  `im:history`, `mpim:history`, `channels:read`, `groups:read`, `im:read`,
  `mpim:read`) and `app_token` (`xapp-...` with `connections:write`). See
  [assets/slack-app-manifest.example.json](assets/slack-app-manifest.example.json).

Never commit Slack IDs, tokens, internal hostnames, or personal paths into a
skill repository.

## Modular context pre-hydrators (`scripts/hydrators.py`)

Before spawning Paseo, `HydrationPipeline` runs configured read-only hydrators
under strict timeouts and byte caps (isolating failures so an offline service
never blocks intake):

1. `github_url`: Hydrates `https://github.com/<org>/<repo>/(pull|issues)/<n>`
   (and bare `#<n>` / `PR <n>` references when `default_repo` is set) via
   `gh pr view` / `gh issue view`, supplying the real PR title, diff stats,
   changed file paths, and a `large_diff` signal (`>8` files or `>600` LOC).
2. `slack_permalink`: Hydrates nested Slack message links in one hop, setting a
   human `title_hint` when the outer message is a bare forwarded link and
   recursively hydrating GitHub links inside the referenced thread.
3. `url_pattern`: Extracts structured IDs and routing signals (such as
   `alert_link`) from configured URL regexes.
4. `sqlite_query`: Queries any local/shared SQLite database in `mode=ro`
   (`SELECT`-only) to attach prior state or ledger entries.
5. `command`: Pipes `IntakeContext` JSON into any read-only CLI or shared-state
   lookup script and attaches its `{summary, paths, signals, title_hint}` JSON.

## Skill discovery and tiered Gemini routing (`scripts/router.py`)

`ChoreRouter` combines deterministic rules (`0` extra LLM calls by default) with
frontmatter/table skill matching:

- **Fast tier (`antigravity/gemini-helium`, `medium`):** Short read-only
  questions and status checks with no code-edit or mutation verbs.
- **Balanced tier (`antigravity/gemini-4-neon`, `medium`, default):** Routine
  code, config, quota, transfer, and cleanup chores, filed in `Chores & Tickets`.
- **Deep tier (`antigravity/gemini-4-carbon`, `high`):**
  - PR reviews (`/pr-review`, bare PR links, approval requests, review-comment
    checks) -> filed directly into `PR Reviews & Triage` (`pr-reviews-triage`)
    with `pr-review` and `software-design` pinned (prioritizing correctness and
    simplicity).
  - Incident/alert investigations (`alert_link`, `large_diff`, root-cause /
    deadlock / hang / latency signals) -> filed in `Chores & Tickets`.
- **Manual self-DM overrides:** Prefix or include `!helium`, `!neon`, or
  `!carbon` in an owner self-DM note (`:ticket: !carbon ...`) to force a tier.
- **Opt-in LLM tie-breaker:** Set `"llm_tiebreaker": {"enabled": true, "argv": [...]}`
  in `config.json` to classify ambiguous chores with an asymmetric floor that
  never downgrades mutating tasks to the fast tier.

## Unattended execution + mechanical Turn-1 gate (`scripts/chore_guard.py`)

Sessions launch with `--mode full-access` (`isUnattended: true`) so routine
commands (`git worktree`, `gh pr view`, `gh pr create --draft`, `pytest`,
read-only `ssh`) never stall on interactive permission dialogs. Safety comes
from registering `scripts/chore_guard.py` on `PreToolUse`:

- **Turn 1 (before an owner GUI `msg_%` reply in `paseo.db`):**
  - File writes are restricted to isolated worktrees (`~/.paseo/worktrees/`,
    `~/.claude/worktrees/`, `*-worktrees/`), agent scratch, and `/tmp`.
  - Destructive shell commands, shared-mount deletes, `gh pr ready/merge`,
    non-GET `gh api` / `curl`, Paseo agent/terminal spawns, and Slack sends are
    mechanically denied.
- **Turn 2 (after an affirmative owner reply such as `"approve"` in Paseo):**
  - Approved mutating commands run when prefixed with `CHORE_ALLOW_EXECUTE=1`,
    and Slack MCP replies unlock automatically. Hold/refusal replies (`"stop"`,
    `"wait"`, `"do not execute"`) keep Turn-1 locks engaged.

Register `chore_guard.py` on `PreToolUse` in your agent harness before enabling
`--mode full-access`:

```json
// Antigravity (~/.gemini/config/hooks.json)
{
  "chore-intake": {
    "PreToolUse": [
      {
        "matcher": "run_command|edit_file|write_file|apply_patch|call_mcp_tool",
        "hooks": [
          {
            "type": "command",
            "command": "/usr/bin/python3 ~/.agent-skills/chore-intake/scripts/chore_guard.py",
            "timeout": 3
          }
        ]
      }
    ]
  }
}
```

```json
// Claude Code (~/.claude/settings.json -> hooks.PreToolUse)
{
  "matcher": "Bash|Edit|Write|MultiEdit|NotebookEdit|apply_patch|mcp__.*",
  "hooks": [
    {
      "type": "command",
      "command": "/usr/bin/python3 ~/.agent-skills/chore-intake/scripts/chore_guard.py",
      "timeout": 3
    }
  ]
}
```

## Operating commands

```bash
# Initialize state store and sidebar folder
/usr/bin/python3 -I -B ~/.agents/skills/chore-intake/scripts/chore_intake.py \
  --config ~/.config/chore-intake/config.json init

# One-shot catch-up / smoke check
/usr/bin/python3 -I -B ~/.agents/skills/chore-intake/scripts/chore_intake.py \
  --config ~/.config/chore-intake/config.json reconcile

# Inspect queue and routed sessions
/usr/bin/python3 -I -B ~/.agents/skills/chore-intake/scripts/chore_intake.py \
  --config ~/.config/chore-intake/config.json status

# Enqueue a PR URL, Slack permalink, or `!carbon` note directly from CLI
/usr/bin/python3 -I -B ~/.agents/skills/chore-intake/scripts/chore_intake.py \
  --config ~/.config/chore-intake/config.json enqueue "PR review of https://github.com/org/repo/pull/42"
```

To run continuously on macOS, render
[assets/launchd.plist.template](assets/launchd.plist.template) into
`~/Library/LaunchAgents/` and load it with
`launchctl bootstrap "gui/$(id -u)" <plist>`. Point `__SKILL_DIR__` at a path
outside `~/Documents` (such as `~/.agent-skills/chore-intake` or
`~/.local/share/chore-intake`), because macOS TCC blocks background `launchd`
processes from reading `~/Documents`.
