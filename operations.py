"""Local controls for plan recovery and explicitly configured checks."""
import json
import queue
import threading
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import git_workspace
import workbuddy_desktop
from agents import Control


def show_checks(desk):
    room = desk.store.room(desk.room_id)
    window = tk.Toplevel(desk.root)
    window.title("项目验收规则")
    window.transient(desk.root)
    window.geometry("675x390")
    frame = ttk.Frame(window, padding=16)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text=f"{room['project_name']} · 在项目工作目录执行").pack(anchor="w")
    ttk.Label(frame, text="保存的规则会应用到随后新建的负责人计划。").pack(anchor="w", pady=(5, 10))
    editor = tk.Text(frame, height=9, padx=10, pady=8, wrap="word")
    editor.pack(fill="both", expand=True)
    rules = desk.store.project_checks(room["project"])
    editor.insert("1.0", json.dumps(rules, ensure_ascii=False, indent=2))
    ttk.Label(frame, text='格式示例 [{"argv":["python","-m","unittest"],"timeout":120},{"file":"dist/result.json"}]',
              wraplength=610).pack(anchor="w", pady=(8, 8))

    def save():
        try:
            value = json.loads(editor.get("1.0", "end"))
            desk.store.set_project_checks(room["project"], value)
        except ValueError as exc:
            messagebox.showerror("验收规则", str(exc), parent=window)
            return
        window.destroy()
    ttk.Button(frame, text="保存规则", command=save, style="Primary.TButton").pack(side="right")


def show_recovery(desk):
    room = desk.room_id
    entries = desk.store.saved_plans(room)
    if not entries:
        messagebox.showinfo("恢复计划", "当前房间没有保存的未完成计划。", parent=desk.root)
        return
    window = tk.Toplevel(desk.root)
    window.title("恢复计划")
    window.transient(desk.root)
    window.geometry("655x325")
    notes = tk.Listbox(window, exportselection=False)
    notes.pack(fill="both", expand=True, padx=16, pady=16)
    for entry in entries:
        runs = json.loads(entry["runs"])
        started = sum(r["state"] == "running" for r in runs)
        notes.insert("end", f"#{entry['root']} · {len(runs)} 个回合 · 已开始 {started} · {entry['goal'][:58]}")
    notes.selection_set(0)
    def restore():
        selected = notes.curselection()
        if not selected:
            return
        entry = entries[selected[0]]
        started = any(r["state"] == "running" for r in json.loads(entry["runs"]))
        if started and not messagebox.askyesno(
                "重试已开始的回合", "旧回合可能已经写入文件。确认已核对工作区，再重试这些回合？", parent=window):
            return
        result = desk.run_action(lambda: desk.store.recover_plan(entry["root"], started))
        if result:
            desk.engine.paused_rooms.discard(room)
            desk.refresh_room()
            window.destroy()
    button = ttk.Button(window, text="恢复选中计划", command=restore, style="Primary.TButton")
    button.pack(anchor="e", padx=16, pady=(0, 12))


def show_usage(desk):
    stats = desk.store.room_usage(desk.room_id)
    total = stats["runs"]
    lines = [
        f"已结束回合 {total}",
        f"已知用量 {stats['tokens']:,} tokens · {stats['known_tokens']}/{total} 个回合有数据",
        f"已知费用 US$ {stats['usd']:.6f} · {stats['known_cost']}/{total} 个回合有数据",
        f"累计耗时 {stats['seconds']:.2f} 秒 · {stats['known_duration']}/{total} 个回合有数据",
    ]
    messagebox.showinfo("房间用量", "\n".join(lines), parent=desk.root)


