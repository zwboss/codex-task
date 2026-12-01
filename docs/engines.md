# 四个引擎：Codex、Gemini、Claude 和 Gemini App

`codex-task` 用同一套命令驱动四个模型后端：Codex（`codex app-server`）、Gemini（Antigravity CLI `agy`）、Claude（Claude Code CLI `claude`，只做只读审查）和 Gemini App（macOS 桌面 App）。一次运行属于哪个引擎由启动时决定，之后的 `send`、`watch`、`wait`、`progress`、`report`、`audit` 只认运行目录，不用再写引擎。

## 选引擎

```bash
codex-task start --engine gemini --task cache-plan --new --cwd "$repo" --prompt-file brief.md --watch --cursor claude
codex-task start --model gemini-4-neon-xhigh --task cache-plan --new ...   # 模型名以 gemini- 开头时自动选 Gemini
codex-task start --engine claude --task pr-42 --new --role review --readonly --cwd "$repo" --prompt-file review.md
codex-task start --model claude-opus-5-5 --task pr-42 --role review ...     # 模型名以 claude- 开头时自动选 Claude
codex-task start --task fix-login --new ...                                # 不写就是 Codex，旧用法不变
codex-task start --engine gemini-app --task edit-login --new --cwd "$repo" --prompt-file brief.md
codex-task engines                                                          # 各引擎能力和本机可用性（JSON）
```

`--engine` 和 `--model` 矛盾（如 `--engine codex --model gemini-4-neon-high`）时启动前报错。`--effort` 只在显式给出时传给 Gemini 和 Claude（Claude 接受 low、medium、high、xhigh、max）；不写时 Codex 仍取 `high`，策略里的 `effort` 只约束 Codex。Claude 不写 `--model` 时用 CLI 自己的默认模型，实际用的模型记在 `reported_model`。

## 同一个任务名在不同引擎上有独立历史

任务按 `(引擎, 任务名)` 区分：同名任务在每个引擎上各有自己的会话、`--new` 判断、忙碌检查和审查轮数。独立方案正好用到这一点：

```bash
codex-task start --engine gemini --task cache-plan --new --cwd "$repo" --prompt-file brief.md --watch --cursor gemini
codex-task start --task cache-plan --new --model "$design_model" --readonly --cwd "$repo" --prompt-file brief.md --watch --cursor codex
```

续接只读取所属引擎的记录。同名任务可用 `send TASK --engine ENGINE` 指定引擎，也可直接传运行 ID。

## 能力和做不到时的表现

| 操作 | Codex | Gemini | Claude | Gemini App |
|---|---|---|---| --- |
| 角色 | work、review | work、review | 只有 `--role review --readonly`；work 拒绝 | 只有 work |
| 写文件 | work 默认可写 | 永远只读；`--add-dir`、`--allow-concurrent` 之类的写意图在启动前拒绝 | 只读审查：写工具关掉；`--add-dir`、`--allow-concurrent` 拒绝 | 默认可以写工作目录和 `--add-dir`，支持 `--readonly` |
| `--role review --readonly` | 每次新会话 | 每次新会话、新快照；审查任务单的句子检查照旧 | 每轮一个全新会话（自己生成会话号），在真实工作目录里跑；句子检查、轮数限制照旧 | 用 `--readonly` 做只读工作任务 |
| 续接（同名 `start`、结束后 `send`） | 同一线程 | 同一对话（`--conversation`），每轮重新导出快照，所以看得到最新的已跟踪改动 | 拒绝：每轮审查都是新会话，从不 `--resume`、`--continue` | 复用普通对话，丢失时用完整往来记录交接 |
| 运行中 `send` | 插话（steer） | 拒绝，提示改用 `--queue`（本轮结束后执行）或 `--interrupt`（结束本轮、带着这句话开下一轮） | 拒绝，`--queue` 也拒绝 | 拒绝，支持 `--queue` 和 `--interrupt` |
| `--interrupt` / `stop` | 原生 | 排队持久化；中断和停止结束整个子进程组 | 结束整个子进程组 | 停止 App 回答并结束本地命令进程组 |
| `--fork` | 原生分叉 | 拒绝：agy 没有无界面的分叉 | 拒绝 | 拒绝 |
| 上下文过半换会话 | 有 | 没有（agy 不报上下文大小），`progress` 显示 `unknown` | 不适用（一轮就结束） | 上下文用量未知 |
| `audit` | 全量命令审计 | 观察到的工具调用、被拒的动作、快照覆盖范围；真实仓库前后快照照样比对 | 和 Codex 同一套：每条 Bash 命令按 Codex 的规则分析，真实仓库前后快照比对 | 同 Codex 的命令分析和工作区快照，另保留 App 往来和工具结果 |
| `attest` | `codex-task-attest-v1`（带 `engine`、`model`、`effort`，提交钩子可以核对审查用的是哪个模型） | 拒绝（非零退出）：Gemini 的运行不能当提交审查的证据 | `codex-task-attest-v1`，字段和含义与 Codex 相同 | 拒绝 |
| `close` / `sweep` | 归档 Codex 会话 | 只关本工具的记录、清掉遗留快照，不动 agy 自己的对话存储 | `close` 关闭本地任务，`sweep` 回收失联运行 | 关闭本地任务、清理遗留工具临时目录，保留 App 对话 |
| `--deep-research` | — | — | — | 自动确认研究计划并保存报告 |

