"""Native Windows interface for Agent Desk."""

import argparse
import json
import math
import os
import re
import queue
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

import bridge
from agents import PROVIDERS, login_workbuddy
from engine import Engine
from store import Store
from memory_panel import MemoryPanel
import operations
from task_board import TaskBoard, collaboration_mark
from permissions import APPROVALS, CONNECTIONS, MODES, default_approval, describe


"""配色：暖纸面 + 陶土色强调，不用纯白、冷灰和饱和蓝。"""
BG = "#F6F2EC"          # 页面纸面
PANEL = "#EEE8DF"       # 侧栏，比页面略深
WHITE = "#FFFDFA"       # 纸白：时间线、卡片、对话框
FIELD = "#F1ECE4"       # 输入框与普通按钮的底
INK = "#2B2622"         # 主文字
INK2 = "#514840"        # 正文
MUTED = "#8A8075"       # 说明文字
FAINT = "#B5AA9C"       # 最弱一级：时间戳、提示
LINE = "#E5DDD0"        # 发丝线
SHADE = "#E9E1D5"       # 卡片描边（与底色同色系，不是硬边）
ACCENT = "#B0603A"      # 陶土
ACCENT_DARK = "#96502E"
SOFT = "#F3E4D7"        # 强调底
GLOW = "#EBCDB4"
OK = "#5F7F63"          # 鼠尾草绿
FONT = ("Microsoft YaHei UI", 10)
LABELS = {"queued": "排队中", "running": "执行中", "completed": "已完成",
          "failed": "失败", "interrupted": "已中断"}
FOLLOW_NATIVE = "跟随原生会话"
NEW_SESSION = "新建原生会话"

_light_family = None


def light_family():
    """细体字重：标题与品牌名用它，避免所有文字同一黑度。"""
    global _light_family
    if _light_family is None:
        try:
            names = set(tkfont.families())
        except tk.TclError:
            names = set()
        _light_family = "Microsoft YaHei UI Light" if "Microsoft YaHei UI Light" in names else FONT[0]
    return _light_family


def face(size=10, weight="normal", light=False):
    return (light_family() if light else FONT[0], size, weight)


def shorten_path(path, limit=58):
    """路径过长时从中间省略，保留盘符与最后两级目录，不换行、不切断目录名。"""
    if len(path) <= limit:
        return path
    head = limit // 2 - 2
    tail = limit - head - 1
    return path[:head].rstrip("\\/") + "\u2026" + path[-tail:].lstrip("\\/")


def title(parent, text, size=17, bg=BG, light=False):
    return tk.Label(parent, text=text, anchor="w", bg=bg, fg=INK,
                    font=face(size, "normal" if light else "bold", light=light))


def label(parent, text="", bg=BG, fg=MUTED, size=10):
    return tk.Label(parent, text=text, anchor="w", bg=bg, fg=fg, font=face(size))


def work_area(root):
    """去掉任务栏后的可用区域：窗口默认高度按它算，底部不会被任务栏遮住。"""
    try:
        import ctypes
        from ctypes import wintypes
        rect = wintypes.RECT()
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
            return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top
    except Exception:
        pass
    return 0, 0, root.winfo_screenwidth(), root.winfo_screenheight()


def keep_wrapped(widget, event):
    """让标签跟随自身宽度换行，长状态文字不再被裁切。"""
    wanted = max(140, event.width - 2)
    if int(widget.cget("wraplength")) != wanted:
        widget.configure(wraplength=wanted)


def round_rect(canvas, x1, y1, x2, y2, radius, **options):
    radius = max(0.0, min(radius, (x2 - x1) / 2, (y2 - y1) / 2))
    points = []
    # 屏幕坐标 y 向下，所以用 cy - sin 才是数学意义上的逆时针四个角
    for cx, cy, start in ((x2 - radius, y1 + radius, 0), (x1 + radius, y1 + radius, 90),
                          (x1 + radius, y2 - radius, 180), (x2 - radius, y2 - radius, 270)):
        for step in range(0, 91, 15):
            angle = math.radians(start + step)
            points.extend((cx + radius * math.cos(angle), cy - radius * math.sin(angle)))
    return canvas.create_polygon(points, smooth=False, **options)


class Dot(tk.Canvas):
    """状态点：连接、运行、审批都用它。"""

    def __init__(self, parent, color=FAINT, bg=BG, size=8):
        self.color, self.size = color, size
        super().__init__(parent, width=size, height=size, bg=bg, highlightthickness=0, bd=0)
        self.draw()

    def draw(self):
        self.delete("all")
        size = self.size
        self.create_oval(1, 1, size - 1, size - 1, fill=self.color, outline="")

    def set_color(self, color):
        if color != self.color:
            self.color = color
            self.draw()


class Mark(tk.Canvas):
    """品牌标记：一盏台灯落在桌面上的暖光。全应用只有这一处图形，是记忆点。"""

    def __init__(self, parent, size=104, bg=BG):
        super().__init__(parent, width=size, height=int(size * 0.86), bg=bg, highlightthickness=0, bd=0)
        self.size = size
        self.bind("<Configure>", lambda _event: self.draw())
        self.draw()

    def draw(self):
        self.delete("all")
        width = self.winfo_width() or self.size
        height = self.winfo_height() or int(self.size * 0.86)
        cx, cy = width / 2, height * 0.45
        radius = min(width, height) * 0.42
        for factor, color in ((1.0, "#F4E7DB"), (0.72, "#F0DCCB"), (0.46, GLOW), (0.2, ACCENT)):
            self.create_oval(cx - radius * factor, cy - radius * factor,
                             cx + radius * factor, cy + radius * factor, fill=color, outline="")
        desk = height * 0.87
        self.create_line(cx - radius * 1.2, desk, cx + radius * 1.2, desk, fill=LINE, width=2, capstyle="round")


class SoftButton(tk.Canvas):
    """圆角按钮：没有硬边框，靠底色、留白和字重区分层级。"""

    STYLES = {
        "ghost": dict(fill=FIELD, hover="#E9E1D5", press="#E0D6C9", fg=INK, off="#F4F0E9", off_fg=FAINT),
        "quiet": dict(fill=None, hover=FIELD, press="#E9E1D5", fg=INK2, off=None, off_fg=FAINT),
        "soft": dict(fill=SOFT, hover="#EED8C7", press="#E6CBB6", fg=ACCENT_DARK, off="#F1EAE2", off_fg=FAINT),
        "primary": dict(fill=ACCENT, hover=ACCENT_DARK, press="#82462A", fg="#FFF8F2", off="#DCC8B9", off_fg="#FFF8F2"),
        "danger": dict(fill=SOFT, hover="#EED3C0", press="#E5C3AC", fg=ACCENT_DARK, off="#F1EAE2", off_fg=FAINT),
    }

    def __init__(self, parent, text="", command=None, kind="ghost", bg=BG, padx=14, pady=7,
                 size=10, weight="normal", radius=10, state="normal"):
        self.kind = kind
        self._text = text
        self._command = command
        self._state = state
        self._hover = False
        self._press = False
        self._padx, self._pady = padx, pady
        self._font = face(size, weight)
        self._radius = radius
        self._size = (0, 0)
        super().__init__(parent, bg=bg, highlightthickness=0, bd=0,
                         cursor="hand2" if state == "normal" else "arrow")
        self._measure()
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Configure>", lambda _event: self._draw())
        self._draw()

    def _measure(self):
        metrics = tkfont.Font(root=self, font=self._font)
        self._size = (metrics.measure(self._text) + self._padx * 2,
                      metrics.metrics("linespace") + self._pady * 2)
        tk.Canvas.configure(self, width=self._size[0], height=self._size[1])

    def _draw(self):
        width = self.winfo_width() or self._size[0]
        height = self.winfo_height() or self._size[1]
        if width < 4 or height < 4:
            return
        spec = self.STYLES[self.kind]
        if self._state != "normal":
            fill, ink = spec["off"], spec["off_fg"]
        elif self._press:
            fill, ink = spec["press"], spec["fg"]
        elif self._hover:
            fill, ink = spec["hover"], spec["fg"]
        else:
            fill, ink = spec["fill"], spec["fg"]
        self.delete("all")
        if fill:
            round_rect(self, 0.5, 0.5, width - 0.5, height - 0.5, self._radius, fill=fill, outline="")
        self.create_text(width / 2, height / 2, text=self._text, font=self._font, fill=ink)

    def _on_enter(self, _event):
        self._hover = True
        self._draw()

    def _on_leave(self, _event):
        self._hover = self._press = False
        self._draw()

    def _on_press(self, _event):
        if self._state == "normal":
            self._press = True
            self._draw()

    def _on_release(self, _event):
        pressed, self._press = self._press, False
        self._draw()
        if pressed and self._state == "normal" and self._command:
            self._command()

    def configure(self, cnf=None, **kw):
        if cnf:
            kw.update(cnf)
        redraw = False
        for key in ("text", "state", "command", "kind"):
            if key not in kw:
                continue
            value = kw.pop(key)
            if key == "text":
                self._text = value
                self._measure()
            elif key == "state":
                self._state = value
                tk.Canvas.configure(self, cursor="hand2" if value == "normal" else "arrow")
            elif key == "command":
                self._command = value
            else:
                self.kind = value
            redraw = True
        if kw:
            tk.Canvas.configure(self, **kw)
        if redraw:
            self._draw()

    config = configure

    def cget(self, key):
        if key == "text":
            return self._text
        if key == "state":
            return self._state
        if key == "command":
            return self._command
        return tk.Canvas.cget(self, key)

    def invoke(self):
        if self._state == "normal" and self._command:
            return self._command()


class SoftCard(tk.Frame):
    """圆角卡片：Canvas 画底，内容放在内缩的 body 里，圆角不会被正文盖住。"""

    def __init__(self, parent, bg=BG, fill=WHITE, outline=SHADE, radius=14, inset=10):
        super().__init__(parent, bg=bg)
        self.fill, self.outline, self.radius = fill, outline, radius
        self.ring = None
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0)
        self.canvas.place(x=0, y=0, relwidth=1, relheight=1)
        self.body = tk.Frame(self, bg=fill)
        self.body.pack(fill="both", expand=True, padx=inset, pady=inset)
        self.canvas.bind("<Configure>", lambda _event: self.draw())
        self.draw()

    def draw(self):
        width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
        if width < 6 or height < 6:
            return
        self.canvas.delete("all")
        round_rect(self.canvas, 1, 1, width - 1, height - 1, self.radius,
                   fill=self.fill, outline=self.ring or self.outline, width=2 if self.ring else 1)

    def set_ring(self, color):
        if color != self.ring:
            self.ring = color
            self.draw()