def show_budget(desk):
    room = desk.store.room(desk.room_id)
    window = tk.Toplevel(desk.root)
    window.title("负责人计划预算")
    window.transient(desk.root)
    frame = ttk.Frame(window, padding=16)
    frame.pack(fill="both", expand=True)
    plans = desk.store.rows("""SELECT id,body FROM messages WHERE room=? AND kind='plan'
        ORDER BY id DESC LIMIT 10""", (room["id"],))
    values = ["本项目后续新建计划"] + [f"#{plan['id']} · {plan['body'][:45]}" for plan in plans]
    choice = ttk.Combobox(frame, values=values, state="readonly", width=50)
    choice.pack(fill="x")
    choice.current(0)
    entries = {}
    for key, label in (("rounds", "模型调用次数上限"), ("tokens", "已报告 Token 上限")):
        ttk.Label(frame, text=label).pack(anchor="w", pady=(7, 2))
        entries[key] = ttk.Entry(frame)
        entries[key].pack(fill="x")
    ttk.Label(frame, text="填 0 表示不限。达到上限后停止派发，运行中回合继续。").pack(anchor="w", pady=9)

    def selected():
        index = choice.current()
        return plans[index - 1]["id"] if index > 0 else None

    def load(_event=None):
        settings = desk.store.dispatch_limits(room["project"], selected())
        for key, entry in entries.items():
            entry.delete(0, "end")
            entry.insert(0, str(settings.get(key, 0)))

    def save():
        try:
            desk.store.set_dispatch_limits(room["id"], int(entries["rounds"].get()),
                                           int(entries["tokens"].get()), selected())
        except ValueError as exc:
            messagebox.showerror("负责人计划预算", str(exc), parent=window)
            return
        window.destroy()

    choice.bind("<<ComboboxSelected>>", load)
    load()
    ttk.Button(frame, text="保存", command=save, style="Primary.TButton").pack(anchor="e")


def workspace_job(desk, title, paths, work, done):
    paths = {str(Path(path).resolve()) for path in paths}
    if paths & desk.engine.workspace_ops or any(
        str(Path(state["workspace"]).resolve()) in paths for state in desk.engine.tasks.values()
    ):
        messagebox.showerror(title, "相关工作区正在执行任务。", parent=desk.root)
        return
    desk.engine.workspace_ops.update(paths)
    result = queue.SimpleQueue()
    window = tk.Toplevel(desk.root)
    window.transient(desk.root)
    window.title(title)
    window.protocol("WM_DELETE_WINDOW", lambda: None)
    ttk.Label(window, text=title + "…", padding=24).pack()

    def worker():
        try:
            result.put((work(), None))
        except Exception as exc:
            result.put((None, str(exc)))
    def poll():
        try:
            value, error = result.get_nowait()
        except queue.Empty:
            window.after(100, poll)
            return
        desk.engine.workspace_ops.difference_update(paths)
        window.destroy()
        if error:
            messagebox.showerror(title, error, parent=desk.root)
        else:
            done(value)
    threading.Thread(target=worker, daemon=True).start()
    window.after(100, poll)


def create_worktree(desk):
    room = desk.store.room(desk.room_id)
    parent = filedialog.askdirectory(title="选择用于存放独立 Git 工作树的目录", parent=desk.root,
                                    initialdir=str(Path(room["cwd"]).parent))
    if not parent:
        return
    title = room["name"] + " · 工作树"
    def added(tree):
        ident = desk.run_action(lambda: desk.store.add_worktree_room(room["id"], tree))
        if ident:
            desk.refresh_list()
            desk.open_room(ident)
    workspace_job(desk, "建立独立工作树", [room["cwd"]],
                  lambda: git_workspace.add(room["cwd"], parent, title), added)


def snapshot_worktree(desk):
    room = desk.store.room(desk.room_id)
    tree = desk.store.project_worktree(room["project"])
    if not tree:
        return
    if not messagebox.askyesno("提交工作树", "提交此工作树内所有未忽略的更改？", parent=desk.root):
        return
    workspace_job(desk, "提交工作树", [tree["target"]], lambda: git_workspace.snapshot(tree),
                  lambda sha: messagebox.showinfo("工作树已提交", sha, parent=desk.root))


def merge_worktree(desk):
    room = desk.store.room(desk.room_id)
    tree = desk.store.project_worktree(room["project"])
    if not tree:
        return
    rules = desk.store.project_checks(tree["parent"])
    note = f"将 {tree['branch']} 合并到 {tree['base_branch']}，并执行 {len(rules)} 条项目验证规则？"
    if not messagebox.askyesno("验证并合并", note, parent=desk.root):
        return
    def merged(sha):
        desk.store.record_history(room["id"], "Git", "notice", f"工作树已验证并合并 · {sha}")
        desk.refresh_room()
        messagebox.showinfo("合并完成", sha, parent=desk.root)
    workspace_job(desk, "验证并合并", [tree["source"],tree["target"]],
                  lambda: git_workspace.checked_merge(tree, rules, Control()), merged)


