# codex-task 内部机制

用法见 [README](../README.md)。本文记录运行机制、审计规则和资源限制的细节。

## 启动并跟进

```bash
task_dir=$(mktemp -d)
codex-task template > "$task_dir/task.md"
# 将本次任务填入这份新文件，写入成功后再启动。
sha256sum "$task_dir/task.md"
# 在 Claude Monitor 内运行，首行是启动 JSON，后续各行是里程碑。
codex-task start --task fix-x --new --cwd "$repo" --prompt-file "$task_dir/task.md" --watch --cursor claude
codex-task find --label fix-x --cwd "$repo" --running
# Monitor 到期或调用方重启后，使用同一 run 和游标重新挂载。
codex-task watch "$run" --cursor claude
codex-task send "$run" '请补验刚发现的边界情况'
codex-task send "$run" --queue '完成后再核对测试结果'
# 在 Monitor 中发送复核意见；后续 watch 和 report 使用首行 JSON 返回的 run。
codex-task send "$run" '请修复复核发现的问题并补测试' --watch --cursor review
codex-task progress "$run"
codex-task wait "$run" --timeout 540
codex-task report "$run"
codex-task report --full "$run"
codex-task audit "$run"
```

## 任务与会话

每次 `start` 必须带 `--task 名字`（小写字母、数字、`._-`，最长 64）。第一次用 `--new` 建任务；任务已存在时再加 `--new` 会被拒绝，名字不存在又没加 `--new` 也会被拒绝并列出已有任务。

- **work（默认）**：同一任务的各轮复用一个 Codex 会话。上一会话已归档、找不到，或上一轮上下文超过窗口的 50%（`CODEX_TASK_ROLLOVER`）时，自动新开会话，提示词前面带交接：原始任务单、上一轮最终报告、`git diff --stat`。
- **review**（`--role review --readonly`）：每轮新开会话，结束后由清扫归档，不复用。
- 同一任务已有运行中的 work 时，第二次 `start` 被拒绝，请改用 `send`；两个调用方同时启动同一任务，只有一个能成功。
- `send` 给已结束的 run：会话已归档时拒绝，改用 `start --task`。

```bash
codex-task tasks                 # 每个任务的状态、run 数、未归档/已归档会话数
codex-task close fix-x           # 任务完成：归档它的全部会话；有运行中的 run 时拒绝
codex-task sweep                 # 预览将回收的运行和将归档的会话
codex-task sweep --apply         # 回收并归档
```

策略文件（README）可以规定审查任务单必须包含的句子、每个任务的审查轮数和一轮 `--confirm` 确认审。没有策略时不限。`review_rounds` 按引擎和任务统计，再按会话去重。失败且无最终答复的运行不占轮数，已完成的运行照常计数。

`codex-task attest RUN` 输出一次运行的固定格式记录（`codex-task-attest-v1`：角色、是否确认轮、只读结果、退出码、会话、仓库 git 目录、HEAD、结束时每个改动文件的 SHA-256、运行期间文件是否变化 `tainted`），提交钩子可以据此核对审查确实发生过、审查时的文件内容就是要提交的内容。审查的 `result.md` 缺失或只有空白时，`attest` 一律拒绝出具回执，包括状态为 `done` 的审查。

Codex、Gemini CLI 和 Claude 的 `result.md` 保存同一运行里最近交付的非空最终答复。Codex 旧服务端省略阶段或传 `null` 时，整轮无阶段标记且成功结束才采用最后一条非空助手答复。进度消息保留在事件记录中。Gemini CLI 和 Claude 识别到成功的答复事件便保留正文，子进程的退出码另存为 `cli_exit_code`。后续回合失败、子进程非零退出或 worker 失联时，运行仍报告失败。异常收尾先从当前运行所属会话的事件恢复已交付的最终答复，再写入失败状态和 `exit_code`。

worker 的 PATH 最前面是 `git-guard/`，里面的 `git`、`ssh`、`claude` 替身按策略文件的 `protected_repos`、`blocked_ssh_hosts`、`block_claude` 拒绝相应操作（`git commit`/`push` 加 `--no-verify` 也一样）；没有策略时直接转给真正的命令。

