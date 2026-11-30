#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
codex_keep_going.py — Codex CLI 限额续跑守护程序

行为：反复以非交互模式运行 `codex exec`。当任务回合因 ChatGPT 账户的
Codex 使用限额（5 小时 / 每周窗口）中断时，解析官方报错文案中的重置
时间（"Try again at ..."），等待至重置时刻（加缓冲），再用
`codex exec resume <thread_id>` 从同一会话继续，直到 agent 在最终
消息中给出完成标记（默认 "TASK COMPLETE"）为止。

不绕过任何限额：限额由服务端强制执行，客户端无法跳过；本程序只做
"等待 + 自动续跑"，与 OpenAI 帮助中心指明的恢复途径一致
（https://help.openai.com/en/articles/11369540-codex-in-chatgpt）。

检测依据（openai/codex 源码，main 分支）：
- codex-rs/protocol/src/error.rs  UsageLimitReachedError::fmt
  -> "You've hit your usage limit ... Try again at <本地时间>."
- codex-rs/exec/src/exec_events.rs  JSONL 事件契约
  -> {"type":"thread.started","thread_id":...}
     {"type":"turn.failed","error":{"message":...}}
     {"type":"turn.completed",...}

仅依赖 Python 3.8+ 标准库。
"""

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

# 管道输出强制 UTF-8（Windows 下子进程 stdout 默认走本地代码页，GUI 读到会乱码；
# 交互式控制台保持系统默认行为不变）
for _stream in (sys.stdout, sys.stderr):
    if not _stream.isatty():
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

DEFAULT_CONTINUE_PROMPT = (
    "Continue your work. The session was paused because the Codex usage "
    "limit was reached; the limit has since reset. Review the current state "
    "of the working directory and continue the task from where you left "
    "off. When the overall task is fully complete, say the exact phrase "
    "TASK COMPLETE in your final message."
)

DONE_MARKER = r"TASK\s+COMPLETE"

# 限额报错锚点（对大小写不敏感；避免匹配 "agent thread limit reached"）
LIMIT_ANCHOR = re.compile(
    r"usage\s+limit|rate\s+limit\s+exceeded|spend\s+limit|spend\s+cap|"
    r"out\s+of\s+credits",
    re.IGNORECASE,
)

# 网络类错误（默认自动重试：断网/超时/网关/连接重置等）
NET_ANCHOR = re.compile(
    r"connection|network|timeout|websocket|unreachable|temporarily unavailable|"
    r"bad gateway|service unavailable|gateway timeout|too many requests|"
    r"ECONN|ETIMEDOUT|reset by peer|no route to host|name resolution|dns|socket",
    re.IGNORECASE,
)

ISO_TS = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
)

# 时间表达式 "Dec 3rd, 2026 12:00 AM" / "3:15 PM" / "3:15PM" 等
_ORDINAL = re.compile(r"(?<=\d)(st|nd|rd|th)\b", re.IGNORECASE)
_TIME_ONLY_FORMATS = ("%I:%M %p", "%I:%M%p", "%H:%M")
_DATE_FORMATS = (
    "%b %d, %Y %I:%M %p",
    "%b %d %Y %I:%M %p",
    "%B %d, %Y %I:%M %p",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y/%m/%d %H:%M",
)


def _now():
    return datetime.now().astimezone()


def _parse_time_expr(s, ref):
    """把 'Try again at ...' 之后的片段解析成本地 datetime；失败返回 None。"""
    s = _ORDINAL.sub("", s).strip()
    # 仅时间 -> 今天（服务器只对当天重置用这种格式，因此必须落在未来）
    for fmt in _TIME_ONLY_FORMATS:
        try:
            t = datetime.strptime(s, fmt).time()
            dt = datetime.combine(ref.date(), t).astimezone()
            return dt if dt > ref else None
        except ValueError:
            continue
    # 完整日期
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).astimezone()
        except ValueError:
            continue
    # ISO 8601
    m = ISO_TS.search(s)
    if m:
        try:
            raw = m.group(0)
            if raw.endswith("Z"):
                raw = raw[:-1] + "+00:00"
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone()
        except ValueError:
            return None
    return None


def extract_reset_datetime(text):
    """从整段输出中提取限额重置时刻；无法确定返回 None（走轮询兜底）。"""
    ref = _now()
    # 1) "Try again at X." / "resets at X." / "reset at X."
    for m in re.finditer(
        r"(?:try\s+again|resets?)\s+at\s+([^\.\n]+)\.", text, re.IGNORECASE
    ):
        dt = _parse_time_expr(m.group(1), ref)
        if dt:
            return dt
    # 2) "in N second(s)/minute(s)/hour(s)/day(s)"
    m = re.search(
        r"\bin\s+(\d+)\s*(seconds?|minutes?|hours?|days?)\b", text, re.IGNORECASE
    )
    if m:
        n = int(m.group(1))
        unit = m.group(2).lower()
        seconds = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}[
            re.sub(r"s$", "", unit)
        ]
        return ref + timedelta(seconds=n * seconds)
    # 3) 裸 ISO 时间戳
    m = ISO_TS.search(text)
    if m:
        dt = _parse_time_expr(m.group(0), ref)
        if dt:
            return dt
    return None


def is_limit_message(text):
    return bool(LIMIT_ANCHOR.search(text))


# ---------------------------------------------------------------------------
# JSONL 解析
# ---------------------------------------------------------------------------

def parse_jsonl(stdout_text):
    """
    返回 (thread_id, error_messages, completed)。
    thread_id 取自首条 thread.started；错误消息来自 turn.failed 与 error 事件。
    """
    thread_id = None
    errors = []
    completed = False
    for line in stdout_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        etype = ev.get("type")
        if etype == "thread.started":
            if thread_id is None:
                thread_id = ev.get("thread_id")
        elif etype == "turn.completed":
            completed = True
        elif etype == "turn.failed":
            err = ev.get("error") or {}
            msg = err.get("message") if isinstance(err, dict) else str(err)
            if msg:
                errors.append(str(msg))
        elif etype == "error":
            msg = ev.get("message")
            if msg:
                errors.append(str(msg))
    return thread_id, errors, completed


def resolve_codex_binary(codex_arg):
    """把裸命令名解析为完整路径。

    Windows 下 CreateProcess 不做 PATHEXT 解析：npm 安装的 codex 是
    codex.cmd，subprocess 直接跑裸名 "codex" 会 FileNotFoundError，
    必须先用 shutil.which 拿到完整路径。找不到则原样返回，报错信息会说明。
    """
    if not codex_arg:
        return codex_arg
    if os.path.sep in codex_arg or (os.path.altsep and os.path.altsep in codex_arg):
        return codex_arg  # 已含路径分隔符，按用户给的路径处理
    if os.path.isfile(codex_arg):
        return codex_arg
    return shutil.which(codex_arg) or codex_arg


def _desktop_codex_from_config(config_path):
    """从 config.toml 里读桌面应用注册的 CODEX_CLI_PATH（存在且可执行才返回）。"""
    try:
        with open(config_path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
    except OSError:
        return None
    m = re.search(r"CODEX_CLI_PATH\s*=\s*['\"]([^'\"]+)['\"]", content)
    if m and os.path.isfile(m.group(1)):
        return m.group(1)
    return None


def find_codex_candidates():
    """按优先级列出候选 codex 可执行文件：
    1. 桌面应用自带的 codex.exe（与桌面端同代，能读它写的 config.toml）
    2. PATH 上的 codex（可能是 npm 装的旧版本）
    """
    cands = []
    desktop = _desktop_codex_from_config(os.path.join(os.path.expanduser("~"), ".codex", "config.toml"))
    if desktop:
        cands.append(desktop)
    w = shutil.which("codex")
    if w and os.path.normcase(w) not in [os.path.normcase(c) for c in cands]:
        cands.append(w)
    return cands


_EXEC_FLAG_CACHE = {}


def detect_exec_flags(codex_bin):
    """运行一次 `codex exec --help`，探测已安装版本支持哪些 flag。

    版本差异真实存在：--approve-for-me 是 0.149+ 才有，npm 装的 0.130
    没有它（该版本 exec 默认 AskForApproval::Never，本就全自动）。
    结果按二进制路径缓存；探测失败保守返回空集（调用方按"不支持"处理）。
    """
    try:
        bin_key = os.path.normcase(os.path.abspath(codex_bin))
    except (OSError, TypeError):
        bin_key = codex_bin
    if bin_key in _EXEC_FLAG_CACHE:
        return _EXEC_FLAG_CACHE[bin_key]
    flags = set()
    try:
        r = subprocess.run(
            [codex_bin, "exec", "--help"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=20,
        )
        help_text = (r.stdout or "") + "\n" + (r.stderr or "")
    except (OSError, subprocess.TimeoutExpired):
        help_text = ""
    for f in ("--approve-for-me", "--auto-review", "--full-auto", "--sandbox",
              "--dangerously-bypass-approvals-and-sandbox", "--json",
              "--output-last-message", "--skip-git-repo-check", "--model"):
        if f in help_text:
            flags.add(f)
    _EXEC_FLAG_CACHE[bin_key] = flags
    return flags


# ---------------------------------------------------------------------------
# 命令构造
# ---------------------------------------------------------------------------

def build_command(args, thread_id, prompt, last_msg_file):
    base = [resolve_codex_binary(args.codex)] + list(args.codex_preargs or [])
    base += [
        "exec",
        "--json",
        "-o", str(last_msg_file),
        "--skip-git-repo-check",
    ]
    if args.sandbox:
        base += ["-s", args.sandbox]
    if args.approve_for_me:
        base += ["--approve-for-me"]
    if args.dangerously_bypass:
        base += ["--dangerously-bypass-approvals-and-sandbox"]
    if args.model:
        base += ["-m", args.model]
    if args.ignore_user_config:
        base += ["--ignore-user-config"]
    if args.codex_args:
        base += shlex.split(args.codex_args)
    if thread_id:
        base += ["resume", thread_id, prompt]
    elif args.resume_last:
        base += ["resume", "--last", prompt]
    else:
        base += [prompt]
    return base


# ---------------------------------------------------------------------------
# 日志与状态
# ---------------------------------------------------------------------------

def log_line(state_dir, text, console=True):
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {text}"
    try:
        with open(os.path.join(state_dir, "keeper.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    if console:
        try:
            print(line)
        except UnicodeEncodeError:
            print(line.encode("utf-8", "replace").decode("utf-8", "replace"))


def load_state(state_dir):
    path = os.path.join(state_dir, "state.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state_dir, state):
    path = os.path.join(state_dir, "state.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# 执行与等待
# ---------------------------------------------------------------------------

def run_codex(cmd, cwd, timeout_seconds):
    """执行一次 codex；返回 (exit_code, stdout, stderr, timed_out)。"""
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds or None,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or "", False
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"")
        err = (e.stderr or b"")
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        if isinstance(err, bytes):
            err = err.decode("utf-8", "replace")
        return -1, out, err, True
    except OSError as e:
        return -1, "", f"无法启动 {cmd[0]}: {e}", False


def _stop_file_exists(stop_file):
    return bool(stop_file) and os.path.exists(stop_file)


def wait_until(state_dir, target, stop_file=None):
    """分片睡眠到 target（本地时间）；期间每片检查 stop_file。
    返回 True 表示收到停止请求。"""
    while True:
        if _stop_file_exists(stop_file):
            return True
        remain = (target - _now()).total_seconds()
        if remain <= 0:
            return False
        slice_s = min(5.0, remain)
        # 每 10 分钟报一次进度
        total = remain
        if total > 600 and int(total) % 600 < slice_s:
            log_line(
                state_dir,
                f"等待限额重置中，剩余约 {total/60:.0f} 分钟，目标 {target:%Y-%m-%d %H:%M:%S}",
            )
        time.sleep(slice_s)


def sleep_or_stop(seconds, stop_file=None):
    """分片睡眠 seconds 秒；期间每片检查 stop_file。
    返回 True 表示收到停止请求。"""
    end = time.time() + seconds
    while True:
        if _stop_file_exists(stop_file):
            return True
        remain = end - time.time()
        if remain <= 0:
            return False
        time.sleep(min(5.0, remain))


# ---------------------------------------------------------------------------
# 分类
# ---------------------------------------------------------------------------

def classify(rc, stdout_text, stderr_text, timed_out=False):
    """
    返回 (kind, info)。
    kind: "success" | "limit" | "config" | "locked" | "network" | "other"
    info: {"message": str, "reset_at": datetime|None,
           "thread_id": str|None, "completed": bool}
    """
    thread_id, errors, completed = parse_jsonl(stdout_text)
    combined = "\n".join(errors) + "\n" + stderr_text
    info = {
        "message": combined.strip(),
        "reset_at": None,
        "thread_id": thread_id,
        "completed": completed,
    }
    if timed_out:
        info["message"] = f"codex 运行超时（超过 --run-timeout-seconds）\n{combined}"
        return "other", info
    if is_limit_message(combined):
        info["reset_at"] = extract_reset_datetime(combined)
        return "limit", info
    if "error loading config.toml" in combined.lower():
        return "config", info
    if re.search(r"active writer|thread-store conflict", combined, re.IGNORECASE):
        return "locked", info
    if NET_ANCHOR.search(combined):
        return "network", info
    if rc == 0 and not errors:
        return "success", info
    # 非限额错误
    tail = (combined or f"exit code {rc}").strip().splitlines()
    info["message"] = "\n".join(tail[-15:]) or f"(空输出，exit code {rc})"
    return "other", info


# ---------------------------------------------------------------------------
# 主循环
# ---------------------------------------------------------------------------

def read_last_message(path, limit=2000):
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if len(text) > limit:
        text = text[:limit] + "\n...（截断）"
    return text


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="codex_keep_going",
        description="Codex 限额续跑守护：遇 5 小时/每周使用限额自动等待重置并 resume 同一会话，直到任务完成。",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    ap.add_argument("task", nargs="?", help="初始任务指令；省略时从 stdin 读取")
    ap.add_argument("--codex", default="codex", help="codex 可执行文件")
    ap.add_argument(
        "--codex-preargs", action="append", default=None,
        help="插在 codex 之后的额外参数（重复使用）；测试用",
    )
    ap.add_argument("--session", help="直接续跑已有会话 id（跳过首次新建）")
    ap.add_argument("--fresh", action="store_true",
                    help="忽略保存的状态，从新会话开始")
    ap.add_argument("--resume-last", action="store_true",
                    help="无法获得 thread_id 时用 `resume --last` 兜底")
    ap.add_argument("--continue-prompt", default=DEFAULT_CONTINUE_PROMPT,
                    help="每次 resume 时发给 agent 的指令")
    ap.add_argument("--poll-minutes", type=float, default=15.0,
                    help="报错里没有重置时间时，轮询重试间隔（分钟）")
    ap.add_argument("--grace-seconds", type=int, default=60,
                    help="重置时刻后的额外等待缓冲（秒），防服务器时钟偏差")
    ap.add_argument("--max-cycles", type=int, default=0,
                    help="最多续跑轮数，0 = 不限")
    ap.add_argument("--run-timeout-seconds", type=int, default=0,
                    help="单次 codex 运行超时（秒），0 = 不限")
    ap.add_argument("--sandbox", choices=["read-only", "workspace-write",
                                          "danger-full-access"],
                    help="透传 codex -s 沙箱模式")
    ap.add_argument("--approve-for-me", action="store_true",
                    help="透传 codex --approve-for-me（自动审查，不耗限额）")
    ap.add_argument("--dangerously-bypass", action="store_true",
                    help="透传 --dangerously-bypass-approvals-and-sandbox（危险！见 README）")
    ap.add_argument("--model",
                    help="透传 codex -m 模型名；指定后每次运行（含 resume）均用同一模型，全程不变")
    ap.add_argument("--ignore-user-config", action="store_true",
                    help="透传 --ignore-user-config：不加载用户 config.toml（登录状态不受影响）；"
                         "遇到 config.toml 解析失败时会自动开启重试")
    ap.add_argument("--codex-args", default="",
                    help="追加透传给 codex exec 的额外参数（shell 引号规则）")
    ap.add_argument("--on-limit", help="检测到限额时执行的 shell 命令")
    ap.add_argument("--on-resume", help="每次即将 resume 时执行的 shell 命令")
    ap.add_argument("--retry-errors", action="store_true",
                    help="所有非限额错误都按轮询重试（网络类错误已默认自动重试）")
    ap.add_argument("--max-network-retries", type=int, default=30,
                    help="连续网络类错误最多自动重试次数，0 = 不限")
    ap.add_argument("--prompt-file",
                    help="从文件读取初始任务指令（适合超长任务，避免命令行长度限制）")
    ap.add_argument("--stop-file",
                    help="监视此路径：文件出现即在下个检查点正常退出（GUI 停止按钮用）")
    ap.add_argument("--work-dir", default=".",
                    help="codex 运行目录（默认当前目录）")
    ap.add_argument("--state-dir", default=None,
                    help="状态/日志目录（默认 <work-dir>/.codex-keeper）")
    ap.add_argument("--done-marker", default=DONE_MARKER,
                    help="agent 最终消息中的完成标记（正则，忽略大小写）")
    ap.add_argument("--dry-run", action="store_true",
                    help="只打印将执行的命令，不真正运行")
    args = ap.parse_args(argv)

    if args.poll_minutes < 0.02:
        args.poll_minutes = 0.02
    if args.grace_seconds < 0:
        args.grace_seconds = 0

    work_dir = os.path.abspath(args.work_dir)
    state_dir = args.state_dir or os.path.join(work_dir, ".codex-keeper")
    os.makedirs(state_dir, exist_ok=True)
    last_msg_file = os.path.join(state_dir, "last_message.txt")

    task = args.task
    if not task and args.prompt_file:
        try:
            task = Path(args.prompt_file).read_text(encoding="utf-8",
                                                    errors="replace").strip()
        except OSError as e:
            ap.error(f"无法读取 --prompt-file：{e}")
    if not task and not sys.stdin.isatty():
        task = sys.stdin.read().strip()
    if not task and not args.session:
        ap.error("未提供任务指令（参数、--prompt-file 或 stdin；--session 模式可省略）")

    # ---- 状态恢复 ----
    state = load_state(state_dir)
    if args.fresh:
        state = {}
    thread_id = args.session or state.get("thread_id")
    cycles = int(state.get("cycles", 0))
    started_at = state.get("started_at") or time.strftime("%Y-%m-%d %H:%M:%S")

    log_line(state_dir, f"启动：work_dir={work_dir}, thread={thread_id or '新会话'}, "
                        f"cycles={cycles}, model={args.model or '会话原有模型（未指定 -m）'}")
    if args.dry_run:
        cmd1 = build_command(args, thread_id, task if not thread_id else args.continue_prompt, last_msg_file)
        cmd2 = build_command(args, thread_id or "<thread_id>", args.continue_prompt, last_msg_file)
        print("首次/继续运行命令：")
        print("  " + " ".join(cmd1))
        print("限额后 resume 命令：")
        print("  " + " ".join(cmd2))
        return 0

    # ---- 版本能力探测：老版本没有 --approve-for-me ----
    if args.approve_for_me:
        exec_flags = detect_exec_flags(resolve_codex_binary(args.codex))
        if "--approve-for-me" not in exec_flags:
            log_line(state_dir, "当前 codex 版本不支持 --approve-for-me，已自动省略"
                                "（该版本 exec 非交互模式默认全自动审批）")
            args.approve_for_me = False

    done_marker = re.compile(args.done_marker, re.IGNORECASE)
    consecutive_net = 0

    # ---- 主循环 ----
    while True:
        if _stop_file_exists(args.stop_file):
            log_line(state_dir, "收到停止请求（stop 文件存在），正常退出")
            return 0
        prompt = task if thread_id is None else args.continue_prompt
        cmd = build_command(args, thread_id, prompt, last_msg_file)
        cmd_str = " ".join(cmd)
        log_line(state_dir, f"第 {cycles} 次运行：{cmd_str}")
        rc, stdout, stderr, timed_out = run_codex(
            cmd, work_dir, args.run_timeout_seconds
        )

        with open(os.path.join(state_dir, "last_run.stdout"), "w",
                  encoding="utf-8", errors="replace") as f:
            f.write(stdout)
        with open(os.path.join(state_dir, "last_run.stderr"), "w",
                  encoding="utf-8", errors="replace") as f:
            f.write(stderr)

        kind, info = classify(rc, stdout, stderr, timed_out)
        if info["thread_id"]:
            thread_id = info["thread_id"]
        last_msg = read_last_message(last_msg_file)

        state.update({
            "thread_id": thread_id,
            "cycles": cycles,
            "started_at": started_at,
            "last_event_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "last_kind": kind,
        })
        save_state(state_dir, state)

        # ---- 限额 ----
        if kind == "limit":
            consecutive_net = 0
            log_line(state_dir, "检测到使用限额：")
            for line in info["message"].splitlines():
                log_line(state_dir, "  | " + line)
            if args.on_limit:
                subprocess.Popen(args.on_limit, shell=True)

            # 即使报错提示"可切换模型"，也保持原模型不变，等待重置后续跑
            if re.search(r"switch\s+to\s+another\s+model", info["message"], re.IGNORECASE):
                log_line(state_dir, "报错提示可切换其他模型，按设定保持原模型不变")

            if info["reset_at"]:
                target = info["reset_at"] + timedelta(seconds=args.grace_seconds)
                log_line(state_dir, f"重置时刻 {info['reset_at']:%Y-%m-%d %H:%M:%S}"
                                    f"，计划在 {target:%Y-%m-%d %H:%M:%S} 后续跑")
                if wait_until(state_dir, target, args.stop_file):
                    log_line(state_dir, "等待期间收到停止请求，退出")
                    return 0
            else:
                wait_s = args.poll_minutes * 60
                log_line(state_dir, f"未提供重置时刻，{args.poll_minutes} 分钟后轮询")
                if sleep_or_stop(wait_s, args.stop_file):
                    log_line(state_dir, "等待期间收到停止请求，退出")
                    return 0

            if args.on_resume:
                subprocess.Popen(args.on_resume, shell=True)
            log_line(state_dir, "限额已过/窗口已滑动，恢复运行")
            cycles += 1
            if args.max_cycles and cycles > args.max_cycles:
                log_line(state_dir, f"达到 --max-cycles={args.max_cycles}，退出")
                return 3
            continue

        # ---- 成功 ----
        if kind == "success":
            consecutive_net = 0
            if last_msg:
                log_line(state_dir, "回合完成，agent 最终消息：")
                for line in last_msg.splitlines():
                    log_line(state_dir, "  | " + line)
            if last_msg and done_marker.search(last_msg):
                log_line(state_dir, f"检测到完成标记，任务结束（共 {cycles} 次续跑）")
                return 0
            if thread_id is None and not args.resume_last:
                log_line(state_dir, "回合成功但未能捕获 thread_id，且未开 --resume-last；"
                                    "请用 --session <id> 指定会话续跑")
                return 4
            log_line(state_dir, "未检测到完成标记，立即继续下一回合")
            cycles += 1
            if args.max_cycles and cycles > args.max_cycles:
                log_line(state_dir, f"达到 --max-cycles={args.max_cycles}，退出")
                return 3
            continue

        # ---- 配置解析错误：旧版 CLI 读不了新版 config.toml ----
        if kind == "config":
            consecutive_net = 0
            if not args.ignore_user_config:
                log_line(state_dir, "config.toml 解析失败（常见：旧版 CLI 读取新版桌面端写入的配置）：")
                for line in info["message"].splitlines():
                    log_line(state_dir, "  | " + line)
                log_line(state_dir, "自动以 --ignore-user-config 重试（不加载用户配置，登录状态不受影响）")
                args.ignore_user_config = True
                continue
            log_line(state_dir, "已忽略用户配置仍失败，终止；建议升级 CLI（npm i -g @openai/codex@latest）")
            for line in info["message"].splitlines():
                log_line(state_dir, "  | " + line)
            return 2

        # ---- 会话被占用：另一个 codex 实例（桌面应用）持锁 ----
        if kind == "locked":
            consecutive_net = 0
            log_line(state_dir, "目标会话被另一个 codex 实例占用（多半是桌面应用里开着同一个会话）：")
            for line in info["message"].splitlines():
                log_line(state_dir, "  | " + line)
            wait_s = min(args.poll_minutes, 5.0) * 60
            log_line(state_dir, "关闭桌面应用中该会话（或退出桌面应用）后会自动继续；"
                                f"每 {wait_s/60:.1f} 分钟重试一次")
            log_line(state_dir, "锁释放后会自动开工：额度已恢复则立即开始；额度未恢复则转入等待重置流程")
            if sleep_or_stop(wait_s, args.stop_file):
                log_line(state_dir, "等待期间收到停止请求，退出")
                return 0
            continue

        # ---- 网络类错误：默认自动重试 ----
        if kind == "network":
            consecutive_net += 1
            log_line(state_dir, f"网络类错误（自动重试第 {consecutive_net} 次）：")
            for line in info["message"].splitlines():
                log_line(state_dir, "  | " + line)
            if args.max_network_retries and consecutive_net >= args.max_network_retries:
                log_line(state_dir, f"连续网络错误达到 --max-network-retries="
                                    f"{args.max_network_retries}，终止")
                return 2
            wait_s = min(args.poll_minutes, 2.0) * 60
            log_line(state_dir, f"{wait_s/60:.1f} 分钟后重试")
            if sleep_or_stop(wait_s, args.stop_file):
                log_line(state_dir, "等待期间收到停止请求，退出")
                return 0
            continue

        # ---- 其它错误 ----
        log_line(state_dir, "非限额错误：")
        for line in info["message"].splitlines():
            log_line(state_dir, "  | " + line)
        if args.retry_errors:
            wait_s = args.poll_minutes * 60
            log_line(state_dir, f"--retry-errors 已开，{args.poll_minutes} 分钟后重试")
            if sleep_or_stop(wait_s, args.stop_file):
                log_line(state_dir, "等待期间收到停止请求，退出")
                return 0
            continue
        if "无法启动" in info["message"]:
            log_line(state_dir, "终止（codex 程序无法启动：请检查是否已安装、路径是否正确；"
                                "GUI 参数面板可填写完整路径）")
        else:
            log_line(state_dir, "终止（若为登录问题请先运行 `codex login`）")
        return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已手动中断。状态已保存，下次直接运行即可续跑（或用 --session）。")
        sys.exit(130)
