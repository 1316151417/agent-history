# agent-history

用一套命令检索本机 Codex、ZPI 和 Hermes 的历史问答与执行记录。支持正常与归档会话，自动归并可识别的 Git worktree。只读查询本地数据，无需导出、同步或维护索引。

## 快速开始

需要 Python 3.9 或更高版本。读取压缩的分段记录还需要命令行工具 `zstd`。脚本只使用 Python 标准库。

在仓库根目录运行安装器。首次只勾选 Codex，直接回车即可。输入 `1 2 3` 同时启用 Codex、ZPI 和 Hermes，输入 `3` 只启用 Hermes，输入 `q` 取消。再次运行会显示上次的选择。

```sh
./install.py
```

也可以跳过交互，直接指定来源。

```sh
./install.py --agents codex zpi hermes
```

安装器将 `~/.agents/skills/agent-history` 软链接到本仓库，请保留仓库目录。来源写入 `~/.agent-history/config.json`，例如 `{"agents":["codex","zpi","hermes"]}`。已有其他同名安装时会停止并保留原文件。

在新会话里可以问「我上次学 Transformer 学到哪里了？从那里接着讲」，也可以显式指定 `$agent-history`。在终端试用时，先设置入口路径。

```sh
CH="$HOME/.agents/skills/agent-history/scripts/agent-history.py"
"$CH" dirs --text
"$CH" sessions --text
```

## 单独查询与合并查询

统一入口 `agent-history.py` 根据配置选择来源。没有配置时只读 Codex。也可以直接从仓库运行 `./scripts/agent-history.py`。

用 `--agent` 限定已启用的来源，可重复指定。下面的例子需要先启用对应来源。

```sh
"$CH" sessions --agent hermes --all-dirs
"$CH" search-messages "回算" --agent codex --agent hermes --all-dirs
"$CH" sessions --agent hermes --no-cwd --query "月结"
```

- **单源**　统一入口的 JSON 顶层 `agent` 标明来源。直接运行 `scripts/codex-history.py`、`scripts/zpi-history.py` 或 `scripts/hermes-history.py` 可独立读取对应数据库，跳过安装配置。三个后端的命令和参数相同，只返回 JSON。`--text`、`--agent` 仅在统一入口提供。
- **多源**　顶层 `agents` 列出本次选择的来源。会话、消息和轮次按行标注 `agent`。同一目录合并计数，`by_agent` 统计各来源的主会话数。搜索先统一排序，再分页。批量查询可混用不同来源的 ID。
- **部分数据不可用**　仍有可读来源或 Hermes Profile 时，检查标准错误中的警告和 JSON 的 `errors`。全部不可用时命令失败。

## 查找跨渠道的记录

默认只查当前工作目录及关联 worktree。Hermes 通过企微、微信等渠道接收的任务可能没有工作目录，`dirs` 会把它们合并为 `cwd: null` 一行。搜索历史交办记录时，按需要扩大范围。

| 范围 | 参数 |
|---|---|
| 当前工作目录 | 省略目录参数 |
| 指定工作目录及关联 worktree | `--cwd PATH` |
| 全部会话，含无工作目录的记录 | `--all-dirs` |
| 只查没有工作目录的会话 | `--no-cwd` |

以上目录选项适用于 `sessions` 和 `search-messages`，互斥。按 ID 查询默认跨目录。

Hermes 结果中的 `source` 是记录渠道，如 `wecom`、`weixin`、`local` 或 `oneshot`。有会话类型时返回 `chat_type`。会话行额外标注 `profile`。`--role user` 只筛选输入角色，群聊中可能是其他参与者的发言，单次任务也可能由脚本触发。引用为个人观点前需核实发言者。这里查询的是 Hermes 保存的交互，覆盖范围限于它收到或产生的记录。

## 从话题找回上下文

假设你记得讨论过 Transformer 和 KV Cache，却忘了当时在哪个目录。先跨目录找会话，或只看自己当时的提问。

```sh
"$CH" sessions --query Transformer "KV Cache" --all-dirs --text
"$CH" search-messages Transformer --role user --all-dirs --sort time --text
```