class Pill(tk.Canvas):
    """状态胶囊：成员、运行、审批、归档。"""

    TONES = {
        "plain": (FIELD, INK2, None),
        "warm": (SOFT, ACCENT_DARK, ACCENT),
        "ok": ("#E4EBE2", OK, OK),
        "faint": (None, MUTED, None),
    }

    def __init__(self, parent, text, tone="plain", bg=BG, size=9):
        self.fill, self.ink, self.dot = self.TONES[tone]
        self.text = text
        self.font = face(size)
        metrics = tkfont.Font(root=parent, font=self.font)
        self.width = metrics.measure(text) + 20 + (12 if self.dot else 0)
        self.height = metrics.metrics("linespace") + 10
        super().__init__(parent, width=self.width, height=self.height, bg=bg, highlightthickness=0, bd=0)
        self.draw()

    def draw(self):
        self.delete("all")
        width, height = self.width, self.height
        if self.fill:
            round_rect(self, 0.5, 0.5, width - 0.5, height - 0.5, height / 2, fill=self.fill, outline="")
        left = 10
        if self.dot:
            self.create_oval(10, height / 2 - 3, 16, height / 2 + 3, fill=self.dot, outline="")
            left = 22
        self.create_text(left, height / 2, text=self.text, font=self.font, fill=self.ink, anchor="w")


class Flow(tk.Frame):
    """会换行的胶囊行。"""

    def __init__(self, parent, bg=BG, gap=6, line=6):
        super().__init__(parent, bg=bg)
        self.gap, self.line = gap, line
        self.pills = []
        self.bind("<Configure>", lambda _event: self.after_idle(self.reflow))

    def set_items(self, items):
        for pill in self.pills:
            pill.destroy()
        self.pills = [Pill(self, text, tone, bg=self.cget("bg")) for text, tone in items]
        self.reflow()

    def reflow(self):
        width = self.winfo_width()
        if not width:
            return
        x = y = row = 0
        for pill in self.pills:
            if x and x + pill.width > width:
                x, y = 0, y + row + self.line
                row = 0
            pill.place(x=x, y=y)
            x += pill.width + self.gap
            row = max(row, pill.height)
        self.configure(height=y + row if self.pills else 0)


def time_label(timestamp):
    return datetime.fromisoformat(timestamp).astimezone().strftime("%m-%d %H:%M")


def session_label(item):
    """One readable row for a native DSH session."""
    name = item.get("title") or "（未命名会话）"
    folder = Path(item.get("cwd") or "").name
    stamp = ""
    if item.get("updatedAt"):
        try:
            stamp = datetime.fromtimestamp(item["updatedAt"] / 1000).strftime("%m-%d %H:%M")
        except (ValueError, OSError, OverflowError):
            stamp = ""
    parts = [name]
    if folder:
        parts.append(folder)
    if item.get("running"):
        parts.append("运行中")
    if stamp:
        parts.append(stamp)
    return " · ".join(parts)


def resolve_recipients(text, selection, members):
    labels = {m["label"].casefold(): m["id"] for m in members}
    all_names = ("所有成员", "所有人")
    alternatives = sorted((*labels, *all_names), key=len, reverse=True)
    if not alternatives:
        return text, []
    prefix = re.compile(r"^@(" + "|".join(re.escape(x) for x in alternatives) + r")(?=$|[\s,，:：])", re.IGNORECASE)
    remaining = text.strip()
    explicit = []
    while (match := prefix.match(remaining)) is not None:
        explicit.append(match.group(1).casefold())
        remaining = remaining[match.end():].lstrip(" \t\r\n,，:：")
    if explicit:
        targets = list(labels.values()) if any(x in all_names for x in explicit) else [labels[x] for x in explicit]
        return remaining, targets
    return text, [m["id"] for m in members if selection in ("所有成员", m["label"])]


class MemberDialog(simpledialog.Dialog):
    def __init__(self, parent, names=(), member=None, cwd=None):
        self.names = set(names)
        self.member = member
        self.cwd = cwd or os.getcwd()
        self.sessions = []
        self.catalog = []
        self.bridge_error = None
        self.bridge_checked = False
        self.bridge_poll = None
        self.bridge = bridge.Client()
        super().__init__(parent, title="修改成员权限" if member else "添加成员")

    def body(self, master):
        self.configure(bg=WHITE)
        master.configure(padx=22, pady=18, bg=WHITE)
        master.columnconfigure(1, weight=1)
        self.provider = ttk.Combobox(master, values=list(PROVIDERS.values()), state="readonly", width=30)
        self.provider.set(PROVIDERS[self.member["provider"]] if self.member else "Codex")
        self.name = ttk.Entry(master, width=32)
        self.model = ttk.Entry(master, width=32)
        self.connection = ttk.Combobox(master, values=list(CONNECTIONS), state="readonly", width=30)
        self.connection.set(next(name for name, value in CONNECTIONS.items()
                                 if value == ((self.member["connection_mode"] or "headless") if self.member else "desktop")))
        self.session = ttk.Combobox(master, state="readonly", width=30)
        self.preset = ttk.Combobox(master, state="readonly", width=30)
        self.mode = ttk.Combobox(master, values=list(MODES), state="readonly", width=30)
        self.approval = ttk.Combobox(master, values=list(APPROVALS), state="readonly", width=30)
        self.workspace = ttk.Label(master, wraplength=330, justify="left", foreground=MUTED)
        self.rows = {}
        fields = [
            ("provider", "Agent", self.provider),
            ("connection", "运行方式", self.connection),
            ("session", "原生会话", self.session),
            ("preset", "权限预设", self.preset),
            ("workspace", "工作目录", self.workspace),
            ("name", "房间昵称", self.name),
            ("model", "模型", self.model),
            ("mode", "执行权限", self.mode),
            ("approval", "额外审批", self.approval),
        ]
        for row, (key, text, widget) in enumerate(fields):
            caption = ttk.Label(master, text=text)
            caption.grid(row=row, column=0, sticky="w", padx=(0, 14), pady=7)
            widget.grid(row=row, column=1, sticky="ew", pady=7)
            self.rows[key] = (caption, widget)
        self.hint = ttk.Label(master, wraplength=380, justify="left", foreground=MUTED)
        self.hint.grid(row=len(fields), column=0, columnspan=2, pady=(12, 0), sticky="w")

        self.provider.bind("<<ComboboxSelected>>", self.update_provider)
        self.connection.bind("<<ComboboxSelected>>", self.update_connection)
        self.session.bind("<<ComboboxSelected>>", self.update_workspace)
        self.preset.bind("<<ComboboxSelected>>", self.update_policy)
        self.mode.bind("<<ComboboxSelected>>", self.update_policy)

        if self.member:
            self.name.insert(0, self.member["label"])
            self.model.insert(0, self.member["model"] or "")
            for widget in (self.provider, self.name):
                widget.configure(state="disabled")
            self.mode.set(next(label for label, value in MODES.items() if value == self.member["mode"]))
            self.approval.set(next(label for label, value in APPROVALS.items() if value == self.member["approval"]))
        self.update_provider()
        if self.member and self.member["provider"] == "codex":
            self.approval.set(next(k for k, v in APPROVALS.items() if v == self.member["approval"]))
        return self.provider

    # ---- bridge data -------------------------------------------------------

    def load_bridge(self):
        if self.bridge_checked:
            return
        self.bridge_checked = True
        result = queue.SimpleQueue()
        self.bridge_error = "正在加载原生会话…"

        def fetch():
            try:
                payload = self.bridge.request("GET", "/agent-desk/sessions", timeout=10)
                result.put((payload, None))
            except Exception as exc:
                result.put(({}, str(exc)))

        def poll():
            self.bridge_poll = None
            try:
                payload, self.bridge_error = result.get_nowait()
            except queue.Empty:
                self.bridge_poll = self.after(75, poll)
                return
            self.sessions = [item for item in payload.get("sessions", []) if not item.get("archived")]
            self.catalog = (payload.get("catalog") or {}).get("options", [])
            if self.desktop():
                self.update_connection()

        threading.Thread(target=fetch, daemon=True).start()
        self.bridge_poll = self.after(75, poll)

    def destroy(self):
        if self.bridge_poll is not None:
            self.after_cancel(self.bridge_poll)
            self.bridge_poll = None
        super().destroy()

    def desktop(self):
        return self.provider.get() == "DeepSeek" and self.connection.get() == "DSH Desktop"

    def show(self, key, visible):
        caption, widget = self.rows[key]
        if visible:
            caption.grid()
            widget.grid()
        else:
            caption.grid_remove()
            widget.grid_remove()

    def update_provider(self, _=None):
        wb = self.provider.get() == "WorkBuddy"
        self.mode.configure(values=list(MODES)[:2] if wb else list(MODES))
        if wb and not self.member:
            self.mode.set("只读")
        deep = self.provider.get() == "DeepSeek"
        if deep:
            self.load_bridge()
            if not self.member:
                self.connection.set("DSH Desktop")
            self.connection.configure(state="readonly")
        else:
            self.connection.set("DSH Headless")
            self.connection.configure(state="disabled")
        self.update_connection()

    def update_connection(self, _=None):
        deep = self.provider.get() == "DeepSeek"
        desktop = self.desktop()
        if desktop:
            self.load_bridge()
            self.refresh_sessions()
            self.refresh_presets()
        self.show("connection", deep)
        self.show("session", desktop)
        self.show("preset", desktop)
        self.show("workspace", desktop)
        self.show("mode", not desktop)
        self.show("approval", not desktop)
        self.update_workspace()
        self.update_policy()

    def refresh_sessions(self):
        values = [NEW_SESSION] + [session_label(item) for item in self.sessions]
        self.session.configure(values=values, state="readonly" if self.desktop() else "disabled")
        current = NEW_SESSION
        if self.member and self.member["connection_mode"] == "desktop" and self.member["native_id"]:
            for index, item in enumerate(self.sessions):
                if item.get("id") == self.member["native_id"]:
                    current = values[index + 1]
                    break
            else:
                current = f"已绑定 {self.member['native_id'][:18]}…"
                values = [current] + values
                self.session.configure(values=values)
        self.session.set(current)

    def refresh_presets(self):
        values = [FOLLOW_NATIVE] + [option.get("name") or option.get("value") for option in self.catalog]
        self.preset.configure(values=values)
        current = FOLLOW_NATIVE
        wanted = (self.member or {}).get("native_preset")
        if wanted:
            for option in self.catalog:
                if option.get("value") == wanted:
                    current = option.get("name") or wanted
                    break
        self.preset.set(current)

    def selected_session(self):
        if not self.desktop():
            return None
        text = self.session.get()
        for item in self.sessions:
            if session_label(item) == text:
                return item
        return None

    def update_workspace(self, _=None):
        item = self.selected_session()
        if item:
            self.workspace.configure(text=item.get("cwd") or self.cwd)
            return
        if self.member and self.member["workspace"]:
            self.workspace.configure(text=self.member["workspace"])
        else:
            self.workspace.configure(text=self.cwd + "（新建原生会话时使用）")

    def selected_preset(self):
        text = self.preset.get()
        if text == FOLLOW_NATIVE:
            return None
        for option in self.catalog:
            if (option.get("name") or option.get("value")) == text:
                return option
        return None

    def update_policy(self, _=None):
        provider = self.provider.get()
        scoped_modes = ("只读", "工作区可写") if provider in ("WorkBuddy", "Antigravity") else tuple(MODES)
        self.mode.configure(values=scoped_modes)
        if self.mode.get() and self.mode.get() not in scoped_modes:
            self.mode.set("只读")
        if provider in ("WorkBuddy", "Antigravity"):
            self.approval.set(next(key for key, value in APPROVALS.items() if value == "never"))
            self.approval.configure(state="disabled")
            guidance = (
                "WorkBuddy Code CLI 独立会话。只读提供读取和搜索，工作区可写增加编辑和写入。复核时关闭工具。"
                if provider == "WorkBuddy" else
                "Antigravity CLI 独立会话。只读档位采用原生规划模式，工作区可写采用原生编辑模式。"
            )
            self.hint.configure(text=guidance)
            return
        if self.desktop():
            option = self.selected_preset()
            if option:
                sandbox = option.get("sandbox")
                approval = option.get("approval")
                if sandbox in MODES.values():
                    self.mode.set(next(label for label, value in MODES.items() if value == sandbox))
                if approval in ("ask", "never"):
                    code = "on-request" if approval == "ask" else "never"
                    self.approval.set(next(label for label, value in APPROVALS.items() if value == code))
            if self.bridge_error == "正在加载原生会话…":
                text = self.bridge_error
            elif self.bridge_error:
                text = ("未连接 DSH Desktop：%s\n可切到「DSH Headless」，或先启动桌面端。" % self.bridge_error)
            else:
                text = ("下一次发送时向 DSH 应用所选预设。"
                        "「跟随原生会话」不会改动桌面端现有设置。"
                        "\n模型留空跟随原生设置；也可填模型 ID 或 provider/model。")
            self.hint.configure(text=text)
            return
        deep = self.provider.get() == "DeepSeek"
        if not self.mode.get():
            self.mode.set("只读" if deep else "工作区可写")
        mode = MODES[self.mode.get()] if self.mode.get() in MODES else "workspace-write"
        policy = default_approval("deepseek" if deep else "codex", mode)
        self.approval.set(next(k for k, v in APPROVALS.items() if v == policy))
        self.approval.configure(state="disabled" if deep else "readonly")
        descriptions = {
            "read-only": "只读模式允许读取文件和运行受限命令。",
            "workspace-write": "允许写入工作区和原生运行时许可的临时目录。",
            "danger-full-access": "完全访问允许执行命令并修改工作区外的文件。请只授予可信成员。",
        }
        extra = ("DSH Headless 会拒绝额外授权请求。" if deep else
                 "按需询问和非信任命令审批可在执行详情里处理。")
        self.hint.configure(text=f"{descriptions[mode]}{extra}\n原生档位  {mode}   ·   交接复核始终只读")

    def validate(self):
        name = (self.name.get().strip() or self.provider.get()).casefold()
        if not self.member and (name in self.names or name in ("所有成员", "所有人", "无")):
            messagebox.showerror("同名成员", "请设置一个未占用的成员昵称。", parent=self)
            return False
        if self.desktop() and self.bridge_error:
            messagebox.showerror("未连接 DSH Desktop", self.bridge_error, parent=self)
            return False
        if self.desktop() and not self.catalog:
            messagebox.showerror("没有可用权限", "DSH Desktop 没有返回权限预设，暂时无法添加原生成员。", parent=self)
            return False
        return True

    def apply(self):
        provider = next(k for k, v in PROVIDERS.items() if v == self.provider.get())
        connection = CONNECTIONS[self.connection.get()] if provider == "deepseek" else "headless"
        result = {
            "provider": provider,
            "label": self.name.get().strip() or self.provider.get(),
            "model": self.model.get().strip(),
            "connection_mode": connection,
        }
        if connection == "desktop":
            item = self.selected_session()
            text = self.session.get()
            if item:
                result.update({"native_id": item.get("id"), "workspace": item.get("cwd"),
                               "native_title": item.get("title")})
            elif self.member and text != NEW_SESSION:
                result.update({"native_id": self.member["native_id"],
                               "workspace": self.member["workspace"],
                               "native_title": self.member["native_title"]})
            else:
                result.update({"native_id": None,
                               "workspace": (self.member or {}).get("workspace") or self.cwd,
                               "native_title": None})
            option = self.selected_preset()
            result["native_preset"] = option.get("value") if option else None
            sandbox = (option or {}).get("sandbox")
            approval = (option or {}).get("approval")
            if sandbox in MODES.values():
                result["mode"] = sandbox
            else:
                result["mode"] = (self.member or {}).get("mode", "workspace-write")
            result["approval"] = {"ask": "on-request", "never": "never"}.get(
                approval, (self.member or {}).get("approval", "on-request"))
        else:
            result["mode"] = MODES[self.mode.get()]
            result["approval"] = APPROVALS[self.approval.get()]
            result["native_preset"] = None
            result["native_id"] = None
            result["workspace"] = None
            result["native_title"] = None
        self.result = result

    def buttonbox(self):
        bar = tk.Frame(self, bg=WHITE)
        bar.pack(fill="x", padx=22, pady=(2, 20))
        SoftButton(bar, "保存成员", self.ok, kind="primary", bg=WHITE, padx=18).pack(side="right")
        SoftButton(bar, "取消", self.cancel, kind="quiet", bg=WHITE, padx=14).pack(side="right", padx=8)
        self.bind("<Return>", self.ok)
        self.bind("<Escape>", self.cancel)


