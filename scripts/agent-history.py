#!/usr/bin/env python3
"""按 ~/.agent-history/config.json 检索本地历史。默认只查 Codex，返回 JSON。"""

import argparse
from importlib import import_module
from pathlib import Path
import re
import shutil
import sys
import textwrap
import unicodedata


from history_core import AGENTS, LABELS, cli, configured_agents, literal


CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def sources(args=None):
    names = configured_agents()
    selected = getattr(args, "root_agents", []) + getattr(args, "agents", [])
    disabled = set(selected).difference(names)
    if disabled:
        raise ValueError(f"未启用 {'、'.join(sorted(disabled))}，请先用 install.py 选择来源")
    return [import_module(name + "-history").Source for name in names if not selected or name in selected]


def add_options(parser, root=False):
    parser.add_argument("--agent", action="append", choices=AGENTS, default=[],
                        dest="root_agents" if root else "agents", help="限定已启用的来源，可重复指定")
    parser.add_argument("--text", action="store_true", default=argparse.SUPPRESS,
                        help="输出终端文本，工具结果仅展示预览")


def short_path(path):
    return re.sub(r"^" + re.escape(str(Path.home())) + r"(?=/|$)", "~", path)


def width(text):
    return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in text
               if not unicodedata.combining(c))


def brief(text, limit=100):
    text = " ".join(CONTROLS.sub("", str(text or "")).split())
    used = 0
    for i, c in enumerate(text):
        used += width(c)
        if used > limit:
            return text[:max(0, i-1)] + "…"
    return text


def table(header, rows, notes=None):
    values = [header, *rows]
    widths = [max(width(str(x)) for x in column) for column in zip(*values)]
    for i, row in enumerate(values):
        cells = []
        for value, size in zip(row, widths):
            text = str(value)
            padding = " " * (size - width(text))
            cells.append(padding + text if isinstance(value, int) else text + padding)
        print(CONTROLS.sub("", "  ".join(cells).rstrip()))
        if notes and i:
            print("  命中  " + notes[i-1])


def path_cell(path, size):
    if path is None:
        return "无工作目录"
    path = short_path(path)
    if width(path) > size:
        return brief(path[::-1], size)[::-1]
    return path


def channel(row):
    return brief(row.get("source"), 14) + ("·群" if row.get("chat_type") == "group" else "")


def sessions_table(rows, query, columns, multi):
    main = not rows or any(r["type"] == "main" for r in rows)
    side = any(r["type"] == "side" for r in rows)
    worker = any(r["type"] == "subagent" for r in rows)
    profiles = any("profile" in r for r in rows)
    show_profile = profiles and (not multi or columns >= 100)
    counts = main and not (columns < 100 and profiles and all("profile" in r for r in rows))
    header = ("辅助对话 ID" if side and not main and not worker else "会话 ID", "标题")
    if counts:
        header += ("辅助对话",)
    if side:
        header += ("主会话 ID",)
    if worker:
        header += ("类型",)
    path_index = len(header)
    header += ("工作目录", "最近活跃", "状态")
    if multi:
        header += ("来源",)
    if show_profile:
        header += ("Profile",)
    if profiles:
        header += ("渠道",)
    labels = {"main": "主", "side": "辅助", "subagent": "子 Agent"}
    data, notes = [], []
    for r in rows:
        line = [r["session_id"], ""]
        if counts:
            line.append(r.get("side_count", "-"))
        if side:
            line.append(r.get("parent_session_id", "-") or "未知")
        if worker:
            line.append(labels[r["type"]])
        line.extend(("", "", "归档" if r["archived"] else "正常"))
        if multi:
            line.append(LABELS[r["agent"]])
        if show_profile:
            line.append(brief(r.get("profile", "-"), 16))
        if profiles:
            line.append(channel(r) or "-")
        data.append(line)
        if query:
            parts = []
            if "matched_session_id" in r:
                parts.append(r["matched_session_id"])
                if r["matched_side_count"]:
                    parts.append(f"辅助命中 {r['matched_side_count']}")
            parts.extend(f"{brief(m['keyword'], 24)} {m['turn_id'] or '标题'}" for m in r["matches"])
            notes.append("  ".join(parts))

    # 优先保留可回查的 ID，小终端缩短时间、标题和路径。
    fixed = sum(max(width(str(x)) for x in col) for i, col in enumerate(zip(header, *data))
                if i not in (1, path_index, path_index+1))
    space = columns - fixed - 2*(len(header)-1)
    time_width = 19 if space >= 48 else 10
    path_min = width("无工作目录" if any(r["cwd"] is None for r in rows) else "工作目录")
    space = max(width(header[1]) + path_min, space - time_width)
    name_width = min(60, space - path_min, space // 2,
                     max([width(header[1])] + [width(r["title"]) for r in rows]))
    for line, r in zip(data, rows):
        line[1] = brief(r["title"], name_width)
        line[path_index] = path_cell(r["cwd"], space-name_width)
        line[path_index+1] = r["updated"][:time_width]
    table(header, data, notes)


