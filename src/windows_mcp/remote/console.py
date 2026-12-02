"""Local window owning a manually started Windows-MCP streamable-http server.

Usage: ``pythonw -m windows_mcp.remote.console`` (reads ``~/.windows-mcp/config.toml``).
"""

from __future__ import annotations

from collections import OrderedDict
from datetime import datetime
import ipaddress
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk
import tomllib

import psutil
import win32api
import win32con
import win32event
import win32gui
import win32job

CONFIG_FILE = Path("~/.windows-mcp/config.toml").expanduser()
LOG_NAME = "remote-console.log"
TITLE = "Windows-MCP 控制台"
EVENT_PREFIX = "@@WINDOWS_MCP_EVENT@@"
ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


class ProcessJob:
    """Close the entire owned process tree if the window exits unexpectedly."""

    def __init__(self, pid: int):
        self.handle = win32job.CreateJobObject(None, "")
        limits = win32job.QueryInformationJobObject(
            self.handle, win32job.JobObjectExtendedLimitInformation
        )
        limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(
            self.handle, win32job.JobObjectExtendedLimitInformation, limits
        )
        process = win32api.OpenProcess(
            win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, pid
        )
        try:
            win32job.AssignProcessToJobObject(self.handle, process)
        finally:
            process.Close()

    def close(self):
        if self.handle is not None:
            self.handle.Close()
            self.handle = None


def load_settings(config_path: Path):
    with config_path.open("rb") as stream:
        config = tomllib.load(stream)
    server = config.get("server", {})
    security = config.get("security", {})
    if server.get("transport") != "streamable-http":
        raise ValueError("此控制台需要 streamable-http 配置。")
    return {
        "host": server.get("host", "localhost"),
        "port": server.get("port", 8000),
        "scheme": "https" if server.get("ssl_certfile") else "http",
        "token": server.get("auth_key", ""),
        "allowlist": security.get("ip_allowlist", []),
    }


