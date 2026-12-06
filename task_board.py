"""负责人模式实时任务看板：独立窗口，不占用主界面编辑区。

数据全部来自现有 SQLite（store.rows / store.message）。查询用 JOIN 限定在
最近 10 个 plan 及其直属消息范围内，不轮询全房间历史。
plan 为根，assignment / acceptance / consultation / continuation / replan /
report 通过 quote 指回 plan；meta 中 task_no 为子任务编号，consultation_no
为本次求助序号（从 1 起，旧数据缺序号时按第 1 次兼容）。
只有本轮最新计划的分派行可以改派、重试或取消；旧计划只读。

按任务聚合 consultation/continuation 形成问答轮次：显示轮次、发问/接收人、
状态、当前等待谁，单击看完整问题与答复，双击仍走原执行详情。改派前的问答
保留为历史，不参与当前尝试的进度或等待判断。
"""

import json
from datetime import datetime
import tkinter as tk
from tkinter import messagebox, ttk

import managed

FONT = ("Microsoft YaHei UI", 10)
BG = "#F6F2EC"
WHITE = "#FFFDFA"
FIELD = "#F1ECE4"
INK = "#2B2622"
INK2 = "#514840"
MUTED = "#8A8075"
FAINT = "#B5AA9C"
SHADE = "#E9E1D5"
OK = "#5F7F63"
WARM = "#B0603A"

LABELS = {"pending": "等待前置任务", "consulting": "求助中", "continuing": "续做中",
          "skipped": "已跳过", "queued": "排队中", "running": "执行中", "completed": "已完成",
          "failed": "失败", "interrupted": "已中断", "blocked": "等待改派", "cancelled": "已取消"}
FOLLOW_KINDS = ("consultation", "continuation")
OVERVIEW_FIELDS = (("goal", "目标"), ("leader", "负责人"), ("reviewer", "验收人"),
                   ("criteria", "验收标准"), ("verdict", "最终验收结果"),
                   ("replan", "重新规划"), ("report", "最终汇报"))
EXPANDABLE = ("goal", "criteria", "replan", "report")


def stamp(text):
    try:
        return datetime.fromisoformat(text).astimezone().strftime("%m-%d %H:%M")
    except (ValueError, TypeError):
        return text or ""


def first_line(text, limit=100):
    lines = (text or "").strip().splitlines()
    return (lines[0] if lines else "")[:limit]


def attempts_text(value):
    """把 task.attempts 渲染成分派记录；兼容整数计数与列表两种形态。"""
    if not value:
        return ""
    if isinstance(value, int):
        return f"分派记录：共 {value} 次分派"
    if isinstance(value, (list, tuple)):
        lines = []
        for index, record in enumerate(value, 1):
            if isinstance(record, dict):
                who = record.get("label") or record.get("member") or "?"
                when = stamp(record.get("at")) if record.get("at") else ""
                why = record.get("reason") or record.get("error") or ""
                parts = [str(who)]
                if when:
                    parts.append(when)
                if why:
                    parts.append(str(why))
                lines.append(f"  {index}. " + " · ".join(parts))
            else:
                lines.append(f"  {index}. {record}")
        return "分派记录：\n" + "\n".join(lines)
    return ""


def attempt_count(value):
    if isinstance(value, int):
        return value
    if isinstance(value, (list, tuple)):
        return len(value)
    return 0


def parse_meta(text):
    """读取消息 meta；兼容代码块包裹与坏 JSON，交给调用方用默认值兜底。"""
    if not text:
        return {}
    raw = text.strip()
    if raw.startswith(("~~~", "```")):
        raw = "\n".join(raw.splitlines()[1:-1])
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


def consultation_round(meta):
    """求助序号：只认从 1 起的整数，旧数据缺字段时作为第 1 次。"""
    value = meta.get("consultation_no")
    return value if type(value) is int and value >= 1 else 1


def collaboration_mark(store, msg, meta):
    """主时间线上的「任务编号 + 求助状态」短标记，不改后端消息正文。"""
    kind = msg["kind"]
    if kind not in ("assignment", "consultation", "continuation"):
        return ""
    no = meta.get("task_no")
    if type(no) is not int or no < 1:
        return ""
    mark = f" · 第{no}项"
    if kind == "assignment":
        return mark
    if kind == "consultation":
        mark += f" · 第{consultation_round(meta)}轮求助"
        run = store.one("SELECT state FROM runs WHERE message=? ORDER BY rowid DESC LIMIT 1",
                        msg["id"])
        state = run["state"] if run else None
        target = store.member(meta.get("target")) if meta.get("target") else None
        who = target["label"] if target else "对方"
        if state in ("queued", "running"):
            return mark + f" · 等待{who}回答"
        if state in ("failed", "interrupted"):
            return mark + " · 求助未完成"
        return mark + (" · 已答复" if state == "completed" else " · 等待安排")
    round_no = consultation_round(meta)
    consult_id = meta.get("consultation_message")
    if type(consult_id) is int:
        consult = store.message(consult_id)
        if consult:
            round_no = consultation_round(parse_meta(consult["meta"]))
    mark += f" · 第{round_no}轮续做"
    run = store.one("SELECT state FROM runs WHERE message=? ORDER BY rowid DESC LIMIT 1",
                    msg["id"])
    state = run["state"] if run else None
    if state in ("queued", "running"):
        return mark + " · 续做中"
    if state in ("failed", "interrupted"):
        return mark + " · 续做未完成"
    return mark + " · 已续做"


