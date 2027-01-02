#!/usr/bin/env python3
"""将当前仓库链接到个人 Skill 目录，并选择要搜索的本地历史来源。"""

import argparse
import json
import os
from pathlib import Path
import re
import sys
import tempfile

from scripts.history_core import AGENTS, CONFIG, LABELS, configured_agents


def choose():
    selected = configured_agents()
    print("选择要检索的历史来源")
    for n, (name, label) in enumerate(LABELS.items(), 1):
        print(f"  {n}. [{'x' if name in selected else ' '}] {label}")
    while True:
        try:
            value = input("输入编号（多选如 1 2，回车保留勾选，q 退出）> ").strip().lower()
        except EOFError:
            return [] if sys.stdin.isatty() else selected
        if value == "q":
            return []
        if not value:
            return selected
        options = {str(i): name for i, name in enumerate(AGENTS, 1)}
        names = [options.get(item, item) for item in re.split(r"[\s,，]+", value)]
        if names and all(name in AGENTS for name in names):
            return list(dict.fromkeys(names))
        print("请输入 1、2、3 或组合，例如 1 2 3。")


def install(agents):
    root = Path(__file__).resolve().parent
    dest = Path.home() / ".agents" / "skills" / "agent-history"
    required = ["SKILL.md", "scripts/history_core.py", "scripts/agent-history.py"]
    required.extend(f"scripts/{name}-history.py" for name in agents)
    if not all((root / name).is_file() for name in required):
        raise ValueError("请从完整的 agent-history 仓库运行安装脚本")
    if (dest.exists() or dest.is_symlink()) and dest.resolve() != root:
        raise ValueError(f"{dest} 已存在且指向其他安装，已保留原目录和配置")
    dest.parent.mkdir(parents=True, exist_ok=True)
    CONFIG.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    created = False
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=CONFIG.parent, delete=False) as f:
        tmp = Path(f.name)
        json.dump({"agents": agents}, f, ensure_ascii=False, indent=2)
        f.write("\n")
    try:
        if not dest.exists():
            dest.symlink_to(root, target_is_directory=True)
            created = True
        os.replace(tmp, CONFIG)
    except OSError:
        if created and dest.is_symlink() and dest.resolve() == root:
            dest.unlink()
        raise
    finally:
        tmp.unlink(missing_ok=True)
    print(f"Skill  {dest} → {root}")
    print(f"配置   {CONFIG}")
    print(f"来源   {', '.join(agents)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--agents", nargs="+", choices=AGENTS,
                        help="非交互安装，可同时传入 codex zpi hermes。省略后交互选择，首次默认 codex")
    args = parser.parse_args()
    try:
        agents = list(dict.fromkeys(args.agents)) if args.agents else choose()
        if agents:
            install(agents)
    except (ValueError, OSError) as exc:
        print(f"安装失败：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n已取消", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
