#!/usr/bin/env python3
"""只读检索本机 Codex 的正常及归档会话。默认输出 JSON。"""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime
from functools import cached_property
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from typing import NamedTuple, Optional


def positive(value):
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("请使用正整数")
    return n


def arguments(add_options=None, argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""会话和轮次可用唯一短 ID。已知 ID 时可跨目录查询。示例
  %(prog)s dirs
  %(prog)s sessions --query Prefill 单层 --all-dirs
  %(prog)s sessions a1b2c3d4 e5f60718
  %(prog)s search-messages "KV Cache" QKV --any --role user
  %(prog)s turns a1b2c3d4 --last 3
  %(prog)s turns --around c0ffee01
  %(prog)s turn-detail c0ffee01 c0ffee02""",
    )
    if add_options:
        add_options(parser)
    commands = parser.add_subparsers(dest="command", required=True, metavar="命令")

    def command(name, help_text):
        p = commands.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
        if add_options:
            add_options(p)
        return p

    dirs = command("dirs", "列出全部工作目录，按最近活跃时间倒序，合并关联 worktree")
    dirs.add_argument("keyword", nargs="?", help="按路径片段筛选")
    sessions = command("sessions", "列出最近会话、按 ID 批量查询，或在同一会话内跨轮次搜索")
    sessions.add_argument("session", nargs="*", metavar="ID", help="会话 ID，按输入顺序去重")
    sessions.add_argument("--query", nargs="+", dest="keywords", metavar="词",
                          help="搜索标题和问答。指定日期或角色时仅搜索符合条件的消息")
    messages = command("search-messages", "在单条用户消息或最终回复内搜索。返回片段，用 turns --around 阅读上下文")
    messages.add_argument("keywords", nargs="+", metavar="词", help="多个词默认全部匹配，引号内为完整短语")
    messages.add_argument("--session", action="append", metavar="ID", help="限制会话，可重复指定")

    for p in (dirs, sessions, messages):
        limit = "默认全部" if p is dirs else "默认 20，按 ID 查询会话时默认全部"
        p.add_argument("--limit", type=positive, metavar="N", help=f"最多返回 N 条，{limit}")
        p.add_argument("--offset", type=int, default=0, metavar="N", help="跳过前 N 条，默认 0")
    for p in (sessions, messages):
        scope = p.add_mutually_exclusive_group()
        scope.add_argument("--cwd", metavar="PATH", help="工作目录（默认当前目录），合并关联 worktree")
        scope.add_argument("--all-dirs", action="store_true", help="查询全部目录")
        status = p.add_mutually_exclusive_group()
        status.add_argument("--active", action="store_true", help="仅未归档")
        status.add_argument("--archived", action="store_true", help="仅归档")
        p.epilog = "搜索按轮次首次提问时间筛选，无提问的独立回复按轮次开始时间。"
        if p is sessions:
            p.epilog += "普通列表按会话更新时间筛选。"
        p.add_argument("--start", type=date.fromisoformat, metavar="日期", help="起始日 YYYY-MM-DD（含）")
        p.add_argument("--end", type=date.fromisoformat, metavar="日期", help="截止日 YYYY-MM-DD（含），按本地时间")
        p.add_argument("--role", choices=("user", "assistant", "all"), help="搜索角色，默认双方。用户仅匹配本人输入")
        p.add_argument("--any", action="store_true", help="匹配任意关键词，默认全部")
        p.add_argument("--exact", action="store_true", help="匹配英文及数字边界，中文仍按子串匹配")
        p.add_argument("--sort", choices=("relevance", "time"), help="搜索按相关性（默认）或命中时间倒序")
        p.add_argument("--exclude-session", action="append", default=[], metavar="ID", help="排除会话，可重复指定")

    turns = command("turns", "按顺序阅读完整问答。默认每个会话最近 10 轮，不含工具。独立回复的 question 为 null")
    turns.add_argument("session", nargs="*", metavar="ID", help="一个或多个会话 ID")
    window = turns.add_mutually_exclusive_group()
    window.add_argument("--last", type=positive, metavar="N", help="每个会话最后 N 轮")
    window.add_argument("--all", action="store_true", help="读取每个会话全部问答")
    window.add_argument("--around", metavar="轮次ID", help="读取目标轮次及其前后各两轮")
    turns.add_argument("--before", type=int, metavar="N", help="目标之前的轮数，可为 0")
    turns.add_argument("--after", type=int, metavar="N", help="目标之后的轮数，可为 0")
    turns.add_argument("--from", dest="first", type=positive, metavar="N", help="起始轮号（从 1 开始）")
    turns.add_argument("--to", dest="last_no", type=positive, metavar="N", help="结束轮号（含）")

    detail = command("turn-detail", "按轮次 ID 查完整交互和工具结果，排除内部推理。原始记录可能包含敏感内容")
    detail.add_argument("ids", nargs="+", metavar="ID", help="一个或多个轮次 ID，按输入顺序去重")

    a = parser.parse_args(argv)
    if getattr(a, "offset", 0) < 0:
        parser.error("--offset 不能为负")
    if a.command in ("sessions", "search-messages"):
        if a.start and a.end and a.start > a.end:
            parser.error("--start 不能晚于 --end")
        if a.command == "sessions":
            if a.session and a.keywords:
                parser.error("按会话 ID 查询不能与 --query 同用")
            if not a.keywords and (a.role or a.any or a.exact or a.sort or a.exclude_session):
                parser.error("会话搜索选项需要搭配 --query")
        if a.keywords and any(not k.strip() for k in a.keywords):
            parser.error("关键词不能为空")
        if a.limit is None and (a.command == "search-messages" or not a.session):
            a.limit = 20
        if not a.session and not a.all_dirs and a.cwd is None:
            a.cwd = "."
        if a.cwd is not None:
            a.cwd = os.path.abspath(os.path.expanduser(a.cwd))
    if a.command == "turns":
        if bool(a.session) == bool(a.around):
            parser.error("请指定会话 ID 或 --around 轮次ID，二选一")
        if (a.first or a.last_no) and (a.last or a.all or a.around):
            parser.error("--from / --to 不能与 --last、--all 或 --around 同用")
        if a.first and a.last_no and a.first > a.last_no:
            parser.error("--from 不能大于 --to")
        for n in (a.before, a.after):
            if n is not None and (not a.around or n < 0):
                parser.error("--before / --after 仅用于 --around，轮数至少为 0")
        if a.before is None:
            a.before = 2
        if a.after is None:
            a.after = 2
        if not (a.around or a.first or a.last_no or a.all or a.last):
            a.last = 10
    return a


def page(rows, a):
    start = a.offset
    data = rows[start:start + a.limit] if a.limit else rows[start:]
    return dict(total=len(rows), returned=len(data), truncated=start + len(data) < len(rows), data=data)


def query_db(path, query):
    """先正常读取 WAL。只有只读打开失败、无日志且文件稳定时才单读主库。"""
    if not path.is_file():
        raise ValueError(f"找不到 {path}，请检查 CODEX_HOME 或 CODEX_SQLITE_HOME")

    def read(options=""):
        uri = path.as_uri() + "?mode=ro" + options
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("BEGIN")
            return query(db)

    def standalone_version():
        stat = path.stat()
        if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-journal")):
            return None
        return stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    try:
        try:
            return read()
        except sqlite3.OperationalError as error:
            if "unable to open database file" not in str(error):
                raise
        # macOS 在 WAL 被清理后可能直到第一次 SELECT 才报 SQLITE_CANTOPEN。
        before = standalone_version()
        if before is not None:
            result = read("&immutable=1")
            if standalone_version() == before:
                return result
        # 查询中途 Codex 重新打开了库，丢弃刚才的结果，再按正常模式读取。
        return read()
    except sqlite3.Error as exc:
        raise ValueError(f"{path}：{getattr(exc, 'sqlite_errorname', 'SQLite')} {exc}") from exc


def stamp(seconds):
    return datetime.fromtimestamp(seconds).isoformat(sep=" ", timespec="seconds")


def in_range(a, time):
    day = date.fromisoformat(time[:10])
    return (not a.start or a.start <= day) and (not a.end or day <= a.end)


def resolve(prefix, choices, label):
    key = prefix.lower()
    if key in choices:
        return key
    if not re.fullmatch(r"[0-9a-f-]{8,36}", key):
        raise ValueError(f"{label}请使用完整 ID 或至少 8 位的唯一前缀")
    found = [x for x in choices if x.startswith(key)]
    if not found:
        raise ValueError(f"找不到{label} {prefix}")
    if len(found) > 1:
        raise ValueError(f"{label}前缀 {prefix} 不唯一，请用更长的 ID，例如 {'、'.join(found[:3])}")
    return found[0]


def short_ids(ids):
    """按全部可寻址记录消歧，短 ID 在筛选及分页之后仍可直接回查。"""
    ids = list(ids)
    sizes = (8, 13, 18, 23)
    counts = Counter(i[:n] for i in ids for n in sizes if n < len(i))
    return {i: next((i[:n] for n in sizes if n < len(i) and counts[i[:n]] == 1), i) for i in ids}


def catalog(db):
    rows = db.execute("""
        SELECT id, coalesce(nullif(name,''),title) AS title, cwd, archived, created_at, updated_at,
               rollout_path, git_origin_url, source LIKE '%subagent%' AS child
        FROM threads WHERE source NOT LIKE '%guardian%'
        ORDER BY updated_at DESC, id
    """)
    return {r["id"]: dict(r, created=stamp(r["created_at"]), updated=stamp(r["updated_at"])) for r in rows}


def git_main_dir(cwd):
    """Git linked worktree 的 .git 文件指向主目录的 .git/worktrees/<名字>。"""
    marker = Path(cwd) / ".git"
    try:
        if not marker.is_file():
            return None
        with marker.open(encoding="utf-8") as f:
            line = f.readline(4096).strip()
        if line.startswith("gitdir: "):
            gitdir = Path(os.path.abspath(marker.parent / line[8:]))
            if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
                return str(gitdir.parents[2])
    except (OSError, UnicodeError):
        pass
    return None


def worktree_aliases(threads, home):
    roots = {home / "worktrees", Path.home() / ".codex-workspaces/worktrees"}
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


def directories(threads, keyword):
    groups = {}
    for t in threads.values():  # catalog 按更新时间倒序，首条即该目录最近活跃时间
        cwd = t["cwd"]
        if keyword and keyword.casefold() not in cwd.casefold():
            continue
        group = groups.setdefault(cwd, dict(cwd=cwd, updated=t["updated"], total=0, active=0, archived=0))
        group["archived" if t["archived"] else "active"] += 1
        group["total"] += 1
    return list(groups.values())


def select_ids(ids, threads):
    return dict.fromkeys(resolve(s, threads, "会话") for s in ids)


def selected(a, threads, home):
    public = {k: t for k, t in threads.items() if not t["child"]}
    aliases = worktree_aliases(public, home)
    for t in public.values():
        t["cwd"] = aliases.get(t["cwd"], t["cwd"])
    if a.command == "dirs":
        return directories(public, a.keyword)
    if a.cwd:
        a.cwd = aliases.get(a.cwd) or git_main_dir(a.cwd) or a.cwd
    excluded = select_ids(a.exclude_session, threads)
    ids = select_ids(a.session, threads) if a.session else public
    return [threads[sid] for sid in ids
            if sid not in excluded
            and (not a.cwd or threads[sid]["cwd"] == a.cwd)
            and (not a.active or not threads[sid]["archived"])
            and (not a.archived or threads[sid]["archived"])
            and (a.keywords or in_range(a, threads[sid]["updated"]))]


def session_row(t, sid):
    return dict(session_id=sid, title=t["title"], cwd=t["cwd"],
                created=t["created"], updated=t["updated"], archived=bool(t["archived"]))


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


class History:
    """按需读取分段头；ID 索引只读轮次主键，不扫描工具正文。"""

    def __init__(self, db, home, threads, session_ids):
        self.db = db
        self.home = home
        self.threads = threads
        self.session_ids = session_ids
        self.locations = defaultdict(list)
        for rid, uid in db.execute("SELECT thread_id, turn_id FROM thread_turns"):
            self.locations[uid].append(rid)
        self.turn_ids = short_ids(self.locations)
        self.chains = {}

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

    def reference(self, rid, uid):
        short = self.turn_ids[uid]
        records = self.locations[uid]
        if len(records) == 1:
            return short
        return short_ids(records)[rid] + ":" + short

    def target(self, value):
        prefix, sep, uid = value.rpartition(":")
        uid = resolve(uid, self.locations, "轮次")
        records = self.locations[uid]
        if not sep and len(records) > 1:
            refs = "、".join(self.reference(r, uid) for r in records)
            raise ValueError(f"轮次存在于多份记录，请指定其中一个 ID：{refs}")
        rid = resolve(prefix, records, "记录") if sep else records[0]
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
            raise ValueError(f"轮次 {value} 不属于可读的当前会话分支")
        return t["id"], rid, uid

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


class Message(NamedTuple):
    id: str
    time_ms: int
    text: str


class Turn(NamedTuple):
    ref: str
    number: int
    ms: int
    status: str
    prompts: list
    answer: Optional[Message]


def dialogs(history, t, *, search=False, role=None):
    """按轮次首次提问时间归组，含中途追问。仅通过最终回复的主键读取模型输出。"""
    sql = "SELECT t.turn_id, t.status, t.started_at"
    if role != "user":
        sql += """, a.item_id, a.item_json FROM thread_turns t LEFT JOIN thread_items a
                     ON a.thread_id=t.thread_id AND a.turn_id=t.turn_id
                    AND a.item_id=t.final_agent_item_id AND a.item_type='agentMessage'
                    AND (:end IS NULL OR a.rollout_ordinal < :end)"""
    else:
        sql += " FROM thread_turns t"
    sql += """ WHERE t.thread_id=:rid AND (:end IS NULL OR t.rollout_ordinal < :end)
               ORDER BY t.rollout_ordinal"""
    number = 0
    for rid, end in history.chain(t).items():
        prompts = defaultdict(list)
        rows = history.db.execute("""
            SELECT turn_id, item_id, created_at_ms, item_json FROM thread_items
            WHERE thread_id=? AND item_type='userMessage' AND (? IS NULL OR rollout_ordinal < ?)
            ORDER BY rollout_ordinal
        """, (rid, end, end))
        for row in rows:
            text = "" if role == "assistant" else user_text(json.loads(row["item_json"]), search)
            prompts[row["turn_id"]].append(Message(row["item_id"], row["created_at_ms"], text))
        for row in history.db.execute(sql, {"end": end, "rid": rid}):
            uid = row["turn_id"]
            questions = prompts.get(uid, [])
            # 自动化等轮次可能从工具事件开始。独立保留最终回复，避免与上一轮提问误配。
            body = None
            if role != "user" and row["item_json"]:
                body = json.loads(row["item_json"]).get("text") or ""
            if not questions and not body and not t["child"]:
                continue
            number += 1
            ms = questions[0].time_ms if questions else row["started_at"] * 1000
            answer = None
            if body is not None:
                answer = Message(row["item_id"], ms, body)
            yield Turn(history.reference(rid, uid), number, ms, row["status"], questions, answer)


def read_turns(history, a):
    if a.around:
        sid, rid, uid = history.target(a.around)
        ids = [sid]
        anchor = history.reference(rid, uid)
    else:
        ids = select_ids(a.session, history.threads)
    data, total = [], 0
    for sid in ids:
        turns = list(dialogs(history, history.threads[sid]))
        total += len(turns)
        if a.around:
            index = next((i for i, turn in enumerate(turns) if turn.ref == anchor), None)
            if index is None:
                raise ValueError(f"轮次 {a.around} 不在当前会话的可读问答中")
            window = turns[max(0, index-a.before):index+a.after+1]
        elif a.last:
            window = turns[-a.last:]
        else:
            window = turns[(a.first or 1)-1:a.last_no]
        if not turns:
            print(f"会话 {history.session_ids[sid]} 没有独立可读的问答。", file=sys.stderr)
        for turn in window:
            data.append(dict(turn_id=turn.ref, session_id=history.session_ids[sid], number=turn.number,
                             time=stamp(turn.ms / 1000), question="\n".join(m.text for m in turn.prompts) or None,
                             answer=turn.answer.text if turn.answer else None, status=turn.status))
    return dict(total=total, returned=len(data), truncated=len(data) < total, data=data)


def literal(word, exact):
    pattern = re.escape(word)
    if exact and word[0].isascii() and word[0].isalnum():
        pattern = r"(?<![a-zA-Z0-9])" + pattern
    if exact and word[-1].isascii() and word[-1].isalnum():
        pattern += r"(?![a-zA-Z0-9])"
    return pattern


def closest(points, count, preview=False):
    """按位置扫描，保留覆盖全部词的最短区间，以及预览长度内容纳最多词的区间。"""
    latest, best = {}, {}
    distance = float("inf")
    center, density = 0, (0, 0)
    for pos, key, value in points:
        latest[key] = (pos, value)
        if len(latest) == count:
            span = pos - min(p[0] for p in latest.values())
            if span <= distance:
                distance, best = span, latest.copy()
        if preview:
            nearby = [p for p, _ in latest.values() if pos - p <= 150]
            score = len(nearby), min(nearby) - pos
            if score > density:
                density, center = score, (pos + min(nearby)) // 2
    return distance, best, center


class Match(NamedTuple):
    keys: tuple
    phrase: bool
    distance: int
    center: int


class Matcher:
    def __init__(self, a):
        distinct = {}
        for word in a.keywords:
            distinct.setdefault(word.casefold(), word)
        self.words = list(distinct.values())
        self.patterns = [re.compile(literal(k, a.exact), re.I) for k in self.words]
        self.phrase = re.compile(r"\s*".join(p.pattern for p in self.patterns), re.I)
        self.minimum = 1 if a.any else len(self.words)
        self.by_session = a.command == "sessions"

    def find(self, text):
        hits = {}
        for i, pattern in enumerate(self.patterns):
            m = pattern.search(text)
            if m:
                hits[i] = m
            elif not self.by_session and self.minimum > 1:
                return None
        if not hits:
            return None
        keys = tuple(hits)
        if len(keys) == 1:
            m = hits[keys[0]]
            return Match(keys, False, 0, (m.start() + m.end()) // 2)
        phrase = len(keys) == len(self.words) and self.phrase.search(text)
        if phrase:
            return Match(keys, True, 0, (phrase.start() + phrase.end()) // 2)
        points = sorted(((m.start() + m.end()) // 2, k, None)
                        for k in keys for m in self.patterns[k].finditer(text))
        distance, _, center = closest(points, len(keys), preview=not self.by_session)
        return Match(keys, False, distance, center)


def snippet(text, center, size=180):
    start = max(0, min(center - size // 2, len(text) - size))
    end = start + size
    body = " ".join(text[start:end].split())
    return ("…" if start else "") + body + ("…" if end < len(text) else "")


def session_hit(matcher, t, sid, title, evidence):
    # 每个关键词选一个命中轮次。优先同一条消息，其次选相距最近的几轮。
    body_keys = {k for _, m in evidence for k in m.keys}
    keys = body_keys.union(title.keys if title else ())
    if len(keys) < matcher.minimum:
        return None
    references = {}
    gap = 0
    if evidence:
        best_turn, best = max(evidence, key=lambda pair: (
            len(pair[1].keys), pair[1].phrase, -pair[1].distance, pair[0].ms))
        if len(best.keys) == len(body_keys):
            references = dict.fromkeys(body_keys, best_turn.ref)
        else:
            points = ((turn.number, k, turn.ref) for turn, m in evidence for k in m.keys)
            gap, group, _ = closest(points, len(body_keys))
            references = {k: ref for k, (_, ref) in group.items()}
        ms = max(turn.ms for turn, _ in evidence)
    else:
        best, ms = title, t["updated_at"] * 1000
    row = session_row(t, sid)
    row["matches"] = [dict(keyword=matcher.words[k], turn_id=references.get(k)) for k in sorted(keys)]
    features = (best.phrase or bool(title and title.phrase), len(best.keys),
                len(title.keys) if title else 0, -gap, -best.distance)
    return keys, features, ms, row


def search(history, a, threads):
    matcher = Matcher(a)
    hits = []
    for t in threads:
        sid = history.session_ids[t["id"]]
        title, evidence = None, []
        if matcher.by_session and not (a.start or a.end or a.role):
            title = matcher.find(t["title"])
        for turn in dialogs(history, t, search=True, role=a.role):
            if (a.start or a.end) and not in_range(a, stamp(turn.ms / 1000)):
                continue
            messages = [] if a.role == "assistant" else [("user", m) for m in turn.prompts]
            if turn.answer:
                messages.append(("assistant", turn.answer))
            for role, msg in messages:
                match = matcher.find(msg.text)
                if not match:
                    continue
                if matcher.by_session:
                    evidence.append((turn, match))
                else:
                    row = dict(turn_id=turn.ref, message_id=msg.id, session_id=sid, role=role,
                               snippet=snippet(msg.text, match.center), time=stamp(turn.ms / 1000))
                    hits.append((match.keys, (match.phrase, -match.distance), turn.ms, row))
        if matcher.by_session:
            hit = session_hit(matcher, t, sid, title, evidence)
            if hit:
                hits.append(hit)

    if a.sort == "time":
        hits.sort(key=lambda hit: hit[2], reverse=True)
    else:
        frequencies = Counter(k for keys, *_ in hits for k in keys)

        def rank(hit):
            keys, features, ms, _ = hit
            rarity = sum(1 / frequencies[k] for k in keys)
            return len(keys), features, rarity, ms

        hits.sort(key=rank, reverse=True)
    return page([hit[-1] for hit in hits], a)


def run(a):
    home = Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser().absolute()
    root = Path(os.environ.get("CODEX_SQLITE_HOME") or home).expanduser().resolve()
    threads = query_db(root / "state_5.sqlite", catalog)
    session_ids = short_ids(threads)
    if a.command in ("dirs", "sessions", "search-messages"):
        scoped = selected(a, threads, home)
        if a.command == "dirs":
            return page(scoped, a)
        if not a.keywords:
            return page([session_row(t, session_ids[t["id"]]) for t in scoped], a)
        if not scoped:
            return page([], a)

    def read(db):
        history = History(db, home, threads, session_ids)
        if a.command == "turn-detail":
            targets = dict.fromkeys(history.target(value) for value in a.ids)
            rows = [history.detail(*target) for target in targets]
            return dict(total=len(rows), returned=len(rows), truncated=False, data=rows)
        if a.command == "turns":
            return read_turns(history, a)
        return search(history, a, scoped)

    return query_db(root / "thread_history_1.sqlite", read)


def cli(add_options=None, output=None):
    try:
        a = arguments(add_options)
        result = run(a)
        if output:
            result = output(a, result)
        if result is not None:
            print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    except BrokenPipeError:
        return 0
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"查询失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(cli())
