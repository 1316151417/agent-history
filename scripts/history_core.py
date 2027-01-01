"""命令行契约、只读 SQLite 访问、会话筛选与跨来源检索。"""

import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack, closing, contextmanager
from datetime import date, datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from typing import NamedTuple, Optional


AGENTS = ("codex", "zpi")
CONFIG = Path.home() / ".agent-history" / "config.json"


def configured_agents():
    try:
        config = json.loads(CONFIG.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ["codex"]
    except ValueError as exc:
        raise ValueError(f"{CONFIG} 不是有效的 JSON：{exc}") from exc
    names = config.get("agents") if isinstance(config, dict) else None
    if not isinstance(names, list) or not names or any(s not in AGENTS for s in names):
        raise ValueError(f"{CONFIG} 的 agents 必须是非空数组，可选 codex、zpi")
    return list(dict.fromkeys(names))


def positive(value):
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("请使用正整数")
    return n


def arguments(description, add_options=None, argv=None):
    parser = argparse.ArgumentParser(
        description=description, allow_abbrev=False,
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


class RetryRead(Exception):
    """查询中途主文件发生变化，重新获取一致的只读视图。"""


@contextmanager
def database(path):
    """先正常读取 WAL。只有只读打开失败、无日志且文件稳定时才单读主库。"""
    if not path.is_file():
        raise FileNotFoundError(f"找不到历史数据库 {path}")

    def version():
        stat = path.stat()
        if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-journal")):
            return None
        return stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    with ExitStack() as stack:
        def connect(options=""):
            uri = path.as_uri() + "?mode=ro" + options
            db = stack.enter_context(closing(sqlite3.connect(uri, uri=True, timeout=5)))
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("BEGIN")
            # macOS 有时直到第一次实际读取才会触发 SQLITE_CANTOPEN。
            db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            return db

        before = None
        try:
            db = connect()
        except sqlite3.OperationalError as exc:
            if "unable to open database file" not in str(exc):
                raise
            before = version()
            db = connect("&immutable=1" if before is not None else "")
        yield db
        if before is not None and version() != before:
            raise RetryRead()


def consistent_read(operation):
    for attempt in range(2):
        try:
            with ExitStack() as stack:
                return operation(stack)
        except RetryRead:
            if attempt:
                raise ValueError("查询期间数据库反复变化，请重试") from None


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


def query_db(path, query):
    try:
        return consistent_read(lambda stack: query(stack.enter_context(database(path))))
    except sqlite3.Error as exc:
        raise ValueError(f"{path}：{getattr(exc, 'sqlite_errorname', 'SQLite')} {exc}") from exc


def needs_turns(a):
    return a.command in ("turns", "turn-detail", "search-messages") or bool(getattr(a, "keywords", None))


class History:
    """具体来源提供会话、轮次位置、问答和详情。短 ID 在所有已启用来源内分配。"""

    def __init__(self):
        self.threads = {}
        self.aliases = {}
        self.locations = defaultdict(list)

    def reference(self, rid, uid):
        short = self.turn_ids[uid]
        records = self.locations[uid]
        if len(records) > 1:
            short = short_ids(records)[rid] + ":" + short
        return self.name + ":" + short if uid in self.shared_turns else short

    def session_for(self, rid, uid):
        return rid


class Ids:
    def __init__(self, histories, turns=False):
        self.owners = defaultdict(list)
        for h in histories:
            for key in (h.locations if turns else h.threads):
                self.owners[key].append(h)
        ids = short_ids(self.owners)
        duplicates = {k for k, owners in self.owners.items() if len(owners) > 1}
        for h in histories:
            if turns:
                h.turn_ids = ids
                h.shared_turns = duplicates
            else:
                h.session_ids = {k: (h.name + ":" if k in duplicates else "") + ids[k] for k in h.threads}

    def resolve(self, value, turn=False):
        label = "轮次" if turn else "会话"
        agent, separator, rest = value.partition(":")
        if agent not in AGENTS or not separator:
            agent, rest = None, value
        record, _, key = rest.rpartition(":") if turn else ("", "", rest)
        choices = self.owners
        if agent:
            choices = {k: v for k, v in choices.items() if any(h.name == agent for h in v)}
        uid = resolve(key, choices, label)
        owners = [h for h in choices[uid] if not agent or h.name == agent]
        if len(owners) != 1:
            raise ValueError(f"{label} ID 跨来源重复，请加 codex: 或 zpi: 前缀")
        h = owners[0]
        if not turn:
            return h, uid
        records = h.locations[uid]
        if not record and len(records) > 1:
            refs = "、".join(h.reference(r, uid) for r in records)
            raise ValueError(f"轮次存在于多份记录，请指定其中一个 ID：{refs}")
        rid = resolve(record, records, "记录") if record else records[0]
        return h, h.session_for(rid, uid), rid, uid


def directories(threads, keyword, multi):
    groups = {}
    for h, t in threads:
        cwd = t["cwd"]
        if keyword and keyword.casefold() not in cwd.casefold():
            continue
        group = groups.setdefault(cwd, dict(cwd=cwd, updated=t["updated"], total=0, active=0, archived=0))
        group["archived" if t["archived"] else "active"] += 1
        group["total"] += 1
        if multi:
            counts = group.setdefault("by_agent", {})
            counts[h.name] = counts.get(h.name, 0) + 1
    return list(groups.values())


def selected(a, histories, ids):
    aliases = {}
    for h in histories:
        aliases.update(h.aliases)
    for h in histories:
        for t in h.threads.values():
            t["cwd"] = aliases.get(t["cwd"], t["cwd"])
    cwd = getattr(a, "cwd", None)
    if cwd:
        cwd = aliases.get(cwd) or git_main_dir(cwd) or cwd
    if getattr(a, "session", None):
        candidates = [(h, h.threads[sid]) for h, sid in dict.fromkeys(ids.resolve(s) for s in a.session)]
    else:
        candidates = [(h, t) for h in histories for t in h.threads.values() if not t["child"]]
        candidates.sort(key=lambda item: (-item[1]["updated_at"], item[0].name, item[1]["id"]))
    if a.command == "dirs":
        return candidates
    excluded = {ids.resolve(s) for s in a.exclude_session}
    return [(h, t) for h, t in candidates
            if (h, t["id"]) not in excluded
            and (not cwd or t["cwd"] == cwd)
            and (not a.active or not t["archived"])
            and (not a.archived or t["archived"])
            and (a.keywords or in_range(a, t["updated"]))]


def session_row(t, sid):
    return dict(session_id=sid, title=t["title"], cwd=t["cwd"],
                created=t["created"], updated=t["updated"], archived=bool(t["archived"]))


def mark(row, history, multi):
    if multi:
        row["agent"] = history.name
    return row


def read_turns(a, sessions, turn_ids, multi):
    if a.around:
        history, sid, rid, uid = turn_ids.resolve(a.around, turn=True)
        ids = [(history, sid)]
        anchor = history.reference(rid, uid)
    else:
        ids = dict.fromkeys(sessions.resolve(s) for s in a.session)
    data, total = [], 0
    for history, sid in ids:
        turns = list(history.dialogs(history.threads[sid]))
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
            row = dict(turn_id=turn.ref, session_id=history.session_ids[sid], number=turn.number,
                       time=stamp(turn.ms / 1000), question="\n".join(m.text for m in turn.prompts) or None,
                       answer=turn.answer.text if turn.answer else None, status=turn.status)
            data.append(mark(row, history, multi))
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


def search(a, threads, multi):
    matcher = Matcher(a)
    hits = []
    for history, t in threads:
        sid = history.session_ids[t["id"]]
        title, evidence = None, []
        if matcher.by_session and not (a.start or a.end or a.role):
            title = matcher.find(t["title"])
        for turn in history.dialogs(t, search=True, role=a.role):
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
                    hits.append((match.keys, (match.phrase, -match.distance), turn.ms, mark(row, history, multi)))
        if matcher.by_session:
            hit = session_hit(matcher, t, sid, title, evidence)
            if hit:
                mark(hit[-1], history, multi)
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


def execute(a, histories, multi):
    sessions = Ids(histories)
    if a.command in ("dirs", "sessions", "search-messages"):
        scoped = selected(a, histories, sessions)
        if a.command == "dirs":
            return page(directories(scoped, a.keyword, multi), a)
        if not a.keywords:
            return page([mark(session_row(t, h.session_ids[t["id"]]), h, multi) for h, t in scoped], a)

    turn_ids = Ids(histories, turns=True)
    if a.command == "turn-detail":
        targets = dict.fromkeys(turn_ids.resolve(value, turn=True) for value in a.ids)
        rows = [mark(h.detail(sid, rid, uid), h, multi) for h, sid, rid, uid in targets]
        return dict(total=len(rows), returned=len(rows), truncated=False, data=rows)
    if a.command == "turns":
        return read_turns(a, sessions, turn_ids, multi)
    return search(a, scoped, multi)


def run(a, sources):
    def read(stack):
        histories, errors = [], {}
        for source in sources:
            try:
                histories.append(source(stack, a))
            except (OSError, ValueError, sqlite3.Error) as exc:
                if len(sources) == 1:
                    raise
                errors[source.name] = str(exc)
        if not histories:
            raise ValueError("，".join(f"{k}：{v}" for k, v in errors.items()))
        result = execute(a, histories, len(sources) > 1)
        if errors:
            result["errors"] = errors
            for name, msg in errors.items():
                print(f"警告：未包含 {name}，{msg}", file=sys.stderr)
        return result
    return consistent_read(read)


def cli(description, get_sources, add_options=None, output=None):
    try:
        a = arguments(description, add_options)
        sources = get_sources()
        result = run(a, sources)
        if output:
            result = output(a, result, [s.name for s in sources])
        if result is not None:
            print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    except BrokenPipeError:
        return 0
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"查询失败：{exc}", file=sys.stderr)
        return 1
    return 0
