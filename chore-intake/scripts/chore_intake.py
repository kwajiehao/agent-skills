"""Event-driven Slack emoji & self-DM chore intake -> Paseo agent launcher.

Architecture:
1. Socket Mode listener (`enqueue_envelope`) validates envelopes in-memory, commits
   durable state transitions (`queued` / `cancelling` / `cancelled` tombstone) with
   monotonic `last_event_ts` watermarks in <5ms, ACKs Slack immediately, and wakes
   the background worker thread.
2. Background worker (`process_pending`) runs modular context pre-hydrators
   (`hydrators.py`), routes to the appropriate skill set, Gemini model tier, and
   sidebar folder (`router.py`), spawns an unattended Paseo session (`--mode full-access`)
   guarded in Turn 1 by `chore_guard.py`, and rolls back orphaned workspaces on failure.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import html
from http.client import HTTPException, HTTPSConnection
import json
import logging
import os
from pathlib import Path
import re
import signal
import sqlite3
import ssl
import stat
import subprocess
import sys
import tempfile
from threading import Event, Lock, Thread
import time
from typing import Any
from urllib.parse import urlencode

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from chore_guard import paseo_has_any_owner_reply
from hydrators import HydratedArtifact, HydrationPipeline, IntakeContext, SLACK_PERMALINK_RE, extract_urls
from router import ChoreRouter, RouteDecision, strip_inline_tier_tags

DB_NAME = "chore_intake.sqlite3"
DEFAULT_CONFIG_FILE = Path.home() / ".config/chore-intake/config.json"
DEFAULT_STATE_DIR = Path.home() / ".local/state/chore-intake"
DEFAULT_CREDENTIALS_FILE = Path.home() / ".config/chore-intake/slack-credentials.json"
DEFAULT_EMOJI = "ticket"
DEFAULT_PASEO_CLI = Path.home() / ".local/bin/paseo"
DEFAULT_PASEO_HOME = Path.home() / ".paseo"
DEFAULT_WORK_CWD = Path.home()
DEFAULT_MODE = "full-access"

MAX_TITLE_LEN = 60
MAX_RESPONSE_BYTES = 512 * 1024
MAX_ATTACHMENT_CHARS = 4000
MAX_THREAD_USER_LOOKUPS = 15
MAX_LAUNCH_ATTEMPTS = 3
RECONCILE_INTERVAL_SECONDS = 600.0
DELIVERY_RETENTION_DAYS = 7

CHANNEL_ID_RE = re.compile(r"^[CDG][A-Z0-9]{1,31}$")
THREAD_TS_RE = re.compile(r"^[0-9]{10}\.[0-9]{6}$")
EMOJI_RE = re.compile(r"^[a-z0-9_+:-]{1,64}$")
USER_ID_RE = re.compile(r"^[UW][A-Z0-9]+$")
TOKEN_RE = {
    "user_token": re.compile(r"^xoxp-[A-Za-z0-9-]{10,512}$"),
    "app_token": re.compile(r"^xapp-[A-Za-z0-9-]{10,512}$"),
}
CODE_SPAN_RE = re.compile(r"```.*?```|`[^`]*`", re.S)
SLACK_LINK_RE = re.compile(r"<(?:https?://[^|>\s]+\|([^>]+)|(https?://[^>]+))>")
GITHUB_PR_URL_RE = re.compile(r"https?://github\.com/[^/\s]+/([^/\s]+)/(?:pull|issues)/(\d+)(?:[/?#]\S*)?")
SLACK_MENTION_RE = re.compile(r"<@[UW][A-Z0-9]+(?:\|([^>]+))?>")
SLACK_CHAN_REF_RE = re.compile(r"<#[CG][A-Z0-9]+\|([^>]+)>")
GREETING_PREFIX_RE = re.compile(
    r"^(?:hi|hey|hello|dear|cc|fyi)\b[\s,!.:;\-\u2013\u2014]*(?:@[A-Za-z0-9_.-]+[\s,!.:;\-\u2013\u2014]*)*"
    r"(?:could you(?: please)?|can you(?: please)?|would you(?: mind)?|please)?\s*"
    r"(?:help(?: me| us)?(?: to| with)?\s*)?",
    re.I,
)


class ChoreError(Exception):
    def __init__(self, code: str, message: str, *, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _epoch_now() -> float:
    return datetime.now(timezone.utc).timestamp()


def _tls_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_default_certs()
    return ctx


def _ensure_private_dir(path: Path) -> Path:
    path = Path(path).expanduser()
    if not path.exists():
        path.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ChoreError("invalid_state_dir", f"{path} must be an owner-owned directory.")
    if stat.S_IMODE(info.st_mode) & ~0o700:
        os.chmod(path, 0o700)
    return path


def _check_private_file(path: Path, label: str) -> None:
    if not path.exists() and not path.is_symlink():
        return
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or (stat.S_IMODE(info.st_mode) & ~0o600):
        raise ChoreError("insecure_file_permissions", f"{label} ({path.name}) must be mode 0600 regular file.")


def load_runtime_config(config_path: Path | None) -> dict[str, Any]:
    path = Path(config_path or DEFAULT_CONFIG_FILE).expanduser()
    if not path.exists():
        return {}
    _check_private_file(path, "config")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("config root must be an object")
    except (OSError, ValueError) as exc:
        raise ChoreError("invalid_config", f"Failed to parse config {path}: {exc}") from None

    for extra_py in data.get("python_paths") or ():
        resolved = str(Path(str(extra_py)).expanduser())
        if resolved not in sys.path:
            sys.path.insert(0, resolved)
    return data


def read_credentials(creds_path: Path) -> dict[str, str]:
    path = Path(creds_path).expanduser()
    if not path.exists():
        raise ChoreError("missing_credentials", f"Create 0600 Slack credentials file at {path}.")
    _check_private_file(path, "credentials")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError
    except (OSError, ValueError):
        raise ChoreError("invalid_credentials", f"Malformed JSON in {path.name}.") from None

    out: dict[str, str] = {}
    for key, pattern in TOKEN_RE.items():
        val = raw.get(key)
        if isinstance(val, str) and val:
            if not pattern.fullmatch(val.strip()):
                raise ChoreError("invalid_token_format", f"Invalid format for {key} in {path.name}.")
            out[key] = val.strip()
    for meta_key in ("team_id", "app_id", "owner_user_id"):
        if isinstance(raw.get(meta_key), str) and raw[meta_key].strip():
            out[meta_key] = raw[meta_key].strip()
    return out


def _ticket_tag_pattern(emoji: str) -> re.Pattern[str]:
    tokens = [re.escape(f":{emoji}:")]
    if emoji == "ticket":
        tokens.append(re.escape("🎫"))
    return re.compile(rf"(?:^|(?<=[\s(\[{{]))(?:{'|'.join(tokens)})(?=$|[\s)\]}}.,!?;:-])", re.I)


def _has_inline_ticket_tag(text: str, emoji: str = DEFAULT_EMOJI) -> bool:
    if not isinstance(text, str) or not text:
        return False
    scrubbed = CODE_SPAN_RE.sub(" ", text)
    return _ticket_tag_pattern(emoji).search(scrubbed) is not None


def _strip_inline_ticket_tags(text: str, emoji: str = DEFAULT_EMOJI) -> str:
    return _ticket_tag_pattern(emoji).sub("", text or "")


def _edit_folders_json(folders_file: Path | None, mutate: Any) -> bool:
    if folders_file is None:
        return False
    path = Path(folders_file).expanduser()
    if not path.is_file():
        return False
    try:
        st = path.stat()
        layout = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(layout, dict):
            return False
    except (OSError, ValueError):
        return False

    if not mutate(layout):
        return False

    serialized = json.dumps(layout, indent=1, ensure_ascii=False)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".folders.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, stat.S_IMODE(st.st_mode) or 0o600)
        os.replace(tmp_path, path)
        return True
    except OSError:
        tmp_path.unlink(missing_ok=True)
        return False


def ensure_sidebar_folder(folders_file: Path | None, *, folder_id: str, folder_title: str) -> bool:
    def _mutate(layout: dict[str, Any]) -> bool:
        folders = layout.setdefault("folders", [])
        if not isinstance(folders, list):
            return False
        if any(isinstance(f, dict) and f.get("id") == folder_id for f in folders):
            return False
        folders.insert(0, {"id": folder_id, "title": folder_title, "agents": [], "sort": "recent"})
        return True

    return _edit_folders_json(folders_file, _mutate)


def file_agent_in_sidebar(
    folders_file: Path | None,
    agent_id: str,
    *,
    folder_id: str,
    folder_title: str,
) -> bool:
    if not agent_id:
        return False

    def _mutate(layout: dict[str, Any]) -> bool:
        folders = layout.setdefault("folders", [])
        if not isinstance(folders, list):
            return False
        target = None
        existing_name = ""
        for folder in folders:
            if not isinstance(folder, dict):
                continue
            agents = folder.get("agents")
            if isinstance(agents, list):
                kept = []
                for entry in agents:
                    if isinstance(entry, dict) and entry.get("id") == agent_id:
                        existing_name = str(entry.get("name") or existing_name)
                    else:
                        kept.append(entry)
                folder["agents"] = kept
            if folder.get("id") == folder_id:
                target = folder
        if target is None:
            target = {"id": folder_id, "title": folder_title, "agents": [], "sort": "recent"}
            folders.insert(0, target)
        target.setdefault("agents", []).insert(0, {"id": agent_id, "name": existing_name})
        unread = layout.setdefault("unread", [])
        if isinstance(unread, list) and agent_id not in unread:
            unread.append(agent_id)
        return True

    return _edit_folders_json(folders_file, _mutate)


def unfile_agent_from_sidebar(folders_file: Path | None, agent_id: str) -> bool:
    if not agent_id:
        return False

    def _mutate(layout: dict[str, Any]) -> bool:
        changed = False
        for folder in layout.get("folders") or []:
            if isinstance(folder, dict) and isinstance(folder.get("agents"), list):
                before = len(folder["agents"])
                folder["agents"] = [e for e in folder["agents"] if not (isinstance(e, dict) and e.get("id") == agent_id)]
                changed = changed or (len(folder["agents"]) != before)
        if isinstance(layout.get("pinned"), list):
            before = len(layout["pinned"])
            layout["pinned"] = [e for e in layout["pinned"] if not (isinstance(e, dict) and e.get("id") == agent_id)]
            changed = changed or (len(layout["pinned"]) != before)
        if isinstance(layout.get("unread"), list) and agent_id in layout["unread"]:
            layout["unread"] = [x for x in layout["unread"] if x != agent_id]
            changed = True
        if isinstance(layout.get("names"), dict) and agent_id in layout["names"]:
            del layout["names"][agent_id]
            changed = True
        return changed

    return _edit_folders_json(folders_file, _mutate)


def open_db(state_dir: Path) -> sqlite3.Connection:
    state_dir = _ensure_private_dir(state_dir)
    db_path = state_dir / DB_NAME
    for cand in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        _check_private_file(cand, "database")
    if not db_path.exists():
        fd = os.open(db_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.close(fd)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS chore_config (
            id INTEGER PRIMARY KEY CHECK(id = 1),
            emoji TEXT NOT NULL,
            enrolled_at REAL NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS chore_tickets (
            ticket_key TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            channel_label TEXT NOT NULL DEFAULT '',
            message_ts TEXT NOT NULL,
            thread_ts TEXT NOT NULL DEFAULT '',
            author_label TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            permalink TEXT NOT NULL DEFAULT '',
            trigger_source TEXT NOT NULL DEFAULT 'reaction',
            route_json TEXT NOT NULL DEFAULT '{}',
            desired_state TEXT NOT NULL,
            state TEXT NOT NULL,
            workspace_id TEXT,
            agent_id TEXT,
            last_event_ts REAL NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS chore_deliveries (
            event_id TEXT PRIMARY KEY,
            received_at TEXT NOT NULL
        );
        """
    )
    existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(chore_tickets)").fetchall()}
    if "route_json" not in existing_cols:
        conn.execute("ALTER TABLE chore_tickets ADD COLUMN route_json TEXT NOT NULL DEFAULT '{}'")
    for cand in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        _check_private_file(cand, "database")
    return conn


