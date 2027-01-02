#!/usr/bin/env python3
"""只读检索本机 Hermes 各 Profile 的可见会话和问答。仅输出 JSON。"""

from collections import defaultdict
from dataclasses import dataclass, field
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

from history_core import History, Message, cli, database, git_main_dir, needs_turns, stamp


def profile_paths():
    """只列默认库及 profiles 下的有效命名库。显式指定命名目录时不越过其边界。"""
    override = os.path.expandvars(os.environ.get("HERMES_HOME", "").strip())
    suffix = os.environ.get("HERMES_DATA_DIR_SUFFIX", "")
    if override:
        home = Path(override).expanduser().absolute()
    elif sys.platform == "win32":
        home = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / ("hermes" + suffix)
    else:
        home = Path.home() / (".hermes" + suffix)

    def live(folder):
        return (folder.name != "default" and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", folder.name)
                and not (folder.parent / ".deleted" / folder.name).exists())

    if home.parent.name == "profiles":
        if not live(home):
            raise ValueError(f"Hermes Profile 不可用：{home.name}")
        yield home.name, home / "state.db"
        return
    default = home / "state.db"
    if default.is_file():
        yield "default", default
    profiles = home / "profiles"
    if profiles.is_dir():
        # 真实目录优先，新增一个字母顺序更早的软链接不应改变 Profile 或短 ID。
        def order(folder):
            return folder.is_symlink() or (folder / "state.db").is_symlink(), folder.name

        for folder in sorted(profiles.iterdir(), key=order):
            path = folder / "state.db"
            if live(folder) and path.is_file():
                yield folder.name, path


def stable_id(*parts):
    # 用原始身份而非标题、时间或数据库绝对路径定位。统一入口按需缩短并消歧。
    return sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()[:32]


def decode(value, fallback):
    try:
        return json.loads(value) if value else fallback
    except (ValueError, TypeError):
        return fallback


def columns(db, table, required):
    available = {r["name"] for r in db.execute(f"PRAGMA table_info({table})")}
    missing = set(required) - available
    if missing:
        raise ValueError(f"Hermes {table} 缺少字段 {'、'.join(sorted(missing))}")
    return available


def select_fields(available, names):
    return ", ".join(n if n in available else f"NULL AS {n}" for n in names.split())


def catalog(db, profile, message_fields):
    available = columns(db, "sessions", ("id", "source", "started_at"))
    fields = select_fields(available, "id source title cwd git_repo_root started_at last_activity_at ended_at "
                           "end_reason parent_session_id model_config chat_type archived hidden")
    rows = {}
    for row in db.execute(f"SELECT {fields} FROM sessions ORDER BY started_at, id"):
        if row["hidden"]:
            continue
        t = dict(row)
        config = decode(t.pop("model_config"), {})
        parent = t["parent_session_id"]
        t["branch"] = None
        if parent and isinstance(config, dict):
            t["branch"] = next((k for k in ("_branched_from", "_delegate_from", "_reset_from")
                                if config.get(k) == parent), None)
        rows[t["id"]] = t

    # Hermes 只把 compression 的第一个实际延续段接在父会话后。重置、分叉和委派各有独立记录。
    follows = {}
    for child in rows.values():
        parent = rows.get(child["parent_session_id"])
        if (parent and parent["end_reason"] == "compression" and not child["branch"]
                and child["source"] not in ("subagent", "tool") and parent["source"] != "subagent"):
            follows.setdefault(parent["id"], child["id"])
    continuations = set(follows.values())
    by_segment, threads = {}, {}
    # last_activity_at 可能只记到提问时。用 (session_id, timestamp) 索引读最新可见时间，
    # 同时排除空会话和只剩回退记录的会话，目录列表不加载消息正文。
    visible = "1"
    if "active" in message_fields:
        visible = "active=1 OR compacted=1" if "compacted" in message_fields else "active=1"
    latest_sql = f"""SELECT timestamp FROM messages WHERE session_id=? AND ({visible})
                     AND role IN ('user','assistant','tool') ORDER BY timestamp DESC LIMIT 1"""
    for native_id, root in rows.items():
        if native_id in continuations:
            continue
        sid = stable_id("hermes", profile, native_id)
        chain = []
        key = native_id
        while key is not None:
            if key in by_segment:
                raise ValueError("Hermes 压缩链存在重复记录")
            chain.append(rows[key])
            by_segment[key] = sid
            key = follows.get(key)
        latest = chain[-1]
        segments = [t["id"] for t in chain]
        last_rows = [db.execute(latest_sql, (k,)).fetchone() for k in segments]
        if not any(last_rows):
            continue
        updated = max(max(t["last_activity_at"] or t["started_at"] for t in chain),
                      max(r[0] for r in last_rows if r))
        paths = ((t[k] or "").strip() for t in reversed(chain) for k in ("git_repo_root", "cwd"))
        cwd = next(filter(None, paths), None)
        title = next((t["title"] for t in reversed(chain) if t["title"]), "")
        channel = dict(source=latest["source"])
        if latest["chat_type"]:
            channel["chat_type"] = latest["chat_type"]
        worker = root["source"] == "subagent" or root["branch"] == "_delegate_from"
        threads[sid] = dict(id=sid, native_id=native_id, profile=profile, channel=channel,
                            title=title, cwd=cwd,
                            created=stamp(root["started_at"]), created_at=root["started_at"],
                            updated=stamp(updated), updated_at=updated, archived=bool(latest["archived"]),
                            type="subagent" if worker else "main", parent_id=None, segments=segments,
                            fork=root["branch"] == "_branched_from")
    if len(by_segment) != len(rows):
        raise ValueError("Hermes 压缩链成环")
    for t in threads.values():
        # 仅显式分叉共享轮次身份。不同渠道、Profile 和 reset 即使碰巧使用相同 UID 也各自独立。
        family = t
        seen = set()
        while family["fork"]:
            if family["id"] in seen:
                raise ValueError("Hermes 分叉关系成环")
            seen.add(family["id"])
            parent = rows[family["native_id"]]["parent_session_id"]
            ancestor = threads.get(by_segment.get(parent))
            if not ancestor:
                break
            family = ancestor
        t["family"] = family["id"]
    return threads