`sessions --query` 允许关键词分散在同一会话的不同轮次或标题中。`search-messages` 在单条消息内匹配，返回片段。两种搜索默认要求所有词命中，按相关性排序。加 `--any` 可匹配任一关键词，加 `--sort time` 可按命中时间倒序。

优先从 `matches[].turn_id` 或消息的 `turn_id` 找到原话。仅标题命中时 `turn_id` 为 `null`，可按 `matched_session_id` 阅读。复制结果里的会话 ID 和轮次 ID，替换下面的示例值。两者都可以跨目录使用。短 ID 发生冲突时，重新查询并使用返回的更长 ID。带 `codex:`、`zpi:`、`hermes:` 或分支前缀的 ID 需要完整复制。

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

## 主会话与辅助对话

默认用 `sessions` 看最近的主会话。独立分叉也算主会话。两种搜索都覆盖辅助对话，子 Agent 只在明确指定 ID 时读取。

| 命令 | 范围和结果 | 默认条数 |
|---|---|---:|
| `dirs` | 全部工作目录，主辅会话分开计数 | 全部 |
| `sessions` | 主会话，附辅助对话数量 | 10 |
| `sessions --include-children` | 平铺主会话和辅助对话 | 10 |
| `sessions --query 词` | 每个独立会话分别匹配，再按主会话归并 | 10 组 |
| `sessions --query 词 --include-children` | 平铺所有满足条件的独立会话 | 10 |
| `sessions --parent ID` | 指定主会话的直接辅助对话 | 全部 |
| `sessions --parent ID --query 词` | 在这些辅助对话中搜索 | 10 |
| `sessions ID …` | 按输入顺序查会话详情，额外返回 `created` | 全部指定 ID |
| `search-messages 词` | 每条命中消息保留实际所属会话 | 10 |
| `turns ID …` | 各会话独立的问答，按时间正序阅读 | 各自最近 5 轮 |
| `turns --around ID` | 同一会话内的指定轮次及前后各 2 轮 | 最多 5 轮 |
| `turn-detail ID …` | 完整交互和工具记录 | 全部指定 ID |

主会话的 `type` 为 `main`，`side_count` 包含没有独立问答的辅助对话。辅助对话的 `type` 为 `side`，其会话和消息都带 `parent_session_id`，可用它回读主会话。父记录缺失时该值为 `null`。子 Agent 的 `type` 为 `subagent`。

归并搜索中，`session_id` 是主会话，`matched_session_id` 是组内最佳命中的实际会话，即使命中主会话也返回。`matches` 中每个关键词只给一个代表性位置，全部来自这个实际会话。`matched_side_count` 表示有几个辅助对话满足条件。按组内最佳结果排序，`--sort time` 使用组内最近的命中时间。平铺或指定 `--parent` 搜索时直接读结果的 `session_id`。

```sh
MAIN="主会话ID"

# 列出全部直接辅助对话，也可以用 --limit 和 --offset 分页
"$CH" sessions --parent "$MAIN" --text

# 只在这些辅助对话中找相关会话
"$CH" sessions --parent "$MAIN" --query "KV Cache" --text

# 只搜主会话
"$CH" search-messages Prefill --session "$MAIN" --text

# 同时搜索主会话和它的直接辅助对话
"$CH" search-messages Prefill --session "$MAIN" --include-children --text
```

`--parent` 和 `--session` 都可重复指定，支持混合来源，重复会话只查一次。指定 ID 后默认跨工作目录查找，仍可显式限制 `--cwd` 和归档状态。独立分叉和子 Agent 不会随主会话展开。

## 如何理解结果