@contextmanager
def db_session(state_dir: Path):
    """Commit or roll back a transaction and deterministically close the SQLite connection."""
    conn = open_db(state_dir)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_store(
    state_dir: Path,
    *,
    emoji: str = DEFAULT_EMOJI,
    since_epoch: float | None = None,
    folders_file: Path | None = None,
    default_folder_id: str = "chores-tickets",
    default_folder_title: str = "Chores & Tickets",
) -> dict[str, Any]:
    if not EMOJI_RE.fullmatch(emoji):
        raise ChoreError("invalid_emoji", f"Invalid Slack emoji name: {emoji!r}")
    now_epoch = _epoch_now() if since_epoch is None else float(since_epoch)
    now_iso = _utc_now()
    with db_session(state_dir) as conn:
        existing = conn.execute("SELECT * FROM chore_config WHERE id = 1").fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO chore_config (id, emoji, enrolled_at, updated_at) VALUES (1, ?, ?, ?)",
                (emoji, now_epoch, now_iso),
            )
            enrolled = now_epoch
        else:
            enrolled = float(existing["enrolled_at"]) if since_epoch is None else now_epoch
            conn.execute(
                "UPDATE chore_config SET emoji = ?, enrolled_at = ?, updated_at = ? WHERE id = 1",
                (emoji, enrolled, now_iso),
            )
    ensure_sidebar_folder(folders_file, folder_id=default_folder_id, folder_title=default_folder_title)
    return {"ok": True, "emoji": emoji, "enrolled_at": enrolled}


def store_status(state_dir: Path) -> dict[str, Any]:
    with db_session(state_dir) as conn:
        cfg = conn.execute("SELECT * FROM chore_config WHERE id = 1").fetchone()
        if cfg is None:
            return {"ok": True, "initialized": False}
        counts = dict(conn.execute("SELECT state, COUNT(*) FROM chore_tickets GROUP BY state").fetchall())
        recent = []
        for row in conn.execute("SELECT * FROM chore_tickets ORDER BY updated_at DESC LIMIT 20"):
            item = {
                k: row[k]
                for k in (
                    "ticket_key",
                    "title",
                    "trigger_source",
                    "desired_state",
                    "state",
                    "workspace_id",
                    "agent_id",
                    "permalink",
                    "attempts",
                    "last_error",
                    "updated_at",
                )
            }
            try:
                item["route"] = json.loads(row["route_json"] or "{}")
            except ValueError:
                item["route"] = {}
            recent.append(item)
        return {
            "ok": True,
            "initialized": True,
            "emoji": cfg["emoji"],
            "enrolled_at": cfg["enrolled_at"],
            "counts": counts,
            "recent": recent,
        }


def _extract_blocks_text(blocks: Any) -> str:
    """Extract text and links from Slack Block Kit payloads (e.g. GitHub app notifications)."""
    if not isinstance(blocks, list):
        return ""
    out: list[str] = []

    def _walk(node: Any) -> None:
        if len(out) >= 24:
            return
        if isinstance(node, dict):
            ntype = node.get("type")
            if ntype == "link" and isinstance(node.get("url"), str):
                label = str(node.get("text") or "").strip()
                out.append(f"<{node['url']}|{label}>" if label else f"<{node['url']}>")
                return
            if ntype in ("text", "mrkdwn", "plain_text") and isinstance(node.get("text"), str):
                out.append(node["text"])
                return
            for key in ("text", "elements", "fields"):
                if key in node:
                    _walk(node[key])
        elif isinstance(node, list):
            for child in node[:20]:
                _walk(child)

    _walk(blocks)
    return " ".join(s.strip() for s in out if s and s.strip())[:2000]


def _normalize_slack_text_for_dedup(raw: str) -> str:
    cleaned = SLACK_LINK_RE.sub(lambda m: m.group(1) or m.group(2) or "", raw or "")
    cleaned = SLACK_MENTION_RE.sub(lambda m: m.group(1) or "", cleaned)
    cleaned = SLACK_CHAN_REF_RE.sub(r"\1", cleaned)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    return re.sub(r"\s+", " ", html.unescape(cleaned)).strip().lower()


def render_slack_message(msg: dict[str, Any]) -> str:
    parts: list[str] = []
    text = msg.get("text")
    if isinstance(text, str) and text.strip():
        parts.append(text[:MAX_ATTACHMENT_CHARS])
    block_text = _extract_blocks_text(msg.get("blocks"))
    if block_text:
        norm_text = _normalize_slack_text_for_dedup(text if isinstance(text, str) else "")
        norm_blocks = _normalize_slack_text_for_dedup(block_text)
        extra_urls = set(extract_urls(block_text)) - set(extract_urls(text if isinstance(text, str) else ""))
        if not norm_text or extra_urls or (norm_blocks and norm_blocks not in norm_text):
            parts.append(block_text)
    attachments = msg.get("attachments")
    if isinstance(attachments, list):
        for att in attachments[:8]:
            if not isinstance(att, dict):
                continue
            title = att.get("title")
            link = att.get("title_link") or att.get("from_url") or att.get("app_unfurl_url")
            if isinstance(title, str) and title:
                suffix = f" ({link})" if isinstance(link, str) and link else ""
                parts.append(f"Attachment: {title[:300]}{suffix[:300]}")
            elif isinstance(link, str) and link:
                parts.append(f"Link: {link[:300]}")
            body = att.get("text") or att.get("fallback")
            if isinstance(body, str) and body:
                parts.append(body[:1000])
            att_blocks = _extract_blocks_text(att.get("blocks"))
            if att_blocks and att_blocks not in (body or ""):
                parts.append(att_blocks[:1000])
    rendered = "\n".join(parts)
    if len(rendered) > MAX_ATTACHMENT_CHARS:
        return rendered[:MAX_ATTACHMENT_CHARS] + "\n…[truncated]"
    return rendered


