#!/usr/bin/env python3
"""只读检索本机 ZPI 的正常及归档会话。默认输出 JSON。"""

from collections import defaultdict
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from urllib.parse import unquote
import uuid

from history_core import History, Matcher, Message, Turn, cli, database, git_main_dir, needs_turns, stamp


def roots():
    override = os.environ.get("ZPI_DATA_DIR")
    custom = os.environ.get("ZPI_HOME") or override
    home = Path(custom or "~/.zpi").expanduser().resolve()
    if override or custom:
        desktop = Path(override or custom).expanduser().resolve()
    elif sys.platform == "darwin":
        desktop = Path.home() / "Library/Application Support/ZPI"
    else:
        desktop = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "ZPI"
    return home, desktop


def history_index(desktop):
    marker = desktop / "active-generation.json"
    if marker.is_file():
        generation = json.loads(marker.read_text(encoding="utf-8"))["generationId"]
        if not re.fullmatch(r"[\w-]+", generation):
            raise ValueError("ZPI 存储版本目录无效")
        return desktop / "storage" / generation / "history.sqlite"
    return desktop / "history.sqlite"


def task_index(stack, home):
    path = home / "v2/tasks-index.sqlite"
    if not path.is_file():
        print("警告：未找到 ZPI 任务索引，归档状态与工作目录仅按会话库记录。", file=sys.stderr)
        return {}
    db = stack.enter_context(database(path))
    return {row["task_id"]: dict(row) for row in db.execute("""
        SELECT task_id, title, workspace_path, root_path, worktree_root, archived,
               deleted, cli_deleted, created_at, updated_at FROM tasks
        WHERE host_id IS NULL OR host_id='local'
    """)}


def catalog(db, tasks):
    rows = list(db.execute("""
        SELECT id, title, parent_id, directory, task_type, time_created, time_updated,
               time_archived, time_deleted FROM session WHERE task_type <> 'history_snapshot'
    """))
    raw = {row["id"]: row for row in rows}
    aliases = {}
    for task in tasks.values():
        if task["worktree_root"] and task["workspace_path"]:
            for path in (task["root_path"], task["worktree_root"]):
                if path:
                    aliases[path] = task["workspace_path"]
    for directory in {r["directory"] for r in rows}:
        parent = git_main_dir(directory)
        if parent:
            aliases.setdefault(directory, parent)

    threads = {}
    for row in rows:
        sid, kind = row["id"], row["task_type"]
        # 侧聊有自己的用户输入，继承主会话的归档状态。分叉有独立的桌面任务。
        owner = row
        seen = set()
        while owner["task_type"] in ("selection_side_chat", "subagent_child") and owner["parent_id"] in raw:
            if owner["id"] in seen:
                raise ValueError("ZPI 会话父子关系成环")
            seen.add(owner["id"])
            owner = raw[owner["parent_id"]]
        parent_task = tasks.get(owner["id"], {})
        task = tasks.get(sid, {})
        if row["time_deleted"] is not None or owner["time_deleted"] is not None:
            continue
        if any(t.get("deleted") or t.get("cli_deleted") for t in (task, parent_task)):
            continue
        archived = parent_task.get("archived", owner["time_archived"] is not None)
        cwd = parent_task.get("workspace_path") or row["directory"]
        created = (task.get("created_at") or row["time_created"]) / 1000
        updated = (task.get("updated_at") or row["time_updated"]) / 1000
        threads[sid] = dict(id=sid, title=task.get("title") or row["title"], cwd=aliases.get(cwd, cwd),
                            archived=bool(archived), created=stamp(created), updated=stamp(updated),
                            updated_at=updated, child=kind == "subagent_child", kind=kind)
    return threads, aliases


@dataclass
class Run:
    uid: str
    start: dict
    end: dict = field(default_factory=dict)
    # 只保留消息引用，工具和思考内容不进入普通查询。
    messages: list = field(default_factory=list)
    native: bool = False


def status_of(status):
    return {"aborted": "interrupted", "cancelled": "interrupted", "error": "failed",
            "stop": "completed", "length": "completed", "toolUse": "inProgress"}.get(status, status or "inProgress")


def prompt_text(prompt, search):
    text = prompt.get("text") or ""
    if search:
        return text
    refs = [f"[文件] {name}" for name in prompt.get("fileReferences", [])]
    refs.extend(f"[附件] {file['name']}" for file in prompt.get("attachments", []) if file.get("name"))
    return "\n".join([text, *refs]).strip()


