"""Durable projects, conversations and run history for Agent Desk."""

import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

import discussion
import managed
import plan_resume
import plan_worktrees
import permissions


def uid():
    return str(uuid.uuid4())


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS projects(
  id TEXT PRIMARY KEY, name TEXT NOT NULL, cwd TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS rooms(
  id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id),
  name TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('direct','room')),
  created TEXT NOT NULL, archived INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS members(
  id TEXT PRIMARY KEY, room TEXT NOT NULL REFERENCES rooms(id),
  provider TEXT NOT NULL, label TEXT NOT NULL, model TEXT NOT NULL, mode TEXT NOT NULL,
  approval TEXT NOT NULL DEFAULT 'on-request',
  attached INTEGER NOT NULL DEFAULT 1, native_id TEXT, seen INTEGER NOT NULL DEFAULT 0,
  connection_mode TEXT NOT NULL DEFAULT 'headless',
  native_preset TEXT, workspace TEXT, native_title TEXT
);
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, room TEXT NOT NULL REFERENCES rooms(id),
  author TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL, created TEXT NOT NULL,
  quote INTEGER REFERENCES messages(id), meta TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS runs(
  id TEXT PRIMARY KEY, room TEXT NOT NULL REFERENCES rooms(id),
  member TEXT NOT NULL REFERENCES members(id), message INTEGER NOT NULL REFERENCES messages(id),
  state TEXT NOT NULL, reply INTEGER REFERENCES messages(id), handoff TEXT REFERENCES members(id),
  native_turn TEXT, error TEXT, detail TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS external_history(
 room TEXT NOT NULL REFERENCES rooms(id), source TEXT NOT NULL, external_id TEXT NOT NULL,
 message INTEGER NOT NULL REFERENCES messages(id), PRIMARY KEY (room,source,external_id)
);
CREATE TABLE IF NOT EXISTS plan_recovery(
 root INTEGER PRIMARY KEY REFERENCES messages(id), room TEXT NOT NULL REFERENCES rooms(id),
 batch TEXT NOT NULL, runs TEXT NOT NULL, saved TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project_worktrees(
 project TEXT PRIMARY KEY REFERENCES projects(id), parent TEXT NOT NULL REFERENCES projects(id), record TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project_checks(
 project TEXT PRIMARY KEY REFERENCES projects(id), rules TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_notes(
  id TEXT PRIMARY KEY, project TEXT REFERENCES projects(id), room TEXT REFERENCES rooms(id),
  title TEXT NOT NULL, body TEXT NOT NULL, updated TEXT NOT NULL,
  CHECK ((project IS NULL) != (room IS NULL))
);
CREATE INDEX IF NOT EXISTS memory_notes_project ON memory_notes(project, updated);
CREATE INDEX IF NOT EXISTS memory_notes_room ON memory_notes(room, updated);
CREATE INDEX IF NOT EXISTS messages_room ON messages(room, id);
CREATE INDEX IF NOT EXISTS runs_room ON runs(room, state);
CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class Store:
    def __init__(self, filename):
        self.db = sqlite3.connect(filename, timeout=8)
        self.db.row_factory = sqlite3.Row
        existing = {row["name"] for row in self.db.execute("PRAGMA table_info(members)")}
        required = {"approval", "connection_mode", "native_preset", "workspace", "native_title"}
        if existing and not required.issubset(existing):
            backup = sqlite3.connect(str(filename) + ".before-upgrade-" + uid() + ".bak")
            try:
                self.db.backup(backup)
            finally:
                backup.close()
        self.db.executescript(SCHEMA)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in self.db.execute("PRAGMA table_info(members)")}
            if "approval" not in columns:
                self.db.execute("ALTER TABLE members ADD COLUMN approval TEXT NOT NULL DEFAULT 'on-request'")
                self.db.execute("UPDATE members SET approval='never' WHERE provider='deepseek'")
            if "connection_mode" not in columns:
                self.db.execute("ALTER TABLE members ADD COLUMN connection_mode TEXT NOT NULL DEFAULT 'headless'")
            if "native_preset" not in columns:
                self.db.execute("ALTER TABLE members ADD COLUMN native_preset TEXT")
            if "workspace" not in columns:
                self.db.execute("ALTER TABLE members ADD COLUMN workspace TEXT")
            if "native_title" not in columns:
                self.db.execute("ALTER TABLE members ADD COLUMN native_title TEXT")

    def rows(self, sql, values=()):
        return [dict(x) for x in self.db.execute(sql, values)]

    def one(self, sql, *values):
        row = self.db.execute(sql, values).fetchone()
        return dict(row) if row else None

    def settings(self):
        return {row["key"]: row["value"] for row in self.rows("SELECT * FROM metadata")}

    def setting(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO metadata VALUES (?,?)", (key, value))

    def projects(self):
        return self.rows("SELECT * FROM projects ORDER BY name COLLATE NOCASE")

    def add_project(self, name, cwd):
        path = Path(cwd).expanduser().resolve(strict=True)
        if not path.is_dir():
            raise ValueError("工作目录必须是文件夹。")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO projects VALUES (?,?,?)", (uid(), name.strip() or path.name, str(path)))
        return self.one("SELECT * FROM projects WHERE cwd=?", str(path))["id"]

    def rooms(self, archived=False):
        return self.rows("""SELECT r.*, p.name AS project_name, p.cwd FROM rooms r JOIN projects p
            ON p.id=r.project WHERE r.archived=? ORDER BY r.created DESC, r.rowid DESC""", (archived,))

    def room(self, room):
        return self.one("""SELECT r.*, p.name AS project_name, p.cwd FROM rooms r JOIN projects p
            ON p.id=r.project WHERE r.id=?""", room)

    @staticmethod
    def _memory_column(scope):
        if scope not in ("project", "room"):
            raise ValueError("请指定项目或房间记忆。")
        return scope

    def memory_notes(self, scope, owner):
        column = self._memory_column(scope)
        return self.rows(f"SELECT * FROM memory_notes WHERE {column}=? ORDER BY updated DESC,id",
                         (owner,))

    def memory_for_room(self, room):
        return self.rows("""SELECT id,title,body,project,room FROM memory_notes
                         WHERE project=(SELECT project FROM rooms WHERE id=?) OR room=?
                            OR project=(SELECT parent FROM project_worktrees WHERE project=
                                       (SELECT project FROM rooms WHERE id=?))
                         ORDER BY updated DESC,id""", (room, room, room))

    def save_memory(self, scope, owner, title, body, *, note=None, revision=None):
        column = self._memory_column(scope)
        title, body = title.strip(), body.strip()
        if not title or len(title) > 100 or not body or len(body) > 2000:
            raise ValueError("请填写标题和正文。标题最多 100 字，正文最多 2000 字。")
        updated = datetime.now(timezone.utc).isoformat()
        with self.db:
            if note:
                result = self.db.execute(
                    f"UPDATE memory_notes SET title=?,body=?,updated=? WHERE id=? AND {column}=? AND updated=?",
                    (title, body, updated, note, owner, revision))
                if result.rowcount != 1:
                    raise ValueError("这条记忆已经变更，请刷新后再编辑。")
                return note
            if scope == "project" and not self.one("SELECT id FROM projects WHERE id=?", owner):
                raise ValueError("项目已不可用。")
            if scope == "room" and not self.room(owner):
                raise ValueError("房间已不可用。")
            note = uid()
            self.db.execute(f"INSERT INTO memory_notes(id,{column},title,body,updated) VALUES (?,?,?,?,?)",
                            (note, owner, title, body, updated))
            return note

    def delete_memory(self, scope, owner, note, revision):
        column = self._memory_column(scope)
        with self.db:
            result = self.db.execute(f"DELETE FROM memory_notes WHERE id=? AND {column}=? AND updated=?",
                                     (note, owner, revision))
            if result.rowcount != 1:
                raise ValueError("这条记忆已经变更，请刷新后再删除。")

    def project_checks(self, project):
        row = self.one("SELECT rules FROM project_checks WHERE project=?", project)
        if row:
            return json.loads(row["rules"])
        tree = self.one("SELECT parent FROM project_worktrees WHERE project=?", project)
        return self.project_checks(tree["parent"]) if tree else []

    def project_worktree(self, project):
        row = self.one("SELECT parent,record FROM project_worktrees WHERE project=?", project)
        return dict(json.loads(row["record"]), parent=row["parent"]) if row else None

    def add_worktree_room(self, source_room, tree):
        room = self.room(source_room)
        project = self.add_project(tree["name"], tree["target"])
        with self.db:
            self.db.execute("INSERT INTO project_worktrees VALUES (?,?,?)",
                            (project, room["project"], json.dumps(tree, ensure_ascii=False)))
        members = []
        for member in self.members(source_room):
            item = {k: member[k] for k in ("label", "provider", "model", "mode", "approval", "connection_mode",
                                            "native_preset")}
            members.append(item)
        return self.add_room(project, tree["name"], room["kind"], members)

    def set_project_checks(self, project, rules):
        from verify_plan import validate_rules
        validate_rules(rules)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO project_checks(project,rules) VALUES (?,?)",
                            (project, json.dumps(rules, ensure_ascii=False)))

    def project_setup_command(self, project):
        return self.settings().get(f"project-setup:{project}", "")

    def set_project_setup_command(self, project, command):
        if not isinstance(command, str) or len(command.strip()) > 1000:
            raise ValueError("初始化命令必须是字符串，且不超过 1000 个字符。")
        key = f"project-setup:{project}"
        value = command.strip()
        with self.db:
            if value:
                self.db.execute("INSERT OR REPLACE INTO metadata VALUES (?,?)", (key, value))
            else:
                self.db.execute("DELETE FROM metadata WHERE key=?", (key,))

    def _insert_member(self, room, value):
        member = uid()
        connection = value.get("connection_mode") or "headless"
        approval = value.get("approval") or permissions.default_approval(value["provider"], value["mode"])
        permissions.validate(value["provider"], value["mode"], approval, connection)
        self.db.execute(
            """INSERT INTO members(id,room,provider,label,model,mode,approval,connection_mode,
                   native_id,native_preset,workspace,native_title) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (member, room, value["provider"], value["label"], value["model"], value["mode"], approval,
             connection, value.get("native_id"), value.get("native_preset") or None,
             value.get("workspace") or None, value.get("native_title") or None),
        )
        if connection == "desktop" and value.get("native_id"):
            others = self.members_using_native(value["native_id"], member)
            if others:
                names = "、".join(f"{row['label']}（{row['room_name']}）" for row in others[:3])
                self._message(room, "房间", "notice",
                              f"{value['label']} 绑定的原生会话已被 {names} 使用，将共享上下文和执行队列。")
        return member

    def add_room(self, project, name, kind, members):
        if not name.strip() or not members or (kind == "direct" and len(members) != 1):
            raise ValueError("请填写会话名并选择成员。")
        room = uid()
        current = self.one("SELECT cwd FROM projects WHERE id=?", project)
        with self.db:
            self.db.execute("INSERT INTO rooms VALUES (?,?,?,?,?,0)", (room, project, name.strip(), kind, now()))
            for value in members:
                item = dict(value)
                if (item.get("connection_mode") or "headless") == "desktop" and not item.get("workspace"):
                    item["workspace"] = current["cwd"] if current else None
                self._insert_member(room, item)
        return room

    def members(self, room):
        return self.rows("SELECT * FROM members WHERE room=? AND attached=1 ORDER BY rowid", (room,))

    def member(self, member):
        return self.one("SELECT * FROM members WHERE id=?", member)

    def change_permissions(self, room, member_id, mode, approval, native_preset=None, model=None, binding=None):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            member = self.member(member_id)
            if not member or member["room"] != room or not member["attached"] or self.room(room)["archived"]:
                raise ValueError("请在使用中的会话里选择当前成员。")
            previous = member["connection_mode"]
            connection = (binding or {}).get("connection_mode", previous)
            permissions.validate(member["provider"], mode, approval, connection)
            preset = (native_preset or None) if connection == "desktop" else None
            next_model = member["model"] if model is None else model
            native = (member["native_id"], member["workspace"], member["native_title"])
            if binding and connection == "desktop":
                native = (binding.get("native_id"), binding.get("workspace"), binding.get("native_title"))
            elif connection != previous:
                native = (None, None, None)
            values = (mode, approval, preset, next_model, connection, *native)
            keys = ("mode", "approval", "native_preset", "model", "connection_mode", "native_id", "workspace", "native_title")
            if values == tuple(member[k] for k in keys):
                return
            if self.one("SELECT id FROM runs WHERE member=? AND state IN ('queued','running')", member_id):
                raise ValueError("这位成员还有执行中或排队的任务。请先等任务完成，或停止后再修改权限。")
            self.db.execute("""UPDATE members SET mode=?,approval=?,native_preset=?,model=?,connection_mode=?,
                            native_id=?,workspace=?,native_title=?,seen=? WHERE id=?""",
                            (*values, member["seen"] if native[0] == member["native_id"] else 0, member_id))
            summary = permissions.describe(mode, approval)
            if connection == "desktop":
                summary = f"DSH Desktop · {native[2] or native[0] or '新会话'} · {preset or '跟随原生会话'}"
            self._message(room, "房间", "notice", f"{member['label']} 已更新设置 · {summary}")

    def set_native_binding(self, member_id, native_id, workspace=None, title=None):
        """Attach one member to a native session, or detach it with native_id=None."""
        if self.one("SELECT id FROM runs WHERE member=? AND state IN ('queued','running')", member_id):
            raise ValueError("请先停止该成员的任务，再更换原生会话。")
        with self.db:
            self.db.execute("UPDATE members SET native_id=?, workspace=?, native_title=? WHERE id=?",
                            (native_id, workspace, title, member_id))
            info = self.member(member_id)
            if info:
                label = title or (native_id or "新的原生会话")
                self._message(info["room"], "房间", "notice", f"{info['label']} 已绑定到 {label}。")

    def set_native_title(self, member_id, title):
        with self.db:
            self.db.execute("UPDATE members SET native_title=? WHERE id=?", (title or None, member_id))

    def members_using_native(self, native_id, exclude=None):
        if not native_id:
            return []
        sql = """SELECT m.*, r.name AS room_name FROM members m JOIN rooms r ON r.id=m.room
            WHERE m.native_id=? AND m.attached=1 AND r.archived=0"""
        if exclude:
            return self.rows(sql + " AND m.id<>? ORDER BY m.rowid", (native_id, exclude))
        return self.rows(sql + " ORDER BY m.rowid", (native_id,))

    def add_member(self, room, value):
        current = self.room(room)
        if not current or current["kind"] != "room" or current["archived"]:
            raise ValueError("只能向使用中的房间添加成员。")
        if any(m["label"].casefold() == value["label"].casefold() for m in self.members(room)):
            raise ValueError("房间里已有同名成员。")
        item = dict(value)
        if (item.get("connection_mode") or "headless") == "desktop" and not item.get("workspace"):
            item["workspace"] = current["cwd"]
        with self.db:
            member = self._insert_member(room, item)
            self._message(room, "房间", "notice", f"{value['label']} 加入房间")
        return member

    def remove_member(self, room, member):
        if not any(x["id"] == member for x in self.members(room)):
            raise ValueError("该成员不在房间中。")
        if len(self.members(room)) < 2:
            raise ValueError("房间至少保留一位成员。")
        if self.one("""SELECT id FROM runs WHERE room=? AND (member=? OR handoff=?)
            AND state IN ('queued','running')""", room, member, member):
            raise ValueError("请先等待或停止该成员的任务。")
        with self.db:
            self.db.execute("UPDATE members SET attached=0 WHERE id=? AND room=?", (member, room))
            self._message(room, "房间", "notice", f"{self.member(member)['label']} 已移出房间")

    def archive(self, room, value):
        if self.one("SELECT id FROM runs WHERE room=? AND state IN ('queued','running')", room):
            raise ValueError("请先等待或停止该会话中的任务。")
        with self.db:
            self.db.execute("UPDATE rooms SET archived=? WHERE id=?", (value, room))

    def delete_room(self, room):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.room(room):
                raise ValueError("该会话已不存在。")
            if self.active_runs(room):
                raise ValueError("请先等待或停止该会话中的任务。")
            self.db.execute("""DELETE FROM metadata WHERE key IN (
                SELECT 'dispatch-limit:' || id FROM messages WHERE room=? AND kind='plan'
            ) OR (value=? AND (key IN ('active_room','workbuddy_history_room') OR key LIKE 'legacy:%'))""",
                            (room, room))
            for table in ("external_history", "plan_recovery", "memory_notes", "runs"):
                self.db.execute(f"DELETE FROM {table} WHERE room=?", (room,))
            self.db.execute("""UPDATE messages SET quote=NULL WHERE room<>?
                AND quote IN (SELECT id FROM messages WHERE room=?)""", (room, room))
            self.db.execute("DELETE FROM messages WHERE room=?", (room,))
            self.db.execute("DELETE FROM members WHERE room=?", (room,))
            self.db.execute("DELETE FROM rooms WHERE id=?", (room,))

    def messages(self, room, before=None, limit=160):
        if before is None:
            result = self.rows("SELECT * FROM messages WHERE room=? ORDER BY id DESC LIMIT ?", (room, limit))
        else:
            result = self.rows("SELECT * FROM messages WHERE room=? AND id<? ORDER BY id DESC LIMIT ?", (room, before, limit))
        return list(reversed(result))

    def message(self, message):
        return self.one("SELECT * FROM messages WHERE id=?", message)

    def _message(self, room, author, kind, text, quote=None, detail=None):
        return self.db.execute(
            "INSERT INTO messages(room,author,kind,body,created,quote,meta) VALUES (?,?,?,?,?,?,?)",
            (room, author, kind, text, now(), quote, json.dumps(detail or {}, ensure_ascii=False)),
        ).lastrowid

    def record_history(self, room, author, kind, text, detail=None):
        """Record a message produced outside an Agent Desk run (for example in DSH Desktop)."""
        with self.db:
            return self._message(room, author, kind, text, None, detail)

    def mark_seen(self, member_id, message_id):
        """Advance a member's room cursor without starting a run."""
        with self.db:
            self.db.execute("UPDATE members SET seen=max(seen,?) WHERE id=?", (message_id, member_id))

    def post(self, room, text, recipients, handoff=None, quote=None, collaborate=False, lead=False, reviewer=None,
             isolate=False):
        names = {m["id"]: m["label"] for m in self.members(room)}
        recipients = list(dict.fromkeys(recipients))
        current = self.room(room)
        if not current or current["archived"]:
            raise ValueError("请打开一个使用中的会话。")
        if not text.strip() or len(text) > 30000 or not recipients or any(x not in names for x in recipients):
            raise ValueError("请选择收件人并输入消息，单条最多 30,000 字符。")
        if lead and (len(recipients) != 1 or handoff or collaborate or (reviewer and reviewer not in names.values())):
            raise ValueError("请选择一名负责人和有效的验收人。")
        if collaborate and not handoff:
            raise ValueError("自动协作需要指定一位复核成员。")
        if handoff and (len(recipients) != 1 or handoff in recipients or handoff not in names):
            raise ValueError("自动交接需要一位执行人和另一位接收人。")
        if quote and (not self.message(quote) or self.message(quote)["room"] != room):
            raise ValueError("只能引用同一房间的消息。")
        if isolate and not lead:
            raise ValueError("请先启用负责人模式。")
        isolation = plan_worktrees.configure(current["cwd"]) if isolate else None
        if isolation:
            setup = self.project_setup_command(current["project"])
            if setup:
                isolation["setup_command"] = setup
        with self.db:
            meta = {"to": [names[x] for x in recipients], "collaborate": collaborate}
            if isolation:
                meta["isolation"] = isolation
            if lead:
                meta.update(roster=list(names), reviewer=reviewer, checks=self.project_checks(current["project"]),
                            limit=self.dispatch_limits(current["project"]))
            message = self._message(room, "你", "plan" if lead else "user", text.strip(), quote, meta)
            ids = [self._queue(room, m, message, handoff) for m in recipients]
        return message, ids

    def start_discussion(self, room, text, first):
        current = self.room(room)
        participants = {m["id"]: m["label"] for m in self.members(room)}
        if not current or current["archived"] or len(participants)<2 or first not in participants:
            raise ValueError("请在有至少两位成员的房间发起讨论。")
        text = text.strip()
        if not 0 < len(text) <= 4000:
            raise ValueError("请输入讨论题目，最多 4000 字。")
        with self.db:
            note = self._message(room, "你", "discussion", text, None,
                                 {"turn": 1, "roster": list(participants), "to": [participants[first]]})
            self._queue(room, first, note)
        return note

    def _queue(self, room, member, message, handoff=None):
        run = uid()
        self.db.execute("INSERT INTO runs(id,room,member,message,state,handoff) VALUES (?,?,?,?,'queued',?)",
                        (run, room, member, message, handoff))
        return run

    def run(self, run):
        row = self.one("SELECT * FROM runs WHERE id=?", run)
        if row:
            row["detail"] = json.loads(row["detail"])
        return row

    def plan_leader(self, plan):
        """The member of the run that produced a plan message, resolved from runs.

        Recovery never trusts a client-supplied leader: it is always looked up
        from the database record of the original plan run.
        """
        row = self.one("SELECT member FROM runs WHERE message=? ORDER BY rowid LIMIT 1", plan)
        return self.member(row["member"]) if row else None

    def queued(self):
        return [r["id"] for r in self.rows("SELECT id FROM runs WHERE state='queued' ORDER BY rowid")]

    def active_runs(self, room):
        return self.rows("""SELECT r.id,r.state,r.member,m.label,m.mode FROM runs r JOIN members m ON m.id=r.member
            WHERE r.room=? AND r.state IN ('queued','running') ORDER BY r.rowid""", (room,))

    def start(self, run):
        r = self.run(run)
        with self.db:
            if not self.db.execute("UPDATE runs SET state='running' WHERE id=? AND state='queued'", (run,)).rowcount:
                return False
            message = self._message(r["room"], self.member(r["member"])["label"], "reply", "", r["message"], {"run": run})
            self.db.execute("UPDATE runs SET reply=? WHERE id=?", (message, run))
        return True

    def update_run(self, run, *, text=None, detail=None, native=None, turn=None, seen=None):
        r = self.run(run)
        if not r or r["state"] != "running":
            return
        with self.db:
            if text is not None:
                self.db.execute("UPDATE messages SET body=? WHERE id=?", (text, r["reply"]))
            if detail is not None:
                self.db.execute("UPDATE runs SET detail=? WHERE id=?", (json.dumps(detail, ensure_ascii=False), run))
            if native:
                self.db.execute("UPDATE members SET native_id=? WHERE id=?", (native, r["member"]))
            if turn is not None:
                self.db.execute("UPDATE runs SET native_turn=? WHERE id=?", (str(turn), run))
            if seen is not None:
                self.db.execute("UPDATE members SET seen=max(seen,?) WHERE id=?", (seen, r["member"]))

    def finish(self, run, state, error=None):
        r = self.run(run)
        if not r or r["state"] not in ("queued", "running"):
            return
        with self.db:
            self.db.execute("UPDATE runs SET state=?,error=? WHERE id=?", (state, error, run))
            r["state"], r["error"] = state, error
            if error and r["reply"] is None:
                self._message(r["room"], "房间", "notice", error, r["message"])
            task = self.message(r["message"])
            meta = json.loads(task["meta"])
            if task["kind"] in managed.KINDS:
                root = self.message(meta["root"]) if task["kind"] != "plan" and meta.get("root") else None
                if root and state == "interrupted" and "batch" not in json.loads(root["meta"]):
                    self._message(r["room"], "房间", "notice", "负责人任务中断，未完成验收。", root["id"])
                    return
                try:
                    managed.advance(self, r, task, meta)
                except ValueError as exc:
                    self.db.execute("UPDATE runs SET state='failed',error=? WHERE id=?", (str(exc), run))
                    self._message(r["room"], "房间", "notice", str(exc), task["id"])
                    if task["kind"] in managed.FOLLOWUP:
                        managed.failure(self, r, task, meta)
                return
            if task["kind"] == "discussion":
                discussion.advance(self, r, task, meta)
                return
            if state != "completed":
                return
            if r["handoff"]:
                self._handoff(r, self.member(r["handoff"]), meta.get("collaborate", False))
            elif task["kind"] == "handoff" and meta.get("collaborate"):
                self._return_feedback(r, meta)

    def _return_feedback(self, review, meta):
        feedback = self.message(review["reply"])["body"].strip()
        if not feedback.endswith("【请修订】"):
            return
        source = self.run(meta["source_run"])
        owner = self.member(source["member"])
        room = review["room"]
        if not owner["attached"] or self.one(
            "SELECT id FROM messages WHERE room=? AND kind='user' AND id>?", room, source["message"]
        ):
            self._message(room, "房间", "notice", "成员或任务已变更，自动修订已结束。")
            return
        message = self._message(room, "协作", "revision",
            f"复核提出问题，交回 {owner['label']} 修订一次，再做最终复核。",
            review["reply"], {"original": source["message"], "feedback": review["reply"]})
        self._queue(room, owner["id"], message, review["member"])

    def _handoff(self, source_run, recipient, collaborate=False):
        if not recipient or not recipient["attached"] or recipient["room"] != source_run["room"]:
            raise ValueError("接收人必须在同一房间里。")
        source = self.member(source_run["member"])
        if recipient["id"] == source["id"]:
            raise ValueError("请选择另一位成员复核。")
        message = self._message(source_run["room"], "交接", "handoff",
            f"{source['label']} 已提交执行结果，交给 {recipient['label']} 复核。", source_run["reply"],
            {"source_run": source_run["id"], "collaborate": collaborate})
        self._queue(source_run["room"], recipient["id"], message)

    def handoff(self, source, recipient):
        run = self.run(source)
        if not run or run["state"] != "completed" or self.room(run["room"])["archived"]:
            raise ValueError("只能交接使用中房间里已完成的回合。")
        with self.db:
            self._handoff(run, self.member(recipient))

    def interrupt_unfinished(self):
        self.checkpoint()
        with self.db:
            managed.stop_open_plans(self)
        for r in self.rows("SELECT id FROM runs WHERE state IN ('queued','running')"):
            self.finish(r["id"], "interrupted", "上次应用退出，任务已标记为中断。请核对工作区再决定是否重试。")

    def checkpoint(self, room=None):
        with self.db:
            return plan_resume.capture(self, room)

    def dispatch_limits(self, project, root=None):
        settings = self.settings()
        key = f"dispatch-limit:{root}" if root else f"project-limit:{project}"
        if key in settings:
            return json.loads(settings[key])
        plan = self.message(root) if root else None
        return json.loads(plan["meta"]).get("limit", {}) if plan else {}

    def set_dispatch_limits(self, room, rounds, tokens, root=None):
        current = self.room(room)
        plan = self.message(root) if root is not None else None
        if not current or (root is not None and (not plan or plan["kind"] != "plan" or plan["room"] != room)):
            raise ValueError("请选择当前房间的负责人计划。")
        if type(rounds) is not int or type(tokens) is not int or not 0 <= rounds <= 1000 or not 0 <= tokens <= 1000000000:
            raise ValueError("回合上限允许 0–1000，Token 上限允许 0–10 亿。0 表示不限。")
        key = f"dispatch-limit:{root}" if root else f"project-limit:{current['project']}"
        self.setting(key, json.dumps({"rounds": rounds, "tokens": tokens}))

    def plan_dispatch_count(self, root):
        from usage_stats import summary
        rows = self.rows("""SELECT r.detail FROM runs r JOIN messages m ON m.id=r.message
            WHERE r.reply IS NOT NULL AND m.kind NOT IN ('verify','task_verify') AND
              (m.id=? OR (json_valid(m.meta) AND json_extract(m.meta,'$.root')=?))""", (root, root))
        return summary([json.loads(r["detail"]).get("usage", {}) for r in rows])

    def room_usage(self, room):
        from usage_stats import summary
        rows = self.rows("SELECT detail FROM runs WHERE room=? AND state NOT IN ('queued','running')", (room,))
        return summary([json.loads(r["detail"]).get("usage", {}) for r in rows])

    def saved_plans(self, room):
        return self.rows("""SELECT c.root,c.saved,c.runs,m.body AS goal
            FROM plan_recovery c JOIN messages m ON c.root=m.id WHERE c.room=? ORDER BY c.saved DESC""", (room,))

    def recover_plan(self, root, allow_running=False):
        with self.db:
            return plan_resume.restore(self, root, allow_running)

    def reset_member_session(self, member):
        if self.one("SELECT id FROM runs WHERE member=? AND state IN ('queued','running')", member):
            raise ValueError("请先停止该成员的任务。")
        with self.db:
            self.db.execute("UPDATE members SET native_id=NULL, native_title=NULL, seen=0 WHERE id=?", (member,))
            info = self.member(member)
            self._message(info["room"], "房间", "notice", f"{info['label']} 将在下次发言时创建新的原生会话。")

    def import_legacy(self, project, filename):
        source = Path(filename)
        with source.open("rb") as stream:
            raw = stream.read(10_000_001)
        if len(raw) > 10_000_000:
            raise ValueError("旧房间文件超过 10 MB。")
        key = "legacy:" + hashlib.sha256(raw).hexdigest()
        previous = self.settings().get(key)
        if previous:
            return previous
        data = json.loads(raw.decode("utf-8-sig"))
        items = data.get("messages") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise ValueError("这个文件不是旧版房间的 state.json。")
        room = uid()
        with self.db:
            self.db.execute("INSERT INTO rooms VALUES (?,?,?,?,?,0)",
                            (room, project, "旧三方房间", "room", now()))
            self._insert_member(room, {"provider": "codex", "label": "Codex", "model": "", "mode": "read-only"})
            self._insert_member(room, {"provider": "deepseek", "label": "DeepSeek", "model": "", "mode": "read-only"})
            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get("text"), str):
                    continue
                who = ("Codex" if item.get("role") == "codex" else
                       "DeepSeek" if item.get("role") == "deepseek" or item.get("from") == "agent" else
                       "房间" if item.get("role") == "system" else "你")
                msg = self._message(room, who, "notice" if who == "房间" else "history", item["text"])
                if isinstance(item.get("at"), (int, float)):
                    try:
                        timestamp = datetime.fromtimestamp(item["at"] / 1000, timezone.utc).isoformat(timespec="seconds")
                    except (ValueError, OSError, OverflowError):
                        continue
                    self.db.execute("UPDATE messages SET created=? WHERE id=?", (timestamp, msg))
            self.db.execute("INSERT INTO metadata VALUES (?,?)", (key, room))
        return room

    def close(self):
        self.db.close()