def format_chore_title(
    channel_label: str,
    text: str,
    author_label: str = "",
    *,
    is_owner: bool = False,
    emoji: str = DEFAULT_EMOJI,
    title_hint: str = "",
    is_pr_review: bool = False,
) -> str:
    """Build a crisp, action-first <=60-char sidebar title."""
    cleaned = SLACK_LINK_RE.sub(lambda m: m.group(1) or m.group(2) or "", text or "")
    cleaned = GITHUB_PR_URL_RE.sub(r"PR \1#\2", cleaned)
    cleaned = SLACK_CHAN_REF_RE.sub(r"#\1", cleaned)
    cleaned = SLACK_MENTION_RE.sub(lambda m: f"@{m.group(1)}" if m.group(1) else "", cleaned)
    cleaned = _strip_inline_ticket_tags(cleaned, emoji=emoji)
    cleaned = cleaned.replace("`", "").strip()

    first_line = ""
    for line in cleaned.splitlines():
        candidate = re.sub(r"\s+", " ", line).strip(" -*>•\t\u2013\u2014")
        if candidate:
            first_line = candidate
            break

    first_line = GREETING_PREFIX_RE.sub("", first_line).strip(" ,!?:;-\u2013\u2014")
    sentence = re.split(r"(?<=[.?!])\s+", first_line, maxsplit=1)[0].rstrip(".?!")

    # Prefer hydrated PR/Slack title hint on bare URLs/refs or hydrated PR reviews!
    looks_bare_ref = bool(
        not sentence
        or sentence.lower().startswith(("http://", "https://"))
        or re.fullmatch(r"(?:pr(?:\s+review(?:\s+of)?)?\s+)?[A-Za-z0-9_.-]*#?\d+", sentence, re.I)
    )
    if title_hint and (looks_bare_ref or (is_pr_review and ":" in title_hint)):
        sentence = title_hint.strip()

    fallback = f"Chore in {channel_label}" if channel_label and not is_owner else "Chore request"
    summary = sentence or first_line or fallback
    summary = summary[0].upper() + summary[1:] if summary else fallback

    has_human_author = bool(not is_owner and author_label and not USER_ID_RE.fullmatch(author_label))
    suffix = f" ({author_label})" if has_human_author else ""
    budget = MAX_TITLE_LEN - len(suffix)
    if budget < 18:
        suffix = ""
        budget = MAX_TITLE_LEN
    if len(summary) > budget:
        clipped = summary[: max(1, budget - 1)].rsplit(" ", 1)[0]
        if len(clipped) < max(10, budget // 2):
            clipped = summary[: max(1, budget - 1)]
        summary = clipped.rstrip(" ,;:-\u2013\u2014") + "…"
    return (summary + suffix).strip()[:MAX_TITLE_LEN]


def _window_thread_messages(
    thread_messages: list[dict[str, Any]],
    target_ts: str,
    max_messages: int = 35,
) -> list[dict[str, Any]]:
    if len(thread_messages) <= max_messages:
        return list(thread_messages)
    target_idx = next((i for i, m in enumerate(thread_messages) if m.get("ts") == target_ts), -1)
    selected_indices: set[int] = {0}
    if target_idx >= 0:
        selected_indices.update(range(max(1, target_idx - 10), min(len(thread_messages), target_idx + 11)))
    remaining = max_messages - len(selected_indices)
    if remaining > 0:
        for idx in range(max(1, len(thread_messages) - remaining), len(thread_messages)):
            if len(selected_indices) >= max_messages:
                break
            selected_indices.add(idx)
    return [thread_messages[i] for i in sorted(selected_indices)]


def build_chore_prompt(
    *,
    title: str,
    permalink: str,
    channel_label: str,
    channel_id: str,
    target_ts: str,
    thread_ts: str,
    author_label: str,
    target_text: str,
    thread_messages: list[dict[str, Any]],
    artifacts: list[HydratedArtifact],
    decision: RouteDecision,
    is_self_chore: bool = False,
    context_files: list[str] | tuple[str, ...] = (),
) -> str:
    windowed = _window_thread_messages(thread_messages, target_ts=target_ts, max_messages=35)
    has_target = any(m.get("ts") == target_ts for m in windowed)
    rendered_thread = []
    for msg in windowed:
        ts = msg.get("ts", "")
        who = msg.get("user_label") or msg.get("user") or msg.get("bot_id") or "unknown"
        marker = " [>>> TARGET CHORE MESSAGE <<<]" if ts == target_ts else ""
        rendered_thread.append(f"- [{ts}] {who}{marker}:\n  {render_slack_message(msg)}")
    if not has_target:
        rendered_thread.append(
            f"- [{target_ts}] {author_label} [>>> TARGET CHORE MESSAGE <<<]:\n  {target_text[:MAX_ATTACHMENT_CHARS]}"
        )
    thread_block = "\n".join(rendered_thread)

    hydrated_section = ""
    if artifacts:
        hydrated_section = "\n### Pre-Hydrated Context (Fetched Deterministically Before Launch)\n" + "\n".join(
            art.summary for art in artifacts
        ) + "\n"

    skills_lines = []
    for sk in decision.skills:
        skills_lines.append(f"  - `{sk.name}` (`{sk.path}`) — {sk.description[:140]}")
    for cf in context_files:
        skills_lines.append(f"  - Context doc: `{Path(cf).expanduser()}`")
    skills_block = (
        "\n".join(skills_lines)
        if skills_lines
        else "  - Inspect relevant repository `AGENTS.md` / `README.md` and installed skills."
    )

    if is_self_chore:
        origin_line = f"You were launched automatically in Paseo's **{decision.folder_title}** group from an owner self-DM note:"
        reply_bullet = "- No colleague Slack reply draft is needed unless the note links to an external thread to answer."
        signoff_reply_line = ""
        approve_prompt = 'Reply `"approve"` to execute.'
    else:
        origin_line = f"You were launched automatically in Paseo's **{decision.folder_title}** group via Slack 🎫 intake:"
        reply_bullet = "- If a Slack reply is appropriate, prepare a draft using your Slack drafting skill if installed (do NOT send or save to Slack in Turn 1)."
        signoff_reply_line = "\n   - **Proposed Slack reply:** Exact thread reply draft (if applicable)."
        approve_prompt = 'Reply `"approve"` to execute (and let me know whether to send or draft any Slack reply).'

    if decision.is_pr_review:
        pr_reply_line = (
            ""
            if is_self_chore
            else "\n   - **Proposed Slack reply:** Drafted in the owner's voice (tell the PR author they can merge once any required `CODEOWNERS` / CI gates pass; do NOT send in Turn 1)."
        )
        pr_approve_prompt = (
            'Reply `"approve"` to submit the GitHub review.'
            if is_self_chore
            else 'Reply `"approve"` to submit the GitHub review (and let me know whether to send or draft any Slack reply).'
        )
        workflow_section = f"""### Your Workflow (Turn 1 = Complete Unattended `/pr-review` + `/software-design` Assessment)

You are running in unattended `full-access` mode so you never stall on permission popups, while `CHORE_TICKET=1` mechanically blocks external writes, `gh pr review/merge/ready`, Paseo agent/terminal spawns, and Slack sends until the owner replies in this Paseo chat.

1. **Ensure the sidebar title is crystal-clear (`<= 60` chars, e.g. `PR <repo>#<num>: <summary>`):**
   - If `{title}` is generic or missing the PR title, call Paseo's `update_workspace` (`title`) and `update_agent` (`name`, omitting `settings`) with `<PR repo#num: concise summary>` (`<= 60` chars).
2. **Execute the full `pr-review` workflow prioritizing correctness & `software-design` simplicity (do NOT skim via truncated `gh api` slices):**
   - Read `pr-review` (`SKILL.md` **plus** any domain-applicable files under `references/`, such as `ops-and-infra-hazards.md` for infra/config/CI/storage changes), read `software-design` (`SKILL.md`), and read the target repository/subtree's `AGENTS.md` and `README.md`.
   - **Primary review lens — Correctness & Simplicity (`software-design`):**
     - **Correctness:** Inspect the local repository checkout directly (or create a detached read-only worktree under `~/.paseo/worktrees/` if the PR commit is not fetched locally) to trace **all** downstream callers/consumers, state invariants, failure/rollback paths, unit/CI checks, and repository merge gates (`.github/CODEOWNERS`, branch rulesets, post-merge workflows).
     - **Simplicity (`software-design`):** Favor deep modules, information hiding, single-owner invariants, and minimal scope—flag tactical special-case patches, shallow wrappers, information leakage across boundaries, pass-through plumbing, silent error swallowing, or unnecessary files/flags, and do **not** propose speculative hardening that adds complexity without fixing a concrete bug.
   - **Never propose `gh pr merge` on another author's PR:** Only propose `gh pr review --approve` (or `--comment` / `--request-changes`) and let the PR author merge it themselves—explicitly checking whether your approval alone unblocks merge or whether a `CODEOWNERS` review is also required. (If the ticket instead asks to address comments on the owner's own PR, make minimal, clean fixes in `~/.paseo/worktrees/<slug>` and run the full test suite.)
   {reply_bullet}
3. **End Turn 1 with a concise Staff-SWE Review Card:**
   - **Verdict:** `APPROVE`, `COMMENT`, or `REQUEST CHANGES` (`[blocking]` / `[should-fix]` / `[nit]` counts).
   - **Load-bearing invariants (`2–3` items):** Mark each `verified` (`executed` or `traced` with `file:line`) or `assumed`, covering correctness, design simplicity, and merge/CODEOWNERS/rollout gates.
   - **Findings (correctness & `software-design` simplicity):** Concrete bugs or complexity red flags with simpler remedies (or `"0 findings"`).{pr_reply_line}
   - Put verification commands run and the exact Turn-2 command (`CHORE_ALLOW_EXECUTE=1 gh pr review ...`, **never** `gh pr merge` on a colleague's PR) inside `<details><summary>Verification & exact Turn-2 review command</summary>...</details>`.
   - End by asking: **{pr_approve_prompt}**

*(In Turn 2+, prefix approved commands with `CHORE_ALLOW_EXECUTE=1`. If the owner asks you to spawn a Paseo subagent via `create_agent`, pass `settings: {{"modeId": "full-access"}}` with explicit read-only instructions so it does not stall on interactive permission prompts.)*"""
    else:
        workflow_section = f"""### Your Workflow (Turn 1 = Unattended Read-Only Preflight / Worktree Draft)

You are running in unattended `full-access` mode so you never block on interactive permission prompts, while `CHORE_TICKET=1` mechanically blocks destructive commands, writes outside isolated worktrees, `gh pr ready/merge`, Paseo agent/terminal spawns, and Slack sends until the owner replies in this Paseo chat.

1. **Ensure the sidebar title is crystal-clear (`<= 60` chars, no `[#channel]` prefix):**
   - If `{title}` is still generic, call Paseo's `update_workspace` (`title`) and `update_agent` (`name`, omitting `settings`) with `<Clear verb + concrete target>` (`<= 60` chars).
2. **Read matched skills & prepare everything up to the sign-off boundary:**
   - **If this is a code / config / quota change:** Create an isolated git worktree (`~/.paseo/worktrees/<slug>`), implement the minimal change, run the relevant tests, and open a `--draft` PR (`gh pr create --draft`).
   - **If this is a live ops / storage chore:** Run strictly read-only reader/reference checks + manifest verification (do NOT stage or invoke mutating `unlink`/`rm` commands in Turn 1).
   {reply_bullet}
3. **End Turn 1 with a short, plain-English Sign-Off Card (no jargon walls):**
   - **What I checked & what will happen:** 2–3 plain sentences.
   - **Anything out-of-the-ordinary / left behind:** Call out edge cases or assumptions (or say "Nothing unusual").{signoff_reply_line}
   - Put hashes, raw command output, and the exact Turn-2 execution command inside `<details><summary>Technical details & exact execution command</summary>...</details>`.
   - End by asking: **{approve_prompt}**

*(In Turn 2+, once the owner replies `"approve"`, prefix approved mutating commands with `CHORE_ALLOW_EXECUTE=1`. If the owner asks you to spawn a Paseo subagent via `create_agent`, pass `settings: {{"modeId": "full-access"}}` so it does not stall on interactive permission prompts.)*"""

    return f"""{origin_line}
- **Permalink:** {permalink}
- **Channel:** {channel_label} (`{channel_id}`)
- **Target message ts:** `{target_ts}` (thread root `{thread_ts}`)
- **Requester:** {author_label}
- **Routed profile:** `{decision.route_name}` (`{decision.provider}`, thinking `{decision.thinking}`, folder `{decision.folder_title}`)
- **Initial title:** `{title}`
{hydrated_section}
### Target Message (Slack intake — Turn-1 external mutations remain mechanically locked)
{target_text[:MAX_ATTACHMENT_CHARS]}

### Thread Context
{thread_block}

---

### Matched Skills & Context to Load First
{skills_block}

{workflow_section}
"""


class SlackWebReader:
    """HTTPS Slack Web API client with verified TLS, 429 Retry-After, and strict JSON checks."""

    def __init__(self, user_token: str) -> None:
        self._token = user_token
        self._user_cache: dict[str, str] = {}
        self._chan_cache: dict[str, str] = {}
        self._self_dm_cache: dict[str, bool] = {}
        self._self_dm_id: str | None = None
        self._self_dm_looked_up = False
        self._identity_verified = False

    def ensure_identity(self, *, team_id: str, owner_user_id: str) -> None:
        if self._identity_verified:
            return
        body = self.get("auth.test")
        if body.get("team_id") != team_id or body.get("user_id") != owner_user_id:
            raise ChoreError(
                "slack_identity_mismatch",
                f"auth.test returned {body.get('team_id')}/{body.get('user_id')}, expected {team_id}/{owner_user_id}.",
            )
        self._identity_verified = True

    def get(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        path = f"/api/{method}"
        if params:
            path += "?" + urlencode({k: v for k, v in params.items() if v is not None})
        code = "slack_" + method.replace(".", "_")
        conn = HTTPSConnection("slack.com", context=_tls_context(), timeout=15)
        try:
            conn.request(
                "GET",
                path,
                headers={
                    "Authorization": f"Bearer {self._token}",
                    "Accept": "application/json",
                    "Accept-Encoding": "identity",
                },
            )
            with conn.getresponse() as resp:
                if resp.status == 429:
                    hdr = (resp.getheader("Retry-After") or "").strip()
                    wait_s = int(hdr) if hdr.isdigit() and 1 <= int(hdr) <= 86400 else 60
                    raise ChoreError(code + "_rate_limited", f"Slack {method} rate limited", retry_after=wait_s)
                if resp.status != 200:
                    raise ChoreError(code + "_http_error", f"Slack {method} HTTP {resp.status}")
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise ChoreError(code + "_limit", f"Slack {method} exceeded {MAX_RESPONSE_BYTES} bytes")
                if resp.length not in (None, 0):
                    raise ChoreError(code + "_incomplete", f"Slack {method} incomplete response")
        except (OSError, HTTPException) as exc:
            raise ChoreError(code + "_unavailable", f"Slack {method} failed: {exc}") from None
        finally:
            conn.close()
        try:
            body = json.loads(raw.decode("utf-8"))
            json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, RecursionError):
            raise ChoreError(code + "_invalid", f"Slack {method} malformed JSON") from None
        if not body.get("ok"):
            err = str(body.get("error") or "unknown_error")
            raise ChoreError(f"slack_api_{err}", f"Slack {method} error: {err}")
        return body

    def is_self_dm(self, channel_id: str, owner_user_id: str) -> bool:
        if not channel_id.startswith("D"):
            return False
        if channel_id in self._self_dm_cache:
            return self._self_dm_cache[channel_id]
        info = self.get("conversations.info", {"channel": channel_id}).get("channel") or {}
        matched = bool(info.get("is_im") is True and info.get("user") == owner_user_id)
        self._self_dm_cache[channel_id] = matched
        if matched:
            self._self_dm_id = channel_id
            self._chan_cache[channel_id] = "Self-DM"
        return matched

    def self_dm_channel_id(self, owner_user_id: str) -> str | None:
        if self._self_dm_id:
            return self._self_dm_id
        if self._self_dm_looked_up:
            return None
        self._self_dm_looked_up = True
        try:
            res = self.get("users.conversations", {"types": "im", "limit": 200})
        except ChoreError:
            return None
        for ch in res.get("channels") or []:
            if isinstance(ch, dict) and ch.get("user") == owner_user_id and isinstance(ch.get("id"), str):
                cid = ch["id"]
                self._self_dm_id = cid
                self._self_dm_cache[cid] = True
                self._chan_cache[cid] = "Self-DM"
                return cid
        return None

    def channel_label(self, channel_id: str, owner_user_id: str) -> str:
        if channel_id in self._chan_cache:
            return self._chan_cache[channel_id]
        if channel_id.startswith("D"):
            try:
                if self.is_self_dm(channel_id, owner_user_id):
                    return "Self-DM"
            except ChoreError:
                pass
            self._chan_cache[channel_id] = "DM"
            return "DM"
        try:
            info = self.get("conversations.info", {"channel": channel_id}).get("channel") or {}
            name = info.get("name")
            label = f"#{name}" if isinstance(name, str) and name else channel_id
        except ChoreError:
            label = channel_id
        self._chan_cache[channel_id] = label
        return label

    def user_label(self, user_id: str | None) -> str:
        if not user_id:
            return ""
        if user_id in self._user_cache:
            return self._user_cache[user_id]
        try:
            user = self.get("users.info", {"user": user_id}).get("user") or {}
            prof = user.get("profile") or {}
            name = (
                prof.get("display_name") or prof.get("real_name") or user.get("real_name") or user.get("name") or ""
            ).strip()
            label = name.split()[0] if name else user_id
        except ChoreError:
            label = user_id
        self._user_cache[user_id] = label
        return label

    def fetch_thread_context(self, channel_id: str, message_ts: str) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
        first = self.get("conversations.replies", {"channel": channel_id, "ts": message_ts, "limit": 50, "inclusive": "true"})
        msgs = [m for m in (first.get("messages") or []) if isinstance(m, dict)]
        if not msgs:
            raise ChoreError("slack_message_not_found", f"No message at {channel_id}:{message_ts}")
        target = next((m for m in msgs if m.get("ts") == message_ts), msgs[0])
        thread_ts = str(target.get("thread_ts") or message_ts)
        if thread_ts != message_ts:
            full = self.get("conversations.replies", {"channel": channel_id, "ts": thread_ts, "limit": 100, "inclusive": "true"})
            thread_msgs = [m for m in (full.get("messages") or []) if isinstance(m, dict)]
            if not any(m.get("ts") == message_ts for m in thread_msgs):
                thread_msgs.append(target)
        else:
            thread_msgs = msgs

        uncached_budget = MAX_THREAD_USER_LOOKUPS
        for m in thread_msgs:
            uid = m.get("user")
            if not isinstance(uid, str):
                continue
            if uid not in self._user_cache:
                if uncached_budget <= 0:
                    continue
                uncached_budget -= 1
            lbl = self.user_label(uid)
            if lbl and lbl != uid:
                m["user_label"] = lbl
        return thread_ts, target, thread_msgs


class PaseoLauncher:
    """Spawns unattended Paseo sessions (`--mode full-access`) and files into sidebar folders."""

    def __init__(
        self,
        *,
        paseo_cli: Path = DEFAULT_PASEO_CLI,
        paseo_home: Path = DEFAULT_PASEO_HOME,
        folders_file: Path | None = None,
        work_cwd: Path = DEFAULT_WORK_CWD,
        mode: str = DEFAULT_MODE,
        config_file: Path | None = None,
    ) -> None:
        self.paseo_cli = Path(paseo_cli).expanduser()
        self.paseo_home = Path(paseo_home).expanduser()
        self.folders_file = Path(folders_file).expanduser() if folders_file is not None else None
        self.work_cwd = Path(work_cwd).expanduser()
        self.mode = mode
        self.config_file = Path(config_file).expanduser() if config_file is not None else None
        self._folders_lock = Lock()

    def _run_cmd(self, *args: str, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
        cmd = [str(self.paseo_cli), "--home", str(self.paseo_home), *args]
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            raise ChoreError("paseo_cli_timeout", f"Paseo command {args[:2]} timed out after {timeout}s") from None
        except OSError as exc:
            raise ChoreError("paseo_cli_oserror", f"Paseo command {args[:2]} could not start: {exc}") from None

    def _run_json(self, *args: str, timeout: float = 30.0) -> dict[str, Any]:
        proc = self._run_cmd(*args, "--json", timeout=timeout)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:300]
            raise ChoreError("paseo_cli_failed", f"Paseo command {args[:2]} failed: {detail}")
        try:
            parsed = json.loads(proc.stdout)
            if not isinstance(parsed, dict):
                raise ValueError("expected JSON object")
            return parsed
        except ValueError as exc:
            raise ChoreError("paseo_cli_invalid_json", f"Invalid JSON from Paseo {args[:2]}: {exc}") from None

    def launch_chore(
        self,
        *,
        title: str,
        prompt: str,
        ticket_key: str,
        provider: str,
        thinking: str,
        folder_id: str,
        folder_title: str,
    ) -> tuple[str, str]:
        ws = self._run_json(
            "workspace",
            "create",
            "--isolation",
            "local",
            "--path",
            str(self.work_cwd),
            "--title",
            title,
            "--no-background",
        )
        workspace_id = str(ws.get("workspaceId") or ws.get("id") or ws.get("Id") or "")
        if not workspace_id:
            raise ChoreError("paseo_workspace_missing", f"Unexpected Paseo workspace output: {ws!r}")

        env_args = ["--env", "CHORE_TICKET=1", "--env", f"PASEO_WORKSPACE_ID={workspace_id}"]
        if self.config_file is not None:
            env_args.extend(["--env", f"CHORE_INTAKED_CONFIG={self.config_file}"])

        try:
            ag = self._run_json(
                "run",
                "--no-wait",
                "--workspace",
                workspace_id,
                "--cwd",
                str(self.work_cwd),
                "--provider",
                provider,
                "--thinking",
                thinking,
                "--mode",
                self.mode,
                "--title",
                title,
                *env_args,
                "--label",
                f"chore.ticket={ticket_key}",
                prompt,
                timeout=45.0,
            )
            agent_id = str(ag.get("agentId") or ag.get("id") or ag.get("Id") or "")
            if not agent_id:
                raise ChoreError("paseo_agent_missing", f"Unexpected Paseo run output: {ag!r}")
        except BaseException:
            try:
                self._run_cmd("workspace", "archive", workspace_id, timeout=15.0)
            except ChoreError:
                pass
            raise

        with self._folders_lock:
            file_agent_in_sidebar(self.folders_file, agent_id, folder_id=folder_id, folder_title=folder_title)
        return workspace_id, agent_id

    def archive_unanswered_chore(self, *, workspace_id: str | None, agent_id: str | None) -> bool:
        if agent_id and paseo_has_any_owner_reply(self.paseo_home, agent_id):
            return False
        if workspace_id:
            proc = self._run_cmd("workspace", "archive", workspace_id, timeout=15.0)
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()[:240]
                raise ChoreError("paseo_archive_failed", f"workspace archive {workspace_id} failed: {detail}")
        elif agent_id:
            proc = self._run_cmd("archive", "--force", agent_id, timeout=15.0)
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()[:240]
                raise ChoreError("paseo_archive_failed", f"agent archive {agent_id} failed: {detail}")
        if agent_id:
            with self._folders_lock:
                unfile_agent_from_sidebar(self.folders_file, agent_id)
        return True


class ChoreCoordinator:
    """Decoupled SQLite intake queue + modular hydrator + skill/model router worker."""

    def __init__(
        self,
        state_dir: Path,
        slack: SlackWebReader,
        launcher: PaseoLauncher,
        *,
        team_id: str,
        app_id: str,
        owner_user_id: str,
        archives_base_url: str = "https://slack.com/archives/",
        owner_display_name: str = "Owner",
        hydrators: HydrationPipeline | None = None,
        router: ChoreRouter | None = None,
        context_files: list[str] | tuple[str, ...] = (),
    ) -> None:
        self.state_dir = Path(state_dir).expanduser()
        self.slack = slack
        self.launcher = launcher
        self.team_id = team_id
        self.app_id = app_id
        self.owner_user_id = owner_user_id
        self.archives_base_url = archives_base_url.rstrip("/") + "/"
        self.owner_display_name = owner_display_name
        self.hydrators = hydrators or HydrationPipeline.from_config(None)
        self.router = router or ChoreRouter()
        self.context_files = tuple(context_files)
        self._db_lock = Lock()
        self._worker_lock = Lock()

    def _config(self, conn: sqlite3.Connection) -> sqlite3.Row:
        cfg = conn.execute("SELECT * FROM chore_config WHERE id = 1").fetchone()
        if cfg is None:
            raise ChoreError("chore_uninitialized", "Run 'chore_intake.py init' first.")
        return cfg

    def enqueue_envelope(self, envelope: dict[str, Any], *, team_id: str | None = None, app_id: str | None = None) -> dict[str, Any]:
        exp_team = team_id or self.team_id
        exp_app = app_id or self.app_id
        if not isinstance(envelope, dict) or envelope.get("type") != "event_callback":
            return {"disposition": "ignored"}
        if envelope.get("team_id") != exp_team or envelope.get("api_app_id") != exp_app:
            raise ChoreError("slack_identity_mismatch", "Envelope workspace/app ID mismatch.")
        auths = envelope.get("authorizations")
        if auths is not None:
            if not isinstance(auths, list) or not any(
                isinstance(a, dict)
                and a.get("user_id") == self.owner_user_id
                and a.get("is_bot") is False
                and a.get("team_id") == exp_team
                for a in auths
            ):
                raise ChoreError("slack_owner_mismatch", "Envelope authorization does not match owner.")
        event_id = envelope.get("event_id")
        if not isinstance(event_id, str) or not re.fullmatch(r"Ev[A-Za-z0-9]{2,80}", event_id):
            raise ChoreError("invalid_event_id", "Missing or invalid Slack event_id.")

        event = envelope.get("event")
        if not isinstance(event, dict):
            return {"disposition": "ignored"}

        with self._db_lock:
            with db_session(self.state_dir) as conn:
                if conn.execute("SELECT 1 FROM chore_deliveries WHERE event_id = ?", (event_id,)).fetchone():
                    return {"disposition": "duplicate"}
                cfg = self._config(conn)
                outcome = self._enqueue_event(conn, cfg, event)
                conn.execute("INSERT INTO chore_deliveries (event_id, received_at) VALUES (?, ?)", (event_id, _utc_now()))
                return outcome

    def handle_envelope(self, envelope: dict[str, Any], *, team_id: str | None = None, app_id: str | None = None) -> dict[str, Any]:
        enq = self.enqueue_envelope(envelope, team_id=team_id, app_id=app_id)
        if enq.get("disposition") in ("queued", "cancelling"):
            for r in self.process_pending():
                if r.get("ticket_key") == enq.get("ticket_key"):
                    return r
        return enq

    def _apply_queue_or_cancel(
        self,
        conn: sqlite3.Connection,
        cfg: sqlite3.Row,
        *,
        channel_id: str,
        message_ts: str,
        event_ts: float,
        activate: bool,
        trigger_source: str,
        write_tombstone_if_missing: bool = True,
    ) -> dict[str, Any]:
        ticket_key = f"{channel_id}:{message_ts}"
        now_iso = _utc_now()
        existing = conn.execute("SELECT * FROM chore_tickets WHERE ticket_key = ?", (ticket_key,)).fetchone()
        if existing is not None and event_ts <= float(existing["last_event_ts"]):
            return {"disposition": "stale", "ticket_key": ticket_key}

        if activate:
            if event_ts < float(cfg["enrolled_at"]):
                return {"disposition": "pre_enrollment_ignored", "ticket_key": ticket_key}
            if existing is not None and existing["state"] in ("active", "detached") and existing["desired_state"] == "active":
                merged_source = "reaction" if trigger_source == "reaction" else existing["trigger_source"]
                conn.execute(
                    "UPDATE chore_tickets SET trigger_source = ?, last_event_ts = ?, updated_at = ? WHERE ticket_key = ?",
                    (merged_source, event_ts, now_iso, ticket_key),
                )
                return {"disposition": "already_active", "ticket_key": ticket_key, "agent_id": existing["agent_id"]}
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO chore_tickets
                        (ticket_key, channel_id, message_ts, trigger_source, desired_state, state, last_event_ts, attempts, updated_at)
                    VALUES (?, ?, ?, ?, 'active', 'queued', ?, 0, ?)
                    """,
                    (ticket_key, channel_id, message_ts, trigger_source, event_ts, now_iso),
                )
            else:
                merged_source = (
                    "reaction"
                    if (trigger_source == "reaction" or existing["trigger_source"] == "reaction")
                    else trigger_source
                )
                next_state = "cancelling" if existing["state"] == "cancelling" else "queued"
                conn.execute(
                    """
                    UPDATE chore_tickets
                    SET trigger_source = ?, desired_state = 'active', state = ?, last_event_ts = ?,
                        attempts = 0, last_error = NULL, updated_at = ?
                    WHERE ticket_key = ?
                    """,
                    (merged_source, next_state, event_ts, now_iso, ticket_key),
                )
            return {"disposition": "queued", "ticket_key": ticket_key}

        if existing is None:
            if not write_tombstone_if_missing:
                return {"disposition": "ignored"}
            conn.execute(
                """
                INSERT INTO chore_tickets
                    (ticket_key, channel_id, message_ts, trigger_source, desired_state, state, last_event_ts, attempts, updated_at)
                VALUES (?, ?, ?, ?, 'cancelled', 'cancelled', ?, 0, ?)
                """,
                (ticket_key, channel_id, message_ts, trigger_source, event_ts, now_iso),
            )
            return {"disposition": "cancelled", "ticket_key": ticket_key, "archived": False}

        if existing["state"] == "queued" and not existing["workspace_id"] and not existing["agent_id"]:
            conn.execute(
                "UPDATE chore_tickets SET desired_state = 'cancelled', state = 'cancelled', last_event_ts = ?, updated_at = ? WHERE ticket_key = ?",
                (event_ts, now_iso, ticket_key),
            )
            return {"disposition": "cancelled", "ticket_key": ticket_key, "archived": False}

        if existing["state"] == "active":
            conn.execute(
                "UPDATE chore_tickets SET desired_state = 'cancelled', state = 'cancelling', last_event_ts = ?, updated_at = ? WHERE ticket_key = ?",
                (event_ts, now_iso, ticket_key),
            )
            return {"disposition": "cancelling", "ticket_key": ticket_key}

        conn.execute(
            "UPDATE chore_tickets SET desired_state = 'cancelled', last_event_ts = ?, updated_at = ? WHERE ticket_key = ?",
            (event_ts, now_iso, ticket_key),
        )
        return {"disposition": "ignored", "ticket_key": ticket_key}

    def _enqueue_event(self, conn: sqlite3.Connection, cfg: sqlite3.Row, event: dict[str, Any]) -> dict[str, Any]:
        etype = event.get("type")
        emoji = str(cfg["emoji"])

        if etype in ("reaction_added", "reaction_removed"):
            if event.get("user") != self.owner_user_id or event.get("reaction") != emoji:
                return {"disposition": "ignored"}
            item = event.get("item")
            if not isinstance(item, dict) or item.get("type") != "message":
                return {"disposition": "ignored"}
            channel_id = item.get("channel")
            message_ts = item.get("ts")
            raw_event_ts = event.get("event_ts")
            if (
                not isinstance(channel_id, str)
                or not CHANNEL_ID_RE.fullmatch(channel_id)
                or not isinstance(message_ts, str)
                or not THREAD_TS_RE.fullmatch(message_ts)
                or not isinstance(raw_event_ts, str)
                or not THREAD_TS_RE.fullmatch(raw_event_ts)
            ):
                return {"disposition": "ignored"}
            return self._apply_queue_or_cancel(
                conn,
                cfg,
                channel_id=channel_id,
                message_ts=message_ts,
                event_ts=float(raw_event_ts),
                activate=(etype == "reaction_added"),
                trigger_source="reaction",
            )

        if etype == "message":
            channel_id = event.get("channel")
            raw_event_ts = event.get("event_ts")
            if (
                not isinstance(channel_id, str)
                or not channel_id.startswith("D")
                or not CHANNEL_ID_RE.fullmatch(channel_id)
                or not isinstance(raw_event_ts, str)
                or not THREAD_TS_RE.fullmatch(raw_event_ts)
            ):
                return {"disposition": "ignored"}
            subtype = event.get("subtype")
            if subtype is None:
                message_ts = event.get("ts")
                if (
                    event.get("user") != self.owner_user_id
                    or event.get("bot_id")
                    or not isinstance(message_ts, str)
                    or not THREAD_TS_RE.fullmatch(message_ts)
                    or not _has_inline_ticket_tag(str(event.get("text") or ""), emoji)
                ):
                    return {"disposition": "ignored"}
                return self._apply_queue_or_cancel(
                    conn,
                    cfg,
                    channel_id=channel_id,
                    message_ts=message_ts,
                    event_ts=float(raw_event_ts),
                    activate=True,
                    trigger_source="self_dm_tag",
                )
            if subtype == "message_deleted":
                deleted_ts = event.get("deleted_ts")
                if not isinstance(deleted_ts, str) or not THREAD_TS_RE.fullmatch(deleted_ts):
                    return {"disposition": "ignored"}
                return self._apply_queue_or_cancel(
                    conn,
                    cfg,
                    channel_id=channel_id,
                    message_ts=deleted_ts,
                    event_ts=float(raw_event_ts),
                    activate=False,
                    trigger_source="self_dm_tag",
                    write_tombstone_if_missing=False,
                )
            if subtype == "message_changed":
                inner = event.get("message")
                if not isinstance(inner, dict) or inner.get("user") != self.owner_user_id or inner.get("bot_id"):
                    return {"disposition": "ignored"}
                message_ts = inner.get("ts")
                if not isinstance(message_ts, str) or not THREAD_TS_RE.fullmatch(message_ts):
                    return {"disposition": "ignored"}
                if _has_inline_ticket_tag(str(inner.get("text") or ""), emoji):
                    return self._apply_queue_or_cancel(
                        conn,
                        cfg,
                        channel_id=channel_id,
                        message_ts=message_ts,
                        event_ts=float(raw_event_ts),
                        activate=True,
                        trigger_source="self_dm_tag",
                    )
                existing = conn.execute(
                    "SELECT trigger_source FROM chore_tickets WHERE ticket_key = ?",
                    (f"{channel_id}:{message_ts}",),
                ).fetchone()
                if existing is not None and existing["trigger_source"] == "self_dm_tag":
                    return self._apply_queue_or_cancel(
                        conn,
                        cfg,
                        channel_id=channel_id,
                        message_ts=message_ts,
                        event_ts=float(raw_event_ts),
                        activate=False,
                        trigger_source="self_dm_tag",
                        write_tombstone_if_missing=False,
                    )
        return {"disposition": "ignored"}

    @contextmanager
    def _claim_worker(self, *, wait: bool = False):
        if not self._worker_lock.acquire(blocking=wait):
            yield False
            return
        fh, locked = open(_ensure_private_dir(self.state_dir) / ".worker.lock", "a+", encoding="utf-8"), False
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX if wait else (fcntl.LOCK_EX | fcntl.LOCK_NB))
            locked = True
            yield True
        except BlockingIOError:
            yield False
        finally:
            if locked:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            fh.close()
            self._worker_lock.release()

    def process_pending(self, *, _locked: bool = False) -> list[dict[str, Any]]:
        if not _locked:
            with self._claim_worker(wait=False) as ok:
                return self.process_pending(_locked=True) if ok else []
        try:
            outcomes: list[dict[str, Any]] = []
            tried: set[str] = set()
            while True:
                with self._db_lock:
                    with db_session(self.state_dir) as conn:
                        rows = conn.execute(
                            """
                            SELECT * FROM chore_tickets
                            WHERE state IN ('cancelling', 'queued')
                            ORDER BY CASE state WHEN 'cancelling' THEN 0 ELSE 1 END, last_event_ts ASC
                            """
                        ).fetchall()
                row = next((r for r in rows if r["ticket_key"] not in tried), None)
                if row is None:
                    break
                tried.add(row["ticket_key"])
                if row["state"] == "cancelling":
                    outcomes.append(self._execute_cancel(dict(row)))
                else:
                    outcomes.append(self._execute_launch(dict(row)))
            return outcomes
        finally:
            pass

    def _execute_cancel(self, row: dict[str, Any]) -> dict[str, Any]:
        ticket_key = row["ticket_key"]
        try:
            archived = self.launcher.archive_unanswered_chore(
                workspace_id=row.get("workspace_id"),
                agent_id=row.get("agent_id"),
            )
        except Exception as exc:
            err_code = exc.code if isinstance(exc, ChoreError) else type(exc).__name__
            attempts = int(row.get("attempts") or 0) + 1
            with self._db_lock:
                with db_session(self.state_dir) as conn:
                    conn.execute(
                        "UPDATE chore_tickets SET attempts = ?, last_error = ?, updated_at = ? WHERE ticket_key = ? AND state = 'cancelling'",
                        (attempts, f"{err_code}: {exc}", _utc_now(), ticket_key),
                    )
            return {"disposition": "cancel_retry", "ticket_key": ticket_key, "error": err_code}

        with self._db_lock:
            with db_session(self.state_dir) as conn:
                cur = conn.execute("SELECT desired_state FROM chore_tickets WHERE ticket_key = ?", (ticket_key,)).fetchone()
                if cur is not None and cur["desired_state"] == "active":
                    resumed_state = "queued" if archived else "active"
                    conn.execute(
                        """
                        UPDATE chore_tickets
                        SET state = ?, workspace_id = CASE WHEN ? THEN NULL ELSE workspace_id END,
                            agent_id = CASE WHEN ? THEN NULL ELSE agent_id END,
                            attempts = 0, last_error = NULL, updated_at = ?
                        WHERE ticket_key = ?
                        """,
                        (resumed_state, int(archived), int(archived), _utc_now(), ticket_key),
                    )
                    return {"disposition": resumed_state, "ticket_key": ticket_key, "archived": archived}
                new_state = "cancelled" if archived else "detached"
                conn.execute(
                    """
                    UPDATE chore_tickets
                    SET state = ?, workspace_id = CASE WHEN ? THEN NULL ELSE workspace_id END,
                        agent_id = CASE WHEN ? THEN NULL ELSE agent_id END,
                        last_error = NULL, updated_at = ?
                    WHERE ticket_key = ?
                    """,
                    (new_state, int(archived), int(archived), _utc_now(), ticket_key),
                )
        return {"disposition": new_state, "ticket_key": ticket_key, "archived": archived}

    def _execute_launch(self, row: dict[str, Any]) -> dict[str, Any]:
        ticket_key = row["ticket_key"]
        channel_id = row["channel_id"]
        message_ts = row["message_ts"]
        trigger_source = str(row.get("trigger_source") or "reaction")
        with self._db_lock:
            with db_session(self.state_dir) as conn:
                emoji = str(self._config(conn)["emoji"])
        try:
            if channel_id != "CLI":
                self.slack.ensure_identity(team_id=self.team_id, owner_user_id=self.owner_user_id)
            if trigger_source == "self_dm_tag" and not self.slack.is_self_dm(channel_id, self.owner_user_id):
                with self._db_lock:
                    with db_session(self.state_dir) as conn:
                        conn.execute(
                            "UPDATE chore_tickets SET desired_state = 'cancelled', state = 'cancelled', updated_at = ? WHERE ticket_key = ?",
                            (_utc_now(), ticket_key),
                        )
                return {"disposition": "ignored_non_self_dm", "ticket_key": ticket_key}

            if channel_id == "CLI":
                channel_label, thread_ts, target_msg = "CLI", message_ts, {"ts": message_ts, "user": self.owner_user_id, "text": _strip_inline_ticket_tags(str(row.get("title") or ""), emoji=emoji).strip()}
                thread_msgs = [target_msg]
            else:
                channel_label = self.slack.channel_label(channel_id, self.owner_user_id)
                thread_ts, target_msg, thread_msgs = self.slack.fetch_thread_context(channel_id, message_ts)
            raw_author = target_msg.get("user") or target_msg.get("bot_id") or ""
            is_self_chore = bool(channel_id == "CLI" or (raw_author == self.owner_user_id and channel_label == "Self-DM"))
            author_label = (
                self.owner_display_name
                if is_self_chore
                else (
                    target_msg.get("user_label")
                    or self.slack.user_label(raw_author if str(raw_author).startswith(("U", "W")) else None)
                    or str(raw_author)
                )
            )
            raw_target_text = render_slack_message(target_msg)
            # Only honor inline `!<tier>` overrides when authored by the owner!
            if raw_author == self.owner_user_id:
                cleaned_target_text, inline_tier = strip_inline_tier_tags(
                    raw_target_text, self.router.valid_inline_aliases
                )
            else:
                cleaned_target_text, inline_tier = raw_target_text, None
            if trigger_source == "cli_permalink" and row.get("title"):
                inline_tier = strip_inline_tier_tags(str(row["title"]), self.router.valid_inline_aliases)[1] or inline_tier

            thread_text = "\n".join(render_slack_message(m) for m in thread_msgs[:15])
            all_urls = extract_urls(f"{cleaned_target_text}\n{thread_text}")
            intake_ctx = IntakeContext(
                ticket_key=ticket_key,
                channel_id=channel_id,
                channel_label=channel_label,
                message_ts=message_ts,
                thread_ts=thread_ts,
                author_label=author_label,
                target_text=cleaned_target_text,
                thread_text=thread_text,
                urls=all_urls,
                work_cwd=self.launcher.work_cwd,
                slack_thread_fetcher=(lambda cid, ts: self.slack.fetch_thread_context(cid, ts)[2]) if self.slack._token else None,
            )
            artifacts = self.hydrators.run(intake_ctx)
            # Hydrate full unclipped nested URLs collected inside linked Slack threads!
            nested_urls: list[str] = []
            for art in artifacts:
                if art.source_type == "slack_permalink":
                    for u in art.metadata.get("urls") or ():
                        if isinstance(u, str) and u not in all_urls and u not in nested_urls:
                            nested_urls.append(u)
            extra_urls = tuple(nested_urls[:8])
            if extra_urls:
                nested_ctx = IntakeContext(
                    ticket_key=ticket_key,
                    channel_id=channel_id,
                    channel_label=channel_label,
                    message_ts=message_ts,
                    thread_ts=thread_ts,
                    author_label=author_label,
                    target_text=cleaned_target_text,
                    thread_text=thread_text,
                    urls=extra_urls,
                    work_cwd=self.launcher.work_cwd,
                    slack_thread_fetcher=None,
                )
                artifacts.extend(
                    a for a in self.hydrators.run(nested_ctx, url_only=True) if a.source_type != "slack_permalink"
                )

            decision = self.router.route(intake_ctx, artifacts, inline_tier_alias=inline_tier)
            permalink = "local://cli-enqueue" if channel_id == "CLI" else f"{self.archives_base_url}{channel_id}/p{message_ts.replace('.', '')}"
            if thread_ts != message_ts:
                permalink += f"?thread_ts={thread_ts}&cid={channel_id}"

            title = format_chore_title(
                channel_label,
                cleaned_target_text,
                author_label,
                is_owner=(raw_author == self.owner_user_id),
                emoji=emoji,
                title_hint=decision.title_hint,
                is_pr_review=decision.is_pr_review,
            )
            prompt = build_chore_prompt(
                title=title,
                permalink=permalink,
                channel_label=channel_label,
                channel_id=channel_id,
                target_ts=message_ts,
                thread_ts=thread_ts,
                author_label=author_label or "colleague",
                target_text=cleaned_target_text,
                thread_messages=thread_msgs,
                artifacts=artifacts,
                decision=decision,
                is_self_chore=is_self_chore,
                context_files=self.context_files,
            )
            workspace_id, agent_id = self.launcher.launch_chore(
                title=title,
                prompt=prompt,
                ticket_key=ticket_key,
                provider=decision.provider,
                thinking=decision.thinking,
                folder_id=decision.folder_id,
                folder_title=decision.folder_title,
            )
        except Exception as exc:
            err_code = exc.code if isinstance(exc, ChoreError) else type(exc).__name__
            attempts = int(row.get("attempts") or 0) + 1
            next_state = "failed" if attempts >= MAX_LAUNCH_ATTEMPTS else "queued"
            with self._db_lock:
                with db_session(self.state_dir) as conn:
                    conn.execute(
                        "UPDATE chore_tickets SET state = ?, attempts = ?, last_error = ?, updated_at = ? WHERE ticket_key = ? AND state = 'queued'",
                        (next_state, attempts, f"{err_code}: {exc}", _utc_now(), ticket_key),
                    )
            return {"disposition": next_state, "ticket_key": ticket_key, "error": err_code, "attempts": attempts}

        route_meta = {
            "route": decision.route_name,
            "tier": decision.tier,
            "provider": decision.provider,
            "thinking": decision.thinking,
            "folder_id": decision.folder_id,
            "skills": [s.name for s in decision.skills],
            "hydrated": [a.source_type for a in artifacts],
        }
        cancel_immediately = False
        with self._db_lock:
            with db_session(self.state_dir) as conn:
                cur = conn.execute("SELECT desired_state FROM chore_tickets WHERE ticket_key = ?", (ticket_key,)).fetchone()
                if cur is not None and cur["desired_state"] == "cancelled":
                    cancel_immediately = True
                else:
                    conn.execute(
                        """
                        UPDATE chore_tickets
                        SET channel_label = ?, thread_ts = ?, author_label = ?, title = ?, permalink = ?,
                            route_json = ?, state = 'active', workspace_id = ?, agent_id = ?, last_error = NULL, updated_at = ?
                        WHERE ticket_key = ?
                        """,
                        (
                            channel_label,
                            thread_ts,
                            author_label,
                            title,
                            permalink,
                            json.dumps(route_meta),
                            workspace_id,
                            agent_id,
                            _utc_now(),
                            ticket_key,
                        ),
                    )
        if cancel_immediately:
            try:
                self.launcher.archive_unanswered_chore(workspace_id=workspace_id, agent_id=agent_id)
                final_state = "cancelled"
            except ChoreError:
                final_state = "cancelling"
            with self._db_lock:
                with db_session(self.state_dir) as conn:
                    conn.execute(
                        "UPDATE chore_tickets SET state = ?, workspace_id = ?, agent_id = ?, updated_at = ? WHERE ticket_key = ?",
                        (
                            final_state,
                            None if final_state == "cancelled" else workspace_id,
                            None if final_state == "cancelled" else agent_id,
                            _utc_now(),
                            ticket_key,
                        ),
                    )
            return {"disposition": final_state, "ticket_key": ticket_key, "archived": final_state == "cancelled"}

        return {
            "disposition": "launched",
            "ticket_key": ticket_key,
            "title": title,
            "workspace_id": workspace_id,
            "agent_id": agent_id,
            "route": route_meta,
        }

    def reconcile_recent_reactions(self) -> dict[str, Any]:
        cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=DELIVERY_RETENTION_DAYS)).isoformat()
        with self._db_lock:
            with db_session(self.state_dir) as conn:
                cfg = self._config(conn)
                emoji = str(cfg["emoji"])
                enrolled_at = float(cfg["enrolled_at"])
                conn.execute("DELETE FROM chore_deliveries WHERE received_at < ?", (cutoff_iso,))

        self.slack.ensure_identity(team_id=self.team_id, owner_user_id=self.owner_user_id)
        page = self.slack.get("reactions.list", {"user": self.owner_user_id, "limit": 40, "full": "true"})
        items = page.get("items") or []
        enqueued = 0
        for entry in items:
            if not isinstance(entry, dict) or entry.get("type") != "message":
                continue
            channel_id = entry.get("channel")
            msg = entry.get("message") or {}
            message_ts = msg.get("ts")
            if (
                not isinstance(channel_id, str)
                or not CHANNEL_ID_RE.fullmatch(channel_id)
                or not isinstance(message_ts, str)
                or not THREAD_TS_RE.fullmatch(message_ts)
            ):
                continue
            reactions = msg.get("reactions") or []
            matched = any(
                isinstance(r, dict) and r.get("name") == emoji and self.owner_user_id in (r.get("users") or [])
                for r in reactions
            )
            if not matched or float(message_ts) < enrolled_at - 7 * 86400:
                continue
            ticket_key = f"{channel_id}:{message_ts}"
            with self._db_lock:
                with db_session(self.state_dir) as conn:
                    if conn.execute("SELECT 1 FROM chore_tickets WHERE ticket_key = ?", (ticket_key,)).fetchone():
                        continue
                    conn.execute(
                        """
                        INSERT INTO chore_tickets
                            (ticket_key, channel_id, message_ts, trigger_source, desired_state, state, last_event_ts, attempts, updated_at)
                        VALUES (?, ?, ?, 'reaction', 'active', 'queued', ?, 0, ?)
                        """,
                        (ticket_key, channel_id, message_ts, float(message_ts), _utc_now()),
                    )
                    enqueued += 1

        self_dm_id = self.slack.self_dm_channel_id(self.owner_user_id)
        if self_dm_id:
            try:
                dm_hist = self.slack.get("conversations.history", {"channel": self_dm_id, "limit": 20})
            except ChoreError:
                dm_hist = {}
            for msg in dm_hist.get("messages") or []:
                if not isinstance(msg, dict) or msg.get("subtype") is not None or msg.get("bot_id"):
                    continue
                message_ts = msg.get("ts")
                if (
                    msg.get("user") != self.owner_user_id
                    or not isinstance(message_ts, str)
                    or not THREAD_TS_RE.fullmatch(message_ts)
                    or float(message_ts) < enrolled_at
                    or not _has_inline_ticket_tag(str(msg.get("text") or ""), emoji)
                ):
                    continue
                ticket_key = f"{self_dm_id}:{message_ts}"
                with self._db_lock:
                    with db_session(self.state_dir) as conn:
                        if conn.execute("SELECT 1 FROM chore_tickets WHERE ticket_key = ?", (ticket_key,)).fetchone():
                            continue
                        conn.execute(
                            """
                            INSERT INTO chore_tickets
                                (ticket_key, channel_id, message_ts, trigger_source, desired_state, state, last_event_ts, attempts, updated_at)
                            VALUES (?, ?, ?, 'self_dm_tag', 'active', 'queued', ?, 0, ?)
                            """,
                            (ticket_key, self_dm_id, message_ts, float(message_ts), _utc_now()),
                        )
                        enqueued += 1

        outcomes = self.process_pending()
        launched = [o for o in outcomes if o.get("disposition") == "launched"]
        errors = [o for o in outcomes if o.get("disposition") in ("queued", "failed", "cancel_retry")]
        return {"ok": True, "checked": len(items), "enqueued": enqueued, "launched": launched, "errors": errors}

    def enqueue(self, raw_text: str) -> dict[str, Any]:
        text = (raw_text or "").strip()
        if not text:
            raise ChoreError("empty_chore", "Provide a chore description, PR URL, or Slack permalink.")
        now_epoch, now_iso = _epoch_now(), _utc_now()
        stripped_body, cli_tier = strip_inline_tier_tags(_strip_inline_ticket_tags(text).strip(), self.router.valid_inline_aliases)
        perm_m = SLACK_PERMALINK_RE.match(stripped_body.strip("<>").strip())
        channel_id, message_ts, src, seed = (perm_m.group(1), f"{perm_m.group(2)[:10]}.{perm_m.group(2)[10:]}", "cli_permalink", f"!{cli_tier}" if cli_tier else "") if perm_m else ("CLI", f"{int(now_epoch):010d}.{int((now_epoch % 1) * 1_000_000):06d}", "cli", text)
        ticket_key = f"{channel_id}:{message_ts}"
        with self._claim_worker(wait=True):
            with self._db_lock, db_session(self.state_dir) as conn:
                conn.execute("INSERT OR IGNORE INTO chore_config (id, emoji, enrolled_at, updated_at) VALUES (1, ?, ?, ?)", (DEFAULT_EMOJI, now_epoch, now_iso))
                cur = conn.execute("SELECT state, workspace_id, agent_id FROM chore_tickets WHERE ticket_key = ?", (ticket_key,)).fetchone()
                if cur is not None and cur["state"] == "active":
                    return {"ok": True, "disposition": "already_active", "ticket_key": ticket_key, "workspace_id": cur["workspace_id"], "agent_id": cur["agent_id"]}
                conn.execute("INSERT INTO chore_tickets (ticket_key, channel_id, message_ts, title, trigger_source, desired_state, state, last_event_ts, attempts, updated_at) VALUES (?, ?, ?, ?, ?, 'active', 'queued', ?, 0, ?) ON CONFLICT(ticket_key) DO UPDATE SET title=excluded.title, desired_state='active', state='queued', last_event_ts=excluded.last_event_ts, attempts=0, last_error=NULL, updated_at=excluded.updated_at", (ticket_key, channel_id, message_ts, seed, src, now_epoch, now_iso))
            matched = next((o for o in self.process_pending(_locked=True) if o.get("ticket_key") == ticket_key), None)
        return {"ok": True, **(matched or {"disposition": "queued", "ticket_key": ticket_key})}


def build_coordinator_from_config(
    cfg: dict[str, Any],
    *,
    config_file: Path | None,
    state_dir_override: Path | None = None,
    mode_override: str | None = None,
    require_slack: bool = True,
) -> tuple[ChoreCoordinator, dict[str, str]]:
    state_dir = Path(state_dir_override or cfg.get("state_dir") or DEFAULT_STATE_DIR).expanduser()
    creds_file = Path(cfg.get("credentials_file") or DEFAULT_CREDENTIALS_FILE).expanduser()
    creds = read_credentials(creds_file) if (require_slack or creds_file.exists()) else {}
    user_token = creds.get("user_token") or ""
    if require_slack and not user_token:
        raise ChoreError("slack_user_token_required", f"Set user_token (xoxp-...) in {creds_file}.")

    team_id = str(cfg.get("team_id") or creds.get("team_id") or "").strip()
    app_id = str(cfg.get("app_id") or creds.get("app_id") or "").strip()
    owner_user_id = str(cfg.get("owner_user_id") or creds.get("owner_user_id") or "").strip()
    if not require_slack:
        team_id, app_id, owner_user_id = team_id or "LOCAL", app_id or "LOCAL", owner_user_id or "LOCAL"
    if not team_id or not app_id or not owner_user_id:
        raise ChoreError(
            "missing_slack_identity",
            "Configure team_id, app_id, and owner_user_id in config.json or slack-credentials.json.",
        )

    folders_raw = cfg.get("folders_file")
    folders_file = Path(str(folders_raw)).expanduser() if folders_raw else None
    launcher = PaseoLauncher(
        paseo_cli=Path(cfg.get("paseo_cli") or DEFAULT_PASEO_CLI),
        paseo_home=Path(cfg.get("paseo_home") or DEFAULT_PASEO_HOME),
        folders_file=folders_file,
        work_cwd=Path(cfg.get("work_cwd") or DEFAULT_WORK_CWD),
        mode=str(mode_override or cfg.get("agent_mode") or DEFAULT_MODE),
        config_file=config_file,
    )
    router = ChoreRouter(cfg.get("routing") if isinstance(cfg.get("routing"), dict) else cfg)
    default_folder = router.folders.get("default") or {"id": "chores-tickets", "title": "Chores & Tickets"}
    ensure_sidebar_folder(folders_file, folder_id=default_folder["id"], folder_title=default_folder["title"])

    hydrators = HydrationPipeline.from_config(cfg.get("hydrators") if isinstance(cfg.get("hydrators"), list) else None)
    coord = ChoreCoordinator(
        state_dir,
        SlackWebReader(user_token),
        launcher,
        team_id=team_id,
        app_id=app_id,
        owner_user_id=owner_user_id,
        archives_base_url=str(cfg.get("archives_base_url") or "https://slack.com/archives/"),
        owner_display_name=str(cfg.get("owner_display_name") or "Owner"),
        hydrators=hydrators,
        router=router,
        context_files=list(cfg.get("context_files") or ()),
    )
    return coord, creds


def listen_loop(coord: ChoreCoordinator, app_token: str) -> int:
    try:
        from slack_sdk.socket_mode import SocketModeClient
        from slack_sdk.socket_mode.response import SocketModeResponse
        from slack_sdk.web import WebClient
    except ImportError:
        raise ChoreError(
            "slack_sdk_required",
            "Install slack_sdk (`pip install slack_sdk`) or add its directory to `python_paths` in config.json.",
        ) from None

    stop_event = Event()
    wake_event = Event()
    reconcile_requested = Event()

    def worker_main() -> None:
        next_reconcile = 0.0
        while not stop_event.is_set():
            now = time.monotonic()
            if reconcile_requested.is_set() or now >= next_reconcile:
                reconcile_requested.clear()
                next_reconcile = now + RECONCILE_INTERVAL_SECONDS
                try:
                    out = coord.reconcile_recent_reactions()
                    if out.get("launched") or out.get("errors"):
                        print(json.dumps({"event": "reconcile", **out}), flush=True)
                except ChoreError as exc:
                    if exc.retry_after:
                        next_reconcile = time.monotonic() + float(exc.retry_after)
                    print(f"Reconcile deferred ({exc.code}): {exc}", file=sys.stderr, flush=True)
                except Exception as exc:
                    print(f"Reconcile unexpected error: {exc}", file=sys.stderr, flush=True)

            try:
                for res in coord.process_pending():
                    print(json.dumps(res), flush=True)
            except Exception as exc:
                print(f"Worker pending error: {exc}", file=sys.stderr, flush=True)

            wake_event.wait(timeout=5.0)
            wake_event.clear()

    sdk_log = logging.Logger("chore_intake.slack_sdk", level=logging.CRITICAL + 1)
    web = WebClient(timeout=10, ssl=_tls_context(), logger=sdk_log, retry_handlers=[])
    client = SocketModeClient(app_token=app_token, web_client=web, logger=sdk_log, concurrency=1)

    def on_message(_client: Any, message: dict[str, Any], _raw: str | None) -> None:
        if isinstance(message, dict) and message.get("type") == "hello":
            reconcile_requested.set()
            wake_event.set()

    def on_request(socket_client: Any, req: Any) -> None:
        if getattr(req, "type", None) != "events_api":
            return
        try:
            enq = coord.enqueue_envelope(req.payload)
        except Exception as exc:
            print(f"Chore intake enqueue rejected: {exc}", file=sys.stderr, flush=True)
            return
        try:
            socket_client.send_socket_mode_response(SocketModeResponse(envelope_id=req.envelope_id))
        except Exception as exc:
            print(f"Socket Mode ACK failed: {exc}", file=sys.stderr, flush=True)
        if enq.get("disposition") in ("queued", "cancelling"):
            wake_event.set()

    client.message_listeners.append(on_message)
    client.socket_mode_request_listeners.append(on_request)

    def handle_sig(_signum: int, _frame: Any) -> None:
        stop_event.set()
        wake_event.set()

    prev_term = signal.signal(signal.SIGTERM, handle_sig)
    prev_int = signal.signal(signal.SIGINT, handle_sig)
    worker = Thread(target=worker_main, name="chore-intake-worker", daemon=True)
    worker.start()
    try:
        client.connect()
        stop_event.wait()
    finally:
        stop_event.set()
        wake_event.set()
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGINT, prev_int)
        client.close()
        worker.join(timeout=5.0)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG_FILE, help="Path to 0600 JSON config file")
    ap.add_argument("--state-dir", type=Path, default=None, help="Override SQLite state directory")
    sub = ap.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", allow_abbrev=False)
    p_init.add_argument("--emoji", default=None, help="Slack reaction emoji name without colons (default: ticket)")
    p_init.add_argument("--since-epoch", type=float, default=None)

    sub.add_parser("status", allow_abbrev=False)

    p_rec = sub.add_parser("reconcile", allow_abbrev=False)
    p_rec.add_argument("--agent-mode", default=None)

    p_listen = sub.add_parser("listen", allow_abbrev=False)
    p_listen.add_argument("--agent-mode", default=None)

    p_enq = sub.add_parser("enqueue", allow_abbrev=False)
    p_enq.add_argument("text", nargs="+", help="Chore text, GitHub PR/Issue URL, or Slack archive permalink")
    p_enq.add_argument("--agent-mode", default=None)
    try:
        args = ap.parse_args(argv)
        cfg = load_runtime_config(args.config)
        state_dir = Path(args.state_dir or cfg.get("state_dir") or DEFAULT_STATE_DIR).expanduser()

        if args.command == "init":
            emoji = str(args.emoji or cfg.get("emoji") or DEFAULT_EMOJI)
            folders_raw = cfg.get("folders_file")
            folders_file = Path(str(folders_raw)).expanduser() if folders_raw else None
            print(json.dumps(init_store(state_dir, emoji=emoji, since_epoch=args.since_epoch, folders_file=folders_file)))
            return 0
        if args.command == "status":
            print(json.dumps(store_status(state_dir)))
            return 0
        if args.command == "reconcile":
            coord, _ = build_coordinator_from_config(
                cfg,
                config_file=args.config,
                state_dir_override=args.state_dir,
                mode_override=args.agent_mode,
            )
            print(json.dumps(coord.reconcile_recent_reactions()))
            return 0
        if args.command == "enqueue":
            raw_chore = " ".join(args.text)
            coord, _ = build_coordinator_from_config(cfg, config_file=args.config, state_dir_override=args.state_dir, mode_override=args.agent_mode, require_slack=any(SLACK_PERMALINK_RE.match(u) for u in extract_urls(raw_chore)))
            print(json.dumps(coord.enqueue(raw_chore)))
            return 0
        if args.command == "listen":
            coord, creds = build_coordinator_from_config(
                cfg,
                config_file=args.config,
                state_dir_override=args.state_dir,
                mode_override=args.agent_mode,
            )
            app_token = creds.get("app_token")
            if not app_token:
                raise ChoreError("slack_app_token_required", "Set app_token (xapp-...) in slack-credentials.json.")
            return listen_loop(coord, app_token)
    except ChoreError as exc:
        print(json.dumps({"ok": False, "error": {"code": exc.code, "message": str(exc)}}), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
