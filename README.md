# agent-history

按需查阅本机 Codex 的历史问答和执行记录。支持正常与归档会话，自动归并可识别的 Git worktree。直接只读查询本地数据，无需导出、同步或维护索引。

## 快速开始

需要 Python 3.9 或更高版本。读取压缩的分段记录还需要命令行工具 `zstd`。脚本只使用 Python 标准库。

在本仓库根目录执行以下命令。保存入口的绝对路径后，可以切换到任意工作目录。

```sh
CH="$PWD/scripts/agent-history.py"
"$CH" dirs --text
"$CH" sessions --text
```

## 安装到 Codex

在仓库根目录创建软链接，供不同工作目录下的 Codex 会话使用。已存在的同名安装会保留。

```sh
mkdir -p "$HOME/.agents/skills"
dest="$HOME/.agents/skills/agent-history"
if [ ! -e "$dest" ] && [ ! -L "$dest" ]; then
  ln -s "$PWD" "$dest"
fi
```

在新会话里可直接问「我上次学 Transformer 学到哪里了？从那里接着讲」，也可以显式指定 `$agent-history`。

## 从话题找回上下文

假设你记得讨论过 Transformer 和 KV Cache，却忘了当时在哪个目录。先跨目录找会话，或只看自己当时的提问。

```sh
"$CH" sessions --query Transformer "KV Cache" --all-dirs --text
"$CH" search-messages Transformer --role user --all-dirs --sort time --text
```

`sessions --query` 允许关键词分散在不同轮次。每个词返回一个代表性命中位置，仅标题命中时 `turn_id` 为 `null`。`search-messages` 在单条消息内匹配，返回命中片段。两种搜索都默认要求所有词命中，按相关性排序。

从结果复制会话 ID 和轮次 ID，替换下面的示例值。两者都可以跨目录使用。短 ID 发生冲突时，重新查询并使用返回的更长 ID。带冒号的复合轮次 ID 需要完整复制。

```sh
SESSION="会话ID"
TURN="轮次ID"

"$CH" sessions "$SESSION" --text
"$CH" turns "$SESSION" --last 3 --text
"$CH" turns --around "$TURN" --text
```

如果要核实某轮实际执行了什么，再读取详情。`--text` 只预览工具输出。默认 JSON 保留完整的已存交互和工具记录，排除内部推理，可能包含敏感信息。

```sh
"$CH" turn-detail "$TURN" --text
"$CH" turn-detail "$TURN"
```

## 常用查询

| 目的 | 命令 |
|---|---|
| 按路径片段找目录 | `"$CH" dirs example` |
| 列出当前目录的归档会话 | `"$CH" sessions --cwd . --archived` |
| 匹配任一关键词 | `"$CH" search-messages Prefill Decode --any` |
| 查独立的 KV，排除 QKV | `"$CH" search-messages KV --exact --session "$SESSION"` |
| 按日期查历史提问 | `"$CH" search-messages Transformer --role user --all-dirs --start 2026-07-01 --end 2026-07-31` |
| 读取第 3 至 6 轮 | `"$CH" turns "$SESSION" --from 3 --to 6` |
| 只读命中轮次 | `"$CH" turns --around "$TURN" --before 0 --after 0` |
| 读取全部问答 | `"$CH" turns "$SESSION" --all` |

`sessions`、`turns`、`turn-detail` 都能一次传入多个对应 ID，用空格分隔。完整参数可用 `"$CH" 子命令 --help` 查看。

## 如何理解结果

- **范围**　默认搜索当前工作目录。普通检索包含归档，排除子 Agent、已回退的轮次和工具内容。当前讨论干扰结果时，给搜索命令加 `--exclude-session 会话ID`。
- **时间**　普通会话列表按最后更新时间筛选。两种关键词搜索按每轮首次提问时间筛选，包括跨日回复。独立回复的 `question` 为 `null`，使用轮次开始时间。日期按本地时区计算，起止日都包含在内。
- **原话**　指定角色或日期后，标题不能单独命中。搜索用户消息时，划线批注只匹配本人评论和追加要求。阅读问答时可看到引用原文。
- **分页**　默认 JSON 中的 `agent` 标明来源，`data` 存放结果，`total` 和 `returned` 分别表示总数和本次条数。普通会话列表和搜索默认返回 20 条，`truncated` 为真时可用 `--limit 20 --offset 20` 读第二页。`turns` 默认每个会话最近 10 轮，`truncated` 表示只读取了部分轮次。

## 本地数据与验证

当前支持 Codex。默认从 `~/.codex` 读取 `state_5.sqlite` 和 `thread_history_1.sqlite`，必要时读取 `sessions/` 或 `archived_sessions/` 下的分段文件头。自定义历史目录用 `CODEX_HOME`，单独指定数据库目录用 `CODEX_SQLITE_HOME`。出现分段读取警告时，结果可能缺少早期轮次。

在仓库根目录运行隔离测试。性能测试使用本机真实历史，请选用能命中的关键词和 ID。

```sh
python3 -B -m unittest discover -s tests
python3 tests/benchmark.py --help
```