def search_table(rows, args, columns, agents):
    multi = len(agents) > 1
    side = any("parent_session_id" in r for r in rows)
    channels = any("source" in r for r in rows)
    header = ("轮次 ID", "会话 ID") + (("主会话 ID",) if side else ())
    header += (("来源",) if multi else ()) + (("渠道",) if channels else ()) + ("角色", "消息片段", "时间")
    data = []
    for r in rows:
        line = (r["turn_id"], r["session_id"])
        if side:
            line += (r.get("parent_session_id", "-") or "未知",)
        label = LABELS[r.get("agent", agents[0])]
        role = "用户" if label == "Hermes" else "我"
        if r["role"] == "assistant":
            role = "助手" if multi else label
        data.append(line + ((label,) if multi else ()) + ((channel(r) or "-",) if channels else ()) + (role,))
    fixed = sum(max(map(width, col)) + 2 for col in zip(header[:-2], *data))
    show_time = columns - fixed >= 45
    if not show_time:
        header = header[:-1]
    space = max(10, columns - fixed - (18 if show_time else 0))
    pattern = re.compile("|".join(literal(" ".join(k.split()), args.exact)
                                  for k in args.keywords), re.I)
    for i, hit in enumerate(rows):
        text = hit["snippet"]
        if width(text) > space:
            # 尽量保留落在后端密集命中窗口中心附近的词。
            match = min(pattern.finditer(text), key=lambda m: abs(m.start()-len(text)//2), default=None)
            if match:
                left = max(0, (space - width(match[0])) // 2)
                start = match.start()
                while start and left > 1:
                    left -= width(text[start-1])
                    start -= 1
                text = ("…" if start else "") + text[start:]
        data[i] += (brief(text, space),)
        if show_time:
            data[i] += (hit["time"][:16],)
    table(header, data)


def message(label, body):
    prefix = label + " " * (7 - width(label))
    body = re.sub(r'::codex-inline-vis\{file="([^"]+)"\}', r'可视化 · \1', str(body or ""))
    lines = CONTROLS.sub("", body).strip().split("\n", 1)
    print(prefix + lines[0])
    if len(lines) > 1:
        print(textwrap.indent(lines[1], " " * 7))


def detail_item(item, label):
    kind = item["type"]
    if kind == "userMessage":
        message("用户" if label == "Hermes" else "我",
                import_module("codex-history").user_text(item) if label == "Codex" else item.get("text"))
    elif kind in ("notification", "toolResult"):
        message("通知" if kind == "notification" else "输出", brief(item.get("text")))
    elif kind == "agentMessage":
        if item.get("phase") == "commentary":
            message("进度", brief(item.get("text")))
        else:
            message(label, item.get("text"))
    elif kind == "tool":
        state = item.get("state", {})
        message("工具", f"{item.get('tool')}  {brief(state.get('input'))}")
        if state.get("output") or state.get("error"):
            message("输出", brief(state.get("error") or state.get("output")))
    elif kind == "commandExecution":
        code = item.get("exitCode")
        status = f"  [退出码 {code}]" if code not in (None, 0) else ""
        message("命令", brief(item.get("command")) + status)
        if item.get("aggregatedOutput"):
            message("输出", brief(item["aggregatedOutput"]))
    elif kind == "fileChange":
        for change in item.get("changes", []):
            op = change.get("kind")
            action = {"add": "新增", "delete": "删除", "update": "修改"}.get(
                op.get("type") if isinstance(op, dict) else op, "变更")
            path = Path(change["path"])
            lines = len((change.get("diff") or "").splitlines())
            message("文件", f"{action} {path.name}  ·  {lines} 行")
    elif kind == "webSearch":
        message("搜索", brief(item.get("query")))
    elif kind == "plan":
        message("计划", item.get("text"))
    else:
        name = item.get("tool") or item.get("name") or kind
        summary = item.get("error") or item.get("status") or item.get("output") or item.get("path")
        message("工具", f"{name}  {brief(summary)}")


def display(command, row, label):
    states = {"completed": "已完成", "inProgress": "进行中", "failed": "失败", "interrupted": "已中断",
              "incomplete": "未完成"}
    heading = [row["turn_id"]]
    if "agent" in row:
        heading.append(label)
    if "source" in row:
        heading.append(channel(row))
    if command == "turns":
        heading.append(f"第 {row['number']} 轮")
    heading.extend((row["time"], states.get(row["status"], row["status"])))
    print("  ·  ".join(heading))
    if command == "turns":
        if row["question"]:
            message("用户" if label == "Hermes" else "我", row["question"])
        message(label, row["answer"] or "（无最终回复）")
    else:
        for item in row["items"]:
            detail_item(item, label)


def output(a, result, agents):
    multi = len(agents) > 1
    if not getattr(a, "text", False):
        return {"agents": agents, **result} if multi else {"agent": agents[0], **result}
    rows = result["data"]
    columns = shutil.get_terminal_size((120, 24)).columns
    if a.command == "dirs":
        header = ("工作目录", "最近活跃", "主会话", "辅助对话", "正常", "归档")
        if multi:
            header += tuple(LABELS[s] for s in agents)
        data = []
        time_width = 10 if multi and columns < 100 else 19
        space = columns - time_width - 2*(len(header)-1) - sum(map(width, header[2:]))
        for r in rows:
            counts = tuple(r["by_agent"].get(s, 0) for s in agents) if multi else ()
            data.append((path_cell(r["cwd"], max(10, space)), r["updated"][:time_width],
                         r["main_count"], r["side_count"], r["active"], r["archived"], *counts))
        table(header, data)
    elif a.command == "sessions":
        sessions_table(rows, a.keywords, columns, multi)
    elif a.command == "search-messages":
        search_table(rows, a, columns, agents)
    else:
        multiple = len({r["session_id"] for r in rows}) > 1
        for index, row in enumerate(rows):
            if index:
                print()
            if multiple and (not index or row["session_id"] != rows[index-1]["session_id"]):
                print(f"会话 {row['session_id']}")
            display(a.command, row, LABELS[row.get("agent", agents[0])])
    if not rows:
        print("没有匹配的记录。")
    elif getattr(a, "offset", 0) or result["truncated"]:
        print(f"\n显示 {result['returned']} / {result['total']} 条")


if __name__ == "__main__":
    sys.exit(cli(__doc__, sources, add_options, output))
