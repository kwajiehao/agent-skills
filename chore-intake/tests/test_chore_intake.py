from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlparse

SKILL_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = SKILL_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import chore_guard  # noqa: E402
import chore_intake  # noqa: E402
import hydrators  # noqa: E402
import router  # noqa: E402


class _FakeHTTPResponse:
    def __init__(self, payload: dict, status: int = 200, headers: dict | None = None):
        self.status = status
        self._raw = json.dumps(payload).encode("utf-8")
        self._pos = 0
        self.length = 0
        self._headers = headers or {}

    def read(self, n: int = -1) -> bytes:
        if self._pos >= len(self._raw):
            return b""
        end = len(self._raw) if n < 0 else min(len(self._raw), self._pos + n)
        chunk = self._raw[self._pos : end]
        self._pos = end
        return chunk

    def getheader(self, name: str, default: str = "") -> str:
        return self._headers.get(name, default)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class _SlackHTTPStub:
    def __init__(self):
        self.channels = {
            "C000INFRA01": {"ok": True, "channel": {"id": "C000INFRA01", "name": "infra-team"}},
            "C000ALERTS1": {"ok": True, "channel": {"id": "C000ALERTS1", "name": "alerts"}},
            "D000SELF001": {"ok": True, "channel": {"id": "D000SELF001", "is_im": True, "user": "U000OWNER01"}},
            "D000PEER001": {"ok": True, "channel": {"id": "D000PEER001", "is_im": True, "user": "U000PEER001"}},
        }
        self.im_channels = [
            {"id": "D000SELF001", "is_im": True, "user": "U000OWNER01"},
            {"id": "D000PEER001", "is_im": True, "user": "U000PEER001"},
        ]
        self.users = {
            "U000PEER001": {"ok": True, "user": {"profile": {"display_name": "Jordan Lee"}}},
        }
        self.replies = {}
        self.histories = {}
        self.reaction_items = []

    def connection_factory(self, host, **_kwargs):
        stub = self

        class _Conn:
            def request(self, method, path, headers=None):
                parsed = urlparse(path)
                qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                api = parsed.path.removeprefix("/api/")
                if api == "auth.test":
                    self._resp = _FakeHTTPResponse({"ok": True, "team_id": "T000EXAMPLE", "user_id": "U000OWNER01"})
                elif api == "conversations.info":
                    cid = qs.get("channel", "")
                    self._resp = _FakeHTTPResponse(stub.channels.get(cid, {"ok": False, "error": "channel_not_found"}))
                elif api == "users.conversations":
                    self._resp = _FakeHTTPResponse({"ok": True, "channels": stub.im_channels})
                elif api == "conversations.history":
                    cid = qs.get("channel", "")
                    self._resp = _FakeHTTPResponse({"ok": True, "messages": stub.histories.get(cid, [])})
                elif api == "users.info":
                    uid = qs.get("user", "")
                    self._resp = _FakeHTTPResponse(stub.users.get(uid, {"ok": False, "error": "missing_scope"}))
                elif api == "conversations.replies":
                    key = (qs.get("channel", ""), qs.get("ts", ""))
                    if key not in stub.replies:
                        self._resp = _FakeHTTPResponse({"ok": False, "error": "channel_not_found"})
                    else:
                        limit = int(qs.get("limit", "50"))
                        self._resp = _FakeHTTPResponse({"ok": True, "messages": stub.replies[key][:limit]})
                elif api == "reactions.list":
                    self._resp = _FakeHTTPResponse({"ok": True, "items": stub.reaction_items})
                else:
                    raise AssertionError(f"unexpected Slack API {api}")

            def getresponse(self):
                return self._resp

            def close(self):
                pass

        return _Conn()


