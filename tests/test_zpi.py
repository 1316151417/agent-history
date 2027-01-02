"""ZPI 历史、双源聚合和安装测试。所有数据均在临时 HOME 下生成。"""

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest

if __package__:
    from .test_history import A, B, C, D, DAY, ENTRY, BACKEND, HistoryFixture, uid
else:
    from test_history import A, B, C, D, DAY, ENTRY, BACKEND, HistoryFixture, uid


ZPI = ENTRY.with_name("zpi-history.py")
INSTALL = ENTRY.parents[1] / "install.py"


class DualHistoryFixture(HistoryFixture):
    def setUp(self):
        super().setUp()
        self.home_z = self.root / ".zpi"
        self.env.update(ZPI_HOME=str(self.home_z), ZPI_DATA_DIR=str(self.home_z))
        self.config = self.root / ".agent-history/config.json"
        self.dest = self.root / ".agents/skills/agent-history"
        self.installed = self.dest / "scripts" / ENTRY.name

        def database(filename):
            p = self.home_z / filename
            p.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(p, isolation_level=None)
            self.addCleanup(db.close)
            return db

        self.z = database("cli/db/db.sqlite")
        self.z.executescript("""
            CREATE TABLE session (id TEXT PRIMARY KEY, title TEXT, parent_id TEXT, directory TEXT,
                task_type TEXT, time_created INTEGER, time_updated INTEGER, time_archived INTEGER, time_deleted INTEGER);
            CREATE TABLE session_entry(id TEXT PRIMARY KEY, session_id TEXT, type TEXT, data TEXT);
            CREATE TABLE message(id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER,
                                 time_updated INTEGER, sequence INTEGER, data TEXT);
            CREATE TABLE part(id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, sequence INTEGER,
                              time_created INTEGER, data TEXT);
        """)
        self.index = database("v2/tasks-index.sqlite")
        self.index.execute("""CREATE TABLE tasks(task_id TEXT, title TEXT, workspace_path TEXT,
            root_path TEXT, worktree_root TEXT, archived INTEGER, deleted INTEGER, cli_deleted INTEGER,
            created_at INTEGER, updated_at INTEGER, host_id TEXT)""")
        self.cache = database("storage/sample/history.sqlite")
        self.cache.executescript("""
            CREATE TABLE transcript_state(path TEXT, seq INTEGER, parent_id TEXT);
            CREATE TABLE transcript_runs(path TEXT, run_id TEXT, start INTEGER, end INTEGER);
            CREATE TABLE transcript_entries(path TEXT, seq INTEGER, entry_id TEXT, role TEXT, offset INTEGER);
            CREATE TABLE transcript_search(path TEXT, seq INTEGER, run_id TEXT, text TEXT);
        """)
        (self.home_z / "active-generation.json").write_text('{"generationId":"sample"}')
        self.counter = 10000

    def zsession(self, sid, title="ZPI title", directory=None, kind="interactive", parent=None, archived=False,
                 updated=DAY, deleted=False, worktree=None):
        path = str(directory or self.cwd)
        tree = str(worktree) if worktree else None
        self.z.execute("INSERT INTO session VALUES(?,?,?,?,?,?,?,?,?)", (
            sid, title, parent, tree or path, kind, DAY*1000, updated*1000, None, None))
        if kind in ("interactive", "fork"):
            self.index.execute("INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?,?)", (
                sid, title, path, tree or path, tree, archived, deleted, deleted, DAY*1000, updated*1000, "local"))

    def zturn(self, sid, tid, question="rain", answer="sun", n=1, at=DAY, guide=None,
              status="completed", cache=False, notification=False):
        path = "sqlite:" + (self.home_z/"cli/db/db.sqlite").as_uri() + "#" + sid
        seq = n * 10

        def event(kind, obj, role=None, searchable=None):
            nonlocal seq
            seq += 1
            self.counter += 1
            eid = uid(self.counter)
            key = json.dumps([sid, eid], separators=(",", ":"))
            data = dict(obj, id=eid, seq=seq)
            self.z.execute("INSERT INTO session_entry VALUES(?,?,?,?)",
                           (key, sid, "zpi/transcript/"+kind, json.dumps(data)))
            if cache:
                self.cache.execute("INSERT INTO transcript_entries VALUES (?,?,?,?,?)",
                                   (path, seq, eid, role, seq*100))
                if searchable:
                    self.cache.execute("INSERT INTO transcript_search VALUES (?,?,?,?)", (path, seq, tid, searchable))
            return eid

        def msg(role, data, parts, searchable=None):
            mid = "msg_" + uid(self.counter+1)
            event("message", dict(role=role, messageId=mid), role, searchable)
            ms = at*1000+seq*100
            self.z.execute("INSERT INTO message VALUES(?,?,?,?,?,?)",
                           (mid, sid, ms, ms, seq, json.dumps(dict(data, role=role))))
            for i, part in enumerate(parts):
                self.z.execute("INSERT INTO part VALUES(?,?,?,?,?,?)", (mid+str(i), mid, sid, i, ms, json.dumps(part)))

        data = dict(phase="start", runId=tid, text=question, startedAt=at*1000, fileReferences=["file-context"],
                    attachments=[{"name": "not-a-keyword.png"}])
        if notification:
            data["subagentNotification"] = {"agentId":"child"}
        event("custom", dict(customType="zpi.run", data=data), searchable=question)
        start = seq*100
        msg("user", {}, [{"type":"text", "text":"injected boilerplate"}])
        msg("assistant", {"finish":"toolUse"}, [
            {"type":"text", "text":"progress-only", "zpi":{"phase":"commentary"}},
            {"type":"reasoning", "text":"private-marker"},
            {"type":"tool", "tool":"shell", "state":{"input":{"cmd":"whoami"}, "output":"tool-only-output"}},
        ], "progress-only")
        if guide:
            msg("user", {"zpi":{"userGuide":{"text":guide}}}, [], guide)
        msg("assistant", {"finish":"stop" if status=="completed" else status}, [
            {"type":"text", "text":"comment-only", "zpi":{"phase":"commentary"}},
            {"type":"text", "text":answer, "zpi":{"phase":"final_answer"}},
        ], "comment-only\n"+answer)
        tail = event("custom", dict(customType="zpi.run", data={
            "phase":"end","runId":tid,"status":status,"endedAt":at*1000+2750}))
        if cache:
            self.cache.execute("DELETE FROM transcript_state WHERE path=?", (path,))
            self.cache.execute("INSERT INTO transcript_state VALUES (?,?,?)", (path, seq, tail))
            self.cache.execute("INSERT INTO transcript_runs VALUES (?,?,?,?)", (path, tid, start, seq*100))

    def setting(self, *names):
        self.config.parent.mkdir(exist_ok=True)
        self.config.write_text(json.dumps(dict(agents=list(names))))

    def invoke(self, *args, exe=ENTRY, stdin="", fail=False):
        p = subprocess.run([sys.executable, "-B", str(exe), *args], cwd=self.cwd,
                           input=stdin, env=self.env, capture_output=True, text=True, timeout=15)
        if fail:
            self.assertNotEqual(p.returncode, 0, p.stdout)
            self.assertNotIn("Traceback", p.stderr)
            return p.stderr
        self.assertEqual(p.returncode, 0, p.stderr)
        if exe == INSTALL or "--text" in args or "--help" in args:
            return p.stdout
        result = json.loads(p.stdout)
        self.assertEqual(result["returned"], len(result["data"]))
        return result


