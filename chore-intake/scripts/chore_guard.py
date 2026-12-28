"""Parameterized mechanical Turn-1 PreToolUse guard for `CHORE_TICKET=1` sessions.

Enforces unattended `--mode full-access` safety:
- Turn 1 (before an affirmative owner GUI `msg_%` reply in Paseo's timeline DB):
  restricts file/shell/git/Python writes to isolated worktrees, agent scratch, and
  `/tmp`; requires `--draft` on `gh pr create`; blocks destructive remote/storage
  commands, Paseo escapes, and Slack writes; scopes Paseo title updates to self.
- Turn 2 (after an affirmative owner GUI reply): unlocks Slack replies and
  workspace writes, while requiring `CHORE_ALLOW_EXECUTE=1` on mutating commands
  and continuing to protect control-plane files and `--draft` / `--force-with-lease`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import sys
from typing import Any

DEFAULT_PROTECTED_CONTROL_DIRS = (
    ".paseo",
    ".config",
    ".gemini/config",
    ".claude",
    ".codex",
    "Library/LaunchAgents",
)
DEFAULT_PROTECTED_FILES = (
    "paseo.db",
    "chore_intake.sqlite3",
    "slack-credentials.json",
    "chore_guard.py",
    "hooks.json",
    "folders.json",
)
DEFAULT_PROTECTED_MOUNT_PREFIXES = ("/mnt/", "/srv/")
DEFAULT_SAFE_SUDO_SUBCOMMANDS = (
    "true",
    "id",
    "stat",
    "ls",
    "du",
    "df",
    "head",
    "tail",
    "wc",
    "cat",
)

PASEO_TURN1_ALLOW = frozenset(
    {
        "list_hosts",
        "list_workspaces",
        "inspect_workspace",
        "update_workspace",
        "rename_workspace",
        "list_agents",
        "get_agent_status",
        "get_agent_activity",
        "list_profiles",
        "list_providers",
        "list_models",
        "inspect_provider",
        "update_agent",
        "show_in_artifacts_panel",
    }
)
SLACK_TURN1_ALLOW = frozenset(
    {
        "slack_read_channel",
        "slack_read_thread",
        "slack_read_canvas",
        "slack_read_user_profile",
        "slack_search_public",
        "slack_search_public_and_private",
        "slack_search_channels",
        "slack_search_users",
        "slack_list_channel_members",
        "slack_list_user_channels",
        "slack_get_thread",
        "slack_get_channel_history",
        "slack_list_channels",
        "slack_get_channel_info",
        "slack_get_user",
        "slack_search_messages",
    }
)

OWNER_HOLD_OR_REFUSAL_RE = re.compile(
    r"^\s*(?:no\b|nope\b|stop\b|cancel\b|abort\b|wait\b|hold\b|don'?t\b|do\s+not\b)"
    r"|\b(?:do\s+not|don'?t)\s+(?:execute|run|delete|wipe|merge|send|proceed|apply)\b",
    re.I,
)
HEREDOC_RE = re.compile(r"<<[-~]?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?[^\n]*\n(.*?)(?:\n\1(?=\n|$)|$)", re.S)
APPLY_PATCH_PATH_RE = re.compile(
    r"^(?:\*\*\* (?:Add|Update|Delete) File:\s*(.+?)|\*\*\* Move to:\s*(.+?)|(?:\+\+\+|---) [ab]/(.+?))\s*$",
    re.M,
)
PYTHON_FS_DELETE_RE = re.compile(r"(?:os\.(?:unlink|remove|rmdir|removedirs)|shutil\.rmtree|\.unlink\s*\()")
PYTHON_FS_MUTATE_RE = re.compile(
    r"(?:os\.(?:unlink|remove|rmdir|removedirs|rename|replace|chmod|chown|symlink|makedirs|mkdir)"
    r"|shutil\.(?:rmtree|move|copy|copy2|copytree)"
    r"|\.(?:unlink|rmdir|write_text|write_bytes|replace|rename)\s*\("
    r"|\bopen\s*\([^)]*,\s*['\"][wa+x])"
)
PYTHON_STRING_PATH_RE = re.compile(r"['\"]((?:~|/|\.\./)[^'\"]+)['\"]")
SLACK_WRITE_URL_RE = re.compile(
    r"slack\.com/api/(?:chat\.|reactions\.(?:add|remove)|files\.|conversations\.(?:create|invite|kick|archive|rename|set))",
    re.I,
)
CURL_WRITE_FLAG_RE = re.compile(
    r"^(?:-d|--data(?:-\w+)?|--json|-F|--form(?:-string)?|-T|--upload-file|--post-(?:data|file))$",
    re.I,
)
SUDO_DANGEROUS_ARG_RE = re.compile(r"^(?:-[a-zA-Z]*f[a-zA-Z]*|--delete|-delete|-exec|-execdir|-ok|-fprint)$")

PREFIX_WRAPPERS = frozenset({"nohup", "nice", "time", "command", "builtin"})
SHELL_SINKS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "eval"})
SCRIPT_INTERPRETERS = frozenset({"python", "python3", "perl", "ruby", "node"})
LOCAL_FS_WRITE_CMDS = frozenset(
    {"rm", "unlink", "rmdir", "mv", "cp", "install", "chmod", "chown", "truncate", "shred", "touch", "mkdir", "ln", "tee", "patch"}
)
PASEO_MUTATING_SUBCMDS = frozenset(
    {"run", "send", "agent", "workspace", "terminal", "schedule", "heartbeat", "script", "delete", "stop", "archive", "mode", "permit"}
)
RCLONE_MUTATING_SUBCMDS = frozenset(
    {"delete", "deletefile", "purge", "sync", "move", "moveto", "rmdirs", "copy", "copyto", "mkdir", "touch"}
)
GIT_TURN1_MUTATING_SUBCMDS = frozenset(
    {"commit", "checkout", "switch", "reset", "clean", "merge", "rebase", "cherry-pick", "revert", "stash", "apply", "am", "rm", "mv", "push", "tag"}
)
GIT_TWO_ARG_OPTS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"})
GH_TWO_ARG_OPTS = frozenset({"-R", "--repo", "--hostname"})
PASEO_TWO_ARG_OPTS = frozenset({"--home", "--profile", "--server", "-s"})
AWS_TWO_ARG_OPTS = frozenset({"--profile", "--region", "--endpoint-url", "--output", "--cli-connect-timeout", "--cli-read-timeout"})
SSH_TWO_ARG_OPTS = frozenset({"-i", "-l", "-o", "-p", "-F", "-J", "-L", "-R", "-D", "-W", "-b", "-c", "-E", "-I", "-m", "-O", "-Q", "-S", "-w"})
SLURM_TWO_ARG_OPTS = frozenset(
    {
        "-p",
        "--partition",
        "-A",
        "--account",
        "-q",
        "--qos",
        "-t",
        "--time",
        "-n",
        "--ntasks",
        "-N",
        "--nodes",
        "-c",
        "--cpus-per-task",
        "--gres",
        "--gpus",
        "-J",
        "--job-name",
        "-w",
        "--nodelist",
        "-x",
        "--exclude",
        "--mem",
        "--mem-per-cpu",
        "-o",
        "--output",
        "-e",
        "--error",
        "-D",
        "--chdir",
        "--container-image",
        "--container-mounts",
        "--export",
    }
)
RCLONE_TWO_ARG_OPTS = frozenset(
    {
        "--config",
        "--transfers",
        "--checkers",
        "--bwlimit",
        "--contimeout",
        "--timeout",
        "--retries",
        "--low-level-retries",
        "--log-file",
        "--log-level",
        "--filter",
        "--include",
        "--exclude",
        "--max-age",
        "--min-age",
        "--max-size",
        "--min-size",
    }
)


def _skip_cli_opts(vals: list[str], two_arg_opts: frozenset[str]) -> list[str]:
    """Strip leading CLI options (including two-token `--opt val` flags) before the subcommand."""
    i = 0
    n = len(vals)
    while i < n:
        v = vals[i]
        if v == "--":
            return vals[i + 1 :]
        if v in two_arg_opts:
            i += 2
            continue
        if v.startswith("-"):
            i += 1
            continue
        break
    return vals[i:]


def _parse_git_invocation(vals: list[str], default_cwd: str) -> tuple[str, str, list[str]]:
    """Return `(effective_git_dir, subcmd, sub_args)` after stripping global git options."""
    git_dir = default_cwd
    i = 0
    n = len(vals)
    while i < n:
        v = vals[i]
        if v in ("-C", "--work-tree") and i + 1 < n:
            git_dir = vals[i + 1]
            i += 2
            continue
        if v.startswith("--work-tree="):
            git_dir = v.split("=", 1)[1]
            i += 1
            continue
        if v in GIT_TWO_ARG_OPTS and i + 1 < n:
            i += 2
            continue
        if v.startswith("-"):
            i += 1
            continue
        break
    if i >= n:
        return (git_dir, "", [])
    return (git_dir, vals[i], vals[i + 1 :])


def load_guard_policy(config_path: str | Path | None = None, home: Path | None = None) -> dict[str, Any]:
    resolved_home = home or Path.home()
    cand = (
        Path(config_path).expanduser()
        if config_path
        else Path(os.environ.get("CHORE_INTAKED_CONFIG") or (resolved_home / ".config/chore-intake/config.json"))
    )
    if cand.is_file():
        try:
            parsed = json.loads(cand.read_text(encoding="utf-8"))
            if isinstance(parsed, dict) and isinstance(parsed.get("guard"), dict):
                return parsed["guard"]
        except (OSError, ValueError):
            pass
    return {}


def paseo_has_any_owner_reply(paseo_home: str | Path | None, agent_id: str | None) -> bool:
    """Return True if the owner has sent ANY GUI `msg_%` message in `agent_id` after Turn 1 began."""
    return _query_owner_reply(paseo_home, agent_id, require_affirmative=False)


def paseo_has_owner_reply(paseo_home: str | Path | None, agent_id: str | None) -> bool:
    """Return True iff the latest GUI `msg_%` owner reply after Turn 1 is not a hold/stop/refusal."""
    return _query_owner_reply(paseo_home, agent_id, require_affirmative=True)


def _query_owner_reply(paseo_home: str | Path | None, agent_id: str | None, *, require_affirmative: bool) -> bool:
    if not paseo_home or not agent_id:
        return False
    db_path = Path(paseo_home).expanduser() / "paseo.db"
    if not db_path.is_file():
        return False
    uri = f"file:{db_path}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=0.5)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(timeline_rows)").fetchall()}
            select_expr = "u.seq_start, u.row" if "row" in cols else "u.seq_start, NULL"
            row = conn.execute(
                f"""SELECT {select_expr}
                    FROM timeline_scopes s
                    JOIN timeline_rows u ON u.scope_id = s.id
                    WHERE s.agent_id = ? AND s.subagent_id IS NULL
                      AND u.retired_by IS NULL AND u.item_type = 'user_message'
                      AND COALESCE(u.client_message_id, '') LIKE 'msg_%'
                      AND u.seq_start > (
                        SELECT MIN(a.seq_start)
                        FROM timeline_rows a
                        WHERE a.scope_id = s.id AND a.retired_by IS NULL
                          AND a.item_type = 'assistant_message'
                      )
                    ORDER BY u.seq_start DESC
                    LIMIT 1""",
                (str(agent_id),),
            ).fetchone()
            if not row:
                return False
            if not require_affirmative or row[1] is None:
                return True
            try:
                payload = json.loads(row[1])
                text = str(((payload.get("item") or {}).get("text")) or "").strip()
            except (ValueError, TypeError, AttributeError):
                return True
            if not text:
                return False
            if OWNER_HOLD_OR_REFUSAL_RE.search(text):
                return False
            return True
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def _resolve_with_cwd(target_path: str | None, cwd: str, home: Path | None) -> Path | None:
    if not target_path or home is None:
        return None
    home_str = str(home.expanduser())
    expanded = str(target_path).replace("${HOME}", home_str).replace("$HOME", home_str)
    if expanded.startswith("~"):
        expanded = home_str + expanded[1:]
    p = Path(expanded)
    if not p.is_absolute():
        base = Path(cwd).expanduser() if cwd else Path(home_str)
        if not base.is_absolute():
            base = Path(home_str) / base
        p = base / p
    try:
        return p.resolve()
    except OSError:
        return None


def _protected_path(
    target_path: str | None,
    home: Path | None,
    protected_dirs: tuple[str, ...],
    cwd: str = "",
) -> Path | None:
    resolved = _resolve_with_cwd(target_path, cwd, home)
    if resolved is None or home is None:
        return None
    home_res = home.expanduser().resolve()
    for rel in protected_dirs:
        prot = (home_res / rel).resolve()
        if resolved == prot or prot in resolved.parents:
            rel_parts = resolved.relative_to(prot).parts
            if rel in (".paseo", ".claude") and rel_parts[:1] == ("worktrees",):
                return None
            return prot
    return None


def _turn1_write_allowed(
    target_path: str | None,
    home: Path | None,
    extra_writable: tuple[str, ...],
    protected_dirs: tuple[str, ...] = DEFAULT_PROTECTED_CONTROL_DIRS,
    cwd: str = "",
) -> bool:
    """In Turn 1 (`--mode full-access`), allow writes ONLY in isolated worktrees, scratch, and `/tmp`."""
    if not target_path or home is None:
        return False
    if str(target_path).strip() == "/dev/null":
        return True
    if _protected_path(target_path, home, protected_dirs, cwd=cwd) is not None:
        return False
    resolved = _resolve_with_cwd(target_path, cwd, home)
    if resolved is None:
        return False
    home_res = home.expanduser().resolve()
    for prefix in extra_writable:
        cand = _resolve_with_cwd(prefix, "", home)
        if cand is not None and (resolved == cand or cand in resolved.parents):
            return True
    if resolved == home_res or home_res in resolved.parents:
        brain_root = (home_res / ".gemini/antigravity-cli/brain").resolve()
        if resolved == brain_root or brain_root in resolved.parents:
            return True
        for wt_base in (home_res / ".paseo/worktrees", home_res / ".claude/worktrees"):
            wb = wt_base.resolve()
            if wb in resolved.parents:
                return True
        rel_parts = resolved.relative_to(home_res).parts
        # Allow `~/<repo>-worktrees/<wt>/...` or `~/Documents/<repo>-worktrees/<wt>/...`,
        # never arbitrary nested `worktrees/` folders inside a primary repository checkout.
        if len(rel_parts) >= 2 and rel_parts[0].endswith(("-worktrees", "_worktrees", "-wt")):
            return True
        if len(rel_parts) >= 3 and rel_parts[0] == "Documents" and rel_parts[1].endswith(("-worktrees", "_worktrees", "-wt")):
            return True
        return False
    s = str(resolved)
    if s.startswith(("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/")) or s in ("/tmp", "/private/tmp"):
        return True
    tmp_env = os.environ.get("TMPDIR")
    if tmp_env:
        try:
            tp = Path(tmp_env).resolve()
            if tp != home_res and home_res not in tp.parents and (resolved == tp or tp in resolved.parents):
                return True
        except OSError:
            pass
    return False


def extract_target_files(tool_name: str, args: Any) -> list[str]:
    """Extract all target file paths from single-file and multi-file edit/patch tools."""
    if not isinstance(args, dict):
        return []
    out: list[str] = []
    for key in ("Path", "file_path", "TargetFile", "notebook_path"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            out.append(val.strip())
    if tool_name == "apply_patch" or "patch" in args or (tool_name in ("apply_patch", "Patch") and "input" in args):
        patch_text = str(args.get("input") or args.get("patch") or "")
        for m in APPLY_PATCH_PATH_RE.finditer(patch_text):
            cand = (m.group(1) or m.group(2) or m.group(3) or "").strip()
            if cand and cand != "/dev/null" and cand not in out:
                out.append(cand)
    return out


def _mcp_target(tool_name: str, args: Any) -> tuple[str, str, dict[str, Any]]:
    if tool_name == "call_mcp_tool" and isinstance(args, dict):
        return (
            str(args.get("ServerName") or ""),
            str(args.get("ToolName") or ""),
            args.get("Arguments") if isinstance(args.get("Arguments"), dict) else {},
        )
    if tool_name.startswith("mcp__"):
        parts = tool_name.split("__", 2)
        if len(parts) == 3:
            return (parts[1], parts[2], args if isinstance(args, dict) else {})
    return ("", "", {})


def _extract_subshells(text: str) -> list[str]:
    """Extract `$(...)` and `` `...` `` command substitutions outside single quotes."""
    subs: list[str] = []
    n = len(text)
    i = 0
    in_single = False
    in_double = False
    while i < n:
        ch = text[i]
        if ch == "\\" and not in_single:
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            i += 1
            continue
        if not in_single:
            if text[i : i + 2] == "$(":
                depth = 1
                j = i + 2
                sq = False
                dq = False
                while j < n and depth > 0:
                    c2 = text[j]
                    if c2 == "\\" and not sq:
                        j += 2
                        continue
                    if c2 == "'" and not dq:
                        sq = not sq
                    elif c2 == '"' and not sq:
                        dq = not dq
                    elif not sq and not dq:
                        if c2 == "(":
                            depth += 1
                        elif c2 == ")":
                            depth -= 1
                    j += 1
                inner = text[i + 2 : j - 1].strip()
                if inner:
                    subs.append(inner)
                i = j
                continue
            if ch == "`":
                j = i + 1
                while j < n:
                    if text[j] == "\\":
                        j += 2
                        continue
                    if text[j] == "`":
                        break
                    j += 1
                inner = text[i + 1 : j].strip()
                if inner:
                    subs.append(inner)
                i = j + 1
                continue
        i += 1
    return subs


def _split_top_level(text: str, seps: tuple[str, ...]) -> list[str]:
    parts: list[str] = []
    start = 0
    quote: str | None = None
    paren = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and quote != "'":
            i += 2
            continue
        if quote is not None:
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "(":
            paren += 1
            i += 1
            continue
        if ch == ")" and paren > 0:
            paren -= 1
            i += 1
            continue
        if paren == 0:
            matched = ""
            for sep in seps:
                if text.startswith(sep, i):
                    matched = sep
                    break
            if matched:
                parts.append(text[start:i])
                i += len(matched)
                start = i
                continue
        i += 1
    parts.append(text[start:])
    return [p for p in parts if p.strip()]


def _tokenize_segment(seg: str) -> tuple[list[tuple[str, bool]], list[tuple[str, str]]]:
    """Parse a shell segment into `(unquoted_value, was_quoted)` tokens and `(op, target)` redirects."""
    raw_items: list[tuple[str, str, bool]] = []
    i = 0
    n = len(seg)
    while i < n:
        while i < n and seg[i] in " \t\r":
            i += 1
        if i >= n or seg[i] == "#":
            break
        # Check redirection operators (`<<<`, `>>`, `&>>`, `&>`, `2>&1`, `2>`, `>`, `<`).
        m_red = re.match(r"^(?:<<<|&>>|&>|[0-9]*>>|[0-9]*>&[0-9]+|[0-9]*>|[0-9]*<)", seg[i:])
        if m_red:
            op = m_red.group(0)
            raw_items.append(("OP", op, False))
            i += len(op)
            continue
        buf: list[str] = []
        was_quoted = False
        while i < n and seg[i] not in " \t\r<>":
            ch = seg[i]
            if ch == "\\":
                if i + 1 < n:
                    buf.append(seg[i + 1])
                    i += 2
                else:
                    i += 1
                continue
            if ch == "'":
                was_quoted = True
                i += 1
                while i < n and seg[i] != "'":
                    buf.append(seg[i])
                    i += 1
                i += 1
                continue
            if ch == '"':
                was_quoted = True
                i += 1
                while i < n and seg[i] != '"':
                    if seg[i] == "\\" and i + 1 < n and seg[i + 1] in ('"', "\\", "$", "`"):
                        buf.append(seg[i + 1])
                        i += 2
                    else:
                        buf.append(seg[i])
                        i += 1
                i += 1
                continue
            buf.append(ch)
            i += 1
        raw_items.append(("TOK", "".join(buf), was_quoted))

    tokens: list[tuple[str, bool]] = []
    redirects: list[tuple[str, str]] = []
    idx = 0
    while idx < len(raw_items):
        kind, val, quoted = raw_items[idx]
        if kind == "OP":
            if "<<" not in val and "&" not in val[-2:] and idx + 1 < len(raw_items) and raw_items[idx + 1][0] == "TOK":
                redirects.append((val, raw_items[idx + 1][1]))
                idx += 2
                continue
            if val == "<<<" and idx + 1 < len(raw_items) and raw_items[idx + 1][0] == "TOK":
                redirects.append(("<<<", raw_items[idx + 1][1]))
                idx += 2
                continue
            redirects.append((val, ""))
            idx += 1
            continue
        tokens.append((val, quoted))
        idx += 1
    return tokens, redirects


def _unwrap_command_head(tokens: list[tuple[str, bool]]) -> tuple[str, str, list[tuple[str, bool]], list[str]]:
    """Strip leading `VAR=val`, `env`, `nohup`, `timeout`, `uv run`, `xargs` to find `(raw_cmd, exe_name, rest, env_vars)`."""
    idx = 0
    env_vars: list[str] = []
    n = len(tokens)
    while idx < n:
        tok, quoted = tokens[idx]
        if not quoted and tok == "{":
            idx += 1
            continue
        if not quoted and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok):
            env_vars.append(tok)
            idx += 1
            continue
        base = Path(tok).name
        if base == "env":
            idx += 1
            while idx < n:
                t2, q2 = tokens[idx]
                if not q2 and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t2):
                    env_vars.append(t2)
                    idx += 1
                elif t2 in ("-u", "--unset", "-C", "--chdir", "-S") and idx + 1 < n:
                    idx += 2
                elif t2.startswith("-"):
                    idx += 1
                else:
                    break
            continue
        if base in PREFIX_WRAPPERS:
            idx += 1
            while idx < n and tokens[idx][0].startswith("-"):
                idx += 1
            continue
        if base == "timeout":
            idx += 1
            while idx < n and tokens[idx][0].startswith("-"):
                if tokens[idx][0] in ("-k", "-s") and idx + 1 < n:
                    idx += 2
                else:
                    idx += 1
            if idx < n:
                idx += 1  # duration
            continue
        if base == "uv" and idx + 1 < n:
            j = idx + 1
            while j < n and tokens[j][0].startswith("-"):
                if tokens[j][0] in ("--directory", "--project") and j + 1 < n:
                    j += 2
                else:
                    j += 1
            if j < n and tokens[j][0] == "run":
                j += 1
                while j < n and tokens[j][0].startswith("-"):
                    if tokens[j][0] in ("--with", "-p", "--python") and j + 1 < n:
                        j += 2
                    else:
                        j += 1
                idx = j
                continue
        if base == "xargs":
            idx += 1
            while idx < n and tokens[idx][0].startswith("-"):
                if tokens[idx][0] in ("-I", "-L", "-n", "-P", "-d", "-s") and idx + 1 < n:
                    idx += 2
                else:
                    idx += 1
            continue
        break

    if idx >= n:
        return ("", "", [], env_vars)
    raw_cmd = tokens[idx][0]
    if "PASEO_CLI" in raw_cmd:
        exe = "paseo"
    else:
        exe = Path(raw_cmd).name
        if re.fullmatch(r"python3?\.\d+", exe):
            exe = "python3"
    rest_slice = tokens[idx + 1 :]
    while rest_slice and not rest_slice[-1][1] and rest_slice[-1][0] == "}":
        rest_slice = rest_slice[:-1]
    return (raw_cmd, exe, rest_slice, env_vars)


def _prose_skip_indices(exe: str, rest: list[tuple[str, bool]]) -> set[int]:
    """Indices in `rest` that hold commit/PR prose descriptions rather than shell arguments."""
    skip: set[int] = set()
    vals = [t[0] for t in rest]
    if exe == "git":
        _gdir, gsub, _gargs = _parse_git_invocation(vals, "")
        if gsub == "commit":
            for i, v in enumerate(vals):
                if v in ("-m", "--message") and i + 1 < len(vals):
                    skip.add(i + 1)
    elif exe == "gh":
        gh_sub = _skip_cli_opts(vals, GH_TWO_ARG_OPTS)
        if gh_sub[:2] == ["pr", "create"]:
            for i, v in enumerate(vals):
                if v in ("-b", "--body", "-t", "--title") and i + 1 < len(vals):
                    skip.add(i + 1)
    return skip


def _is_remote_wrapper(raw_cmd: str, exe: str, remote_wrappers: tuple[str, ...]) -> bool:
    if exe in ("ssh", "sbatch", "srun"):
        return True
    return any(raw_cmd == w or raw_cmd.endswith("/" + w) for w in remote_wrappers)


def _unwrap_group_segment(seg: str) -> tuple[str | None, str]:
    """If `seg` starts with a `(...)` subshell or `{ ... }` group, return `(inner_body, trailing_remainder)`."""
    s = seg.lstrip()
    if not s or s[0] not in ("(", "{"):
        return (None, seg)
    open_ch = s[0]
    close_ch = ")" if open_ch == "(" else "}"
    depth = 0
    quote: str | None = None
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "\\" and quote != "'":
            i += 2
            continue
        if quote is not None:
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                inner = s[1:i].strip()
                trailing = s[i + 1 :].strip()
                return (inner, trailing)
        i += 1
    return (None, seg)


def _check_command_tree(
    command: str,
    *,
    cwd: str,
    home: Path,
    owner_replied: bool,
    policy: dict[str, Any],
) -> tuple[str, bool]:
    """Return `(reason, always_block)` where `always_block=True` blocks even with `CHORE_ALLOW_EXECUTE=1`."""
    protected_dirs = tuple(str(d) for d in (policy.get("protected_control_dirs") or DEFAULT_PROTECTED_CONTROL_DIRS))
    protected_files = DEFAULT_PROTECTED_FILES + tuple(str(f) for f in (policy.get("extra_protected_files") or ()))
    mounts = tuple(str(m) for m in (policy.get("protected_mount_prefixes") or DEFAULT_PROTECTED_MOUNT_PREFIXES))
    remote_wrappers = tuple(str(w) for w in (policy.get("remote_wrappers") or ()))
    extra_mut_res = tuple(re.compile(str(p), re.I) for p in (policy.get("extra_mutating_patterns") or ()))
    safe_sudo = frozenset(str(s) for s in (policy.get("safe_sudo_subcommands") or DEFAULT_SAFE_SUDO_SUBCOMMANDS))
    extra_wt = tuple(str(x) for x in (policy.get("turn1_writable_dirs") or ()))

    queue: list[tuple[str, int, bool, str]] = [(command, 0, False, cwd)]
    seen: set[tuple[str, bool, str]] = set()

    while queue:
        cur, depth, in_remote, item_cwd = queue.pop(0)
        if not cur or (cur, in_remote, item_cwd) in seen or depth > 4:
            continue
        seen.add((cur, in_remote, item_cwd))
        cur_cwd = item_cwd

        for sub in _extract_subshells(cur):
            queue.append((sub, depth + 1, in_remote, cur_cwd))

        heredoc_bodies = [m.group(2) for m in HEREDOC_RE.finditer(cur)]
        no_hd = HEREDOC_RE.sub(" ", cur)

        for pipeline in _split_top_level(no_hd, ("&&", "||", ";", "\n")):
            pipe_segs = _split_top_level(pipeline, ("|",))
            parsed_segs = []
            for seg in pipe_segs:
                grp_inner, grp_tail = _unwrap_group_segment(seg)
                if grp_inner is not None:
                    queue.append((grp_inner, depth + 1, in_remote, cur_cwd))
                    seg = grp_tail
                toks, reds = _tokenize_segment(seg)
                raw_cmd, exe, rest, env_vars = _unwrap_command_head(toks)
                parsed_segs.append((seg, toks, reds, raw_cmd, exe, rest, env_vars))

            # If a pipeline pipes into `sh`/`bash`/`python3`/`eval` (stdin code execution), enqueue upstream payloads!
            for idx, (_seg, _toks, _reds, _rc, exe, rest, _ev) in enumerate(parsed_segs):
                rest_vals = [t[0] for t in rest]
                reads_stdin_code = exe in SHELL_SINKS or (
                    exe in SCRIPT_INTERPRETERS and not any(not v.startswith("-") for v in rest_vals)
                )
                if idx > 0 and reads_stdin_code:
                    for up_seg in parsed_segs[:idx]:
                        for val, _q in up_seg[5]:
                            if val:
                                queue.append((val, depth + 1, in_remote, cur_cwd))
                    for hb in heredoc_bodies:
                        queue.append((hb, depth + 1, in_remote, cur_cwd))

            for _seg, _toks, reds, raw_cmd, exe, rest, _ev in parsed_segs:
                for op, rtarget in reds:
                    if op == "<<<" and rtarget and (exe in SHELL_SINKS or exe in SCRIPT_INTERPRETERS or _is_remote_wrapper(raw_cmd, exe, remote_wrappers)):
                        queue.append((rtarget, depth + 1, in_remote or _is_remote_wrapper(raw_cmd, exe, remote_wrappers), cur_cwd))
                    elif ">" in op and rtarget and rtarget != "/dev/null":
                        if _protected_path(rtarget, home, protected_dirs, cwd=cur_cwd) is not None or any(
                            Path(rtarget).name == pf for pf in protected_files
                        ):
                            return ("control-plane file redirect", True)
                        resolved_rt = _resolve_with_cwd(rtarget, cur_cwd, home)
                        rt_str = str(resolved_rt) if resolved_rt else rtarget
                        if any(rt_str.startswith(m) or rtarget.startswith(m) for m in mounts):
                            return ("shared-mount output redirect", False)
                        if not owner_replied and not _turn1_write_allowed(rtarget, home, extra_wt, protected_dirs, cwd=cur_cwd):
                            return (f"Turn-1 output redirect outside worktree ({rtarget})", False)

                if not exe:
                    continue

                rest_vals = [t[0] for t in rest]

                # Track `cd` / `pushd` across sequential segments (only in non-piped single-segment pipelines).
                if exe in ("cd", "pushd") and len(parsed_segs) == 1:
                    cd_args = [v for v in rest_vals if not v.startswith("-")]
                    if not cd_args or cd_args[0] in ("~", "-"):
                        cur_cwd = str(home)
                    else:
                        resolved_cd = _resolve_with_cwd(cd_args[0], cur_cwd, home)
                        cur_cwd = str(resolved_cd) if resolved_cd is not None else str(home)
                    continue

                skip_prose = _prose_skip_indices(exe, rest)
                active_vals = [v for i, v in enumerate(rest_vals) if i not in skip_prose]

                # Enqueue nested code for shells, script interpreters (including attached `-c"..."`), and remote/Slurm wrappers.
                remote_here = in_remote or _is_remote_wrapper(raw_cmd, exe, remote_wrappers)
                if exe in SHELL_SINKS or exe in SCRIPT_INTERPRETERS:
                    flagged_inline = False
                    for i, v in enumerate(rest_vals):
                        if (re.match(r"^-[A-Za-z0-9]*[ce]$", v) or v == "--eval") and i + 1 < len(rest_vals):
                            flagged_inline = True
                            queue.append((rest_vals[i + 1], depth + 1, remote_here, cur_cwd))
                        else:
                            m_att = re.match(r"^(?:-[A-Za-z0-9]*[ce]|--eval=)(.+)$", v, re.S)
                            if m_att:
                                flagged_inline = True
                                queue.append((m_att.group(1), depth + 1, remote_here, cur_cwd))
                    if not flagged_inline:
                        for hb in heredoc_bodies:
                            queue.append((hb, depth + 1, remote_here, cur_cwd))
                        for v in rest_vals:
                            if v.startswith("-"):
                                continue
                            resolved_script = _resolve_with_cwd(v, cur_cwd, home)
                            if resolved_script and resolved_script.is_file() and resolved_script.stat().st_size <= 65536:
                                try:
                                    queue.append((resolved_script.read_text(errors="ignore"), depth + 1, remote_here, cur_cwd))
                                except OSError:
                                    pass
                            break
                elif _is_remote_wrapper(raw_cmd, exe, remote_wrappers):
                    for hb in heredoc_bodies:
                        queue.append((hb, depth + 1, True, cur_cwd))
                    for i, v in enumerate(rest_vals):
                        if v == "--wrap" and i + 1 < len(rest_vals):
                            queue.append((rest_vals[i + 1], depth + 1, True, cur_cwd))
                        elif v.startswith("--wrap="):
                            queue.append((v.split("=", 1)[1], depth + 1, True, cur_cwd))
                    if "--" in rest_vals:
                        dash_tail = rest_vals[rest_vals.index("--") + 1 :]
                        if dash_tail:
                            payload = dash_tail[0] if len(dash_tail) == 1 else shlex.join(dash_tail)
                            queue.append((payload, depth + 1, True, cur_cwd))
                    elif exe == "sbatch":
                        sbatch_pos = _skip_cli_opts(rest_vals, SLURM_TWO_ARG_OPTS | frozenset({"--wrap"}))
                        if sbatch_pos:
                            resolved_script = _resolve_with_cwd(sbatch_pos[0], cur_cwd, home)
                            if resolved_script and resolved_script.is_file() and resolved_script.stat().st_size <= 65536:
                                try:
                                    queue.append((resolved_script.read_text(errors="ignore"), depth + 1, True, cur_cwd))
                                except OSError:
                                    pass
                    elif exe == "ssh":
                        ssh_pos = _skip_cli_opts(rest_vals, SSH_TWO_ARG_OPTS)
                        if len(ssh_pos) >= 2:
                            tail = ssh_pos[1:]
                            payload = tail[0] if len(tail) == 1 else shlex.join(tail)
                            queue.append((payload, depth + 1, True, cur_cwd))
                    elif exe == "srun":
                        srun_pos = _skip_cli_opts(rest_vals, SLURM_TWO_ARG_OPTS)
                        if srun_pos:
                            resolved_script = _resolve_with_cwd(srun_pos[0], cur_cwd, home)
                            if len(srun_pos) == 1 and resolved_script and resolved_script.is_file() and resolved_script.stat().st_size <= 65536:
                                try:
                                    queue.append((resolved_script.read_text(errors="ignore"), depth + 1, True, cur_cwd))
                                except OSError:
                                    pass
                            else:
                                payload = srun_pos[0] if len(srun_pos) == 1 else shlex.join(srun_pos)
                                queue.append((payload, depth + 1, True, cur_cwd))
                    else:
                        wrap_pos = _skip_cli_opts(rest_vals, SLURM_TWO_ARG_OPTS | SSH_TWO_ARG_OPTS)
                        if wrap_pos and (wrap_pos[0].startswith(("submit-", "dev-")) or wrap_pos[0] in ("exec", "run")):
                            wrap_pos = _skip_cli_opts(wrap_pos[1:], SLURM_TWO_ARG_OPTS | SSH_TWO_ARG_OPTS)
                        if wrap_pos:
                            payload = wrap_pos[0] if len(wrap_pos) == 1 else shlex.join(wrap_pos)
                            queue.append((payload, depth + 1, True, cur_cwd))

                # Unsudoed `find` with `-delete`, `-fprint*`, or `-exec*`/`-ok*`.
                if exe == "find":
                    find_roots: list[str] = []
                    for v in rest_vals:
                        if v in ("-H", "-L", "-P", "-E", "-X", "-s", "-x"):
                            continue
                        if v.startswith("-") or v in ("!", "("):
                            break
                        find_roots.append(v)
                    if not find_roots:
                        find_roots = [cur_cwd or str(home)]
                    if "-delete" in rest_vals:
                        for fr in find_roots:
                            if _protected_path(fr, home, protected_dirs, cwd=cur_cwd) is not None:
                                return ("control-plane mutation (find -delete)", True)
                            res_fr = _resolve_with_cwd(fr, cur_cwd, home)
                            fr_s = str(res_fr) if res_fr else fr
                            if any(fr_s.startswith(m) or fr.startswith(m) for m in mounts):
                                return ("find -delete on shared storage mount", False)
                            if not owner_replied and not _turn1_write_allowed(fr, home, extra_wt, protected_dirs, cwd=cur_cwd):
                                return ("Turn-1 'find -delete' outside isolated worktree", False)
                    for i, v in enumerate(rest_vals):
                        if v in ("-fprint", "-fprint0", "-fls") and i + 1 < len(rest_vals):
                            fp_out = rest_vals[i + 1]
                            if _protected_path(fp_out, home, protected_dirs, cwd=cur_cwd) is not None:
                                return ("control-plane mutation (find -fprint)", True)
                            if not owner_replied and not _turn1_write_allowed(fp_out, home, extra_wt, protected_dirs, cwd=cur_cwd):
                                return ("Turn-1 'find -fprint' outside isolated worktree", False)
                        elif v == "-fprintf" and i + 1 < len(rest_vals):
                            fp_out = rest_vals[i + 1]
                            if _protected_path(fp_out, home, protected_dirs, cwd=cur_cwd) is not None:
                                return ("control-plane mutation (find -fprintf)", True)
                            if not owner_replied and not _turn1_write_allowed(fp_out, home, extra_wt, protected_dirs, cwd=cur_cwd):
                                return ("Turn-1 'find -fprintf' outside isolated worktree", False)
                        elif v in ("-exec", "-execdir", "-ok", "-okdir"):
                            end_j = i + 1
                            while end_j < len(rest_vals) and rest_vals[end_j] not in (";", "+"):
                                end_j += 1
                            exec_slice = rest_vals[i + 1 : end_j]
                            if exec_slice:
                                for fr in find_roots:
                                    substituted = " ".join(
                                        f'"{fr}"' if tok == "{}" else f'"{tok}"' for tok in exec_slice
                                    )
                                    queue.append((substituted, depth + 1, remote_here, cur_cwd))

                # 1) Universal invariants (blocked even in Turn 2!).
                for v in active_vals:
                    base_name = Path(v).name
                    if base_name in protected_files and exe not in ("ls", "stat", "lsof"):
                        return (f"control-plane file access ({base_name})", True)
                    if _protected_path(v, home, protected_dirs, cwd=cur_cwd) is not None and exe in (
                        "sqlite3",
                        *LOCAL_FS_WRITE_CMDS,
                        "sed",
                        "perl",
                    ):
                        return (f"control-plane mutation ({v})", True)

                gh_sub = _skip_cli_opts(rest_vals, GH_TWO_ARG_OPTS) if exe == "gh" else []
                git_dir, git_subcmd, git_subargs = _parse_git_invocation(rest_vals, cur_cwd) if exe == "git" else ("", "", [])

                if exe == "gh" and gh_sub[:2] == ["pr", "create"]:
                    if "--draft" not in gh_sub and "-d" not in gh_sub:
                        return ("PR guard: 'gh pr create' must include --draft.", True)

                if exe == "git" and git_subcmd == "push":
                    has_raw_force = any(
                        (v in ("-f", "--force") or (v.startswith("-") and not v.startswith("--") and "f" in v[1:]))
                        for v in git_subargs
                        if not v.startswith("--force-with-lease") and v != "--force-if-includes"
                    )
                    if has_raw_force:
                        return ("Git guard: use 'git push --force-with-lease' instead of '--force' or '-f'.", True)

                # 2) External / cluster / PR / Slack / Paseo mutations (blocked in Turn 1; require CHORE_ALLOW_EXECUTE=1 in Turn 2).
                if any(v == "--execute" for v in active_vals):
                    return ("--execute command", False)
                if exe == "paseo":
                    paseo_sub = _skip_cli_opts(rest_vals, PASEO_TWO_ARG_OPTS)
                    if paseo_sub and paseo_sub[0] in PASEO_MUTATING_SUBCMDS:
                        return (f"Paseo CLI '{paseo_sub[0]}' escape", False)
                if exe == "gh":
                    if gh_sub[:1] == ["pr"] and len(gh_sub) >= 2 and gh_sub[1] in {"ready", "merge", "close", "comment", "review", "edit", "reopen"}:
                        return (f"gh pr {gh_sub[1]}", False)
                    if gh_sub[:1] == ["issue"] and len(gh_sub) >= 2 and gh_sub[1] in {"close", "comment", "create", "edit", "delete", "reopen"}:
                        return (f"gh issue {gh_sub[1]}", False)
                    if gh_sub[:1] == ["release"] and len(gh_sub) >= 2 and gh_sub[1] in {"create", "delete", "edit", "upload"}:
                        return (f"gh release {gh_sub[1]}", False)
                    if gh_sub[:1] == ["api"]:
                        for i, v in enumerate(gh_sub[1:], start=1):
                            if v in ("-f", "-F", "--field", "--raw-field", "--input") or v.startswith(("-f", "-F", "--field=", "--raw-field=", "--input=")):
                                return ("non-GET gh api call", False)
                            if v in ("-X", "--method") and i + 1 < len(gh_sub) and gh_sub[i + 1].upper() in {"POST", "PUT", "PATCH", "DELETE"}:
                                return ("non-GET gh api call", False)
                            if re.match(r"^(?:-X|--method=)(?:POST|PUT|PATCH|DELETE)$", v, re.I):
                                return ("non-GET gh api call", False)
                if exe in ("curl", "wget"):
                    for i, v in enumerate(rest_vals):
                        if SLACK_WRITE_URL_RE.search(v):
                            return ("Slack Web API write", False)
                        if CURL_WRITE_FLAG_RE.match(v) or v.startswith(("--data=", "--json=", "--form=", "--upload-file=")):
                            return ("HTTP write request", False)
                        if v in ("-X", "--request") and i + 1 < len(rest_vals) and rest_vals[i + 1].upper() in {"POST", "PUT", "PATCH", "DELETE"}:
                            return ("HTTP write request", False)
                        if re.match(r"^(?:-X|--request=)(?:POST|PUT|PATCH|DELETE)$", v, re.I):
                            return ("HTTP write request", False)
                if exe == "rclone":
                    rclone_sub = _skip_cli_opts(rest_vals, RCLONE_TWO_ARG_OPTS)
                    if rclone_sub and rclone_sub[0] in RCLONE_MUTATING_SUBCMDS:
                        return (f"rclone {rclone_sub[0]}", False)
                if exe == "aws":
                    aws_sub = _skip_cli_opts(rest_vals, AWS_TWO_ARG_OPTS)
                    if len(aws_sub) >= 2 and aws_sub[0] in ("s3", "s3api"):
                        if aws_sub[1] in {"rm", "rb", "mv", "cp", "sync"} or aws_sub[1].startswith(("delete-", "put-")):
                            return (f"aws {aws_sub[0]} {aws_sub[1]}", False)
                if exe == "scancel" or (
                    exe == "scontrol" and rest_vals and rest_vals[0] in {"update", "reboot", "shutdown", "delete", "create"}
                ) or (
                    exe == "sacctmgr" and rest_vals and rest_vals[0] in {"add", "modify", "delete", "remove", "load"}
                ):
                    return (f"Slurm mutation ({exe})", False)
                if exe == "ansible-playbook":
                    if not any(v in {"--check", "-C", "--syntax-check", "--list-hosts", "--list-tasks", "--help", "-h"} for v in rest_vals):
                        return ("ansible-playbook without --check", False)
                if exe == "sudo":
                    rest_after_n = " ".join(rest_vals[1:]) if rest_vals[:1] == ["-n"] else ""
                    safe_sudo_re = re.compile(rf"^(?:{'|'.join(re.escape(s) for s in safe_sudo)})(?:\s|$)")
                    if not rest_after_n or not safe_sudo_re.match(rest_after_n):
                        return ("non-read-only sudo command", False)
                    if any(SUDO_DANGEROUS_ARG_RE.match(v) for v in rest_vals[1:]):
                        return ("non-read-only sudo command", False)
                if exe in (*LOCAL_FS_WRITE_CMDS, "rsync", "dd"):
                    for v in active_vals:
                        res_v = _resolve_with_cwd(v, cur_cwd, home)
                        v_str = str(res_v) if res_v else v
                        if any(v_str.startswith(m) or v.startswith(m) or f":{m}" in v for m in mounts):
                            return (f"{exe} on shared storage mount", False)

                joined_unquoted = " ".join([raw_cmd, *active_vals])
                for rx in extra_mut_res:
                    if rx.search(joined_unquoted):
                        return ("configured mutating command", False)

                if (
                    remote_here
                    or any(m in cur_cwd for m in mounts)
                    or any(any(m in v for m in mounts) for v in active_vals)
                ) and PYTHON_FS_DELETE_RE.search(cur):
                    return ("Python filesystem delete in remote or shared-mount context", False)

                # 3) Turn-1 local workspace confinement (`not owner_replied`).
                if not owner_replied:
                    if exe in LOCAL_FS_WRITE_CMDS:
                        path_args = [v for v in active_vals if v and not v.startswith("-")]
                        if exe in ("chmod", "chown") and len(path_args) >= 2:
                            path_args = path_args[1:]
                        if not path_args or any(
                            not _turn1_write_allowed(p, home, extra_wt, protected_dirs, cwd=cur_cwd) for p in path_args
                        ):
                            return (f"Turn-1 local '{exe}' outside isolated worktree", False)
                    if exe in ("sed", "perl") and any(
                        v == "--in-place" or v.startswith("--in-place=") or re.match(r"^-[A-Za-z]*i", v)
                        for v in rest_vals
                    ):
                        non_opts = [v for v in rest_vals if v and not v.startswith("-")]
                        file_targets = [v for v in non_opts[1:] if v] if len(non_opts) >= 2 else []
                        if not file_targets or any(
                            not _turn1_write_allowed(p, home, extra_wt, protected_dirs, cwd=cur_cwd) for p in file_targets
                        ):
                            return (f"Turn-1 in-place '{exe} -i' outside isolated worktree", False)
                    if exe == "git":
                        if git_subcmd == "worktree" and git_subargs[:1] == ["add"]:
                            wt_pos = _skip_cli_opts(git_subargs[1:], frozenset({"-b", "-B", "--orphan", "--reason"}))
                            wt_dest = wt_pos[0] if wt_pos else ""
                            if not wt_dest or not _turn1_write_allowed(
                                wt_dest.rstrip("/") + "/.probe", home, extra_wt, protected_dirs, cwd=git_dir
                            ):
                                return (
                                    "Turn-1 'git worktree add' destination must be inside ~/.paseo/worktrees/ or a *-worktrees directory",
                                    False,
                                )
                        elif git_subcmd in GIT_TURN1_MUTATING_SUBCMDS or (
                            git_subcmd == "branch" and any(a in ("-d", "-D", "-m", "-M") for a in git_subargs)
                        ):
                            if git_subcmd == "stash" and git_subargs[:1] in (["list"], ["show"]):
                                pass
                            elif not any(a in ("-h", "--help") for a in git_subargs):
                                probe = (git_dir.rstrip("/") + "/.probe") if git_dir else ".probe"
                                if not _turn1_write_allowed(probe, home, extra_wt, protected_dirs, cwd=cur_cwd):
                                    return (f"Turn-1 'git {git_subcmd}' outside isolated worktree", False)

        # Turn-1 Python filesystem writes/deletes check across inline `-c` / heredoc / script payloads.
        if not owner_replied and PYTHON_FS_MUTATE_RE.search(cur):
            str_paths = [m.group(1) for m in PYTHON_STRING_PATH_RE.finditer(cur)]
            if str_paths:
                if any(not _turn1_write_allowed(sp, home, extra_wt, protected_dirs, cwd=cur_cwd) for sp in str_paths):
                    return ("Turn-1 Python filesystem mutation outside isolated worktree", False)
            else:
                probe = (cur_cwd.rstrip("/") + "/.probe") if cur_cwd else ""
                if not probe or not _turn1_write_allowed(probe, home, extra_wt, protected_dirs, cwd=cur_cwd):
                    return ("Turn-1 Python filesystem mutation from non-worktree directory", False)

    return ("", False)


def chore_ticket_guard_reason(
    tool_name: str,
    args: Any,
    command: str,
    *,
    target_file: str | None = None,
    target_files: list[str] | tuple[str, ...] = (),
    cwd: str = "",
    home: Path | None = None,
    policy: dict[str, Any] | None = None,
) -> str:
    if os.environ.get("CHORE_TICKET") != "1":
        return ""
    resolved_home = (home or Path.home()).expanduser()
    pol = policy if policy is not None else load_guard_policy(home=resolved_home)
    prot_dirs = tuple(str(d) for d in (pol.get("protected_control_dirs") or DEFAULT_PROTECTED_CONTROL_DIRS))
    extra_wt = tuple(str(x) for x in (pol.get("turn1_writable_dirs") or ()))

    all_targets = list(target_files) if target_files else extract_target_files(tool_name, args)
    if target_file and target_file not in all_targets:
        all_targets.append(target_file)

    for tf in all_targets:
        prot_ctrl = _protected_path(tf, resolved_home, prot_dirs, cwd=cwd)
        if prot_ctrl is not None:
            return f"Chore control-plane guard: editing {prot_ctrl} is denied inside CHORE_TICKET sessions."

    owner_replied = paseo_has_owner_reply(os.environ.get("PASEO_HOME"), os.environ.get("PASEO_AGENT_ID"))
    if not owner_replied:
        for tf in all_targets:
            if not _turn1_write_allowed(tf, resolved_home, extra_wt, prot_dirs, cwd=cwd):
                return (
                    f"Chore Turn-1 guard: writing outside an isolated worktree or scratch directory ({tf}) "
                    "is blocked before owner sign-off. Create a git worktree under ~/.paseo/worktrees/ first."
                )

    server, mcp_tool, mcp_args = _mcp_target(tool_name, args)
    if not owner_replied and (server or mcp_tool):
        allowed_ro_servers = frozenset(str(s) for s in (pol.get("readonly_mcp_servers") or ()))
        per_server_allow = pol.get("turn1_mcp_tool_allowlist") if isinstance(pol.get("turn1_mcp_tool_allowlist"), dict) else {}
        if server == "paseo":
            if mcp_tool not in PASEO_TURN1_ALLOW:
                return (
                    f"Chore Turn-1 guard: Paseo MCP tool '{mcp_tool}' is blocked before owner sign-off. "
                    "Use native read-only research/scout subagents instead of spawning Paseo agents/terminals."
                )
            if mcp_tool == "update_agent":
                if mcp_args.get("settings") or mcp_args.get("labels"):
                    return "Chore Turn-1 guard: 'update_agent' cannot modify settings or labels during preflight."
                self_id = os.environ.get("PASEO_AGENT_ID") or ""
                arg_id = str(mcp_args.get("agentId") or "")
                if self_id and arg_id and arg_id != self_id:
                    return "Chore Turn-1 guard: 'update_agent' can only rename the current chore session."
            if mcp_tool in ("update_workspace", "rename_workspace"):
                if mcp_args.get("serverId"):
                    return f"Chore Turn-1 guard: '{mcp_tool}' cannot target remote servers during preflight."
                self_ws = os.environ.get("PASEO_WORKSPACE_ID") or ""
                arg_ws = str(mcp_args.get("workspaceId") or "")
                if self_ws and arg_ws and arg_ws != self_ws:
                    return f"Chore Turn-1 guard: '{mcp_tool}' can only retitle the current chore workspace."
        elif server == "slack" or mcp_tool.startswith("slack_"):
            if mcp_tool not in SLACK_TURN1_ALLOW:
                return (
                    f"Chore Turn-1 guard: Slack MCP tool '{mcp_tool}' is blocked before owner sign-off. "
                    "Present your Slack reply draft in the Sign-Off Card first."
                )
        elif server in per_server_allow:
            allowed_tools = frozenset(str(t) for t in (per_server_allow.get(server) or ()))
            if mcp_tool not in allowed_tools:
                return f"Chore Turn-1 guard: '{server}.{mcp_tool}' waits until Turn 2 after owner sign-off."
        elif server not in allowed_ro_servers:
            return f"Chore Turn-1 guard: MCP server '{server}' is not allowlisted during preflight."

    if not isinstance(command, str) or not command.strip():
        return ""

    mutation, always_block = _check_command_tree(
        command,
        cwd=cwd,
        home=resolved_home,
        owner_replied=owner_replied,
        policy=pol,
    )
    if not mutation:
        return ""
    if always_block:
        return mutation if mutation.startswith(("PR guard:", "Git guard:")) else f"Chore safety guard: {mutation} is denied."
    if not owner_replied:
        return (
            f"Chore Turn-1 guard: {mutation} is mechanically blocked before owner sign-off in Paseo. "
            "Finish your read-only preflight/audit or --draft PR inside ~/.paseo/worktrees/ and present a concise Sign-Off Card."
        )
    # In Turn 2, require CHORE_ALLOW_EXECUTE=1 outside quotes on the outer command!
    no_hd = HEREDOC_RE.sub(" ", command)
    unquoted = re.sub(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", '""', no_hd)
    if os.environ.get("CHORE_ALLOW_EXECUTE") == "1" or re.search(r"(?:^|\s)CHORE_ALLOW_EXECUTE=1(?:\s|$)", unquoted):
        return ""
    return (
        f"Chore execution guard: owner approval detected for '{mutation}', so prefix the approved "
        "mutating command with CHORE_ALLOW_EXECUTE=1."
    )


def evaluate_hook_event(event: dict[str, Any], *, home: Path | None = None, policy: dict[str, Any] | None = None) -> dict[str, Any]:
    tool_call = event.get("toolCall") if isinstance(event.get("toolCall"), dict) else None
    if tool_call is not None:
        tool_name = str(tool_call.get("name") or "")
        args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
        is_agy = True
    else:
        tool_name = str(event.get("tool_name") or "")
        args = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
        is_agy = False

    command = str(args.get("command") or args.get("cmd") or args.get("CommandLine") or "")
    target_files = extract_target_files(tool_name, args)
    cwd = str(event.get("cwd") or args.get("cwd") or args.get("Cwd") or "")
    reason = chore_ticket_guard_reason(
        tool_name,
        args,
        command,
        target_files=target_files,
        cwd=cwd,
        home=home or Path.home(),
        policy=policy,
    )
    if not reason:
        return {}
    if is_agy:
        return {"decision": "deny", "reason": reason}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def main() -> int:
    raw = sys.stdin.read()
    event = json.loads(raw) if raw.strip() else {}
    print(json.dumps(evaluate_hook_event(event)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