class _SubprocessStub:
    """Handles both `gh` hydrator calls and `paseo` launcher calls."""

    def __init__(self):
        self.ws_seq = 0
        self.ag_seq = 0
        self.fail_next_run = False
        self.gh_prs = {}
        self.paseo_runs = []
        self.commands = []

    def run(self, cmd, **kwargs):
        args = [str(x) for x in cmd]
        self.commands.append(args)
        exe = Path(args[0]).name
        if exe == "gh" and args[1:3] == ["pr", "view"]:
            num = args[3]
            repo = args[args.index("--repo") + 1]
            payload = self.gh_prs.get(f"{repo}#{num}")
            if not payload:
                return subprocess.CompletedProcess(args, 1, "", "not found")
            if "--jq" in args and isinstance(payload.get("files"), list):
                payload = {
                    **payload,
                    "file_count": len(payload["files"]),
                    "files": payload["files"][:60],
                }
            return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")
        if exe == "paseo":
            rest = args[3:]
            if rest[:2] == ["workspace", "create"]:
                self.ws_seq += 1
                return subprocess.CompletedProcess(args, 0, json.dumps({"workspaceId": f"wks_{self.ws_seq}"}), "")
            if rest[:1] == ["run"]:
                if self.fail_next_run:
                    self.fail_next_run = False
                    return subprocess.CompletedProcess(args, 1, "", "provider error")
                self.ag_seq += 1
                self.paseo_runs.append(rest)
                return subprocess.CompletedProcess(args, 0, json.dumps({"agentId": f"ag_{self.ag_seq}"}), "")
            if rest[:2] == ["workspace", "archive"] or rest[:1] == ["archive"]:
                return subprocess.CompletedProcess(args, 0, "", "")
        # Allow real `/usr/bin/python3` helper invocations for CommandStateHydrator / tiebreaker tests.
        return subprocess.CompletedProcess(args, 1, "", "unhandled")


