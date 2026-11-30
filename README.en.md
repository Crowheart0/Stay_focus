# codex-keeper — Keep Codex working through usage limits

A supervisor for the Codex CLI: when your ChatGPT-account Codex quota (5-hour / weekly windows on Plus) runs out, it **waits for the reset automatically and resumes the same session**, round after round, until the task reports completion. Go to sleep — it wakes up on its own the moment the quota returns.

- **Does not bypass limits.** Limits are enforced server-side; this program only automates the "wait for reset, then resume" loop, which is exactly the recovery path OpenAI documents ([help article](https://help.openai.com/en/articles/11369540-codex-in-chatgpt)).
- **GUI + daemon.** `keeper_gui.py` is a Tkinter front-end (zero third-party dependencies); `codex_keep_going.py` is the standalone CLI daemon it drives. Closing the GUI does not stop the daemon.
- **Auto-detects your local Codex sessions.** The GUI lists sessions from `<CODEX_HOME>/sessions/**/rollout-*.jsonl` (filename format verified against the openai/codex source) with the first real user instruction as the title; pick one and it resumes from where it left off.

## Requirements

- Python 3.8+ (stdlib only)
- Codex CLI installed and signed in with ChatGPT: run `codex login` once, verify `codex exec "echo hi"` works
- Run inside the target project directory (a git repo)

## Usage

### GUI (recommended)

```powershell
python keeper_gui.py
```

- **New task** — paste the instruction, or **resume an existing session** — pick from the auto-loaded session list (double-click, or "use latest").
- All options are visual: auto-review (default on), pinned model, sandbox, polling interval, etc. Live log, status bar, and a Stop button (stop-file protocol, reacts within ~5 s).
- The GUI is just a shell around `codex_keep_going.py`.

### CLI

```powershell
python codex_keep_going.py "finish the README and make all failing tests pass"
python codex_keep_going.py --approve-for-me "refactor the cache layer and run the full test suite"
python codex_keep_going.py --prompt-file task.txt
```

## How it works

1. **Detect** — runs `codex exec --json` and parses the JSONL event stream. Quota errors land in the `message` of `turn.failed`/`error` events; anchor texts and reset-time formats (`Try again at 3:15 PM.` / `Try again at Dec 3rd, 2026 12:00 AM.`) are taken from `UsageLimitReachedError` in `codex-rs/protocol/src/error.rs`.
2. **Wait** — sleeps until the parsed reset time (+60 s grace), polling every `--poll-minutes` when no time is given. Sliced sleep checks the stop file every 5 s; Ctrl+C is always available.
3. **Resume** — continues the same thread with `codex exec resume <thread_id>` (id captured from the first `thread.started` event). The resume prompt asks the agent to say `TASK COMPLETE` when done; the loop stops on that marker, and otherwise keeps the quota fully utilized.

## Key options (CLI)

| Option | Default | Meaning |
| --- | --- | --- |
| `--poll-minutes` | 15 | Retry interval when the error has no reset time |
| `--grace-seconds` | 60 | Buffer after the reset moment |
| `--max-cycles` | 0 (unlimited) | Cap on resume rounds |
| `--session <id>` | — | Resume a specific session, skip creating a new one |
| `--fresh` | — | Ignore saved state, start a new session |
| `--continue-prompt` | built-in template | Instruction sent on every resume |
| `--done-marker` | `TASK COMPLETE` | Completion marker regex |
| `--approve-for-me` | off | Auto-review (free per OpenAI); required for unattended runs on newer CLIs |
| `--sandbox` | — | `-s` passthrough: `read-only` / `workspace-write` / `danger-full-access` |
| `--dangerously-bypass` | off | `--dangerously-bypass-approvals-and-sandbox` (EXTREMELY DANGEROUS) |
| `--model` | — | Pin a model; the same value is passed on every run, resume included |
| `--run-timeout-seconds` | 0 (unlimited) | Kill a stuck codex run |
| `--max-network-retries` | 30 | Cap on automatic network-error retries (0 = unlimited) |
| `--retry-errors` | off | Also retry non-network, non-limit errors |
| `--prompt-file` / `--stop-file` | — | Read the task from a file / stop-file protocol (GUI Stop button) |
| `--on-limit` / `--on-resume` | — | Shell hooks (desktop notifications etc.) |
| `--work-dir` / `--state-dir` | cwd / `<work-dir>/.codex-keeper` | Working directory / state, logs, last-message location |
| `--dry-run` | — | Print the commands without running them |

## Robustness details

- **Model policy** — strictly keeps the session's original model. No `-m` is passed on resume (the thread keeps its own model); when `--model` is given it is passed identically on every run. Even when the quota error suggests "Switch to another model", the keeper keeps the original model and waits.
- **Network errors auto-retry** — connection/timeout/reset/5xx errors retry automatically every min(poll, 2 min) with no switch needed; lid-close sleep + wake recovers by itself.
- **Config conflicts self-heal** — a new desktop app writes config keys an old CLI can't parse (`service_tier = "default"` → `Error loading config.toml`). The keeper retries once with `--ignore-user-config` (auth is untouched); the GUI defaults to the desktop app's bundled codex.exe (discovered via `CODEX_CLI_PATH` in config.toml), which matches the config's vintage.
- **Version-adaptive flags** — `--approve-for-me` only exists on CLI 0.149+; older versions (e.g. npm's 0.130) run `exec` headless with `AskForApproval::Never` by default. Capabilities are probed at runtime via `codex exec --help`; unsupported flags are dropped automatically (the GUI disables the checkbox).
- **Session locked by another instance** — `already has an active writer` (the desktop app has the session open) is retried every min(poll, 5 min) until the lock is released.
- **Lid closed** — the process freezes with the OS and resumes correctly after wake (waits recompute against absolute time). To keep working with the lid closed, disable lid-sleep at the OS level (see the Chinese README for `powercfg` / `pmset` / `systemd-inhibit` commands).

## Tests

```powershell
python test_codex_keeper.py
```

32 test cases: parser unit tests (limit anchors, reset-time formats, JSONL contract, network/config/lock classification — samples taken from upstream source texts), daemon end-to-end tests against a mock codex (limit → wait → resume → done, polling fallback, model pinning, network retry + cap, config self-heal, lock wait, auth abort, stop file, dry-run), GUI pure-function tests (session scan + title extraction, arg builder), plus a real-Tk GUI↔daemon smoke test. The session scanner is validated against real `~/.codex/sessions` data (Rust CLI 0.162/0.171 formats).

## Project layout

```
codex_keep_going.py         # the daemon (CLI, stdlib only)
keeper_gui.py               # Tkinter GUI front-end
mock_codex.py               # codex CLI test double (tests only)
test_codex_keeper.py        # 32-case test suite
create_desktop_shortcut.ps1 # Windows desktop shortcut creator
README.md / README.en.md    # 中文 / English documentation
```

See `README.md` for the full Chinese documentation.

## License

[MIT](LICENSE) © 2026 Crowheart0