- **目录和归档**　默认查当前目录，包含归档。辅助对话沿用主会话的目录和归档状态。目录行的 `main_count = active + archived`，多源时也等于 `by_agent` 之和。`side_count` 单独统计辅助对话。查询全程只读。
- **排除**　搜索时用 `--exclude-session ID` 排除干扰。指定主会话会一并排除其辅助对话，指定辅助对话只排除自身。
- **时间**　普通列表按 `updated` 筛选和排序。主会话取主辅会话中的最近活跃时间。搜索按每轮首次提问时间筛选，包括跨日回复。独立回复的 `question` 为 `null`，使用轮次开始时间。日期按本地时区计算，起止日都包含在内。
- **原话**　指定角色或日期后只匹配消息。搜索用户消息时，略过可识别的划线引用、网关回复引文和运行时通知，保留用户评论和追加要求。阅读问答时可看到引用原文。搜索不含已回退的轮次、进度和工具输出。
- **分叉**　搜索范围内，同来源、原始轮次 ID、完整问答和状态均一致的副本优先保留最早一份。不同轮次中的重复提问仍会保留。用 `--session` 搜索或按 ID 阅读可查看指定分支的完整历史。
- **分页**　`data` 存放当前页，`returned` 表示本页条数，`total` 表示过滤、去重和归并后的总数。列表或搜索的 `truncated` 为真时，用 `--limit 10 --offset 10` 读第二页。`turns` 的 `truncated` 表示只读了部分轮次，可指定轮号范围或用 `--all`。

## 本地数据与验证

**Codex** 默认从 `~/.codex` 读取 `state_5.sqlite` 和 `thread_history_1.sqlite`，必要时读取 `sessions/` 或 `archived_sessions/` 下的分段文件头。自定义历史目录用 `CODEX_HOME`，单独指定数据库目录用 `CODEX_SQLITE_HOME`。出现分段读取警告时，结果可能缺少早期轮次。

**ZPI** 默认读取 `~/.zpi/cli/db/db.sqlite`，从 `~/.zpi/v2/tasks-index.sqlite` 获取桌面标题、归档状态和工作目录。可用 `ZPI_HOME` 指定数据根目录。

在 macOS 上，脚本还会使用 `~/Library/Application Support/ZPI` 中当前版本的 `history.sqlite` 定位轮次，索引过期或缺失时回读原始库。使用 ZPI 的 `ZPI_DATA_DIR` 时，该目录同时作为数据根目录和桌面目录。两者分开时，分别设置 `ZPI_HOME` 和 `ZPI_DATA_DIR`。

**Hermes** 默认合并 `~/.hermes/state.db` 和 `~/.hermes/profiles/<名称>/state.db`。支持 `HERMES_HOME` 自定义根目录。指向 `profiles/<名称>` 时只读该 Profile。跳过删除标记、备份目录、重复数据库链接、隐藏记录和空会话。工作目录优先使用 `git_repo_root`，其次是 `cwd`。无需导入 Hermes 或启动网关。

- **会话关系**　压缩延续段归入同一逻辑会话，重置和显式分叉各自独立。委派任务按子 Agent 处理。Hermes 的父记录关系不会被当作辅助对话。按 ID 查询会话详情可查看 `native_session_id`，回查请使用工具返回的 `session_id` 和 `turn_id`。
- **轮次**　按可见消息顺序还原问答。以 Profile、会话和首条输入的消息 UID 建立稳定标识。无原生 UID 时回退到数据库行 ID。重复的压缩副本保留最早展示位置和时间，已回退的内容从可见历史排除。中途追加输入并入当前轮次。异步独立回复的 `question` 为 `null`，没有可确认最终回复的轮次保留提问，`answer` 为 `null`。
- **执行记录**　`turn-detail` 中的 `tool` 和 `toolResult` 优先按 `call_uid` 关联。入口名称和实际执行的工具名可能不同。对可核实的压缩简写，`text` 保留展示文本，另附可用的 `original_text`。内部通知以 `notification` 标注。

在仓库根目录运行隔离测试。性能测试使用本机真实历史，请选用能命中的关键词和 ID。它会列出首次、后续中位和最大耗时，以及返回条数、JSON 字节数和字符数。测试按后续中位耗时验收，输出大小可用于对比版本，实际 token 数取决于分词器。

```sh
python3 -B -m unittest discover -s tests
python3 tests/benchmark.py --help

# 用上面查到的会话和轮次，替换为本机能命中的关键词
python3 tests/benchmark.py --agent hermes --no-cwd --local "回算" \
  --global-terms "月结" "回算" --session "$SESSION" --turn "$TURN"
```