class ChoreIntakeSkillTests(unittest.TestCase):
    def test_modular_hydrators_and_fault_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            shared_db = root / "shared.sqlite3"
            conn = sqlite3.connect(str(shared_db))
            conn.execute("CREATE TABLE notes (channel TEXT, summary TEXT)")
            conn.execute("INSERT INTO notes VALUES ('C000INFRA01', 'Active migration freeze on storage-pool-a')")
            conn.commit()
            conn.close()

            helper_script = root / "ext_state.py"
            helper_script.write_text(
                "import json, sys\n"
                "inp = json.loads(sys.stdin.read())\n"
                "print(json.dumps({'id': 'inv-7', 'summary': 'Prior incident: check mount options', 'signals': ['prior_incident']}))\n",
                encoding="utf-8",
            )

            proc_stub = _SubprocessStub()
            # Simulate a 900-file PR (>64 KiB raw JSON before `--jq` slicing) plus a bare PR ref.
            proc_stub.gh_prs["example-org/core-repo#42"] = {
                "title": "feat(storage): add quota validation",
                "state": "OPEN",
                "isDraft": False,
                "author": {"login": "alice"},
                "additions": 120,
                "deletions": 30,
                "files": [{"path": f"storage/subfolder_with_long_name/mod_{i:04d}.py"} for i in range(900)],
                "url": "https://github.com/example-org/core-repo/pull/42",
            }

            real_run = subprocess.run

            def mux_run(cmd, **kw):
                if Path(str(cmd[0])).name == "gh":
                    return proc_stub.run(cmd, **kw)
                return real_run(cmd, **kw)

            class _BrokenHydrator:
                name = "broken"

                def hydrate(self, _ctx):
                    raise RuntimeError("boom")

            pipeline = hydrators.HydrationPipeline(
                (
                    _BrokenHydrator(),
                    hydrators.GitHubLinkHydrator(default_repo="example-org/core-repo", large_diff_files_threshold=8),
                    hydrators.SlackPermalinkHydrator(),
                    hydrators.UrlPatternHydrator(
                        name="monitor",
                        pattern=r"https?://example\.datadoghq\.com/monitors/(?P<id>\d+)",
                        label_template="Monitor #{id}",
                        signal="alert_link",
                    ),
                    hydrators.SqliteStateHydrator(
                        name="ledger",
                        db_path=shared_db,
                        sql="SELECT summary FROM notes WHERE channel = ?",
                        params=["channel_id"],
                        row_template="{summary}",
                    ),
                    hydrators.CommandStateHydrator(
                        name="investigations",
                        argv=[sys.executable, str(helper_script)],
                    ),
                )
            )

            fetched_slack_keys = []

            def fetch_slack(cid, ts):
                fetched_slack_keys.append((cid, ts))
                return [
                    {
                        "ts": "1700000005.000100",
                        "user_label": "Sam",
                        "text": ("x" * 270) + " https://github.com/example-org/core-repo/pull/987654",
                    }
                ]

            ctx = hydrators.IntakeContext(
                ticket_key="D000SELF001:1700000010.000100",
                channel_id="C000INFRA01",
                channel_label="#infra-team",
                message_ts="1700000010.000100",
                thread_ts="1700000010.000100",
                author_label="Alex",
                target_text="PR review of 42 and check https://example.datadoghq.com/monitors/998877",
                thread_text="",
                urls=hydrators.extract_urls(
                    "https://example.datadoghq.com/monitors/998877 "
                    "<https://example.slack.com/archives/C000ALERTS1/p1700000005000100?cid=C000ALERTS1&amp;thread_ts=1700000001.000100> "
                    "https://github.com/example-org/offline-repo/pull/500"
                ),
                work_cwd=root,
                slack_thread_fetcher=fetch_slack,
            )
            with mock.patch("hydrators.subprocess.run", side_effect=mux_run):
                arts = pipeline.run(ctx)

            types = [a.source_type for a in arts]
            self.assertEqual(types, ["github_pr", "github_pr", "slack_permalink", "monitor", "ledger", "investigations"])
            # `&amp;thread_ts=...` was unescaped so thread root `1700000001.000100` was queried, and nested URL after char 270 stayed intact!
            self.assertEqual(fetched_slack_keys, [("C000ALERTS1", "1700000001.000100")])
            slack_art = next(a for a in arts if a.source_type == "slack_permalink")
            self.assertIn("https://github.com/example-org/core-repo/pull/987654", slack_art.metadata["urls"])
            # Offline/unhydrated PR URL still preserves `github_pr` signal!
            offline_pr = arts[0]
            self.assertEqual(offline_pr.identifier, "example-org/offline-repo#500")
            self.assertIn("github_pr", offline_pr.signals)
            gh_art = arts[1]
            self.assertEqual(gh_art.title_hint, "PR core-repo#42: feat(storage): add quota validation")
            self.assertIn("large_diff", gh_art.signals)
            self.assertEqual(gh_art.metadata["file_count"], 900)
            self.assertEqual(len(gh_art.paths), 60)

    def test_skill_discovery_and_helium_neon_carbon_routing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            global_skills = root / "global-skills"
            repo_skills = root / "repo-skills"
            for base, name, desc in (
                (global_skills, "pr-review", "Review a PR or diff for correctness and failure paths."),
                (global_skills, "software-design", "Apply A Philosophy of Software Design to fight complexity with deep modules."),
                (global_skills, "ship-prep", "Prepare an open draft pull request for human review in one pass."),
                (global_skills, "differential-review", "Security-focused differential review of code changes."),
                (global_skills, "rclone-transfer", "Plan and tune bulk rclone object transfers."),
                (global_skills, "paseo", "Operate local Paseo workspaces and agents."),
                (repo_skills, "storage-ops", "Inspect and rebalance distributed storage pools."),
                (repo_skills, "ml-training-ops", "Launch and monitor distributed ML training jobs."),
            ):
                d = base / name
                d.mkdir(parents=True)
                (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {desc}\n---\n", encoding="utf-8")

            skill_map = repo_skills / "skill-domain-map.md"
            (repo_skills / "data-lance").mkdir(parents=True)
            (repo_skills / "data-lance/SKILL.md").write_text(
                "---\nname: data-lance\ndescription: Ingest Lance dataset tables.\n---\n",
                encoding="utf-8",
            )
            skill_map.write_text(
                "| Skill | Domain | Owner | Triggers |\n"
                "|---|---|---|---|\n"
                "| [storage-ops](storage-ops/SKILL.md) | Storage ops | `storage/AGENTS.md` | rebalance pool, storage quota, orphan chunks |\n"
                "| [ml-training-ops](ml-training-ops/SKILL.md) | ML training | `trainer/AGENTS.md` | review this PR, look at this change, multi-task training, sim benchmark |\n"
                "| [data-lance](data-lance/SKILL.md) | Data tables | `data/AGENTS.md` | lance, convert-parquet |\n",
                encoding="utf-8",
            )

            rt = router.ChoreRouter(
                {
                    "skill_dirs": [str(global_skills), str(repo_skills)],
                    "skill_map_files": [str(skill_map)],
                }
            )

            def mk_ctx(text: str) -> hydrators.IntakeContext:
                return hydrators.IntakeContext(
                    ticket_key="C1:1700000001.000001",
                    channel_id="C1",
                    channel_label="#eng",
                    message_ts="1700000001.000001",
                    thread_ts="1700000001.000001",
                    author_label="Jordan",
                    target_text=text,
                    thread_text="",
                    urls=hydrators.extract_urls(text),
                    work_cwd=root,
                )

            pr_art = hydrators.HydratedArtifact(
                source_type="github_pr",
                identifier="example-org/app#99",
                summary="- PR #99",
                title_hint="PR app#99: Refactor auth middleware",
                paths=("storage/quota.py",),
                signals=("github_pr",),
            )

            ledger_art = hydrators.HydratedArtifact(
                source_type="ledger",
                identifier="ledger.sqlite3",
                summary="- **Recent shared state:** Investigated deadlock and regression in Paseo workspace wks_9",
                signals=("shared_state_hit",),
            )
            bg_slack_art = hydrators.HydratedArtifact(
                source_type="slack_permalink",
                identifier="C000INFRA01:1700000002.000001",
                summary="- **Linked Slack thread:** sim benchmark and multi-task training status",
                signals=("linked_slack_thread",),
            )

            cases = [
                # (description, text, artifacts, inline_alias, exp_provider, exp_thinking, exp_folder, exp_skill)
                (
                    "bare_pr_link_goes_to_carbon_and_pr_reviews_folder",
                    "<https://github.com/example-org/app/pull/99>",
                    [pr_art],
                    None,
                    "antigravity/gemini-4-carbon",
                    "high",
                    "pr-reviews-triage",
                    "pr-review",
                ),
                (
                    "pr_ready_for_approval_with_ledger_and_sim_mentions_routes_cleanly_to_pr_review",
                    "Hi <@U000OWNER01> — following up on your offer, could we request a shared bucket for multi-task training?\n• PR ready for approval: <https://github.com/example-org/app/pull/99>",
                    [bg_slack_art, pr_art, ledger_art],
                    None,
                    "antigravity/gemini-4-carbon",
                    "high",
                    "pr-reviews-triage",
                    "pr-review",
                ),
                (
                    "quick_question_with_deadlock_in_shared_ledger_still_goes_to_helium",
                    "Where is the storage quota config defined?",
                    [ledger_art],
                    None,
                    "antigravity/gemini-helium",
                    "medium",
                    "chores-tickets",
                    "storage-ops",
                ),
                (
                    "standard_chore_goes_to_neon_and_matches_skill_map_trigger",
                    "Please clean up orphan chunks and update storage quota in staging",
                    [],
                    None,
                    "antigravity/gemini-4-neon",
                    "medium",
                    "chores-tickets",
                    "storage-ops",
                ),
                (
                    "incident_deadlock_goes_to_carbon_in_chores_folder",
                    "Investigate deadlock and latency spike on worker pool",
                    [],
                    None,
                    "antigravity/gemini-4-carbon",
                    "high",
                    "chores-tickets",
                    None,
                ),
                (
                    "manual_helium_override_wins",
                    " summarize this thread",
                    [],
                    "helium",
                    "antigravity/gemini-helium",
                    "medium",
                    "chores-tickets",
                    None,
                ),
                (
                    "short_non_review_reply_in_pr_thread_is_not_misrouted_to_pr_review",
                    "Please rebase PR #99 and fix lint",
                    [pr_art],
                    None,
                    "antigravity/gemini-4-neon",
                    "medium",
                    "chores-tickets",
                    "storage-ops",
                ),
            ]
            for label, txt, arts, alias, exp_prov, exp_think, exp_folder, exp_skill in cases:
                with self.subTest(case=label):
                    dec = rt.route(mk_ctx(txt), arts, inline_tier_alias=alias)
                    self.assertEqual(dec.provider, exp_prov)
                    self.assertEqual(dec.thinking, exp_think)
                    self.assertEqual(dec.folder_id, exp_folder)
                    if exp_skill:
                        self.assertIn(exp_skill, [s.name for s in dec.skills])
                    # Substring "rebalance" must NOT false-trigger "lance" (`data-lance`).
                    self.assertNotIn("data-lance", [s.name for s in dec.skills])
                    if label == "pr_ready_for_approval_with_ledger_and_sim_mentions_routes_cleanly_to_pr_review":
                        matched_names = [s.name for s in dec.skills]
                        self.assertIn("software-design", matched_names)
                        self.assertNotIn("paseo", matched_names)
                        self.assertNotIn("ship-prep", matched_names)
                        self.assertNotIn("ml-training-ops", matched_names)
                        self.assertEqual(dec.title_hint, "PR app#99: Refactor auth middleware")
                        title = chore_intake.format_chore_title(
                            "#eng",
                            txt,
                            "Jordan Lee",
                            title_hint=dec.title_hint,
                            is_pr_review=dec.is_pr_review,
                        )
                        self.assertEqual(title, "PR app#99: Refactor auth middleware (Jordan Lee)")
                        prompt = chore_intake.build_chore_prompt(
                            title=title,
                            permalink="https://example.slack.com/archives/C000INFRA01/p1700000001000001",
                            channel_label="#eng",
                            channel_id="C000INFRA01",
                            target_ts="1700000001.000001",
                            thread_ts="1700000001.000001",
                            author_label="Jordan Lee",
                            target_text=txt,
                            thread_messages=[
                                {
                                    "ts": "1700000001.000001",
                                    "user_label": "Jordan Lee",
                                    "text": txt,
                                    "blocks": [{"type": "rich_text", "elements": [{"type": "text", "text": "Hi — following up on your offer, could we request a shared bucket for multi-task training?"}]}],
                                }
                            ],
                            artifacts=[bg_slack_art, pr_art, ledger_art],
                            decision=dec,
                        )
                        self.assertIn("Never propose `gh pr merge` on another author's PR", prompt)
                        self.assertIn("software-design", prompt)
                        self.assertIn("deep modules, information hiding", prompt)
                        self.assertIn("CODEOWNERS", prompt)
                        self.assertEqual(prompt.count("following up on your offer"), 2)  # once in Target Message, once in Thread Context (no blocks dup!)

            # Generic scoped triggers ("look at this change") and rebalance ("lance" substring) do not pollute non-matching tasks.
            non_ml = rt.route(mk_ctx("Please rebalance pool and look at this change in firewall config"), [])
            self.assertEqual([s.name for s in non_ml.skills], ["storage-ops"])

    def test_end_to_end_full_access_dispatch_turn1_guard_and_lifecycle(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            paseo_home = root / "paseo"
            paseo_home.mkdir()
            folders_file = root / "folders.json"
            folders_file.write_text(
                json.dumps(
                    {
                        "pinned": [],
                        "folders": [
                            {"id": "pr-reviews-triage", "title": "PR Reviews & Triage", "agents": [], "sort": "recent"}
                        ],
                        "collapsed": ["archived"],
                        "names": {},
                        "archived": [],
                        "unread": [],
                    }
                ),
                encoding="utf-8",
            )

            conn = sqlite3.connect(str(paseo_home / "paseo.db"))
            conn.executescript(
                """
                CREATE TABLE timeline_scopes (id INTEGER PRIMARY KEY, agent_id TEXT, subagent_id TEXT);
                CREATE TABLE timeline_rows (
                    scope_id INTEGER, seq_start INTEGER, retired_by INTEGER,
                    item_type TEXT, client_message_id TEXT, row TEXT
                );
                INSERT INTO timeline_scopes VALUES (1, 'ag_1', NULL);
                INSERT INTO timeline_rows VALUES (1, 1, NULL, 'assistant_message', NULL, '{}');
                """
            )
            conn.commit()

            chore_intake.init_store(state_dir, emoji="ticket", since_epoch=1700000000.0, folders_file=folders_file)
            http_stub = _SlackHTTPStub()
            proc_stub = _SubprocessStub()
            proc_stub.gh_prs["example-org/service#108"] = {
                "title": "fix(ci): stabilize integration runner",
                "state": "OPEN",
                "isDraft": False,
                "author": {"login": "jordan"},
                "additions": 25,
                "deletions": 10,
                "files": [{"path": ".github/workflows/ci.yml"}],
                "url": "https://github.com/example-org/service/pull/108",
            }

            pr_ts = "1700000100.000100"
            chore_ts = "1700000200.000100"
            http_stub.replies[("D000SELF001", pr_ts)] = [
                {"ts": pr_ts, "user": "U000OWNER01", "text": ":ticket: PR review of 108"}
            ]
            http_stub.replies[("C000INFRA01", chore_ts)] = [
                {"ts": chore_ts, "user": "U000PEER001", "text": "Hi <@U000OWNER01>, could you clean up the old staging cache?"}
            ]

            with (
                mock.patch("chore_intake.HTTPSConnection", side_effect=http_stub.connection_factory),
                mock.patch("chore_intake.subprocess.run", side_effect=proc_stub.run),
                mock.patch("hydrators.subprocess.run", side_effect=proc_stub.run),
            ):
                slack = chore_intake.SlackWebReader("xoxp-placeholder-test-token-value")
                launcher = chore_intake.PaseoLauncher(
                    paseo_cli=Path("/bin/paseo"),
                    paseo_home=paseo_home,
                    folders_file=folders_file,
                    work_cwd=root,
                    mode="full-access",
                )
                coord = chore_intake.ChoreCoordinator(
                    state_dir,
                    slack,
                    launcher,
                    team_id="T000EXAMPLE",
                    app_id="A000EXAMPLE",
                    owner_user_id="U000OWNER01",
                    archives_base_url="https://example.slack.com/archives/",
                    hydrators=hydrators.HydrationPipeline(
                        (hydrators.GitHubLinkHydrator(default_repo="example-org/service"),)
                    ),
                )

                # 1) Self-DM `:ticket: PR review of 108` hydrates bare PR #108, launches Carbon (high) in `full-access`,
                # and files into `pr-reviews-triage` with the hydrated PR title!
                out_pr = coord.handle_envelope(
                    {
                        "type": "event_callback",
                        "team_id": "T000EXAMPLE",
                        "api_app_id": "A000EXAMPLE",
                        "authorizations": [{"user_id": "U000OWNER01", "is_bot": False, "team_id": "T000EXAMPLE"}],
                        "event_id": "EvPR000001",
                        "event": {
                            "type": "message",
                            "channel_type": "im",
                            "channel": "D000SELF001",
                            "user": "U000OWNER01",
                            "ts": pr_ts,
                            "event_ts": pr_ts,
                            "text": ":ticket: PR review of 108",
                        },
                    }
                )
                self.assertEqual(out_pr["disposition"], "launched")
                self.assertEqual(out_pr["title"], "PR service#108: fix(ci): stabilize integration runner")
                self.assertEqual(out_pr["route"]["provider"], "antigravity/gemini-4-carbon")
                self.assertEqual(out_pr["route"]["folder_id"], "pr-reviews-triage")
                run_args_1 = proc_stub.paseo_runs[0]
                self.assertEqual(run_args_1[run_args_1.index("--mode") + 1], "full-access")

                # 2) Standard channel 🎫 reaction launches Neon (medium) in `full-access` into `chores-tickets`.
                out_ch = coord.handle_envelope(
                    {
                        "type": "event_callback",
                        "team_id": "T000EXAMPLE",
                        "api_app_id": "A000EXAMPLE",
                        "authorizations": [{"user_id": "U000OWNER01", "is_bot": False, "team_id": "T000EXAMPLE"}],
                        "event_id": "EvCH000002",
                        "event": {
                            "type": "reaction_added",
                            "user": "U000OWNER01",
                            "reaction": "ticket",
                            "event_ts": "1700000205.000100",
                            "item": {"type": "message", "channel": "C000INFRA01", "ts": chore_ts},
                        },
                    }
                )
                self.assertEqual(out_ch["disposition"], "launched")
                self.assertEqual(out_ch["title"], "Clean up the old staging cache (Jordan)")
                self.assertEqual(out_ch["route"]["provider"], "antigravity/gemini-4-neon")
                self.assertEqual(out_ch["route"]["folder_id"], "chores-tickets")

                layout = json.loads(folders_file.read_text(encoding="utf-8"))
                by_folder = {f["id"]: [a["id"] for a in f["agents"]] for f in layout["folders"]}
                self.assertEqual(by_folder["pr-reviews-triage"], ["ag_1"])
                self.assertEqual(by_folder["chores-tickets"], ["ag_2"])

                # 2b) CLI `main(["enqueue", ...])` runs offline without Slack creds and honors `!carbon` on non-PR chores.
                cli_cfg = root / "cli_cfg.json"
                cli_cfg.write_text(json.dumps({"state_dir": str(state_dir), "paseo_cli": "/bin/paseo", "paseo_home": str(paseo_home), "folders_file": str(folders_file), "work_cwd": str(root)}), encoding="utf-8")
                os.chmod(cli_cfg, 0o600)
                self.assertEqual(chore_intake.main(["--config", str(cli_cfg), "enqueue", "!carbon", "Clean up staging cache"]), 0)
                self.assertEqual(proc_stub.paseo_runs[-1][proc_stub.paseo_runs[-1].index("--provider") + 1], "antigravity/gemini-4-carbon")

            # 3) Verify `chore_guard.py` Turn-1 & Turn-2 behavior under `--mode full-access` (including adversarial bypasses).
            wt_dir = root / ".paseo/worktrees/wt-1"
            wt_dir.mkdir(parents=True)
            wt_file = wt_dir / "fix.py"
            outside_file = root / "Documents/primary-repo/fix.py"
            nested_fake_wt = root / "Documents/primary-repo/worktrees/fake.py"
            env = {
                "CHORE_TICKET": "1",
                "PASEO_HOME": str(paseo_home),
                "PASEO_AGENT_ID": "ag_1",
                "PASEO_WORKSPACE_ID": "wks_1",
            }
            with mock.patch.dict(os.environ, env, clear=False):
                # Turn 1: writing inside ~/.paseo/worktrees/ passes; primary repo, nested `worktrees/`, relative protected path,
                # NotebookEdit, and 2-file `apply_patch` escaping on file #2 are ALL denied!
                self.assertEqual(
                    chore_guard.evaluate_hook_event({"toolCall": {"name": "write_file", "args": {"Path": str(wt_file)}}}, home=root),
                    {},
                )
                for denied_event in (
                    {"toolCall": {"name": "write_file", "args": {"Path": str(outside_file)}}},
                    {"toolCall": {"name": "write_file", "args": {"Path": str(nested_fake_wt)}}},
                    {"cwd": str(root / ".gemini/config"), "toolCall": {"name": "write_file", "args": {"Path": "hooks.json"}}},
                    {"tool_name": "NotebookEdit", "tool_input": {"notebook_path": str(root / "Documents/primary-repo/nb.ipynb")}},
                    {
                        "tool_name": "apply_patch",
                        "tool_input": {
                            "input": f"*** Begin Patch\n*** Update File: {wt_file}\n*** Update File: {root / '.gemini/config/hooks.json'}\n*** End Patch"
                        },
                    },
                    {
                        "toolCall": {
                            "name": "call_mcp_tool",
                            "args": {"ServerName": "paseo", "ToolName": "update_agent", "Arguments": {"agentId": "ag_other", "name": "clobber"}},
                        }
                    },
                ):
                    res = chore_guard.evaluate_hook_event(denied_event, home=root)
                    self.assertTrue(
                        res.get("decision") == "deny" or res.get("hookSpecificOutput", {}).get("permissionDecision") == "deny",
                        str(denied_event),
                    )

                # Turn 1 adversarial shell escapes (quoted paths, full-path python/ssh, pipes to sh, $(...), redirects, sed -i, non-draft PR, force push):
                for bad_cmd in (
                    'rm -rf "/mnt/storage/prod-data"',
                    f'sqlite3 "{paseo_home}/paseo.db" "INSERT INTO timeline_rows VALUES (1,9,NULL,\'user_message\',\'msg_x\',\'{{}}\')"',
                    'curl --json \'{"channel":"C1","text":"hi"}\' "https://slack.com/api/chat.postMessage"',
                    '"$HOME/.local/bin/paseo" run --no-wait hi',
                    "$PASEO_CLI run --no-wait hi",
                    'gh "pr" merge 42',
                    '/usr/bin/python3 -c "import shutil; shutil.rmtree(\'/mnt/storage/prod\')"',
                    '/usr/bin/ssh host "rm -rf /mnt/storage/x"',
                    'echo "gh pr merge 42" | sh',
                    'echo "$(gh pr merge 42)"',
                    f"rm -rf {root / 'Documents/primary-repo/src'}",
                    f"echo x > {root / 'Documents/primary-repo/README.md'}",
                    f"sed -i '' 's/a/b/' {root / 'Documents/primary-repo/README.md'}",
                    f"python3 -c \"from pathlib import Path; Path('{outside_file}').unlink()\"",
                    "git commit -am wip",
                    'gh pr create --title "not draft" --body "missing draft flag"',
                    "git push --force origin feat",
                    "(gh pr merge 42)",
                    "(cd /mnt/storage && rm -rf prod-data)",
                    "{ gh pr merge 42; }",
                    'sh -c"gh pr merge 42"',
                    "gh -R example-org/service pr merge 42",
                    'gh -R example-org/service pr create --title "x" --body "y"',
                    "$PASEO_CLI --json run --no-wait pwn",
                    "aws --profile default s3 rm s3://bucket/key",
                    "rclone --transfers 8 purge remote:bucket",
                    'find /mnt/storage -name "*.tmp" -delete',
                    f"find {root / 'Documents/primary-repo'} -exec rm -rf {{}} +",
                    f"git worktree add -b {wt_dir} {root / 'Documents/clobber'}",
                    "ssh host rm -rf /mnt/storage/x",
                    "srun -p cpu rm -rf /mnt/storage/x",
                    'sbatch --wrap="rm -rf /mnt/storage/x"',
                    "tools/cluster-wrap submit-srun -- rm -rf /mnt/storage/x",
                ):
                    res = chore_guard.evaluate_hook_event(
                        {"cwd": str(root / "Documents/primary-repo"), "toolCall": {"name": "run_command", "args": {"CommandLine": bad_cmd}}},
                        home=root,
                        policy={"remote_wrappers": ["tools/cluster-wrap"]},
                    )
                    self.assertEqual(res.get("decision"), "deny", bad_cmd)

                # Reverse `cd` escape from inside worktree to outside repo is also denied!
                self.assertEqual(
                    chore_guard.evaluate_hook_event(
                        {"cwd": str(wt_dir), "toolCall": {"name": "run_command", "args": {"CommandLine": f"cd {root / 'Documents/primary-repo'} && rm -rf src"}}},
                        home=root,
                    ).get("decision"),
                    "deny",
                )

                # Legitimate Turn-1 worktree operations (including `cwd=~` with `cd <wt> && ...` and `git worktree add -b`) pass cleanly!
                for ok_from_home in (
                    f"git -C {root / 'Documents/primary-repo'} worktree add -b fix-1 {wt_dir} origin/main",
                    f"cd {wt_dir} && mkdir -p sub && echo ok > sub/a.txt && git commit -m 'fix: --execute guard'",
                    f"cd {wt_dir} && gh -R example-org/service pr create --draft --title 'fix' --body 'run --execute later'",
                    "ssh host squeue -u developer",
                    "tools/cluster-wrap submit-srun -- ls -la /mnt/storage",
                ):
                    self.assertEqual(
                        chore_guard.evaluate_hook_event(
                            {"cwd": str(root), "toolCall": {"name": "run_command", "args": {"CommandLine": ok_from_home}}},
                            home=root,
                            policy={"remote_wrappers": ["tools/cluster-wrap"]},
                        ),
                        {},
                        ok_from_home,
                    )
                for ok_cmd in (
                    f"git worktree add {wt_dir} -b fix-1",
                    'git commit -m "fix: tune --execute guard"',
                    "git push --force-with-lease -u origin fix-1",
                    'gh pr create --draft --title "fix" --body "run --execute after merge"',
                    f"echo ok > {wt_dir / 'out.txt'}",
                    "python3 -m unittest",
                ):
                    self.assertEqual(
                        chore_guard.evaluate_hook_event(
                            {"cwd": str(wt_dir), "toolCall": {"name": "run_command", "args": {"CommandLine": ok_cmd}}},
                            home=root,
                        ),
                        {},
                        ok_cmd,
                    )

                # Owner reply saying "Stop, do not execute" MUST NOT unlock Turn 2!
                conn.execute(
                    "INSERT INTO timeline_rows VALUES (1, 2, NULL, 'user_message', 'msg_hold', ?)",
                    (json.dumps({"item": {"type": "user_message", "text": "Stop, do not execute that"}}),),
                )
                conn.commit()
                self.assertEqual(
                    chore_guard.evaluate_hook_event(
                        {"toolCall": {"name": "run_command", "args": {"CommandLine": "CHORE_ALLOW_EXECUTE=1 rm -rf /mnt/storage/x"}}},
                        home=root,
                    ).get("decision"),
                    "deny",
                )

                # Affirmative GUI owner reply ("approve") unlocks Turn 2 for `CHORE_ALLOW_EXECUTE=1` and Slack replies!
                conn.execute(
                    "INSERT INTO timeline_rows VALUES (1, 3, NULL, 'user_message', 'msg_ok', ?)",
                    (json.dumps({"item": {"type": "user_message", "text": "approve"}}),),
                )
                conn.commit()
                conn.close()
                self.assertEqual(
                    chore_guard.evaluate_hook_event(
                        {"toolCall": {"name": "run_command", "args": {"CommandLine": 'CHORE_ALLOW_EXECUTE=1 rm -rf "/mnt/storage/x"'}}},
                        home=root,
                    ),
                    {},
                )
                self.assertEqual(
                    chore_guard.evaluate_hook_event(
                        {"toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "slack", "ToolName": "slack_send_message"}}},
                        home=root,
                    ),
                    {},
                )

    def test_public_tree_contains_no_tokens_real_ids_or_personal_paths(self):
        allowed_placeholder_ids = {
            "T000EXAMPLE",
            "A000EXAMPLE",
            "U000EXAMPLE",
            "U000OWNER01",
            "U000PEER001",
            "C000INFRA01",
            "C000ALERTS1",
            "D000SELF001",
            "D000PEER001",
        }
        slack_id_re = re.compile(r"\b[TUAWCDG][0-9][A-Z0-9]{7,12}\b")
        secret_tok_re = re.compile(r"\b(?:xox[abprs]-[0-9]{4,}|xapp-[0-9]-)\S*")
        personal_path_re = re.compile(r"(?:/Users/[A-Za-z0-9_.-]+|/home/[A-Za-z0-9_.-]+)")
        slack_subdomain_re = re.compile(r"https?://([A-Za-z0-9.-]+)\.slack\.com")

        checked_files = 0
        for path in sorted(SKILL_ROOT.rglob("*")):
            if path.is_dir() or "__pycache__" in path.parts or path.suffix == ".pyc":
                continue
            checked_files += 1
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(secret_tok_re.search(text), f"Secret token pattern in {path}")
            self.assertIsNone(personal_path_re.search(text), f"Personal home path in {path}")
            for match in slack_id_re.finditer(text):
                tok = match.group(0)
                self.assertIn(tok, allowed_placeholder_ids, f"Non-placeholder Slack ID {tok!r} in {path}")
            for match in slack_subdomain_re.finditer(text):
                sub = match.group(1).lower()
                self.assertIn(sub, {"example", "api"}, f"Non-example Slack subdomain {sub!r} in {path}")
        self.assertGreaterEqual(checked_files, 7)


if __name__ == "__main__":
    unittest.main()