class DualHistoryTest(DualHistoryFixture):
    def test_equal_command_set_and_options(self):
        for cmd in ["dirs", "sessions", "search-messages", "turns", "turn-detail"]:
            one = self.invoke(cmd, "--help", exe=BACKEND).replace(BACKEND.name, "H")
            two = self.invoke(cmd, "--help", exe=ZPI).replace(ZPI.name, "H")
            # argparse 按入口名称长度调整 usage 的换行和缩进。
            self.assertEqual(one.split(), two.split())
            self.assertNotIn("--text", two)
        self.assertIn("--text", self.invoke("dirs", "--text", exe=ZPI, fail=True))

    def test_original_message_visibility_and_detail(self):
        self.zsession(A)
        self.zturn(A, uid(101), "prefill", "final", guide="追加要求")
        self.zturn(A, uid(102), "单层", "incomplete", n=2, status="aborted")
        for term in ["progress-only", "comment-only", "private-marker", "tool-only-output",
                     "boilerplate", "file-context", "not-a-keyword", "incomplete"]:
            self.assertEqual(self.invoke("search-messages", term, exe=ZPI)["total"], 0)
        guide, = self.invoke("search-messages", "追加要求", "--role", "user", exe=ZPI)["data"]
        self.assertEqual(guide["turn_id"], uid(101)[:8])
        self.assertEqual(self.invoke("sessions", "--query", "PREFILL", "单层", exe=ZPI)["total"], 1)
        self.assertFalse(self.invoke("search-messages", "prefill", "单层", exe=ZPI)["data"])
        turns = self.invoke("turns", "--around", guide["turn_id"], exe=ZPI)["data"]
        self.assertEqual(turns[0]["answer"], "final")
        self.assertEqual(turns[1]["status"], "interrupted")
        self.assertIsNone(turns[1]["answer"])
        self.assertIn("file-context", turns[0]["question"])
        self.assertIn("追加要求", turns[0]["question"])
        detail, = self.invoke("turn-detail", uid(101), exe=ZPI)["data"]
        self.assertEqual(detail["duration_ms"], 2750)
        self.assertEqual([t["type"] for t in detail["items"]],
                         ["userMessage", "agentMessage", "tool", "userMessage", "agentMessage", "agentMessage"])
        self.assertNotIn("private-marker", str(detail))
        self.assertIn("tool-only-output", str(detail))
        self.assertIn("whoami", str(detail))

    def test_indexed_and_stale_history(self):
        self.zsession(A)
        self.zturn(A, uid(101), "needle one", "answer", cache=True)
        self.zturn(A, uid(102), "needle two", "answer two", n=2, cache=True)
        cmd = ("search-messages", "needle", "--role", "user")
        result = self.invoke(*cmd, exe=ZPI)
        self.assertEqual(result["total"], 2)
        self.assertFalse(self.invoke("search-messages", "progress-only", exe=ZPI)["data"])
        self.assertEqual(self.invoke("turns", A, exe=ZPI)["total"], 2)
        self.zturn(A, uid(103), "needle latest", n=3, at=DAY+1)
        self.assertEqual(self.invoke(*cmd, exe=ZPI)["total"], 3)
        self.assertEqual(self.invoke("turn-detail", uid(103), exe=ZPI)["total"], 1)
        self.cache.execute("DELETE FROM transcript_state")
        self.assertEqual(self.invoke(*cmd, exe=ZPI)["total"], 3)

    def test_selection_quote_removed_only_in_search_and_file_comment_retained(self):
        self.zsession(A)
        self.zsession(B, kind="selection_side_chat", parent=A)
        note = json.dumps(dict(start=1, end=3, comment='保留"引号"\n换行'), ensure_ascii=False)
        selections = [dict(text="quoted-only"), dict(text="quoted-code", path="/source", id="x",
                                                     sourceKey="file-comment:" + note)]
        block = "# userselect:\n```userselect\n" + json.dumps(selections, ensure_ascii=False) + "\n```"
        self.zturn(A, uid(200), "原始提问\n\n" + block, "quoted-only", cache=False)
        self.zturn(B, uid(201), "原始提问\n\n" + block, guide=block.replace("\n", "\r\n"), cache=True)
        for command in (["search-messages"], ["sessions", "--query"]):
            hits = self.invoke(*command, "quoted-only", "quoted-code", "source", "--any",
                               "--role", "user", exe=ZPI)
            self.assertEqual(hits["total"], 0)
            self.assertEqual(self.invoke(*command, "quoted-only", exe=ZPI)["total"], 1)
        rows = self.invoke("search-messages", '保留"引号"\n换行', "--role", "user", exe=ZPI)["data"]
        self.assertCountEqual([r["session_id"] for r in rows], [A[:8], B[:8], B[:8]])
        self.assertTrue(all("quoted" not in r["snippet"] and "source" not in r["snippet"] for r in rows))
        grouped, = self.invoke("sessions", "--query", '保留"引号"', "提问", exe=ZPI)["data"]
        self.assertEqual(grouped["matched_side_count"], 1)
        self.assertIn(block, self.invoke("turns", B, exe=ZPI)["data"][0]["question"])
        self.assertIn(block, self.invoke("turn-detail", uid(201), exe=ZPI)["data"][0]["items"][0]["text"])

    def test_userselect_malformed_or_ordinary_text_is_preserved(self):
        self.zsession(A)
        marker = "# userselect:\n```userselect\n"
        block = marker + '[{"text":"manual"}]\n```'
        for i, q in enumerate([block, "正文" + block, block + "\n正文", marker + "manual\n```",
                               marker + '[{"text":"manual","extra":1}]\n```'], 1):
            self.zturn(A, uid(300+i), q, n=i, cache=True)
        hits = self.invoke("search-messages", "manual", "--role", "user", exe=ZPI)["data"]
        self.assertCountEqual([r["turn_id"] for r in hits], [uid(i)[:8] for i in range(302,306)])

    def test_fork_dedup_across_cached_and_original_runs_and_source_boundaries(self):
        self.setting("codex", "zpi")
        self.session(B)
        self.turn(B, uid(400), "needle", "reply")
        self.zsession(B)
        self.zsession(A, kind="fork", parent=B, updated=DAY+1)
        self.zsession(C, kind="fork", parent=B)
        self.zsession(D, kind="fork", parent=B)
        for sid in (A, B, C, D):
            self.zturn(sid, uid(400), "needle" if sid != D else "different",
                       "reply" if sid != C else "other", cache=sid in (A, C))
        self.zturn(A, uid(401), "fork-only", n=2, cache=True)
        for role, word, other in [("user", "needle", C), ("assistant", "reply", D)]:
            for command in (["search-messages"], ["sessions", "--query"]):
                hits = self.invoke(*command, word, "--role", role)["data"]
                self.assertCountEqual([r["session_id"] for r in hits],
                                      ["codex:" + B[:8], "zpi:" + B[:8], other[:8]])
        scoped, = self.invoke("search-messages", "needle", "--session", A)["data"]
        self.assertEqual(scoped["session_id"], A[:8])
        self.assertEqual(self.invoke("turn-detail", scoped["turn_id"])["data"][0]["session_id"], A[:8])
        fork, = self.invoke("sessions", "--query", "needle", "fork-only")["data"]
        self.assertEqual(fork["matched_session_id"], A[:8])
        self.assertEqual(fork["matches"][0]["turn_id"], scoped["turn_id"])

    def test_side_chat_fork_deleted_and_archive(self):
        tree = self.home_z / "worktree/0000/example"
        self.zsession(A, archived=True, worktree=tree)
        self.zsession(B, directory=tree, kind="selection_side_chat", parent=A)
        self.zsession(C, kind="subagent_child", parent=A)
        self.zsession(D, deleted=True)
        self.zsession(uid(5), kind="fork", parent=A)
        self.zturn(A, uid(105), "original")
        self.zturn(B, uid(105), "original")
        self.zturn(B, uid(106), "side", n=2)
        self.zturn(C, uid(107), "child")
        self.zturn(D, uid(108), "deleted")
        self.zturn(uid(5), uid(105), "copied")
        self.z.execute("INSERT INTO session_entry VALUES (?,?,?,?)",
                       (B+":side-chat-boundary", B, "desktop/side_chat_boundary", '{"endSeq":19}'))
        self.assertEqual(self.invoke("sessions", "--archived", exe=ZPI)["total"], 1)
        self.assertEqual(self.invoke("sessions", "--cwd", str(tree), exe=ZPI)["total"], 2)
        self.assertEqual(self.invoke("search-messages", "original", exe=ZPI)["total"], 1)
        self.assertFalse(self.invoke("search-messages", "child", "deleted", "--any", exe=ZPI)["data"])
        self.assertEqual(self.invoke("turns", B, exe=ZPI)["total"], 1)
        side, = self.invoke("sessions", "--parent", A[:8], "--archived", exe=ZPI)["data"]
        self.assertEqual((side["session_id"],side["type"],side["parent_session_id"]), (B[:8],"side",A[:8]))
        fork, = self.invoke("sessions", uid(5), exe=ZPI)["data"]
        self.assertEqual((fork["type"], fork["side_count"]), ("main", 0))
        self.assertNotIn("parent_session_id", fork)
        hits = self.invoke("search-messages", "original", "side", "child", "copied", "--any",
                           "--session", A, "--include-children", exe=ZPI)["data"]
        self.assertCountEqual([r["session_id"] for r in hits], [A[:8], B[:8]])
        hits = self.invoke("search-messages", "copied", exe=ZPI)["data"]
        self.assertIn(":", hits[0]["turn_id"])
        self.assertEqual(self.invoke("turn-detail", hits[0]["turn_id"], exe=ZPI)["data"][0]["session_id"], uid(5)[:8])
        self.assertEqual(self.invoke("turns", C, exe=ZPI)["data"][0]["answer"], "sun")
        self.assertIn("找不到", self.invoke("turns", D, exe=ZPI, fail=True))

    def test_mixed_parent_scope_disambiguates_sources_and_forks(self):
        self.setting("codex", "zpi")
        self.session(A, cwd=self.other)
        self.session(B, parent=A, cwd=self.other)
        self.turn(A, uid(111), "shared root")
        self.turn(B, uid(112), "shared side")
        self.zsession(A, directory=self.other)
        self.zsession(B, kind="selection_side_chat", parent=A)
        self.zsession(C, kind="fork", parent=A)
        self.zsession(D, kind="selection_side_chat", parent=C, updated=DAY+2)
        for i, sid in enumerate([A,B,C,D]):
            self.zturn(sid, uid(230+i), "shared", at=DAY+i, cache=True)
        self.assertIn("跨来源", self.invoke("sessions", "--parent", A, fail=True))
        grouped = self.invoke("sessions", "--all-dirs", "--query", "shared")["data"]
        self.assertEqual(len(grouped), 3)
        self.assertTrue(all(row["side_count"] == row["matched_side_count"] == 1 for row in grouped))
        for row in grouped:
            detail, = self.invoke("turn-detail", row["matches"][0]["turn_id"])["data"]
            self.assertEqual(detail["session_id"], row["matched_session_id"])
            self.assertEqual(detail["agent"], row["agent"])
        dirs = self.invoke("dirs")["data"]
        self.assertTrue(all(sum(d["by_agent"].values()) == d["main_count"] == d["side_count"] for d in dirs))
        for agent in ("codex", "zpi"):
            parent = f"{agent}:{A[:8]}"
            child = f"{agent}:{B[:8]}"
            row, = self.invoke("sessions", "--parent", parent, "--query", "shared")["data"]
            self.assertEqual((row["agent"], row["session_id"], row["parent_session_id"]), (agent, child, parent))
            root, = self.invoke("sessions", row["parent_session_id"])["data"]
            self.assertEqual((root["type"], root["agent"]), ("main",agent))
            hits = self.invoke("search-messages", "shared", "--session", parent, "--include-children")["data"]
            self.assertCountEqual([r["session_id"] for r in hits], [parent,child])
            text = self.invoke("sessions", "--parent", parent, "--text")
            self.assertIn("辅助", text)
            self.assertIn(parent, text)
        parents = [f"codex:{A[:8]}", f"zpi:{A[:8]}", C[:8]]
        rows = self.invoke("sessions", *[v for p in parents for v in ("--parent", p)])["data"]
        self.assertCountEqual([r["parent_session_id"] for r in rows], parents)
        self.assertEqual(rows[0]["session_id"], D[:8])
        args = ["search-messages", "shared", "--sort", "time", "--include-children",
                *[v for p in parents for v in ("--session", p)]]
        hits = self.invoke(*args)["data"]
        self.assertEqual(len(hits), 6)
        self.assertEqual(hits[0]["session_id"], D[:8])
        page = self.invoke(*args, "--limit", "2", "--offset", "1")
        self.assertEqual((page["total"],page["truncated"],page["data"]), (6,True,hits[1:3]))

    def test_default_install_selection_reinstall_and_cancel(self):
        self.session()
        self.zsession(B)
        self.assertEqual(self.invoke("sessions")["agent"], "codex")
        self.assertFalse(self.config.exists())
        self.invoke(exe=INSTALL, stdin="q\n")
        self.assertFalse(self.dest.exists())
        self.assertFalse(self.config.exists())
        result = self.invoke(exe=INSTALL, stdin="\n")
        self.assertIn("[x] Codex", result)
        self.assertIn("[ ] ZPI", result)
        self.assertEqual(json.loads(self.config.read_text()), {"agents":["codex"]})
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.dest.is_symlink())
        self.assertEqual(self.dest.resolve(), INSTALL.parent)
        self.assertEqual(self.invoke("sessions", exe=self.installed)["agent"], "codex")
        self.invoke(exe=INSTALL, stdin="wrong\n1,2\n")
        self.assertEqual(self.invoke("sessions", exe=self.installed)["total"], 2)
        self.invoke(exe=INSTALL, stdin="\n")
        self.assertEqual(json.loads(self.config.read_text())["agents"], ["codex", "zpi"])
        self.invoke("--agents", "zpi", exe=INSTALL)
        result = self.invoke("sessions", exe=self.installed)
        self.assertEqual(result["agent"], "zpi")
        self.assertEqual(result["total"], 1)
        self.assertNotIn("agent", result["data"][0])
        self.invoke("--agents", "codex", "zpi", "zpi", exe=INSTALL)
        self.assertEqual(json.loads(self.config.read_text())["agents"], ["codex","zpi"])

    def test_existing_install_is_preserved(self):
        self.dest.mkdir(parents=True)
        (self.dest/"custom").write_text("intact")
        self.setting("codex")
        error = self.invoke("--agents", "zpi", exe=INSTALL, fail=True)
        self.assertIn("已保留", error)
        self.assertEqual((self.dest/"custom").read_text(), "intact")
        self.assertEqual(json.loads(self.config.read_text())["agents"], ["codex"])

    def test_config_and_unavailable_source(self):
        self.session()
        self.setting("unknown")
        self.assertIn("agents", self.invoke("dirs", fail=True))
        self.setting()
        self.assertIn("agents", self.invoke("dirs", fail=True))
        self.config.write_text("broken")
        self.assertIn("JSON", self.invoke("dirs", fail=True))
        self.setting("codex", "zpi")
        self.env["ZPI_HOME"] = str(self.root/"missing")
        result = self.invoke("sessions")
        self.assertIn("zpi", result["errors"])
        self.assertEqual(result["data"][0]["agent"], "codex")
        self.assertFalse((self.root/"missing").exists())
        self.setting("zpi")
        self.assertIn("db.sqlite", self.invoke("dirs", fail=True))
        self.assertTrue(self.invoke("sessions", exe=BACKEND)["data"])  # 独立脚本不受配置影响
        self.setting("codex")
        self.assertNotIn("errors", self.invoke("sessions"))

    def test_global_ranking_pagination_and_mentions(self):
        self.setting("codex", "zpi")
        for i in range(24):
            sid = uid(100+i)
            ts = DAY+i
            if i%2:
                self.zsession(sid, title=f"other {i}", updated=ts)
                self.zturn(sid, uid(1000+i), "alpha beta" if i==1 else "alpha bar beta", n=1, at=ts)
            else:
                self.session(sid, updated=ts)
                self.turn(sid, uid(1000+i), "alpha foo beta", at=ts)
        for args in [("sessions",), ("sessions","--query","alpha","beta","--sort","time"),
                     ("search-messages","alpha","beta","--sort","time")]:
            first = self.invoke(*args)
            second = self.invoke(*args, "--offset", "10", "--limit", "20")
            self.assertEqual((first["total"], first["returned"], first["truncated"]), (24,10,True))
            self.assertEqual((second["total"], second["returned"], second["truncated"]), (24,14,False))
            merged = first["data"] + second["data"]
            self.assertEqual([r["session_id"] for r in merged], [uid(i)[:8] for i in range(123,99,-1)])
            self.assertEqual([r["agent"] for r in merged], ["zpi","codex"]*12)
        for args in [("sessions","--query","alpha","beta"), ("search-messages","alpha","beta")]:
            result = self.invoke(*args, "--limit", "1")
            self.assertEqual(result["total"], 24)
            self.assertEqual(result["data"][0]["session_id"], uid(101)[:8])
            self.assertEqual(self.invoke(*args, "--exclude-session", uid(101))["total"], 23)
        row, = self.invoke("dirs")["data"]
        self.assertEqual(row["by_agent"], dict(codex=12, zpi=12))
        self.assertEqual((row["main_count"], row["side_count"]), (24, 0))
        self.assertEqual(row["updated"], "2026-07-13 12:00:23")

    def test_mixed_ids_order_and_conflicts(self):
        self.setting("codex", "zpi")
        other, tid, twin = uid(1, 1), uid(10), uid(10, 1)
        self.session(A)
        self.turn(A, tid, "codex-only")
        self.zsession(other, directory=self.other)
        self.zturn(other, twin, "zpi-only")
        self.assertEqual(self.invoke("sessions")["total"], 1)
        self.assertIn("不唯一", self.invoke("turn-detail", tid[:8], fail=True))
        rows = self.invoke("sessions", other, A, other)["data"]
        self.assertEqual([r["session_id"] for r in rows], [other[:13], A[:13]])
        for args in [("turns", other, A, other[:13]), ("turn-detail", twin, tid, twin[:13])]:
            hits = self.invoke(*args)["data"]
            self.assertEqual([t["turn_id"] for t in hits], [twin[:13], tid[:13]])
            self.assertEqual([t["agent"] for t in hits], ["zpi","codex"])
        self.assertEqual(self.invoke("search-messages","only","--session",other,"--session",A)["total"],2)
        self.assertEqual(self.invoke("turns","--around",twin)["data"][0]["agent"], "zpi")
        self.zsession(A)
        self.zturn(A, tid, "identical-ids")
        self.assertIn("跨来源", self.invoke("sessions", A, fail=True))
        self.assertIn("跨来源", self.invoke("turn-detail", tid, fail=True))
        for agent in ("zpi", "codex"):
            hit, = self.invoke("sessions", f"{agent}:{A}")["data"]
            self.assertTrue(hit["session_id"].startswith(agent+":"))
            row, = self.invoke("turns", hit["session_id"])["data"]
            check, = self.invoke("turn-detail", row["turn_id"])["data"]
            self.assertEqual(check["agent"], agent)
            self.assertEqual(row["session_id"], check["session_id"])

    def test_single_and_mixed_text_labels(self):
        self.session()
        self.turn(A, uid(100), "question")
        self.zsession(B)
        self.zturn(B, uid(101), "question")
        self.setting("zpi")
        self.assertIn("ZPI", self.invoke("turns", B, "--text"))
        self.assertNotIn("Codex", self.invoke("turn-detail", uid(101), "--text"))
        self.setting("codex", "zpi")
        for args in [("dirs",), ("sessions",), ("search-messages", "question"), ("turns", A, B),
                     ("turn-detail", uid(100), uid(101))]:
            text = self.invoke(*args, "--text")
            self.assertIn("Codex", text)
            self.assertIn("ZPI", text)

    def test_sdk_messages_and_notification(self):
        self.zsession(A)
        self.zturn(A, uid(100), "hidden-trigger", "independent", notification=True)
        self.zsession(B)
        for i, (role,sem,text) in enumerate([
            ("user", "system_reminder", "hidden-boilerplate"),
            ("user", "user_prompt", "sdk question"), ("assistant","assistant_response","sdk final")
        ]):
            mid = "msg_" + uid(i+200)
            item = {"role":role, "semantics":{"kind":sem}, "finish":"stop"}
            self.z.execute("INSERT INTO message VALUES(?,?,?,?,?,?)",
                           (mid, B, DAY*1000, DAY*1000, i, json.dumps(item)))
            self.z.execute("INSERT INTO part VALUES(?,?,?,?,?,?)", (
                mid+"p",mid,B,i,DAY*1000,json.dumps(dict(type="text",text=text))))
        self.assertEqual(self.invoke("search-messages","hidden",exe=ZPI)["total"],0)
        a,b = self.invoke("turns", A, B, exe=ZPI)["data"]
        self.assertIsNone(a["question"])
        self.assertEqual(a["answer"],"independent")
        self.assertEqual(b["question"],"sdk question")
        self.assertEqual(b["answer"],"sdk final")
        self.assertEqual(self.invoke("turn-detail",b["turn_id"],exe=ZPI)["data"][0]["session_id"], B[:8])


if __name__ == "__main__":
    unittest.main()
