# codex-task

在后台跑模型任务的命令行工具，有四个引擎：Codex（默认）、Gemini（`--engine gemini`，Antigravity CLI，只读）、Claude（`--engine claude`，Claude Code CLI，只做只读审查）和 Gemini App（`--engine gemini-app`，用 macOS 桌面 App 执行工作任务）。一个任务一个名字，同一任务的多轮自动复用会话（上下文太满时自动换新会话并带交接），审查轮每次新开只读会话，事后能查看 Codex 执行过的每条命令。适合由人或 Claude 这类代理来派活、跟进、审查。

## 环境要求

- Linux（含 Windows 的 WSL）或 macOS。
  - Linux：使用 `/proc`；有用户级 systemd 时每个任务在独立临时 service 中运行，支持 CPU/内存/IO 限额与敏感路径挂载屏蔽，无 systemd 时退化为普通子进程（`nice` + CPU 亲和）。
  - macOS：通过系统 `libproc`/`sysctl` 做进程存活、僵尸检测与 PID 复用识别；任务以独立会话子进程运行（降级为 `nice`，不提供 Linux systemd 的 cgroup 限额和挂载命名空间路径屏蔽）。
- Python 3.10+、git（建议 2.31+）。
- Codex CLI，已登录：`codex login`。按顺序查找 `CODEX_TASK_BINARY`、`~/.local/bin/codex`、`PATH` 中的 `codex`。
- 用 Gemini 时还要 Antigravity CLI，已登录（交互运行一次 `agy`）。按顺序查找 `AGY_BIN`、`~/.local/bin/agy`、`PATH` 中的 `agy`。只用 Codex 的机器不用装。
- 用 Claude 时还要 Claude Code CLI，已登录（交互运行一次 `claude`）。按顺序查找 `CLAUDE_BIN`、`~/.local/bin/claude`、`PATH` 中的 `claude`。

## 安装

```bash
git clone <本仓库地址> ~/.local/share/codex-task
mkdir -p ~/.local/bin
ln -s ~/.local/share/codex-task/codex_task.py ~/.local/bin/codex-task
ln -s ~/.local/share/codex-task/agy_ask.py ~/.local/bin/agy-ask      # 可选：同步问 Gemini 的入口
codex-task --help
```

## 用法

```bash
# 1. 写任务单（模板只是建议的结构）
codex-task template > task.md        # 审查用：codex-task template --review

# 2. 启动。第一次用 --new 建任务；--watch 会持续打印进展，直到结束
codex-task start --task fix-login --new --cwd ~/code/myrepo --prompt-file task.md --watch

# 3. 跟进（run 是启动时第一行 JSON 里的 "run"）
codex-task progress "$run"           # 最近的命令、改动、消息
codex-task send "$run" '顺便补一个测试'   # 运行中插话；结束后发送则续一轮
codex-task wait "$run" --timeout 540
codex-task report "$run"             # 摘要最多 8 KiB，--full 查看完整报告

# 4. 同一任务的下一轮：不加 --new，自动接着上一个会话
codex-task start --task fix-login --cwd ~/code/myrepo --prompt-file next.md

# 5. 审查：每轮新开只读会话
codex-task start --task fix-login --role review --readonly --cwd ~/code/myrepo --prompt-file review.md

# 6. 分叉：新任务从另一个任务的会话（或一个会话号）的副本开始，原会话不变
codex-task start --task ask-login --new --fork fix-login --readonly --cwd ~/code/myrepo --prompt-file question.md

# 7. Gemini：同样的命令，加 --engine gemini（或 --model gemini-…）；只读，同名任务和 Codex 各有各的历史
codex-task start --engine gemini --task login-plan --new --cwd ~/code/myrepo --prompt-file question.md --watch
agy-ask --name login-plan --prompt-file question.md ~/code/myrepo   # 等它答完，只打印答案文件的路径

# 8. 收尾
codex-task close fix-login           # 任务完成，归档它的全部会话
codex-task tasks                     # 所有任务的状态
codex-task sweep --apply             # 回收失联运行，归档已结束的审查、已关闭的任务和闲置会话
```