class RoomDialog(simpledialog.Dialog):
    def __init__(self, parent, kind, projects, selected, preset=None):
        self.kind = kind
        self.paths = [item["cwd"] for item in projects]
        self.names = [item["name"] for item in projects]
        self.selected = selected
        self.preset = preset
        self.members = []
        super().__init__(parent, title="新建房间" if kind == "room" else "新建单聊")

    def body(self, master):
        self.configure(bg=WHITE)
        master.configure(padx=22, pady=18, bg=WHITE)
        ttk.Label(master, background=WHITE, text="工作区").pack(anchor="w", pady=(2, 6))
        row = tk.Frame(master, bg=WHITE)
        row.pack(fill="x")
        self.folder = ttk.Combobox(row, state="readonly", width=44, values=self.folder_labels())
        self.folder.current(self.selected)
        self.folder.pack(side="left", fill="x", expand=True)
        self.folder.bind("<<ComboboxSelected>>", self.show_path)
        SoftButton(row, "浏览…", self.browse, kind="ghost", bg=WHITE, padx=12).pack(side="right", padx=(8, 0))
        self.path_hint = ttk.Label(master, background=WHITE, foreground=FAINT)
        self.path_hint.pack(anchor="w", pady=(6, 0))
        self.show_path()
        ttk.Label(master, background=WHITE, text="会话名称（可选）").pack(anchor="w", pady=(16, 6))
        self.name = ttk.Entry(master)
        self.name.pack(fill="x")
        ttk.Label(master, background=WHITE, text="成员" if self.kind == "room" else "聊天对象").pack(anchor="w", pady=(16, 6))
        actions = tk.Frame(master, bg=WHITE)
        actions.pack(fill="x")
        for provider, caption in (("codex", "Codex"), ("deepseek", "DeepSeek Desktop"), ("workbuddy", "WorkBuddy")):
            SoftButton(actions, caption, lambda key=provider: self.quick_add(key),
                       kind="ghost", bg=WHITE, padx=12).pack(side="left", padx=(0, 6))
        SoftButton(actions, "自定义成员…", self.add, kind="quiet", bg=WHITE, padx=10).pack(side="left", padx=(0, 6))
        SoftButton(actions, "移除", self.remove, kind="quiet", bg=WHITE, padx=10).pack(side="right")
        self.list = tk.Listbox(master, height=4 if self.kind == "room" else 2, font=FONT, relief="flat",
                               bg=FIELD, fg=INK2, borderwidth=0, highlightthickness=0, exportselection=False,
                               selectbackground=SOFT, selectforeground=INK, activestyle="none")
        self.list.pack(fill="x", pady=(12, 0))
        if self.preset:
            self.quick_add(self.preset)
        return self.name

    def buttonbox(self):
        bar = tk.Frame(self, bg=WHITE)
        bar.pack(fill="x", padx=22, pady=(4, 20))
        SoftButton(bar, "创建房间" if self.kind == "room" else "开始聊天", self.ok,
                   kind="primary", bg=WHITE, padx=18).pack(side="right")
        SoftButton(bar, "取消", self.cancel, kind="quiet", bg=WHITE, padx=14).pack(side="right", padx=8)
        self.bind("<Return>", self.ok)
        self.bind("<Escape>", self.cancel)

    def folder_labels(self):
        return [name if self.names.count(name) == 1 else path for name, path in zip(self.names, self.paths)]

    def show_path(self, _=None):
        path = self.paths[self.folder.current()]
        # 单行显示，过长时从中间省略，避免把目录名从中间切断
        self.path_hint.configure(text=shorten_path(path))

    def browse(self):
        path = filedialog.askdirectory(title="选择工作区", parent=self, mustexist=True,
                                       initialdir=self.paths[self.folder.current()])
        if path:
            path = str(Path(path).resolve())
            if path not in self.paths:
                self.paths.append(path)
                self.names.append(Path(path).name or path)
                self.folder.configure(values=self.folder_labels())
            self.folder.current(self.paths.index(path))
            self.show_path()

    def quick_add(self, provider):
        label = PROVIDERS[provider]
        if self.kind == "room":
            for index, member in enumerate(self.members):
                if member["label"].casefold() == label.casefold():
                    self.list.selection_clear(0, "end")
                    self.list.selection_set(index)
                    return
        value = dict(provider=provider, label=label, model="", mode="workspace-write", approval="on-request")
        if provider == "deepseek":
            value["connection_mode"] = "desktop"
        if provider == "workbuddy":
            value.update(mode="read-only", approval="never")
        self.append_member(value)

    def add(self):
        names = [m["label"].casefold() for m in self.members] if self.kind == "room" else []
        result = MemberDialog(self, names, cwd=self.paths[self.folder.current()]).result
        if result:
            self.append_member(result)

    def append_member(self, result):
        if self.kind == "direct":
            self.members.clear()
            self.list.delete(0, "end")
        self.members.append(result)
        if result.get("connection_mode") == "desktop":
            extra = f"Desktop · {result.get('native_preset') or FOLLOW_NATIVE}"
            if result.get("native_id"):
                extra += " · " + (result.get("native_title") or result["native_id"])
        else:
            extra = describe(result["mode"], result["approval"])
        self.list.insert("end", f"  {result['label']}   ·   {extra}")
        self.list.selection_clear(0, "end")
        self.list.selection_set("end")
        self.list.see("end")

    def remove(self):
        selected = self.list.curselection()
        if selected:
            self.members.pop(selected[0])
            self.list.delete(selected[0])

    def validate(self):
        if not self.members:
            messagebox.showerror("会话设置", "请选择至少一位成员。", parent=self)
            return False
        if not Path(self.paths[self.folder.current()]).is_dir():
            messagebox.showerror("工作区不可用", "这个目录已不可用，请选择其他工作区。", parent=self)
            return False
        return True

    def apply(self):
        for member in self.members:
            if member.get("connection_mode") == "desktop" and not member.get("native_id"):
                member["workspace"] = self.paths[self.folder.current()]
        name = self.name.get().strip()
        if not name:
            name = "、".join(m["label"] for m in self.members[:3]) + datetime.now().strftime(" · %m-%d %H:%M:%S")
        self.result = name, self.members, self.paths[self.folder.current()]


