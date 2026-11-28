# 两个引擎：Codex 和 Gemini

`codex-task` 用同一套命令驱动两个模型后端：Codex（`codex app-server`）和 Gemini（Antigravity CLI `agy`）。一次运行属于哪个引擎由启动时决定，之后的 `send`、`watch`、`wait`、`progress`、`report`、`audit` 只认运行目录，不用再写引擎。

## 选引擎

```bash
codex-task start --engine gemini --task cache-plan --new --cwd "$repo" --prompt-file brief.md --watch --cursor claude
codex-task start --model gemini-4-neon-xhigh --task cache-plan --new ...   # 模型名以 gemini- 开头时自动选 Gemini
codex-task start --task fix-login --new ...                                # 不写就是 Codex，旧用法不变
codex-task engines                                                          # 每个引擎能做什么（JSON），不需要装任何 CLI
```

`--engine` 和 `--model` 矛盾（如 `--engine codex --model gemini-4-neon-high`）时启动前报错。`--effort` 只在显式给出时传给 Gemini；不写时 Codex 仍取 `high`，策略里的 `effort` 只约束 Codex。

## 同一个任务名，两段独立历史

任务按 `(引擎, 任务名)` 区分：同名任务在 Codex 和 Gemini 上各有自己的会话、`--new` 判断、忙碌检查和审查轮数。独立方案正好用到这一点：

```bash
codex-task start --engine gemini --task cache-plan --new --cwd "$repo" --prompt-file brief.md --watch --cursor gemini
codex-task start --task cache-plan --new --model "$design_model" --role review --readonly --cwd "$repo" --prompt-file brief.md --watch --cursor codex
```

两个引擎之间不传任何内容：换引擎不会把另一个模型的回答带进交接。

## 能力和做不到时的表现

| 操作 | Codex | Gemini |
|---|---|---|
| 写文件 | work 默认可写 | 永远只读；`--add-dir`、`--allow-concurrent` 之类的写意图在启动前拒绝 |
| `--role review --readonly` | 每次新会话 | 每次新会话、新快照；审查任务单的句子检查照旧 |
| 续接（同名 `start`、结束后 `send`） | 同一线程 | 同一对话（`--conversation`），每轮重新导出快照，所以看得到最新的已跟踪改动 |
| 运行中 `send` | 插话（steer） | 拒绝，提示改用 `--queue`（本轮结束后执行）或 `--interrupt`（结束本轮、带着这句话开下一轮） |
| `--queue` / `--interrupt` / `stop` | 原生 | 排队持久化；中断和停止结束整个子进程组 |
| `--fork` | 原生分叉 | 拒绝：agy 没有无界面的分叉 |
| 上下文过半换会话 | 有 | 没有（agy 不报上下文大小），`progress` 显示 `unknown` |
| `audit` | 全量命令审计 | 观察到的工具调用、被拒的动作、快照覆盖范围；真实仓库前后快照照样比对 |
| `attest` | `codex-task-attest-v1` | 拒绝（非零退出）：Gemini 的运行不能当提交审查的证据 |
| `close` / `sweep` | 归档 Codex 会话 | 只关本工具的记录、清掉遗留快照，不动 agy 自己的对话存储 |

错误信息以错误码开头（如 `codex-task: UNSUPPORTED: …`）；退出码 2 表示调用不对，3 表示环境不满足（带 `--watch` 时一律 2，回执的 `reason` 里有错误码）：

| 错误 | 含义 |
|---|---|
| `UNSUPPORTED` | 这个引擎没有这项能力，`hint` 给出替代做法 |
| `ENGINE_NOT_FOUND` | 没找到该引擎的 CLI（Gemini：`AGY_BIN`、`~/.local/bin/agy`、`PATH`） |
| `AUTH_REQUIRED` | CLI 在，但没登录（出现在运行的 `reason` 里） |
| `CONFINEMENT_UNAVAILABLE` | 只读约束建立不起来（快照失败、沙箱起不来），这次不启动 |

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
           codex.log                   worker 日志（两个引擎同名）
           raw/turn-001.stdout.jsonl   agy 的原始输出，留作证据和升级后的核对
           result.md  exit_code