# Hermes 的 display_kind / presentation 比文字特征可靠。仅为旧消息识别已知的系统提示。
NOTICES = {"internal_notification", "async_delegation_complete", "process_complete"}
NUDGES = (
    "[System: Your previous response contained only internal reasoning and never produced",
    "[System: Your previous response was truncated by the output length limit.",
    "[System: The previous response was cut off by a network error mid-stream",
    "[System: Your previous message ended the turn with a fragment",
    "[System: Continue now. Execute the required tool calls",
    "[System: Your previous tool call ",
    "[System: The active model for this chat has changed to ",
    "[System note: the language server reported problems in files you edited this turn,",
    "Continue from the compressed conversation context above. This marker exists because",
    "You just executed tool calls but returned an empty response. Please process",
    "Your previous turn indicated a tool call but none was included. Do not narrate",
    "You've reached the maximum number of tool-calling iterations allowed. Please provide",
)
SUMMARY_START = ("[CONTEXT COMPACTION — REFERENCE ONLY]", "[CONTEXT SUMMARY]:")
SUMMARY_END = "--- END OF CONTEXT SUMMARY — respond to the message below, not the summary above ---"
SUMMARY_AFTER = "[END OF PRIOR CONTEXT — COMPACTION SUMMARY BELOW]"
PRIOR = "[PRIOR CONTEXT — for reference only; not a new message]"
REPLY = re.compile(r'^\[Replying to(?: your previous message| an earlier scheduled cron delivery \([^\n)]*\))?'
                   r': ".*?"\]\r?\n\r?\n', re.S)
STEER = re.compile(r"\[OUT-OF-BAND USER MESSAGE[^\]\n]*\]\s*(.*?)\[/OUT-OF-BAND USER MESSAGE\]", re.S)
TIME_PREFIX = re.compile(r"^(?:\[(?:[A-Z][a-z]{2} )?\d{4}-\d\d-\d\d[T ][^\]\n]+\]\s*)+")


def body_text(value):
    if not value:
        return ""
    if value.startswith("\x00json:"):
        parts = decode(value[6:], [])
        if not isinstance(parts, list):
            parts = [parts]
        texts = []
        for part in parts:
            if isinstance(part, str):
                texts.append(part)
            elif isinstance(part, dict) and part.get("type") in ("text", "input_text", "output_text", None):
                text = part.get("text", part.get("content"))
                if isinstance(text, str):
                    texts.append(text)
        return "\n".join(texts)
    return value


def unwrapped(text, summary):
    if not summary and not text.startswith(SUMMARY_START) and SUMMARY_AFTER not in text:
        return text
    if SUMMARY_AFTER in text:
        before, after = text.split(SUMMARY_AFTER, 1)
        if summary or after.lstrip().startswith(SUMMARY_START):
            return before.strip().removeprefix(PRIOR).strip()
        return text
    return text.partition(SUMMARY_END)[2].strip()


