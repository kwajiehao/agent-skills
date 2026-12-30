"""Modular, read-only context pre-hydrators for incoming chore tickets.

Each hydrator implements `hydrate(ctx: IntakeContext) -> list[HydratedArtifact]`
under strict timeout and byte limits. Hydrator errors are isolated so an offline
or rate-limited external source never blocks ticket intake.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import html
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
from typing import Any, Callable, Protocol
from urllib.parse import parse_qs

URL_RE = re.compile(r"https?://[^\s<>|\"]+[^\s<>|\".,!?;:)\]}]")
GITHUB_ITEM_RE = re.compile(
    r"^https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/(pull|issues)/(\d+)(?:[/?#].*)?$"
)
BARE_PR_NUM_RE = re.compile(
    r"(?:\bpr(?:\s+review(?:\s+of)?)?\s+#?(\d{1,7})|\bpull(?:\s+request)?\s+#?(\d{1,7})|(?<!\w)#(\d{2,7}))\b",
    re.I,
)
SLACK_PERMALINK_RE = re.compile(
    r"^https?://[A-Za-z0-9-]+(?:\.enterprise)?\.slack\.com/archives/([CDG][A-Z0-9]{1,31})/p(\d{16})(?:\?(.*))?$"
)

GH_PR_JQ = (
    "{title,state,isDraft,author,additions,deletions,baseRefName,headRefName,url,"
    "file_count:(.files|length),files:(.files[:60])}"
)
MAX_HYDRATOR_STDOUT_BYTES = 262144
MAX_SUMMARY_CHARS = 1800


@dataclass(frozen=True)
class IntakeContext:
    """Normalized Slack message + thread context passed to pre-hydrators."""

    ticket_key: str
    channel_id: str
    channel_label: str
    message_ts: str
    thread_ts: str
    author_label: str
    target_text: str
    thread_text: str
    urls: tuple[str, ...]
    work_cwd: Path
    slack_thread_fetcher: Callable[[str, str], list[dict[str, Any]]] | None = None


@dataclass(frozen=True)
class HydratedArtifact:
    """Structured context fragment produced before agent launch."""

    source_type: str
    identifier: str
    summary: str
    title_hint: str = ""
    paths: tuple[str, ...] = ()
    signals: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


class ContextHydrator(Protocol):
    name: str

    def hydrate(self, ctx: IntakeContext) -> list[HydratedArtifact]: ...


def extract_urls(text: str) -> tuple[str, ...]:
    """Extract unique HTTP(S) URLs from Slack mrkdwn (`<url|label>` or bare URLs), unescaping `&amp;`."""
    if not text:
        return ()
    unescaped = html.unescape(text)
    seen: list[str] = []
    for match in re.finditer(r"<(https?://[^|>\s]+)(?:\|[^>]*)?>", unescaped):
        url = match.group(1).strip()
        if url and url not in seen:
            seen.append(url)
    scrubbed = re.sub(r"<https?://[^>]+>", " ", unescaped)
    for match in URL_RE.finditer(scrubbed):
        url = match.group(0).strip()
        if url and url not in seen:
            seen.append(url)
    return tuple(seen[:16])


def _extract_slack_item_urls_and_text(item: dict[str, Any]) -> tuple[str, tuple[str, ...]]:
    """Collect full text + attachment/block URLs before any display clipping."""
    parts: list[str] = []
    if isinstance(item.get("text"), str) and item["text"].strip():
        parts.append(item["text"])
    for att in (item.get("attachments") or [])[:8]:
        if not isinstance(att, dict):
            continue
        for k in ("title_link", "from_url", "app_unfurl_url", "text", "fallback"):
            if isinstance(att.get(k), str) and att[k]:
                parts.append(att[k])
    blocks = item.get("blocks")
    if isinstance(blocks, list):
        parts.append(json.dumps(blocks, ensure_ascii=False)[:4000])
    combined = "\n".join(parts)
    clean_line = re.sub(r"<[^>]+>", "", str(item.get("text") or "")).strip()
    if not clean_line:
        for att in (item.get("attachments") or [])[:3]:
            if isinstance(att, dict) and isinstance(att.get("title"), str) and att["title"].strip():
                clean_line = att["title"].strip()
                break
    return clean_line, extract_urls(combined)


def _resolve_cli_bin(binary: str, fallback_paths: tuple[str, ...] = ()) -> str:
    """Resolve CLI binary across PATH and standard package prefixes (e.g. under minimal launchd PATH)."""
    if "/" in binary:
        return str(Path(binary).expanduser())
    found = shutil.which(binary)
    if found:
        return found
    for cand in fallback_paths:
        if os.access(cand, os.X_OK):
            return cand
    return binary


class GitHubLinkHydrator:
    """Hydrates GitHub PR and Issue URLs (and bare PR refs) via read-only `gh` CLI metadata."""

    name = "github_url"
    is_url_hydrator = True

    def __init__(
        self,
        *,
        gh_bin: str = "gh",
        default_repo: str = "",
        timeout_seconds: float = 5.0,
        large_diff_files_threshold: int = 8,
        max_links: int = 3,
    ) -> None:
        fallbacks = ("/opt/homebrew/bin/gh", "/usr/local/bin/gh", "/usr/bin/gh") if gh_bin == "gh" else ()
        self.gh_bin = _resolve_cli_bin(gh_bin, fallbacks)
        self.default_repo = default_repo.strip("/")
        self.timeout_seconds = float(timeout_seconds)
        self.large_diff_files_threshold = int(large_diff_files_threshold)
        self.max_links = int(max_links)

    def hydrate(self, ctx: IntakeContext) -> list[HydratedArtifact]:
        artifacts: list[HydratedArtifact] = []
        seen_keys: set[str] = set()
        for url in ctx.urls:
            if len(artifacts) >= self.max_links:
                break
            m = GITHUB_ITEM_RE.match(url)
            if not m:
                continue
            owner, repo, kind, number = m.groups()
            repo_slug = f"{owner}/{repo}"
            key = f"{repo_slug}#{number}"
            if key in seen_keys:
                continue
            seen_keys.add(key)
            if kind == "pull":
                art = self._hydrate_pr(repo_slug, repo, number, fallback_url=url)
            else:
                art = self._hydrate_issue(repo_slug, repo, number)
            if art is not None:
                artifacts.append(art)

        # Hydrate bare PR references (e.g. "PR review of 42" or "#42") in target_text up to max_links.
        if len(artifacts) < self.max_links and self.default_repo and "/" in self.default_repo:
            repo_short = self.default_repo.split("/", 1)[1]
            for m in BARE_PR_NUM_RE.finditer(ctx.target_text or ""):
                if len(artifacts) >= self.max_links:
                    break
                number = m.group(1) or m.group(2) or m.group(3) or ""
                if not number:
                    continue
                key = f"{self.default_repo}#{number}"
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                art = self._hydrate_pr(self.default_repo, repo_short, number)
                if art is not None:
                    artifacts.append(art)
        return artifacts

    def _run_gh_json(self, args: list[str]) -> dict[str, Any] | None:
        try:
            proc = subprocess.run(
                [self.gh_bin, *args],
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0 or not proc.stdout:
            return None
        if len(proc.stdout) > MAX_HYDRATOR_STDOUT_BYTES:
            return None
        try:
            parsed = json.loads(proc.stdout)
            return parsed if isinstance(parsed, dict) else None
        except ValueError:
            return None

    def _hydrate_pr(
        self,
        repo_slug: str,
        repo_short: str,
        number: str,
        *,
        fallback_url: str = "",
    ) -> HydratedArtifact | None:
        data = self._run_gh_json(
            [
                "pr",
                "view",
                number,
                "--repo",
                repo_slug,
                "--json",
                "title,state,isDraft,author,additions,deletions,files,baseRefName,headRefName,url",
                "--jq",
                GH_PR_JQ,
            ]
        )
        if not data:
            # Preserve `github_pr` routing signal even if `gh` is offline or lacks access on an explicit PR URL.
            if not fallback_url:
                return None
            return HydratedArtifact(
                source_type="github_pr",
                identifier=f"{repo_slug}#{number}",
                summary=f"- **GitHub PR `{repo_slug}#{number}`** (`{fallback_url}`)",
                title_hint=f"PR {repo_short}#{number}",
                signals=("github_pr",),
                metadata={"repo": repo_slug, "number": int(number), "unhydrated": True},
            )

        pr_title = str(data.get("title") or "").strip()
        state = str(data.get("state") or "OPEN")
        if data.get("isDraft"):
            state = f"{state} (draft)"
        author = str((data.get("author") or {}).get("login") or "")
        files_raw = data.get("files") if isinstance(data.get("files"), list) else []
        paths = tuple(
            str(f.get("path"))
            for f in files_raw
            if isinstance(f, dict) and isinstance(f.get("path"), str) and f.get("path")
        )
        file_count = int(data.get("file_count") or len(paths))
        additions = int(data.get("additions") or 0)
        deletions = int(data.get("deletions") or 0)
        signals = ["github_pr"]
        if file_count > self.large_diff_files_threshold or (additions + deletions) > 600:
            signals.append("large_diff")

        sample_files = ", ".join(f"`{p}`" for p in paths[:10])
        if file_count > 10:
            sample_files += f", … (+{file_count - 10} more)"
        lines = [
            f"- **GitHub PR `{repo_slug}#{number}`:** {pr_title or '(untitled)'}",
            f"  - State: `{state}` | Author: `{author or 'unknown'}` | Diff: `+{additions}/-{deletions}` across `{file_count}` file(s)",
        ]
        if sample_files:
            lines.append(f"  - Touched files: {sample_files}")
        title_hint = f"PR {repo_short}#{number}: {pr_title}" if pr_title else f"PR {repo_short}#{number}"
        return HydratedArtifact(
            source_type="github_pr",
            identifier=f"{repo_slug}#{number}",
            summary="\n".join(lines)[:MAX_SUMMARY_CHARS],
            title_hint=title_hint,
            paths=paths[:60],
            signals=tuple(signals),
            metadata={"repo": repo_slug, "number": int(number), "file_count": file_count},
        )

    def _hydrate_issue(self, repo_slug: str, repo_short: str, number: str) -> HydratedArtifact | None:
        data = self._run_gh_json(
            ["issue", "view", number, "--repo", repo_slug, "--json", "title,state,author,labels,body,url"]
        )
        if not data:
            return None
        issue_title = str(data.get("title") or "").strip()
        state = str(data.get("state") or "OPEN")
        author = str((data.get("author") or {}).get("login") or "")
        body = re.sub(r"\s+", " ", str(data.get("body") or "")).strip()[:400]
        lines = [
            f"- **GitHub Issue `{repo_slug}#{number}`:** {issue_title or '(untitled)'} (`{state}`, by `{author or 'unknown'}`)"
        ]
        if body:
            lines.append(f"  - Excerpt: {body}")
        title_hint = f"Issue {repo_short}#{number}: {issue_title}" if issue_title else f"Issue {repo_short}#{number}"
        return HydratedArtifact(
            source_type="github_issue",
            identifier=f"{repo_slug}#{number}",
            summary="\n".join(lines)[:MAX_SUMMARY_CHARS],
            title_hint=title_hint,
            signals=("github_issue",),
            metadata={"repo": repo_slug, "number": int(number)},
        )


class SlackPermalinkHydrator:
    """Hydrates nested Slack message permalinks referenced inside a ticket."""

    name = "slack_permalink"
    is_url_hydrator = True

    def __init__(self, *, max_links: int = 2, max_messages: int = 8) -> None:
        self.max_links = int(max_links)
        self.max_messages = int(max_messages)

    def hydrate(self, ctx: IntakeContext) -> list[HydratedArtifact]:
        if ctx.slack_thread_fetcher is None:
            return []
        artifacts: list[HydratedArtifact] = []
        for url in ctx.urls:
            if len(artifacts) >= self.max_links:
                break
            m = SLACK_PERMALINK_RE.match(url)
            if not m:
                continue
            chan_id, raw_p, query = m.groups()
            msg_ts = f"{raw_p[:10]}.{raw_p[10:]}"
            qs = parse_qs(html.unescape(query or ""))
            lookup_ts = (qs.get("thread_ts") or [msg_ts])[0]
            if f"{chan_id}:{msg_ts}" == ctx.ticket_key:
                continue
            try:
                msgs = ctx.slack_thread_fetcher(chan_id, lookup_ts)
            except Exception:
                continue
            if not msgs:
                continue
            target_item = next((x for x in msgs if x.get("ts") == msg_ts), msgs[0])
            linked_first, target_urls = _extract_slack_item_urls_and_text(target_item)
            linked_first = re.sub(r"\s+", " ", linked_first).strip(" -*>•")[:80]

            discovered_urls: list[str] = list(target_urls)
            snippets = []
            for item in msgs[: self.max_messages]:
                who = str(item.get("user_label") or item.get("user") or item.get("bot_id") or "user")
                item_line, item_urls = _extract_slack_item_urls_and_text(item)
                for u in item_urls:
                    if u not in discovered_urls:
                        discovered_urls.append(u)
                txt = re.sub(r"\s+", " ", str(item.get("text") or item_line or "")).strip()[:280]
                if txt:
                    snippets.append(f"  - [{item.get('ts', '')}] {who}: {txt}")
            if not snippets:
                continue
            summary = f"- **Linked Slack thread (`{chan_id}` @ `{msg_ts}`):**\n" + "\n".join(snippets)
            artifacts.append(
                HydratedArtifact(
                    source_type="slack_permalink",
                    identifier=f"{chan_id}:{msg_ts}",
                    summary=summary[:MAX_SUMMARY_CHARS],
                    title_hint=linked_first,
                    signals=("linked_slack_thread",),
                    metadata={"urls": discovered_urls[:10], "target_text": linked_first},
                )
            )
        return artifacts


class UrlPatternHydrator:
    """Config-driven URL regex extractor for monitors, dashboards, or issue trackers."""

    is_url_hydrator = True

    def __init__(
        self,
        *,
        name: str,
        pattern: str,
        label_template: str = "{match}",
        signal: str = "",
        title_template: str = "",
    ) -> None:
        self.name = name
        self._regex = re.compile(pattern)
        self.label_template = label_template
        self.signal = signal
        self.title_template = title_template

    def hydrate(self, ctx: IntakeContext) -> list[HydratedArtifact]:
        out: list[HydratedArtifact] = []
        for url in ctx.urls:
            m = self._regex.search(url)
            if not m:
                continue
            groups = {f"g{i}": (val or "") for i, val in enumerate(m.groups(), start=1)}
            groups.update({k: (v or "") for k, v in m.groupdict().items()})
            groups["match"] = m.group(0)
            groups["url"] = url
            label = self.label_template.format(**groups)
            title_hint = self.title_template.format(**groups) if self.title_template else ""
            sigs = (self.signal,) if self.signal else ()
            out.append(
                HydratedArtifact(
                    source_type=self.name,
                    identifier=groups.get("id") or m.group(0),
                    summary=f"- **{label}** (`{url}`)"[:MAX_SUMMARY_CHARS],
                    title_hint=title_hint,
                    signals=sigs,
                    metadata=groups,
                )
            )
        return out


class SqliteStateHydrator:
    """Read-only SQLite shared-state hydrator (`mode=ro`) configured per deployment."""

    is_url_hydrator = False

    def __init__(
        self,
        *,
        name: str,
        db_path: str | Path,
        sql: str,
        params: list[str] | tuple[str, ...] = (),
        summary_heading: str = "Shared state context",
        row_template: str = "{row_json}",
        max_rows: int = 5,
    ) -> None:
        self.name = name
        self.db_path = Path(db_path).expanduser()
        self.sql = sql
        self.params = tuple(params)
        self.summary_heading = summary_heading
        self.row_template = row_template
        self.max_rows = max(1, min(int(max_rows), 20))

    def hydrate(self, ctx: IntakeContext) -> list[HydratedArtifact]:
        if not self.db_path.is_file():
            return []
        if not self.sql.lstrip().upper().startswith("SELECT"):
            return []
        tokens = {
            "ticket_key": ctx.ticket_key,
            "channel_id": ctx.channel_id,
            "channel_label": ctx.channel_label,
            "author_label": ctx.author_label,
            "target_text": ctx.target_text[:400],
        }
        bound = tuple(tokens.get(p, p) for p in self.params)
        uri = f"file:{self.db_path}?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=1.0)
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute(self.sql, bound).fetchmany(self.max_rows)
            finally:
                conn.close()
        except sqlite3.Error:
            return []
        if not rows:
            return []
        lines = [f"- **{self.summary_heading}:**"]
        for row in rows:
            row_dict = {k: row[k] for k in row.keys()}
            row_dict["row_json"] = json.dumps(row_dict, ensure_ascii=False)[:320]
            try:
                rendered = self.row_template.format(**row_dict)
            except KeyError:
                rendered = row_dict["row_json"]
            lines.append(f"  - {rendered[:320]}")
        return [
            HydratedArtifact(
                source_type=self.name,
                identifier=str(self.db_path.name),
                summary="\n".join(lines)[:MAX_SUMMARY_CHARS],
                signals=("shared_state_hit",),
            )
        ]


class CommandStateHydrator:
    """Generic read-only CLI hydrator for external/shared state indexes or MCP bridges."""

    is_url_hydrator = False

    def __init__(
        self,
        *,
        name: str,
        argv: list[str] | tuple[str, ...],
        summary_heading: str = "External context",
        timeout_seconds: float = 4.0,
        pass_stdin_json: bool = True,
        only_on_keywords: list[str] | tuple[str, ...] = (),
    ) -> None:
        self.name = name
        self.argv = tuple(str(Path(a).expanduser()) if a.startswith("~/") else str(a) for a in argv)
        self.summary_heading = summary_heading
        self.timeout_seconds = float(timeout_seconds)
        self.pass_stdin_json = bool(pass_stdin_json)
        self.only_on_keywords = tuple(k.lower() for k in only_on_keywords)

    def hydrate(self, ctx: IntakeContext) -> list[HydratedArtifact]:
        if not self.argv:
            return []
        haystack = f"{ctx.target_text}\n{ctx.thread_text}".lower()
        if self.only_on_keywords and not any(k in haystack for k in self.only_on_keywords):
            return []
        query = re.sub(r"[^A-Za-z0-9_./:-]+", " ", ctx.target_text).strip()[:160]
        expanded = [arg.replace("{query}", query).replace("{ticket_key}", ctx.ticket_key) for arg in self.argv]
        stdin_data = (
            json.dumps(
                {
                    "ticket_key": ctx.ticket_key,
                    "channel_id": ctx.channel_id,
                    "channel_label": ctx.channel_label,
                    "author_label": ctx.author_label,
                    "target_text": ctx.target_text[:2000],
                    "urls": list(ctx.urls),
                }
            )
            if self.pass_stdin_json
            else None
        )
        run_cwd = str(ctx.work_cwd) if ctx.work_cwd and ctx.work_cwd.is_dir() else None
        try:
            proc = subprocess.run(
                expanded,
                input=stdin_data,
                cwd=run_cwd,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        out = proc.stdout[:MAX_HYDRATOR_STDOUT_BYTES].strip()
        try:
            parsed = json.loads(out)
            if isinstance(parsed, dict):
                summary_body = str(parsed.get("summary") or "").strip()
                if not summary_body:
                    return []
                paths = tuple(str(x) for x in (parsed.get("paths") or []) if isinstance(x, str))
                signals = tuple(str(x) for x in (parsed.get("signals") or []) if isinstance(x, str))
                title_hint = str(parsed.get("title_hint") or "").strip()
                return [
                    HydratedArtifact(
                        source_type=self.name,
                        identifier=str(parsed.get("id") or self.name),
                        summary=f"- **{self.summary_heading}:**\n{summary_body}"[:MAX_SUMMARY_CHARS],
                        title_hint=title_hint,
                        paths=paths[:30],
                        signals=signals[:10],
                    )
                ]
        except ValueError:
            pass
        trimmed = "\n".join(f"  {line}" for line in out.splitlines()[:12])
        return [
            HydratedArtifact(
                source_type=self.name,
                identifier=self.name,
                summary=f"- **{self.summary_heading}:**\n{trimmed}"[:MAX_SUMMARY_CHARS],
            )
        ]


class HydrationPipeline:
    """Runs configured context hydrators sequentially with per-hydrator fault isolation."""

    def __init__(self, hydrators: list[ContextHydrator] | tuple[ContextHydrator, ...]) -> None:
        self.hydrators = tuple(hydrators)

    @classmethod
    def from_config(cls, entries: list[dict[str, Any]] | None = None) -> HydrationPipeline:
        if entries is None:
            return cls((GitHubLinkHydrator(), SlackPermalinkHydrator()))
        built: list[ContextHydrator] = []
        for spec in entries:
            if not isinstance(spec, dict) or spec.get("enabled", True) is False:
                continue
            htype = str(spec.get("type") or "")
            if htype == "github_url":
                built.append(
                    GitHubLinkHydrator(
                        gh_bin=str(spec.get("gh_bin") or "gh"),
                        default_repo=str(spec.get("default_repo") or ""),
                        timeout_seconds=float(spec.get("timeout_seconds") or 5.0),
                        large_diff_files_threshold=int(spec.get("large_diff_files_threshold") or 8),
                        max_links=int(spec.get("max_links") or 3),
                    )
                )
            elif htype == "slack_permalink":
                built.append(
                    SlackPermalinkHydrator(
                        max_links=int(spec.get("max_links") or 2),
                        max_messages=int(spec.get("max_messages") or 8),
                    )
                )
            elif htype == "url_pattern" and spec.get("pattern") and spec.get("name"):
                built.append(
                    UrlPatternHydrator(
                        name=str(spec["name"]),
                        pattern=str(spec["pattern"]),
                        label_template=str(spec.get("label_template") or "{match}"),
                        signal=str(spec.get("signal") or ""),
                        title_template=str(spec.get("title_template") or ""),
                    )
                )
            elif htype == "sqlite_query" and spec.get("db_path") and spec.get("sql") and spec.get("name"):
                built.append(
                    SqliteStateHydrator(
                        name=str(spec["name"]),
                        db_path=str(spec["db_path"]),
                        sql=str(spec["sql"]),
                        params=list(spec.get("params") or ()),
                        summary_heading=str(spec.get("summary_heading") or spec["name"]),
                        row_template=str(spec.get("row_template") or "{row_json}"),
                        max_rows=int(spec.get("max_rows") or 5),
                    )
                )
            elif htype == "command" and spec.get("argv") and spec.get("name"):
                built.append(
                    CommandStateHydrator(
                        name=str(spec["name"]),
                        argv=list(spec["argv"]),
                        summary_heading=str(spec.get("summary_heading") or spec["name"]),
                        timeout_seconds=float(spec.get("timeout_seconds") or 4.0),
                        pass_stdin_json=bool(spec.get("pass_stdin_json", True)),
                        only_on_keywords=list(spec.get("only_on_keywords") or ()),
                    )
                )
        return cls(built)

    def run(self, ctx: IntakeContext, *, url_only: bool = False) -> list[HydratedArtifact]:
        collected: list[HydratedArtifact] = []
        for hydrator in self.hydrators:
            if url_only and not getattr(hydrator, "is_url_hydrator", False):
                continue
            try:
                collected.extend(hydrator.hydrate(ctx))
            except Exception:
                continue
        return collected