def message_uuid(mid):
    # 没有桌面 run 记录的 SDK 会话，用首条消息的 UUID 定位轮次。
    match = re.search(r"(?:^|_)([a-fA-F0-9-]{36})$", mid)
    return match[1].lower() if match else str(uuid.uuid5(uuid.NAMESPACE_URL, "zpi:" + mid))


class Source(History):
    name = "zpi"

    def __init__(self, stack, args):
        super().__init__()
        home, desktop = roots()
        self.path = home / "cli/db/db.sqlite"
        self.db = stack.enter_context(database(self.path))
        self.threads, self.aliases = catalog(self.db, task_index(stack, home))
        if not needs_turns(args):
            return
        self.index = None
        self.paths = {}
        self.offsets = defaultdict(list)
        self.fallback = {}
        self.prefilter = None
        self._load_index(stack, desktop)
        if self.index and getattr(args, "keywords", None) and self.index.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='transcript_search'").fetchone():
            # 索引同时含工具执行过程中的进度，仅用于排除完全无关的轮次。
            self.prefilter = Matcher(args)
            self.include_titles = self.prefilter.by_session and not (args.start or args.end or args.role)
        for sid in self.threads:
            if sid in self.paths:
                ids = [r[0] for r in self.offsets[sid]]
            else:
                self.fallback[sid] = self._source_runs(sid)
                ids = [r.uid for r in self.fallback[sid]]
            for uid in ids:
                self.locations[uid].append(sid)

    def _load_index(self, stack, desktop):
        """桌面索引只提供位置。尾记录变化、索引缺失时从原始 session_entry 还原。"""
        try:
            path = history_index(desktop)
            if not path.is_file():
                return
            cache = stack.enter_context(database(path))
            prefix = "sqlite:" + self.path.as_uri() + "#"
            paths = {}
            for locator, seq, tail in cache.execute("SELECT path,seq,parent_id FROM transcript_state"):
                if not locator.startswith(prefix) and not unquote(locator).startswith(unquote(prefix)):
                    continue
                sid = locator.rsplit("#", 1)[-1]
                if sid not in self.threads:
                    continue
                # 按 session_id 倒序取最后一条，避免 type 范围扫描后对整段历史排序。
                last = self.db.execute("""
                    SELECT id FROM session_entry WHERE session_id=? AND +type GLOB 'zpi/transcript/*'
                    ORDER BY rowid DESC LIMIT 1
                """, (sid,)).fetchone()
                if (last and last[0] == entry_key(sid, tail)) or (not last and not seq):
                    paths[sid] = locator
            for locator, uid, first, last in cache.execute("""
                SELECT path,run_id,start,end FROM transcript_runs ORDER BY path,start
            """):
                sid = locator.rsplit("#", 1)[-1]
                if paths.get(sid) == locator:
                    self.offsets[sid].append((uid, first, last))
            self.index, self.paths = cache, paths
        except (OSError, KeyError, TypeError, ValueError, sqlite3.Error) as exc:
            print(f"警告：ZPI 桌面索引不可用，改读原始会话。{exc}", file=sys.stderr)

    def _entry(self, sid, eid):
        row = self.db.execute("SELECT data FROM session_entry WHERE id=?", (entry_key(sid, eid),)).fetchone()
        if not row:
            raise ValueError(f"ZPI 会话 {sid} 的条目 {eid} 不存在")
        return json.loads(row[0])

    def _indexed_runs(self, sid, candidates=None):
        bounds = self.offsets[sid]
        if candidates is not None:
            bounds = [b for b in bounds if b[0] in candidates]
        if not bounds:
            return []
        # 起始条目的 run_id 可能属于前一轮，按 ZPI 的字节偏移匹配起止标记。
        starts = {first: uid for uid, first, _ in bounds}
        ends = {last for _, _, last in bounds if last is not None}
        offsets = [*starts, *ends]
        marks = ",".join("?" for _ in offsets)
        rows = self.index.execute(f"""
            SELECT entry_id, role, offset FROM transcript_entries WHERE path=?
              AND (role IN ('user','assistant') OR offset IN ({marks})) ORDER BY seq
        """, (self.paths[sid], *offsets))
        runs, current = [], None
        for eid, role, pos in rows:
            if pos in starts:
                current = Run(starts[pos], self._entry(sid, eid))
                runs.append(current)
            elif current and pos in ends:
                current.end = self._entry(sid, eid)
                current = None
            elif current and role:
                current.messages.append((role, eid))
        if (len(runs) != len(bounds) or any(
                r.start["data"].get("runId") != r.uid or
                (bound[2] is not None and r.end.get("data", {}).get("runId") != r.uid)
                for r, bound in zip(runs, bounds))):
            return self._source_runs(sid)
        return runs

    def _source_runs(self, sid):
        boundary = self.db.execute("""
            SELECT data FROM session_entry WHERE session_id=? AND type='desktop/side_chat_boundary'
        """, (sid,)).fetchone()
        hidden = json.loads(boundary[0])["endSeq"] if boundary else 0
        rows = self.db.execute("""
            SELECT type, data FROM session_entry WHERE session_id=? AND
              (type='zpi/transcript/message' OR (type='zpi/transcript/custom' AND
               json_extract(data,'$.customType')='zpi.run')) ORDER BY rowid
        """, (sid,))
        runs, current = [], None
        for kind, data in rows:
            entry = json.loads(data)
            if entry["seq"] <= hidden:
                continue
            if kind == "zpi/transcript/message":
                if current and entry["role"] in ("user", "assistant"):
                    current.messages.append((entry["role"], entry["id"]))
            else:
                value = entry["data"]
                if value["phase"] == "start":
                    current = Run(value["runId"], entry)
                    runs.append(current)
                elif value["phase"] == "end" and current and value["runId"] == current.uid:
                    current.end = entry
                    current = None
        if runs or boundary or self.threads[sid]["kind"] in ("selection_side_chat", "subagent_child"):
            return runs
        return self._native_runs(sid)

    def _native_runs(self, sid):
        # 原生 SDK 消息没有 zpi.run，按可见的独立 user_prompt 分组。
        runs, current = [], None
        rows = self.db.execute("""
            SELECT id, time_created, time_updated, data FROM message
            WHERE session_id=? ORDER BY sequence, time_created, id
        """, (sid,))
        for mid, created, updated, raw in rows:
            item = json.loads(raw)
            role, extra = item["role"], item.get("zpi", {})
            sem = item.get("semantics", {})
            if (item.get("synthetic") or sem.get("transcriptVisibility") == "hidden"
                    or sem.get("kind") not in (None, "user_prompt", "assistant_response")):
                continue
            if role == "user" and not extra.get("userGuide"):
                parts = self._parts(mid)
                prompt = dict(text="\n".join(p["text"] for p in parts if p["type"] == "text"),
                              startedAt=created, attachments=[{"name": p.get("filename") or "图片"}
                                                            for p in parts if p["type"] == "file"])
                current = Run(message_uuid(mid), {"id": mid, "data": prompt}, native=True)
                runs.append(current)
            elif current and role in ("user", "assistant"):
                current.messages.append((role, mid))
                if role == "assistant":
                    current.end = {"data": {"status": item.get("finish"), "endedAt": updated}}
        return runs

    def _parts(self, mid):
        rows = self.db.execute("""
            SELECT id, data FROM part WHERE message_id=? AND
              json_extract(data,'$.type') IN ('text','tool','file')
            ORDER BY sequence, time_created, id
        """, (mid,))
        return [dict(json.loads(data), id=part_id) for part_id, data in rows]

    def _message(self, sid, ref, native):
        mid = ref if native else self._entry(sid, ref)["messageId"]
        row = self.db.execute("SELECT data,time_created FROM message WHERE session_id=? AND id=?",
                              (sid, mid)).fetchone()
        if row is None:
            raise ValueError(f"ZPI 会话 {sid} 的消息 {mid} 不存在")
        return mid, json.loads(row[0]), row[1]

    def _runs(self, sid, candidates=None):
        if sid in self.fallback:
            return self.fallback[sid]
        return self._indexed_runs(sid, candidates)

    def _candidates(self, t):
        """只做必要条件判断。最终角色、边界、时间和相关性由原始消息决定。"""
        matcher = self.prefilter
        texts = self.index.execute("SELECT run_id,text FROM transcript_search WHERE path=? ORDER BY seq",
                                   (self.paths[t["id"]],))
        patterns = matcher.patterns
        if len(patterns) == 1:
            return {uid for uid, text in texts if patterns[0].search(text)}
        if not matcher.by_session:
            check = any if matcher.minimum == 1 else all
            return {uid for uid, text in texts if check(p.search(text) for p in patterns)}
        # 会话级 AND 可以跨轮次或命中标题，先判断整个会话是否可能凑齐所有词。
        found = {p for p in patterns if self.include_titles and p.search(t["title"])}
        candidates = set()
        for uid, text in texts:
            for p in patterns:
                if p.search(text):
                    candidates.add(uid)
                    found.add(p)
        return candidates if len(found) >= matcher.minimum else set()

    def _turn(self, sid, run, number, search=False, role=None, items=None):
        data = run.start["data"]
        ms = data["startedAt"]
        status = status_of(run.end.get("data", {}).get("status"))
        prompts, answer = [], None

        def user(mid, value, when):
            text = prompt_text(value, search)
            prompts.append(Message(mid, when, text))
            if items is not None:
                items.append(dict(type="userMessage", id=mid, text=text,
                                  fileReferences=value.get("fileReferences", []),
                                  attachments=value.get("attachments", [])))

        # 正文取 run.start 的原始输入。相同轮次中还有以用户角色存入的提醒、上下文和通知。
        user_ids = {}
        if not (search and role == "assistant"):
            for kind, ref in run.messages:
                if kind != "user":
                    continue
                mid, msg, when = self._message(sid, ref, run.native)
                if msg.get("synthetic") or msg.get("semantics", {}).get("kind") not in (None, "user_prompt"):
                    continue
                user_ids[ref] = mid, msg.get("zpi", {}).get("userGuide"), when
        if not data.get("subagentNotification") and not (search and role == "assistant"):
            first = next((mid for mid, guide, _ in user_ids.values() if not guide), run.start["id"])
            user(first, data, ms)
        last = next((ref for kind, ref in reversed(run.messages) if kind == "assistant"), None)
        for kind, ref in run.messages:
            if kind == "user":
                mid, guide, when = user_ids.get(ref, (None, None, None))
                if guide:
                    user(mid, guide, when)
                continue
            if items is None and (role == "user" or ref != last):
                continue
            mid, msg, when = self._message(sid, ref, run.native)
            if msg.get("semantics", {}).get("kind") not in (None, "assistant_response"):
                continue
            parts = self._parts(mid)
            final = None
            if (ref == last and status == "completed" and msg.get("finish") not in ("aborted", "error", "toolUse")
                    and not any(p["type"] == "tool" for p in parts)):
                # 多段输出由进度和最终答案组成，只有末尾的正式答复参与搜索。
                final = next((p for p in reversed(parts) if p["type"] == "text" and p["text"].strip()
                              and p.get("zpi", {}).get("phase") != "commentary"), None)
                if final:
                    answer = Message(mid, when, final["text"])
            if items is not None:
                for part in parts:
                    if part["type"] == "text":
                        phase = "final_answer" if part is final else "commentary"
                        items.append(dict(type="agentMessage", id=mid, text=part["text"], phase=phase))
                    else:
                        items.append(dict(part, message_id=mid))
        return Turn(self.reference(sid, run.uid), number, ms, status, prompts, answer)

    def dialogs(self, t, *, search=False, role=None):
        sid = t["id"]
        candidates, numbers = None, {}
        if search and self.prefilter and sid in self.paths:
            candidates = self._candidates(t)
            if not candidates:
                return
            numbers = {r[0]: i for i, r in enumerate(self.offsets[sid], 1)}
        for i, run in enumerate(self._runs(sid, candidates), 1):
            yield self._turn(sid, run, numbers.get(run.uid, i), search, role)

    def detail(self, sid, rid, uid):
        for i, run in enumerate(self._runs(sid, {uid}), 1):
            if run.uid != uid:
                continue
            items = []
            turn = self._turn(sid, run, i, items=items)
            end = run.end.get("data", {}).get("endedAt")
            return dict(turn_id=turn.ref, session_id=self.session_ids[sid], time=stamp(turn.ms / 1000),
                        status=turn.status, duration_ms=end-turn.ms if end is not None else None, items=items)
        raise ValueError(f"找不到 ZPI 轮次 {uid}")


def entry_key(sid, eid):
    return json.dumps([sid, eid], separators=(",", ":"))


if __name__ == "__main__":
    sys.exit(cli(__doc__, lambda: [Source]))