错误信息以错误码开头（如 `codex-task: UNSUPPORTED: …`）；退出码 2 表示调用不对，3 表示环境不满足（带 `--watch` 时一律 2，回执的 `reason` 里有错误码）：

| 错误 | 含义 |
|---|---|
| `UNSUPPORTED` | 这个引擎没有这项能力，`hint` 给出替代做法 |
| `ENGINE_NOT_FOUND` | 引擎不可用（Gemini App：桥接 socket，运行 `codex-task gemini-app check`；Gemini：`AGY_BIN`、`~/.local/bin/agy`、`PATH`；Claude：`CLAUDE_BIN`、`~/.local/bin/claude`、`PATH`） |
| `AUTH_REQUIRED` | 引擎在，但需要登录（出现在运行的 `reason` 或 `gemini-app check` 中） |
| `CONFINEMENT_UNAVAILABLE` | 约束建立不起来（快照失败、沙箱起不来；Claude 会话报出的工具、权限模式或会话号不对），这次不启动 |

只用到一个引擎的机器不需要装另一个：查询类命令（`report`、`progress`、`wait`、`list`、回放 `watch`）只读本地记录，引擎代码按需加载。

## Gemini 怎么跑

每一轮起一次 `agy -p`：

```
agy -p <提示> --output-format stream-json --mode plan --sandbox --settings <只读命令清单>
    --model <模型> --print-timeout <上限> [--conversation <对话号>] [--effort <强度>]
```

- **只读的四层**：工作目录是快照；plan 模式；`--sandbox`；shell 只放行清单里的只读命令（管道每一段都要在清单里）。
- **快照**：git 目录用 `git stash create`（检查退出码）加 `git archive` 导出 HEAD 和已跟踪的改动，不含未跟踪文件（报告里写明排除了几个）；没有提交的仓库直接报错。非 git 目录复制一份（上限 200 MB、2 万个文件，超了报错，请缩小目录）。快照里去掉 `.agents/` 和 `.gemini/`：仓库自带的 agy 钩子和设置不能借快照获得执行权。快照建不成就不启动，绝不退回原目录。快照放在 `$CODEX_TASK_SNAPSHOT_DIR`（默认系统临时目录）下的 `codex-task-snap-*`，回答里出现的快照路径换回原路径。
- **事件**：stream-json 第一条 `init` 就带对话号，所以启动回执能立刻给出 `session_id`；`step_update` 给出文字增量、工具调用（名字、参数、状态、错误）和用量；最后一条 `result` 给出状态、回答、被拒的动作。
- **被拒后补问**：一轮里有被拒的命令且回答为空时，用同一对话补问一次"只用允许的命令，直接回答"，最多两次；认证错误、进程异常不自动重来。
- **提示长度**：一条消息作为 `-p` 的参数传给 agy，Linux 上单个参数最多 128 KB，超过 120 KB 的消息启动前报错（请改成让它读文件）。
- **前言**：提示前面加一段操作说明（只读、允许的命令）。想加自己的风格（语言、回答结构），写在 `~/.config/codex-task/gemini-preamble.md`，存在就接在操作说明后面。

## Claude 怎么跑

每个审查运行起一次 `claude -p`，任务单从标准输入给（不受单个参数长度限制）：

```
claude -p --output-format stream-json --verbose --tools Bash,Read,Grep,Glob --allowedTools Bash,Read,Grep,Glob
       --disallowedTools Edit,Write,MultiEdit,NotebookEdit,Agent,Task --permission-mode dontAsk
       --strict-mcp-config --session-id <新会话号> [--model <模型>] [--effort <强度>]
```

