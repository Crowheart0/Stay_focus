#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
keeper_gui.py — Codex 续跑守护的图形界面（Tkinter，零第三方依赖）。

功能：
- 新建任务 / 从本机 codex 会话清单中选择一个会话续跑（自动扫描
  <CODEX_HOME>/sessions/ 下的 rollout 文件，格式：
  rollout-YYYY-MM-DDTHH-MM-SS-<thread_id>.jsonl）
- 常用参数可视化配置（自动审查、模型锁定、沙箱、轮询间隔等）
- 实时日志、状态与停止按钮（通过 stop 文件协议正常停掉守护进程）

运行：python keeper_gui.py
"""

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import codex_keep_going as kg  # noqa: E402

# ---------------------------------------------------------------------------
# 会话清单扫描（纯函数，可单测）
# ---------------------------------------------------------------------------

ROLLOUT_RE = re.compile(
    r"^rollout-(\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2})-"
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{12})(?:_[0-9a-fA-F-]{36})?\.jsonl$"
)


def default_codex_home():
    if os.environ.get("CODEX_HOME"):
        return os.environ["CODEX_HOME"]
    return os.path.join(os.path.expanduser("~"), ".codex")


def _dig_text(obj):
    """从任意 JSON 结构里尽力挖出第一段文本。"""
    if isinstance(obj, str):
        return obj.strip()
    if isinstance(obj, list):
        for x in obj:
            t = _dig_text(x)
            if t:
                return t
    if isinstance(obj, dict):
        if obj.get("type") == "input_text" and obj.get("text"):
            return str(obj["text"]).strip()
        for key in ("text", "content", "input", "prompt"):
            t = _dig_text(obj.get(key))
            if t:
                return t
    return None


def _user_text(obj):
    """若结构中存在 role=user 的消息文本则返回，否则 None。
    刻意忽略 developer/system 消息（Rust rollout 里它们排在用户消息之前）。"""
    if isinstance(obj, list):
        for x in obj:
            t = _user_text(x)
            if t:
                return t
        return None
    if isinstance(obj, dict):
        if obj.get("role") == "user":
            t = _dig_text(obj.get("content") or obj.get("text"))
            if t:
                return t
        for key in ("item", "payload", "message"):
            v = obj.get(key)
            if isinstance(v, (dict, list)):
                t = _user_text(v)
                if t:
                    return t
    return None


def _dig_title(obj):
    """递归找 title/subject/name 字段（legacy 会话元数据的标题来源）。"""
    if isinstance(obj, list):
        for x in obj:
            t = _dig_title(x)
            if t:
                return t
        return None
    if isinstance(obj, dict):
        for k in ("title", "subject", "name"):
            v = obj.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        for key in ("item", "payload", "message"):
            v = obj.get(key)
            if isinstance(v, (dict, list)):
                t = _dig_title(v)
                if t:
                    return t
    return None


def _clean_user_text(t):
    """清洗用户消息文本：跳过 <environment_context> 等系统注入，
    Files mentioned 结构取 ## My request: 之后的真实指令。"""
    t = (t or "").strip()
    if not t or t.startswith("<"):
        return None
    m = re.search(r"##\s*my\s+request\s*:?\s*\n?", t, re.IGNORECASE)
    if m:
        t = t[m.end():].strip()
        return t or None
    if t.startswith("# Files mentioned"):
        return None
    return t


def extract_first_user_text(path, max_chars=80):
    """读 rollout 文件头部，提取第一条用户消息作为标题；
    没有用户消息则退回 legacy 的 title 字段；都没有返回空串。"""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            head = f.read(262144)
    except OSError:
        return ""
    fallback_title = None
    for line in head.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        t = _user_text(obj)
        if t:
            t = _clean_user_text(t)
            if t:
                return t[:max_chars]
        if fallback_title is None:
            fallback_title = _dig_title(obj)
    return (fallback_title or "")[:max_chars]