清扫跳过运行中的会话；对象是本工具记录过的会话中已结束的 review、已 close 的任务和最后活动超过 24 小时（`CODEX_TASK_IDLE_HOURS`）的会话，以及 Codex 索引里本工具没记录、也不是用户自己开的、闲置超过 24 小时的线程（子代理、脚本或早期运行留下的；`task_lifecycle.untracked`）。是否已归档每次都从 `$CODEX_HOME` 的会话目录实时判断，不另存标记，所以可以重复执行。之后再 `start` 同一任务会在新会话里带交接继续。

将启动 JSON 中的 `run` 用作后续的 `$run`。核对提示文件 SHA、`prompt_sha256` 和 `first_user_message_sha256`。后者来自当前运行第一回合的用户消息。启动会等到收到回显或观察到模型开始工作。协议未回显、运行先结束或等待满 120 秒时，该字段可为 `null`。发现两个 SHA 不一致时 worker 报错并结束。

需要跟进的任务由主 Claude 直接在一个 Monitor 调用中执行 `start --watch --cursor claude`。首行 JSON 给出 run，写锁拒绝、提示 SHA 不一致等启动失败会给出结束行并返回非零。运行中主 Claude 可用 `send` 插话，结束后读 `report RUN` 摘要，需核查某条命令时再读 `report --full RUN` 或 `audit RUN`。只有无需中途跟进的后台任务才交给 haiku 子代理，子代理只返回摘要报告。

复核时用一次 Monitor 调用执行 `send RUN MESSAGE --watch --cursor review`。首行是 JSON 回执，后续是里程碑和结束行。原运行已结束或正在收尾时，回执里的 `run` 是子运行，跟踪从子运行起点开始。原运行仍在工作时，回执里的 `run` 是当前运行，新游标从本次发送前的位置开始，已有游标从上次输出的位置续读。`--message-file`、`--queue` 和 `--interrupt` 可照常使用。Monitor 到期后用 `watch <回执里的 run> --cursor review` 续接，结束后读取这个 run 的摘要。发送被拒绝时会输出错误回执和结束行，并返回非零。

单独运行 `watch RUN --cursor NAME` 首次从当前末尾跟踪，之后从上次已输出的位置补读。与 start 连用时从任务起点跟踪。同名游标在一个运行中只允许一个活跃读者；当前 Monitor 已在跟踪时直接用普通 `send` 插话即可。若对活动运行执行 `send --watch` 时指定的游标正被占用，命令会在投递消息前报错。位置保存在运行目录的 `.watch-NAME.json`，重挂使用相同的 `--commands` 设置。以完整行为单位刷新并保存位置；Monitor 正常终止或收取 TERM 时会先完成正在输出的里程碑。stdout 接收方和游标文件无法跨进程事务提交，强制 KILL 或主机故障发生在刷新和保存之间时，重挂可能重放最后一次输出。

无游标时 Claude Monitor 可直接运行 `codex-task watch "$run"`。每条提醒独占一行。实时跟踪和回放均按记录时间穿插显示事件和插话回执，缺少时间戳的旧记录使用文件修改时间估计。默认跟踪新增事件，可用 `--commands` 加上失败或超过 60 秒的命令，`--from-start` 回放，`--stall-minutes N` 设置无事件提醒间隔（默认 10 分钟）。`--follow-children` 在结束后等候两秒并跟随已发现的最新子运行。结束行给出任务的退出码。更多选项见各子命令的 `--help`。

## 运行结束通知

用户策略中的 `notify_command` 是可执行文件和参数组成的 JSON 字符串数组。`notify_origin_env` 是按优先级排列的环境变量名。配置命令后，每个新运行从发起方环境中取第一个非空值，并把变量名、变量值、argv 模板和可执行文件的绝对路径一起保存到 `meta.json`。相对路径与 `PATH` 查找以启动时的环境和工作目录为准。启动时找不到可执行文件，终态通知会记录失败。缺少发起方标识的运行跳过通知。`send` 插入活动运行时继续使用该运行的记录。对已经结束或正在收尾的运行执行 `send` 会创建子运行，子运行记录本次 `send` 的配置和标识。

发送命令使用运行记录中的 `notify_env`。其中保存启动时的 `PATH`（相对项转为绝对路径），以及已设置的 `HOME`、`LANG`、`LC_ALL`、`LC_CTYPE`、`XDG_RUNTIME_DIR` 和 `DBUS_SESSION_BUS_ADDRESS`。普通发送进程和 systemd 发送服务都使用这份环境。