- **全新会话**：会话号由本工具生成，用 `--session-id` 交给 CLI，从不用 `--resume`、`--continue`；调用方会话留在环境里的变量（`CLAUDECODE`、`CLAUDE_CODE_SESSION_ID` 等）去掉再启动，审查会话拿不到调用方的任何上下文。两轮审查的会话号自然不同，同一任务的轮数和 `--confirm` 照策略限制。
- **只读的两层**：
  1. 启动时的约束：只开放 Bash、Read、Grep、Glob；写工具（Edit、Write、MultiEdit、NotebookEdit）和子代理（Agent、Task）禁用；不加载任何 MCP 服务；权限模式 `dontAsk`，没放行的一律拒绝、不弹问。会话的第一条 `init` 事件要核对：会话号是给它的那个、权限模式是 `dontAsk`、工具列表里没有写工具和 MCP 工具，没有 MCP 服务。任何一条不符就立刻结束进程，运行以 `CONFINEMENT_UNAVAILABLE` 失败，审查没有开始。
  2. 事后审计：Bash 要能跑只读命令，也要能编译和跑测试（审查要找反例）。所以和 Codex 审查一样在真实工作目录里跑，用同一套代码做前后快照、逐条分析命令、判 `readonly_violation` 和 `attest` 的 `tainted`；写构建目录和临时目录按 Codex 审查现在的口径判。
- **本机的钩子**：审查会话也会经过调用方机器上为 Claude Code 装的钩子。启动时设 `AGENT_KIT_EPHEMERAL=1`，装了 agent-kit 的机器把它当成临时会话：不当成等待登记的新窗口、不开收件、回复结束时的检查不卡它，写入类的安全拦截照旧。
- **事件**：stream-json 的 `init`、`assistant`（文字、工具调用）、`user`（工具结果）、`result` 转成中立事件；Bash 的每条命令记成 `task/command`（成功、失败、被拒），其他工具记成 `task/tool`。上限 `CODEX_TASK_CLAUDE_TIMEOUT` 秒（默认 3600），到时结束进程组。

## Gemini App 怎么跑

`codex-task gemini-app install` 编译 Swift 桥接程序，将它安装到运行状态目录并通过 `launchctl bootstrap gui/<uid>` 加载用户 LaunchAgent。LaunchAgent 在 Aqua 会话中通过 `/bin/sh` 启动桥接，桥接运行期间 `sh` 一直是父进程。给 `/bin/sh` 授予辅助功能权限，打开并登录 Gemini App，按 ⌘H 隐藏。桥接是否获得辅助功能权限，以 `codex-task gemini-app check` 的 `accessibility` 字段为准。安装预览使用 `install --print`。重新运行安装命令会改写直接启动桥接的旧 plist 并重新加载。

