#!/usr/bin/env python3
"""只读检索本机 Codex 的正常及归档会话。默认输出 JSON。"""

from collections import defaultdict
from functools import cached_property
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from history_core import History, Message, cli, database, git_main_dir, needs_turns, query_db, stamp


def catalog(db):
    columns = {r["name"] for r in db.execute("PRAGMA table_info(threads)")}
    parent = "attached_thread_parent_id" if "attached_thread_parent_id" in columns else "NULL"
    rows = db.execute(f"""
        SELECT id, coalesce(nullif(name,''),title) AS title, cwd, archived, created_at, updated_at,
               rollout_path, git_origin_url, {parent} AS parent_id,
               CASE WHEN source LIKE '%subagent%' THEN 'subagent'
                    WHEN {parent} IS NOT NULL THEN 'side' ELSE 'main' END AS type
        FROM threads WHERE source NOT LIKE '%guardian%'
        ORDER BY updated_at DESC, id
    """)
    return {r["id"]: dict(r, created=stamp(r["created_at"]), updated=stamp(r["updated_at"])) for r in rows}


def worktree_aliases(threads, home):
    roots = {home / "worktrees", Path.home() / ".codex-workspaces/worktrees",
             home.parent / ".codex-workspaces/worktrees"}
    roots |= {p.resolve() for p in roots}
    aliases, main, removed = {}, defaultdict(set), {}
    for cwd in {t["cwd"] for t in threads.values()}:
        parent = git_main_dir(cwd)
        if parent:
            aliases[cwd] = parent
    for t in threads.values():
        path, origin = Path(t["cwd"]), t["git_origin_url"]
        if not origin or t["cwd"] in aliases:
            continue
        # 已删除的 Codex worktree 只按相同远端、相同目录名、唯一主目录归并。
        key = (origin, path.name)
        if path.parent.parent in roots:
            removed[t["cwd"]] = key
        else:
            main[key].add(t["cwd"])
    for cwd, key in removed.items():
        if len(main[key]) == 1:
            aliases[cwd] = next(iter(main[key]))
    return aliases


def rollout_id(path):
    # 回退后的文件名为 …-<会话 ID>_<记录 ID>.jsonl[.zst]，SQLite 用后者作键。
    return Path(path).name.split(".jsonl")[0][-36:]