命令以运行目录为工作目录。首项为固定的可执行文件，其余每项独立替换并作为一个参数传递，直接执行 argv。替换只做一遍，保留空格、引号和 shell 特殊字符。可以用以下占位符。

| 占位符 | 值 |
|---|---|
| `{origin}`、`{origin_env}` | 启动时保存的发起方标识及其环境变量名 |
| `{run_dir}`、`{run_id}` | 运行目录及该目录的名称 |
| `{task}`、`{engine}`、`{role}` | 任务名、引擎、角色 |
| `{status}`、`{reason}` | 运行终态与原因。终态为 `done`、`failed`、`rejected`，停止、打断等情况由原因区分 |
| `{summary}` | `result.md` 第一行。NUL 替换为 U+FFFD，按 UTF-8 保留最多 300 字节，截断处只保留完整字符，不加省略号。报告为空时传空字符串 |

摘要限制只作用于通知参数，完整答复仍保存在 `result.md`。

worker 和异常恢复路径先写最终答复、终态和待发记录，再拉起独立的发送进程。发送进程只使用运行记录里的通知配置，负责启动命令、处理 5 秒超时并回收子进程。systemd worker 及退出回调会通过独立的用户服务启动发送进程。终态生产者和查询命令在拉起发送进程后即可返回。systemd 退出回调和 `sweep --apply` 也会处理已有终态但尚未尝试的通知。默认清扫 Codex，其他引擎用 `sweep --engine ENGINE --apply`。从受管理运行目录以外查询复制的记录时，仍可恢复答复和终态。通知要求运行位于受管理目录内，并且记录包含启动时保存的通知配置。

每个运行在 `meta.json` 的 `notification` 字段记录待发状态、通知尝试和结果。发送进程在启动命令前独占领取，防止重启、重复事件或并行清扫时再次执行。已知局限是发送进程在领取后、启动命令前崩溃可能导致漏发。若进程在领取后未能记下结果，下一次清扫会记为 `unknown` 并停止重试。外部命令的交付与本地记录无法原子提交。

## 后台资源

每个新 worker 在用户 systemd 的 `codex-task.slice` 下启动独立的临时 service。调用方服务重启后，可用原 run 路径继续插话或查询。正常退出或失败后 systemd 自动回收 service。可用 `CODEX_TASK_SLICE` 指定用户 slice，例如为集成测试分配独立的临时 slice。运行时可用 `systemctl --user status <unit>` 查看整个进程树。

| 环境变量 | 默认值及单位 |
| --- | --- |
| `CODEX_TASK_CPU_PERCENT` | 可用逻辑核的约三分之一，按整核取整。100 表示一个核，本机默认 900 |
| `CODEX_TASK_MEMORY_MIB` | 可见物理内存的一半，按 GiB 取整。本机默认 16384 MiB，每个运行另限交换空间为内存上限与 1024 MiB 中的较小值 |
| `CODEX_TASK_NICE` | 10，可选 0 到 19。systemd 下 I/O 调度为 idle |

启动时读取用户 manager 自己的 cgroup.controllers。已委派 cpu 时设置 CPUQuota 和 CPUWeight=20，由调度器选择可用核；单元实际缺少配额或权重时 worker 会收窄亲和范围。仅委派 memory、pids 的 WSL 使用 CPUAffinity，小数核请求向上取整。报告以 cpu_policy=quota-weight 或 affinity 标明实际路径。每个任务单独计量。meta.json 记录请求配额、实际亲和列表、cpu.max、cpu.weight 及内存限额。

worker 在退出前读取自己单元的 memory.peak、memory.swap.peak、pids.peak、cpu.stat usage_usec。异常退出由 ExecStopPost 采样。摘要和完整版都显示峰值、CPU 秒及平均占用核数（CPU 秒除以自启动计时以来的墙钟秒数）。旧记录、内核缺少的计数或共享 cgroup 的 fallback 显示未知。worker 每 250 毫秒检查内存，达到 memory.max 的 80%、90% 各记录一次里程碑，memory.events 的 high、max 累计值增加时也记录增量。每条都带当前量、内核峰值与上限，watch 离线时同样记入事件。瞬时峰值可能在回落后才被观察到。

