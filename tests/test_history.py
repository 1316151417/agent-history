"""在隔离的临时 Codex 目录验证 CLI，不读取个人会话。"""

from datetime import datetime
import json
import os
from pathlib import Path
from runpy import run_path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
ENTRY = SCRIPTS / "agent-history.py"
BACKEND = SCRIPTS / "codex-history.py"
codex = run_path(str(BACKEND))


def uid(number, suffix=0):
    return f"{number:08x}-{suffix:04x}-7000-8111-123456789abc"


def instant(value):
    return int(datetime.fromisoformat(value).timestamp())


DAY = instant("2026-07-13 12:00:00")
A, B, C, D = uid(1), uid(2), uid(3), uid(4)


def user(text):
    return dict(type="userMessage", content=[dict(type="text", text=text)])


def reply(text, phase="final_answer"):
    return dict(type="agentMessage", phase=phase, text=text)


class HistoryFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cwd = self.root / "仓库" / "example"
        self.cwd.mkdir(parents=True)
        self.other = self.root / "elsewhere"
        self.other.mkdir()
        self.home = self.root / "codex home"
        self.dbdir = self.root / "库 ?#%"
        self.dbdir.mkdir()
        self.env = {**os.environ, "HOME": str(self.root), "CODEX_HOME": str(self.home), "CODEX_SQLITE_HOME": str(self.dbdir),
                    "COLUMNS": "120", "PYTHONDONTWRITEBYTECODE": "1"}
        self.state = sqlite3.connect(self.dbdir / "state_5.sqlite", isolation_level=None)
        self.history = sqlite3.connect(self.dbdir / "thread_history_1.sqlite", isolation_level=None)
        self.addCleanup(self.state.close)
        self.addCleanup(self.history.close)
        self.state.execute("""CREATE TABLE threads(
            id TEXT PRIMARY KEY, name TEXT, title TEXT, cwd TEXT, created_at INTEGER, updated_at INTEGER,
            source TEXT, archived INTEGER, rollout_path TEXT, git_origin_url TEXT,
            attached_thread_parent_id TEXT)""")
        self.history.executescript("""
            CREATE TABLE thread_turns(
              thread_id TEXT, turn_id TEXT, status TEXT, rollout_ordinal INTEGER, started_at INTEGER,
              duration_ms INTEGER, first_user_item_id TEXT, final_agent_item_id TEXT,
              PRIMARY KEY(thread_id,turn_id));
            CREATE TABLE thread_items(
              thread_id TEXT, turn_id TEXT, item_id TEXT, item_type TEXT, rollout_ordinal INTEGER,
              created_at_ms INTEGER, item_json TEXT, PRIMARY KEY(thread_id,turn_id,item_id));
        """)

    def session(self, sid=A, title="ordinary", cwd=None, updated=DAY, archived=False,
                source="vscode", origin="origin", rid=None, parent=None):
        folder = self.home / ("archived_sessions" if archived else "sessions/2026/07/13")
        folder.mkdir(parents=True, exist_ok=True)
        name = sid + ("_" + rid if rid else "")
        path = folder / f"rollout-2026-07-13T12-00-00-{name}.jsonl"
        self.state.execute("INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                           (sid, "", title, str(cwd or self.cwd), DAY, updated, source, archived,
                            str(path), origin, parent))
        return path

    def turn(self, sid, tid, question, answer="done", at=DAY, n=1, extra=(), status="completed"):
        items = [] if question is None else [user(question) if isinstance(question, str) else question]
        items.extend(extra)
        if answer is not None:
            items.append(reply(answer))
        self.history.execute("INSERT INTO thread_turns VALUES (?,?,?,?,?,?,?,?)",
                             (sid, tid, status, 10*n, at, 120, "item-1" if question else None,
                              f"item-{len(items)}" if answer is not None else None))
        for i, item in enumerate(items, 1):
            mid = f"item-{i}"
            self.history.execute("INSERT INTO thread_items VALUES (?,?,?,?,?,?,?)", (
                sid, tid, mid, item["type"], 10*n+i, (at+i-1)*1000,
                json.dumps(dict(item, id=mid), ensure_ascii=False)))

    def call(self, *args, cwd=None, backend=False, error=None):
        p = subprocess.run([sys.executable, str(BACKEND if backend else ENTRY), *args],
                           env=self.env, cwd=cwd or self.cwd, capture_output=True, text=True, timeout=10)
        if error:
            self.assertNotEqual(p.returncode, 0, p)
            self.assertIn(error, p.stderr)
            self.assertNotIn("Traceback", p.stderr)
            self.assertEqual(p.stdout, "")
            return
        self.assertEqual(p.returncode, 0, p.stderr)
        if "--text" in args or "--help" in args:
            return p.stdout
        result = json.loads(p.stdout)
        self.assertEqual(list(result), ([] if backend else ["agent"]) + ["total", "returned", "truncated", "data"])
        if not backend:
            self.assertEqual(result["agent"], "codex")
        self.assertEqual(len(result["data"]), result["returned"])
        self.assertGreaterEqual(result["total"], result["returned"])
        return result

    def data(self, *args, **kwargs):
        return self.call(*args, **kwargs)["data"]