几条基本规则（代码里强制）：
- 每次 `start` 必须带 `--task 名字`；名字不存在要加 `--new`，已存在不能加 `--new`。
- 同一任务同时只能有一个写运行，有运行中的就用 `send`。同一个 git 工作树同时也只接一个写运行；只读分析加 `--readonly` 可以并行。
- 在 Codex 任务内部不能再启动或操控别的任务。
- `--fork` 只用于新建的工作任务：审查每轮都是全新会话；策略里指定的独立方案模型也不能分叉。
- 默认模型 `gpt-6.2-astra`、推理强度 `high`，可用 `--model`、`--effort` 改（Gemini 的默认模型见 `codex-task engines`）。
- Gemini 只读、不能分叉、运行中不能插话（用 `--queue` 或 `--interrupt`）；Claude 只做 `--role review --readonly`，每轮都是全新会话，不能续接、插话或分叉；做不到的事明确拒绝（`UNSUPPORTED`，退出码 2），没装它的 CLI 报 `ENGINE_NOT_FOUND`（退出码 3），都不影响 Codex。

后台任务需要操作 Chrome 时，可在 `start` 加 `--browser chrome`。该选项会为本次运行启用已在 `~/.codex/config.toml` 登记的 `playwright-extension` MCP 服务，通过 Playwright Chrome 扩展免弹窗连接本机日常 Chrome。`--browser` 默认为 `none`。用 `send` 续跑已结束的运行时会继承原运行的浏览器模式。

发起方可以在 `start` 中声明宿主验真命令，例如 `--verify-cmd 'python3 -m unittest discover -s tests -q'`。最多声明 16 条，单条默认限时 120 秒，可用 `--verify-timeout` 调整。宿主在引擎成功退出并完成代理审计后才运行这些命令，总时限为 600 秒。任一检查失败会让运行以退出码 `1` 结束。带验真的只读任务与同工作区写任务互斥，直到验真结束。`send` 从本机受管运行目录继承验真计划。

默认 `report` 的整个输出最多 8 KiB，包含运行状态、只读结论、宿主验真、MCP 调用摘要和最终答复简报。`report --full` 展示完整答复、审计和验真日志路径，完整答复也可直接从 `result.md` 读取。MCP 调用只有在完成、无错误且 `readOnlyHint` 明确为布尔值 `true` 时才按读取处理。

其他子命令（`find`、`list`、`watch`、`audit`、`attest`、`stop`、`interrupt`、`engines`）见 `codex-task <子命令> --help`；运行机制、审计规则和资源限制的细节见 [docs/internals.md](docs/internals.md)，各引擎的能力差别、Gemini 和 Claude 怎么保证只读、做不到的功能怎么拒绝见 [docs/engines.md](docs/engines.md)。

## 用 Gemini 后台改代码

在 macOS 上登录 Gemini App，按 ⌘H 隐藏窗口。使用以下命令安装桥接程序。

```bash
codex-task gemini-app install --print   # 可选，预览编译命令、LaunchAgent 配置和加载命令
codex-task gemini-app install
```

LaunchAgent 通过 `/bin/sh` 启动桥接，桥接运行期间 `sh` 一直是父进程。在「系统设置 → 隐私与安全性 → 辅助功能」为 `/bin/sh` 授权。桥接是否获得辅助功能权限，以 `codex-task gemini-app check` 的 `accessibility` 字段为准。桥接在 Aqua 会话操作隐藏的 App，从后台 tmux 也可以派活。

```bash
repo="$PWD"
codex-task start --engine gemini-app --task fix-login --new --cwd "$repo" --prompt-file brief.md --watch --cursor claude
codex-task send fix-login --prompt-file more.md
codex-task start --engine gemini-app --task q1 --new --readonly --cwd "$repo" --prompt-file ask.md
codex-task start --engine gemini-app --task r1 --new --deep-research --cwd "$repo" --prompt-file topic.md
```