def classify(row):
    """返回用于划分轮次的角色。通知只作执行证据，重试标记不截断上一轮。"""
    kind, meta = row["display_kind"], row["meta"]
    if row["role"] == "tool":
        return "result"
    if row["has_calls"]:
        return "call"
    text = body_text(row["content"]).strip()
    summary = row["_compressed_summary"]
    if row["role"] == "assistant":
        if kind == "hidden" or summary or text.startswith(SUMMARY_START):
            return None
        row["text"] = text
        return "assistant"
    declared = meta.get("presentation")
    if kind in NOTICES or declared == "notice":
        return "notice"
    if kind == "steer":
        match = STEER.search(text) or STEER.search(row["steer"] or "")
        if not match:
            return None
        text = match[1].strip()
    elif kind and kind not in ("hidden", "content_refused"):
        return None
    if kind == "hidden" and not (summary or text.startswith(SUMMARY_START) or SUMMARY_AFTER in text):
        return None
    if summary or declared != "user":
        text = unwrapped(text, summary)
    if not text or text.startswith("[STILL IN PROGRESS — this is the active request, restated"):
        return None
    if declared != "user":
        clean = TIME_PREFIX.sub("", text)
        if clean.startswith(NUDGES):
            return None
        if clean.startswith(("[ASYNC DELEGATION", "[IMPORTANT: Background process ",
                             "[IMPORTANT: Shell hook wake.", "Cronjob Response: ")):
            return "notice"
    ask = meta.get("typed_ask")
    row["text"] = text
    row["own"] = ask if isinstance(ask, str) else REPLY.sub("", text, count=1).strip()
    return "steer" if kind == "steer" else "user"


def visible_rows(rows):
    """按展示位置还原一条压缩链。同一 UID 采用最早时间与活跃正文，工具优先保留原始结果。"""
    slots, identities = {}, {}
    retracted = set()
    for row in rows:
        uid = row["message_uid"]
        key = (row["role"], uid or row["id"])
        gone = not row["active"] and not row["compacted"]
        # 回退合并过的消息也会撤回其早期组成部分。后续重新出现的 UID 恢复可见。
        record = retracted.add if gone else retracted.discard
        if row["absorbed_message_uids"]:
            absorbed = decode(row["absorbed_message_uids"], [])
            if isinstance(absorbed, list):
                for part in absorbed:
                    if isinstance(part, str) and part:
                        record(part)
        if uid:
            record(uid)
        identity = row["display_identity"]
        # 跨段复制可能重发 UID，此时只在明确的压缩链内用持久化展示身份关联。
        if identity:
            prior = identities.get(identity)
            if prior and prior[0] != row["session_id"]:
                key = prior[1]
            else:
                identities[identity] = (row["session_id"], key)
        if gone:
            slots.pop(key, None)
            continue
        meta = decode(row["display_metadata"], {})
        row["meta"] = meta if isinstance(meta, dict) else {}
        if row["meta"].get("model_only") or row["meta"].get("compaction_inflight_task_restatement"):
            continue
        if row["_compressed_summary"] and not row["has_calls"] and classify(row) is None:
            continue  # 纯摘要不能覆盖同 UID 的历史提问
        row["anchor"] = row["id"]
        prev = slots.get(key)
        if prev is None:
            slots[key] = row
            continue
        if prev["active"] and row["active"] and prev["session_id"] == row["session_id"]:
            # Hermes 明确保留异常的多个活跃版本，不能把两次实际输入吞掉。
            slots[(key, row["id"])] = row
            continue
        earliest = min(prev["timestamp"], row["timestamp"])
        # 同时刻的工具副本是尾部占位，保留原件。重新打时间戳的副本按 Hermes 选择活跃行。
        if row["active"] and (row["role"] != "tool" or row["timestamp"] != prev["timestamp"]):
            if row["role"] == "tool" and prev["compacted"]:
                row["original"] = prev["id"]
            row["order"] = prev["order"]
            row["anchor"] = prev["anchor"]
            slots[key] = row
        slots[key]["timestamp"] = earliest
    return sorted((r for r in slots.values() if r["message_uid"] not in retracted), key=lambda r: r["order"])


@dataclass
class Frame:
    prompts: list = field(default_factory=list)
    answer: dict = None
    items: list = field(default_factory=list)
    status: str = "incomplete"

    @property
    def anchor(self):
        return self.prompts[0] if self.prompts else self.answer

    @property
    def ms(self):
        return int(self.anchor["timestamp"] * 1000)