class ControlWindow:
    def __init__(self, root, config_path=CONFIG_FILE, auto_start=True):
        self.root = root
        self.config_path = Path(config_path)
        self.settings = load_settings(self.config_path)
        self.process = None
        self.job = None
        self.server_pid = None
        self.state = "stopped"
        self.closing = False
        self.stop_deadline = None
        self.messages = queue.Queue()
        self.activity = OrderedDict()
        self.last_network_refresh = 0.0
        self.log_line_count = 0
        self.generation = 0
        self.connections = []
        self.after_id = None
        self.log = logging.getLogger(f"windows_mcp_console.{id(self)}")
        self.log.setLevel(logging.INFO)
        self.log.propagate = False
        handler = RotatingFileHandler(
            self.config_path.parent / LOG_NAME,
            maxBytes=2_000_000,
            backupCount=2,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        self.log.addHandler(handler)
        self._build_window()
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.report_callback_exception = self._callback_error
        self.refresh_addresses()
        self.write_log("双击桌面快捷方式启动服务；关闭此窗口会停止服务。")
        self.after_id = root.after(150, self.tick)
        if auto_start:
            root.after(200, self.start)

    def _build_window(self):
        root = self.root
        root.title(TITLE)
        height = min(920, root.winfo_screenheight() - 100)
        root.geometry(f"1000x{height}")
        root.minsize(820, min(760, height))
        root.configure(bg="#f4f6f9")
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("TFrame", background="#f4f6f9")
        style.configure("TLabel", background="#f4f6f9", font=("Microsoft YaHei UI", 10))
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 21, "bold"))
        style.configure("Muted.TLabel", foreground="#637083")
        style.configure("TLabelframe", background="#f4f6f9")
        style.configure(
            "TLabelframe.Label", background="#f4f6f9", font=("Microsoft YaHei UI", 10, "bold")
        )
        style.configure("TButton", font=("Microsoft YaHei UI", 10), padding=(13, 7))
        style.configure("Treeview", font=("Microsoft YaHei UI", 10), rowheight=30)
        style.configure("Treeview.Heading", font=("Microsoft YaHei UI", 10, "bold"))

        container = ttk.Frame(root, padding=22)
        container.pack(fill="both", expand=True)
        container.columnconfigure(0, weight=1)
        container.rowconfigure(4, weight=1, minsize=135)
        container.rowconfigure(5, weight=1, minsize=150)
        top = ttk.Frame(container)
        top.grid(row=0, column=0, sticky="ew")
        ttk.Label(top, text="Windows-MCP", style="Title.TLabel").pack(side="left")
        self.status_var = tk.StringVar(value="● 已停止")
        self.status_label = ttk.Label(top, textvariable=self.status_var)
        self.status_label.pack(side="right", padx=4)
        ttk.Label(container, text="手动启动  ·  关闭窗口即停止服务", style="Muted.TLabel").grid(
            row=1, column=0, sticky="w", pady=(2, 14)
        )

        buttons = ttk.Frame(container)
        buttons.grid(row=2, column=0, sticky="ew", pady=(0, 14))
        self.start_button = ttk.Button(buttons, text="启动服务", command=self.start)
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(buttons, text="停止服务", command=self.stop, state="disabled")
        self.stop_button.pack(side="left", padx=8)
        ttk.Button(
            buttons, text="打开配置目录", command=lambda: os.startfile(str(self.config_path.parent))
        ).pack(side="right")

        addresses = ttk.LabelFrame(container, text="监听地址", padding=12)
        addresses.grid(row=3, column=0, sticky="ew")
        self.address_vars = {}
        for row, (key, label) in enumerate((("tailscale", "Tailscale"), ("lan", "局域网"))):
            var = tk.StringVar()
            self.address_vars[key] = var
            ttk.Label(addresses, text=label, width=11).grid(row=row, column=0, sticky="w", pady=4)
            entry = ttk.Entry(addresses, textvariable=var, state="readonly", font=("Consolas", 11))
            entry.grid(row=row, column=1, sticky="ew", padx=(0, 10))
            ttk.Button(addresses, text="复制地址", command=lambda k=key: self.copy_address(k)).grid(
                row=row, column=2
            )
        addresses.columnconfigure(1, weight=1)
        self.listen_var = tk.StringVar()
        ttk.Label(
            addresses, textvariable=self.listen_var, style="Muted.TLabel", wraplength=860
        ).grid(row=2, column=0, columnspan=3, sticky="w", pady=(8, 0))
        networks = "、".join(self.settings["allowlist"]) or "未设置"
        token_status = "已启用" if self.settings["token"] else "未启用"
        ttk.Label(
            addresses,
            text=f"令牌验证：{token_status}    允许来源：{networks}",
            style="Muted.TLabel",
        ).grid(row=3, column=0, columnspan=3, sticky="w", pady=(5, 0))

        clients = ttk.LabelFrame(container, text="当前连接", padding=10)
        clients.grid(row=4, column=0, sticky="nsew", pady=(14, 0))
        self.connection_var = tk.StringVar(value="已建立的 TCP 连接：0")
        ttk.Label(clients, textvariable=self.connection_var).pack(anchor="w", pady=(0, 6))
        columns = ("peer", "state", "request", "count", "last")
        self.tree = ttk.Treeview(clients, columns=columns, show="headings", height=4)
        for column, label, width in zip(
            columns,
            ("客户端 IP : 端口", "连接状态", "最近请求", "请求数", "最近活动"),
            (230, 100, 300, 70, 100),
        ):
            self.tree.heading(column, text=label)
            self.tree.column(
                column, width=width, minwidth=60, stretch=column in ("peer", "request")
            )
        ttk.Label(
            clients,
            text="客户端空闲时可能断开 HTTP 连接；最近访问记录仍保留在下方。",
            style="Muted.TLabel",
        ).pack(side="bottom", anchor="w", pady=(7, 0))
        self.tree.pack(fill="both", expand=True)

        logs = ttk.LabelFrame(container, text="运行与访问记录", padding=10)
        logs.grid(row=5, column=0, sticky="nsew", pady=(14, 0))
        self.log_widget = scrolledtext.ScrolledText(
            logs,
            height=6,
            state="disabled",
            wrap="word",
            font=("Consolas", 10),
            bg="#ffffff",
            fg="#243247",
            relief="flat",
            padx=8,
            pady=8,
        )
        self.log_widget.tag_configure("warning", foreground="#b45309")
        self.log_widget.tag_configure("error", foreground="#c02626")
        self.log_widget.pack(fill="both", expand=True)

    def write_log(self, text, tag=""):
        text = ANSI_ESCAPE.sub("", str(text)).strip()
        if not text:
            return
        if self.settings["token"]:
            text = text.replace(self.settings["token"], "[令牌已隐藏]")
        self.log.info(text)
        self.log_widget.configure(state="normal")
        self.log_widget.insert("end", f"{datetime.now():%H:%M:%S}  {text}\n", tag)
        self.log_line_count += text.count("\n") + 1
        if self.log_line_count > 700:
            self.log_widget.delete("1.0", "151.0")
            self.log_line_count -= 150
        self.log_widget.see("end")
        self.log_widget.configure(state="disabled")

    def refresh_addresses(self):
        networks = [ipaddress.ip_network(n, strict=False) for n in self.settings["allowlist"]]
        found = {"tailscale": [], "lan": []}
        tailscale_range = ipaddress.ip_network("100.64.0.0/10")
        for entries in psutil.net_if_addrs().values():
            for entry in entries:
                if entry.family != socket.AF_INET:
                    continue
                ip = ipaddress.ip_address(entry.address)
                if ip.is_loopback or not any(ip in n for n in networks):
                    continue
                key = "tailscale" if ip in tailscale_range else "lan"
                url = f"{self.settings['scheme']}://{ip}:{self.settings['port']}/mcp"
                if url not in found[key]:
                    found[key].append(url)
        for key, var in self.address_vars.items():
            var.set("  |  ".join(found[key]) or "未检测到对应网络地址")
        prefix = "监听" if self.state == "running" else "启动后监听"
        self.listen_var.set(
            f"{prefix}：{self.settings['host']}:{self.settings['port']}    Streamable HTTP"
        )
        self.last_network_refresh = time.monotonic()

    def copy_address(self, key):
        value = self.address_vars[key].get()
        if value.startswith("http"):
            self.root.clipboard_clear()
            self.root.clipboard_append(value)

    def set_state(self, state):
        self.state = state
        labels = {
            "stopped": ("● 已停止", "#637083"),
            "starting": ("● 启动中", "#b45309"),
            "running": ("● 正在运行", "#15803d"),
            "stopping": ("● 正在停止", "#b45309"),
            "error": ("● 启动失败", "#c02626"),
        }
        text, color = labels[state]
        self.status_var.set(text)
        self.status_label.configure(foreground=color)
        self.start_button.configure(state="normal" if state in ("stopped", "error") else "disabled")
        self.stop_button.configure(
            state="normal" if state in ("starting", "running") else "disabled"
        )
        self.refresh_addresses()

    def start(self):
        if self.process is not None or self.closing:
            return
        try:
            self.settings = load_settings(self.config_path)
            listeners = [
                c
                for c in psutil.net_connections(kind="tcp")
                if c.laddr
                and c.laddr.port == self.settings["port"]
                and c.status == psutil.CONN_LISTEN
            ]
            if listeners:
                raise RuntimeError(
                    f"端口 {self.settings['port']} 已被占用（PID {listeners[0].pid}）。请先停止原服务。"
                )
            self.activity.clear()
            self.generation += 1
            python = Path(sys.executable).with_name("python.exe")
            env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1", NO_COLOR="1")
            self.process = subprocess.Popen(
                [str(python), "-u", "-m", "windows_mcp.remote.server", str(self.config_path)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=str(self.config_path.parent),
                env=env,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            try:
                self.job = ProcessJob(self.process.pid)
            except Exception:
                process = psutil.Process(self.process.pid)
                for child in process.children(recursive=True):
                    child.kill()
                process.kill()
                self.process.wait(timeout=3)
                self.process = None
                raise
            self.server_pid = self.process.pid
            self.stop_deadline = None
            self.set_state("starting")
            self.write_log("正在启动 Windows-MCP…")
            threading.Thread(
                target=self._read_output,
                args=(self.process.stdout, self.generation),
                daemon=True,
            ).start()
        except Exception as exc:
            self.set_state("error")
            self.write_log(str(exc), "error")

    def _read_output(self, stream, generation):
        try:
            for line in stream:
                self.messages.put((generation, line.rstrip()))
        finally:
            stream.close()

    def stop(self):
        if self.process is None or self.state == "stopping":
            return
        self.set_state("stopping")
        self.stop_deadline = time.monotonic() + 7
        self.write_log("正在停止服务并断开客户端连接…")
        try:
            self.process.stdin.write("stop\n")
            self.process.stdin.flush()
        except OSError, ValueError:
            if self.job:
                self.job.close()

    def _handle_event(self, event):
        kind = event.get("event")
        if kind == "ready":
            self.server_pid = event["pid"]
            if self.state != "stopping":
                self.set_state("running")
                self.write_log("服务已启动，正在等待客户端连接。")
        elif kind == "error":
            self.write_log(event.get("message", "启动失败"), "error")
        elif kind == "request":
            key = (event["ip"], event["port"])
            previous = self.activity.pop(key, None)
            event["count"] = (previous["count"] if previous else 0) + 1
            self.activity[key] = event
            while len(self.activity) > 500:
                self.activity.popitem(last=False)
            status = event["status"]
            tag = "warning" if status in (401, 403) else "error" if status >= 500 else ""
            reason = (
                " · 令牌验证未通过" if status == 401 else " · 来源被拒绝" if status == 403 else ""
            )
            self.write_log(
                f"{event['ip']}:{event['port']}  {event['method']} {event['path']}  → {status}{reason}",
                tag,
            )

    def refresh_connections(self):
        connections = []
        if self.process is not None:
            pids = {self.process.pid, self.server_pid}
            try:
                pids.update(
                    c.pid for c in psutil.Process(self.process.pid).children(recursive=True)
                )
            except psutil.Error:
                pass
            try:
                connections = [
                    c
                    for c in psutil.net_connections(kind="tcp")
                    if c.pid in pids
                    and c.laddr
                    and c.laddr.port == self.settings["port"]
                    and c.status == psutil.CONN_ESTABLISHED
                    and c.raddr
                ]
            except psutil.Error as exc:
                self.write_log(f"无法读取连接列表：{exc}", "warning")
        self.connections = connections
        self.connection_var.set(f"已建立的 TCP 连接：{len(connections)}")
        desired = set()
        for connection in connections:
            key = (connection.raddr.ip, connection.raddr.port)
            item_id = f"{key[0]}:{key[1]}"
            desired.add(item_id)
            event = self.activity.get(key)
            values = (
                item_id,
                "已连接",
                f"{event['status']}  {event['method']} {event['path']}" if event else "等待请求",
                event["count"] if event else 0,
                datetime.fromtimestamp(event["timestamp"]).strftime("%H:%M:%S") if event else "—",
            )
            if self.tree.exists(item_id):
                self.tree.item(item_id, values=values)
            else:
                self.tree.insert("", "end", iid=item_id, values=values)
        for item_id in self.tree.get_children():
            if item_id not in desired:
                self.tree.delete(item_id)

    def tick(self):
        for _ in range(250):
            try:
                generation, line = self.messages.get_nowait()
            except queue.Empty:
                break
            if generation != self.generation:
                continue
            if line.startswith(EVENT_PREFIX):
                try:
                    self._handle_event(json.loads(line[len(EVENT_PREFIX) :]))
                except (ValueError, KeyError) as exc:
                    self.write_log(f"连接记录解析失败：{exc}", "warning")
            elif line:
                # Request details are already shown in a concise monitored record.
                if not re.search(r' - ".* HTTP/\d', line):
                    self.write_log(line)

        if self.process is not None:
            if (
                self.stop_deadline
                and time.monotonic() >= self.stop_deadline
                and self.process.poll() is None
            ):
                self.write_log("停止等待已结束，正在关闭服务进程。", "warning")
                self.job.close()
            exit_code = self.process.poll()
            if exit_code is not None:
                expected = self.state == "stopping"
                if self.job:
                    self.job.close()
                if self.process.stdin:
                    self.process.stdin.close()
                self.process = None
                self.server_pid = None
                self.stop_deadline = None
                self.set_state("stopped" if expected or exit_code == 0 else "error")
                self.write_log(
                    "服务已停止。" if expected else f"服务进程已退出（代码 {exit_code}）。"
                )
        self.refresh_connections()
        if time.monotonic() - self.last_network_refresh >= 5:
            self.refresh_addresses()
        if self.closing and self.process is None:
            self.destroy()
            return
        self.after_id = self.root.after(650, self.tick)

    def close(self):
        self.closing = True
        if self.process is not None:
            self.stop()
        else:
            self.destroy()

    def destroy(self):
        if self.after_id:
            self.root.after_cancel(self.after_id)
            self.after_id = None
        if self.job:
            self.job.close()
        for handler in self.log.handlers[:]:
            handler.close()
            self.log.removeHandler(handler)
        self.root.destroy()

    def _callback_error(self, exc_type, exc, traceback):
        self.write_log(f"窗口操作失败：{exc}", "error")


def main():
    mutex = win32event.CreateMutex(None, False, r"Local\WindowsMCPRemoteConsole")
    if win32api.GetLastError() == 183:
        hwnd = win32gui.FindWindow(None, TITLE)
        if hwnd:
            try:
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                win32gui.SetForegroundWindow(hwnd)
            except win32api.error:
                pass
        mutex.Close()
        return
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except AttributeError, OSError:
        pass
    root = tk.Tk()
    try:
        ControlWindow(root)
        root.mainloop()
    except Exception as exc:
        messagebox.showerror(TITLE, f"无法打开控制台：{exc}", parent=root)
        root.destroy()
    finally:
        mutex.Close()


if __name__ == "__main__":
    main()