class Desk:
    def __init__(self, root, store, on_close=None, workspace=None):
        self.root = root
        self.store = store
        if workspace is None:
            db_path = store.db.execute("PRAGMA database_list").fetchone()["file"]
            workspace = Path(db_path).parent / "Workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        self.home_project = store.add_project("默认工作区", workspace)
        self.preferred = store.settings().get("preferred_project", self.home_project)
        self.engine = Engine(store)
        for room in store.rooms():
            for member in store.members(room["id"]):
                if (member["connection_mode"] or "headless") == "desktop":
                    self.engine.watch_member(member["id"])
        self.on_close = on_close
        self.room_id = None
        self.selected_message = None
        self.selected_run = None
        self.quote = None
        self.message_limit = 80
        self.drafts = {}
        self.closing = False
        self.bridge_status = {"ok": False, "title": "DSH Desktop", "detail": "检测中…"}
        self.shown_bridge = None
        root.title("Agent Desk")
        left, top, usable_w, usable_h = work_area(root)
        root.geometry(f"{min(1180, usable_w - 48)}x{min(780, usable_h - 72)}+{left + 24}+{top + 24}")
        root.minsize(890, 575)
        root.configure(bg=BG)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.make_ui()
        self.refresh_list()
        remembered = store.settings().get("active_room")
        rooms = store.rooms()
        if remembered and store.room(remembered) and not store.room(remembered)["archived"]:
            self.open_room(remembered)
        elif rooms:
            self.open_room(rooms[0]["id"])
        else:
            self.refresh_room(reset_members=True)
        self.tick_timer = self.root.after(140, self.poll)
        self.root.bind("<Destroy>", self.cancel_poll, add="+")
        threading.Thread(target=self.watch_bridge, daemon=True).start()

    def setup_styles(self):
        """把 ttk 默认控件调成暖色、扁平、无硬边框。"""
        style = ttk.Style()
        style.theme_use("clam")
        style.configure(".", font=FONT)
        style.configure("TFrame", background=WHITE)
        style.configure("TLabel", background=WHITE, foreground=INK2, font=FONT)
        style.configure("TButton", background=FIELD, foreground=INK, borderwidth=0, relief="flat",
                        padding=(14, 7), focuscolor=FIELD, bordercolor=FIELD, lightcolor=FIELD, darkcolor=FIELD)
        style.map("TButton",
                  background=[("pressed", "#E0D6C9"), ("active", "#E9E1D5"), ("disabled", "#F4F0E9")],
                  foreground=[("disabled", FAINT)])
        style.configure("Primary.TButton", background=ACCENT, foreground="#FFF8F2")
        style.map("Primary.TButton",
                  background=[("pressed", "#82462A"), ("active", ACCENT_DARK), ("disabled", "#DCC8B9")],
                  foreground=[("disabled", "#FFF8F2")])
        style.configure("TCombobox", fieldbackground=FIELD, background=FIELD, borderwidth=0, relief="flat",
                        padding=(10, 6), arrowsize=12, arrowcolor=MUTED, focuscolor=ACCENT, foreground=INK,
                        bordercolor=FIELD, lightcolor=FIELD, darkcolor=FIELD)
        style.map("TCombobox",
                  fieldbackground=[("readonly", FIELD), ("readonly focus", WHITE), ("focus", WHITE),
                                   ("disabled", FIELD)],
                  selectbackground=[("readonly", FIELD), ("readonly focus", WHITE)],
                  selectforeground=[("readonly", INK), ("readonly focus", INK), ("focus", INK)],
                  foreground=[("readonly", INK), ("readonly focus", INK), ("focus", INK), ("disabled", FAINT)],
                  bordercolor=[("focus", ACCENT), ("readonly focus", ACCENT)],
                  lightcolor=[("focus", ACCENT), ("readonly focus", ACCENT)],
                  darkcolor=[("focus", ACCENT), ("readonly focus", ACCENT)],
                  background=[("active", FIELD), ("pressed", FIELD)],
                  arrowcolor=[("active", INK2), ("disabled", FAINT)])
        style.configure("TEntry", fieldbackground=FIELD, borderwidth=0, relief="flat", padding=(10, 7),
                        foreground=INK, focuscolor=ACCENT, bordercolor=FIELD, lightcolor=FIELD, darkcolor=FIELD)
        style.map("TEntry", fieldbackground=[("focus", WHITE), ("disabled", "#F4F0E9")],
                  foreground=[("disabled", FAINT)],
                  bordercolor=[("focus", ACCENT)], lightcolor=[("focus", ACCENT)], darkcolor=[("focus", ACCENT)])
        for name, surface in (("TCheckbutton", WHITE), ("Panel.TCheckbutton", PANEL)):
            style.configure(name, background=surface, foreground=INK2, borderwidth=0, relief="flat",
                            indicatorbackground=FIELD, indicatorforeground=ACCENT, focuscolor=surface)
            style.map(name, background=[("active", surface)],
                      indicatorbackground=[("selected", SOFT), ("active", "#E9E1D5")])
        style.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=INK2, rowheight=34,
                        borderwidth=0, indent=14, font=FONT, bordercolor=PANEL, lightcolor=PANEL, darkcolor=PANEL)
        style.map("Treeview", background=[("selected", SOFT)], foreground=[("selected", INK)])
        style.configure("Vertical.TScrollbar", background="#E6DED2", troughcolor=WHITE, bordercolor=WHITE,
                        arrowcolor=WHITE, arrowsize=11, borderwidth=0)
        style.map("Vertical.TScrollbar", background=[("active", "#D9CFC1"), ("pressed", "#CFC3B3")])
        # 去掉滚动条上下箭头，只留轨道与滑块，视觉上更安静
        style.layout("Vertical.TScrollbar",
                     [("Vertical.Scrollbar.trough",
                       {"sticky": "ns", "children": [("Vertical.Scrollbar.thumb",
                                                      {"expand": "1", "sticky": "nswe"})]})])
        self.root.option_add("*TCombobox*Listbox.background", WHITE)
        self.root.option_add("*TCombobox*Listbox.foreground", INK)
        self.root.option_add("*TCombobox*Listbox.selectBackground", SOFT)
        self.root.option_add("*TCombobox*Listbox.selectForeground", INK)
        self.root.option_add("*TCombobox*Listbox.font", FONT)

    def make_ui(self):
        self.setup_styles()
        sidebar = tk.Frame(self.root, bg=PANEL, width=292)
        sidebar.pack(side="left", fill="y")
        sidebar.pack_propagate(False)

        brand = tk.Frame(sidebar, bg=PANEL)
        brand.pack(fill="x", padx=18, pady=(20, 0))
        Mark(brand, size=32, bg=PANEL).pack(side="left", padx=(0, 9))
        tk.Label(brand, text="Agent Desk", bg=PANEL, fg=INK2, font=face(15, light=True)).pack(side="left")

        self.new_btn = SoftButton(sidebar, "＋ 新建会话", self.new_menu, kind="soft", bg=PANEL, pady=9)
        self.new_btn.pack(fill="x", padx=18, pady=(18, 2))

        block = tk.Frame(sidebar, bg=PANEL)
        block.pack(fill="x", padx=18, pady=(16, 0))
        tk.Label(block, text="工作区", bg=PANEL, fg=FAINT, font=face(9)).pack(anchor="w", pady=(0, 5))
        row = tk.Frame(block, bg=PANEL)
        row.pack(fill="x")
        self.project_choice = ttk.Combobox(row, state="readonly", width=16)
        self.project_choice.pack(side="left", fill="x", expand=True)
        self.project_choice.bind("<<ComboboxSelected>>", self.remember_workspace)
        SoftButton(row, "浏览", self.add_project, kind="quiet", bg=PANEL, padx=10).pack(side="left", padx=(4, 0))

        search = tk.Frame(sidebar, bg=PANEL)
        search.pack(fill="x", padx=18, pady=(14, 0))
        tk.Label(search, text="搜索", bg=PANEL, fg=FAINT, font=face(9)).pack(anchor="w", pady=(0, 5))
        self.query = tk.StringVar()
        entry = ttk.Entry(search, textvariable=self.query)
        entry.pack(fill="x")
        entry.bind("<Escape>", lambda _: self.query.set(""))

        def focus_search(_):
            entry.focus_set()
            entry.select_range(0, "end")
            return "break"

        self.root.bind("<Control-f>", focus_search)
        self.query.trace_add("write", lambda *_: self.refresh_list())

        tk.Label(sidebar, text="会话", bg=PANEL, fg=FAINT, font=face(9)).pack(anchor="w", padx=18, pady=(18, 4))
        self.tree = ttk.Treeview(sidebar, height=1, show="tree", selectmode="browse")
        self.tree.column("#0", width=240, minwidth=120)
        self.tree.tag_configure("project", foreground=FAINT, font=face(9, "bold"))
        self.tree.tag_configure("running", foreground=ACCENT)
        self.tree.heading("#0", text="会话")
        self.tree.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        self.tree.bind("<<TreeviewSelect>>", self.select_room)
        self.no_matches = label(self.tree, "没有匹配的会话", PANEL)

        self.bridge_card = SoftCard(sidebar, bg=PANEL, fill=BG, outline=SHADE, radius=12, inset=10)
        self.bridge_card.pack(fill="x", padx=14, pady=(0, 10))
        line = tk.Frame(self.bridge_card.body, bg=BG)
        line.pack(fill="x")
        self.bridge_dot = Dot(line, FAINT, bg=BG)
        self.bridge_dot.pack(side="left", padx=(0, 7))
        self.bridge_title = tk.Label(line, text="DSH Desktop", bg=BG, fg=MUTED, font=face(9, "bold"))
        self.bridge_title.pack(side="left")
        self.bridge_label = tk.Label(self.bridge_card.body, text="检测中\u2026", bg=BG, fg=MUTED, font=face(9),
                                     justify="left", anchor="w")
        self.bridge_label.pack(fill="x", pady=(4, 0))
        self.bridge_label.bind("<Configure>", lambda event: keep_wrapped(self.bridge_label, event))

        bottom = tk.Frame(sidebar, bg=PANEL)
        bottom.pack(fill="x", padx=18, pady=(0, 16))
        self.archive_flag = tk.BooleanVar()
        ttk.Checkbutton(bottom, text="显示归档", style="Panel.TCheckbutton", variable=self.archive_flag,
                        command=self.refresh_list).pack(side="left")
        SoftButton(bottom, "连接设置", self.settings, kind="quiet", bg=PANEL, padx=10).pack(side="right")

        content = tk.Frame(self.root, bg=BG)
        content.pack(side="left", expand=True, fill="both")
        head = tk.Frame(content, bg=BG)
        head.pack(fill="x", padx=30, pady=(22, 0))
        headings = tk.Frame(head, bg=BG)
        self.title = title(headings, "")
        self.title.pack(fill="x")
        self.sub = label(content, fg=MUTED, size=9)
        self.sub.configure(justify="left")
        self.sub.pack(fill="x", padx=30, pady=(4, 0))
        self.sub.bind("<Configure>", lambda event: keep_wrapped(self.sub, event))
        tools = tk.Frame(head, bg=BG)
        tools.pack(side="right", anchor="n", padx=(12, 0))
        headings.pack(side="left", fill="x", expand=True)
        self.stop_btn = SoftButton(tools, "停止任务", self.stop, kind="danger", bg=BG, padx=12)
        self.stop_btn.pack(side="right")
        self.pause_btn = SoftButton(tools, "暂停派发", self.toggle_pause, kind="ghost", bg=BG, padx=9)
        self.archive_btn = SoftButton(tools, "归档", self.archive, kind="ghost", bg=BG, padx=12)
        self.archive_btn.pack(side="right", padx=6)
        self.delete_room_btn = SoftButton(tools, "删除会话", self.delete_room, kind="ghost", bg=BG, padx=10)
        self.delete_room_btn.pack(side="right", padx=4)
        self.members_btn = SoftButton(tools, "成员", self.members_dialog, kind="ghost", bg=BG, padx=12)
        self.members_btn.pack(side="right")
        self.board_btn = SoftButton(tools, "任务看板", self.task_board, kind="ghost", bg=BG, padx=12)
        self.board_btn.pack(side="right", padx=(4, 0))
        self.memory_btn = SoftButton(tools, "记忆", self.open_memory, kind="ghost", bg=BG, padx=10)
        self.memory_btn.pack(side="right", padx=(4, 0))
        self.operations_btn = SoftButton(tools, "任务操作", self.operations_menu, kind="ghost", bg=BG, padx=8)
        self.operations_btn.pack(side="right", padx=(4, 0))

        self.status = Flow(content, bg=BG)
        self.status.pack(fill="x", padx=30, pady=(12, 0))

        self.paper = SoftCard(content, bg=BG, fill=WHITE, outline=SHADE, radius=16, inset=8)
        self.paper.pack(fill="both", expand=True, padx=24, pady=(14, 0))
        scroll = tk.Frame(self.paper.body, bg=WHITE)
        scroll.pack(fill="both", expand=True)
        self.timeline = tk.Text(scroll, height=1, width=1, bg=WHITE, fg=INK2, selectbackground=SOFT,
                                selectforeground=INK, wrap="word", relief="flat", padx=28, pady=22,
                                cursor="xterm", state="disabled", font=FONT, insertbackground=ACCENT)
        self.timeline.pack(side="left", fill="both", expand=True)
        scroller = ttk.Scrollbar(scroll, orient="vertical", command=self.timeline.yview)
        scroller.pack(side="right", fill="y")
        self.timeline.configure(yscrollcommand=scroller.set)
        self.timeline.bind("<Configure>", self.fit_column)
        self.timeline.tag_configure("author", foreground=ACCENT, spacing1=18, spacing3=3, font=face(10, "bold"))
        self.timeline.tag_configure("own", foreground=INK, spacing1=18, spacing3=3, font=face(10, "bold"))
        self.timeline.tag_configure("stamp", foreground=FAINT, spacing1=18, spacing3=3, font=face(9))
        self.timeline.tag_configure("secondary", foreground=MUTED, spacing3=4, font=face(9))
        self.timeline.tag_configure("link", foreground=ACCENT, spacing3=8)
        self.timeline.tag_configure("empty", justify="center", foreground=FAINT, font=face(11), spacing1=80)
        self.timeline.tag_configure("empty_note", justify="center", foreground=FAINT, font=face(9), spacing1=10)
        self.timeline.tag_configure("body", foreground=INK2, spacing2=3, spacing3=10)
        self.timeline.tag_configure("question", background="#F2EBE1", foreground=INK, lmargin1=14, lmargin2=14,
                                    spacing1=10, spacing3=10)
        self.timeline.tag_configure("notice", foreground=FAINT, justify="center", font=face(9),
                                    spacing1=12, spacing3=8)
        self.timeline.tag_configure("handoff", foreground=ACCENT, spacing1=14, spacing3=8)
        self.timeline.tag_bind("link", "<Enter>", lambda _: self.timeline.configure(cursor="hand2"))
        self.timeline.tag_bind("link", "<Leave>", lambda _: self.timeline.configure(cursor="xterm"))

        self.composer_card = SoftCard(content, bg=BG, fill=WHITE, outline=SHADE, radius=16, inset=12)
        self.composer_card.pack(fill="x", padx=24, pady=(12, 20))
        composer = self.composer_card.body
        self.routing = routing = tk.Frame(composer, bg=WHITE)
        routing.pack(fill="x", pady=(0, 8))
        self.route_label = label(routing, "发给", WHITE)
        self.route_label.pack(side="left", padx=(0, 6))
        self.recipient = ttk.Combobox(routing, state="readonly", width=14)
        self.recipient.pack(side="left")
        self.recipient.bind("<<ComboboxSelected>>", lambda _: self.refresh_handoff())
        self.review_label = label(routing, "复核人", WHITE)
        self.review_label.pack(side="left", padx=(14, 6))
        self.handoff = ttk.Combobox(routing, state="readonly", width=13)
        self.handoff.pack(side="left")
        self.lead = tk.BooleanVar()
        self.inspector = ttk.Combobox(routing, state="readonly", width=16)
        self.collaborate = tk.BooleanVar()
        self.collab_btn = ttk.Checkbutton(routing, text="允许退回修订一次", variable=self.collaborate)
        self.handoff.bind("<<ComboboxSelected>>", lambda _: self.update_collaboration())
        self.quote_lbl = label(composer, bg=WHITE, fg=MUTED)
        self.quote_lbl.configure(cursor="hand2")
        self.quote_lbl.bind("<Button-1>", lambda _: self.set_quote(None))
        self.input = tk.Text(composer, height=3, wrap="word", font=FONT, bg=WHITE, fg=INK, relief="flat",
                             padx=6, pady=6, highlightthickness=0, insertbackground=ACCENT)
        self.input.pack(fill="x")
        self.input.bind("<Control-Return>", self.send)
        self.input.bind("<FocusIn>", lambda _: self.composer_card.set_ring(GLOW))
        self.input.bind("<FocusOut>", lambda _: self.composer_card.set_ring(None))
        submit = tk.Frame(composer, bg=WHITE)
        submit.pack(fill="x", pady=(8, 0))
        label(submit, "Ctrl + Enter 发送 \u00b7 支持 @成员", WHITE, FAINT, 9).pack(side="left")
        self.send_btn = SoftButton(submit, "发送", self.send, kind="primary", bg=WHITE, padx=18, pady=8)
        self.send_btn.pack(side="right")
        self.lead_btn = ttk.Checkbutton(submit, text="负责人模式", variable=self.lead, command=self.toggle_lead)
        self.lead_btn.pack(side="right", padx=10)

        self.welcome = tk.Frame(content, bg=BG)
        column = tk.Frame(self.welcome, bg=BG)
        column.place(relx=.5, rely=.5, anchor="center")
        Mark(column, size=104, bg=BG).pack(pady=(0, 20))
        tk.Label(column, text="今天想推进哪件事？", bg=BG, fg=INK, font=face(22, light=True)).pack()
        tk.Label(column, text="选择一位成员单聊，或在房间里分派任务。",
                 bg=BG, fg=MUTED, font=face(10)).pack(pady=(10, 0))
        self.welcome_path = tk.Label(column, bg=BG, fg=FAINT, font=face(9), wraplength=520, justify="center")
        self.welcome_path.pack(pady=(8, 28))
        cards = tk.Frame(column, bg=BG)
        cards.pack()
        self.quick_card(cards, "和 Codex 单聊", "读代码、改文件、跑测试，都在这个工作区里。",
                        lambda: self.new_room("direct", "codex"))
        self.quick_card(cards, "和 DeepSeek 单聊", "接入正在运行的 DSH Desktop，接着原有会话继续。",
                        lambda: self.new_room("direct", "deepseek"))
        self.quick_card(cards, "建一个房间", "多个 Agent 分工协作，可以指定复核人把关。",
                        lambda: self.new_room("room"))
        tk.Label(column, text="Ctrl + F 搜索会话\u3000\u00b7\u3000消息开头写 @成员 指定对象\u3000\u00b7\u3000复核人只读把关",
                 bg=BG, fg=FAINT, font=face(9)).pack(pady=(28, 0))

    def quick_card(self, parent, caption, detail, command):
        card = SoftCard(parent, bg=BG, fill=WHITE, outline=SHADE, radius=14, inset=14)
        card.pack(side="left", padx=7, fill="y")
        body = card.body
        tk.Label(body, text=caption, bg=WHITE, fg=INK, font=face(11, "bold")).pack(anchor="w")
        tk.Label(body, text=detail, bg=WHITE, fg=MUTED, font=face(9), wraplength=150,
                 justify="left").pack(anchor="w", pady=(6, 14))
        SoftButton(body, "开始", command, kind="soft", bg=WHITE, padx=12, pady=5, size=9).pack(anchor="w")
        for widget in (card, body, *body.winfo_children()[:2]):
            widget.bind("<Button-1>", lambda _event: command())
            widget.configure(cursor="hand2")

    def new_menu(self):
        menu = tk.Menu(self.root, tearoff=0, bg=WHITE, fg=INK, activebackground=SOFT, activeforeground=INK,
                       activeborderwidth=0, borderwidth=0, font=FONT)
        menu.add_command(label="新建单聊", command=lambda: self.new_room("direct"))
        menu.add_command(label="与 WorkBuddy 单聊", command=lambda: self.new_room("direct", "workbuddy"))
        menu.add_command(label="新建房间", command=lambda: self.new_room("room"))
        menu.tk_popup(self.new_btn.winfo_rootx(),
                      self.new_btn.winfo_rooty() + self.new_btn.winfo_height() + 4)

    def fit_column(self, event):
        """窗口很宽时把正文收进中间一栏，避免一行文字横跨整屏。"""
        pad = max(28, int((event.width - 780) / 2))
        if pad != int(self.timeline.cget("padx")):
            self.timeline.configure(padx=pad)

    def set_status(self, items):
        key = tuple(items)
        if key != getattr(self, "status_key", None):
            self.status_key = key
            self.status.set_items(items)

    def run_action(self, fn):
        try:
            return fn()
        except (OSError, ValueError) as exc:
            messagebox.showerror("操作失败", str(exc), parent=self.root)
            return None

    def add_project(self):
        path = filedialog.askdirectory(title="选择 Agent 的工作目录", parent=self.root, mustexist=True)
        if path:
            project = self.run_action(lambda: self.store.add_project(Path(path).name, path))
            self.refresh_list()
            if project in self.project_ids:
                self.project_choice.current(self.project_ids.index(project))
                self.remember_workspace()

    def remember_workspace(self, _=None):
        self.preferred = self.project_ids[self.project_choice.current()]
        self.store.setting("preferred_project", self.preferred)
        self.welcome_path.configure(text=self.project_cwds[self.preferred])

    def refresh_list(self):
        projects = self.store.projects()
        rooms = self.store.rooms(self.archive_flag.get())
        query = self.query.get().strip().casefold()
        if query:
            rooms = [r for r in rooms if query in (r["name"] + " " + r["project_name"]).casefold()]
        counts = {room["id"]: len(self.store.active_runs(room["id"])) for room in rooms}
        signature = (projects, rooms, counts, query, self.preferred)
        if getattr(self, "list_signature", None) == signature:
            if self.room_id and self.tree.exists(self.room_id) and self.tree.selection() != (self.room_id,):
                self.tree.selection_set(self.room_id)
            return
        self.list_signature = signature
        self.projects = projects
        self.project_ids = [p["id"] for p in projects]
        self.project_cwds = {p["id"]: p["cwd"] for p in projects}
        if self.preferred not in self.project_ids or not Path(self.project_cwds[self.preferred]).is_dir():
            self.preferred = self.home_project
        names = [p["name"] for p in projects]
        self.project_choice["values"] = [name if names.count(name) == 1 else p["cwd"] for name, p in zip(names, projects)]
        self.project_choice.current(self.project_ids.index(self.preferred))
        self.welcome_path.configure(text=self.project_cwds[self.preferred])
        collapsed = {key for key in self.tree.get_children() if not self.tree.item(key, "open")}
        self.tree.delete(*self.tree.get_children())
        if query and not rooms:
            self.no_matches.place(relx=.5, y=18, anchor="n")
        else:
            self.no_matches.place_forget()
        by_project = {}
        for room in rooms:
            project = room["project"]
            if project not in by_project:
                by_project[project] = self.tree.insert("", "end", iid="project-" + project,
                                                       text=room["project_name"], tags=("project",),
                                                       open=bool(query) or "project-" + project not in collapsed)
            count = counts[room["id"]]
            postfix = f"  ·  {count} 在运行" if count else ""
            self.tree.insert(by_project[project], "end", iid=room["id"], text=room["name"] + postfix,
                             tags=("running",) if count else ())
        if self.room_id and self.tree.exists(self.room_id):
            self.tree.selection_set(self.room_id)

    def select_room(self, _=None):
        selected = self.tree.selection()
        if selected and not selected[0].startswith("project-") and selected[0] != self.room_id:
            self.open_room(selected[0])

    def new_room(self, kind, preset=None):
        index = self.project_choice.current()
        if index < 0 or not Path(self.projects[index]["cwd"]).is_dir():
            index = self.project_ids.index(self.home_project)
        result = RoomDialog(self.root, kind, self.projects, index, preset=preset).result
        if result:
            name, members, path = result
            project = self.run_action(lambda: self.store.add_project(Path(path).name, path))
            if not project:
                return
            room = self.run_action(lambda: self.store.add_room(project, name, kind, members))
            if room:
                self.preferred = project
                self.store.setting("preferred_project", project)
                for member in self.store.members(room):
                    self.engine.watch_member(member["id"])
                self.archive_flag.set(False)
                self.query.set("")
                self.open_room(room)
                self.refresh_list()
                self.tree.see(room)
                self.input.focus_set()

    def open_room(self, room):
        if self.room_id and self.input.cget("state") == "normal":
            self.drafts[self.room_id] = self.input.get("1.0", "end-1c")
        self.room_id = room
        self.message_limit = 80
        self.quote = None
        self.store.setting("active_room", room)
        self.input.configure(state="normal")
        self.input.delete("1.0", "end")
        self.input.insert("1.0", self.drafts.get(room, ""))
        self.refresh_room(reset_members=True, scroll_bottom=True)

    def toggle_lead(self):
        self.route_label.configure(text="负责人" if self.lead.get() else "发给")
        self.review_label.configure(text="验收人" if self.lead.get() else "复核人")
        labels = [m["label"] for m in self.room_members]
        if self.lead.get():
            self.recipient.configure(values=labels)
            if self.recipient.get() not in labels:
                self.recipient.set(labels[0])
            self.handoff.pack_forget()
            self.collab_btn.pack_forget()
            self.collaborate.set(False)
            self.inspector.configure(values=["由负责人决定", "负责人自验", *labels])
            self.inspector.current(0)
            self.inspector.pack(side="left")
        else:
            self.inspector.pack_forget()
            self.recipient.configure(values=(["所有成员"] if len(labels) > 1 else []) + labels)
            self.handoff.pack(side="left")
            self.refresh_handoff()

    def update_collaboration(self):
        self.collaborate.set(False)
        if self.handoff.get() == "无":
            self.collab_btn.pack_forget()
        else:
            self.collab_btn.pack(side="left", padx=8)

    def refresh_handoff(self, preserve=False):
        if self.lead.get():
            return
        prior = self.handoff.get() if preserve else ""
        targets = [m["label"] for m in self.room_members if m["label"] != self.recipient.get()]
        self.handoff["values"] = ["无", *targets] if self.recipient.get() != "所有成员" else ["无"]
        self.handoff.set(prior if prior in self.handoff["values"] else "无")
        self.update_collaboration()

    def refresh_room(self, *, reset_members=False, scroll_bottom=False, preserve_routing=False):
        room = self.store.room(self.room_id)
        if room:
            self.welcome.place_forget()
        else:
            self.welcome.place(x=0, y=0, relwidth=1, relheight=1)
            self.welcome.lift()
        active = self.store.active_runs(room["id"]) if room else []
        self.title.configure(text=room["name"] if room else "选择一个会话")
        self.sub.configure(text=f"{room['project_name']}   ·   {room['cwd']}" if room else "")
        self.archive_btn.configure(text="恢复" if room and room["archived"] else "归档", state="normal" if room else "disabled")
        self.delete_room_btn.configure(state="normal" if room else "disabled")
        self.members_btn.configure(state="normal" if room and not room["archived"] else "disabled")
        self.board_btn.configure(state="normal" if room else "disabled")
        self.memory_btn.configure(state="normal" if room else "disabled")
        self.operations_btn.configure(state="normal" if room and not room["archived"] else "disabled")
        self.stop_btn.configure(state="normal" if active else "disabled")
        if active:
            self.pause_btn.configure(text="继续派发" if self.room_id in self.engine.paused_rooms else "暂停派发")
            self.pause_btn.pack(side="right", padx=4)
        else:
            self.engine.paused_rooms.discard(self.room_id)
            self.pause_btn.pack_forget()
        can_send = bool(room and not room["archived"] and not self.closing)
        self.send_btn.configure(state="normal" if can_send else "disabled")
        self.input.configure(state="normal" if can_send else "disabled")
        self.room_members = self.store.members(room["id"]) if room else []
        waiting = sum(1 for row in active if (self.store.run(row["id"]) or {}).get("detail", {}).get("approvals"))
        items = [(m["label"], "plain") for m in self.room_members]
        items += [(f"{row['label']} {LABELS[row['state']]}",
                   "warm" if row["state"] == "running" else "plain") for row in active]
        if waiting:
            items.append((f"{waiting} 个审批待处理", "warm"))
        if room and room["archived"]:
            items.append(("已归档", "faint"))
        self.set_status(items)
        if reset_members:
            if self.lead.get():
                self.lead.set(False)
                self.toggle_lead()
            self.lead_btn.configure(state="normal" if can_send and len(self.room_members) > 1 else "disabled")
            if len(self.room_members) > 1:
                self.routing.pack(fill="x", pady=(0, 8), before=self.input)
            else:
                self.routing.pack_forget()
            options = [m["label"] for m in self.room_members]
            if len(options) > 1:
                options.insert(0, "所有成员")
            prior = self.recipient.get() if preserve_routing else ""
            self.recipient.configure(values=options)
            self.recipient.set(prior if prior in options else next(iter(options), ""))
            self.refresh_handoff(preserve=prior in options)
        self.show_quote()
        self.render_timeline(scroll_bottom)

    def show_quote(self):
        self.quote_lbl.configure(text=self.quote_text())
        if self.quote:
            self.quote_lbl.pack(fill="x", before=self.input)
        else:
            self.quote_lbl.pack_forget()

    def quote_text(self):
        if not self.quote:
            return ""
        post = self.store.message(self.quote)
        return f"引用 {post['author']} · {post['body'].strip().splitlines()[0][:60]}  ×" if post and post["body"].strip() else ""

    def set_quote(self, quote):
        self.quote = quote
        self.show_quote()
        if self.input.cget("state") == "normal":
            self.input.focus_set()

    def render_timeline(self, scroll_bottom):
        widget = self.timeline
        old_view = widget.yview()
        pinned = scroll_bottom or old_view[1] > .976
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        messages = self.store.messages(self.room_id, limit=self.message_limit + 1) if self.room_id else []
        if len(messages) > self.message_limit:
            self.timeline_link("载入更早的记录", self.load_more, "older")
            messages = messages[1:]
        if not messages and self.room_id:
            hint = "输入任务，或用 @ 指定成员" if len(self.room_members) > 1 else "输入第一条消息，按 Ctrl + Enter 发送"
            widget.insert("end", hint + "\n", "empty")
            widget.insert("end", "对话保存在这个工作区里，随时可以回来接着做。\n", "empty_note")
        for msg in messages:
            metadata = json.loads(msg["meta"] or "{}")
            run = self.store.run(metadata["run"]) if msg["kind"] == "reply" else None
            stamp = time_label(msg["created"])
            if msg["kind"] in ("notice", "handoff", "revision", "acceptance"):
                tag = "notice" if msg["kind"] == "notice" else "handoff"
                widget.insert("end", f"{stamp}    {msg['body']}\n", tag)
                continue
            whom = " → " + "、".join(metadata["to"]) if metadata.get("to") else ""
            if msg["kind"] == "plan":
                whom = " → 负责人 " + "、".join(metadata["to"])
            # 任务编号与求助状态直接进主时间线，便于对照任务看板
            whom += collaboration_mark(self.store, msg, metadata)
            leader = msg["kind"] in ("user", "plan", "replan", "report")
            widget.insert("end", f"{msg['author']}{whom}", "own" if leader else "author")
            widget.insert("end", f"    {stamp}\n", "stamp")
            if msg["kind"] in ("replan", "report"):
                caption = "负责人重新规划" if msg["kind"] == "replan" else "最终汇报"
                widget.insert("end", f"    {caption}\n", "secondary")
            if msg["quote"] and msg["kind"] in ("user", "plan", "replan", "report"):
                quoted = self.store.message(msg["quote"])
                widget.insert("end", f"引用 {quoted['author']} · {quoted['body'][:58].replace(chr(10), ' ')}\n", "secondary")
            text = msg["body"] or ("正在等待正文…" if run and run["state"] == "running" else "")
            if run and run["state"] == "completed" and self.store.message(run["message"])["kind"] == "plan":
                tasks = self.store.rows("""SELECT m.kind,m.body,r.state,p.label FROM messages m
                    JOIN runs r ON r.message=m.id JOIN members p ON p.id=r.member
                    WHERE m.room=? AND m.quote=? AND m.kind IN ('assignment','acceptance') ORDER BY m.id""",
                    (self.room_id, run["message"]))
                summary = []
                for task in tasks:
                    name = "验收" if task["kind"] == "acceptance" else task["body"].splitlines()[0][:54]
                    summary.append(f"  {LABELS[task['state']]}  ·  {task['label']}  ·  {name}")
                text = "\n".join(summary) or "分工计划已提交"
            if text:
                widget.insert("end", text + "\n", "question" if msg["kind"] in ("user", "plan") else "body")
            if run and run["error"]:
                widget.insert("end", run["error"] + "\n", "secondary")
            if run:
                has_approval = bool(run["detail"].get("approvals"))
                line = "执行详情" if not has_approval else "需要你审批 · 打开执行详情"
                self.timeline_link(f"{LABELS[run['state']]}  ·  {line}", lambda rid=run["id"]: self.details(rid), "d" + run["id"])
            if msg["body"] and msg["kind"] in ("user", "reply", "history"):
                self.timeline_link("引用", lambda mid=msg["id"]: self.set_quote(mid), f"q{msg['id']}")
        widget.configure(state="disabled")
        if pinned:
            widget.see("end")
        else:
            widget.yview_moveto(old_view[0])

    def load_more(self):
        self.message_limit += 80
        self.render_timeline(False)

    def timeline_link(self, text, command, tag):
        self.timeline.insert("end", text + "\n", ("link", tag))
        self.timeline.tag_bind(tag, "<Button-1>", lambda _event: command())

    def send(self, _=None):
        if self.closing or self.input.cget("state") != "normal":
            return "break"
        value = self.input.get("1.0", "end-1c")
        if not value.strip():
            return "break"
        value, recipients = resolve_recipients(value, self.recipient.get(), self.room_members)
        handoff = next((m["id"] for m in self.room_members if m["label"] == self.handoff.get()), None)
        lead = self.lead.get()
        reviewer = None
        if lead:
            if len(recipients) != 1:
                messagebox.showerror("负责人模式", "请指定一位负责人。", parent=self.root)
                return "break"
            handoff = None
            if self.inspector.current() == 1:
                reviewer = self.store.member(recipients[0])["label"]
            elif self.inspector.current() >= 2:
                reviewer = self.inspector.get()
        result = self.run_action(lambda: self.store.post(
            self.room_id, value, recipients, handoff, self.quote, self.collaborate.get(), lead, reviewer))
        if result:
            self.collaborate.set(False)
            if lead:
                self.lead.set(False)
                self.toggle_lead()
            self.input.delete("1.0", "end")
            self.set_quote(None)
            self.refresh_room(scroll_bottom=True)
        return "break"

    def toggle_pause(self):
        paused = self.engine.paused_rooms
        if self.room_id in paused:
            paused.remove(self.room_id)
        else:
            paused.add(self.room_id)
        self.refresh_room()

    def stop(self):
        if self.room_id:
            self.engine.stop(self.room_id)
            self.refresh_room()

    def archive(self):
        room = self.store.room(self.room_id)
        if not room:
            return
        try:
            self.store.archive(room["id"], not room["archived"])
        except ValueError as exc:
            messagebox.showerror("无法归档", str(exc), parent=self.root)
            return
        self.archive_flag.set(not room["archived"])
        if not room["archived"]:
            for member in self.store.members(room["id"]):
                self.engine.stop_watcher(member["id"])
        else:
            for member in self.store.members(room["id"]):
                self.engine.watch_member(member["id"])
        self.refresh_list()
        self.refresh_room(reset_members=True)

    def delete_room(self):
        room = self.store.room(self.room_id)
        if not room or not messagebox.askyesno(
                "删除会话", f"永久删除「{room['name']}」的 Agent Desk 记录？项目文件和原生会话保留。",
                parent=self.root):
            return
        if str(Path(room["cwd"]).resolve()) in self.engine.workspace_ops:
            messagebox.showerror("无法删除", "请等待工作树操作完成。", parent=self.root)
            return
        try:
            self.engine.delete_room(room["id"])
        except ValueError as exc:
            messagebox.showerror("无法删除会话", str(exc), parent=self.root)
            return
        self.room_id = None
        self.refresh_list()
        self.refresh_room(reset_members=True)

    def operations_menu(self):
        menu = tk.Menu(self.root, tearoff=0, font=FONT)
        menu.add_command(label="恢复计划", command=lambda: operations.show_recovery(self))
        menu.add_command(label="项目验收规则", command=lambda: operations.show_checks(self))
        menu.add_command(label="开启成员讨论", command=lambda: operations.start_discussion(self))
        menu.add_command(label="房间用量", command=lambda: operations.show_usage(self))
        menu.add_command(label="任务预算", command=lambda: operations.show_budget(self))
        menu.add_command(label="WorkBuddy 本地助理", command=lambda: operations.workbuddy_connection(self))
        menu.add_separator()
        menu.add_command(label="新建工作树房间", command=lambda: operations.create_worktree(self))
        room = self.store.room(self.room_id)
        if room and self.store.project_worktree(room["project"]):
            menu.add_command(label="提交当前工作树", command=lambda: operations.snapshot_worktree(self))
            menu.add_command(label="验证并合并", command=lambda: operations.merge_worktree(self))
        menu.tk_popup(self.operations_btn.winfo_rootx(),
                      self.operations_btn.winfo_rooty() + self.operations_btn.winfo_height())

    def open_memory(self):
        room = self.store.room(self.room_id)
        if room:
            MemoryPanel(self.root, self.store, room)

    def task_board(self):
        """打开当前房间的负责人任务看板（独立窗口，可实时刷新）。"""
        if self.room_id:
            TaskBoard(self, self.room_id)

    def members_dialog(self):
        room = self.store.room(self.room_id)
        dlg = tk.Toplevel(self.root)
        dlg.title(f"{room['name']} · 成员")
        dlg.transient(self.root)
        dlg.configure(bg=WHITE)
        dlg.geometry("740x380")
        tk.Label(dlg, text="成员与权限", bg=WHITE, fg=INK, font=face(13, "bold")).pack(anchor="w", padx=22, pady=(20, 4))
        tk.Label(dlg, text="双击成员可以修改权限。Desktop 成员真正生效的是 DSH 原生预设。",
                 bg=WHITE, fg=MUTED, font=face(9)).pack(anchor="w", padx=22, pady=(0, 12))
        rows = tk.Listbox(dlg, font=FONT, relief="flat", bg=FIELD, fg=INK2, borderwidth=0,
                          highlightthickness=0, exportselection=False, selectbackground=SOFT,
                          selectforeground=INK, activestyle="none")
        rows.pack(fill="both", expand=True, padx=22)
        visible = []

        def render():
            selected = rows.curselection()
            visible[:] = self.store.members(room["id"])
            rows.delete(0, "end")
            for m in visible:
                connection = m["connection_mode"] or "headless"
                if connection == "desktop":
                    bound = m["native_title"] or (m["native_id"][:16] + "…" if m["native_id"] else NEW_SESSION)
                    detail = f'{CONNECTIONS["DSH Desktop"]} · {bound} · {m["native_preset"] or FOLLOW_NATIVE}'
                    model = m["model"] or "跟随原生设置"
                else:
                    detail = describe(m["mode"], m["approval"])
                    if m["provider"] == "deepseek":
                        detail = "Headless · " + detail
                    model = m["model"] or "默认模型"
                rows.insert("end", f'{m["label"]} · {PROVIDERS[m["provider"]]} · {detail} · {model}')
            if visible:
                rows.selection_set(min(selected[0] if selected else 0, len(visible) - 1))
            if self.room_id == room["id"]:
                self.refresh_room(reset_members=True, preserve_routing=True)

        def edit_permissions(_=None):
            selected = rows.curselection()
            if not selected:
                return
            member = visible[selected[0]]
            value = MemberDialog(dlg, member=member, cwd=room["cwd"]).result
            if value:
                try:
                    self.store.change_permissions(room["id"], member["id"], value["mode"], value["approval"],
                                                  value.get("native_preset"), value.get("model"), binding=value)
                except ValueError as exc:
                    messagebox.showerror("修改权限", str(exc), parent=dlg)
                self.engine.watch_member(member["id"], restart=True)
                render()

        rows.bind("<Double-Button-1>", edit_permissions)

        def add():
            value = MemberDialog(dlg, (m["label"].casefold() for m in visible), cwd=room["cwd"]).result
            if value:
                created = self.run_action(lambda: self.store.add_member(room["id"], value))
                if created:
                    self.engine.watch_member(created)
                    render()

        def change(reset=False):
            selection = rows.curselection()
            if not selection:
                return
            member = visible[selection[0]]
            try:
                if reset:
                    if not messagebox.askyesno("重连成员", "为该成员开启新的原生会话？房间记录会保留。", parent=dlg):
                        return
                    self.store.reset_member_session(member["id"])
                else:
                    self.store.remove_member(room["id"], member["id"])
            except ValueError as exc:
                messagebox.showerror("成员设置", str(exc), parent=dlg)
            if reset:
                self.engine.watch_member(member["id"], restart=True)
            else:
                self.engine.stop_watcher(member["id"])
            render()

        def stop_selected():
            selection = rows.curselection()
            if selection:
                self.engine.stop(room["id"], visible[selection[0]]["id"])
                render()

        actions = ttk.Frame(dlg)
        actions.pack(fill="x", padx=22, pady=(14, 20))
        SoftButton(actions, "停止该成员", stop_selected, kind="danger", bg=WHITE, padx=12).pack(side="right")
        SoftButton(actions, "修改权限", edit_permissions, kind="primary", bg=WHITE, padx=14).pack(side="left", padx=(0, 8))
        if room["kind"] == "room":
            SoftButton(actions, "添加成员", add, kind="ghost", bg=WHITE, padx=12).pack(side="left")
            SoftButton(actions, "移出房间", change, kind="quiet", bg=WHITE, padx=12).pack(side="left", padx=8)
        SoftButton(actions, "重连成员", lambda: change(True), kind="ghost", bg=WHITE, padx=12).pack(side="right", padx=8)
        render()

    def settings(self):
        dlg = tk.Toplevel(self.root)
        dlg.title("连接设置")
        dlg.transient(self.root)
        dlg.resizable(False, False)
        dlg.configure(bg=WHITE)
        values = self.store.settings()
        proxy = tk.StringVar(value=values.get("codex_proxy", ""))
        sandbox = tk.StringVar(value=values.get("codex_windows_sandbox", "unelevated"))
        ttk.Label(dlg, text="Codex 代理（可留空）").grid(row=0, column=0, padx=(22, 14), pady=(22, 10), sticky="w")
        ttk.Entry(dlg, textvariable=proxy, width=36).grid(row=0, column=1, padx=(0, 22), pady=(22, 10))
        ttk.Label(dlg, text="Codex Windows 沙箱").grid(row=1, column=0, padx=(22, 14), pady=10, sticky="w")
        ttk.Combobox(dlg, values=("", "elevated", "unelevated"), textvariable=sandbox,
                     state="readonly", width=33).grid(row=1, column=1, padx=(0, 22), pady=10)
        route = tk.StringVar(value=values.get("dsh_route", "deepseek-account"))
        ttk.Label(dlg, text="DeepSeek 登录方式").grid(row=2, column=0, padx=(22, 14), pady=10, sticky="w")
        ttk.Combobox(dlg, values=("deepseek-account", "deepseek-official"), textvariable=route,
                     state="readonly", width=33).grid(row=2, column=1, padx=(0, 22), pady=10)

        def save():
            self.store.setting("codex_proxy", proxy.get().strip())
            self.store.setting("codex_windows_sandbox", sandbox.get())
            self.store.setting("dsh_route", route.get())
            dlg.destroy()

        def import_legacy():
            if not self.project_ids:
                messagebox.showinfo("导入旧房间", "请先添加一个项目并选中它。", parent=dlg)
                return
            project = self.project_ids[self.project_choice.current()]
            filename = filedialog.askopenfilename(title="选择旧房间的 state.json", initialfile="state.json",
                initialdir=Path.home() / ".dsh/codex-bridge", filetypes=[("JSON", "*.json")], parent=dlg)
            if filename:
                room = self.run_action(lambda: self.store.import_legacy(project, filename))
                if room:
                    self.archive_flag.set(bool(self.store.room(room)["archived"]))
                    self.open_room(room)
                    self.refresh_list()
                    dlg.destroy()

        SoftButton(dlg, "登录 WorkBuddy", lambda: self.run_action(login_workbuddy), kind="soft", bg=WHITE).grid(
            row=4, column=0, sticky="w", padx=22, pady=(0, 18))
        ttk.Label(dlg, text="WorkBuddy Code CLI · 独立会话").grid(row=4, column=1, sticky="w", pady=(0, 18))
        SoftButton(dlg, "导入旧房间", import_legacy, kind="quiet", bg=WHITE, padx=12).grid(
            row=3, column=0, sticky="w", padx=22, pady=(12, 22))
        SoftButton(dlg, "保存", save, kind="primary", bg=WHITE, padx=18).grid(
            row=3, column=1, sticky="e", padx=(0, 22), pady=(12, 22))

    def details(self, run_id):
        dlg = tk.Toplevel(self.root)
        dlg.title("执行详情")
        dlg.transient(self.root)
        dlg.configure(bg=WHITE)
        dlg.geometry("800x590")
        head = ttk.Frame(dlg)
        head.pack(fill="x", padx=20, pady=(18, 12))
        tk.Label(head, text="命令输出与文件变化", bg=WHITE, fg=INK, font=face(12, "bold")).pack(side="left")
        SoftButton(head, "刷新", lambda: show(), kind="quiet", bg=WHITE, padx=12).pack(side="right")
        reviewer = ttk.Combobox(head, state="readonly", width=14)
        reviewer.pack(side="right", padx=8)

        def handoff():
            run = self.store.run(run_id)
            member = next((m for m in self.store.members(run["room"]) if m["label"] == reviewer.get()), None)
            if member and self.run_action(lambda: (self.store.handoff(run_id, member["id"]), True)[1]):
                if self.room_id == run["room"]:
                    self.refresh_room(scroll_bottom=True)
                dlg.destroy()

        handoff_btn = SoftButton(head, "交给复核", handoff, kind="soft", bg=WHITE, padx=12, state="disabled")
        handoff_btn.pack(side="right")
        approvals = ttk.Frame(dlg)
        approvals.pack(fill="x", padx=20)
        content = tk.Text(dlg, wrap="word", bg=FIELD, fg=INK2, font=("Consolas", 10), padx=14, pady=12,
                          relief="flat", highlightthickness=0, selectbackground=SOFT, state="disabled")
        content.pack(fill="both", expand=True, padx=20, pady=(10, 20))
        last_version = None

        def decide(request, allow):
            if self.run_action(lambda: (self.engine.approval(run_id, request, allow), True)[1]):
                for child in approvals.winfo_children():
                    child.destroy()

        def show():
            nonlocal last_version
            run = self.store.run(run_id)
            if not run:
                return
            detail = run["detail"]
            version = (run["state"], run["error"], detail)
            if version == last_version:
                return
            last_version = version
            options = [m["label"] for m in self.store.members(run["room"]) if m["id"] != run["member"]]
            reviewer["values"] = options
            if reviewer.get() not in options:
                reviewer.set(options[0] if options else "")
            handoff_btn.configure(state="normal" if options and run["state"] == "completed" and not self.store.room(run["room"])["archived"] else "disabled")
            for child in approvals.winfo_children():
                child.destroy()
            for key, approval in detail.get("approvals", {}).items():
                params = approval["params"]
                decidable = params.get("decidable", True)
                row = ttk.Frame(approvals)
                row.pack(fill="x", pady=(0, 8))
                context = json.dumps({k: v for k, v in params.items()
                                      if k in ("toolName", "callId", "command", "cwd", "reason", "grantRoot",
                                               "permissions", "networkApprovalContext")},
                                     ensure_ascii=False)
                heading = "需要确认" if decidable else "请在 DSH 桌面完成这条审批"
                ttk.Label(row, text=f"{heading}\n{context}", wraplength=520).pack(side="left", fill="x", expand=True)
                if decidable:
                    SoftButton(row, "拒绝", lambda k=key: decide(k, False), kind="ghost",
                               bg=WHITE, padx=12).pack(side="right", padx=(8, 0))
                    SoftButton(row, "允许一次", lambda k=key: decide(k, True), kind="primary",
                               bg=WHITE, padx=14).pack(side="right")
            lines = [LABELS[run["state"]], run["error"] or "", detail.get("provider_error", "")]
            if "mode" in detail:
                lines.insert(1, "本轮权限  " + describe(detail["mode"], detail["approval"]))
            if detail.get("connection") == "desktop":
                preset = detail.get("preset") or "跟随原生会话"
                model = detail.get("model") if isinstance(detail.get("model"), dict) else {}
                model_text = (f"{model.get('provider')}/{model.get('model')}"
                              if model.get("model") else "跟随原生设置")
                lines.insert(1, f"运行方式  DSH Desktop · {preset} · 模型 {model_text}")
            for cmd in detail.get("commands", {}).values():
                lines.extend([f"$ {cmd.get('name', '')}", f"{cmd.get('status', '')} · 退出码 {cmd.get('exit', '—')}",
                              cmd.get("output", ""), ""])
            if detail.get("diff"):
                lines.extend(["文件差异", detail["diff"]])
            elif detail.get("files"):
                lines.append("文件差异")
                for change in detail["files"]:
                    lines.extend([f"""{change.get("path") or ""} · {change.get("status") or "状态未知"}""", change.get("diff", ""), ""])
            y = content.yview()[0]
            content.configure(state="normal")
            content.delete("1.0", "end")
            content.insert("1.0", "\n".join(lines).strip())
            content.configure(state="disabled")
            content.yview_moveto(y)

        def poll():
            if dlg.winfo_exists():
                show()
                dlg.after(750, poll)

        poll()

    def watch_bridge(self):
        while not self.closing:
            try:
                ok, text, _ = bridge.probe()
            except Exception as exc:  # a status probe must never kill the UI
                ok, text = False, str(exc)
            self.bridge_status = {"ok": ok,
                                  "title": "DSH Desktop 已连接" if ok else "DSH Desktop 未连接",
                                  "detail": text}
            time.sleep(6)

    def poll(self):
        self.tick_timer = None
        self.tick()

    def cancel_poll(self, event):
        if event.widget is self.root and self.tick_timer is not None:
            self.root.after_cancel(self.tick_timer)
            self.tick_timer = None

    def tick(self):
        status = self.bridge_status
        if status != self.shown_bridge:
            self.shown_bridge = dict(status)
            try:
                self.bridge_title.configure(text=status["title"],
                                            fg=INK2 if status["ok"] else MUTED)
                self.bridge_label.configure(text=status["detail"])
                self.bridge_dot.set_color(OK if status["ok"] else FAINT)
            except tk.TclError:
                return
        changed = self.engine.tick()
        if changed:
            self.refresh_list()
            if self.room_id in changed:
                self.refresh_room()
        if not self.closing and self.tick_timer is None:
            self.tick_timer = self.root.after(140, self.poll)

    def close(self):
        if self.engine.workspace_ops:
            messagebox.showinfo("Agent Desk", "工作树操作正在进行，完成后可关闭。", parent=self.root)
            return
        active = [r for r in self.store.rooms() if self.store.active_runs(r["id"])]
        if active and not messagebox.askyesno("关闭 Agent Desk", "有任务正在执行。停止任务并关闭应用？", parent=self.root):
            return
        self.closing = True
        self.engine.stop_watchers()
        for room in active:
            self.store.checkpoint(room["id"])
            self.engine.stop(room["id"])
        until = time.monotonic() + 20

        def finish():
            self.engine.tick()
            if self.engine.tasks and time.monotonic() < until:
                self.root.after(150, finish)
                return
            self.store.interrupt_unfinished()
            if self.on_close:
                self.on_close()
            self.root.destroy()

        finish()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir")
    args = parser.parse_args()
    data = Path(args.data_dir) if args.data_dir else Path(os.environ.get("LOCALAPPDATA", Path.home())) / "AgentDesk"
    data.mkdir(parents=True, exist_ok=True)
    locker = (data / "application.lock").open("a+b")
    if os.name == "nt":
        import msvcrt
        locker.seek(0)
        try:
            msvcrt.locking(locker.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            locker.close()
            root = tk.Tk()
            root.withdraw()
            messagebox.showinfo("Agent Desk", "应用已经在运行。请切换到已有窗口。", parent=root)
            root.destroy()
            return
    store = Store(data / "rooms.sqlite")
    store.interrupt_unfinished()
    root = tk.Tk()
    workspace = data / "Workspace" if args.data_dir else Path.home() / "Documents" / "AgentDesk Workspace"
    Desk(root, store, workspace=workspace)
    try:
        root.mainloop()
    finally:
        store.close()
        locker.close()


if __name__ == "__main__":
    main()