def split_turns(rows, legacy):
    frame = Frame()
    for row in rows:
        kind = classify(row)
        if not kind:
            continue
        if kind in ("user", "notice") and frame.items:
            if frame.anchor:
                yield frame
            frame = Frame()
        frame.items.append((kind, row))
        if kind in ("user", "steer"):
            frame.prompts.append(row)
        elif kind == "assistant":
            reason = row["finish_reason"]
            if reason in ("error", "failed"):
                frame.status = "failed"
            elif reason in ("interrupted", "aborted", "cancelled"):
                frame.status = "interrupted"
            elif (reason in ("stop", "completed", "end_turn") or (legacy and not reason)) and (
                    row["text"] and row["text"] != "(empty)" and row["display_kind"] != "commentary"):
                frame.answer = row
                frame.status = "completed"
                yield frame
                frame = Frame()
    if frame.anchor:
        yield frame


def tool_items(base, tool):
    """按 provider 调用 ID 和同 ID 出现次数还原每个独立调用的 UID。"""
    calls = decode(tool["tool_calls"], None)
    ids = decode(tool["tool_call_uids"], {})
    if not isinstance(calls, list):
        calls = [calls]
    seen = defaultdict(int)
    for i, call in enumerate(calls):
        if not isinstance(call, dict):
            yield dict(base, type="tool", tool="unknown", state={"input": None})
            continue
        func = call.get("function")
        if not isinstance(func, dict):
            func = call
        key = str(call.get("call_id") or call.get("id") or "").split("|", 1)[0].strip()
        call_uid = None
        if isinstance(ids, dict):
            call_uid = ids.get(key)
            if isinstance(call_uid, list):
                n = seen[key]
                seen[key] += 1
                call_uid = call_uid[n] if n < len(call_uid) else None
        elif isinstance(ids, list) and i < len(ids):
            call_uid = ids[i]
        yield dict(base, type="tool", tool=func.get("name"), call_uid=call_uid, call_id=key,
                   state={"input": func.get("arguments", func.get("input"))})


class Profile:
    """一个 Profile 对应一个只读事务，仅在查详情时加载工具参数和返回内容。"""

    def __init__(self, db, name, with_turns):
        self.db = db
        self.fields = columns(db, "messages", ("session_id", "id", "role", "timestamp", "content"))
        self.threads = catalog(db, name, self.fields)
        self.anchors = {}
        self.locations = defaultdict(list)
        if with_turns:
            self._index()

    def _index(self):
        # 先给可能成为轮次起点的消息编址，保证不同目录、过滤条件和批量回查中的短 ID 一致。
        self.calls = ("role='assistant' AND tool_calls IS NOT NULL AND tool_calls NOT IN ('', '[]', 'null')"
                      if "tool_calls" in self.fields else "0")
        self.boundary = f"(role='user' OR (role='assistant' AND NOT ({self.calls})))"
        fields = select_fields(self.fields, "id session_id role message_uid")
        active = "active" if "active" in self.fields else "1"
        self.active = active
        self.compacted = "compacted" if "compacted" in self.fields else "0"
        sql = f"SELECT {fields}, {active} FROM messages WHERE {self.boundary} ORDER BY id"
        segments = {k: t for t in self.threads.values() for k in t["segments"]}
        seen, live = set(), set()
        for mid, segment, role, uid, active in self.db.execute(sql):
            t = segments.get(segment)
            if not t:
                continue
            key = (segment, role, uid)
            token = uid if uid and key not in live else None
            if active:
                live.add(key)
            if token:
                anchor = stable_id("hermes-turn", t["family"], role, token)
            else:
                anchor = stable_id("hermes-row", t["id"], segment, mid)
            self.anchors[mid] = anchor
            if (t["id"], anchor) not in seen:
                self.locations[anchor].append(t["id"])
                seen.add((t["id"], anchor))

    def _rows(self, t, detail):
        fields = select_fields(self.fields, "id session_id role timestamp display_order display_identity "
                               "absorbed_message_uids message_uid display_kind display_metadata "
                               "_compressed_summary finish_reason")
        steer = ("CASE WHEN display_kind='steer' THEN api_content END"
                 if {"api_content", "display_kind"} <= self.fields else "NULL")
        scope = "role IN ('assistant','user','tool')" if detail else self.boundary
        sql = f"""SELECT {fields}, {self.active} AS active, {self.compacted} AS compacted,
                         ({self.calls}) AS has_calls, {steer} AS steer,
                         CASE WHEN {self.boundary} THEN content END AS content
                  FROM messages WHERE session_id=? AND {scope} ORDER BY id"""
        for n, segment in enumerate(t["segments"]):
            for row in self.db.execute(sql, (segment,)):
                yield dict(row, order=(n, row["display_order"] or row["id"], row["id"]))

    def frames(self, t, detail=False):
        return split_turns(visible_rows(self._rows(t, detail)), "finish_reason" not in self.fields)

    def items(self, frame):
        fields = select_fields(self.fields, "tool_calls tool_name tool_call_id tool_call_uid tool_call_uids content")
        items = []
        for kind, row in frame.items:
            base = dict(id=row["id"], message_uid=row["message_uid"], time=stamp(row["timestamp"]))
            if kind == "notice":
                items.append(dict(base, type="notification", text=body_text(row["content"])))
            elif kind in ("user", "steer"):
                items.append(dict(base, type="userMessage", text=row["text"]))
            elif kind == "assistant":
                phase = "final_answer" if row is frame.answer else "commentary"
                items.append(dict(base, type="agentMessage", text=row["text"], phase=phase))
            else:
                tool = self.db.execute(f"SELECT {fields} FROM messages WHERE id=?", (row["id"],)).fetchone()
                if kind == "result":
                    result = dict(base, type="toolResult", tool=tool["tool_name"], call_id=tool["tool_call_id"],
                                  call_uid=tool["tool_call_uid"], text=body_text(tool["content"]))
                    if "original" in row and result["text"].startswith(("[Duplicate tool output", f"[{result['tool']}]")):
                        original = self.db.execute(f"SELECT {fields} FROM messages WHERE id=?", (row["original"],)).fetchone()
                        if result["call_uid"] and original["tool_call_uid"] == result["call_uid"]:
                            result["original_text"] = body_text(original["content"])
                    items.append(result)
                    continue
                if tool["content"] and not row["_compressed_summary"]:
                    items.append(dict(base, type="agentMessage", text=body_text(tool["content"]), phase="commentary"))
                items.extend(tool_items(base, tool))
        return items