- **连接和续接**。默认 socket 在 `$CODEX_TASK_RUNS` 的上一级目录，文件名为 `gemini-app.sock`，权限为 0600。可用 `CODEX_TASK_GEMINI_APP_SOCKET` 指定较短的自定义路径，安装和使用时保持一致。socket 的父目录须由当前用户拥有且仅属主可写，连接双方校验对端 UID。同 UID 进程冒充桥接不在威胁范围内。一次只有一个工作进程占用界面。续接优先用 App 对话号，其次用桥接记住的当前对话。对话丢失时会新开普通对话并发送保存的往来，包括已落盘的未完成回答，同时记录 `task/notice`。
- **本地动作**。只解析回答末尾的独立动作块。所有动作都需要 `"protocol":"codex-task"`，包括 `action` 围栏中的 JSON。每步结果作为消息送回 App。统一 diff 的路径一律相对 `--cwd`，从仓库子目录启动也遵循这个规则。补丁预检拒绝会被 Git 跳过的目标，应用后没有实际修改也会报错。普通任务需经 `sandbox-exec` 启动本地工具，写入范围为 `--cwd`、显式 `--add-dir` 和本次运行的 `TMPDIR`。`.git`、worktree 指向的 Git 元数据目录以及共用的 Git 目录受写保护。默认禁止网络，策略中的 `network_access` 可开放 IP 网络，本地 Unix socket 仍禁用。应用 `deny_read` 和已解析的路径屏蔽策略，有 `ops_root` 时，`--add-dir` 限于对应任务目录。
- **启动和停止**。桥接确认提交后才发布启动回执，提交后的回复增量持续落盘。等待 App 时可用 `send --interrupt` 替换待运行消息，用 `stop` 取消等待。刚提交时收到停止请求，桥接会短暂等待停止控件或结束信号，超时报告无法确认。发现 worker 失联时，查询或写者准入会先结束登记的命令进程组，再写入失败回执。`sweep` 默认只预览，带 `--apply` 才回收并写入记录。
- **只读和审计**。`--readonly` 拒绝写文件和补丁，只放行 Gemini CLI 引擎已有的只读 shell 命令清单，同时由沙箱保护工作区。Gemini App 工作任务与 Codex 共用工作区写者锁，`--allow-concurrent` 可显式放开。它不计入 `max_concurrent`。运行结束前比较真实工作区快照，`audit` 使用同一套命令分析。
- **模型和研究**。省略 `--model` 时用 App 当前模型，界面可读取的实际名称记入 `reported_model`。`--model` 要匹配 App 上的显示名称。单独写 `--model gemini-…` 仍选择 Antigravity CLI。`--deep-research` 选择研究工具、记录计划原文并自动确认，研究结果保存到 `result.md`。
- **排查**。`codex-task gemini-app check` 报告辅助功能权限（`accessibility`）、桥接父进程的可执行路径（`parent_path`）、父进程是否以 `/bin/sh` 启动（`parent_is_sh`）以及 plist 中的首个启动参数（`plist_program`）。macOS 的 `/bin/sh` 可能原地切换到系统 shell，此时 `parent_path` 可以是 `/bin/bash`，而 `parent_is_sh` 仍为 `true`。`codex-task gemini-app dump` 输出当前隐藏窗口的 AX 树，含角色、控件标识、标题和描述。普通对话、显式模型选择和研究功能依赖 App 版本和语言。桥接无法确认所需控件时返回 `UNSUPPORTED` 或具体的 AX 操作错误。界面仍在隐藏状态、出现新回答行且有复制按钮时，桥接才能确认回答结束。单条桥接 JSON 最多 16 MiB，超限的完整交接会报错。

| 环境变量 | 默认值 |
|---|---|
| `CODEX_TASK_GEMINI_APP_TIMEOUT` | 每次普通回答 1800 秒 |
| `CODEX_TASK_GEMINI_APP_RESEARCH_TIMEOUT` | 每次研究 5400 秒 |
| `CODEX_TASK_GEMINI_APP_COMMAND_TIMEOUT` | 每个本地动作 300 秒 |
| `CODEX_TASK_GEMINI_APP_STEPS` | 每轮最多执行 60 个本地动作 |
| `CODEX_TASK_GEMINI_APP_OUTPUT_BYTES` | 单次工具回传 20480 字节，超限标记截断 |

## 运行记录

```
$CODEX_TASK_RUNS/                     默认 ~/.local/state/codex-task/runs
  <Codex 运行>/                        不变
  .tasks/ .threads/ .repos/            不变（Codex）
  .engines/gemini/
    .tasks/ .threads/                  Gemini 的任务锁和对话锁
    <运行>/meta.json                   engine、task、role、readonly、session_id、prompt_sha256、
                                       sent_prompt_sha256、snapshot{kind,excluded,…}、attempts …
           prompt.md                   调用方的任务单（prompt_sha256 对它算）
           events.jsonl                中立事件：task/turn_started、task/message、task/command（结束时记一次，
                                       被拒的标 denied）、task/tool、task/notice、task/turn_completed（都带
                                       _recorded_unix）；progress、watch、audit 读的时候转成和 Codex 一样的形状
           codex.log                   worker 日志（各引擎同名）
           raw/turn-001.stdout.jsonl   agy 的原始输出，留作证据和升级后的核对
           result.md  exit_code
```

Gemini、Claude 和 Gemini App 分别使用 `.engines/gemini/`、`.engines/claude/` 和 `.engines/gemini-app/`。Gemini App 的 `raw/` 包含桥接请求和响应、用于交接的往来记录，以及本地工具的请求和回传结果。所有引擎都可以按运行 ID 查询；`find`、`list`、`tasks` 默认只看 Codex，可用 `--engine <引擎>` 或 `--engine all` 查询其他引擎。`close --engine gemini-app` 关闭任务，后续可用同名 `start` 重开。`sweep --engine gemini-app --apply` 清理失联运行留下的工具临时目录。

策略 `max_concurrent` 只数 Codex 的运行。Gemini App 桥接一次只服务一个任务，等到界面空闲后，新任务才会收到启动回执。

