#!/usr/bin/env python3
"""统一入口。默认返回带来源的 JSON，--text 用于终端阅读。"""

import argparse
from pathlib import Path
import re
from runpy import run_path
import shutil
import sys
import textwrap
import unicodedata


# 同进程调用，直接复用命令定义与查询结果，避免运行第二个 Python 进程或重新解析 JSON。
codex = run_path(str(Path(__file__).resolve().with_name("codex-history.py")))
CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def add_options(parser):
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
    path = short_path(path)
    if width(path) > size:
        return brief(path[::-1], size)[::-1]
    return path


def sessions_table(rows, query, columns):
    header = ("会话 ID", "标题", "工作目录", "最近活跃", "状态")
    data, notes = [], []
    space = max(26, columns - max((len(r["session_id"]) for r in rows), default=8) - 31)
    name_width = min(60, space // 2, max([width(header[1])] + [width(r["title"]) for r in rows]))
    for r in rows:
        line = (r["session_id"], brief(r["title"], name_width), path_cell(r["cwd"], space-name_width),
                r["updated"], "归档" if r["archived"] else "正常")
        if query:
            notes.append("  ".join(f"{brief(m['keyword'], 24)} {m['turn_id'] or '标题'}" for m in r["matches"]))
        data.append(line)
    table(header, data, notes)


def search_table(rows, args, columns):
    header = ("轮次 ID", "消息 ID", "会话 ID", "角色", "消息片段", "时间")
    data = []
    for r in rows:
        mid = r["message_id"]
        if len(mid) > 14:
            mid = mid[:4] + "…" + mid[-8:]
        data.append((r["turn_id"], mid, r["session_id"], "我" if r["role"] == "user" else "Codex"))
    fixed = sum(max(map(width, col)) for col in zip(header[:4], *data)) + 8
    show_time = columns - fixed >= 45
    if not show_time:
        header = header[:-1]
    space = max(10, columns - fixed - (18 if show_time else 0))
    pattern = re.compile("|".join(codex["literal"](" ".join(k.split()), args.exact)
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


def detail_item(item):
    kind = item["type"]
    if kind == "userMessage":
        message("我", codex["user_text"](item))
    elif kind == "agentMessage":
        if item.get("phase") == "commentary":
            message("进度", brief(item.get("text")))
        else:
            message("Codex", item.get("text"))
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


def display(command, row):
    states = {"completed": "已完成", "inProgress": "进行中", "failed": "失败", "interrupted": "已中断"}
    heading = [row["turn_id"]]
    if command == "turns":
        heading.append(f"第 {row['number']} 轮")
    heading.extend((row["time"], states.get(row["status"], row["status"])))
    print("  ·  ".join(heading))
    if command == "turns":
        if row["question"]:
            message("我", row["question"])
        message("Codex", row["answer"] or "（无最终回复）")
    else:
        for item in row["items"]:
            detail_item(item)


def output(a, result):
    if not getattr(a, "text", False):
        return {"agent": "codex", **result}
    rows = result["data"]
    columns = shutil.get_terminal_size((120, 24)).columns
    if a.command == "dirs":
        table(("工作目录", "最近活跃", "合计", "正常", "归档"),
              [(path_cell(r["cwd"], max(18, columns-39)), r["updated"], r["total"], r["active"], r["archived"])
               for r in rows])
    elif a.command == "sessions":
        sessions_table(rows, a.keywords, columns)
    elif a.command == "search-messages":
        search_table(rows, a, columns)
    else:
        multiple = len({r["session_id"] for r in rows}) > 1
        for index, row in enumerate(rows):
            if index:
                print()
            if multiple and (not index or row["session_id"] != rows[index-1]["session_id"]):
                print(f"会话 {row['session_id']}")
            display(a.command, row)
    if not rows:
        print("没有匹配的记录。")
    elif getattr(a, "offset", 0) or result["truncated"]:
        print(f"\n显示 {result['returned']} / {result['total']} 条")


if __name__ == "__main__":
    sys.exit(codex["cli"](add_options, output))