class Source(History):
    name = "hermes"

    def __init__(self, stack, args):
        super().__init__()
        self.profiles = {}
        self.detail_frames = {}
        seen = set()
        for name, path in profile_paths():
            try:
                stat = path.stat()
                identity = (stat.st_dev, stat.st_ino)
                if identity in seen:
                    continue
                db = stack.enter_context(database(path.resolve()))
                profile = Profile(db, name, needs_turns(args))
            except (OSError, ValueError, sqlite3.Error) as exc:
                self.errors[f"hermes:{name}"] = str(exc)
                continue
            seen.add(identity)
            self.profiles[name] = profile
            self.threads.update(profile.threads)
            self.locations.update(profile.locations)
        if not self.profiles:
            raise ValueError("，".join(f"{k}：{v}" for k, v in self.errors.items()) or "找不到 Hermes 的 state.db")
        if args.command not in ("turns", "turn-detail"):
            for cwd in {t["cwd"] for t in self.threads.values() if t["cwd"]}:
                parent = git_main_dir(cwd)
                if parent:
                    self.aliases[cwd] = parent

    def dialogs(self, t, *, search=False, role=None):
        profile = self.profiles[t["profile"]]
        for number, frame in enumerate(profile.frames(t), 1):
            uid = profile.anchors[frame.anchor["anchor"]]
            prompts = [Message(r["id"], int(r["timestamp"] * 1000), r["own" if search else "text"])
                       for r in frame.prompts]
            answer = frame.answer
            if answer:
                answer = Message(answer["id"], int(answer["timestamp"] * 1000), answer["text"])
            originals = None
            if search and len(self.locations[uid]) > 1:
                originals = [r["text"] for r in frame.prompts]
            yield self.turn(t["id"], uid, number, frame.ms, frame.status, prompts, answer, originals)

    def detail(self, sid, rid, uid):
        t = self.threads[sid]
        profile = self.profiles[t["profile"]]
        # 批量查详情时每个会话只划分一次。缓存限于本次只读事务，工具正文仍按指定轮次读取。
        if sid not in self.detail_frames:
            self.detail_frames[sid] = {profile.anchors[f.anchor["anchor"]]: f for f in profile.frames(t, detail=True)}
        frame = self.detail_frames[sid].get(uid)
        if not frame:
            raise ValueError(f"轮次 {uid} 不属于当前可见历史")
        return dict(turn_id=self.reference(rid, uid), session_id=self.session_ids[sid],
                    time=stamp(frame.ms / 1000), status=frame.status, duration_ms=None,
                    items=profile.items(frame), **t["channel"])


if __name__ == "__main__":
    sys.exit(cli(__doc__, lambda _: [Source]))