class HistoryTest(HistoryFixture):
    def test_wrapper_passes_through_json(self):
        self.session()
        self.turn(A, uid(100), "QKV", "answer")
        for args in [("dirs",), ("sessions",), ("sessions", "--query", "QKV"),
                     ("search-messages", "QKV"), ("turns", A), ("turn-detail", uid(100))]:
            with self.subTest(args=args):
                result = self.call(*args)
                result.pop("agent")
                self.assertEqual(self.call(*args, backend=True), result)
        self.call("dirs", "--text", backend=True, error="--text")
        self.assertNotIn("--text", self.call("--help", backend=True))
        self.assertIn("--text", self.call("--help"))
        self.assertEqual(self.call("--text", "dirs"), self.call("dirs", "--text"))

    def test_scope_listing_and_explicit_ids(self):
        self.session(A, "first", updated=DAY+10)
        self.session(B, "second", cwd=self.other, archived=True)
        self.session(C, "third", archived=True)
        for i, sid in enumerate((A, B, C)):
            self.turn(sid, uid(110+i), "needle")
        self.assertEqual(self.call("sessions")["total"], 2)
        self.assertEqual(self.call("sessions", "--all-dirs")["total"], 3)
        self.assertEqual(self.call("sessions", "--active")["total"], 1)
        self.assertEqual(self.call("search-messages", "needle", "--archived")["total"], 1)
        self.assertEqual(self.call("sessions", "--query", "needle", "--archived", "--all-dirs")["total"], 2)
        self.assertEqual(self.call("search-messages", "needle", "--cwd", str(self.other))["total"], 1)
        self.assertEqual(self.call("search-messages", "needle", "--session", B, "--session", A)["total"], 2)
        self.assertEqual(self.call("search-messages", "needle", "--exclude-session", A)["total"], 1)
        self.assertEqual(self.call("sessions", "--query", "needle", "--exclude-session", C)["total"], 1)
        batch = self.data("sessions", B, A, B[:8])
        self.assertEqual([r["title"] for r in batch], ["second", "first"])
        self.assertEqual(list(batch[0]), ["session_id", "title", "cwd", "type", "side_count", "created",
                                          "updated", "archived"])
        self.assertEqual(batch[0]["type"], "main")
        self.assertEqual(batch[0]["side_count"], 0)
        self.assertNotIn("created", self.data("sessions")[0])
        self.assertEqual(self.data("turns", B)[0]["session_id"], B[:8])
        self.assertEqual(self.data("turn-detail", uid(111))[0]["session_id"], B[:8])
        self.assertEqual(self.data("sessions", "--cwd", str(self.root / "absent")), [])

    def test_worktrees_in_both_directions(self):
        tree = self.root / "current-tree"
        tree.mkdir()
        (tree / ".git").write_text(f"gitdir: {self.cwd}/.git/worktrees/branch\n")
        removed = self.home / "worktrees" / "abcd" / self.cwd.name
        for i, cwd in enumerate((self.cwd, tree, removed)):
            self.session(uid(i+1), cwd=cwd, updated=DAY+i, archived=(i == 2))
            self.turn(uid(i+1), uid(i+150), "needle")
        self.assertEqual(self.data("dirs", "EXAMPLE"), [
            dict(cwd=str(self.cwd), updated="2026-07-13 12:00:02", main_count=3, side_count=0, active=2, archived=1)])
        for cwd in (tree, self.cwd):
            self.assertEqual(self.call("sessions", cwd=cwd)["total"], 3)
            self.assertEqual(self.call("search-messages", "needle", "--cwd", ".", cwd=cwd)["total"], 3)
        self.assertEqual(self.call("sessions", "--cwd", str(removed))["total"], 3)
        self.session(D, cwd=self.other / self.cwd.name)
        self.assertEqual(self.call("sessions")["total"], 2)  # 远端和目录名都相同，已删除 worktree 无法唯一归并
        self.assertEqual(self.call("dirs")["total"], 3)

    def test_pagination_and_unlimited_batch(self):
        ids = [uid(i) for i in range(1, 26)]
        for i, sid in enumerate(ids):
            self.session(sid, updated=DAY+i)
            self.turn(sid, uid(200+i), "needle", at=DAY+i)
        for args in [("sessions",), ("search-messages", "needle"), ("sessions", "--query", "needle")]:
            p = self.call(*args)
            self.assertEqual((p["returned"], p["total"], p["truncated"]), (10, 25, True))
            more = self.call(*args, "--offset", "10", "--limit", "20")
            self.assertEqual((more["returned"], more["truncated"]), (15, False))
            self.assertEqual([r["session_id"] for r in p["data"]+more["data"]], [s[:8] for s in ids[::-1]])
        self.assertEqual(self.call("sessions", *ids)["returned"], 25)
        self.assertEqual(self.call("sessions", *ids, "--limit", "1")["returned"], 1)
        self.assertEqual(self.call("search-messages", "needle", "--offset", "99")["returned"], 0)

    def test_session_and_message_matching(self):
        self.session(A, "TitleOnly")
        self.turn(A, uid(101), "QKV", "Prefill")
        self.turn(A, uid(102), "单层 Transformer", n=2)
        self.assertFalse(self.data("search-messages", "Prefill", "单层"))
        self.assertFalse(self.data("search-messages", "QKV", "Prefill"))  # 同轮不同消息
        hit, = self.data("sessions", "--query", "Prefill", "单层")
        self.assertEqual(hit["matches"], [
            dict(keyword="Prefill", turn_id=uid(101)[:8]), dict(keyword="单层", turn_id=uid(102)[:8])])
        self.assertFalse(self.data("sessions", "--query", "Prefill", "单层", "--role", "user"))
        self.assertEqual(self.call("search-messages", "Prefill", "单层", "--any")["total"], 2)
        title, = self.data("sessions", "--query", "TitleOnly", "QKV")
        self.assertIsNone(title["matches"][0]["turn_id"])
        for option, value in [("--role", "user"), ("--role", "all"), ("--start", "2026-07-13")]:
            self.assertEqual(self.data("sessions", "--query", "TitleOnly", option, value), [])

    def test_first_user_time_including_cross_midnight(self):
        self.session(A, updated=instant("2026-07-14 10:01:00"))
        self.turn(A, uid(101), "original", "later", at=instant("2026-07-13 23:59:59"), extra=[user("followup")])
        self.turn(A, uid(102), "next", n=2, at=instant("2026-07-14 10:00:00"))
        day = ["--start", "2026-07-13", "--end", "2026-07-13"]
        self.assertFalse(self.data("sessions", *day))
        self.assertEqual(len(self.data("sessions", "--start", "2026-07-14")), 1)
        self.assertEqual(len(self.data("sessions", "--query", "followup", "later", *day)), 1)
        self.assertFalse(self.data("sessions", "--query", "original", "--start", "2026-07-14"))
        rows = self.data("search-messages", "original", "later", "followup", "next", "--any", *day)
        self.assertEqual(len(rows), 3)
        self.assertEqual({r["time"] for r in rows}, {"2026-07-13 23:59:59"})
        self.assertEqual(self.data("turns", A)[0]["question"], "original\nfollowup")
        self.assertEqual(self.data("turn-detail", uid(101))[0]["time"], "2026-07-13 23:59:59")

    def test_matching_boundaries_and_literals(self):
        self.session()
        self.turn(A, uid(101), "278指标 回算 KV Cache +[abc]*a.b", "1027812 QKV 缓存 KVCache")
        self.turn(A, uid(102), "abc278 Agent0 subAgent kV12 KV  Cache", n=2)
        for term, count in [("278", 1), ("KV", 2), ("回算", 1), ("Agent", 0), ("+[" , 1), ("KV Cache", 1)]:
            with self.subTest(term=term):
                self.assertEqual(self.call("search-messages", term, "--exact")["total"], count)
        self.assertEqual(self.call("search-messages", "kv")["total"], 3)
        self.assertEqual(self.call("search-messages", "KV", "cache", "--exact")["total"], 2)
        self.assertEqual(self.call("search-messages", "KV Cache")["total"], 1)
        self.assertEqual(self.call("search-messages", "KV", "cache", "kv")["total"], 3)

    def test_selection_comments_attachments_and_questions(self):
        self.session()
        notes = json.dumps([dict(text="引用模型建议VectorDB", annotation="不同意，优先SQLite"),
                            dict(text="另一个选区")], ensure_ascii=False)
        note = "# Response annotations:\n<response-annotations>\n" + notes + "\n</response-annotations>\n"
        self.turn(A, uid(100), note + "## My request:\n再考虑一下", "引用模型建议VectorDB")
        self.turn(A, uid(101), "# Selected text:\n## Selection 1\n选区背景\n## My request for Codex:\n选区提问", n=2)
        self.turn(A, uid(102), '<send_user_message_question_reply>[{"question":"挑个方案","answer":"选A"}]'
                              '</send_user_message_question_reply>', n=3)
        file_msg = user("# Files mentioned by the user:\n## private_path\n## My request:\n阅读材料")
        file_msg["content"].append(dict(type="localImage", path="/tmp/private.png"))
        self.turn(A, uid(103), file_msg, n=4)
        self.turn(A, uid(104), "## Referenced chats with Codex:\n历史引文\n## My request:\n继续学习", n=5)
        self.turn(A, uid(105), "# Browser comments:\nTarget: 页面背景\nComment: 改成蓝色\n## My request:\n", n=6)
        self.turn(A, uid(106), '<in-app-browser-context source="ambient-ui-state">\n浏览器状态\n'
                              '</in-app-browser-context>\n## My request:\n查看页面', n=7)
        excluded = ["VectorDB", "另一个选区", "选区背景", "挑个方案", "private", "历史引文", "页面背景", "浏览器状态"]
        included = ["优先SQLite", "再考虑一下", "选区提问", "选A", "阅读材料", "继续学习", "改成蓝色", "查看页面"]
        self.assertFalse(self.data("search-messages", *excluded, "--any", "--role", "user"))
        self.assertFalse(self.data("sessions", "--query", *excluded, "--any", "--role", "user"))
        self.assertEqual(len(self.data("search-messages", "VectorDB", "--role", "assistant")), 1)
        self.assertEqual(len(self.data("search-messages", *included, "--any", "--role", "user")), 7)
        hits = self.data("sessions", "--query", *included, "--role", "user")
        self.assertEqual(len(hits[0]["matches"]), len(included))
        turns = self.data("turns", A, "--all")
        self.assertIn("引用：引用模型建议VectorDB\n批注：不同意，优先SQLite", turns[0]["question"])
        self.assertIn("选区背景", turns[1]["question"])
        self.assertIn("挑个方案", turns[2]["question"])
        self.assertIn("/tmp/private.png", turns[3]["question"])

    def test_relevance_time_and_snippets(self):
        self.session()
        self.turn(A, uid(101), "alpha beta", at=DAY, n=1)
        self.turn(A, uid(102), "alpha near beta", at=DAY+1, n=2)
        self.turn(A, uid(103), "alpha" + "x"*500 + "beta", at=DAY+2, n=3)
        self.turn(A, uid(104), "alpha", at=DAY+3, n=4)
        self.turn(A, uid(105), "rare", at=DAY+1, n=5)
        self.turn(A, uid(106), "开头" + "x"*500 + "词组甲 和 词组乙" + "x"*500 + "词组丙", n=6)
        hits = self.data("search-messages", "alpha", "beta", "--any")
        self.assertEqual([r["turn_id"] for r in hits], [uid(i)[:8] for i in (101, 102, 103, 104)])
        hits = self.data("search-messages", "alpha", "beta", "--sort", "time")
        self.assertEqual(hits[0]["turn_id"], uid(103)[:8])
        self.assertEqual(self.data("search-messages", "alpha", "rare", "--any")[0]["snippet"], "rare")
        row, = self.data("search-messages", "词组丙", "词组甲", "词组乙")
        self.assertEqual(list(row), ["turn_id", "session_id", "role", "snippet", "time"])
        self.assertIn("词组甲 和 词组乙", row["snippet"])
        self.assertLessEqual(len(row["snippet"]), 200)
        self.assertGreaterEqual(len(row["snippet"]), 150)

    def test_closest_turns_for_session_matches(self):
        self.session(A)
        self.session(B)
        for i in range(1, 11):
            self.turn(A, uid(i+100), {1:"rain", 6:"snow", 7:"rain", 10:"rain"}.get(i, "other"), n=i)
            self.turn(B, uid(i+200), {1:"snow", 10:"rain"}.get(i, "other"), n=i, at=DAY+100)
        hits = self.data("sessions", "--query", "rain", "snow")
        self.assertEqual([r["session_id"] for r in hits], [A[:8], B[:8]])
        self.assertEqual([m["turn_id"] for m in hits[0]["matches"]], [uid(107)[:8], uid(106)[:8]])

    def test_turn_windows_and_order(self):
        for sid, base in ((A, 100), (B, 200)):
            self.session(sid)
            for i in range(1, 16):
                self.turn(sid, uid(base+i), f"Q{i}", n=i, at=DAY+i)
        result = self.call("turns", B, A, A)
        self.assertEqual((result["total"], result["returned"], result["truncated"]), (30, 10, True))
        self.assertEqual([t["number"] for t in result["data"]], list(range(11, 16))*2)
        self.assertEqual([t["session_id"] for t in result["data"]], [B[:8]]*5+[A[:8]]*5)
        for args, expected in [
            ((A, "--all"), range(1, 16)), ((B, "--last", "2"), [14, 15]),
            ((A, "--from", "3", "--to", "5"), [3, 4, 5]), ((B, "--to", "1"), [1]),
            ((A, "--from", "15"), [15]), ((A, "--from", "16"), []),
            (("--around", uid(103)), range(1, 6)), (("--around", uid(101)), range(1, 4)),
            (("--around", uid(215)), range(13, 16)),
            (("--around", uid(211), "--before", "0", "--after", "1"), [11, 12]),
            (("--around", uid(111), "--before", "3", "--after", "0"), [8, 9, 10, 11])]:
            with self.subTest(args=args):
                self.assertEqual([t["number"] for t in self.data("turns", *args)], list(expected))

    def test_unique_refs_and_ambiguous_prefixes(self):
        other = uid(1, 1)
        self.session(A)
        self.session(other, cwd=self.other)
        self.turn(A, uid(100), "common", "left")
        self.turn(other, uid(100), "common", "right")
        self.turn(A, uid(101), "near", "first", n=2)
        self.turn(other, uid(101, 1), "near", "second", n=2)
        self.call("sessions", A[:8], error="不唯一")
        self.call("turn-detail", uid(101)[:8], error="不唯一")
        self.call("turn-detail", uid(100), error="多份记录")
        for word in ("common", "near"):
            row, = self.data("search-messages", word)
            self.assertGreater(len(row["session_id"]), 8)
            self.assertEqual(":" in row["turn_id"], word == "common")
            target, = self.data("turn-detail", row["turn_id"])
            self.assertEqual(target["session_id"], row["session_id"])
            self.assertEqual(target["turn_id"], row["turn_id"])
            first = self.data("turns", "--around", row["turn_id"])[0]
            self.assertEqual(first["answer"], "left")

    def test_tool_detail_is_explicit_and_lossless(self):
        self.session()
        output = "long-output-" * 25000
        answer = "完" * 18000
        extra = [
            reply("progress-only", "commentary"), dict(type="commandExecution", command="tool-only",
                                                       aggregatedOutput=output, exitCode=3),
            dict(type="reasoning", text="excluded-marker"),
            dict(type="fileChange", changes=[dict(path="/tmp/demo.txt", kind={"type":"add"}, diff="a\nb\n")]),
        ]
        self.turn(A, uid(100), "start", answer, extra=extra)
        self.turn(A, uid(101), "stop", None, n=2, status="interrupted")
        self.assertFalse(self.data("search-messages", "progress-only", "tool-only", "long-output-", "--any"))
        first, last = self.data("turns", A)
        self.assertEqual(list(first), ["turn_id", "session_id", "number", "time", "question", "answer", "status"])
        self.assertEqual(first["answer"], answer)
        self.assertIsNone(last["answer"])
        self.assertEqual(last["status"], "interrupted")
        b, a = self.data("turn-detail", uid(101), uid(100), uid(101)[:8])
        self.assertEqual(b["turn_id"], uid(101)[:8])
        self.assertEqual(list(a), ["turn_id", "session_id", "time", "status", "duration_ms", "items"])
        self.assertEqual([item["type"] for item in a["items"]],
                         ["userMessage", "agentMessage", "commandExecution", "fileChange", "agentMessage"])
        self.assertEqual(a["items"][2]["aggregatedOutput"], output)
        text = self.call("turn-detail", uid(100), "--text")
        self.assertIn("新增 demo.txt  ·  2 行", text)
        self.assertIn("退出码 3", text)
        self.assertNotIn(output, text)

    def test_subagent_and_guardian(self):
        self.session(A)
        self.session(B, source='{"subagent":{"thread_spawn":{}}}')
        self.session(C, source='{"subagent":{"other":"guardian"}}')
        self.turn(A, uid(100), "main", extra=[dict(type="subAgentActivity", agentThreadId=B)])
        self.turn(B, uid(101), None, "child-only")
        self.turn(C, uid(102), "guardian-only")
        self.assertEqual(len(self.data("sessions", "--all-dirs")), 1)
        self.assertFalse(self.data("search-messages", "only", "--all-dirs"))
        child = self.data("turn-detail", uid(100))[0]["items"][1]["agentThreadId"]
        turn, = self.data("turns", child)
        self.assertEqual(turn["answer"], "child-only")
        self.assertEqual(self.data("turn-detail", turn["turn_id"])[0]["session_id"], B[:8])
        self.call("turns", C, error="找不到")
        self.call("turn-detail", uid(102), error="不属于")

    def test_codex_side_chats_cross_directory_and_archive(self):
        self.session(A, "parent", cwd=self.other, archived=True)
        self.session(B, "side", parent=A)
        self.session(C, "other")
        self.session(D, "worker", source='{"subagent":"review"}', parent=A)
        for i, sid in enumerate([A, B, C, D]):
            self.turn(sid, uid(700+i), "common question", "common reply")
        side, = self.data("sessions", "--parent", A[:8], backend=True)
        self.assertEqual((side["session_id"], side["type"], side["parent_session_id"]),
                         (B[:8], "side", A[:8]))
        self.assertEqual(self.data("sessions", B), [dict(side, created="2026-07-13 12:00:00")])
        self.assertTrue(side["archived"])
        self.assertEqual(side["cwd"], str(self.other))
        self.assertNotIn("side_count", side)
        self.assertEqual(self.data("sessions", "--parent", A, "--archived"), [side])
        self.assertEqual(self.data("sessions", "--parent", A, "--cwd", str(self.other)), [side])
        self.assertFalse(self.data("sessions", "--parent", A, "--cwd", "."))
        self.assertFalse(self.data("sessions", "--parent", B))
        self.assertFalse(self.data("sessions", "--parent", C))
        self.assertEqual(self.data("sessions", D)[0]["type"], "subagent")
        row, = self.data("sessions", "--parent", A, "--query", "common", "--role", "user")
        self.assertEqual(row["matches"][0]["turn_id"], uid(701)[:8])
        self.assertEqual(row["parent_session_id"], A[:8])
        self.assertEqual(row["type"], "side")
        args = ["search-messages", "common", "--session", A, "--role", "user"]
        self.assertEqual([r["session_id"] for r in self.data(*args)], [A[:8]])
        args.append("--include-children")
        self.assertEqual({r["session_id"] for r in self.data(*args, backend=True)}, {A[:8], B[:8]})
        hits = self.data(*args, "--archived")
        self.assertEqual([r["session_id"] for r in hits], [A[:8], B[:8]])
        self.assertNotIn("parent_session_id", hits[0])
        self.assertEqual(hits[1]["parent_session_id"], A[:8])
        self.assertFalse(self.data(*args, "--active"))
        self.assertFalse(self.data(*args, "--exclude-session", A))
        self.assertEqual(self.data(*args, "--exclude-session", B)[0]["session_id"], A[:8])
        self.assertEqual(len(self.data(*args, "--session", B, "--session", A)), 2)
        self.assertFalse(self.data(*args, "--start", "2026-07-14"))

    def test_parent_pagination_and_invalid_scopes(self):
        self.session(A, cwd=self.other)
        for i in range(25):
            self.session(uid(800+i), cwd=self.other, parent=A, updated=DAY+i)
        rows = self.data("sessions", "--parent", A, "--parent", A[:8])
        self.assertEqual(len(rows), 25)
        self.assertEqual([r["session_id"] for r in rows], [uid(i)[:8] for i in range(824,799,-1)])
        page = self.call("sessions", "--parent", A, "--limit", "3", "--offset", "2")
        self.assertEqual((page["total"], page["truncated"], page["data"]), (25, True, rows[2:5]))
        self.call("sessions", A, "--parent", A, error="--parent")
        self.call("sessions", "--parent", B, error="找不到")
        self.call("sessions", A, "--include-children", error="--include-children")
        self.call("sessions", "--parent", A, "--include-children", error="--include-children")
        self.call("search-messages", "q", "--include-children", error="--session")
        self.assertEqual(self.call("sessions", "--parent", A, "--query", "ordinary")["returned"], 10)

    def test_family_activity_and_empty_sides_use_only_metadata(self):
        self.session(A, archived=True)
        self.session(B, updated=DAY+1)
        self.session(C, parent=A, updated=DAY+86400, cwd=self.other)
        self.session(D, parent=A, updated=DAY-1)
        self.history.close()
        (self.dbdir / "thread_history_1.sqlite").unlink()
        first, second = self.data("sessions")
        self.assertEqual([first["session_id"], second["session_id"]], [A[:8], B[:8]])
        self.assertEqual(first["updated"], "2026-07-14 12:00:00")
        self.assertEqual(first["side_count"], len(self.data("sessions", "--parent", A)))
        self.assertEqual(self.data("sessions", "--start", "2026-07-14"), [first])
        self.assertEqual(self.data("sessions", "--end", "2026-07-13"), [second])
        rows = self.data("sessions", "--include-children", "--archived")
        self.assertEqual([r["session_id"] for r in rows], [A[:8], C[:8], D[:8]])
        self.assertEqual(self.data("dirs"), [dict(cwd=str(self.cwd), updated=first["updated"],
                                                  main_count=2, side_count=2, active=1, archived=1)])

    def test_group_after_matching_one_session_then_paginate(self):
        self.session(A, "parent")
        self.session(B, "left", parent=A)
        self.session(C, "right", parent=A)
        self.session(D, "other")
        self.turn(A, uid(600), "parent-only", "unrelated")
        self.turn(B, uid(601), "alpha beta west", at=DAY)
        self.turn(C, uid(602), "alpha east", at=DAY+3)
        self.turn(C, uid(603), "beta", n=2, at=DAY+4)
        self.turn(D, uid(604), "alpha gap beta", at=DAY+1)
        for terms in [("east", "west"), ("parent-only", "west"), ("left", "right")]:
            self.assertFalse(self.data("sessions", "--query", *terms))
        query = ["sessions", "--query", "alpha", "beta"]
        flat = self.data(*query, "--include-children")
        self.assertEqual([r["session_id"] for r in flat], [B[:8], D[:8], C[:8]])
        self.assertTrue(all("matched_side_count" not in r for r in flat))
        rows = self.data(*query)
        self.assertEqual([r["session_id"] for r in rows], [A[:8], D[:8]])
        first, second = rows
        self.assertEqual((first["title"], first["type"], first["side_count"]), ("parent", "main", 2))
        self.assertEqual((first["matched_side_count"], first["matched_session_id"]), (2, B[:8]))
        self.assertEqual(first["matches"], flat[0]["matches"])
        self.assertEqual((second["matched_side_count"], second["matched_session_id"]), (0, D[:8]))
        self.assertEqual(self.data(*query, "--parent", A), [flat[0], flat[2]])
        self.assertEqual(self.data(*query, "--exclude-session", A), [second])
        self.assertEqual(self.data(*query, "--exclude-session", B)[1]["matched_side_count"], 1)
        self.assertEqual(self.data(*query, "--sort", "time")[0]["matched_session_id"], C[:8])
        page = self.call(*query, "--limit", "1", "--offset", "1")
        self.assertEqual((page["total"], page["truncated"], page["data"]), (2, False, [second]))
        title, = self.data("sessions", "--query", "left")
        self.assertEqual(title["matched_session_id"], B[:8])
        self.assertIsNone(title["matches"][0]["turn_id"])
        text = self.call(*query, "--text")
        self.assertIn(B[:8], text)
        self.assertIn("辅助命中 2", text)
        self.assertIn("主会话 ID", self.call("search-messages", "west", "--text"))
        self.assertNotIn("消息 ID", self.call("search-messages", "west", "--text"))

    def test_search_time_does_not_promote_an_unrelated_side(self):
        self.session(A, "needle")
        self.session(B, "unrelated", parent=A, updated=DAY+86400)
        self.session(C, "other", updated=DAY+1)
        self.turn(B, uid(90), "different", at=DAY+86400)
        self.turn(C, uid(91), "needle", at=DAY+1)
        self.assertEqual([r["session_id"] for r in self.data("sessions")], [A[:8], C[:8]])
        rows = self.data("sessions", "--query", "needle", "--sort", "time")
        self.assertEqual([r["session_id"] for r in rows], [C[:8], A[:8]])
        self.assertEqual(rows[-1]["updated"], "2026-07-14 12:00:00")
        self.assertEqual(rows[-1]["matched_side_count"], 0)

    def test_fork_copies_only_merge_equal_complete_turns(self):
        for sid in [A, B, C, D]:
            self.session(sid)
        shared = uid(800)
        for sid, ts in [(B, DAY), (A, DAY+3600)]:
            self.turn(sid, shared, "same", "yes", at=ts, extra=[user("same")])
        self.turn(C, shared, "same", "no", extra=[user("same")])
        self.turn(D, shared, "same", "yes", extra=[user("same")], status="interrupted")
        self.turn(A, uid(801), "unique", n=2)
        self.turn(B, uid(802), "same", "yes", n=2)
        args = ["search-messages", "same", "--role", "user"]
        rows = self.data(*args)
        self.assertCountEqual([r["session_id"] for r in rows], [B[:8]]*3 + [C[:8], D[:8]]*2)
        self.assertEqual(self.call(*args, "--limit", "2")["total"], 7)
        self.assertEqual(len(self.data(*args, "--session", A, "--session", B)), 5)
        self.assertEqual(self.data(*args, "--exclude-session", B)[0]["session_id"], A[:8])
        self.assertEqual(len(self.data("sessions", "--query", "same", "--role", "user")), 3)
        fork, = self.data("sessions", "--query", "same", "unique")
        self.assertEqual(fork["session_id"], A[:8])
        for m in fork["matches"]:
            self.assertEqual(self.data("turn-detail", m["turn_id"])[0]["session_id"], A[:8])
        self.assertEqual(self.data("turns", A)[0]["question"], "same\nsame")
        self.assertEqual(len(self.data("search-messages", "yes", "--role", "assistant")), 3)

    def test_same_answer_with_different_original_prompts_keeps_both(self):
        for sid, quote in ((A, "aaa"), (B, "bbb")):
            self.session(sid)
            self.turn(sid, uid(90), f"# Selected text:\n{quote}\n## My request:\nquestion", "answer")
        for role, term in [("user", "question"), ("assistant", "answer")]:
            self.assertEqual(len(self.data("search-messages", term, "--role", role)), 2)
            self.assertEqual(len(self.data("sessions", "--query", term, "--role", role)), 2)

    def test_missing_parent_never_creates_a_fake_main(self):
        self.session(B, parent=A)
        self.turn(B, uid(700), "unlinked")
        self.assertFalse(self.data("sessions"))
        self.assertIsNone(self.data("sessions", B)[0]["parent_session_id"])
        self.assertIsNone(self.data("search-messages", "unlinked")[0]["parent_session_id"])
        self.assertEqual(self.data("sessions", "--query", "unlinked")[0]["session_id"], B[:8])

    def test_codex_legacy_without_attached_thread_column(self):
        self.session(A)
        self.state.execute("ALTER TABLE threads RENAME TO old_threads")
        self.state.execute("""CREATE VIEW threads AS SELECT id, name, title, cwd, created_at, updated_at,
                            source, archived, rollout_path, git_origin_url FROM old_threads""")
        row, = self.data("sessions")
        self.assertEqual((row["type"], row["side_count"]), ("main", 0))
        self.assertNotIn("parent_session_id", row)
        self.assertFalse(self.data("sessions", "--parent", A))

    def test_independent_final_without_user_input(self):
        self.session()
        self.turn(A, uid(100), "original", answer=None, status="failed")
        trigger = dict(type="functionCallOutput", name="automation_run", output="internalOnly")
        self.turn(A, uid(101), None, "separateFinal", at=DAY+86400, extra=[trigger], n=2)
        self.turn(A, uid(102), None, "", n=3)
        self.turn(A, uid(103), None, None, n=4, status="interrupted")
        first, second = self.data("turns", A)
        self.assertIsNone(first["answer"])
        self.assertIsNone(second["question"])
        self.assertEqual(second["answer"], "separateFinal")
        self.assertFalse(self.data("search-messages", "separateFinal", "--role", "user"))
        self.assertFalse(self.data("search-messages", "internalOnly"))
        hit, = self.data("search-messages", "separateFinal", "--start", "2026-07-14")
        self.assertEqual(hit["time"], "2026-07-14 12:00:00")
        self.assertEqual(hit["turn_id"], second["turn_id"])
        self.assertEqual(self.data("turn-detail", hit["turn_id"])[0]["items"][0]["name"], "automation_run")

    def test_split_rollout_and_rollback(self):
        # 三段中间各有一轮回退。第一段的会话 ID 和最后两段的 SQLite 键不同。
        self.session(A, rid=D, archived=True)
        folder = self.home / "archived_sessions"
        for rid, parent in [(C, A), (D, C)]:
            data = dict(payload=dict(history_base=dict(thread_id=parent, end_ordinal_exclusive=20)))
            path = folder / f"rollout-2026-07-13T12-00-00-{A}_{rid}.jsonl"
            path.write_text(json.dumps(data) + "\n")
            if rid == C and shutil.which("zstd"):
                subprocess.run(["zstd", "-q", "--rm", str(path)], check=True)
        self.turn(A, uid(100), "visible-1")
        self.turn(A, uid(101), "rolled-back-1", n=2)
        self.turn(C, uid(102), "visible-2")
        self.turn(C, uid(103), "rolled-back-2", n=2)
        self.turn(D, uid(104), "visible-3")
        rows = self.data("turns", "--around", uid(102))
        self.assertEqual([r["question"] for r in rows], ["visible-1", "visible-2", "visible-3"])
        self.assertFalse(self.data("search-messages", "rolled-back", "--all-dirs"))
        self.assertEqual(self.call("search-messages", "visible")["total"], 3)
        self.assertEqual([r["session_id"] for r in self.data("turn-detail", uid(102), uid(104))], [A[:8], A[:8]])
        for tid in (uid(101), uid(103)):
            self.call("turn-detail", tid, error="回退")
            self.call("turns", "--around", tid, error="可读问答")

    def test_multiple_segmented_histories_keep_their_own_rollback_boundaries(self):
        for i, (sid, rid, end) in enumerate(((A, B, 20), (C, D, 30))):
            path = self.session(sid, rid=rid, archived=bool(i))
            base = dict(thread_id=sid, end_ordinal_exclusive=end)
            path.write_text(json.dumps(dict(payload=dict(history_base=base))) + "\n")
            if shutil.which("zstd"):
                subprocess.run(["zstd", "-q", "--rm", str(path)], check=True)
            for n in (1, 2, 3):
                self.turn(sid, uid(900+10*i+n), f"sample-{i}-{n}", n=n)
            self.turn(rid, uid(909+10*i), f"sample-{i}-current")
        hits = self.data("search-messages", "sample")
        self.assertCountEqual([r["snippet"] for r in hits],
                              ["sample-0-1", "sample-0-current", "sample-1-1", "sample-1-2", "sample-1-current"])
        self.assertEqual(self.data("sessions", "--query", "sample-1-2")[0]["session_id"], C[:8])
        self.assertEqual(self.data("search-messages", "sample", "--active"),
                         [row for row in hits if row["session_id"] == A[:8]])

    def test_empty_session_and_orphan_items(self):
        self.session(A)
        self.session(B)
        self.turn(B, uid(100), None, None, status="interrupted")
        self.turn(C, uid(101), "deleted")
        self.assertEqual(len(self.data("sessions")), 2)
        self.assertFalse(self.data("turns", A, B))
        self.assertFalse(self.data("search-messages", "deleted", "--all-dirs"))
        self.call("turn-detail", uid(101), error="不属于")

    def test_errors_and_bad_flag_combinations(self):
        cases = [
            (["sessions", "--all-dirs", "--cwd", "."], "--cwd"),
            (["sessions", "--active", "--archived"], "--archived"),
            (["sessions", "--exact"], "--query"),
            (["sessions", A, "--query", "q"], "--query"),
            (["search-messages", "   "], "关键词"),
            (["search-messages", "q", "--end", "2026-01-01", "--start", "2026-01-02"], "--start"),
            (["dirs", "--offset", "-2"], "--offset"),
            (["sessions", "--limit", "0"], "正整数"),
            (["sessions", "zzzz"], "8 位"),
            (["turns", A, "--around", B], "二选一"),
            (["turns", "--around", B, "--after", "-1"], "--after"),
            (["turns", A, "--before", "2"], "--before"),
            (["turns", A, "--last", "1", "--from", "1"], "--from"),
            (["turns", A, "--from", "2", "--to", "1"], "--to"),
            (["turns", A, "--all", "--last", "3"], "--last"),
            (["turn-detail"], "ID"),
            (["turn-detail", A], "找不到"),
        ]
        for args, issue in cases:
            with self.subTest(args=args):
                self.call(*args, error=issue)

    def test_text_headers_and_empty(self):
        self.session()
        self.turn(A, uid(100), "one")
        header = self.call("search-messages", "one", "--text").splitlines()[0]
        self.assertEqual(header.split(), "轮次 ID 会话 ID 角色 消息片段 时间".split())
        self.assertIn("没有匹配", self.call("search-messages", "none", "--text"))
        self.assertEqual(self.call("sessions", "--text").splitlines()[0].split(),
                         "会话 ID 标题 辅助对话 工作目录 最近活跃 状态".split())
        self.assertEqual(self.call("dirs", "--text").splitlines()[0].split(),
                         "工作目录 最近活跃 主会话 辅助对话 正常 归档".split())
        self.assertIn("第 1 轮", self.call("turns", A, "--text"))

    def test_live_wal_is_visible_and_read_only(self):
        for db in (self.state, self.history):
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA wal_autocheckpoint=0")
        self.session()
        self.turn(A, uid(100), "pendingWal")
        path = self.dbdir / "state_5.sqlite"
        self.assertGreater(Path(str(path)+"-wal").stat().st_size, 0)
        self.assertEqual(self.call("search-messages", "pendingWal")["total"], 1)
        with self.assertRaisesRegex(ValueError, "readonly"):
            codex["query_db"](path, lambda db: db.execute("DELETE FROM threads"))
        self.assertEqual(self.call("sessions")["total"], 1)
        self.state.close()
        self.history.close()
        self.assertEqual(self.call("search-messages", "pendingWal")["total"], 1)

    def test_checkpointed_wal_in_unwritable_directory(self):
        # 复现 macOS 只剩 WAL 模式主文件、SQLite 无法创建辅助文件时的 CANTOPEN。
        self.state.execute("PRAGMA journal_mode=WAL").fetchone()
        self.session()
        self.state.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        p = self.other / "state_5.sqlite"
        shutil.copyfile(self.dbdir / p.name, p)
        contents = p.read_bytes()
        self.env["CODEX_SQLITE_HOME"] = str(self.other)
        p.chmod(0o444)
        self.other.chmod(0o555)
        try:
            self.assertEqual(self.call("sessions")["total"], 1)
            self.assertEqual(contents, p.read_bytes())
            if not os.access(self.other, os.W_OK):
                self.assertEqual(list(self.other.iterdir()), [p])
        finally:
            self.other.chmod(0o755)
            p.chmod(0o600)

    def test_cantopen_fallback_only_for_stable_standalone_file(self):
        path = self.dbdir / "state_5.sqlite"
        connect = sqlite3.connect
        seen = []

        def flaky(database, **kwargs):
            seen.append(database)
            if len(seen) == 1:
                raise sqlite3.OperationalError("unable to open database file")
            return connect(database, **kwargs)

        def count(db):
            return db.execute("SELECT count(*) FROM threads").fetchone()[0]

        self.session()
        with patch.object(sqlite3, "connect", side_effect=flaky):
            self.assertEqual(codex["query_db"](path, count), 1)
            self.assertIn("immutable=1", seen[-1])
            # WAL/回滚日志存在时，即使只读打开一度失败也不能跳过日志。
            for suffix in ("-wal", "-journal"):
                seen.clear()
                log = Path(str(path)+suffix)
                log.touch()
                self.assertEqual(codex["query_db"](path, count), 1)
                self.assertTrue(all("immutable" not in uri for uri in seen))
                log.unlink(missing_ok=True)
            seen.clear()

            def changing(db):
                if len(seen) == 2:
                    st = path.stat()
                    os.utime(path, (st.st_atime, st.st_mtime + 1))
                    return -1
                return count(db)

            self.assertEqual(codex["query_db"](path, changing), 1)
            self.assertEqual(len(seen), 3)
            self.assertNotIn("immutable", seen[-1])
        self.assertTrue(all("mode=ro" in uri for uri in seen))

    def test_no_database_creation(self):
        self.env["CODEX_SQLITE_HOME"] = str(self.other)
        self.call("sessions", error="state_5.sqlite")
        self.assertFalse(list(self.other.iterdir()))


if __name__ == "__main__":
    unittest.main()