def list_sessions(codex_home=None, limit=300):
    """扫描 <CODEX_HOME>/sessions/ 下全部 rollout 文件。

    返回按修改时间倒序的列表：
    [{"thread_id", "started_at", "title", "path", "mtime"}, ...]
    """
    root = os.path.join(codex_home or default_codex_home(), "sessions")
    results = []
    if not os.path.isdir(root):
        return results
    for dirpath, _dirs, filenames in os.walk(root):
        for fn in filenames:
            m = ROLLOUT_RE.match(fn)
            if not m:
                continue
            path = os.path.join(dirpath, fn)
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            date, clock = m.group(1).split("T")
            results.append({
                "thread_id": m.group(2),
                "started_at": f"{date} {clock.replace('-', ':')}",
                "title": "",
                "path": path,
                "mtime": mtime,
            })
    results.sort(key=lambda r: r["mtime"], reverse=True)
    # 同一 thread 可能落多个 rollout 文件（revert/fork），只保留每个 thread 最新一个
    seen = {}
    deduped = []
    for r in results:
        if r["thread_id"] not in seen:
            seen[r["thread_id"]] = r
            deduped.append(r)
    deduped = deduped[:limit]
    for r in deduped:
        r["title"] = extract_first_user_text(r["path"]) or "（无标题）"
    return deduped


def build_keeper_args(cfg):
    """由界面配置生成 keeper 的命令行参数列表（不含程序名与 prompt-file 之外的输入）。

    cfg 字段：mode("new"|"resume"), session_id, prompt_file, continue_prompt,
    work_dir, codex, approve_for_me, model, sandbox, poll_minutes,
    grace_seconds, max_cycles, run_timeout_seconds, done_marker,
    max_network_retries。
    """
    a = []
    if cfg.get("mode") == "resume":
        a += ["--session", cfg["session_id"]]
    if cfg.get("prompt_file"):
        a += ["--prompt-file", cfg["prompt_file"]]
    a += [
        "--continue-prompt", cfg["continue_prompt"],
        "--work-dir", cfg["work_dir"],
        "--codex", cfg.get("codex") or "codex",
        "--poll-minutes", str(cfg["poll_minutes"]),
        "--grace-seconds", str(cfg["grace_seconds"]),
        "--max-cycles", str(cfg["max_cycles"]),
        "--run-timeout-seconds", str(cfg["run_timeout_seconds"]),
        "--done-marker", cfg["done_marker"],
        "--max-network-retries", str(cfg["max_network_retries"]),
    ]
    if cfg.get("approve_for_me"):
        a.append("--approve-for-me")
    if cfg.get("ignore_user_config"):
        a.append("--ignore-user-config")
    if cfg.get("model"):
        a += ["--model", cfg["model"]]
    if cfg.get("sandbox"):
        a += ["--sandbox", cfg["sandbox"]]
    return a


# ---------------------------------------------------------------------------
# 图形界面
# ---------------------------------------------------------------------------

