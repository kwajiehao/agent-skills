"""Deterministic skill discovery, tiered Gemini model routing, and opt-in tie-breaker."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
from typing import Any

from hydrators import BARE_PR_NUM_RE, GITHUB_ITEM_RE, HydratedArtifact, IntakeContext, extract_urls

FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|$)", re.S)
SLASH_SKILL_RE = re.compile(r"(?:^|(?<=[\s(\[{]))[/$]([a-z0-9][a-z0-9_-]{1,63})(?=$|[\s)\]}.,!?;:])", re.I)
INLINE_TIER_TAG_RE = re.compile(r"(?:^|(?<=[\s(\[{]))!([a-z0-9_-]{2,24})(?=$|[\s)\]}.,!?;:])", re.I)
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")

STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "when",
        "use",
        "only",
        "not",
        "into",
        "your",
        "are",
        "any",
        "can",
        "you",
        "please",
        "help",
        "check",
        "look",
        "make",
        "run",
        "file",
        "files",
        "code",
        "task",
        "tasks",
    }
)

PR_REVIEW_VERBS_RE = re.compile(
    r"(?:/pr-review\b|\breview\b|\bptal\b|\blgtm\b|\bstamp\b|\bsign[- ]off\b|"
    r"\bapprov(?:e|al)\b|\bready\s+for\s+(?:review|approval|merge)\b|"
    r"\b(?:can|could|should|ok\s+to|good\s+to)\s+(?:you\s+|we\s+)?merge\b|"
    r"\bcomments?\s+(?:on|are\s+valid)\b|\brequested\s+changes\b|\baddress\s+comments\b|"
    r"\bwalk\s+through\b|\blook\s+at\s+(?:this\s+)?pr\b|\bdiff\s+review\b|"
    r"\b(?:pr|pull\s+request)\s*(?:(?:is\s+)?(?:up|open(?:ed)?|live|posted|here|ready(?:\s+for\s+\w+)?)\s*)?(?::\s*|\s+)(?:<https?://|https?://|#?\d+))",
    re.I,
)
DEEP_COMPLEXITY_RE = re.compile(
    r"\b(?:root[- ]cause|deadlock|race\s+condition|hang(?:s|ing)?|oom\b|out\s+of\s+memory|segfault|"
    r"latency\s+spike|regression|outage|incident|corrupt(?:ion)?|architecture|threat\s+model|"
    r"multi[- ]file\s+refactor|security\s+audit|vulnerability)\b",
    re.I,
)
MUTATING_OR_BUILD_VERBS_RE = re.compile(
    r"\b(?:fix|add|create|delete|clean\s*up|cleanup|wipe|purge|remove|update|bump|patch|implement|"
    r"refactor|migrate|transfer|copy|sync|rebalance|drain|undrain|open\s+a?\s*pr|submit|deploy|provision)\b",
    re.I,
)
QUESTION_CUE_RE = re.compile(
    r"(?:\?|\A\s*(?:what|where|why|how|who|which|is|are|does|do|can\s+i|status\s+of|check\s+(?:if|whether))\b)",
    re.I,
)

DEFAULT_TIERS: dict[str, dict[str, str]] = {
    "fast": {"provider": "antigravity/gemini-helium", "thinking": "medium"},
    "balanced": {"provider": "antigravity/gemini-4-neon", "thinking": "medium"},
    "deep": {"provider": "antigravity/gemini-4-carbon", "thinking": "high"},
}
DEFAULT_TIER_ALIASES: dict[str, str] = {
    "helium": "fast",
    "fast": "fast",
    "neon": "balanced",
    "balanced": "balanced",
    "carbon": "deep",
    "deep": "deep",
}
DEFAULT_FOLDERS: dict[str, dict[str, str]] = {
    "default": {"id": "chores-tickets", "title": "Chores & Tickets"},
    "pr_review": {"id": "pr-reviews-triage", "title": "PR Reviews & Triage"},
}
GENERIC_SCOPED_TRIGGERS = frozenset(
    {"review this pr", "review the diff", "look at this change", "code review"}
)


@dataclass(frozen=True)
class SkillEntry:
    name: str
    path: Path
    description: str
    triggers: tuple[str, ...] = ()
    owner_prefixes: tuple[str, ...] = ()


@dataclass(frozen=True)
class RouteDecision:
    route_name: str
    tier: str
    provider: str
    thinking: str
    folder_id: str
    folder_title: str
    skills: tuple[SkillEntry, ...]
    title_hint: str = ""
    is_pr_review: bool = False


def strip_inline_tier_tags(text: str, valid_aliases: set[str] | frozenset[str]) -> tuple[str, str | None]:
    """Extract and strip a leading/inline `!<tier>` override token if recognized."""
    chosen: str | None = None

    def _replace(match: re.Match[str]) -> str:
        nonlocal chosen
        alias = match.group(1).lower()
        if alias in valid_aliases:
            if chosen is None:
                chosen = alias
            return ""
        return match.group(0)

    cleaned = INLINE_TIER_TAG_RE.sub(_replace, text or "")
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned, chosen


class SkillCatalog:
    """Discovers `SKILL.md` frontmatter and optional markdown skill-domain trigger tables."""

    def __init__(
        self,
        *,
        skill_dirs: list[str | Path] | tuple[str | Path, ...] = ("~/.agents/skills",),
        skill_map_files: list[str | Path] | tuple[str | Path, ...] = (),
        exclude_skills: set[str] | frozenset[str] = frozenset({"chore-intake"}),
    ) -> None:
        self.skill_dirs = tuple(Path(p).expanduser() for p in skill_dirs)
        self.skill_map_files = tuple(skill_map_files)
        self.exclude_skills = frozenset(exclude_skills)

    def load_entries(self) -> dict[str, SkillEntry]:
        entries: dict[str, SkillEntry] = {}
        for root in self.skill_dirs:
            if not root.is_dir():
                continue
            try:
                children = sorted(root.iterdir())
            except OSError:
                continue
            for child in children:
                skill_md = child / "SKILL.md"
                if not skill_md.is_file():
                    continue
                parsed = self._parse_skill_md(skill_md)
                if parsed is None or parsed.name in self.exclude_skills or parsed.name in entries:
                    continue
                entries[parsed.name] = parsed

        for raw_spec in self.skill_map_files:
            if isinstance(raw_spec, dict):
                mf = Path(str(raw_spec.get("path") or "")).expanduser()
                troot = Path(str(raw_spec["target_root"])).expanduser() if raw_spec.get("target_root") else mf.parent
            else:
                mf = Path(raw_spec).expanduser()
                troot = mf.parent
            try:
                exists = mf.is_file()
            except OSError:
                exists = False
            if exists:
                self._enrich_from_skill_map(mf, entries, target_root=troot)
        return entries

    def _parse_skill_md(self, path: Path) -> SkillEntry | None:
        try:
            raw = path.read_text(encoding="utf-8", errors="ignore")[:16384]
        except OSError:
            return None
        m = FRONTMATTER_RE.match(raw)
        if not m:
            return None
        header = m.group(1)
        name_m = re.search(r"^name:\s*(.+?)\s*$", header, re.M)
        desc_m = re.search(r"^description:\s*(.+?)\s*$", header, re.M)
        if not name_m or not desc_m:
            return None
        name = name_m.group(1).strip().strip("'\"")
        desc = desc_m.group(1).strip().strip("'\"")
        if not name or not desc:
            return None
        triggers: list[str] = []
        trig_m = re.search(r"Triggers?:\s*(.+)$", desc, re.I)
        if trig_m:
            for item in trig_m.group(1).split(","):
                tok = item.strip().strip(".")
                if len(tok) >= 3:
                    triggers.append(tok.lower())
        return SkillEntry(name=name, path=path.resolve(), description=desc, triggers=tuple(triggers))

    def _enrich_from_skill_map(self, map_file: Path, entries: dict[str, SkillEntry], *, target_root: Path | None = None) -> None:
        """Parse generic Markdown tables with `Skill | ... | Owner ... | Triggers` columns."""
        try:
            lines = map_file.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            return
        base_dir = target_root or map_file.parent
        for line in lines:
            if not line.startswith("|") or "---" in line:
                continue
            cols = [c.strip() for c in line.strip("|").split("|")]
            if len(cols) < 4 or cols[0].lower() == "skill":
                continue
            link_m = MD_LINK_RE.search(cols[0])
            if not link_m:
                continue
            skill_name = link_m.group(1).strip()
            if skill_name in self.exclude_skills:
                continue
            rel_path = base_dir / link_m.group(2).strip()
            domain_desc = cols[1]
            owner_col = cols[2]
            triggers_col = cols[3]

            owners = []
            for tok in re.findall(r"`([^`]+)`", owner_col):
                prefix = tok.removesuffix("/AGENTS.md").removesuffix("/README.md").removesuffix("AGENTS.md").strip("/")
                if prefix and prefix != "repo root":
                    owners.append(prefix)
            triggers = tuple(
                t.strip(" `.").lower()
                for t in triggers_col.split(",")
                if len(t.strip(" `.")) >= 3
            )
            existing = entries.get(skill_name)
            if existing is not None:
                merged_triggers = tuple(dict.fromkeys([*existing.triggers, *triggers]))
                entries[skill_name] = SkillEntry(
                    name=existing.name,
                    path=existing.path,
                    description=existing.description,
                    triggers=merged_triggers,
                    owner_prefixes=tuple(owners),
                )
            else:
                try:
                    ok_file = rel_path.is_file()
                except OSError:
                    # macOS launchd processes without TCC Documents access cannot stat target_root,
                    # but the spawned interactive Paseo session can read rel_path directly.
                    ok_file = target_root is not None
                if ok_file:
                    entries[skill_name] = SkillEntry(
                        name=skill_name,
                        path=rel_path,
                        description=domain_desc,
                        triggers=triggers,
                        owner_prefixes=tuple(owners),
                    )

    def match_skills(
        self,
        *,
        text: str,
        hydrated_paths: tuple[str, ...] = (),
        pinned_names: tuple[str, ...] = (),
        max_skills: int = 3,
        restrict_domain_skills_to_paths: bool = False,
    ) -> tuple[SkillEntry, ...]:
        catalog = self.load_entries()
        if not catalog:
            return ()

        lowered = (text or "").lower()
        explicit_mentions = {m.group(1).lower() for m in SLASH_SKILL_RE.finditer(lowered)}
        words = {
            w
            for w in re.findall(r"[a-z0-9][a-z0-9_-]{2,}", lowered)
            if w not in STOPWORDS
        }

        scored: list[tuple[int, str, SkillEntry]] = []
        for name, entry in catalog.items():
            score = 0
            lname = name.lower()
            is_pinned_or_explicit = lname in pinned_names or lname in explicit_mentions
            path_matches = bool(
                entry.owner_prefixes
                and any(
                    any(p == prefix or p.startswith(prefix + "/") for p in hydrated_paths)
                    for prefix in entry.owner_prefixes
                )
            )
            owner_mentioned = any(
                re.search(rf"(?<![a-z0-9_-]){re.escape(pref.lower())}(?![a-z0-9_-])", lowered)
                for pref in entry.owner_prefixes
            )
            if restrict_domain_skills_to_paths and entry.owner_prefixes and not path_matches and not is_pinned_or_explicit:
                if hydrated_paths or not owner_mentioned:
                    continue
            if lname in pinned_names:
                score += 200
            if lname in explicit_mentions:
                score += 120
            if len(lname) >= 5 and re.search(rf"(?<![a-z0-9_-]){re.escape(lname)}(?![a-z0-9_-])", lowered):
                score += 45
            for trig in entry.triggers:
                if entry.owner_prefixes and not path_matches and trig in GENERIC_SCOPED_TRIGGERS:
                    continue
                if len(trig) >= 4 and re.search(rf"(?<![a-z0-9_-]){re.escape(trig)}(?![a-z0-9_-])", lowered):
                    score += 28 if " " in trig or "/" in trig or "-" in trig else 16
            if path_matches:
                score += 26
            desc_words = {
                w
                for w in re.findall(r"[a-z0-9][a-z0-9_-]{3,}", entry.description.lower())
                if w not in STOPWORDS
            }
            overlap = words & desc_words
            if len(overlap) >= 2:
                score += min(18, len(overlap) * 4)
            if score >= 16:
                scored.append((score, name, entry))

        scored.sort(key=lambda item: (-item[0], item[1]))
        return tuple(item[2] for item in scored[:max_skills])


class ChoreRouter:
    """Routes hydrated tickets to model tier, sidebar folder, and relevant skills."""

    def __init__(self, config: dict[str, Any] | None = None, *, catalog: SkillCatalog | None = None) -> None:
        cfg = config or {}
        self.tiers: dict[str, dict[str, str]] = {**DEFAULT_TIERS, **(cfg.get("tiers") or {})}
        self.tier_aliases: dict[str, str] = {**DEFAULT_TIER_ALIASES, **(cfg.get("tier_aliases") or {})}
        self.folders: dict[str, dict[str, str]] = {**DEFAULT_FOLDERS, **(cfg.get("folders") or {})}
        self.custom_routes: list[dict[str, Any]] = list(cfg.get("routes") or [])
        self.max_pinned_skills = int(cfg.get("max_pinned_skills") or 3)
        self.llm_tiebreaker: dict[str, Any] = dict(cfg.get("llm_tiebreaker") or {})
        self.catalog = catalog or SkillCatalog(
            skill_dirs=cfg.get("skill_dirs") or ("~/.agents/skills",),
            skill_map_files=cfg.get("skill_map_files") or (),
        )

    @property
    def valid_inline_aliases(self) -> frozenset[str]:
        return frozenset(self.tier_aliases.keys())

    @staticmethod
    def _is_pointer_message(target_text: str) -> bool:
        stripped = re.sub(r"<[^>]+>|https?://\S+|:[a-z0-9_+-]+:|🎫|@[A-Za-z0-9_.-]+", " ", target_text or "")
        return len(re.findall(r"[A-Za-z0-9]+", stripped)) <= 8

    def route(
        self,
        ctx: IntakeContext,
        artifacts: list[HydratedArtifact] | tuple[HydratedArtifact, ...],
        *,
        inline_tier_alias: str | None = None,
    ) -> RouteDecision:
        signals = {sig for art in artifacts for sig in art.signals}
        hydrated_paths = tuple(dict.fromkeys(p for art in artifacts for p in art.paths))
        title_hint = next((art.title_hint for art in artifacts if art.title_hint), "")
        is_pointer = self._is_pointer_message(ctx.target_text)
        # Exclude ambient shared-state rows (e.g. unrelated recent ledger entries) and background
        # thread chatter from keyword/complexity/skill scoring unless the ticket was a bare pointer link.
        scoped_summaries = [
            art.summary
            for art in artifacts
            if "shared_state_hit" not in art.signals
            and ("linked_slack_thread" not in art.signals or is_pointer)
        ]
        combined_text = "\n".join(
            part
            for part in (
                ctx.target_text,
                title_hint,
                "\n".join(scoped_summaries),
            )
            if part
        )

        # 1) Check PR Review intent first (files into `PR Reviews & Triage` + deep model).
        is_pr_review = self._is_pr_review_request(ctx.target_text, signals, artifacts)
        if is_pr_review:
            pr_title_hint = next(
                (art.title_hint for art in artifacts if art.source_type == "github_pr" and art.title_hint),
                title_hint,
            )
            pinned = ["pr-review", "software-design"]
            if "large_diff" in signals or re.search(r"\b(?:security|auth|permission|token|secret)\b", combined_text, re.I):
                pinned.append("differential-review")
            tier_key = self.tier_aliases.get(inline_tier_alias or "", "deep")
            return self._build_decision(
                route_name="pr_review",
                tier_key=tier_key,
                folder_key="pr_review",
                combined_text=combined_text,
                hydrated_paths=hydrated_paths,
                pinned_skills=tuple(pinned),
                title_hint=pr_title_hint,
                is_pr_review=True,
            )

        # 2) Explicit inline `!<alias>` override (e.g. `!carbon`, `!helium`, `!neon`).
        if inline_tier_alias and inline_tier_alias in self.tier_aliases:
            return self._build_decision(
                route_name=f"manual_{inline_tier_alias}",
                tier_key=self.tier_aliases[inline_tier_alias],
                folder_key="default",
                combined_text=combined_text,
                hydrated_paths=hydrated_paths,
                pinned_skills=(),
                title_hint=title_hint,
            )

        # 3) Custom config rules evaluated in priority order.
        for rule in self.custom_routes:
            if not isinstance(rule, dict):
                continue
            if self._matches_custom_rule(rule, ctx=ctx, combined_text=combined_text, signals=signals, paths=hydrated_paths):
                return self._build_decision(
                    route_name=str(rule.get("name") or "custom"),
                    tier_key=str(rule.get("tier") or "balanced"),
                    folder_key=str(rule.get("folder") or "default"),
                    combined_text=combined_text,
                    hydrated_paths=hydrated_paths,
                    pinned_skills=tuple(str(s) for s in (rule.get("pin_skills") or ())),
                    title_hint=title_hint,
                )

        # 4) Built-in complexity & intent rules.
        if "large_diff" in signals or "alert_link" in signals or DEEP_COMPLEXITY_RE.search(combined_text):
            return self._build_decision(
                route_name="deep_investigation",
                tier_key="deep",
                folder_key="default",
                combined_text=combined_text,
                hydrated_paths=hydrated_paths,
                pinned_skills=(),
                title_hint=title_hint,
            )

        if self._is_quick_readonly_question(ctx.target_text, signals):
            return self._build_decision(
                route_name="quick_lookup",
                tier_key="fast",
                folder_key="default",
                combined_text=combined_text,
                hydrated_paths=hydrated_paths,
                pinned_skills=(),
                title_hint=title_hint,
            )

        # 5) Opt-in LLM tie-breaker (disabled by default; asymmetric floor protects mutating/code chores).
        if self.llm_tiebreaker.get("enabled") is True:
            tb = self._run_llm_tiebreaker(ctx.target_text, combined_text)
            if tb is not None:
                tb_class = str(tb.get("task_class") or "")
                tb_comp = str(tb.get("complexity") or "medium")
                if tb_class == "pr_review" and "github_pr" in signals:
                    tier_key, folder_key, pr_flag = "deep", "pr_review", True
                elif tb_comp == "high":
                    tier_key, folder_key, pr_flag = "deep", "default", False
                elif tb_class == "question" and not MUTATING_OR_BUILD_VERBS_RE.search(ctx.target_text):
                    tier_key, folder_key, pr_flag = "fast", "default", False
                else:
                    tier_key, folder_key, pr_flag = "balanced", "default", False
                return self._build_decision(
                    route_name="tiebreaker",
                    tier_key=tier_key,
                    folder_key=folder_key,
                    combined_text=combined_text,
                    hydrated_paths=hydrated_paths,
                    pinned_skills=tuple(str(s) for s in (tb.get("skills") or ()) if isinstance(s, str)),
                    title_hint=str(tb.get("clean_title") or title_hint),
                    is_pr_review=pr_flag,
                )

        # 6) Standard chore default (`balanced` -> Gemini Neon medium, `Chores & Tickets`).
        return self._build_decision(
            route_name="standard_chore",
            tier_key="balanced",
            folder_key="default",
            combined_text=combined_text,
            hydrated_paths=hydrated_paths,
            pinned_skills=(),
            title_hint=title_hint,
        )

    def _is_pr_review_request(
        self,
        target_text: str,
        signals: set[str],
        artifacts: list[HydratedArtifact] | tuple[HydratedArtifact, ...] = (),
    ) -> bool:
        if "/pr-review" in (target_text or "").lower():
            return True
        target_urls = extract_urls(target_text or "")
        target_has_pr_ref = any(
            GITHUB_ITEM_RE.match(u) and "/pull/" in u for u in target_urls
        ) or BARE_PR_NUM_RE.search(target_text or "") is not None
        # If target_text was a bare forwarded Slack permalink, inspect the linked message's URLs too.
        if not target_has_pr_ref and "linked_slack_thread" in signals:
            for art in artifacts:
                if art.source_type == "slack_permalink":
                    linked_urls = art.metadata.get("urls") or ()
                    if any(isinstance(u, str) and GITHUB_ITEM_RE.match(u) and "/pull/" in u for u in linked_urls):
                        target_has_pr_ref = True
                        break
        if "github_pr" not in signals and not target_has_pr_ref:
            return False
        if PR_REVIEW_VERBS_RE.search(target_text or ""):
            return True
        if not target_has_pr_ref or MUTATING_OR_BUILD_VERBS_RE.search(target_text or ""):
            return False
        # Bare PR link (with optional greeting/mention/ticket tag) defaults to PR review.
        stripped = re.sub(r"<[^>]+>|https?://\S+|:[a-z0-9_+-]+:|🎫|@[A-Za-z0-9_.-]+", " ", target_text or "")
        stripped = re.sub(r"\b(?:hi|hey|hello|please|pls|thanks|ty|cc|fyi|link)\b", " ", stripped, flags=re.I)
        words = re.findall(r"[A-Za-z0-9]+", stripped)
        return len(words) <= 3

    def _is_quick_readonly_question(self, target_text: str, signals: set[str]) -> bool:
        if "github_pr" in signals or "github_issue" in signals or "alert_link" in signals:
            return False
        txt = (target_text or "").strip()
        if not txt or len(txt) > 280:
            return False
        if MUTATING_OR_BUILD_VERBS_RE.search(txt) or DEEP_COMPLEXITY_RE.search(txt):
            return False
        return QUESTION_CUE_RE.search(txt) is not None

    def _matches_custom_rule(
        self,
        rule: dict[str, Any],
        *,
        ctx: IntakeContext,
        combined_text: str,
        signals: set[str],
        paths: tuple[str, ...],
    ) -> bool:
        req_signals = rule.get("signals") or []
        if req_signals and not any(s in signals for s in req_signals):
            return False
        channels = rule.get("channels") or []
        if channels and ctx.channel_id not in channels and ctx.channel_label not in channels:
            return False
        keywords = rule.get("keywords") or []
        lowered = combined_text.lower()
        if keywords and not any(str(k).lower() in lowered for k in keywords):
            return False
        path_prefixes = rule.get("path_prefixes") or []
        if path_prefixes and not any(
            any(p == pref or p.startswith(str(pref).rstrip("/") + "/") for pref in path_prefixes)
            for p in paths
        ):
            return False
        url_regex = rule.get("url_regex")
        if url_regex:
            try:
                if not any(re.search(str(url_regex), u) for u in ctx.urls):
                    return False
            except re.error:
                return False
        return bool(req_signals or channels or keywords or path_prefixes or url_regex)

    def _run_llm_tiebreaker(self, target_text: str, combined_text: str) -> dict[str, Any] | None:
        argv = self.llm_tiebreaker.get("argv")
        if not isinstance(argv, list) or not argv:
            return None
        timeout_s = float(self.llm_tiebreaker.get("timeout_seconds") or 6.0)
        payload = json.dumps(
            {
                "instruction": (
                    "Classify this engineering Slack chore into JSON with keys: "
                    "task_class (pr_review|ops_preflight|code_change|question), "
                    "complexity (low|medium|high), skills (array of skill names), clean_title (<=60 chars)."
                ),
                "target_text": target_text[:1200],
                "hydrated_context": combined_text[:1800],
            }
        )
        try:
            proc = subprocess.run(
                [str(x) for x in argv],
                input=payload,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0 or not proc.stdout:
            return None
        m = re.search(r"\{.*\}", proc.stdout, re.S)
        if not m:
            return None
        try:
            parsed = json.loads(m.group(0))
            return parsed if isinstance(parsed, dict) else None
        except ValueError:
            return None

    def _build_decision(
        self,
        *,
        route_name: str,
        tier_key: str,
        folder_key: str,
        combined_text: str,
        hydrated_paths: tuple[str, ...],
        pinned_skills: tuple[str, ...],
        title_hint: str,
        is_pr_review: bool = False,
    ) -> RouteDecision:
        default_spec = DEFAULT_TIERS["balanced"]
        tier_spec = self.tiers.get(tier_key) or self.tiers.get("balanced") or default_spec
        provider = str(tier_spec.get("provider") or default_spec["provider"])
        thinking = str(tier_spec.get("thinking") or default_spec["thinking"])
        default_folder = DEFAULT_FOLDERS["default"]
        folder_spec = self.folders.get(folder_key) or self.folders.get("default") or default_folder
        folder_id = str(folder_spec.get("id") or default_folder["id"])
        folder_title = str(folder_spec.get("title") or default_folder["title"])
        skills = self.catalog.match_skills(
            text=combined_text,
            hydrated_paths=hydrated_paths,
            pinned_names=tuple(s.lower() for s in pinned_skills),
            max_skills=self.max_pinned_skills,
            restrict_domain_skills_to_paths=bool(is_pr_review or hydrated_paths),
        )
        return RouteDecision(
            route_name=route_name,
            tier=tier_key,
            provider=provider,
            thinking=thinking,
            folder_id=folder_id,
            folder_title=folder_title,
            skills=skills,
            title_hint=title_hint,
            is_pr_review=is_pr_review,
        )