用户 manager 不可连接时，worker 以新会话继承调用方 cgroup、降低 nice 优先级并收窄亲和范围（在不支持 CPU 亲和和 cgroup 的 macOS 上仅降低 nice 优先级，且 `cpu_policy=none`）。报告会标记 fallback。这种模式的存活期和内存约束取决于调用方。可连接的 manager 拒绝单元配置时，启动会返回错误。进程存活、僵尸态与 PID 复用校验在 Linux 读取 `/proc/<pid>/stat` 与 `/proc/<pid>/cmdline`，在 macOS 通过 `libproc` (`proc_pidinfo`) 与 `sysctl` (`KERN_PROCARGS2`) 完成。

worker 与 app-server 使用同一份环境白名单。systemd 从匿名凭据文件读取后用该环境执行 worker；fallback 在创建子进程时使用同一规则。保留用户、PATH、临时目录、标准语言区域、时区、XDG 路径、D-Bus、SSH agent、WSL 互操作和显示、HTTP(S)/ALL/NO 代理（大小写）、CA 证书配置，以及 CODEX_HOME、CODEX_SQLITE_HOME、OPENAI_API_KEY、OPENAI_BASE_URL 和本工具的运行与资源设置。完整键名见 task_resources.py 的 WORKER_ENV。Claude 会话、调用方线程 ID、GitHub/Anthropic 等调用方令牌及未列出的变量均剔除。调用方与用户 manager 各自的环境不变。

### 后台浏览器

独立 worker 没有 Codex Desktop App 宿主，所以启动 `app-server` 时会用进程级 `-c` 关闭 `unified-computer-use`、`browser`、`chrome`、`computer-use` 桌面插件，以及 `node_repl` MCP 服务。`start --browser chrome` 会再启用预先登记的 `playwright-extension` MCP 服务，通过 Playwright Chrome 扩展连接本机 Chrome。

`meta.json` 保存 `browser` 和实际的 `cmd`，启动 JSON 也会返回 `browser`。对已结束的运行执行 `send` 时，子运行继承原模式。旧记录缺少 `browser` 时按 `none` 启动。

### worker 的敏感路径屏蔽

默认屏蔽 `~/.claude/.credentials.json`；策略文件的 `masked_paths` 追加路径（支持 `~/` 和 glob），`masked_ssh_identities_of` 列出的主机会用 OpenSSH 解析其生效的 IdentityFile 一并屏蔽。每次启动只枚举现存路径。agent 定义目录和 Codex 状态目录仍可用。

调用方可用 `CODEX_TASK_MASK_ADD`、`CODEX_TASK_MASK_REMOVE` 增删路径。值为 JSON 字符串数组，支持绝对路径、`~/` 和 glob，去除规则最后应用。例如 `export CODEX_TASK_MASK_ADD='["~/.config/example/private *.json"]'`。修改清单适用于后续启动的 worker。

启动器在临时用户单元里用普通文件探测 `PrivateUsers=yes` 和 `InaccessiblePaths=`。worker 在启动 app-server 前核对自身挂载表和逐路径读取权限。摘要的 `== resources` 显示机制和实际屏蔽路径，完整版的 `path_mask` 保留 requested、effective、status 和降级原因。用户 manager 不可用或探测失败时，为兼容现有无 manager 的运行方式，启动继续，stderr 和报告标明降级。实际单元配置被拒绝或 SSH 路径解析失败时，启动报错。历史单元的屏蔽状态显示 unrecorded。

该保护覆盖 worker 挂载命名空间内的路径访问。同一 Unix 用户的其他服务、已有 SSH agent 授权以及启动后新增的匹配文件仍有独立的访问边界。需要抵御同 UID 非受信任程序时，应使用独立系统身份。

## 并行规则

默认每个 Git 工作树根目录只接纳一个写运行，非 Git 目录按实际 cwd 区分。所有调用方应使用同一个运行目录（可通过 `CODEX_TASK_RUNS` 指定）。`--readonly` 声明代理只读，由报告核对。无宿主验真的只读运行允许并行。带宿主验真的只读运行从准入到验真结束都与写运行互斥，包括带 `--allow-concurrent` 的写运行。普通写运行之间可用 `--allow-concurrent` 显式允许并发。发送到已结束的运行会继承标签和只读声明，并重新检查写锁。一次性的并发例外限于原运行。旧运行按写模式核对，失效 worker 不占用写锁。同一 Codex 会话的独占限制仍适用。