## 策略文件

新键只在必要时加：旧版本遇到未知键会拒绝运行，所以加了新键的版本要在每台机器上都装好以后，才能在策略文件里写这个键。`review_model` 就是这样加的：设了以后，`--role review` 不写 `--model` 就用这个模型，写了别的引擎或模型启动前拒绝；Codex 服务端报告的模型和它不一致、或者运行中改道到别的模型（`model/rerouted`）时运行失败，这样失败、没拿到会话的启动不占审查轮数；续接审查同样受约束，服务端没报告过模型或报告的不是这个模型的旧审查不能再 `send` 或续接。独立方案不是审查，用 `--readonly`、不加 `--role review`，不受它限制，也不占审查轮数、不出审查回执。`attest` 的 `model`、`effort` 是服务端报告的实际值，没报告就是空（Claude 不报告推理强度）。

审查任务单的句子（`review_phrases`、`confirm_phrase`）对所有引擎的 `--role review` 都生效。`review_rounds` 按 `(引擎, 任务)` 统计并按会话去重。失败且无最终答复的运行不占轮数，已完成的运行照常计数。审查的 `result.md` 缺失或只有空白时，`attest` 一律拒绝出具回执。支持 `send` 的引擎在仍有名额时可续接该会话，完成后按同一会话计一轮。

`effort`、`design_model`、`sandbox` 和 `max_concurrent` 只管 Codex。Gemini App 本地工具固定使用 macOS 沙箱，并复用 `network_access`、`ops_root` 和 `deny_read` 策略。