def history_base(path):
    # 只读取第一行的父记录边界。消息和工具内容始终从 SQLite 读取。
    if path.suffix == ".zst":
        with subprocess.Popen(["zstd", "-qdc", str(path)], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as proc:
            line = proc.stdout.readline()
            proc.stdout.close()
    else:
        with path.open("rb") as f:
            line = f.readline()
    return json.loads(line)["payload"].get("history_base")


def segments(t, paths):
    """仅沿本会话当前分支回溯，父记录边界为首个不再可见的 ordinal。"""
    tid = t["id"]
    rid = rollout_id(t["rollout_path"])
    end = None
    chain = {}
    while rid not in chain:
        chain[rid] = end
        if rid == tid:
            break
        try:
            base = history_base(paths[rid])
            if not base:
                break
            rid, end = base["thread_id"], int(base["end_ordinal_exclusive"])
            if rid != tid and tid + "_" not in paths[rid].name:
                break  # 其他会话分叉过来的历史归原会话
        except (KeyError, OSError, ValueError, TypeError) as exc:
            print(f"警告：{tid} 的历史分段读取不完整，请检查原文件及 zstd。{exc}", file=sys.stderr)
            break
    return dict(reversed(chain.items()))


class Source(History):
    name = "codex"

    def __init__(self, stack, args):
        super().__init__()
        self.home = Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser().absolute()
        root = Path(os.environ.get("CODEX_SQLITE_HOME") or self.home).expanduser().resolve()
        self.threads = query_db(root / "state_5.sqlite", catalog)
        if args.command not in ("turns", "turn-detail"):
            public = {k: t for k, t in self.threads.items() if t["type"] != "subagent"}
            self.aliases = worktree_aliases(public, self.home)
            for t in self.threads.values():
                t["cwd"] = self.aliases.get(t["cwd"], t["cwd"])
        if needs_turns(args):
            self.db = stack.enter_context(database(root / "thread_history_1.sqlite"))
            for rid, uid in self.db.execute("SELECT thread_id,turn_id FROM thread_turns"):
                self.locations[uid].append(rid)
        self.chains = {}

    @cached_property
    def copied_records(self):
        return {rid for records in self.locations.values() if len(records) > 1 for rid in records}

    @cached_property
    def paths(self):
        paths = {}
        for folder in ("sessions", "archived_sessions"):
            for parent, _, names in os.walk(self.home / folder):
                for name in names:
                    if name.startswith("rollout-") and name.endswith((".jsonl", ".jsonl.zst")):
                        paths[rollout_id(name)] = Path(parent, name)
        return paths

    def chain(self, t):
        tid = t["id"]
        if tid not in self.chains:
            if tid + "_" not in t["rollout_path"]:
                self.chains[tid] = {tid: None}
            else:
                self.chains[tid] = segments(t, self.paths)
        return self.chains[tid]

    def prepare_search(self, sessions):
        # 只并发读取当前范围内的分段文件头。SQLite 连接和结果合并留在主线程。
        split = [t for t in sessions if t["id"] + "_" in t["rollout_path"] and t["id"] not in self.chains]
        if len(split) < 2:
            return
        from concurrent.futures import ThreadPoolExecutor

        paths = self.paths
        with ThreadPoolExecutor(max_workers=4) as pool:
            chains = pool.map(lambda t: segments(t, paths), split)
            self.chains.update((t["id"], chain) for t, chain in zip(split, chains))

    def session_for(self, rid, uid):
        # 分段 ID 与对外的会话 ID 可能不同。旧分段必须仍在当前分支上。
        t = self.threads.get(rid)
        if t is None:
            # 先从文件名找归属，再单独验证该会话的可见链。避免解压不相关的记录。
            path = self.paths.get(rid)
            if path and "_" + rid in path.name:
                t = self.threads.get(path.name.rsplit("_" + rid, 1)[0][-36:])
            elif not path:
                t = next((s for s in self.threads.values() if rollout_id(s["rollout_path"]) == rid), None)
        if t is None or rid not in self.chain(t):
            raise ValueError(f"轮次 {uid} 不属于可读的当前会话分支")
        return t["id"]

    def detail(self, sid, rid, uid):
        end = self.chain(self.threads[sid])[rid]
        turn = self.db.execute("""
            SELECT status, started_at, duration_ms, rollout_ordinal FROM thread_turns
            WHERE thread_id=? AND turn_id=?
        """, (rid, uid)).fetchone()
        ref = self.reference(rid, uid)
        if end is not None and turn["rollout_ordinal"] >= end:
            raise ValueError(f"轮次 {ref} 已回退")
        rows = self.db.execute("""
            SELECT item_json, created_at_ms, item_type FROM thread_items
            WHERE thread_id=? AND turn_id=? AND item_type <> 'reasoning'
              AND (? IS NULL OR rollout_ordinal < ?) ORDER BY rollout_ordinal
        """, (rid, uid, end, end))
        items, ms = [], None
        for row in rows:
            if ms is None and row["item_type"] == "userMessage":
                ms = row["created_at_ms"]
            items.append(json.loads(row["item_json"]))
        return dict(turn_id=ref, session_id=self.session_ids[sid],
                    time=stamp(ms / 1000 if ms is not None else turn["started_at"]),
                    status=turn["status"], duration_ms=turn["duration_ms"], items=items)

    def dialogs(self, t, *, search=False, role=None):
        """按轮次首次提问时间归组，含中途追问。仅通过最终回复的主键读取模型输出。"""
        chain = self.chain(t)
        with_answers = role != "user" or not self.copied_records.isdisjoint(chain)
        sql = "SELECT t.turn_id, t.status, t.started_at"
        if with_answers:
            sql += """, a.item_id, a.item_json FROM thread_turns t LEFT JOIN thread_items a
                         ON a.thread_id=t.thread_id AND a.turn_id=t.turn_id
                        AND a.item_id=t.final_agent_item_id AND a.item_type='agentMessage'
                        AND (:end IS NULL OR a.rollout_ordinal < :end)"""
        else:
            sql += " FROM thread_turns t"
        sql += """ WHERE t.thread_id=:rid AND (:end IS NULL OR t.rollout_ordinal < :end)
                   ORDER BY t.rollout_ordinal"""
        number = 0
        for rid, end in chain.items():
            prompts = defaultdict(list)
            originals = defaultdict(list)
            rows = self.db.execute("""
                SELECT turn_id, item_id, created_at_ms, item_json FROM thread_items
                WHERE thread_id=? AND item_type='userMessage' AND (? IS NULL OR rollout_ordinal < ?)
                ORDER BY rollout_ordinal
            """, (rid, end, end))
            for row in rows:
                uid = row["turn_id"]
                compare = search and len(self.locations[uid]) > 1
                text = ""
                if role != "assistant" or compare:
                    item = json.loads(row["item_json"])
                    text = user_text(item, search)
                    if compare:
                        originals[uid].append(user_text(item))
                prompts[uid].append(Message(row["item_id"], row["created_at_ms"], text))
            for row in self.db.execute(sql, {"end": end, "rid": rid}):
                uid = row["turn_id"]
                questions = prompts.get(uid, [])
                # 自动化等轮次可能从工具事件开始。独立保留最终回复，避免与上一轮提问误配。
                body = None
                if with_answers and row["item_json"]:
                    body = json.loads(row["item_json"]).get("text") or ""
                if not questions and not body and t["type"] != "subagent":
                    continue
                number += 1
                ms = questions[0].time_ms if questions else row["started_at"] * 1000
                answer = None
                if body is not None:
                    answer = Message(row["item_id"], ms, body)
                original = originals[uid] if search and len(self.locations[uid]) > 1 else None
                yield self.turn(rid, uid, number, ms, row["status"], questions, answer, original)


# Codex 会把选文、附件说明、浏览器上下文等与用户输入打包在同一个 userMessage。
CONTEXT_HEADERS = (
    "# Response annotations:", "# Selected text:", "# Files mentioned by the user:",
    "# Files pasted by the user:", "# Browser comments:", "# In app browser:", "# Chrome tabs:",
    "## Referenced chats with Codex:", "## Referenced ChatGPT conversation:", "<in-app-browser-context",
)
REQUEST = re.compile(r"(?m)^## My request(?: for Codex)?:[ \t]*")
NOTES = re.compile(r"<response-annotations>(.*?)</response-annotations>", re.S)
REPLIES = re.compile(r"<send_user_message_question_reply>(.*?)</send_user_message_question_reply>", re.S)


def user_part(text, own_only):
    text = text.strip()
    reply = REPLIES.fullmatch(text)
    if reply:
        try:
            return "\n".join(str(r["answer"]) if own_only else f"追问：{r['question']}\n我的回答：{r['answer']}"
                             for r in json.loads(reply[1]))
        except (KeyError, TypeError, ValueError):
            return "" if own_only else text
    if not text.startswith(CONTEXT_HEADERS):
        return text

    request = REQUEST.search(text)
    context = text[:request.start()] if request else text
    tail = text[request.end():].strip() if request else ""
    parts = []
    match = NOTES.search(context)
    if match:
        try:
            for note in json.loads(match[1]):
                if not own_only:
                    parts.append(f"引用：{note['text']}")
                comment = note.get("annotation")
                if comment:
                    parts.append(comment if own_only else f"批注：{comment}")
            context = context[match.end():].strip()
        except (KeyError, TypeError, ValueError, AttributeError):
            pass
    if own_only:
        if "# Browser comments:" in context:
            parts.extend(re.findall(r"(?m)^Comment: (.+)$", context))
    elif context:
        parts.append(context.replace("# Selected text:", "引用选文：").strip())
    if tail:
        parts.append(tail)
    return "\n".join(parts)


def user_text(item, own_only=False):
    parts = []
    for part in item.get("content", []):
        if part["type"] == "text":
            text = user_part(part["text"], own_only)
            if text:
                parts.append(text)
        elif not own_only and part["type"] in ("image", "localImage"):
            ref = part.get("path") or part.get("url") or ""
            parts.append("[图片]" if ref.startswith("data:") else f"[图片] {ref}".rstrip())
    return "\n".join(parts)


if __name__ == "__main__":
    sys.exit(cli(__doc__, lambda _: [Source]))