写锁拒绝的启动保留回执和日志，默认从 `list` 和 `find` 隐藏。`list --include-rejected` 可查看标记为 `rejected` 的记录。

## 阅读审计

默认 `report` 的整个 stdout 最多为 8192 个 UTF-8 字节，截断时保留完整字符。首行给出需关注、远端未判定、本地未判定、预期内写入和只读五个数。前四层各按命令去重，一条命令里的不同行为可以分别计入多层。只读只计全部判定均为读取且无需特别关注的命令。普通未命中的查询不计入审计数。

`report` 在顶部列出运行状态、退出码、工作区改动数和宿主验真结果，随后预览前五条改动路径。越界写、敏感路径、root 登录、Git 历史或配置变更、服务控制等按条列出，超出预算的条目会标出数量和 `audit` 入口。`#N` 是审计中的第 N 条 shell 命令或文件变更事件。有需关注或远端未判定项时，本地未判定按规则列编号，其余时候只显示总数。普通 project/temp 写入按规则计数。

fallback 模式下，如果没有资源异常、限额告警、生效的路径屏蔽或实测用量，资源摘要只占一行，保留 nice 值和路径屏蔽状态。`report --full` 可查看完整资源记录。

worker 发布退出码前写入 `brief.json`。版本 1 记录完整答复的 SHA-256 和字节数，并提取「结论」「改动摘要」「前提变动」「未验证边界」四个二级标题下的内容。解析会跳过围栏代码块里的标题。没有匹配标题的答复在 1 KiB 内原样收录，超过时保留开头和结尾并标出省略字节数。验真摘要读取 `verify.json`。如果简报缺失、格式损坏或答复摘要校验失败，报告会分块读取 `result.md`，当场生成简报。历史运行目录不会因此更新。新会话交接也使用简报，完整答复原样保存在 `result.md`。

同时有前后快照和事件流时，会逐路径列出没有对应事件的工作区净差异，以及未体现在快照中的成功 fileChange，并在需关注数中每项计一条 `#S`。成功的单条 shell 命令或全成功的 && 链直接写入同一路径，可以解释快照差异。条件分支、失败命令和只在 Python AST 中发现的潜在写入不抵消差异。已提交或恢复的文件也可能出现在差异中。该项描述两种记录的差别，需要结合命令判断。

`audit RUN` 输出完整的审计 JSON。`report --full RUN` 同时展示运行身份、资源、控制回执、验真明细及日志路径、文件快照和完整答复。每项 findings 含 rule、effect、target、reason、possible_write。effect 表示命令意图，write 和 unknown 都要求复核。命令层汇总优先级为 write、unknown、read。退出码来自整个命令事件，不能单独证明管道中某一步生效。文件变更事件和 Git 或非 Git 的前后快照提供独立证据。共享目录中的并发改动也可能进入快照。

MCP 调用用 `#M1`、`#M2` 等独立编号记录在 `mcp_calls`。审计按线程、轮次和调用 ID 配对开始与完成事件。缺 ID 的事件只有在能唯一配对时才会合并。调用完成、没有错误且 `readOnlyHint` 为布尔值 `true` 时，调用效果才记为 `read`。其余调用记为 `unknown`，会清除暂存的脚本源码推断，并使没有明确变更证据的只读运行判为「只读未证实」。已确认的文件或 Git 变动仍判为「越界」。审计只保留工具标识、状态、耗时和简短错误类别，不复制参数、返回结果或错误消息。

Codex App Server 拒绝含 NUL 字节的命令时，事件可能用 `<command included NUL byte>` 作为 `command`，并在 `commandActions[].command` 中保留原文。只有动作原文实际含有 NUL 字节时，命令正文为该占位符或自身含 NUL 才会收到 NUL 专用诊断。JSONL 中解码为 NUL 的 `\u0000` 转义是字节证据，解码后仍是字符序列的 `\\u0000` 和占位符字样都只是文本。正文自己含 NUL、缺少动作字节证据时，审计仍标为 unknown 并显示通用语法原因。普通命令正文照常解析。

