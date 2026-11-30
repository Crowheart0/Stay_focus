#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_codex_keeper.py — codex_keep_going.py 的单元测试 + 端到端测试（mock codex）。

运行：python test_codex_keeper.py
仅依赖标准库；端到端部分用 mock_codex.py 替身模拟限额/恢复/完成/网络故障等行为。
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import codex_keep_going as kg  # noqa: E402
import keeper_gui as gui  # noqa: E402

MOCK = os.path.join(HERE, "mock_codex.py")
PY = sys.executable


class TestParsing(unittest.TestCase):
    """解析逻辑：样本来自 openai/codex 源码 error.rs 的真实文案。"""

    def test_limit_anchor(self):
        self.assertTrue(kg.is_limit_message(
            "You\u2019ve hit your usage limit. Try again at 3:15 PM."))
        self.assertTrue(kg.is_limit_message(
            "You've hit your usage limit for o4-high. Switch to another model now"))
        self.assertTrue(kg.is_limit_message("rate limit exceeded: quota"))
        self.assertTrue(kg.is_limit_message("API spend limit reached"))
        # 不应误报：并发线程上限
        self.assertFalse(kg.is_limit_message("agent thread limit reached"))

    def test_try_again_at_today(self):
        future = datetime.now().astimezone() + timedelta(hours=2)
        if future.date() != datetime.now().date():
            # 跨午夜：服务器会用完整日期格式
            text = f"You\u2019ve hit your usage limit. Try again at {future.strftime('%b %d, %Y %I:%M %p')}."
        else:
            text = f"You\u2019ve hit your usage limit. Try again at {future.strftime('%I:%M %p')}."
        got = kg.extract_reset_datetime(text)
        self.assertIsNotNone(got)
        self.assertLess(abs((got - future).total_seconds()), 90)

    def test_try_again_at_full_date(self):
        # 固定文案：Dec 3rd, 2026 12:00 AM（本地时区）
        got = kg.extract_reset_datetime(
            "You\u2019ve hit your usage limit. Upgrade to Pro, or try again at Dec 3rd, 2026 12:00 AM.")
        exp = datetime(2026, 12, 3, 0, 0).astimezone()
        self.assertEqual(got, exp)

    def test_try_again_in_units(self):
        now = datetime.now().astimezone()
        for text, secs in [
            ("Try again in 5 seconds.", 5),
            ("Try again in 90 minutes.", 5400),
            ("resets in 3 hours", 10800),
            ("Try again in 2 days.", 172800),
        ]:
            got = kg.extract_reset_datetime(text)
            self.assertIsNotNone(got, text)
            self.assertLess(abs((got - now).total_seconds() - secs), 5, text)

    def test_try_again_later_is_none(self):
        self.assertIsNone(kg.extract_reset_datetime(
            "You\u2019ve hit your usage limit. Try again later."))

    def test_iso_timestamp(self):
        text = "usage limit reached, resets at 2026-12-03T04:00:00Z"
        got = kg.extract_reset_datetime(text)
        import datetime as _dt
        exp_utc = _dt.datetime(2026, 12, 3, 4, 0, 0, tzinfo=_dt.timezone.utc)
        self.assertEqual(got, exp_utc.astimezone())

    def test_network_classify(self):
        # 网络类错误 -> "network"
        for msg in [
            "error: fetch failed: connection reset by peer (ECONNRESET)",
            "websocket error: 502 Bad Gateway",
            "read timeout",
            "Network is unreachable",
            "Error: socket hang up",
        ]:
            kind, _ = kg.classify(1, "", msg)
            self.assertEqual(kind, "network", msg)
        # 认证错误 -> "other"，且不误报网络
        kind, _ = kg.classify(1, "", "Error: invalid API key (401)")
        self.assertEqual(kind, "other")
        # 限额锚点优先于网络锚点（429 rate limit 仍算限额）
        kind, _ = kg.classify(1, "", "rate limit exceeded: quota")
        self.assertEqual(kind, "limit")

    def test_resolve_codex_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = os.path.join(tmp, "codex.cmd")
            with open(fake, "w") as f:
                f.write("@echo off")
            old = os.environ.get("PATH", "")
            try:
                os.environ["PATH"] = tmp + os.pathsep + old
                # Windows 下 which 会把扩展名归一化成 PATHEXT 里的写法（.CMD）
                self.assertEqual(os.path.normcase(kg.resolve_codex_binary("codex")),
                                 os.path.normcase(fake))
            finally:
                os.environ["PATH"] = old
        # 已含路径分隔符：原样返回
        self.assertEqual(kg.resolve_codex_binary("C:/x/codex.exe"), "C:/x/codex.exe")
        # 找不到：原样返回
        self.assertEqual(kg.resolve_codex_binary("no-such-codex-zzz"), "no-such-codex-zzz")

    def test_detect_exec_flags(self):
        def fake_cmd(tmp, body):
            p = os.path.join(tmp, "fakecodex.cmd")
            with open(p, "w", encoding="utf-8") as f:
                f.write("@echo off\r\n" + body + "\r\n")
            return p
        with tempfile.TemporaryDirectory() as tmp:
            p1 = fake_cmd(tmp, "echo Usage: codex exec [OPTIONS] --approve-for-me -s, --sandbox")
            flags = kg.detect_exec_flags(p1)
            self.assertIn("--approve-for-me", flags)
            self.assertIn("--sandbox", flags)
            self.assertNotIn("--full-auto", flags)
        with tempfile.TemporaryDirectory() as tmp:
            # 老版本（0.130）：help 里没有 --approve-for-me
            p2 = fake_cmd(tmp, "echo Usage: codex exec [OPTIONS] -s, --sandbox --dangerously-bypass-approvals-and-sandbox")
            flags2 = kg.detect_exec_flags(p2)
            self.assertNotIn("--approve-for-me", flags2)
            self.assertIn("--dangerously-bypass-approvals-and-sandbox", flags2)
        # 探测失败（二进制不存在）：保守返回空集，不抛异常
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(kg.detect_exec_flags(os.path.join(tmp, "nope.cmd")), set())

    def test_config_classify(self):
        kind, _ = kg.classify(1, "",
                              "Error loading config.toml: unknown variant `default`, "
                              "expected `fast` or `flex`\n  in `service_tier`")
        self.assertEqual(kind, "config")
        # 不是限额也不是网络
        kind2, _ = kg.classify(1, "", "some other error")
        self.assertEqual(kind2, "other")

    def test_desktop_codex_from_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = os.path.join(tmp, "codex.exe")
            open(exe, "w").close()
            cfg = os.path.join(tmp, "config.toml")
            with open(cfg, "w", encoding="utf-8") as f:
                f.write(f"[mcp_servers.node_repl.env]\nCODEX_CLI_PATH = '{exe}'\n")
            self.assertEqual(kg._desktop_codex_from_config(cfg), exe)
            # 路径不存在 -> None
            with open(cfg, "w", encoding="utf-8") as f:
                f.write("CODEX_CLI_PATH = 'C:/nonexistent/codex.exe'\n")
            self.assertIsNone(kg._desktop_codex_from_config(cfg))
            # 无该字段 -> None
            with open(cfg, "w", encoding="utf-8") as f:
                f.write("model = 'gpt-6-astra'\n")
            self.assertIsNone(kg._desktop_codex_from_config(cfg))

    def test_locked_classify(self):
        kind, _ = kg.classify(1, "", "Error: thread/resume: thread 01a21c9e already "
                              "has an active writer (code -32600)")
        self.assertEqual(kind, "locked")
        # 限额/配置优先级在锁之上
        kind2, _ = kg.classify(1, "", "You\u2019ve hit your usage limit. Try again later.")
        self.assertEqual(kind2, "limit")

    def test_jsonl_contract(self):
        out = (
            '{"type":"thread.started","thread_id":"abc-123"}\n'
            '{"type":"turn.failed","error":{"message":"You\u2019ve hit your usage limit. Try again in 3 seconds."}}\n'
        )
        tid, errors, completed = kg.parse_jsonl(out)
        self.assertEqual(tid, "abc-123")
        self.assertEqual(len(errors), 1)
        self.assertIn("usage limit", errors[0])
        self.assertFalse(completed)

        out2 = '{"type":"thread.started","thread_id":"abc-123"}\n{"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":1}}\n'
        _, errors2, completed2 = kg.parse_jsonl(out2)
        self.assertEqual(errors2, [])
        self.assertTrue(completed2)


