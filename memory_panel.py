"""User-editable project and room notes."""
import tkinter as tk
from tkinter import messagebox, ttk


class MemoryPanel:
    def __init__(self, parent, store, room):
        self.store = store
        self.room = room
        self.scope = "project"
        self.entries = {}
        self.selected = None
        self.win = tk.Toplevel(parent)
        self.win.title("共享记忆")
        self.win.geometry("740x465")
        self.win.minsize(640, 410)
        self.win.transient(parent)
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.win.bind("<Escape>", lambda _: self.close())

        page = ttk.Frame(self.win, padding=16)
        page.pack(fill="both", expand=True)
        page.columnconfigure(1, weight=1)
        page.rowconfigure(2, weight=1)

        header = ttk.Frame(page)
        header.grid(row=0, column=0, columnspan=2, sticky="ew")
        ttk.Label(header, text="共享记忆").pack(side="left")
        options = ("项目约定", "房间决策")
        self.scope_choice = ttk.Combobox(header, values=options, state="readonly", width=12)
        self.scope_choice.current(0)
        self.scope_choice.pack(side="right")
        self.scope_choice.bind("<<ComboboxSelected>>", self.change_scope)

        self.hint = ttk.Label(page)
        self.hint.grid(row=1, column=0, columnspan=2, sticky="w", pady=(8, 12))

        index = ttk.Frame(page)
        index.grid(row=2, column=0, sticky="ns", padx=(0, 12))
        index.rowconfigure(0, weight=1)
        self.notes = ttk.Treeview(index, show="tree", selectmode="browse")
        self.notes.column("#0", width=165, minwidth=130, stretch=False)
        self.notes.grid(row=0, column=0, sticky="ns")
        self.notes.bind("<<TreeviewSelect>>", self.select_note)
        bar = ttk.Scrollbar(index, orient="vertical", command=self.notes.yview)
        bar.grid(row=0, column=1, sticky="ns")
        self.notes.configure(yscrollcommand=bar.set)
        ttk.Button(index, text="新建条目", command=self.new).grid(row=1, column=0, sticky="ew", pady=(8, 0))

        editor = ttk.Frame(page)
        editor.grid(row=2, column=1, sticky="nsew")
        editor.rowconfigure(3, weight=1)
        editor.columnconfigure(0, weight=1)
        ttk.Label(editor, text="标题").grid(row=0, column=0, sticky="w")
        self.note_title = ttk.Entry(editor)
        self.note_title.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(4, 10))
        ttk.Label(editor, text="正文").grid(row=2, column=0, sticky="w")
        self.body = tk.Text(editor, height=4, width=38, wrap="word", undo=True,
                            padx=9, pady=8, relief="flat", font=("Microsoft YaHei UI", 10))
        self.body.grid(row=3, column=0, sticky="nsew", pady=(4, 0))
        text_bar = ttk.Scrollbar(editor, orient="vertical", command=self.body.yview)
        text_bar.grid(row=3, column=1, sticky="ns")
        self.body.configure(yscrollcommand=text_bar.set)
        actions = ttk.Frame(editor)
        actions.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Button(actions, text="保存", style="Primary.TButton", command=self.save).pack(side="right")
        self.delete_button = ttk.Button(actions, text="删除", command=self.delete)
        self.delete_button.pack(side="right", padx=8)
        self.status = ttk.Label(actions)
        self.status.pack(side="left")
        ttk.Button(header, text="刷新", command=self.reload).pack(side="right", padx=6)
        self.load()
        self.win.wait_visibility()
        self.win.grab_set()
        self.note_title.focus_set()

    @property
    def owner(self):
        return self.room["project"] if self.scope == "project" else self.room["id"]

    def fields(self):
        return self.note_title.get().strip(), self.body.get("1.0", "end-1c").strip()

    def can_discard(self):
        note = self.entries.get(self.selected)
        original = (note["title"], note["body"]) if note else ("", "")
        return self.fields() == original or messagebox.askyesno(
            "放弃更改", "放弃尚未保存的更改？", parent=self.win)

    def fill(self, selected=None):
        self.selected = selected
        note = self.entries.get(selected)
        self.note_title.delete(0, "end")
        self.body.delete("1.0", "end")
        if note:
            self.note_title.insert(0, note["title"])
            self.body.insert("1.0", note["body"])
        self.body.edit_reset()
        current = self.notes.selection()
        if selected:
            if current != (selected,):
                self.notes.selection_set(selected)
            self.notes.see(selected)
        elif current:
            self.notes.selection_remove(*current)
        self.delete_button.configure(state="normal" if note else "disabled")
        self.status.configure(text="")

    def load(self, select=None):
        self.entries = {r["id"]: r for r in self.store.memory_notes(self.scope, self.owner)}
        self.notes.delete(*self.notes.get_children())
        for note in self.entries.values():
            self.notes.insert("", "end", iid=note["id"], text=note["title"])
        if self.scope == "project":
            hint = f"{self.room['project_name']} · 此项目下的会话共享"
        else:
            hint = f"{self.room['name']} · 供此房间内的任务参考"
        self.hint.configure(text=hint)
        self.fill(select if select in self.entries else next(iter(self.entries), None))

    def reload(self):
        if self.can_discard():
            self.load(self.selected)

    def change_scope(self, _=None):
        requested = "project" if self.scope_choice.current() == 0 else "room"
        if requested == self.scope:
            return
        if not self.can_discard():
            self.scope_choice.current(0 if self.scope == "project" else 1)
            return
        self.scope = requested
        self.load()

    def select_note(self, _=None):
        rows = self.notes.selection()
        if not rows or rows[0] == self.selected:
            return
        if self.can_discard():
            self.fill(rows[0])
        elif self.selected:
            self.notes.selection_set(self.selected)
        else:
            self.notes.selection_remove(*rows)

    def new(self):
        if self.can_discard():
            self.fill()
            self.note_title.focus_set()

    def save(self):
        note = self.entries.get(self.selected)
        try:
            ident = self.store.save_memory(self.scope, self.owner, *self.fields(), note=self.selected,
                                           revision=note["updated"] if note else None)
        except ValueError as exc:
            messagebox.showerror("保存记忆", str(exc), parent=self.win)
            return
        self.load(ident)
        self.status.configure(text="已保存 · 下次派发时生效")

    def delete(self):
        note = self.entries.get(self.selected)
        if not note or not messagebox.askyesno("删除记忆", f"删除「{note['title']}」？", parent=self.win):
            return
        try:
            self.store.delete_memory(self.scope, self.owner, note["id"], note["updated"])
        except ValueError as exc:
            messagebox.showerror("删除记忆", str(exc), parent=self.win)
            return
        self.load()
        self.status.configure(text="已删除")

    def close(self):
        if self.can_discard():
            self.win.destroy()
