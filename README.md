# codex-keeper — Codex CLI 限额续跑守护

让 Codex CLI 在 ChatGPT 账户的 5 小时 / 每周使用限额用尽后**自动等待重置、自动 resume 同一会话继续干活**，直到任务完成。任务期间人可以去睡觉，重置那一刻（加缓冲）它自己醒来接着干。

## 原理

限额由 OpenAI 服务端强制执行，客户端无法绕过（官方支持渠道也明确不会手动重置，唯一途径是等待）。本程序不绕过限额，只做三件事：

1. **检测**：以 `codex exec --json` 非交互模式运行任务，解析 JSONL 事件流。限额报错出现在 `turn.failed` / `error` 事件的 `message` 字段里，锚点文案来自 openai/codex 源码（`codex-rs/protocol/src/error.rs` 的 `UsageLimitReachedError`）：
   - `You’ve hit your usage limit.`（Plus 5 小时 / 每周窗口用尽）
   - 重置时刻两种格式：`Try again at 3:15 PM.`（当天）/ `Try again at Dec 3rd, 2026 12:00 AM.`（跨天），无时刻时为 `Try again later.`
2. **等待**：解析出重置时刻就睡到那时 + 60 秒缓冲（防服务器时钟偏差）；解析不出就按 `--poll-minutes` 轮询。
3. **续跑**：用 `codex exec resume <thread_id> <续跑指令>` 从同一会话继续（thread_id 取自 JSONL 首条 `thread.started` 事件；拿不到时可用 `--resume-last` 兜底）。续跑指令默认要求 agent 完成后说 `TASK COMPLETE`，检测到该标记即结束循环。

命令形态与 JSONL 事件契约已对照 openai/codex 当前 main 分支核实（`codex-rs/exec/src/cli.rs`、`codex-rs/exec/src/exec_events.rs`、`codex-rs/exec/src/cli_tests.rs`）。

## 前置条件

- Python 3.8+（仅标准库，无第三方依赖）
- 已安装并登录 Codex CLI（`npm i -g @openai/codex` 或官方安装脚本），先跑一次 `codex login`（ChatGPT 账户登录），确认 `codex exec "echo hi"` 能正常执行
- 在目标任务目录（git 仓库）里运行

## 用法

### 图形界面（推荐）

```powershell
python codex-keeper\keeper_gui.py
```

- **新建任务**：直接粘贴任务指令；或**续跑已有会话**——自动读取本机 codex 的会话清单（扫描 `<CODEX_HOME>/sessions/` 下的 rollout 文件，标题取会话第一条用户指令），双击或“使用最新会话”即可续跑
- 参数全部图形化：自动审查（默认开）、锁定模型、沙箱、轮询间隔等；实时日志 + 状态栏 + “停止”按钮（stop 文件协议，最多 5 秒内响应）
- 界面只是外壳：实际执行的是同一个 `codex_keep_going.py`，关掉界面不影响守护进程继续跑

### 命令行

```powershell
# 基本用法：在项目目录里，任务指令作为参数
python codex-keeper\codex_keep_going.py "把 README 补全并修好所有失败的测试"

# 无人值守推荐：加 --approve-for-me（自动审查，官方说明该安全审查不消耗额度）
python codex-keeper\codex_keep_going.py --approve-for-me "重构 src/ 下的缓存层并跑通全部测试"

# 任务指令也可以从文件读（超长任务用 --prompt-file 避开命令行长度限制）
python codex-keeper\codex_keep_going.py --prompt-file task.txt
```

运行中随时 `Ctrl+C` 中断：thread_id 与轮数已持久化，下次直接运行同一命令会自动 resume 上次会话（无需重新下载上下文）。