class TestEndToEnd(unittest.TestCase):
    """端到端：用 mock_codex.py 替身跑完整守护循环。"""

    def _run_keeper(self, state_dir, work_dir, extra_args, timeout=120):
        cmd = [PY, os.path.join(HERE, "codex_keep_going.py"),
               "--codex", PY,
               "--codex-preargs", MOCK,
               "--state-dir", state_dir,
               "--work-dir", work_dir,
               "--grace-seconds", "0",
               ] + extra_args
        return subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout)

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="keeper_test_")
        self.state_dir = os.path.join(self.tmp, "state")
        self.work_dir = os.path.join(self.tmp, "work")
        os.makedirs(self.state_dir)
        os.makedirs(self.work_dir)
        # 清空 mock 证据文件，保证每个用例只看本次运行的证据
        open(os.path.join(HERE, "mock_state.txt"), "w").close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        # 清理 mock 环境变量，避免测试间泄漏
        for k in list(os.environ):
            if k.startswith("KEEPER_MOCK_"):
                del os.environ[k]

    def _mock_state(self):
        path = os.path.join(HERE, "mock_state.txt")
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                return f.read().splitlines()
        return []

    def test_limit_then_resume_then_done(self):
        os.environ["KEEPER_MOCK_RESET_IN_SECONDS"] = "2"
        r = self._run_keeper(self.state_dir, self.work_dir, ["测试任务"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        # 第二次运行必须是 resume <同一个 thread_id>
        lines = self._mock_state()
        self.assertIn("RESUMED_WITH=mock-thread-001", lines)
        with open(os.path.join(self.state_dir, "state.json"),
                  encoding="utf-8") as f:
            state = json.load(f)
        self.assertEqual(state["thread_id"], "mock-thread-001")
        self.assertEqual(state["cycles"], 1)
        self.assertEqual(state["last_kind"], "success")
        # 完成标记被识别
        with open(os.path.join(self.state_dir, "last_message.txt"),
                  encoding="utf-8") as f:
            last = f.read()
        self.assertIn("TASK COMPLETE", last)
        self.assertIn("检测到完成标记", r.stdout)

    def test_no_reset_time_falls_back_to_polling(self):
        os.environ["KEEPER_MOCK_NO_RESET_TIME"] = "1"
        r = self._run_keeper(self.state_dir, self.work_dir,
                             ["测试任务", "--poll-minutes", "0.05"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("未提供重置时刻", r.stdout)
        self.assertIn("RESUMED_WITH=mock-thread-001", self._mock_state())

    def test_model_limit_hint_does_not_switch_model(self):
        # 报错提示"可切换模型"时：不切换，照常等待重置后 resume，且 resume 不带 -m
        os.environ["KEEPER_MOCK_SWITCH_MODEL"] = "1"
        os.environ["KEEPER_MOCK_RESET_IN_SECONDS"] = "2"
        start = time.time()
        r = self._run_keeper(self.state_dir, self.work_dir, ["测试任务"])
        elapsed = time.time() - start
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        # 确实等了重置（>=1.5s），而不是立即切模型续跑
        self.assertGreaterEqual(elapsed, 1.5)
        self.assertIn("保持原模型不变", r.stdout)
        lines = self._mock_state()
        self.assertIn("RESUMED_WITH=mock-thread-001", lines)
        resume_args = next(l for l in lines if l.startswith("RESUMED_ARGS="))
        self.assertNotIn("-m", resume_args)

    def test_explicit_model_is_pinned_on_fresh_and_resume(self):
        os.environ["KEEPER_MOCK_RESET_IN_SECONDS"] = "2"
        r = self._run_keeper(self.state_dir, self.work_dir,
                             ["测试任务", "--model", "gpt-test-pinned"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        lines = self._mock_state()
        fresh_args = next(l for l in lines if l.startswith("FRESH_ARGS="))
        resume_args = next(l for l in lines if l.startswith("RESUMED_ARGS="))
        self.assertIn("-m|gpt-test-pinned", fresh_args)
        self.assertIn("-m|gpt-test-pinned", resume_args)

    def test_fallback_model_flag_no_longer_exists(self):
        r = self._run_keeper(self.state_dir, self.work_dir,
                             ["测试任务", "--fallback-model", "gpt-x"])
        self.assertEqual(r.returncode, 2)  # argparse 拒绝未知参数

    def test_auth_error_aborts(self):
        r = self._run_keeper(self.state_dir, self.work_dir, ["AUTHFAIL 任务"])
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("非限额错误", r.stdout)
        self.assertNotIn("RESUMED_WITH", self._mock_state())

    def test_dry_run(self):
        r = self._run_keeper(self.state_dir, self.work_dir,
                             ["测试任务", "--dry-run"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("resume", r.stdout)
        # dry-run 不应执行 codex
        self.assertEqual(self._mock_state(), [])

    def test_network_errors_auto_retry(self):
        # 前 2 次网络故障，第 3 次恢复并成功：应自动重试且无需任何开关
        os.environ["KEEPER_MOCK_NETWORK"] = "1"
        os.environ["KEEPER_MOCK_NET_FAILS"] = "2"
        r = self._run_keeper(self.state_dir, self.work_dir,
                             ["测试任务", "--poll-minutes", "0.05"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("网络类错误（自动重试", r.stdout)
        attempts = [l for l in self._mock_state() if l.startswith("FRESH_ATTEMPT=")]
        self.assertEqual(attempts, ["FRESH_ATTEMPT=1", "FRESH_ATTEMPT=2",
                                    "FRESH_ATTEMPT=3"])

    def test_network_retry_cap_terminates(self):
        os.environ["KEEPER_MOCK_NETWORK"] = "1"
        os.environ["KEEPER_MOCK_NET_FAILS"] = "99"
        r = self._run_keeper(self.state_dir, self.work_dir,
                             ["测试任务", "--poll-minutes", "0.05",
                              "--max-network-retries", "2"])
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("达到 --max-network-retries", r.stdout)

    def test_codex_binary_not_found_gives_actionable_error(self):
        # Windows 真实场景：裸名 codex 找不到（npm 安装的 .cmd 需先解析）
        r = self._run_keeper(self.state_dir, self.work_dir,
                             ["测试任务", "--codex", "no-such-codex-zzz"])
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("codex 程序无法启动", r.stdout)

    def test_approve_for_me_auto_dropped_on_old_codex(self):
        # mock（老版本行为）不支持 --approve-for-me：keeper 应自动省略并继续跑
        os.environ["KEEPER_MOCK_RESET_IN_SECONDS"] = "2"
        r = self._run_keeper(self.state_dir, self.work_dir,
                             ["测试任务", "--approve-for-me"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("已自动省略", r.stdout)
        lines = self._mock_state()
        resume_args = next(l for l in lines if l.startswith("RESUMED_ARGS="))
        self.assertNotIn("--approve-for-me", resume_args)

    def test_config_error_auto_ignores_user_config(self):
        # 旧版 CLI 读不了新版 config.toml：自动以 --ignore-user-config 重试并成功
        os.environ["KEEPER_MOCK_CONFIG_ERR"] = "1"
        r = self._run_keeper(self.state_dir, self.work_dir, ["测试任务"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("自动以 --ignore-user-config 重试", r.stdout)
        lines = self._mock_state()
        fresh_args = [l for l in lines if l.startswith("FRESH_ARGS=")]
        self.assertEqual(len(fresh_args), 2)  # 失败一次 + 自动忽略后重试
        self.assertIn("--ignore-user-config", fresh_args[1])

    def test_locked_session_auto_waits_then_resumes(self):
        # 会话被占（桌面应用持锁）：应自动等待重试直到锁释放，而不是终止
        os.environ["KEEPER_MOCK_LOCKED"] = "1"
        os.environ["KEEPER_MOCK_LOCKED_TIMES"] = "2"
        r = self._run_keeper(self.state_dir, self.work_dir,
                             ["测试任务", "--poll-minutes", "0.05"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("目标会话被另一个 codex 实例占用", r.stdout)
        attempts = [l for l in self._mock_state() if l.startswith("FRESH_ATTEMPT=")]
        self.assertEqual(attempts, ["FRESH_ATTEMPT=1", "FRESH_ATTEMPT=2",
                                    "FRESH_ATTEMPT=3"])

    def test_stop_file_stops_during_wait(self):
        os.environ["KEEPER_MOCK_RESET_IN_SECONDS"] = "3600"
        stop_file = os.path.join(self.state_dir, "stop.flag")
        cmd = [PY, os.path.join(HERE, "codex_keep_going.py"),
               "--codex", PY,
               "--codex-preargs", MOCK,
               "--state-dir", self.state_dir,
               "--work-dir", self.work_dir,
               "--grace-seconds", "0",
               "--stop-file", stop_file,
               "测试任务"]
        start = time.time()
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True,
                                encoding="utf-8", errors="replace")
        time.sleep(2.0)
        with open(stop_file, "w", encoding="utf-8") as f:
            f.write("stop")
        out, _ = proc.communicate(timeout=60)
        elapsed = time.time() - start
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("收到停止请求", out)
        # 不应真的等 3600 秒
        self.assertLess(elapsed, 30)


class TestGuiHelpers(unittest.TestCase):
    """GUI 纯函数：会话清单扫描与参数构造（不依赖显示器）。"""

    UUID1 = "123e4567-e89b-12d3-a456-426614174000"
    UUID2 = "223e4567-e89b-12d3-a456-426614174000"

    def _make_session(self, root, uuid, fname, lines):
        d = os.path.join(root, "sessions", "2026", "11", "29")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, fname)
        with open(p, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        return p

    def test_list_sessions(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._make_session(
                tmp, self.UUID1,
                f"rollout-2026-11-29T22-45-30-{self.UUID1}.jsonl",
                ['{"type":"thread.started","thread_id":"%s"}' % self.UUID1,
                 '{"type":"item.started","item":{"id":"i1","type":"user_message",'
                 '"role":"user","content":[{"type":"input_text","text":"修复所有失败的测试"}]}}'])
            p2 = self._make_session(
                tmp, self.UUID2,
                f"rollout-2026-11-28T09-00-00-{self.UUID2}.jsonl",
                ['{"type":"session_meta","payload":{"title":"旧版会话标题"}}'])
            # 无关文件应被忽略
            self._make_session(tmp, self.UUID2, "notes.txt", ["x"])
            os.utime(p2, (time.time(), time.time() + 100))
            sessions = gui.list_sessions(codex_home=tmp)
            self.assertEqual(len(sessions), 2)
            # mtime 新的在前
            self.assertEqual(sessions[0]["thread_id"], self.UUID2)
            self.assertEqual(sessions[0]["title"], "旧版会话标题")
            self.assertEqual(sessions[1]["thread_id"], self.UUID1)
            self.assertEqual(sessions[1]["started_at"], "2026-11-29 22:45:30")
            self.assertEqual(sessions[1]["title"], "修复所有失败的测试")

    def test_list_sessions_missing_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(gui.list_sessions(codex_home=tmp), [])

    def test_extract_skips_system_injections(self):
        # 模拟 Rust rollout 真实结构：environment_context 注入 -> Files mentioned + My request
        def msg(text):
            return json.dumps({"type": "event_msg", "payload": {
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": text}]}})
        lines = [
            msg("<environment_context><cwd>C:/x</cwd></environment_context>"),
            msg("# Files mentioned by the user:\n\n"
                "## paper_report.txt: D:/paper_report.txt\n\n"
                "## My request:\n修复引用错误"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "r.jsonl")
            with open(p, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            self.assertEqual(gui.extract_first_user_text(p), "修复引用错误")

    def test_build_keeper_args(self):
        cfg = {
            "mode": "resume", "session_id": "abc-123",
            "prompt_file": None, "continue_prompt": "继续干",
            "work_dir": "C:/proj", "codex": "codex",
            "approve_for_me": True, "model": "gpt-x",
            "sandbox": "workspace-write", "poll_minutes": 15,
            "grace_seconds": 60, "max_cycles": 0,
            "run_timeout_seconds": 0, "done_marker": "TASK COMPLETE",
            "max_network_retries": 30,
        }
        a = gui.build_keeper_args(cfg)
        self.assertIn("--session", a)
        self.assertIn("abc-123", a)
        self.assertIn("--approve-for-me", a)
        self.assertIn("--model", a)
        self.assertIn("gpt-x", a)
        self.assertIn("--sandbox", a)
        self.assertIn("workspace-write", a)
        # 新建模式：无 --session，有 --prompt-file
        cfg2 = dict(cfg, mode="new", session_id=None,
                    prompt_file="/tmp/p.txt", model="", sandbox="",
                    approve_for_me=False)
        a2 = gui.build_keeper_args(cfg2)
        self.assertNotIn("--session", a2)
        self.assertIn("--prompt-file", a2)
        self.assertIn("/tmp/p.txt", a2)
        self.assertNotIn("--approve-for-me", a2)
        self.assertNotIn("--model", a2)
        self.assertNotIn("--sandbox", a2)


class TestGuiSmoke(unittest.TestCase):
    """GUI ↔ keeper 全链路冒烟（真实 Tk，mock codex）。"""

    def test_gui_runs_keeper_to_completion(self):
        import tkinter as tk
        os.environ["KEEPER_MOCK_RESET_IN_SECONDS"] = "2"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                work = os.path.join(tmp, "work")
                os.makedirs(work)
                root = tk.Tk()
                root.withdraw()  # 不显示窗口
                app = gui.KeeperApp(root)
                # codex 下拉默认选候选第一位（桌面应用自带版本优先）
                cands = kg.find_codex_candidates()
                if cands:
                    self.assertEqual(app.codex_var.get(), cands[0])
                else:
                    self.assertEqual(app.codex_var.get(), "codex")
                # 自动审查勾选状态取决于 codex_var 指向的二进制是否支持
                self.assertEqual(
                    app.approve_var.get(),
                    "--approve-for-me" in kg.detect_exec_flags(app.codex_var.get()))
                app.mode_var.set("new")
                app._on_mode_change()
                app.prompt_text.insert("1.0", "冒烟测试任务")
                app.work_dir_var.set(work)
                app.extra_keeper_args = [
                    "--codex", PY, "--codex-preargs", MOCK,
                    "--grace-seconds", "0", "--poll-minutes", "0.05"]
                app.start()
                deadline = time.time() + 60
                while app.proc is not None and time.time() < deadline:
                    root.update()
                    time.sleep(0.02)
                root.update()
                log_text = app.log_view.get("1.0", "end")
                root.destroy()
                self.assertIsNone(app.proc, "守护进程应在 60 秒内完成")
                self.assertIn("检测到完成标记", log_text)
        finally:
            for k in list(os.environ):
                if k.startswith("KEEPER_MOCK_"):
                    del os.environ[k]


if __name__ == "__main__":
    unittest.main(verbosity=2)