```

Gemini 的运行放在 `.engines/` 下，旧版本的 codex-task 扫描 `runs/*/meta.json` 时看不到它们，回退版本不会把它们当 Codex 运行处理。`find`、`list`、`tasks` 默认只看 Codex，`--engine gemini` 或 `--engine all` 扩大范围；`close`、`sweep` 用 `--engine gemini` 处理 Gemini 的任务和遗留快照。

机器的并发上限（策略 `max_concurrent`）只数 Codex 的运行：它管的是本地编译和跑测试的负载，Gemini 只读、本地几乎不耗资源，既不计入，也不受它限制。

## 策略文件

格式不变，也不加新键（旧版本遇到未知键会拒绝运行，两台机器升级不同步时会出事）。审查任务单的句子（`review_phrases`、`confirm_phrase`）对两个引擎的 `--role review` 都生效；`review_rounds` 按 `(引擎, 任务)` 计；`effort`、`design_model`、`sandbox`、`network_access`、`ops_root`、`deny_read`、`max_concurrent` 只管 Codex。

## agy-ask

仓库里的 `agy_ask.py` 是原来 `agy-ask` 的同步入口：参数（`--xhigh`、`--model`、`--name`、`--resume`、`--prompt`/`--prompt-file`、目录）、标准输出（只有答案文件的路径）和失败时的非零退出都不变。内部启动一个 Gemini 运行并等它结束；`--name` 只当标签，不占任务名，所以同名的 `codex-task start --task <名字> --new` 照样能建任务。它仍在 `$AGY_ASK_STATE`（默认 `~/.local/state/agy-ask/<时间>-<名字>/`）留下 `answer.md` 和带 `conversation`、`run` 的 `meta.json`，依赖这个目录的脚本不受影响；`--resume` 认新旧两种目录。

## 取舍

和另外两份独立方案（同一份任务单，分别由 Codex 的独立方案模型和 Gemini 给出）合并后的决定：

- 三份一致：命令名不变；引擎适配层和与模型无关的核心分开；任务按 `(引擎, 任务名)` 隔离；Gemini 只读、不能分叉、运行中不能插话；没装某个 CLI 只影响用到它的命令；策略文件格式不变；`agy-ask` 留成兼容入口；分阶段、每阶段可回退。
- Gemini 的接口用 `agy -p` 的 stream-json，不用 `agy acp`。实测两者都逐条报告工具调用；ACP 还能让我们逐条裁决权限、取消本轮、知道上下文大小，但一轮进行中再发提示会让上一轮立刻结束、新一轮久久不结束，而且续接时换工作目录没有验证过。print 模式每轮一个进程，换快照、中断（结束进程组）都简单，已经在 agy-ask 里长期用着。适配层留好了，以后换成 ACP 只改 `engines/gemini.py`。
- 运行中的普通 `send` 对 Gemini 直接拒绝，不悄悄排队：调用方插话通常是为了马上纠偏，排队会让它误以为已经生效。
- 引擎可由 `gemini-` 开头的模型名推出，矛盾时报错；不从其他模型名推（agy 也提供非 Gemini 的模型）。
- 不加"一条命令同时起两份独立方案"的子命令：两份方案本来就是两个运行，各自要跟踪、各自可能失败，合成一条命令只会把其中一份的失败藏起来。
- Gemini 的运行另放 `.engines/gemini/`，不和 Codex 平铺：保证回退到旧版本时不出错。
- 非 git 目录改成先复制再给 agy（原来是原地打开）：只读约束不再依赖 agy 自己的沙箱。

## 测试

- `tests/fake_server.py` 照旧覆盖 Codex；新增 `tests/fake_agy.py`（`AGY_BIN` 指过去），按提示里的关键词演出：秒回、阻塞（测 watch、queue、interrupt、stop、并发上限）、命令被拒、空回答、没登录、崩溃、乱码、没有 result。
- 快照：已暂存、未暂存、已删除、未跟踪的文件，子目录启动，无提交的仓库，非 git 目录，`.agents/` 钩子被去掉，导出失败时 agy 没被调用，结束后快照被删。
- 隔离：同名任务两个引擎各自 `--new`；Gemini 的审查不占 Codex 的审查轮数；没有 agy 时 Codex 的全部测试照常通过；旧的 Codex 运行和旧的 agy-ask 目录照常能读。
- 真实冒烟（`tests/smoke_gemini.py`，没装 agy 就跳过）：读出快照里的标记、续一轮、改动已跟踪文件后再续一轮看到新内容、被拒命令、中断。

## 分阶段

1. Gemini 引擎：`task_gemini.py`（快照和每轮的驱动）、`task_engines.py`（选引擎、能力表、找 CLI、把中立事件读成 Codex 的形状）；`task_server.worker` 按 `meta.engine` 分派，`task_lifecycle` 的续接规划可传入引擎自己的会话判断；Codex 的代码路径不变，现有测试全过。
2. `agy_ask.py` 兼容入口，`tests/fake_agy.py`、`tests/test_gemini.py`、`tests/smoke_gemini.py`。
3. 合并后由维护者更新各台机器的安装和调用方的规则，再切换调用写法；`agy-ask` 一直保留为薄入口。