def start_discussion(desk):
    room = desk.room_id
    members = desk.store.members(room)
    if len(members) < 2:
        messagebox.showinfo("成员讨论", "请先在房间里添加至少两位成员。", parent=desk.root)
        return
    window = tk.Toplevel(desk.root)
    window.title("开启成员讨论")
    window.transient(desk.root)
    frame = ttk.Frame(window, padding=16)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text="第一位成员").pack(anchor="w")
    choice = ttk.Combobox(frame, state="readonly", values=[m["label"] for m in members])
    choice.current(0)
    choice.pack(fill="x", pady=(4, 8))
    ttk.Label(frame, text="讨论题目").pack(anchor="w")
    entry = tk.Text(frame, width=50, height=5, wrap="word")
    entry.pack(fill="both", expand=True, pady=(4, 8))
    ttk.Label(frame, text="最多 6 个只读回合，成员可主动转问房间里的其他人。").pack(anchor="w")
    def send():
        result = desk.run_action(lambda: desk.store.start_discussion(
            room, entry.get("1.0","end-1c"), members[choice.current()]["id"]))
        if result:
            desk.refresh_room()
            window.destroy()
    ttk.Button(frame, text="开始讨论", command=send, style="Primary.TButton").pack(anchor="e", pady=(8, 0))
    entry.focus_set()


def workbuddy_connection(desk):
    window = tk.Toplevel(desk.root)
    window.title("WorkBuddy 本地助理")
    window.transient(desk.root)
    window.geometry("550x240")
    page = ttk.Frame(window, padding=16)
    page.pack(fill="both", expand=True)
    ttk.Label(page, text="连接当前 WorkBuddy 账号的本地助理。同步会导入可见文本历史。").pack(anchor="w")
    status = ttk.Label(page, text="")
    status.pack(anchor="w", pady=10)
    entry = ttk.Entry(page)
    entry.pack(fill="x", pady=(0, 8))

    def sync_done(items):
        ident = desk.store.settings().get("workbuddy_history_room")
        room = desk.store.room(ident)
        if not room or room["archived"]:
            source = desk.store.room(desk.room_id)
            ident = desk.store.add_room(source["project"], "WorkBuddy 桌面记录", "direct",
                                        [{"label":"WorkBuddy","provider":"workbuddy","model":"","mode":"read-only"}])
            desk.store.setting("workbuddy_history_room", ident)
        count = workbuddy_desktop.import_history(desk.store, ident, items)
        desk.refresh_list()
        desk.open_room(ident)
        status.configure(text=f"已同步 {count} 条新记录。")

    def sync():
        ident = desk.store.settings().get("workbuddy_history_room")
        room = desk.store.room(ident)
        row = desk.store.one("""SELECT external_id FROM external_history
            WHERE room=? AND source='workbuddy' ORDER BY message DESC LIMIT 1""",
                             ident) if room and not room["archived"] else None
        workspace_job(desk, "同步 WorkBuddy 文本", [], lambda: workbuddy_desktop.history(
            row["external_id"] if row else None), sync_done)

    def send_now():
        text = entry.get()
        workspace_job(desk, "发送到 WorkBuddy 本地助理", [], lambda: workbuddy_desktop.send(text),
                      lambda _: status.configure(text="已提交，回复完成后可同步。"))

    ttk.Button(page, text="查询在线", command=lambda: workspace_job(desk, "查询 WorkBuddy", [],
        workbuddy_desktop.online, lambda online: status.configure(text="本地助理在线" if online else "本地助理离线"))).pack(side="left")
    ttk.Button(page, text="同步文本历史", command=sync).pack(side="left", padx=8)
    ttk.Button(page, text="发送至本地助理", command=send_now).pack(side="left")