class TaskBoard:
    """房间任务看板。self.desk 提供 store、engine 与 details() 执行详情弹窗。"""

    def __init__(self, desk, room):
        self.desk = desk
        self.store = desk.store
        self.room = room
        room_info = self.store.room(room) or {}
        self._timer = None
        self._signature = None
        self.selected_id = None
        self.is_current_plan = False
        self.task_runs = {}
        self.follow_runs = {}
        self.task_bodies = {}
        self.task_items = {}
        self.follow_rounds = []
        self.follow_filter = None
        self.room_members = []

        self.win = tk.Toplevel(desk.root)
        self.win.title(f"{room_info.get('name', '房间')} · 任务看板")
        self.win.configure(bg=BG)
        self.win.minsize(760, 620)
        self.win.transient(desk.root)
        # 放在主窗口右侧，避免遮住输入编辑区
        try:
            x = min(desk.root.winfo_rootx() + desk.root.winfo_width() + 12,
                    desk.root.winfo_screenwidth() - 1000)
            height = max(620, min(760, self.win.winfo_screenheight() - 94))
            y = min(desk.root.winfo_rooty() + 30, self.win.winfo_screenheight() - height - 56)
            self.win.geometry(f"900x{height}+{max(0, x)}+{max(0, y)}")
        except tk.TclError:
            self.win.geometry("900x620")
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.build()
        self.refresh(force=True)
        self._poll()

    # ---- UI ---------------------------------------------------------------

    def build(self):
        self.win.columnconfigure(0, weight=1)
        self.win.rowconfigure(4, weight=3, minsize=72)
        self.win.rowconfigure(6, weight=2, minsize=63)
        head = tk.Frame(self.win, bg=BG)
        head.grid(row=0, column=0, sticky="ew", padx=18, pady=(12, 6))
        tk.Label(head, text="负责人任务看板", bg=BG, fg=INK,
                 font=(FONT[0], 15, "bold")).pack(side="left")
        self.pause_label = tk.Label(head, text="派发中", bg=BG, fg=OK, font=(FONT[0], 9))
        self.pause_label.pack(side="right", padx=6)
        self.pause_text = tk.StringVar(value="暂停派发")
        ttk.Button(head, textvariable=self.pause_text, command=self.toggle_pause).pack(side="right", padx=6)
        ttk.Button(head, text="刷新", command=lambda: self.refresh(force=True)).pack(side="right")
        self.retry_checks = ttk.Button(head, text="重试验证", command=self.run_checks_again)
        ttk.Button(head, text="关闭", command=self.close).pack(side="right", padx=6)

        bar = tk.Frame(self.win, bg=BG)
        bar.grid(row=1, column=0, sticky="ew", padx=18, pady=(0, 6))
        tk.Label(bar, text="近期计划", bg=BG, fg=MUTED, font=(FONT[0], 9)).pack(side="left", padx=(0, 8))
        self.plan_var = tk.StringVar()
        self.plan_box = ttk.Combobox(bar, textvariable=self.plan_var, state="readonly", width=68)
        self.plan_box.pack(side="left", fill="x", expand=True)
        self.plan_box.bind("<<ComboboxSelected>>", lambda _: self.render())

        over = tk.Frame(self.win, bg=WHITE, highlightbackground=SHADE, highlightthickness=1)
        over.grid(row=2, column=0, sticky="ew", padx=18, pady=(0, 6))
        over.columnconfigure((1, 3), weight=1, uniform="summary")
        self.info = {}
        self.full_text = {}
        positions = {
            "goal": (0, 0, 3), "leader": (1, 0, 1), "reviewer": (1, 2, 1),
            "criteria": (2, 0, 3), "verdict": (3, 0, 3),
            "replan": (4, 0, 1), "report": (4, 2, 1),
        }
        for key, caption in OVERVIEW_FIELDS:
            row, column, span = positions[key]
            tk.Label(over, text=caption, bg=WHITE, fg=MUTED, font=(FONT[0], 9),
                     anchor="nw").grid(row=row, column=column, sticky="nw", padx=(12, 8), pady=(4, 0))
            value = tk.Label(over, text="", bg=WHITE, fg=INK2, font=FONT, anchor="nw",
                             justify="left", wraplength=180)
            value.grid(row=row, column=column+1, columnspan=span, sticky="ew", padx=(0, 12), pady=(4, 0))
            self.info[key] = value
            self.full_text[key] = ""
            if key in EXPANDABLE:
                value.configure(height=2 if key in ("goal", "criteria") else 1, anchor="nw", cursor="hand2")
                value.bind("<Button-1>", lambda _event, field=key, title=caption:
                           self._show_full(title, field))
        over.bind("<Configure>", lambda event: self._wrap_info(event.width))
        tk.Frame(over, bg=WHITE, height=6).grid(row=5, column=0, columnspan=4)

        # 选中本轮任务时才显示：房间参与者 + 改派/重试 + 取消
        self.action_bar = tk.Frame(self.win, bg=WHITE, highlightbackground=SHADE, highlightthickness=1)
        self.action_bar.grid(row=3, column=0, sticky="ew", padx=18, pady=(0, 6))
        self.action_title = tk.Label(self.action_bar, text="", bg=WHITE, fg=INK,
                                     font=(FONT[0], 10, "bold"), anchor="w", justify="left")
        self.action_title.grid(row=0, column=0, sticky="w", padx=(12, 8), pady=6)
        tk.Label(self.action_bar, text="改派给", bg=WHITE, fg=MUTED, font=(FONT[0], 9)).grid(
            row=0, column=1, sticky="w", padx=(0, 4))
        self.member_box = ttk.Combobox(self.action_bar, state="readonly", width=13)
        self.member_box.grid(row=0, column=2, sticky="w", padx=(0, 8))
        self.reassign_button = ttk.Button(self.action_bar, text="改派", command=self.reassign)
        self.reassign_button.grid(row=0, column=3, padx=(0, 6))
        self.retry_button = ttk.Button(self.action_bar, text="重试", command=self.retry)
        self.retry_button.grid(row=0, column=4, padx=(0, 6))
        ttk.Button(self.action_bar, text="取消任务", command=self.cancel).grid(row=0, column=5)
        self.action_bar.grid_remove()

        mid = tk.Frame(self.win, bg=BG)
        mid.grid(row=4, column=0, sticky="nsew", padx=18, pady=(0, 4))
        tk.Label(mid, text="分工与状态（双击查看执行详情）", bg=BG, fg=MUTED,
                 font=(FONT[0], 9)).pack(anchor="w", pady=(0, 4))
        wrap = tk.Frame(mid, bg=BG)
        wrap.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(wrap, columns=("no", "member", "state", "deps", "task"),
                                 show="headings", height=3, selectmode="browse")
        for col, text, width, stretch in (("no", "#", 44, False), ("member", "当前执行人", 104, False),
                                          ("state", "状态", 84, False), ("deps", "前置依赖", 112, False),
                                          ("task", "分工", 420, True)):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, anchor="w", stretch=stretch)
        self.tree.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        sb.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.tag_configure("done", foreground=OK)
        self.tree.tag_configure("bad", foreground="#A54A3B")
        self.tree.bind("<Double-1>", self.open_details)
        self.tree.bind("<<TreeviewSelect>>", self.show_task)

        detail_panel = tk.Frame(self.win, bg=FIELD)
        detail_panel.grid(row=5, column=0, sticky="ew", padx=18, pady=(2, 5))
        self.detail = tk.Text(detail_panel, height=2, wrap="word", bg=FIELD, fg=INK2, font=FONT,
                              relief="flat", highlightthickness=0, padx=10, pady=6, state="disabled")
        detail_scroll = ttk.Scrollbar(detail_panel, orient="vertical", command=self.detail.yview)
        self.detail.configure(yscrollcommand=detail_scroll.set)
        detail_scroll.pack(side="right", fill="y")
        self.detail.pack(side="left", fill="x", expand=True)

        bot = self.follow_panel = tk.Frame(self.win, bg=BG)
        bot.grid(row=6, column=0, sticky="nsew", padx=18, pady=(0, 4))
        follow_head = tk.Frame(bot, bg=BG)
        follow_head.pack(fill="x", pady=(0, 4))
        self.follow_caption = tk.Label(follow_head, text="成员求助 / 后续跟进", bg=BG, fg=MUTED,
                                       font=(FONT[0], 9), anchor="w")
        self.follow_caption.pack(side="left")
        self.follow_all = tk.Label(follow_head, text="显示全部", bg=BG, fg=WARM,
                                   font=(FONT[0], 9), cursor="hand2")
        self.follow_all.pack(side="right")
        self.follow_all.bind("<Button-1>", lambda _: self.clear_follow_filter())
        fwrap = tk.Frame(bot, bg=BG)
        fwrap.pack(fill="both", expand=True)
        self.follow = ttk.Treeview(fwrap, columns=("no", "round", "who", "state", "wait", "text"),
                                   show="headings", height=2, selectmode="browse")
        for col, text, width, stretch in (("no", "#", 44, False), ("round", "轮次", 58, False),
                                          ("who", "发问 → 接收", 185, False), ("state", "状态", 90, False),
                                          ("wait", "当前等待", 92, False), ("text", "内容", 360, True)):
            self.follow.heading(col, text=text)
            self.follow.column(col, width=width, anchor="w", stretch=stretch)
        self.follow.pack(side="left", fill="both", expand=True)
        fsb = ttk.Scrollbar(fwrap, orient="vertical", command=self.follow.yview)
        fsb.pack(side="right", fill="y")
        self.follow.configure(yscrollcommand=fsb.set)
        self.follow.tag_configure("bad", foreground="#A54A3B")
        self.follow.tag_configure("history", foreground=MUTED)
        self.follow.bind("<Double-1>", self.open_follow_details)
        self.follow.bind("<<TreeviewSelect>>", self.show_follow)

        self.hint = tk.Label(self.win, text="", bg=BG, fg=FAINT, font=(FONT[0], 9), anchor="w")
        self.hint.grid(row=7, column=0, sticky="ew", padx=18, pady=(0, 7))

    def _show_full(self, title, field):
        if self.full_text.get(field):
            messagebox.showinfo(title, self.full_text[field], parent=self.win)

    def _wrap_info(self, width):
        for key in EXPANDABLE:
            self.info[key].configure(wraplength=max(300, width - 160))

    # ---- data -------------------------------------------------------------

    @staticmethod
    def _json(text):
        return parse_meta(text)

    @staticmethod
    def plan_label(plan):
        """带消息 ID，避免同一分钟同名目标在下拉框中无法区分。"""
        return f"#{plan['id']} · {stamp(plan['created'])} · {first_line(plan['body'], 36)}"

    @staticmethod
    def _with_error(body, run):
        text = body or ""
        if run and run.get("error"):
            text = (text + "\n\n" if text else "") + "错误：" + str(run["error"])
        return text

    def load(self):
        plans = self.store.rows(
            "SELECT id,author,body,created,meta FROM messages WHERE room=? AND kind='plan' ORDER BY id DESC LIMIT 10",
            (self.room,))
        ids = [p["id"] for p in plans]
        rel = {pid: [] for pid in ids}
        runs = {}
        replies = {}
        if not ids:
            return {"plans": plans, "rel": rel, "runs": runs, "replies": replies, "sig": "empty"}

        ph = ",".join("?" for _ in ids)
        stages = self.store.rows(
            f"SELECT id,author,kind,body,created,quote,meta FROM messages "
            f"WHERE room=? AND kind IN ('assignment','acceptance','consultation','continuation','replan','report','verify') "
            f"AND quote IN ({ph}) ORDER BY id",
            (self.room, *ids))
        for msg in stages:
            rel[msg["quote"]].append(msg)

        # 旧数据兜底：quote 为空但 meta.root 指回计划的消息，限量回补（不读全量历史）
        id_set = set(ids)
        legacy = self.store.rows(
            "SELECT id,author,kind,body,created,quote,meta FROM messages "
            "WHERE room=? AND quote IS NULL "
            "AND kind IN ('assignment','acceptance','consultation','continuation','replan','report','verify') "
            "ORDER BY id DESC LIMIT 60", (self.room,))
        legacy = [m for m in legacy if self._json(m["meta"]).get("root") in id_set]
        for msg in legacy:
            rel[self._json(msg["meta"])["root"]].append(msg)
        for msgs in rel.values():
            msgs.sort(key=lambda m: m["id"])

        # Include old stages that link to their plan through meta.root.
        keys = ids + [m["id"] for m in legacy]
        key_params = ",".join("?" for _ in keys)
        run_rows = self.store.rows(
            f"SELECT r.id,r.message,r.state,r.error,r.reply,r.member "
            f"FROM runs r JOIN messages m ON m.id=r.message "
            f"WHERE r.room=? AND (m.id IN ({key_params}) OR m.quote IN ({ph})) ORDER BY r.rowid",
            (self.room, *keys, *ids))
        for run in run_rows:
            runs[run["message"]] = run  # rowid 递增，后者覆盖前者
        reply_ids = [r["reply"] for r in run_rows if r["reply"]]
        if reply_ids:
            ph2 = ",".join("?" for _ in reply_ids)
            replies = {row["id"]: row["body"] for row in self.store.rows(
                f"SELECT id,body FROM messages WHERE id IN ({ph2})", reply_ids)}

        # 签名纳入运行状态 / 错误 / 验收回复正文，排队→运行→完成与验收结论都会触发刷新
        sig = repr([
            (p["id"], p["body"][:80], p["meta"]) for p in plans
        ] + [
            (m["id"], m["kind"], m["body"][:120], m["meta"]) for m in stages
        ] + [
            (m["id"], m["kind"], m["body"][:120], m["meta"]) for m in legacy
        ] + [
            (r["id"], r["message"], r["state"], r["error"], r["reply"],
             first_line(replies.get(r["reply"], ""), 120), (replies.get(r["reply"]) or "")[-140:]) for r in run_rows
        ])
        return {"plans": plans, "rel": rel, "runs": runs, "replies": replies, "sig": sig}

    def refresh(self, force=False):
        data = self.load()
        if not force and data["sig"] == self._signature:
            return
        self._signature = data["sig"]
        plans = data["plans"]
        ids = [p["id"] for p in plans]
        self.plan_box.configure(values=[self.plan_label(p) for p in plans])
        if self.selected_id in ids:
            idx = ids.index(self.selected_id)
        else:
            idx = 0 if ids else -1
        self.selected_id = ids[idx] if idx >= 0 else None
        if idx >= 0:
            self.plan_box.current(idx)
        else:
            self.plan_var.set("")
        self.render(data)

    def render(self, data=None):
        """按当前下拉选择重绘；选择索引来自 Combobox，不依赖显示文本。"""
        data = data or self.load()
        plans = data["plans"]
        if not plans:
            self.selected_id = None
            self.is_current_plan = False
            self._render_plan(None, [], data)
            return
        try:
            current = self.plan_box.current()
        except tk.TclError:
            current = -1
        idx = current if 0 <= current < len(plans) else 0
        self.selected_id = plans[idx]["id"]
        # 只有最新一份计划可以人工干预；旧计划仅查看。
        self.is_current_plan = self.selected_id == plans[0]["id"]
        plan = plans[idx]
        self._render_plan(plan, data["rel"].get(plan["id"], []), data)

    @staticmethod
    def _latest_leader(related, kind):
        """本轮最新一条负责人消息；按轮次优先、消息 ID 兜底，迟到历史不覆盖当前。"""
        matched = [m for m in related if m["kind"] == kind]
        if not matched:
            return None

        def key(message):
            meta = TaskBoard._json(message["meta"])
            round_no = meta.get("round")
            return (round_no if isinstance(round_no, int) else -1, message["id"])

        return max(matched, key=key)

    def _render_plan(self, plan, related, data):
        runs = data["runs"]
        replies = data["replies"]
        selected_task = self.tree.selection()
        selected_follow = self.follow.selection()
        selected_task_no = None
        if selected_task and self.tree.exists(selected_task[0]) and selected_task[0].startswith("task-"):
            values = self.tree.item(selected_task[0], "values")
            selected_task_no = self._parse_no(values[0]) if values else None
        for value in self.info.values():
            value.configure(text="", fg=INK2)
        for key in self.full_text:
            self.full_text[key] = ""
        for item in self.tree.get_children():
            self.tree.delete(item)
        for item in self.follow.get_children():
            self.follow.delete(item)
        self.task_runs.clear()
        self.follow_runs.clear()
        self.task_bodies.clear()
        self.task_items.clear()
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        self.detail.configure(state="disabled")
        paused = self.room in (getattr(getattr(self.desk, "engine", None), "paused_rooms", set()) or set())
        self.pause_text.set("继续派发" if paused else "暂停派发")
        self.pause_label.configure(text="已暂停 · 当前回合继续，后续任务排队" if paused else "派发中",
                                   fg=WARM if paused else OK)
        if not plan:
            self.follow_rounds = []
            self.follow_filter = None
            self._render_follow()
            self.hint.configure(text="本房间还没有负责人计划。勾选「负责人模式」发送一条任务即可生成看板。")
            self._update_action_bar(None)
            return

        meta = self._json(plan["meta"])
        to = meta.get("to") or []
        leader = to[0] if isinstance(to, list) and to else plan["author"]
        all_members = self.store.members(self.room)
        roster = meta.get("roster")
        self.room_members = [m for m in all_members if roster is None or m["id"] in roster]
        members = {m["id"]: m["label"] for m in all_members}

        batch = meta.get("batch") or {}
        current = {t["message"]: t for t in batch.get("tasks", [])}
        by_no = {t.get("no"): t for t in batch.get("tasks", [])}
        assignments = [m for m in related if m["kind"] == "assignment"
                       and (not current or m["id"] in current)]
        if current:
            assignments.sort(key=lambda m: current[m["id"]]["no"])
        acceptances = [m for m in related if m["kind"] == "acceptance"]
        acc = acceptances[-1] if acceptances else None
        plan_run = runs.get(plan["id"]) or {}
        reply_json = self._json(replies.get(plan_run.get("reply"), ""))
        reviewer_id = batch.get("reviewer") or next(
            (self._json(msg["meta"]).get("reviewer") for msg in assignments), None)
        reviewer = (meta.get("reviewer") or members.get(reviewer_id) or reply_json.get("reviewer")
                    or "由负责人决定")

        self.full_text["goal"] = (plan["body"] or "").strip()
        self.full_text["criteria"] = str(batch.get("criteria") or reply_json.get("criteria") or "")
        # 负责人重新规划 / 最终汇报：只认引用当前根计划的本轮最新一条，迟到历史不会覆盖当前。
        for kind in ("replan", "report"):
            latest = self._latest_leader(related, kind)
            if latest:
                run = runs.get(latest["id"]) or {}
                self.full_text[kind] = (replies.get(run.get("reply")) or latest["body"] or "").strip()
        for key, body in self.full_text.items():
            preview = " ".join(body.split())
            self.info[key].configure(text=preview if len(preview) <= 66 else preview[:65] + "…")
        self.info["leader"].configure(text=str(leader))
        self.info["reviewer"].configure(text=str(reviewer))

        planned = reply_json.get("tasks")
        if not isinstance(planned, list):
            planned = []
        by_run_id = {run["id"]: run for run in runs.values()}
        if assignments:
            for i, msg in enumerate(assignments, 1):
                mm = self._json(msg["meta"])
                no = mm.get("task_no") or i
                deps = mm.get("depends_on") or []
                deps = [d for d in deps if isinstance(d, int)] if isinstance(deps, list) else []
                dep_text = "、".join(f"#{d}" for d in deps) if deps else "—"
                author_name = msg["author"].split("→")[-1].strip() if "→" in msg["author"] else msg["author"]
                item = current.get(msg["id"], {})
                executor = item.get("label") or author_name
                source_run = runs.get(msg["id"])
                run = by_run_id.get(item.get("run"), source_run)
                code = "blocked" if item.get("blocked") else item.get("state")
                if code in (None, "queued") and run:
                    code = run["state"]
                state = LABELS.get(code, "—")
                iid = self.tree.insert("", "end", iid=f"task-{msg['id']}", values=(f"#{no}", executor, state, dep_text,
                                                          first_line(msg["body"], 120)))
                tag = ("done" if code == "completed" else
                       "bad" if code in ("failed", "interrupted", "skipped") else "plain")
                self.tree.item(iid, tags=(tag,))
                notes = []
                if item.get("error"):
                    notes.append("阻塞原因：" + str(item["error"]))
                elif code in ("failed", "interrupted") and run and run.get("error"):
                    notes.append("阻塞原因：" + str(run["error"]))
                if code in ("pending", "blocked") and deps:
                    waiting = [f"#{d}" for d in deps if (by_no.get(d) or {}).get("state") != "completed"]
                    if waiting:
                        notes.append("等待前置任务：" + "、".join(waiting))
                history = attempts_text(item.get("attempt_history") or item.get("attempts"))
                if history:
                    notes.append(history)
                notes.append("当前执行人：" + str(executor))
                body = self._with_error(msg["body"], run)
                self.task_bodies[iid] = body + ("\n\n" + "\n".join(notes) if notes else "")
                if item and not batch.get("finished"):
                    self.task_items[iid] = dict(item, state=code)
                if run:
                    self.task_runs[iid] = run["id"]
        elif planned:
            for i, item in enumerate(planned, 1):
                if not isinstance(item, dict):
                    item = {"member": "", "task": str(item)}
                iid = self.tree.insert("", "end", iid=f"planned-{i}", values=(f"#{i}", item.get("member", ""), "计划中", "—",
                                                          first_line(item.get("task", ""), 120)))
                self.task_bodies[iid] = item.get("task", "") or ""

        # 验收结论：取最新一次验收；若其后又派发了修订任务，显示「修订中」
        verdict = "待验收"
        acc_run = runs.get(acc["id"]) if acc else None
        retrying = bool(acc) and any(
            m["kind"] == "assignment" and m["id"] > acc["id"] and self._json(m["meta"]).get("retry")
            for m in related)
        verifier = next((m for m in reversed(related) if m["kind"] == "verify"), None)
        verify_run = runs.get(verifier["id"]) if verifier else None
        if verify_run and verify_run["state"] in ("failed", "interrupted"):
            verdict = "自动验证" + LABELS[verify_run["state"]]
        elif verify_run and verify_run["state"] in ("queued", "running"):
            verdict = "自动验证" + LABELS[verify_run["state"]]
        elif plan_run.get("state") in ("failed", "interrupted"):
            verdict = "规划" + LABELS[plan_run["state"]]
        elif batch.get("finished") and (not batch.get("acceptance_run")):
            verdict = "未进入验收"
        elif retrying:
            verdict = "修订中"
        elif acc_run:
            verdict = LABELS.get(acc_run["state"], acc_run["state"])
            if acc_run["state"] == "completed" and acc_run["reply"]:
                body = (replies.get(acc_run["reply"]) or "").strip()
                if body:
                    last = body.splitlines()[-1].strip()
                    verdict = last if last in ("【验收通过】", "【未通过】") else first_line(last, 100)
        if verify_run and verify_run["state"] in ("failed", "interrupted") and self.is_current_plan:
            self.retry_checks.pack(side="right", padx=4)
        else:
            self.retry_checks.pack_forget()
        self.info["verdict"].configure(text=verdict,
                                       fg=OK if verdict in ("【验收通过】", "验收通过") else INK2)
        if acc and acc_run:
            iid = self.tree.insert("", "end", iid=f"accept-{acc['id']}", values=(
                "验收", members.get(acc_run["member"], "验收人"), verdict, "—",
                first_line(acc["body"], 120)))
            self.task_bodies[iid] = self._with_error(replies.get(acc_run["reply"]) or acc["body"], acc_run)
            self.task_runs[iid] = acc_run["id"]

        if verify_run:
            iid = self.tree.insert("", "end", iid=f"verify-{verifier['id']}",
                                   values=("验证", "本机", LABELS[verify_run["state"]], "—", verifier["body"]))
            self.task_runs[iid] = verify_run["id"]
            self.task_bodies[iid] = self._with_error(replies.get(verify_run["reply"]) or verifier["body"], verify_run)
        for kind, caption in (("replan", "负责人重新规划"), ("report", "最终汇报")):
            msg = self._latest_leader(related, kind)
            if not msg:
                continue
            iid = self.tree.insert("", "end", iid=f"{kind}-{msg['id']}", values=(
                "规划" if kind == "replan" else "汇报", "负责人", caption, "—",
                first_line(msg["body"], 120)))
            self.task_bodies[iid] = (msg["body"] or "").strip()

        # 按任务聚合问答轮次；改派前的问答留在历史，不参与当前尝试的进度。
        self.follow_rounds = self._build_dialogue_rounds(
            related, runs, replies, batch, members)
        self.follow_filter = selected_task_no
        self._render_follow()
        restored = False
        if selected_follow:
            old = selected_follow[0]
            candidate = "round-" + old.split("-", 1)[1] if old.startswith("follow-") else old
            if self.follow.exists(candidate):
                self.follow.selection_set(candidate)
                self.show_follow()
                restored = True
        if not restored and selected_task and self.tree.exists(selected_task[0]):
            self.tree.selection_set(selected_task)
            self.show_task()
        elif not restored:
            self._update_action_bar(None)
        total = len(assignments) or len(planned)
        done = sum(1 for iid in self.tree.get_children() if self.tree.item(iid, "tags") == ("done",))
        suffix = " · 派发已暂停" if self.room in (getattr(getattr(self.desk, "engine", None),
                                                       "paused_rooms", set()) or set()) else ""
        self.hint.configure(text=f"共 {total} 项分工 · 已完成 {done} 项 · 单击看问答与详情，双击看执行详情{suffix}")

    # ---- actions ----------------------------------------------------------

    def _show_body(self, widgets):
        selected = widgets.selection()
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        if selected:
            body = self.task_bodies.get(selected[0], "")
            if body:
                self.detail.insert("1.0", body)
        self.detail.configure(state="disabled")

    def show_task(self, _=None):
        """选中任务时把下方问答收敛到该任务，单击看详情，双击仍走执行详情。"""
        selected = self.tree.selection()
        no = None
        if selected and selected[0].startswith("task-"):
            values = self.tree.item(selected[0], "values")
            no = self._parse_no(values[0]) if values else None
        if no != self.follow_filter:
            self.follow_filter = no
            self._render_follow()
        self._show_body(self.tree)
        self._update_action_bar()

    def show_follow(self, _=None):
        self._show_body(self.follow)
        if getattr(self, "action_bar", None) is not None:
            self.action_bar.grid_remove()

    @staticmethod
    def _parse_no(value):
        text = str(value or "").strip().lstrip("#")
        try:
            number = int(text)
            return number if number >= 1 else None
        except ValueError:
            return None

    def clear_follow_filter(self):
        if self.follow_filter is None:
            return
        self.follow_filter = None
        self._render_follow()
        self.tree.selection_remove(*self.tree.selection())
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        self.detail.configure(state="disabled")
        self._update_action_bar(None)

    @staticmethod
    def _is_current_round(item, consult, meta, continuation):
        """当前分派引用的求助才算进行中；改派前的问答一律作历史。"""
        if not item:
            return False
        assignment = meta.get("assignment_message")
        if assignment is not None:
            return assignment == item.get("message")
        asked = item.get("consultation") or {}
        if asked.get("message") == consult["id"]:
            return True
        source = meta.get("source_run")
        if source and source in (item.get("work_run"), item.get("run")):
            return True
        if continuation and item.get("answer"):
            if parse_meta(continuation["meta"]).get("answer_run") == item["answer"]:
                return True
        return False

    @staticmethod
    def _round_status(consult, consult_run, cont_run, item, members, current):
        author = consult["author"] or ""
        asker = author.split("→")[-1].strip() if "→" in author else author
        target = parse_meta(consult["meta"]).get("target")
        receiver = members.get(target, "")
        receiver = receiver or parse_meta(consult["meta"]).get("target_label")
        if not receiver:
            record = next((r for r in item.get("consultations", []) if r.get("message") == consult["id"]), {})
            receiver = record.get("target_label")
        if not receiver and (item.get("consultation") or {}).get("message") == consult["id"]:
            receiver = item["consultation"].get("target_label")
        receiver = receiver or parse_meta(consult["meta"]).get("target_label") or "对方"
        waiting = "—"
        if cont_run is None:
            code = consult_run["state"] if consult_run else None
            if code in ("queued", "running"):
                state, waiting = "求助中", receiver
            elif code == "completed":
                state, waiting = "待续做", asker or "执行者"
            elif code == "failed":
                state = "求助失败"
            elif code == "interrupted":
                state = "求助中断"
            else:
                state, waiting = "求助中", receiver
        else:
            code = cont_run["state"]
            if code in ("queued", "running"):
                state, waiting = "续做中", asker or "执行者"
            elif code == "completed":
                state = "已续做"
            elif code == "failed":
                state = "续做失败"
            elif code == "interrupted":
                state = "续做中断"
            else:
                state = "已答复"
        if not current:
            state = "历史 · " + state
            waiting = "—"
        return state, waiting, asker, receiver

    def _round_body(self, rnd):
        lines = [
            f"第 {rnd['task_no']} 项 · 第 {rnd['round']} 轮求助" + ("（历史）" if not rnd["current"] else ""),
            f"发问人：{rnd['asker'] or '—'}    接收人：{rnd['receiver']}",
            f"状态：{rnd['state']}    当前等待：{rnd['waiting']}",
            f"时间：{stamp(rnd['created'])}",
            "",
            "【问题】",
            rnd["question"] or "（无问题正文）",
            "",
            "【答复】",
            rnd["answer"] or ("（等待答复）" if rnd["waiting"] != "—" else "（未收到答复）"),
        ]
        if rnd.get("error"):
            lines.extend(["", "错误：" + str(rnd["error"])])
        return "\n".join(lines)

    def _build_dialogue_rounds(self, related, runs, replies, batch, members):
        """每个 consultation 配一条 continuation，按任务与轮次排序。"""
        tasks = {}
        for item in (batch or {}).get("tasks", []):
            if isinstance(item, dict) and type(item.get("no")) is int:
                tasks[item["no"]] = item
        continuations = [m for m in related if m["kind"] == "continuation"]
        used = set()

        def find_continuation(consult):
            meta = parse_meta(consult["meta"])
            cid = consult["id"]
            matched = [m for m in continuations
                       if m["id"] not in used and m["id"] > cid
                       and parse_meta(m["meta"]).get("consultation_message") == cid]
            if not matched:  # 旧数据：用问题与任务序号兜底配对
                matched = [m for m in continuations
                           if m["id"] not in used and m["id"] > cid
                           and not parse_meta(m["meta"]).get("consultation_message")
                           and parse_meta(m["meta"]).get("question") == meta.get("question")
                           and parse_meta(m["meta"]).get("task_no") == meta.get("task_no")
                           and consultation_round(parse_meta(m["meta"])) == consultation_round(meta)]
            if not matched:
                return None
            chosen = min(matched, key=lambda m: m["id"])
            used.add(chosen["id"])
            return chosen

        rounds = []
        for consult in related:
            if consult["kind"] != "consultation":
                continue
            meta = parse_meta(consult["meta"])
            no = meta.get("task_no")
            no = no if type(no) is int else 0
            item = tasks.get(no) or {}
            continuation = find_continuation(consult)
            current = self._is_current_round(item, consult, meta, continuation)
            consult_run = runs.get(consult["id"])
            cont_run = runs.get(continuation["id"]) if continuation else None
            state, waiting, asker, receiver = self._round_status(
                consult, consult_run, cont_run, item, members, current)
            question = meta.get("question") or ""
            if not question:
                body = consult["body"] or ""
                question = body.split("求助：", 1)[-1].strip() if "求助：" in body else body.strip()
            answer = ""
            if consult_run and consult_run.get("reply"):
                answer = (replies.get(consult_run["reply"]) or "").strip()
            if not answer and continuation:
                body = continuation["body"] or ""
                answer = body.split("回答：", 1)[-1].strip() if "回答：" in body else ""
            run = cont_run or consult_run or {}
            rnd = {
                "id": consult["id"], "task_no": no, "round": consultation_round(meta),
                "asker": asker, "receiver": receiver, "state": state, "waiting": waiting,
                "created": consult["created"], "question": question, "answer": answer,
                "current": current, "run": run.get("id") if run else None,
                "error": (run.get("error") or "") if run else "",
            }
            rnd["body"] = self._round_body(rnd)
            rounds.append(rnd)
        rounds.sort(key=lambda r: (r["task_no"], r["round"], r["id"]))
        return rounds

    def _render_follow(self):
        """重绘问答区；重绘期间摘掉选择事件，避免程序化清列覆盖任务详情。"""
        self.follow.unbind("<<TreeviewSelect>>")
        try:
            for item in self.follow.get_children():
                self.follow.delete(item)
            caption = "成员求助 / 后续跟进"
            if self.follow_filter:
                caption += f" · 仅第 {self.follow_filter} 项"
            self.follow_caption.configure(text=caption)
            if self.follow_filter is None:
                self.follow_all.pack_forget()
            else:
                self.follow_all.pack(side="right")
            visible = [r for r in self.follow_rounds
                       if not self.follow_filter or r["task_no"] == self.follow_filter]
            for rnd in visible:
                iid = f"round-{rnd['id']}"
                row = self.follow.insert("", "end", iid=iid, values=(
                    f"#{rnd['task_no']}", f"第{rnd['round']}轮",
                    f"{rnd['asker'] or '—'} → {rnd['receiver']}",
                    rnd["state"], rnd["waiting"], first_line(rnd["question"] or rnd["answer"], 120)))
                tag = ("bad" if ("失败" in rnd["state"] or "中断" in rnd["state"]) else
                       "history" if not rnd["current"] else "plain")
                self.follow.item(row, tags=(tag,))
                self.task_bodies[iid] = rnd["body"]
                if rnd["run"]:
                    self.follow_runs[iid] = rnd["run"]
            if visible:
                self.win.rowconfigure(6, weight=1, minsize=69)
                self.follow_panel.grid()
            else:
                self.win.rowconfigure(6, weight=0, minsize=0)
                self.follow_panel.grid_remove()
        finally:
            self.follow.bind("<<TreeviewSelect>>", self.show_follow)

    def _update_action_bar(self, iid=None):
        """只有本轮仍在分派的任务被选中时，才露出人工干预控件。"""
        bar = getattr(self, "action_bar", None)
        if bar is None:
            return
        if iid is None:
            selected = self.tree.selection()
            iid = selected[0] if selected else None
        item = self.task_items.get(iid) if iid and iid.startswith("task-") else None
        if not item or not self.is_current_plan or item.get("state") in ("completed", "cancelled"):
            bar.grid_remove()
            return
        labels = [m["label"] for m in self.room_members]
        self.member_box.configure(values=labels)
        executor = str(item.get("label") or "")
        self.member_box.set(executor if executor in labels else (labels[0] if labels else ""))
        times = attempt_count(item.get("attempt_history") or (item.get("attempts") if isinstance(item.get("attempts"), list) else None))
        extra = f" · 已改派 {times} 次" if times else ""
        self.retry_button.configure(state="normal" if item.get("state") == "failed" else "disabled")
        self.reassign_button.configure(state="normal" if len(labels) > 1 else "disabled")
        self.action_title.configure(
            text=f"第 {item.get('no')} 项 · {executor or '—'} · {LABELS.get(item.get('state'), '待处理')}{extra}")
        bar.grid()

    def _manage(self, action, member_id=None):
        selected = self.tree.selection()
        if not selected or not self.is_current_plan:
            return
        item = self.task_items.get(selected[0])
        if not item or self.selected_id is None:
            return
        engine = getattr(self.desk, "engine", None)
        if engine is None or not hasattr(engine, "manage"):
            messagebox.showwarning("不可用", "当前后端不支持人工干预。", parent=self.win)
            return
        try:
            engine.manage(self.selected_id, int(item.get("no")), action, member_id)
        except ValueError as exc:
            messagebox.showerror("操作失败", str(exc), parent=self.win)
            return
        self.refresh(force=True)

    def retry(self):
        """按原执行者重试当前分派。"""
        self._manage("retry")

    def reassign(self):
        """换一位房间参与者重试当前分派。"""
        label = self.member_box.get()
        member_id = next((m["id"] for m in self.room_members if m["label"] == label), None)
        self._manage("retry", member_id)

    def cancel(self):
        """取消当前分派。"""
        self._manage("cancel")

    def toggle_pause(self):
        engine = getattr(self.desk, "engine", None)
        paused = getattr(engine, "paused_rooms", None)
        if paused is None:
            return
        if self.room in paused:
            paused.discard(self.room)
        else:
            paused.add(self.room)
        refresh_room = getattr(self.desk, "refresh_room", None)
        if callable(refresh_room):
            refresh_room()
        self.refresh(force=True)

    def run_checks_again(self):
        try:
            with self.store.db:
                managed.retry_checks(self.store, self.room, self.selected_id)
        except ValueError as exc:
            messagebox.showerror("自动验证", str(exc), parent=self.win)
        self.refresh(force=True)

    def open_details(self, _=None):
        selected = self.tree.selection()
        if not selected:
            return
        run_id = self.task_runs.get(selected[0])
        if run_id:
            self.desk.details(run_id)
        else:
            messagebox.showinfo("任务详情", self.task_bodies.get(selected[0], ""), parent=self.win)

    def open_follow_details(self, _=None):
        selected = self.follow.selection()
        if not selected:
            return
        run_id = self.follow_runs.get(selected[0])
        if run_id:
            self.desk.details(run_id)

    def _poll(self):
        if not self.win.winfo_exists():
            return
        try:
            self.refresh()
            self._timer = self.win.after(1500, self._poll)
        except tk.TclError:
            self.close()

    def close(self):
        if self._timer is not None:
            try:
                self.win.after_cancel(self._timer)
            except tk.TclError:
                pass
            self._timer = None
        self.win.destroy()