只读运行的报告头与审计 JSON 给出三档结论，新运行的 `meta.json` 保存 `readonly_verdict` 及兼容字段 `readonly_violation`。启动时为未证实，收尾时结合终态证据判定。旧记录查询时按同一规则重算，并注明来源。

| 结论 | readonly_violation | 证据 |
| --- | --- | --- |
| 越界 | true | 工作区或 Git 快照变化、成功的文件变更事件、成功且可定位的直接写命令，或匹配写操作的提交、单元启动回执 |
| 只读未证实 | null | 存在 unknown、仅有写意图、快照降级或缺少事件或快照覆盖 |
| 只读通过 | false | 已取得对比快照和事件记录，审计未发现上述写入或疑点 |

目标以本次运行的 repo_key 或 cwd 为基准。project 优先于其所在的临时目录；独立的 /tmp、/var/tmp、/dev/shm 目标归为 temp，其他本机路径为 local-other，远端为 remote:别名。命令的 cwd、字面量 cd、连续 git -C、常见路径变量、重定向及传输两端分别解析。路径仅按记录中的拼写归类，历史符号链接、运行时挂载和别名可能改变实际目标。无法定位时用 unknown，动态主机用 remote:?。root 身份的远程登录单独列为 root login。apply_patch 在工作区外的源和移动目标也列入命令审计。

分析器按 shell 词、引号、重定向与 heredoc 读取记录。嵌套 shell 和 SSH 分享同一套规则，最多展开 6 层；更深层或未知远程程序标为 unknown。程序源码、测试样本与操作手册中的文字不直接作为已执行命令。Python 的 -c、标准输入和已记录脚本使用 AST 静态分析，支持常见读取、写入/删除/重命名、字面量 argv 路径、subprocess 和 os.system。可识别的子命令沿用 shell 审计规则。动态调用、导入、参数或源码不足时保留 unknown。对于脚本文件，只复用本运行已记录的 heredoc，按顺序追踪覆盖、失败与重叠执行。SSH 标准输入也可读取路径、身份和时间可核对且自运行启动以来未变的本地普通文件；变更过的文件或符号链接保留 unknown。单份脚本最多 128 KiB，递归、AST 深度与重复脚本的累计展开都有上限。静态结果按命令意图解释，Python 条件分支及函数体里的操作不等于实际执行。被恢复的短暂修改可能没有快照差异。旧 exec 日志支持多行命令；缺失的退出码、token、时间或历史工作区差异会标明。

Git 只读运行在启动、收尾和实时查询时，各给忽略文件扫描 15 秒（环境变量 `CODEX_TASK_IGNORED_SECONDS` 可改）和 100 万个路径的预算。扫描完整时逐文件比较大小、模式、mtime 和 ctime，跳过运行记录目录。超出任一预算或读取失败时立即停止这次扫描，丢弃部分清单，任务继续。启动快照降级时，CLI 在启动预检阶段向 stderr 回显运行编号和降级原因；stdout 的启动 JSON 仍按提示回显规则返回。写运行跳过这项扫描。

`meta.json` 的 `ignored_snapshot.before` 和 `after` 分别记录起止扫描的状态、原因、覆盖范围、看到的路径数和耗时。`entries_seen` 是 Git 已返回并检查到的路径数，Git 枚举超时可为零。任一端降级时，报告显示“忽略文件快照已降级”，该部分判定为未知。此时 `workspace_changes` 只统计其余路径；若有其他越界证据，总判定仍为真，否则摘要显示 `readonly_violation=unknown`，审计 JSON 中为 `null`。已有的完整快照仍按原覆盖范围比较。

### 受信任的命令包装器

`trusted_command_wrappers` 是可选策略，默认是空数组。只应登记发起方信任、按指定载荷字段执行命令的包装器。路径支持 `~` 展开，也可以给脚本配置 64 位十六进制 SHA-256 来固定版本。

```json
{
  "trusted_command_wrappers": [
    {
      "id": "example-wrapper",
      "interpreter": "/usr/bin/python3",
      "script": "~/bin/example-wrapper.py",
      "argv_prefix": ["run", "--payload"],
      "payload_encoding": "base64url-json",
      "command_field": "command",
      "allowed_payload_keys": ["command"]
    }
  ]
}
```