class KeeperApp:
    def __init__(self, root):
        self.root = root
        root.title("Codex 续跑守护")
        root.geometry("1040x680")
        root.minsize(860, 560)

        self.proc = None          # keeper 子进程
        self.q = queue.Queue()    # 日志行队列
        self.stop_file = None
        self.state_dir = None
        self.prompt_tmp = None
        self.sessions = []
        self._status_after = None
        self.extra_keeper_args = []  # 测试/高级用途：追加到 keeper 命令行的额外参数

        self._build_ui()
        self.refresh_sessions()
        self._apply_version_capabilities()

    # ---------------- UI ----------------

    def _build_ui(self):
        paned = ttk.PanedWindow(self.root, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)

        left = ttk.Frame(paned)
        right = ttk.Frame(paned)
        paned.add(left, weight=1)
        paned.add(right, weight=2)

        # ---- 左侧：任务选择 + 参数 ----
        mode_frame = ttk.LabelFrame(left, text="任务来源")
        mode_frame.pack(fill=tk.X, pady=(0, 6))
        self.mode_var = tk.StringVar(value="new")
        ttk.Radiobutton(mode_frame, text="新建任务", value="new",
                        variable=self.mode_var,
                        command=self._on_mode_change).grid(row=0, column=0, sticky="w")
        ttk.Radiobutton(mode_frame, text="续跑已有会话", value="resume",
                        variable=self.mode_var,
                        command=self._on_mode_change).grid(row=0, column=1, sticky="w")

        # 新建任务输入
        self.new_frame = ttk.LabelFrame(left, text="任务指令")
        self.new_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 6))
        self.prompt_text = tk.Text(self.new_frame, height=7, wrap="word",
                                   undo=True)
        self.prompt_text.pack(fill=tk.BOTH, expand=True, padx=4, pady=4)
        hint = ttk.Label(self.new_frame,
                         text="写清楚验收标准（如“跑通哪些测试”），agent 完成后会输出 TASK COMPLETE。",
                         foreground="#666")
        hint.pack(anchor="w", padx=4, pady=(0, 4))

        # 会话清单
        self.resume_frame = ttk.LabelFrame(left, text="codex 会话清单（自动读取）")
        self.resume_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 6))
        cols = ("time", "title", "id")
        self.tree = ttk.Treeview(self.resume_frame, columns=cols,
                                 show="headings", height=8)
        self.tree.heading("time", text="开始时间")
        self.tree.heading("title", text="任务标题")
        self.tree.heading("id", text="会话 ID")
        self.tree.column("time", width=130, anchor="w")
        self.tree.column("title", width=220, anchor="w")
        self.tree.column("id", width=180, anchor="w")
        self.tree.pack(fill=tk.BOTH, expand=True, padx=4, pady=4)
        self.tree.bind("<Double-1>", lambda e: self._select_session())
        btn_row = ttk.Frame(self.resume_frame)
        btn_row.pack(fill=tk.X, padx=4, pady=(0, 4))
        ttk.Button(btn_row, text="刷新清单", command=self.refresh_sessions).pack(side=tk.LEFT)
        ttk.Button(btn_row, text="选中该会话", command=self._select_session).pack(side=tk.LEFT, padx=4)
        ttk.Button(btn_row, text="使用最新会话", command=self._use_latest).pack(side=tk.LEFT)

        # 续跑指令
        cp_frame = ttk.LabelFrame(left, text="续跑指令（每次限额恢复后发给 agent）")
        cp_frame.pack(fill=tk.X, pady=(0, 6))
        self.continue_var = tk.StringVar(value=kg.DEFAULT_CONTINUE_PROMPT)
        ttk.Entry(cp_frame, textvariable=self.continue_var).pack(fill=tk.X, padx=4, pady=4)

        # 参数
        opt = ttk.LabelFrame(left, text="参数")
        opt.pack(fill=tk.X)
        self.work_dir_var = tk.StringVar(value=os.getcwd())
        # codex 候选：桌面应用自带版本（与配置同代）优先，PATH 上的次之
        self.codex_candidates = kg.find_codex_candidates()
        self.codex_var = tk.StringVar(
            value=self.codex_candidates[0] if self.codex_candidates else "codex")
        self.ignore_config_var = tk.BooleanVar(value=False)
        self.approve_var = tk.BooleanVar(value=True)
        self.model_var = tk.StringVar(value="")
        self.sandbox_var = tk.StringVar(value="")
        self.poll_var = tk.StringVar(value="15")
        self.grace_var = tk.StringVar(value="60")
        self.cycles_var = tk.StringVar(value="0")
        self.timeout_var = tk.StringVar(value="0")
        self.netretry_var = tk.StringVar(value="30")
        self.marker_var = tk.StringVar(value=kg.DONE_MARKER)

        opt.grid_columnconfigure(1, weight=1)
        row = 0
        ttk.Label(opt, text="工作目录").grid(row=row, column=0, sticky="w", padx=4, pady=2)
        ttk.Entry(opt, textvariable=self.work_dir_var).grid(row=row, column=1, sticky="ew", padx=4, pady=2)
        ttk.Button(opt, text="浏览…", command=self._pick_dir).grid(row=row, column=2, padx=4)
        row += 1
        ttk.Label(opt, text="codex 程序").grid(row=row, column=0, sticky="w", padx=4, pady=2)
        self.codex_combo = ttk.Combobox(opt, textvariable=self.codex_var,
                                        values=self.codex_candidates)
        self.codex_combo.grid(row=row, column=1, sticky="ew", padx=4, pady=2)
        row += 1
        self.approve_check = ttk.Checkbutton(
            opt, text="--approve-for-me 自动审查（无人值守推荐，不耗限额）",
            variable=self.approve_var)
        self.approve_check.grid(row=row, column=0, columnspan=2, sticky="w", padx=4, pady=2)
        row += 1
        ttk.Checkbutton(opt, text="忽略用户 config.toml（旧版 CLI 读不了新版配置时）",
                        variable=self.ignore_config_var).grid(row=row, column=0, columnspan=2, sticky="w", padx=4, pady=2)
        row += 1
        ttk.Label(opt, text="锁定模型（可空）").grid(row=row, column=0, sticky="w", padx=4, pady=2)
        ttk.Entry(opt, textvariable=self.model_var).grid(row=row, column=1, sticky="ew", padx=4, pady=2)
        row += 1
        ttk.Label(opt, text="沙箱模式").grid(row=row, column=0, sticky="w", padx=4, pady=2)
        ttk.Combobox(opt, textvariable=self.sandbox_var, state="readonly",
                     values=("", "read-only", "workspace-write")).grid(row=row, column=1, sticky="ew", padx=4, pady=2)
        row += 1
        ttk.Label(opt, text="轮询间隔(分钟)").grid(row=row, column=0, sticky="w", padx=4, pady=2)
        ttk.Entry(opt, textvariable=self.poll_var, width=8).grid(row=row, column=1, sticky="w", padx=4, pady=2)
        row += 1
        ttk.Label(opt, text="重置缓冲(秒)").grid(row=row, column=0, sticky="w", padx=4, pady=2)
        ttk.Entry(opt, textvariable=self.grace_var, width=8).grid(row=row, column=1, sticky="w", padx=4, pady=2)
        row += 1
        ttk.Label(opt, text="最多续跑轮数(0=不限)").grid(row=row, column=0, sticky="w", padx=4, pady=2)
        ttk.Entry(opt, textvariable=self.cycles_var, width=8).grid(row=row, column=1, sticky="w", padx=4, pady=2)
        row += 1
        ttk.Label(opt, text="单次超时(秒,0=不限)").grid(row=row, column=0, sticky="w", padx=4, pady=2)
        ttk.Entry(opt, textvariable=self.timeout_var, width=8).grid(row=row, column=1, sticky="w", padx=4, pady=2)
        row += 1
        ttk.Label(opt, text="网络错误重试上限(0=不限)").grid(row=row, column=0, sticky="w", padx=4, pady=2)
        ttk.Entry(opt, textvariable=self.netretry_var, width=8).grid(row=row, column=1, sticky="w", padx=4, pady=2)

        # ---- 右侧：控制 + 日志 ----
        ctrl = ttk.Frame(right)
        ctrl.pack(fill=tk.X, pady=(0, 6))
        self.start_btn = ttk.Button(ctrl, text="开始", command=self.start)
        self.start_btn.pack(side=tk.LEFT)
        self.stop_btn = ttk.Button(ctrl, text="停止", command=self.stop, state=tk.DISABLED)
        self.stop_btn.pack(side=tk.LEFT, padx=6)
        self.status_var = tk.StringVar(value="就绪（未运行）")
        ttk.Label(ctrl, textvariable=self.status_var, foreground="#064").pack(side=tk.LEFT, padx=6)
        ttk.Button(ctrl, text="打开日志目录", command=self._open_log_dir).pack(side=tk.RIGHT)

        log_frame = ttk.LabelFrame(right, text="运行日志")
        log_frame.pack(fill=tk.BOTH, expand=True)
        self.log_view = tk.Text(log_frame, wrap="word", state=tk.DISABLED)
        vsb = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_view.yview)
        self.log_view.configure(yscrollcommand=vsb.set)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        self.log_view.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=4, pady=4)

        self._on_mode_change()

    def _apply_version_capabilities(self):
        """按已安装 codex 版本的能力适配界面（老版本没有 --approve-for-me）。"""
        try:
            flags = kg.detect_exec_flags(kg.resolve_codex_binary(self.codex_var.get()))
        except Exception:
            return
        if "--approve-for-me" not in flags:
            self.approve_var.set(False)
            self.approve_check.configure(
                state=tk.DISABLED,
                text="--approve-for-me 自动审查（当前 codex 版本不支持；exec 非交互模式默认全自动审批）")

    def _on_mode_change(self):
        if self.mode_var.get() == "new":
            self.new_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 6))
            self.resume_frame.pack_forget()
        else:
            self.resume_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 6))
            self.new_frame.pack_forget()

    def _pick_dir(self):
        d = filedialog.askdirectory(initialdir=self.work_dir_var.get() or None)
        if d:
            self.work_dir_var.set(os.path.normpath(d))

    def _append_log(self, line):
        self.log_view.configure(state=tk.NORMAL)
        self.log_view.insert(tk.END, line)
        self.log_view.see(tk.END)
        self.log_view.configure(state=tk.DISABLED)

    # ---------------- 会话清单 ----------------

    def refresh_sessions(self):
        try:
            self.sessions = list_sessions()
        except Exception as e:  # 扫描失败不应让界面崩溃
            self.sessions = []
            messagebox.showerror("扫描会话失败", str(e))
        self.tree.delete(*self.tree.get_children())
        for s in self.sessions:
            self.tree.insert("", tk.END, iid=s["thread_id"],
                             values=(s["started_at"], s["title"], s["thread_id"]))
        n = len(self.sessions)
        self._append_log(f"[界面] 会话清单已刷新：共 {n} 条\n")

    def _select_session(self):
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("提示", "先在清单里点选一个会话（双击或点“选中该会话”）")
            return
        self.mode_var.set("resume")
        self._on_mode_change()
        self._append_log(f"[界面] 已选择会话 {sel[0]}\n")

    def _use_latest(self):
        if not self.sessions:
            messagebox.showinfo("提示", "没有找到任何会话")
            return
        self.mode_var.set("resume")
        self._on_mode_change()
        self.tree.selection_set(self.sessions[0]["thread_id"])
        self._append_log(f"[界面] 已选择最新会话 {self.sessions[0]['thread_id']}\n")

    def _open_log_dir(self):
        if not self.state_dir or not os.path.isdir(self.state_dir):
            return
        try:
            if sys.platform == "win32":
                os.startfile(self.state_dir)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", self.state_dir])
            else:
                subprocess.Popen(["xdg-open", self.state_dir])
        except OSError:
            pass

    # ---------------- 启停 ----------------

    def _gather_cfg(self):
        def _int(v, name, minimum=0):
            try:
                n = int(float(str(v).strip()))
            except ValueError:
                raise ValueError(f"{name} 必须是数字")
            if n < minimum:
                raise ValueError(f"{name} 不能小于 {minimum}")
            return n

        cfg = {
            "mode": self.mode_var.get(),
            "session_id": None,
            "prompt_file": None,
            "continue_prompt": self.continue_var.get().strip() or kg.DEFAULT_CONTINUE_PROMPT,
            "work_dir": os.path.abspath(self.work_dir_var.get().strip() or "."),
            "codex": self.codex_var.get().strip() or "codex",
            "approve_for_me": self.approve_var.get(),
            "ignore_user_config": self.ignore_config_var.get(),
            "model": self.model_var.get().strip(),
            "sandbox": self.sandbox_var.get().strip(),
            "poll_minutes": _int(self.poll_var.get(), "轮询间隔"),
            "grace_seconds": _int(self.grace_var.get(), "重置缓冲"),
            "max_cycles": _int(self.cycles_var.get(), "最多续跑轮数"),
            "run_timeout_seconds": _int(self.timeout_var.get(), "单次超时"),
            "done_marker": self.marker_var.get().strip() or kg.DONE_MARKER,
            "max_network_retries": _int(self.netretry_var.get(), "网络重试上限"),
        }
        if not os.path.isdir(cfg["work_dir"]):
            raise ValueError(f"工作目录不存在：{cfg['work_dir']}")
        # codex 路径解析 + 启动前检查（裸命令名在 Windows 下需 PATHEXT 解析）
        resolved = kg.resolve_codex_binary(cfg["codex"])
        if not (os.path.isfile(resolved) or shutil.which(cfg["codex"])):
            raise ValueError(
                f"找不到 codex 程序：{cfg['codex']}\n\n"
                "请先安装 Codex CLI（npm i -g @openai/codex），"
                "或在“参数 > codex 程序”一栏填写完整路径。")
        cfg["codex"] = resolved
        if cfg["mode"] == "resume":
            sel = self.tree.selection()
            if not sel:
                raise ValueError("请先在会话清单中选择一个会话")
            cfg["session_id"] = sel[0]
        else:
            prompt = self.prompt_text.get("1.0", "end").strip()
            if not prompt:
                raise ValueError("请填写任务指令")
            fd, tmp = tempfile.mkstemp(prefix="keeper_prompt_", suffix=".txt")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(prompt)
            cfg["prompt_file"] = tmp
        return cfg

    def start(self):
        if self.proc is not None:
            return
        try:
            cfg = self._gather_cfg()
        except ValueError as e:
            messagebox.showerror("配置有误", str(e))
            return

        self.state_dir = os.path.join(cfg["work_dir"], ".codex-keeper")
        self.stop_file = os.path.join(self.state_dir, "stop.flag")
        if os.path.exists(self.stop_file):
            try:
                os.remove(self.stop_file)
            except OSError:
                pass

        args = [os.path.join(HERE, "codex_keep_going.py"),
                "--state-dir", self.state_dir,
                "--stop-file", self.stop_file]
        args += build_keeper_args(cfg)
        args += list(self.extra_keeper_args)

        cmd = [sys.executable] + args
        self._append_log(f"[界面] 启动：{' '.join(cmd)}\n")
        try:
            flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            env = dict(os.environ)
            env["PYTHONUTF8"] = "1"  # 保证 keeper 的管道输出为 UTF-8，避免中文乱码
            self.proc = subprocess.Popen(
                cmd, cwd=cfg["work_dir"], stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, bufsize=1,
                encoding="utf-8", errors="replace", creationflags=flags, env=env)
        except OSError as e:
            messagebox.showerror("启动失败", str(e))
            return

        threading.Thread(target=self._pump_stdout, daemon=True).start()
        self.start_btn.configure(state=tk.DISABLED)
        self.stop_btn.configure(state=tk.NORMAL)
        self.status_var.set("运行中…")
        self._poll_queue()
        self._poll_status()

    def _pump_stdout(self):
        try:
            for line in self.proc.stdout:
                self.q.put(line)
        finally:
            self.q.put(None)

    def _poll_queue(self):
        try:
            while True:
                line = self.q.get_nowait()
                if line is None:
                    rc = self.proc.wait()
                    try:
                        self.proc.stdout.close()
                    except OSError:
                        pass
                    kind = "完成" if rc == 0 else f"结束（退出码 {rc}）"
                    self._append_log(f"[界面] 守护进程已{kind}\n")
                    self.status_var.set(kind)
                    self.start_btn.configure(state=tk.NORMAL)
                    self.stop_btn.configure(state=tk.DISABLED)
                    self.proc = None
                    self._cleanup_prompt_tmp()
                    if self._status_after:
                        self.root.after_cancel(self._status_after)
                        self._status_after = None
                    return
                self._append_log(line)
        except queue.Empty:
            pass
        if self.proc is not None:
            self.root.after(150, self._poll_queue)

    def _poll_status(self):
        if self.proc is None or not self.state_dir:
            return
        path = os.path.join(self.state_dir, "state.json")
        try:
            with open(path, encoding="utf-8") as f:
                st = json.load(f)
            kind = st.get("last_kind")
            label = {"limit": "等待限额重置", "network": "网络重试中",
                     "locked": "等待会话锁释放",
                     "success": "回合进行中", "other": "遇到错误"}.get(kind, "运行中")
            self.status_var.set(f"{label} · 已续跑 {st.get('cycles', 0)} 轮")
        except (OSError, ValueError):
            self.status_var.set("运行中…")
        self._status_after = self.root.after(2000, self._poll_status)

    def _cleanup_prompt_tmp(self):
        if self.prompt_tmp:
            try:
                os.remove(self.prompt_tmp)
            except OSError:
                pass
            self.prompt_tmp = None

    def stop(self):
        if self.proc is None:
            return
        self.status_var.set("停止中…（等待当前回合或睡眠片结束）")
        try:
            with open(self.stop_file, "w", encoding="utf-8") as f:
                f.write("stop")
        except OSError:
            pass
        # 兜底：10 秒后仍未退出则强制结束
        def _force_check(delay):
            if self.proc is not None and self.proc.poll() is None:
                if delay >= 10:
                    self._append_log("[界面] 守护进程未响应停止请求，强制结束\n")
                    self.proc.terminate()
                    self.root.after(3000, lambda: self._kill_if_alive())
                else:
                    self.root.after(2000, lambda: _force_check(delay + 2))
        _force_check(0)

    def _kill_if_alive(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()

    def on_close(self):
        if self.proc is not None:
            if not messagebox.askyesno("退出", "守护进程仍在运行，确定停止并退出吗？"):
                return
            self.stop()
        self._cleanup_prompt_tmp()
        self.root.destroy()


def main():
    root = tk.Tk()
    app = KeeperApp(root)
    root.protocol("WM_DELETE_WINDOW", app.on_close)
    root.mainloop()


if __name__ == "__main__":
    main()