工作任务可以读写项目、打补丁和跑测试。运行中追加任务用 `send --queue`，要立刻打断并改做另一件事用 `send --interrupt`。只问一句时，可以把仓库里的 `gemini-app-ask` 链接到 PATH，直接运行 `gemini-app-ask "问题"`。普通任务、模型选择和 Deep Research 都依赖 App 暴露的辅助功能控件。详见 [引擎能力、沙箱与排查方法](docs/engines.md#gemini-app-怎么跑)。

已使用 Antigravity CLI 后台改代码的用户可以继续使用 `agy-task`。

```bash
ln -s ~/.local/share/codex-task/agy-task ~/.local/bin/agy-task
run=$(agy-task start "$repo" --prompt-file brief.md)
agy-task wait "$run"
agy-task report "$run"
```

`agy-task` 还支持 `status`、`list`，运行记录位于 `~/.local/state/agy-task`。

## 可选：策略文件

不放策略文件时，除上面几条基本规则外什么都不限制。需要团队规矩时，写 `~/.config/codex-task/policy.json`（或用 `CODEX_TASK_POLICY` 指定路径），每项都可省略：

```json
{
  "effort": "high",
  "review_phrases": ["假设实现有错，专找反例"],
  "confirm_phrase": "只审第二轮之后的修复点",
  "review_rounds": 2,
  "design_model": "astra",
  "draft_markers": ["我的方案"],
  "protected_repos": ["~/code/production-repo"],
  "blocked_ssh_hosts": ["prod-*"],
  "block_claude": true,
  "masked_paths": ["~/.config/myapp/*.secret.json"],
  "masked_ssh_identities_of": ["prod-root"],
  "task_template": "~/.config/codex-task/task-template.md"
}
```

| 键 | 作用 |
|---|---|
| `effort` | 只接受这个推理强度 |
| `review_phrases` | 审查任务单必须包含的句子 |
| `review_rounds`、`confirm_phrase` | 每个任务最多几轮审查，按会话去重。失败且无最终答复的运行不占轮数，已完成的运行照常计数。审查的 `result.md` 缺失或只有空白时，`attest` 一律拒绝出具回执。达到上限后可开一轮 `--confirm` 确认审（任务单需含 `confirm_phrase`） |
| `design_model`、`draft_markers` | 用这个模型出方案时，任务单里不能出现这些词（防止把自己的草稿喂给独立方案） |
| `protected_repos` | Codex 在这些仓库里不能 `git commit` / `git push` |
| `blocked_ssh_hosts` | Codex 不能 ssh 到匹配的主机（shell 通配符） |
| `block_claude` | Codex 不能调用 `claude` 命令 |
| `review_model` | 审查（`--role review`）一律用 Codex 的这个模型：不写 `--model` 就用它，别的引擎和模型启动前拒绝，服务端实际跑的模型不符时运行失败，旧审查不能续接；独立方案用 `--readonly`、不加 `--role review` |
| `masked_paths`、`masked_ssh_identities_of` | Codex 读不到这些文件、以及这些主机的 SSH 私钥（需要用户级 systemd） |
| `task_template` | `codex-task template` 打印这份模板 |
| `notify_command` | 运行结束时执行的可选 argv 模板 |
| `notify_origin_env` | 启动时按顺序读取的发起方环境变量名，取第一个非空值 |
| `trusted_command_wrappers` | 受信任包装器的解释器、脚本及载荷格式。审计可静态解包一层并判断内层命令的效果。配置示例见 [内部机制](docs/internals.md#受信任的命令包装器) |

把下面两项加到用户策略文件，并在调用 `start` 或发起新一轮的 `send` 之前设置 `TASK_NOTIFY_ORIGIN`。示例中的 `notify-run` 由用户提供，接收发起方标识、运行 ID、任务名、终态和结论首行。

```json
{
  "notify_origin_env": ["TASK_NOTIFY_ORIGIN"],
  "notify_command": ["notify-run", "{origin}", "{run_id}", "{task}", "{status}", "{summary}"]
}
```

启动时将 argv 模板、解析出的可执行文件路径、发起方标识和通知所需的少量环境保存到运行记录。运行结束后由独立进程发送通知，即使没有窗口在跑 `wait` 或 `watch`。命令或发起方标识缺失时跳过。通知状态写入运行目录的 `meta.json`，命令失败和 5 秒超时都不影响运行结果。占位符、续接和异常回收规则见 [运行结束通知](docs/internals.md#运行结束通知)。

## 测试

```bash
python3 -m unittest discover -s tests -v   # 或 python3 -m pytest -q tests（用临时目录和假服务端，不调用真实模型）
```