审计仅对字面路径和实际路径均匹配的单条命令尝试解包，可带无选项的 `exec` 前缀。Codex 记录的系统 shell 启动器可以位于最外层，例如 `/bin/zsh -lc '…'`。启动器只接受 `-c` 或 `-lc` 和一个字面量命令串。包装器参数必须正好是配置的 `argv_prefix` 和一个载荷，外层不能有重定向、命令拼接或变量展开。base64url 载荷最多 64 KiB，解码后最多 48 KiB，须是 UTF-8 JSON 对象且只能包含白名单中的键。解包最多一层，内层命令仍按普通 shell 规则检查。无法验证调用时保留未判定证据。历史报告的命令明细按查询时的策略和磁盘脚本核对，只读结论优先取代理阶段已保存的判定。

## 宿主验真

每条 `start --verify-cmd COMMAND` 由发起方提供，最多 16 条，每条最多 8 KiB。CLI 用 POSIX 引号规则分词，并拒绝未加引号的 shell 拼接和重定向。确实需要管道时，可显式写 `--verify-cmd "sh -c 'printf ok | grep ok'"`。`--verify-timeout SECONDS` 只接受正整数，默认 120 秒。运行保存版本化的 `verify_plan`。通过 `send` 继承宿主命令时，父运行必须是对应引擎受管运行根目录的直接子目录。子运行重新校验计划版本、命令及限额，并记录父运行 ID。消息正文只发给模型。

启动器在每个新运行目录中以 `0400` 权限独占创建 `verify_plan.json`，写入完整计划后才发布 `meta.json` 并在其中登记计划文件。worker 启动和 `send` 继承时都检查两份记录。计划内容不同、格式无效或缺少其中一份，都会报错。早于宿主验真功能、没有计划字段和文件的旧运行按空计划续接。

引擎成功退出后，worker 先固化工作区快照及代理阶段审计，再在原工作区按顺序执行宿主命令。命令组总时限为 600 秒。单条超时时，worker 终止该检查的进程组，组时限耗尽时标记剩余检查为跳过。失败、超时或无法启动会将任务退出码设为 `1`，原引擎结果保留在 `meta.json` 的 `engine_outcome`。宿主检查不会改写已算出的只读结论。

每条验真命令在独立进程组中执行。worker 先把组长 PID、PGID 和进程启动标识写入 `verify_pgid.json`，再通知监督进程启动命令。worker 意外退出后，恢复程序核对本机受管运行的组长身份，清理仍在运行的进程组。只要组内还有可运行的进程且身份无法核实，同一工作区的后续写任务就会被拒绝。确认组已退出后才删除活动记录。验真期间执行 `stop` 会终止当前检查并跳过剩余命令。

`verify.json` 记录检查状态、退出码、输出字节数及截断标记。每条命令的 stdout 和 stderr 合并保存在 `verify/vN.log`，每个日志最多保留首尾共 128 KiB。宿主按自己的进程权限执行发起方声明的命令，因此命令可以改动工作区，这些改动发生在代理快照之后。`report`、`wait`、`audit` 和 `sweep` 仅读取验真记录，不会重跑命令。运行目录由本机单一 UID 管理。只读计划文件可以发现单独修改元数据的情况，同 UID 进程仍可修改权限或替换目录中的两份文件。能写入运行目录的同 UID 程序也在调用方的信任范围内。

## 测试

`python3 -m unittest discover -s tests -v` 使用临时目录和假服务端。`python3 tests/smoke.py` 会启动真实模型，在本工具的临时克隆中验证写锁、只读并行、插话、推送和提交审计，保留证据路径。


`python3 tests/effect_smoke.py` 在临时仓库修改一行，检查系统查询、仓库外写入/删除以及原生 Codex 进程的环境变量名，随后清理目录和测试 slice。

`python3 tests/restart_smoke.py` 使用真实模型和两个临时用户单元，重启调用方后校验同一个 worker、shell cgroup、插话、查询及临时仓库中的文件结果。结束时清理测试环境。

`python3 tools/benchmark.py` 对现有运行目录逐条计时，每类命令默认重复三轮，输出逐运行秒数和各轮总耗时的中位数。已结束记录完整回放 watch，活动记录测量首条回放里程碑；五秒内无里程碑时输出说明。`--completed-only` 可固定比较已完成记录；list、find 始终测量一次全目录查询。通过 `--cli`、`--runs`、`--repeat` 可复用同一脚本测量不同版本。
