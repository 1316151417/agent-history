"""用实际历史库验收端到端延迟和 JSON 大小，省略历史内容。"""

import argparse
import json
from pathlib import Path
import statistics
import subprocess
import sys
from time import perf_counter


ENTRY = Path(__file__).resolve().parents[1] / "scripts/agent-history.py"


def measure(args, repeats):
    times = []
    for _ in range(repeats + 1):
        start = perf_counter()
        raw = subprocess.check_output([str(ENTRY), *args])
        times.append((perf_counter() - start) * 1000)
        result = json.loads(raw)
        if result.get("errors"):
            raise ValueError("部分来源读取失败，不能用不完整的结果验收性能")
        if not result["returned"]:
            raise ValueError(f"{args[0]} 没有结果，请换用可命中的样本")
    return times[0], statistics.median(times[1:]), max(times), result, len(raw), len(raw.decode("utf-8"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", action="append", default=[], help="限定已启用的来源，可重复指定")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--cwd", default=".", help="要测试的工作目录")
    scope.add_argument("--no-cwd", action="store_true", help="列表和范围内搜索只查无工作目录的会话")
    parser.add_argument("--local", required=True, help="在所选范围能命中的关键词")
    parser.add_argument("--global-terms", required=True, nargs=2, help="能在同一条消息中命中的两个关键词")
    parser.add_argument("--session", required=True, help="普通会话 ID")
    parser.add_argument("--turn", required=True, help="普通轮次 ID")
    parser.add_argument("--runs", type=int, default=5, help="首次以外的重复次数")
    a = parser.parse_args()
    if a.runs < 1:
        parser.error("--runs 必须为正数")
    local = ["--no-cwd"] if a.no_cwd else ["--cwd", a.cwd]
    filters = [arg for source in a.agent for arg in ("--agent", source)]
    cases = [
        ("工作目录", 100, ["dirs"]),
        ("会话列表", 100, ["sessions", *local]),
        ("范围搜索", 300, ["search-messages", a.local, *local]),
        ("全局单词", 1000, ["search-messages", a.global_terms[0], "--all-dirs"]),
        ("全局多词", 1500, ["search-messages", *a.global_terms, "--all-dirs"]),
        ("会话多词", 1500, ["sessions", "--query", *a.global_terms, "--all-dirs"]),
        ("读取会话", 200, ["turns", a.session]),
        ("读取上下文", 200, ["turns", "--around", a.turn]),
        ("轮次详情", 200, ["turn-detail", a.turn]),
    ]
    passed = True
    print("场景\t返回/总数\t字节\t字符\t首次 ms\t中位 ms\t最大 ms\t目标 ms\t验收")
    for label, target, args in cases:
        initial, median, peak, result, size, chars = measure([*args, *filters], a.runs)
        ok = median <= target
        counts = f"{result['returned']}/{result['total']}"
        print(f"{label}\t{counts}\t{size}\t{chars}\t{initial:.1f}\t{median:.1f}\t{peak:.1f}\t"
              f"{target}\t{'通过' if ok else '超时'}", flush=True)
        passed &= ok
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
