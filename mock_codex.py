#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mock_codex.py — codex CLI 的测试替身（仅用于本地测试，与真实 codex 无关）。

行为（由 argv、提示词与环境变量控制）：
- 不含 "resume"：
    1) 网络模式（KEEPER_MOCK_NETWORK=1）：前 KEEPER_MOCK_NET_FAILS 次尝试
       stderr 打网络错误（connection reset），退出码 1；之后模拟一次成功回合
       （thread.started + turn.completed + TASK COMPLETE），退出码 0。
    2) 否则模拟限额：thread.started + turn.failed，退出码 1。
       文案由环境变量控制：
         KEEPER_MOCK_RESET_IN_SECONDS  -> "Try again in N seconds."
         KEEPER_MOCK_NO_RESET_TIME=1   -> "Try again later."
         KEEPER_MOCK_SWITCH_MODEL=1    -> "…Switch to another model now, …"
- 含 "resume"：模拟续跑成功。thread.started(同 id) + turn.completed + TASK COMPLETE，
  退出码 0。证据文件记录 RESUMED_WITH=<id> 与 RESUMED_ARGS=<argv>。
- 提示词含 "AUTHFAIL"：stderr 打认证错误，退出码 1。
证据文件（mock_state.txt）另记录 FRESH_ATTEMPT=<n> 与 FRESH_ARGS=<argv>。
"""
import json
import os
import sys

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mock_state.txt")


def evidence(line):
    with open(STATE_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def read_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return f.read().splitlines()
    except OSError:
        return []


def fresh_attempt_count():
    n = 0
    for line in read_state():
        if line.startswith("FRESH_ATTEMPT="):
            n = int(line.split("=", 1)[1])
    return n


def write_success_turn(out_file):
    print(json.dumps({"type": "thread.started", "thread_id": "mock-thread-001"}))
    print(json.dumps({"type": "turn.completed", "usage": {
        "input_tokens": 10, "output_tokens": 5}}))
    msg = "TASK COMPLETE: 任务已按 mock 行为完成。"
    if out_file:
        with open(out_file, "w", encoding="utf-8") as f:
            f.write(msg)
    print(json.dumps({"type": "item.completed", "item": {
        "id": "i1", "type": "agent_message", "text": msg}}))


def main():
    argv = sys.argv[1:]
    # keeper 的命令形态恒为 "... exec ... [resume <id>] <PROMPT>"，提示词取末位参数
    prompt = argv[-1] if argv else ""

    out_file = None
    for i, a in enumerate(argv):
        if a in ("-o", "--output-last-message") and i + 1 < len(argv):
            out_file = argv[i + 1]

    if "resume" in argv:
        sid = "?"
        for i, a in enumerate(argv):
            if a == "resume" and i + 1 < len(argv):
                sid = argv[i + 1]
                break
        evidence("RESUMED_WITH=" + sid)
        evidence("RESUMED_ARGS=" + "|".join(argv))
        write_success_turn(out_file)
        return 0

    if "AUTHFAIL" in prompt:
        sys.stderr.write("Error: invalid API key (401)\n")
        return 1

    evidence("FRESH_ARGS=" + "|".join(argv))
    attempt = fresh_attempt_count() + 1
    evidence("FRESH_ATTEMPT=" + str(attempt))

    # 配置解析错误模式（模拟旧版 CLI 读不了新版 config.toml）：仅第 1 次
    if os.environ.get("KEEPER_MOCK_CONFIG_ERR") == "1" and attempt == 1:
        sys.stderr.write(
            "Error loading config.toml: unknown variant `default`, expected "
            "`fast` or `flex`\n  in `service_tier`\n")
        return 1
    # 配置错误模式下，第 2 次（已加 --ignore-user-config）直接成功
    if os.environ.get("KEEPER_MOCK_CONFIG_ERR") == "1":
        write_success_turn(out_file)
        return 0

    # 会话被占用模式（active writer 锁）：前 N 次报锁冲突，之后成功
    if os.environ.get("KEEPER_MOCK_LOCKED") == "1":
        times = int(os.environ.get("KEEPER_MOCK_LOCKED_TIMES", "2"))
        if attempt <= times:
            sys.stderr.write(
                "Error: thread/resume: thread/resume failed: thread mock-thread-001 "
                "already has an active writer (code -32600)\n")
            return 1
        write_success_turn(out_file)
        return 0

    # 网络模式：前 N 次失败，之后恢复并成功
    if os.environ.get("KEEPER_MOCK_NETWORK") == "1":
        fails = int(os.environ.get("KEEPER_MOCK_NET_FAILS", "2"))
        if attempt <= fails:
            sys.stderr.write(
                "error: fetch failed: connection reset by peer (ECONNRESET)\n")
            return 1
        write_success_turn(out_file)
        return 0

    print(json.dumps({"type": "thread.started", "thread_id": "mock-thread-001"}))

    reset_in = os.environ.get("KEEPER_MOCK_RESET_IN_SECONDS", "3")
    if os.environ.get("KEEPER_MOCK_SWITCH_MODEL") == "1":
        msg = (f"You\u2019ve hit your usage limit for o4-high. Switch to another "
               f"model now, or try again in {reset_in} seconds.")
    elif os.environ.get("KEEPER_MOCK_NO_RESET_TIME") == "1":
        msg = "You\u2019ve hit your usage limit. Try again later."
    else:
        msg = f"You\u2019ve hit your usage limit. Try again in {reset_in} seconds."
    print(json.dumps({"type": "turn.failed", "error": {"message": msg}}))
    return 1


if __name__ == "__main__":
    sys.exit(main())