## 关键参数

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--poll-minutes` | 15 | 报错无重置时刻时，轮询重试间隔（分钟） |
| `--grace-seconds` | 60 | 重置时刻后的缓冲（秒） |
| `--max-cycles` | 0（不限） | 最多续跑轮数上限，防止无限空转 |
| `--session <id>` | — | 直接续跑指定会话，跳过新建 |
| `--fresh` | — | 忽略已保存状态，开新会话 |
| `--continue-prompt` | 内置英文模板 | 每次 resume 发给 agent 的指令 |
| `--done-marker` | `TASK COMPLETE` | 完成标记（正则），匹配到即退出 |
| `--approve-for-me` | 关 | 透传 `--approve-for-me`；无人值守必开，否则 agent 需要批准的操作会卡住 |
| `--sandbox` | — | 透传 `-s`：`read-only` / `workspace-write` / `danger-full-access` |
| `--dangerously-bypass` | 关 | 透传 `--dangerously-bypass-approvals-and-sandbox`；**跳过全部审批与沙箱，等同官方警告的 EXTREMELY DANGEROUS，仅在你能整体兜底的隔离环境用** |
| `--model` | — | 显式指定模型；指定后每次运行（含 resume）都带 `-m` 同一值，全程严格不变 |
| `--run-timeout-seconds` | 0（不限） | 单次 codex 运行超时（秒），防挂死 |
| `--max-network-retries` | 30 | 连续网络类错误最多自动重试次数（0 = 不限）；网络错误已默认自动重试，无需开关 |
| `--retry-errors` | 关 | 所有非限额错误都按轮询重试（网络类错误无需此开关） |
| `--prompt-file` | — | 从文件读取初始任务指令 |
| `--stop-file` | — | 监视路径：文件出现即在下个检查点正常退出（GUI 停止按钮的协议） |
| `--on-limit` / `--on-resume` | — | 钩子：检测到限额 / 即将 resume 时执行的 shell 命令（可做桌面通知） |
| `--work-dir` | 当前目录 | codex 运行目录 |
| `--state-dir` | `<work-dir>/.codex-keeper` | 状态、日志、agent 最后消息的存放目录 |
| `--dry-run` | — | 只打印将执行的命令 |

## 行为细节（实测与兜底）

- 每轮结束打印 agent 最终消息（存于 `<state-dir>/last_message.txt`），输出记录在 `<state-dir>/last_run.stdout|stderr`、全程日志在 `keeper.log`、状态在 `state.json`。
- 模型策略：全程严格沿用任务原有模型。resume 时不传 `-m`，codex 会沿用会话自身的模型；仅当显式 `--model` 指定时，每次运行（新建与 resume）才统一透传同一值。即使限额报错提示 `Switch to another model now`，也保持原模型、等待重置，**绝不自动切换**。
- 成功的回合若未出现完成标记，**立即**开始下一回合（把额度用满）；限额出现后按重置时刻睡到点再 resume。
- 非限额错误（登录失效、配置错误等）默认终止并提示，防止程序对错误持续空转；**网络类错误（断网/超时/连接重置/网关 5xx 等）默认自动重试**（间隔 = min(轮询间隔, 2 分钟)，上限 `--max-network-retries`），合盖睡眠唤醒后断网也能自愈。
- 合盖睡眠期间进程被系统冻结；唤醒后自动恢复（等待按绝对时刻重新计算，网络错误自动重试）。若想合盖也继续干，需在系统层面禁用合盖睡眠（见下方“合盖设置”）。
- 一回合内撞上限额：官方说明允许当前回合继续执行完毕（fair-use），回合结束后本程序接管等待。
- 每周限额重置可能长达数天，等待期间每 10 分钟写一条进度日志；等待是分片睡眠（每 5 秒检查一次停止请求），可随时 Ctrl+C 或点 GUI 的“停止”。

## 测试

```powershell
python codex-keeper\test_codex_keeper.py
```

23 个用例：解析器单测（限额锚点、两种重置时刻格式、"in N units"、ISO、JSONL 契约、网络分类，样本取自上游源码真实文案）+ 守护进程端到端（限额→等待→resume→完成、无重置时刻轮询、模型级限额不换模型、网络自动重试与上限、认证错误中止、stop 文件协议、dry-run）+ GUI 纯函数（会话清单扫描与标题提取、参数构造，另有一项真实 Tk 窗口全链路冒烟）。会话扫描器已用本机真实 `~/.codex/sessions` 数据验证（Rust CLI 0.162 格式）。mock 只在本目录使用，不影响真实环境。

## 注意事项

- 本程序**不会**突破限额——命中后所有请求仍由服务端拒绝，程序只是让"等待"这一步不占你的时间。
- **版本兼容**：`--approve-for-me` 是 Codex CLI 0.149+ 才有的开关；老版本（如 npm 装的 0.130）exec 非交互模式**默认全自动审批**（源码 `AskForApproval::Never`）。keeper 与 GUI 会运行时探测已安装版本并自动适配：老版本自动省略该开关（GUI 勾选框禁用并说明）。若想给老版本加安全边界，可在 GUI 沙箱下拉选 `workspace-write`。
- **桌面版优先**：新版桌面应用会往 `config.toml` 写老版 CLI 读不了的字段（如 `service_tier = "default"`，会报 `Error loading config.toml`）。GUI 的 codex 下拉默认选**桌面应用自带的 codex.exe**（从 config.toml 的 `CODEX_CLI_PATH` 发现，与桌面端同代，读配置无碍）；keeper 遇到 config.toml 解析失败还会**自动以 `--ignore-user-config` 重试**（登录状态不受影响）。若想彻底统一，建议 `npm i -g @openai/codex@latest` 升级 PATH 上的 CLI。
- Plus 限额为 5 小时 + 每周两档；额度用尽后每周窗口的重置日期可在 ChatGPT 设置 > 用量页查看，与程序解析出的 `Try again at ...` 一致。
- 建议任务指令写清楚验收标准（"跑通哪些测试才算完成"），agent 自己判断完成时输出 `TASK COMPLETE`，程序即停。

## 项目结构

```
codex_keep_going.py         # 守护进程（命令行，纯标准库）
keeper_gui.py               # Tkinter 图形界面
mock_codex.py               # codex CLI 测试替身（仅测试用）
test_codex_keeper.py        # 32 个用例的测试套件
create_desktop_shortcut.ps1 # Windows 桌面快捷方式创建脚本
README.md / README.en.md    # 中文 / English 文档
```

## 许可证

[MIT](LICENSE) © 2026 Crowheart0

## 合盖设置（想让合盖后机器继续干活）

程序无法阻止系统睡眠。Windows 下两步（图形界面等价操作：控制面板 > 电源选项 > 选择关闭盖子的功能）：

```powershell
powercfg /setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0   # 合盖=无操作
powercfg /setdcvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0
powercfg /change standby-timeout-ac 0                              # 插电不自动睡眠
```

macOS：`sudo pmset -a disablesleep 1`；Linux：`systemd-inhibit --what=sleep <命令>`。
