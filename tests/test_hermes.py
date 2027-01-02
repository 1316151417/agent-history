"""临时 SQLite 库覆盖 Hermes 展示、轮次、配置与三源聚合，不访问真实用户目录。"""

import json
import sqlite3

if __package__:
    from .test_history import A, B, DAY, ENTRY, BACKEND, uid
    from .test_zpi import DualHistoryFixture, INSTALL
else:
    from test_history import A, B, DAY, ENTRY, BACKEND, uid
    from test_zpi import DualHistoryFixture, INSTALL


HERMES = ENTRY.with_name("hermes-history.py")


class HermesTest(DualHistoryFixture):
    def setUp(self):
        super().setUp()
        self.home_h = self.root / ".hermes"
        self.env.pop("HERMES_HOME", None)
        self.env.pop("HERMES_DATA_DIR_SUFFIX", None)
        self.setting("hermes")
        self.h = self.create_profile(self.home_h)

    def create_profile(self, folder, legacy=False):
        folder.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(folder / "state.db", isolation_level=None)
        self.addCleanup(db.close)
        if legacy:
            db.executescript("""
                CREATE TABLE sessions(id TEXT PRIMARY KEY, source TEXT, started_at REAL);
                CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, timestamp REAL, content TEXT);
            """)
            return db
        db.executescript("""
            CREATE TABLE sessions(id TEXT PRIMARY KEY, source TEXT, started_at REAL, last_activity_at REAL,
                ended_at REAL, end_reason TEXT, title TEXT, cwd TEXT, git_repo_root TEXT, parent_session_id TEXT,
                model_config TEXT, chat_type TEXT, archived INTEGER DEFAULT 0, hidden INTEGER DEFAULT 0);
            CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, timestamp REAL, content TEXT,
                message_uid TEXT, display_order INTEGER, display_kind TEXT, display_identity TEXT, display_metadata TEXT,
                active INTEGER DEFAULT 1, compacted INTEGER DEFAULT 0, _compressed_summary INTEGER DEFAULT 0,
                tool_calls TEXT, tool_call_id TEXT, tool_call_uid TEXT, tool_call_uids TEXT, tool_name TEXT,
                api_content TEXT, finish_reason TEXT, absorbed_message_uids TEXT, reasoning TEXT, reasoning_content TEXT);
            CREATE INDEX by_session ON messages(session_id, id);
        """)
        return db

    def insert(self, db, table, **values):
        query = f"INSERT INTO {table}({','.join(values)}) VALUES ({','.join('?' for k in values)})"
        return db.execute(query, tuple(values.values())).lastrowid

    def chat(self, sid="local-yyyy", db=None, **fields):
        values = dict(id=sid, source="local", started_at=DAY, last_activity_at=DAY+100,
                      cwd=str(self.cwd), title="ordinary", chat_type="dm")
        self.insert(db or self.h, "sessions", **{**values, **fields})

    def msg(self, text, role="user", sid="local-yyyy", db=None, **fields):
        values = dict(session_id=sid, role=role, content=text, timestamp=DAY,
                      finish_reason="stop" if role == "assistant" else None)
        return self.insert(db or self.h, "messages", **{**values, **fields})

    def rows(self, *args, **kwargs):
        return self.invoke(*args, **kwargs)["data"]

    def test_backend_parity_and_install(self):
        self.chat()
        self.msg("sample")
        self.msg("done", "assistant")
        self.invoke(exe=INSTALL, stdin="1,2,3\n")
        self.assertEqual(json.loads(self.config.read_text())["agents"], ["codex", "zpi", "hermes"])
        for cmd in ("dirs", "sessions", "turns", "search-messages", "turn-detail"):
            standalone = self.invoke(cmd, "--help", exe=HERMES).replace(HERMES.name, "H")
            codex = self.invoke(cmd, "--help", exe=BACKEND).replace(BACKEND.name, "H")
            self.assertEqual(standalone.split(), codex.split())
            self.assertNotIn("--text", standalone)
        self.assertIn("--agent", self.invoke("sessions", "--help"))
        sid = self.rows("sessions", "--agent", "hermes")[0]["session_id"]
        tid = self.rows("turns", sid, exe=HERMES)[0]["turn_id"]
        for args in [("dirs",), ("sessions",), ("sessions", "--query", "sample"),
                     ("search-messages", "done"), ("turns", sid), ("turn-detail", tid)]:
            result = self.invoke(*args, "--agent", "hermes", exe=self.installed)
            self.assertEqual(result.pop("agent"), "hermes")
            self.assertEqual(result, self.invoke(*args, exe=HERMES))
        self.invoke("--agents", "hermes", exe=INSTALL)
        self.assertIn("未启用", self.invoke("dirs", "--agent", "zpi", fail=True))
        self.assertEqual(self.invoke("sessions")["agent"], "hermes")

    def test_profile_discovery_id_stability_deleted_profiles_and_aliases(self):
        work = self.home_h / "profiles/work"
        secondary = self.create_profile(work)
        for db in (self.h, secondary):
            self.chat("20261001_120000", db)
            self.msg("shared", sid="20261001_120000", db=db, message_uid="same-id")
        alias = self.home_h / "profiles/alias"
        alias.symlink_to(work, target_is_directory=True)
        (work.parent / ".deleted").mkdir()
        (work.parent / ".deleted/gone").write_text("deleted")
        for folder in (work.parent / "gone", work.parent / ".backup", self.root / ".hermes-backup"):
            db = self.create_profile(folder)
            self.chat(db=db)
            self.msg("excluded", db=db)
        rows = self.rows("sessions")
        self.assertEqual({r["profile"] for r in rows}, {"default", "work"})
        self.assertEqual(len(rows), 2)
        self.assertTrue(all("native_session_id" not in r for r in rows))
        ids = [r["session_id"] for r in rows]
        self.assertEqual(len(set(ids)), 2)
        self.assertEqual([r["native_session_id"] for r in self.rows("sessions", *ids)], ["20261001_120000"]*2)
        hits = self.rows("search-messages", "shared")
        self.assertEqual(len({r["turn_id"] for r in hits}), 2)
        self.env["HERMES_HOME"] = str(work)
        row, = self.rows("sessions")
        self.assertEqual(row["profile"], "work")
        self.assertEqual(self.rows("search-messages", "shared"), [r for r in hits if r["session_id"] == row["session_id"]])
        self.env["HERMES_HOME"] = str(work.parent / "gone")
        self.assertIn("不可用", self.invoke("dirs", fail=True))

    def test_partial_profile_failures_and_missing_home(self):
        self.chat()
        self.msg("exists")
        bad = self.home_h / "profiles/bad"
        bad.mkdir(parents=True)
        (bad / "state.db").write_bytes(b"not a database")
        result = self.invoke("search-messages", "exists")
        self.assertEqual(result["returned"], 1)
        self.assertIn("hermes:bad", result["errors"])
        self.env["HERMES_HOME"] = str(self.root / "absent")
        self.assertIn("state.db", self.invoke("dirs", fail=True))
        self.assertFalse((self.root / "absent").exists())
        self.setting("codex", "hermes")
        partial = self.invoke("dirs")
        self.assertIn("hermes", partial["errors"])
        self.assertNotIn("errors", self.invoke("dirs", "--agent", "codex"))

    def test_role_channels_and_scope(self):
        self.chat("direct", source="weixin", cwd=None, archived=1)
        self.chat("group", source="wecom", chat_type="group", cwd=None)
        self.chat("local", git_repo_root=str(self.cwd), cwd=str(self.other), source="oneshot")
        self.chat("empty")
        self.chat("hidden", hidden=1)
        self.chat("agent", source="subagent", parent_session_id="direct")
        for name in ("direct", "group", "local", "hidden", "agent"):
            self.msg("needle", sid=name)
        rows = self.rows("sessions")
        self.assertEqual([r["source"] for r in rows], ["oneshot"])
        self.assertEqual(self.invoke("sessions", "--cwd", str(self.other))["total"], 0)
        self.assertEqual(self.invoke("sessions", "--include-children", "--all-dirs")["total"], 3)
        self.assertEqual(self.invoke("sessions", "--no-cwd")["total"], 2)
        self.assertEqual(self.invoke("sessions", "--query", "needle", "--no-cwd", "--archived")["total"], 1)
        self.assertEqual(self.invoke("search-messages", "needle", "--no-cwd")["total"], 2)
        self.assertEqual(self.invoke("search-messages", "needle")["total"], 1)
        self.assertEqual(self.invoke("search-messages", "needle", "--all-dirs")["total"], 3)
        for opt in (["--all-dirs"], ["--cwd", "."]):
            self.assertIn("--no-cwd", self.invoke("sessions", *opt, "--no-cwd", fail=True))
        no_dir, = [r for r in self.rows("dirs") if r["cwd"] is None]
        self.assertEqual((no_dir["main_count"], no_dir["active"], no_dir["archived"]), (2, 1, 1))
        self.assertEqual(len(self.rows("dirs", "example")), 1)
        self.assertIn("无工作目录", self.invoke("dirs", "--text"))
        group, = self.rows("search-messages", "needle", "--role", "user", "--no-cwd", "--active")
        for row in [group, self.rows("turns", group["session_id"])[0],
                    self.rows("turn-detail", group["turn_id"])[0]]:
            self.assertEqual((row["source"], row["chat_type"]), ("wecom", "group"))
        self.assertFalse(self.rows("sessions", "--parent", group["session_id"]))
        self.assertFalse(self.rows("sessions", rows[0]["session_id"], "--no-cwd"))
        for args in (["sessions", "--no-cwd"], ["search-messages", "needle", "--no-cwd"],
                     ["turns", group["session_id"]], ["turn-detail", group["turn_id"]]):
            text = self.invoke(*args, "--text")
            self.assertIn("wecom", text)
            self.assertIn("群", text)
            self.assertNotIn("我 ", text)

    def test_uid_compaction_rewind_and_original_timestamp(self):
        self.chat()
        self.msg("first version", message_uid="m1", active=0, compacted=1)
        self.msg("answer", "assistant", message_uid="a1", active=0, compacted=1)
        self.msg("again", message_uid="m2", timestamp=DAY+10)
        self.msg("again", message_uid="m3", timestamp=DAY+11)
        self.msg("removed", message_uid="m4", active=0)
        self.msg("rewound", message_uid="m5", active=0, compacted=1)
        self.msg("rewound", message_uid="m5", active=0)
        first = self.rows("turns", self.rows("sessions")[0]["session_id"])[0]
        self.msg("edited", message_uid="m1", timestamp=DAY+86400)
        self.msg("new answer", "assistant", message_uid="a1", timestamp=DAY+86401)
        hits = self.rows("search-messages", "edited", "--end", "2026-07-13")
        self.assertEqual([r["turn_id"] for r in hits], [first["turn_id"]])
        self.assertEqual(hits[0]["time"], "2026-07-13 12:00:00")
        self.assertFalse(self.rows("search-messages", "edited", "--start", "2026-07-14"))
        self.assertFalse(self.rows("search-messages", "first", "removed", "rewound", "--any"))
        rows = self.rows("turns", "--around", first["turn_id"])
        self.assertEqual([r["question"] for r in rows], ["edited", "again", "again"])
        self.assertEqual(rows[0]["answer"], "new answer")
        self.assertEqual(len(self.rows("search-messages", "again")), 2)
        self.assertEqual(len(self.rows("turn-detail", first["turn_id"])[0]["items"]), 2)

    def test_chain_vs_branch_reset_and_delegate(self):
        self.chat("root", end_reason="compression", archived=1)
        self.chat("next", parent_session_id="root", end_reason="compression", started_at=DAY+1)
        self.chat("tip", parent_session_id="next", title="latest", started_at=DAY+2,
                  model_config=json.dumps({"_branched_from": "another-root"}))
        for sid, kind in (("reset", "_reset_from"), ("fork", "_branched_from"), ("worker", "_delegate_from")):
            self.chat(sid, parent_session_id="root", title=sid, model_config=json.dumps({kind: "root"}))
        for sid in ["root", "next", "reset", "fork", "worker"]:
            self.msg("common", sid=sid, message_uid="repeat")
            self.msg("old", "assistant", sid=sid, message_uid="answer")
        self.msg("continued", sid="tip")
        self.msg("branch term", sid="fork")
        main = self.rows("sessions", "--include-children")
        self.assertCountEqual([r["title"] for r in main], ["latest", "reset", "fork"])
        ids = {r["title"]:r["session_id"] for r in main}
        self.assertEqual(self.rows("sessions", ids["latest"])[0]["native_session_id"], "root")
        self.assertEqual(self.invoke("sessions", "--archived")["total"], 0)
        self.assertEqual(self.invoke("sessions", "--query", "common")["total"], 2)
        self.assertEqual(self.invoke("search-messages", "common")["total"], 2)
        self.assertEqual(self.invoke("search-messages", "common", "--session", ids["fork"])["total"], 1)
        self.assertEqual(self.rows("sessions", "--query", "common", "continued")[0]["session_id"], ids["latest"])
        self.assertEqual(self.rows("sessions", "--query", "common", "term")[0]["session_id"], ids["fork"])
        for sid in [ids["latest"], ids["fork"]]:
            records = self.rows("turns", sid, "--all")
            self.assertEqual(len(records), 2)
            self.assertEqual(self.rows("turn-detail", records[0]["turn_id"])[0]["session_id"], sid)
            self.assertEqual(len(self.rows("turns", "--around", records[0]["turn_id"])), 2)

    def test_composite_summaries_user_attribution_and_notifications(self):
        self.chat(source="wecom")
        self.msg("plain", message_uid="first")
        self.msg("initial answer", "assistant")
        self.msg("background result", display_kind="async_delegation_complete")
        self.msg("independent answer", "assistant")
        self.msg("internal", display_metadata='{"presentation":"notice"}')
        self.msg("", "assistant", finish_reason="incomplete")
        self.msg("[System: Your previous response contained only internal reasoning and never produced a visible answer.]")
        self.msg("recovered", "assistant")
        self.msg("handoff only", _compressed_summary=1, display_kind="hidden")
        self.msg("summary\n--- END OF CONTEXT SUMMARY — respond to the message below, not the summary above ---\nreal ask",
                 _compressed_summary=1, display_kind="hidden")
        self.msg("answer to ask", "assistant")
        self.msg("[PRIOR CONTEXT — for reference only; not a new message]\noriginal tail\n"
                 "[END OF PRIOR CONTEXT — COMPACTION SUMMARY BELOW]\nhandoff", _compressed_summary=1)
        self.msg("original tail", display_metadata='{"compaction_inflight_task_restatement":true}')
        self.msg("private", display_metadata='{"model_only":true}')
        self.msg("hidden response", "assistant", display_kind="hidden")
        self.msg("(empty)", "assistant", finish_reason=None)
        self.msg("end")
        self.msg("unfinished", "assistant", finish_reason="incomplete")
        self.assertFalse(self.rows("search-messages", "background", "internal", "summary", "handoff", "private",
                                   "hidden", "empty", "unfinished", "--any"))
        turns = self.rows("turns", self.rows("sessions")[0]["session_id"], "--all")
        self.assertEqual([t["question"] for t in turns], ["plain", None, None, "real ask", "original tail", "end"])
        self.assertEqual([t["answer"] for t in turns],
                         ["initial answer", "independent answer", "recovered", "answer to ask", None, None])
        self.assertEqual(turns[-1]["status"], "incomplete")
        d = self.rows("turn-detail", turns[1]["turn_id"])[0]
        self.assertEqual([i["type"] for i in d["items"]], ["notification", "agentMessage"])
        self.assertEqual(d["items"][0]["text"], "background result")

    def test_quoted_input_typed_ask_steer_and_structured_content(self):
        self.chat(source="weixin")
        self.msg('[Replying to your previous message: "quote\nonly"]\n\nmy answer')
        self.msg("injected", display_kind="steer",
                 api_content="[OUT-OF-BAND USER MESSAGE — context]\nextra request\n[/OUT-OF-BAND USER MESSAGE]")
        self.msg("done", "assistant")
        self.msg("original\nimage_context", display_metadata=json.dumps(dict(typed_ask="original")))
        self.msg("done again", "assistant")
        self.msg('\x00json:' + json.dumps([dict(type="text", text="multi-input"), dict(type="image", url="image_url")]))
        self.msg("[System: Your previous tool call test]", display_metadata='{"presentation":"user"}')
        for word in ["quote", "injected", "image_context", "image_url"]:
            self.assertFalse(self.rows("sessions", "--query", word, "--role", "user"))
        for word in ["my answer", "extra request", "original", "multi-input", "tool call test"]:
            self.assertEqual(len(self.rows("search-messages", word, "--role", "user")), 1)
        first = self.rows("turns", self.rows("sessions")[0]["session_id"])[0]
        self.assertIn("quote", first["question"])
        self.assertTrue(first["question"].endswith("extra request"))
        self.assertEqual(first["answer"], "done")

    def test_tool_round_trip_preserves_original_not_stub_or_reasoning(self):
        self.chat()
        self.msg("start", reasoning="do-not-return")
        call = dict(id="call-one", function=dict(name="demo", arguments='{"test": 42}'),
                    reasoning="do-not-return")
        self.msg("progress", "assistant", tool_calls=json.dumps([call]), tool_call_uids='["one"]',
                 finish_reason="tool_calls", reasoning_content="do-not-return")
        tool = dict(tool_name="demo", tool_call_id="call-one", tool_call_uid="one", message_uid="result")
        output = "long-tool-output" * 12000
        self.msg(output, "tool", active=0, compacted=1, **tool)
        self.msg("finish", "assistant")
        self.msg("next")
        self.msg("stub", "tool", **tool)
        self.assertFalse(self.rows("search-messages", "progress", "demo", "long-tool", "--any"))
        hit, = self.rows("search-messages", "finish")
        detail, = self.rows("turn-detail", hit["turn_id"])
        self.assertNotIn("do-not-return", str(detail))
        self.assertEqual([r["type"] for r in detail["items"]],
                         ["userMessage", "agentMessage", "tool", "toolResult", "agentMessage"])
        call, result = detail["items"][2:4]
        self.assertEqual((call["call_uid"], result["call_uid"]), ("one", "one"))
        self.assertEqual(result["text"], output)
        self.assertEqual(call["state"]["input"], '{"test": 42}')
        preview = self.invoke("turn-detail", hit["turn_id"], "--text")
        self.assertIn("demo", preview)
        self.assertLess(len(preview), 800)
        self.assertNotIn("long-tool-output", str(self.rows("turns", hit["session_id"])))

    def test_three_sources_filter_ranking_and_roundtrip(self):
        self.session(A)
        self.turn(A, uid(42), "common", at=DAY+1)
        self.zsession(B)
        self.zturn(B, uid(43), "common", at=DAY+2, cache=True)
        self.chat()
        self.msg("common", timestamp=DAY+3)
        self.msg("done", "assistant")
        self.setting("codex", "zpi", "hermes")
        all_names = ["hermes", "zpi", "codex"]
        d, = self.rows("dirs")
        self.assertEqual(d["by_agent"], dict.fromkeys(all_names, 1))
        self.assertEqual(d["main_count"], 3)
        hits = self.rows("search-messages", "common")
        self.assertEqual([r["agent"] for r in hits], all_names)
        for args in [("sessions", "--query", "common"), ("search-messages", "common")]:
            page = self.invoke(*args, "--sort", "time", "--limit", "1", "--offset", "1")
            self.assertEqual((page["total"], page["truncated"], page["data"][0]["agent"]), (3, True, "zpi"))
            result = self.invoke("--agent", "hermes", *args, "--agent", "codex", "--agent", "codex")
            self.assertEqual([r["agent"] for r in result["data"]], ["hermes", "codex"])
        for cmd, attr in [("sessions", "session_id"), ("turns", "session_id"), ("turn-detail", "turn_id")]:
            rows = self.rows(cmd, *(h[attr] for h in hits))
            self.assertEqual([r["agent"] for r in rows], all_names)
        self.assertEqual(self.rows("turns", "--around", hits[0]["turn_id"])[0]["agent"], "hermes")
        self.assertNotIn("source", hits[1])
        self.assertNotIn("profile", hits[2])
        self.assertEqual(self.invoke("sessions", "--query", "common", "--exclude-session",
                                     hits[0]["session_id"])["total"], 2)

    def test_legacy_profile_and_missing_uid(self):
        folder = self.root / "legacy"
        legacy = self.create_profile(folder, legacy=True)
        self.env["HERMES_HOME"] = str(folder)
        self.insert(legacy, "sessions", id="legacy", source="cli", started_at=DAY)
        for i, role in enumerate(("user", "assistant", "user", "assistant")):
            self.insert(legacy, "messages", session_id="legacy", role=role, content=role, timestamp=DAY+i)
        chat, = self.rows("sessions", "--no-cwd")
        rows = self.rows("turns", chat["session_id"])
        self.assertEqual([r["answer"] for r in rows], ["assistant", "assistant"])
        self.assertNotEqual(rows[0]["turn_id"], rows[1]["turn_id"])
        self.assertEqual(self.rows("turns", "--around", rows[0]["turn_id"]), rows)

    def test_two_live_rows_with_same_uid_remain_distinct(self):
        self.chat()
        for word in ["one", "two"]:
            self.msg(word, message_uid="reused")
            self.msg("answer " + word, "assistant")
        turns = self.rows("turns", self.rows("sessions")[0]["session_id"])
        self.assertEqual([r["question"] for r in turns], ["one", "two"])
        self.assertEqual(len(set(r["turn_id"] for r in turns)), 2)
        for row in turns:
            details, = self.rows("turn-detail", row["turn_id"])
            self.assertEqual(details["items"][0]["text"], row["question"])

    def test_cycle_and_invalid_configuration_fail_cleanly(self):
        self.chat("one", parent_session_id="two", end_reason="compression")
        self.chat("two", parent_session_id="one", end_reason="compression")
        self.assertIn("成环", self.invoke("dirs", fail=True))
        self.setting("codex", "hermes")
        self.assertIn("hermes", self.invoke("sessions")["errors"])
        self.assertNotIn("errors", self.invoke("sessions", "--agent", "codex"))
        self.assertIn("agent", self.invoke("sessions", "--agent", "invalid", fail=True))

    def test_latest_visible_activity_across_days_and_removed_only(self):
        self.chat()
        self.msg("at noon")
        self.msg("next day", "assistant", timestamp=DAY+86400)
        self.msg("removed", active=0, timestamp=DAY+172800)
        self.chat("gone")
        self.msg("deleted", sid="gone", active=0)
        active, = self.rows("sessions", "--start", "2026-07-14")
        self.assertEqual(active["updated"], "2026-07-14 12:00:00")
        self.assertEqual(self.rows("dirs")[0]["updated"], active["updated"])
        self.assertEqual(self.invoke("sessions")["total"], 1)
        self.assertFalse(self.rows("search-messages", "next day", "--start", "2026-07-14"))
        self.assertEqual(self.rows("search-messages", "next day")[0]["time"], "2026-07-13 12:00:00")

    def test_hermes_tool_uid_map_repeated_calls_and_later_compaction(self):
        self.chat()
        self.msg("sample")
        call = dict(id="provider-id", call_id="abc|response", function=dict(name="wrapper", arguments="{}"))
        self.msg("", "assistant", tool_calls=json.dumps([call, call]),
                 tool_call_uids=json.dumps({"abc": ["first", "second"]}), finish_reason="tool_calls")
        tool = dict(tool_name="demo", tool_call_id="abc", message_uid="result", tool_call_uid="first")
        self.msg("original output", "tool", active=0, compacted=1, **tool)
        self.msg("other output", "tool", tool_name="demo", tool_call_id="abc", tool_call_uid="second")
        self.msg("done", "assistant")
        self.msg("[demo] compressed output", "tool", timestamp=DAY+100, **tool)
        detail, = self.rows("turn-detail", self.rows("search-messages", "sample")[0]["turn_id"])
        calls = [i for i in detail["items"] if i["type"]=="tool"]
        results = [i for i in detail["items"] if i["type"]=="toolResult"]
        self.assertEqual([i["call_uid"] for i in calls], ["first", "second"])
        self.assertEqual([i["call_id"] for i in calls], ["abc", "abc"])
        self.assertEqual([i["call_uid"] for i in results], ["first", "second"])
        self.assertEqual(results[0]["text"], "[demo] compressed output")
        self.assertEqual(results[0]["original_text"], "original output")
        self.assertEqual(results[0]["time"], "2026-07-13 12:00:00")

    def test_retracted_merge_and_pure_handoff_do_not_change_user_history(self):
        self.chat()
        self.msg("should vanish", active=0, compacted=1, message_uid="original")
        self.msg("merged turn", active=0, message_uid="later", absorbed_message_uids='["original"]')
        self.msg("keep me", active=0, compacted=1, message_uid="kept")
        self.msg("handoff", message_uid="kept", _compressed_summary=1, display_kind="hidden")
        self.msg("finished", "assistant")
        sid = self.rows("sessions")[0]["session_id"]
        visible, = self.rows("turns", sid)
        self.assertEqual((visible["question"], visible["answer"]), ("keep me", "finished"))
        self.assertFalse(self.rows("search-messages", "vanish", "handoff", "merged", "--any"))
        detail, = self.rows("turn-detail", visible["turn_id"])
        self.assertEqual([i["text"] for i in detail["items"]], ["keep me", "finished"])

    def test_batch_details_keep_requested_order_and_multiple_sessions(self):
        for sid in ("left", "right"):
            self.chat(sid)
            for n in range(4):
                self.msg("question", sid=sid)
                self.msg(f"{sid}-{n}", "assistant", sid=sid)
        turns = self.rows("turns", *(r["session_id"] for r in self.rows("sessions")))
        wanted = [turns[i] for i in (0, 7, 2, 4)]
        details = self.rows("turn-detail", *(r["turn_id"] for r in wanted), wanted[0]["turn_id"])
        self.assertEqual([d["turn_id"] for d in details], [r["turn_id"] for r in wanted])
        self.assertEqual([d["items"][-1]["text"] for d in details], [r["answer"] for r in wanted])