所有引擎都支持 `notify_command` 和 `notify_origin_env`。带 `--apply` 的 `sweep` 会为所选引擎回收失联运行，先从事件恢复可用的最终答复，再补发尚未尝试的通知。配置和续接规则见 [运行结束通知](internals.md#运行结束通知)。

## agy-ask

仓库里的 `agy_ask.py` 是原来 `agy-ask` 的同步入口：参数（`--xhigh`、`--model`、`--name`、`--resume`、`--prompt`/`--prompt-file`、目录）、标准输出（只有答案文件的路径）和失败时的非零退出都不变。内部启动一个 Gemini 运行并等它结束；`--name` 只当标签，不占任务名，所以同名的 `codex-task start --task <名字> --new` 照样能建任务。它仍在 `$AGY_ASK_STATE`（默认 `~/.local/state/agy-ask/<时间>-<名字>/`）留下 `answer.md` 和带 `conversation`、`run` 的 `meta.json`，依赖这个目录的脚本不受影响；`--resume` 认新旧两种目录。

## 取舍

- 宿主审计、快照、实时查询和 diff 统计使用可信的绝对 Git 路径。优先用 `/usr/bin/git`，否则用启动时解析并确认位于所有工作根之外的路径。Gemini App 的 Git 调用禁用系统配置、hooks 和 fsmonitor，旧引擎沿用原有配置。模型无法写入 Git 元数据，用户 Git 配置中已有的过滤器属于可信范围，宿主 Git 直接运行。
- `send` 续接沿用上一轮保存的工作目录和写根，与 Codex 一致。两轮间收紧策略或用符号链接替换目录属于少见的跨轮变更，存量授权会沿用到续接。
- 清理覆盖已登记的命令进程组，与 Codex 一致。自行另起会话的后代超出该进程组。
- 首条提交确认与保存会话 ID 之间发生崩溃时，可能丢失续接资格。清扫会在启动宽限期后处理缺少 worker PID 的遗留记录。
- socket 校验针对其他 UID。同 UID 冒充已排除在威胁范围之外。
- Gemini App 的宿主快照会对工作区文件计算哈希，包括策略 `deny_read` 命中的文件。文件内容留在宿主侧，模型只能经本地工具按策略读取。
- `--add-dir` 与 Codex 一样只授予额外的可写范围，写者互斥和工作区快照仍以主工作区为准。扩展到额外目录另开任务处理。
- 普通对话和 Deep Research 的 AX 正文容器、回答完成条件及代码块形状，等真机授权后用 `gemini-app dump` 核对。

和另外两份独立方案（同一份任务单，分别由 Codex 的独立方案模型和 Gemini 给出）合并后的决定：

- 三份一致：命令名不变；引擎适配层和与模型无关的核心分开；任务按 `(引擎, 任务名)` 隔离；Gemini 只读、不能分叉、运行中不能插话；没装某个 CLI 只影响用到它的命令；策略文件格式不变；`agy-ask` 留成兼容入口；分阶段、每阶段可回退。
- Gemini 的接口用 `agy -p` 的 stream-json，不用 `agy acp`。实测两者都逐条报告工具调用；ACP 还能让我们逐条裁决权限、取消本轮、知道上下文大小，但一轮进行中再发提示会让上一轮立刻结束、新一轮久久不结束，而且续接时换工作目录没有验证过。print 模式每轮一个进程，换快照、中断（结束进程组）都简单，已经在 agy-ask 里长期用着。适配层留好了，以后换成 ACP 只改 `engines/gemini.py`。
- 运行中的普通 `send` 对 Gemini 直接拒绝，不悄悄排队：调用方插话通常是为了马上纠偏，排队会让它误以为已经生效。
- 引擎可由 `gemini-` 开头的模型名推出，矛盾时报错；不从其他模型名推（agy 也提供非 Gemini 的模型）。
- 不加"一条命令同时起两份独立方案"的子命令：两份方案本来就是两个运行，各自要跟踪、各自可能失败，合成一条命令只会把其中一份的失败藏起来。
- Gemini 的运行另放 `.engines/gemini/`，不和 Codex 平铺：保证回退到旧版本时不出错。
- 非 git 目录改成先复制再给 agy（原来是原地打开）：只读约束不再依赖 agy 自己的沙箱。
- Claude 引擎是新增的选项，不替代 Codex 和 Gemini，两者的行为、策略和默认值都不变。它只做只读审查，因为它要满足的是提交钩子认的审查回执：钩子只认 `codex-task attest` 的 `codex-task-attest-v1`，所以 Claude 的审查出字段和含义完全相同的回执，钩子不用改。
- Claude 审查在真实工作目录里跑，不像 Gemini 那样用快照：审查要能编译、跑测试找反例，快照里做不到；只读靠关掉写工具（真约束）加和 Codex 同一套的事后审计。

## 测试

- `tests/fake_gemini_app_bridge.py` 和 `tests/test_gemini_app.py` 覆盖桌面引擎协议、工具、续接、审计和控制。真实沙箱测试需要 macOS 和可启动的 `sandbox-exec`。运行 `python3 tests/smoke_gemini_app.py` 可以用已经安装的桥接验证一次真实代码任务。
- `tests/fake_claude.py`（`CLAUDE_BIN` 指过去）和 `tests/test_claude.py` 覆盖 Claude 引擎：选引擎（`--engine`、`claude-` 模型名、矛盾报错）、每轮全新会话（参数里只有 `--session-id`、没有续接参数，调用方的会话变量没传过去）、轮数和 `--confirm` 限制、约束核对不通过时不开始、工作区被写时判越界且 `attest` 的 `tainted` 为真、`attest` 的字段、做不到的事拒绝、没装 CLI、没登录。
- `tests/fake_server.py` 照旧覆盖 Codex；新增 `tests/fake_agy.py`（`AGY_BIN` 指过去），按提示里的关键词演出：秒回、阻塞（测 watch、queue、interrupt、stop、并发上限）、命令被拒、空回答、没登录、崩溃、乱码、没有 result。
- 快照：已暂存、未暂存、已删除、未跟踪的文件，子目录启动，无提交的仓库，非 git 目录，`.agents/` 钩子被去掉，导出失败时 agy 没被调用，结束后快照被删。
- 隔离：同名任务各引擎各自 `--new`；Gemini 的审查不占 Codex 的审查轮数；没有 agy 时 Codex 的全部测试照常通过；旧的 Codex 运行和旧的 agy-ask 目录照常能读。
- 真实冒烟（`tests/smoke_gemini.py`，没装 agy 就跳过）：读出快照里的标记、续一轮、改动已跟踪文件后再续一轮看到新内容、被拒命令、中断。

## 分阶段

1. Gemini 引擎：`task_gemini.py`（快照和每轮的驱动）、`task_engines.py`（选引擎、能力表、找 CLI、把中立事件读成 Codex 的形状）；`task_server.worker` 按 `meta.engine` 分派，`task_lifecycle` 的续接规划可传入引擎自己的会话判断；Codex 的代码路径不变，现有测试全过。
2. `agy_ask.py` 兼容入口，`tests/fake_agy.py`、`tests/test_gemini.py`、`tests/smoke_gemini.py`。
3. 合并后由维护者更新各台机器的安装和调用方的规则，再切换调用写法；`agy-ask` 一直保留为薄入口。
