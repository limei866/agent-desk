"""Local acceptance tests for room behavior and adapter integration contracts."""

import http.server
import importlib.machinery
import importlib.util
import json
import os
import queue
import tempfile
import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
from urllib.parse import urlparse

from unittest.mock import patch

import bridge
from agents import Codex, Control, DeepSeek, DeepSeekDesktop, WorkBuddy
from engine import Engine
from store import Store


CODEX = {"provider": "codex", "label": "Codex", "model": "test-model", "mode": "workspace-write"}
DSH = {"provider": "deepseek", "label": "DeepSeek", "model": "", "mode": "read-only"}
DESKTOP = {"provider": "deepseek", "label": "DeepSeek Desktop", "model": "", "mode": "workspace-write",
           "approval": "on-request", "connection_mode": "desktop", "native_preset": "workspace-write"}


class FakeBridge:
    """A loopback stand-in for the Desktop bridge plugin used by adapter tests."""

    def __init__(self, work):
        self.work = Path(work)
        self.token = "t" * 32
        self.sessions = [{
            "id": "session-native", "title": "Existing native session", "cwd": str(self.work),
            "running": False, "blank": False, "updatedAt": int(time.time() * 1000),
            "preset": "workspace-write", "model": {"provider": "deepseek-account", "model": "deepseek-flash"},
            "agentPreset": "standard",
        }]
        self.catalog = {
            "options": [
                {"value": "read-only", "name": "read-only", "sandbox": "read-only", "approval": "never"},
                {"value": "workspace-write", "name": "workspace-write", "sandbox": "workspace-write", "approval": "ask"},
                {"value": "danger-full-access", "name": "danger-full-access", "sandbox": "danger-full-access", "approval": "never"},
            ],
            "defaultPreset": "workspace-write",
        }
        self.current = {"preset": "workspace-write", "sandbox": "workspace-write", "approval": "ask",
                        "model": {"provider": "deepseek-account", "model": "deepseek-flash"}, "title": "Existing native session"}
        self.events = queue.Queue()
        self.stop = threading.Event()
        self.prompt = None
        self.approval_gate = threading.Event()
        self.approval = None
        self.permission_changes = []
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self.handler())
        self.server.bridge = self
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return "http://127.0.0.1:%d" % self.server.server_address[1]

    def write_state(self, path):
        Path(path).write_text(json.dumps({"protocol": 1, "url": self.url, "token": self.token}), encoding="utf-8")

    def sandbox_of(self, name):
        for option in self.catalog["options"]:
            if option["value"] == name:
                return option
        return None

    def handler(bridge_self):
        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def auth(self):
                if self.headers.get("Authorization") != "Bearer " + bridge_self.token:
                    self.reply(401, {"ok": False, "error": {"code": "unauthorized", "message": "no"}})
                    return False
                return True

            def reply(self, status, value):
                body = json.dumps(value, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if not self.auth():
                    return
                path = urlparse(self.path).path
                if path == "/agent-desk/health":
                    self.reply(200, {"ok": True, "protocol": 1, "plugin": {"version": "test"}})
                elif path == "/agent-desk/sessions":
                    self.reply(200, {"ok": True, "sessions": bridge_self.sessions, "catalog": bridge_self.catalog})
                elif path == "/agent-desk/permissions":
                    self.reply(200, {"ok": True, "archived": False, "catalog": bridge_self.catalog,
                                     "current": bridge_self.current})
                elif path == "/agent-desk/history":
                    self.reply(200, {"ok": True, "cursor": 0, "events": []})
                elif path == "/agent-desk/approvals":
                    self.reply(200, {"ok": True, "approvals": []})
                elif path == "/agent-desk/events":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    opening = {"type": "hello", "protocol": 1}
                    self.wfile.write(("data: " + json.dumps(opening) + "\n\n").encode("utf-8"))
                    self.wfile.flush()
                    while not bridge_self.stop.is_set():
                        try:
                            event = bridge_self.events.get(timeout=0.2)
                        except queue.Empty:
                            continue
                        if event is None:
                            break
                        try:
                            self.wfile.write(("data: " + json.dumps(event, ensure_ascii=False) + "\n\n").encode("utf-8"))
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError):
                            return
                    return
                else:
                    self.reply(404, {"ok": False})

            def do_POST(self):
                if not self.auth():
                    return
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                path = urlparse(self.path).path
                if path == "/agent-desk/watch":
                    self.reply(200, {"ok": True, "watching": True})
                elif path == "/agent-desk/prompt":
                    bridge_self.prompt = body
                    threading.Thread(target=bridge_self.play, args=(body,), daemon=True).start()
                    self.reply(200, {"ok": True, "accepted": True, "requestId": body.get("requestId")})
                elif path == "/agent-desk/permissions":
                    option = bridge_self.sandbox_of(body.get("preset"))
                    if option is None:
                        self.reply(400, {"ok": False, "error": {"code": "gateway/bad-request", "message": "unknown"}})
                        return
                    bridge_self.permission_changes.append(body.get("preset"))
                    bridge_self.current = {"preset": option["value"], "sandbox": option["sandbox"],
                                           "approval": option["approval"], "title": bridge_self.current.get("title"),
                                           "model": bridge_self.current.get("model")}
                    self.reply(200, {"ok": True, "requested": option["value"], "applied": option["value"],
                                     "verified": True, "effective": bridge_self.current})
                elif path == "/agent-desk/model":
                    self.reply(200, {"ok": True, "selected": {"provider": body.get("provider"), "model": body.get("model")}})
                elif path == "/agent-desk/approval":
                    bridge_self.approval = body
                    bridge_self.approval_gate.set()
                    self.reply(200, {"ok": True, "resolved": True})
                elif path == "/agent-desk/cancel":
                    bridge_self.events.put({"type": "turn_cancelled", "seq": 99, "reason": "aborted"})
                    self.reply(200, {"ok": True, "accepted": True})
                else:
                    self.reply(404, {"ok": False})

        return Handler

    def play(self, body):
        put = self.events.put
        put({"type": "hello", "sessionId": body["sessionId"]})
        put({"type": "message_received", "sessionId": body["sessionId"], "seq": 1,
             "requestId": body.get("requestId"), "text": body.get("text"), "origin": "bridge"})
        put({"type": "turn_started", "sessionId": body["sessionId"], "seq": 2, "turn": 1})
        put({"type": "stream_started", "sessionId": body["sessionId"], "attemptId": "attempt-1", "turn": 1, "step": 1})
        put({"type": "text_delta", "sessionId": body["sessionId"], "attemptId": "attempt-1", "index": 1, "text": "Hello "})
        put({"type": "text_delta", "sessionId": body["sessionId"], "attemptId": "attempt-1", "index": 2, "text": "bridge"})
        put({"type": "assistant_text", "sessionId": body["sessionId"], "seq": 3, "attemptId": "attempt-1",
             "text": "Hello bridge"})
        put({"type": "tool_started", "sessionId": body["sessionId"], "seq": 4, "callId": "call-1",
             "name": "write", "command": None, "toolArguments": {"file_path": str(self.work / "proof.txt")}})
        put({"type": "approval_requested", "sessionId": body["sessionId"], "approvalId": "approval-1",
             "auditId": "audit-1", "callId": "call-1", "decidable": True, "toolName": "write",
             "reason": "outside the workspace", "command": None})
        self.approval_gate.wait(5)
        put({"type": "approval_resolved", "sessionId": body["sessionId"], "approvalId": "approval-1",
             "auditId": "audit-1", "callId": "call-1", "outcome": "allowed-once", "source": "agent-desk"})
        (self.work / "proof.txt").write_text("WRITTEN", encoding="utf-8")
        put({"type": "tool_completed", "sessionId": body["sessionId"], "seq": 5, "callId": "call-1",
             "output": "created", "isError": False, "exit": None,
             "meta": {"path": str(self.work / "proof.txt"), "operation": "create"}})
        put({"type": "assistant_text", "sessionId": body["sessionId"], "seq": 6, "attemptId": "attempt-1",
             "text": "最终回复：文件已写入。"})
        put({"type": "turn_completed", "sessionId": body["sessionId"], "seq": 7, "reason": "completed"})

    def close(self):
        self.stop.set()
        self.events.put(None)
        self.server.shutdown()
        self.server.server_close()


class TestProvider:
    def __init__(self):
        self.calls = []

    def run(self, job, emit, control):
        ident = job["native_id"] or f'native-{job["run_id"]}'
        self.calls.append(job)
        emit("session", ident)
        emit("accepted", "turn-001")
        if "执行验证任务" in job["prompt"] and "任务交接证据" not in job["prompt"]:
            project = Path(job["cwd"])
            (project / "proof.txt").write_text("TEST-742", encoding="utf-8")
            emit("diff", "diff --git a/proof.txt b/proof.txt\n+TEST-742")
            emit("command", {"id": "test1", "name": "mock-test", "exit": 0, "output": "1 passed"})
            emit("text", "已修改并测试。")
        else:
            emit("text", "已收到。")


class DeskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.store = Store(self.path / "test.sqlite")
        self.project = self.store.add_project("Project", self.path)
        self.test_codex = TestProvider()
        self.test_dsh = TestProvider()
        self.engine = Engine(self.store, {"codex": self.test_codex, "deepseek": self.test_dsh})

    def tearDown(self):
        self.store.close()

    def finished(self):
        for _ in range(150):
            self.engine.tick()
            if not self.engine.tasks and not self.store.queued():
                return
            time.sleep(.025)
        self.fail("Test runs did not settle")

    def test_lead_mode_plans_before_work_and_respects_reviewer(self):
        room = self.store.add_room(self.project, "Team", "room", [CODEX, DSH])
        owner, other = self.store.members(room)
        plan = {"tasks": [{"member": "DeepSeek", "task": "calculate 2+3"},
                          {"member": "Codex", "task": "calculate 3+4"}],
                "reviewer": "DeepSeek", "criteria": "check answers"}
        def execute(job, emit, control):
            self.test_codex.calls.append(job)
            if len(self.test_codex.calls) == 1:
                emit("text", json.dumps(plan))
            elif job["review"]:
                emit("text", "【验收通过】")
            else:
                emit("text", "7")

        self.test_codex.run = execute
        self.store.post(room, "Two questions", [owner["id"]], lead=True, reviewer="Codex")
        self.engine.paused_rooms.add(room)
        self.engine.tick()
        self.assertEqual(len(self.store.queued()), 1)
        self.engine.paused_rooms.clear()
        self.finished()
        self.assertEqual([j["mode"] for j in self.test_codex.calls], ["read-only", "workspace-write", "read-only"])
        self.assertIn("calculate 2+3", self.test_dsh.calls[0]["prompt"])
        self.assertIn("已收到", self.test_codex.calls[-1]["prompt"])
        self.assertIn("验收通过", self.store.messages(room)[-1]["body"])

    def test_invalid_plan_never_partially_dispatches(self):
        room = self.store.add_room(self.project, "Invalid", "room", [CODEX, DSH])
        owner, other = self.store.members(room)
        _, (run,) = self.store.post(room, "Do work", [owner["id"]], lead=True)
        self.store.start(run)
        plan = {"tasks": [{"member": "DeepSeek", "task": "first"}, {"member": "Unknown", "task": "second"}],
                "reviewer": "Codex", "criteria": "match"}
        self.store.update_run(run, text=json.dumps(plan))
        self.store.finish(run, "completed")
        self.assertEqual(self.store.run(run)["state"], "failed")
        self.assertEqual(self.store.queued(), [])

    def test_lead_revision_bounded_and_keeps_evidence(self):
        room = self.store.add_room(self.project, "Correction", "room", [CODEX, DSH])
        owner, other = self.store.members(room)
        plan = {"tasks": [{"member": "Codex", "task": "draft"}], "reviewer": "DeepSeek", "criteria": "done"}
        self.store.post(room, "Draft", [owner["id"]], lead=True)
        for text in (json.dumps(plan), "v1", "fix\n【未通过】", "v2", "again\n【未通过】"):
            run, = self.store.queued()
            self.store.start(run)
            if text.startswith("again"):
                prompt, _ = self.engine.build_prompt(self.store.run(run), other)
                self.assertIn("v1", prompt)
                self.assertIn("v2", prompt)
            self.store.update_run(run, text=text)
            self.store.finish(run, "completed")
        report, = self.store.queued()
        self.store.start(report)
        run = self.store.run(report)
        self.assertEqual(run["member"], owner["id"])
        self.assertEqual(self.store.message(run["message"])["kind"], "report")
        prompt, _ = self.engine.build_prompt(run, owner)
        self.assertIn("again", prompt)
        self.store.update_run(report, text="验收未通过")
        self.store.finish(report, "completed")
        self.assertEqual(self.store.queued(), [])

    def test_workbuddy_resume_write_and_failed_result(self):
        job = dict(cwd=str(self.path), mode="workspace-write", native_id="wb-id", run_id="turn", prompt="test")
        (self.path / "proof.txt").write_text("OK", encoding="utf8")
        with patch("agents.workbuddy_command", return_value=["node", "cli"]), patch("agents.Process") as spawn:
            proc = spawn.return_value
            proc.events = queue.Queue()
            for event in [
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "a", "name": "Write",
                    "input": {"file_path": "proof.txt", "content": "OK"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "a",
                    "content": "Successfully created and wrote to new file: proof.txt"}]}},
                {"type": "result", "session_id": "wb-id", "subtype": "success", "result": "done"},
            ]:
                proc.events.put(event)
            events = {}
            WorkBuddy.run(job, events.__setitem__, Control())
            self.assertIn("--resume", spawn.call_args.args[0])
            self.assertEqual(events["session"], "wb-id")
            self.assertIn("+OK", events["files"][0]["diff"])
            proc.events.put({"type": "result", "is_error": True, "errors": ["Authentication required"]})
            with self.assertRaisesRegex(RuntimeError, "登录"):
                WorkBuddy.run(dict(job, review=True), events.__setitem__, Control())
            args = spawn.call_args.args[0]
            self.assertEqual(args[args.index("--tools") + 1], "")

    def test_persist_isolate_resume_and_archive(self):
        a = self.store.add_room(self.project, "Room A", "room", [CODEX, DSH])
        b = self.store.add_room(self.project, "Room B", "room", [CODEX, DSH])
        a_c, a_d = self.store.members(a)
        b_c, b_d = self.store.members(b)
        self.store.post(a, "ROOM A SECRET", [a_c["id"], a_d["id"]])
        self.store.post(b, "ROOM B SECRET", [b_c["id"], b_d["id"]])
        self.finished()
        self.assertEqual(len(self.store.messages(a)), 3)
        self.assertEqual(len(self.store.messages(b)), 3)
        self.assertNotEqual(self.store.member(a_d["id"])["native_id"], self.store.member(b_d["id"])["native_id"])
        self.assertNotIn("ROOM B SECRET", self.test_dsh.calls[0]["prompt"])
        self.assertNotIn("ROOM A SECRET", self.test_dsh.calls[1]["prompt"])
        self.store.archive(b, True)
        self.store.close()
        self.store = Store(self.path / "test.sqlite")
        self.engine = Engine(self.store, self.engine.adapters)
        self.assertEqual(self.store.rooms(True)[0]["id"], b)
        self.store.archive(b, False)
        self.assertEqual(len(self.store.rooms()), 2)
        original = self.store.member(a_d["id"])["native_id"]
        self.store.post(a, "Continue", [a_d["id"]])
        self.finished()
        self.assertEqual(self.test_dsh.calls[-1]["native_id"], original)
        self.assertNotIn("ROOM B SECRET", self.test_dsh.calls[-1]["prompt"])

    def test_handoff_carries_changes_and_runs_read_only(self):
        room = self.store.add_room(self.project, "Delivery", "room", [CODEX, dict(CODEX, label="Reviewer", mode="danger-full-access", approval="untrusted")])
        owner, reviewer = self.store.members(room)
        self.store.post(room, "先执行验证任务", [owner["id"]], reviewer["id"])
        self.finished()
        self.assertEqual((self.path / "proof.txt").read_text(), "TEST-742")
        self.assertEqual(len(self.test_codex.calls), 2)
        review = self.test_codex.calls[-1]
        self.assertEqual(review["mode"], "read-only")
        self.assertEqual(review["approval"], "never")
        self.assertEqual(self.store.member(reviewer["id"])["mode"], "danger-full-access")
        self.assertIn("+TEST-742", review["prompt"])
        self.assertIn("1 passed", review["prompt"])
        self.assertEqual([m["kind"] for m in self.store.messages(room)], ["user", "reply", "handoff", "reply"])

    def test_permissions_persist_per_member_and_resume(self):
        room = self.store.add_room(self.project, "A", "room", [CODEX, DSH])
        other = self.store.add_room(self.project, "B", "direct", [CODEX])
        codex, deep = [m["id"] for m in self.store.members(room)]
        _, (first,) = self.store.post(room, "First", [codex])
        with self.assertRaises(ValueError):
            self.store.change_permissions(room, codex, "danger-full-access", "never")
        self.finished()
        original = self.store.member(codex)["native_id"]
        self.store.change_permissions(room, codex, "danger-full-access", "untrusted")
        self.store.change_permissions(room, deep, "workspace-write", "never")
        with self.assertRaises(ValueError):
            self.store.change_permissions(room, deep, "read-only", "on-request")
        with self.assertRaises(ValueError):
            self.store.change_permissions(other, codex, "read-only", "never")
        self.store.close()
        self.store = Store(self.path / "test.sqlite")
        self.engine = Engine(self.store, self.engine.adapters)
        self.assertEqual(self.store.members(other)[0]["mode"], "workspace-write")
        self.assertEqual(self.store.run(first)["detail"]["mode"], "workspace-write")
        self.store.post(room, "Continue", [codex, deep])
        self.engine.dispatch()
        self.assertEqual(len(self.engine.tasks), 1)
        with self.assertRaises(ValueError):
            self.store.change_permissions(room, codex, "read-only", "never")
        self.finished()
        job = self.test_codex.calls[-1]
        self.assertEqual((job["native_id"], job["mode"], job["approval"]), (original, "danger-full-access", "untrusted"))
        self.assertEqual(self.test_dsh.calls[-1]["mode"], "workspace-write")
        self.assertEqual(len([m for m in self.store.messages(room) if m["kind"] == "notice"]), 2)

    def test_migrate_old_members(self):
        room = self.store.add_room(self.project, "Old", "room", [CODEX, DSH])
        self.store.post(room, "Original", [self.store.members(room)[0]["id"]])
        self.finished()
        original = self.store.members(room)[0]["native_id"]
        with self.store.db:
            self.store.db.execute("ALTER TABLE members DROP COLUMN approval")
        self.store.close()
        self.store = Store(self.path / "test.sqlite")
        codex, deep = self.store.members(room)
        self.assertEqual((codex["approval"], deep["approval"]), ("on-request", "never"))
        self.assertTrue(list(self.path.glob("test.sqlite.before-upgrade-*.bak")))
        self.assertEqual(codex["native_id"], original)
        self.assertEqual(self.store.messages(room)[0]["body"], "Original")

    def test_native_permission_arguments(self):
        job = dict(cwd=str(self.path), settings={}, model="test-model", native_id="existing",
                   run_id="run", prompt="test", mode="danger-full-access", approval="never")
        with patch("agents.codex_command", return_value=["codex"]), patch("agents.Process") as spawn:
            proc = spawn.return_value
            proc.events = queue.Queue()
            for event in [
                {"id": 1, "result": {}},
                {"id": 2, "result": {"thread": {"id": "existing"}}},
                {"id": 3, "result": {"turn": {"id": "task"}}},
                {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
            ]:
                proc.events.put(event)
            Codex.run(job, lambda *_: None, Control())
            sent = {call.args[0]["method"]: call.args[0].get("params") for call in proc.send.call_args_list}
            self.assertEqual(sent["thread/resume"]["sandbox"], "danger-full-access")
            self.assertEqual(sent["turn/start"]["sandboxPolicy"], {"type": "dangerFullAccess"})
            self.assertEqual(sent["turn/start"]["approvalPolicy"], "never")
        with patch("agents.dsh_command", return_value=["dsh"]), patch("agents.Process") as spawn:
            proc = spawn.return_value
            proc.events = queue.Queue()
            proc.events.put({"type": "final", "reason": {"kind": "completed"}, "text": "ok"})
            proc.events.put(None)
            DeepSeek.run(job, lambda *_: None, Control())
            args = spawn.call_args.args[0]
            self.assertEqual(args[args.index("--permission-mode") + 1], "danger-full-access")
            self.assertEqual(args[args.index("--approval-policy") + 1], "never")
            self.assertEqual(args[args.index("--session-id") + 1], "existing")

    def test_crash_no_replay(self):
        room = self.store.add_room(self.project, "Crash", "direct", [CODEX])
        member, = self.store.members(room)
        _, (run,) = self.store.post(room, "No replay", [member["id"]])
        self.store.start(run)
        self.store.update_run(run, text="partial", native="provider-1")
        self.store.close()
        self.store = Store(self.path / "test.sqlite")
        self.store.interrupt_unfinished()
        self.assertEqual(self.store.run(run)["state"], "interrupted")
        self.assertEqual(self.store.messages(room)[-1]["body"], "partial")
        self.assertEqual(self.store.member(member["id"])["native_id"], "provider-1")
        self.assertEqual(self.store.queued(), [])

    def test_member_change_keeps_messages(self):
        room = self.store.add_room(self.project, "Members", "room", [CODEX, DSH])
        codex, deepseek = self.store.members(room)
        self.store.post(room, "Starter", [deepseek["id"]])
        self.finished()
        duplicate = dict(CODEX, label="Second Codex")
        new = self.store.add_member(room, duplicate)
        self.store.remove_member(room, deepseek["id"])
        self.store.post(room, "Welcome", [new])
        self.finished()
        self.assertEqual(len(self.store.members(room)), 2)
        self.assertTrue(any(m["author"] == "DeepSeek" for m in self.store.messages(room)))
        self.assertIn("Starter", self.test_codex.calls[-1]["prompt"])
        self.assertEqual(self.store.members(room)[0]["id"], codex["id"])

    def test_import_only_creates_one_room(self):
        old = self.path / "state.json"
        old.write_text(json.dumps({"threadId": "intentionally-not-claimed", "messages": [
            {"role": "user", "from": "panel", "text": "Original"},
            {"role": "user", "from": "agent", "text": "Response"},
        ]}), encoding="utf-8")
        first = self.store.import_legacy(self.project, old)
        self.assertEqual(self.store.import_legacy(self.project, old), first)
        self.assertEqual(len(self.store.rooms()), 1)
        self.assertEqual([m["author"] for m in self.store.messages(first)], ["你", "DeepSeek"])
        self.assertTrue(all(not x["native_id"] for x in self.store.members(first)))

    def test_desktop_member_fields_persist(self):
        member = dict(DESKTOP, native_id="session-x", workspace=str(self.path), native_title="Native title")
        room = self.store.add_room(self.project, "Desktop", "room", [member])
        stored = self.store.members(room)[0]
        self.assertEqual((stored["connection_mode"], stored["native_preset"], stored["native_id"],
                          stored["workspace"], stored["native_title"]),
                         ("desktop", "workspace-write", "session-x", str(self.path), "Native title"))
        self.assertEqual([row["id"] for row in self.store.members_using_native("session-x")], [stored["id"]])
        self.store.change_permissions(room, stored["id"], "read-only", "never", "read-only")
        updated = self.store.member(stored["id"])
        self.assertEqual((updated["mode"], updated["native_preset"]), ("read-only", "read-only"))
        self.store.set_native_title(stored["id"], "Renamed")
        self.store.set_native_binding(stored["id"], "session-y", str(self.path), "Other")
        self.store.close()
        self.store = Store(self.path / "test.sqlite")
        reopened = self.store.member(stored["id"])
        self.assertEqual((reopened["native_id"], reopened["native_title"]), ("session-y", "Other"))

    def test_desktop_migration_adds_columns(self):
        room = self.store.add_room(self.project, "Migrate", "room", [CODEX])
        with self.store.db:
            for column in ("connection_mode", "native_preset", "workspace", "native_title"):
                self.store.db.execute(f"ALTER TABLE members DROP COLUMN {column}")
        self.store.close()
        self.store = Store(self.path / "test.sqlite")
        member = self.store.members(room)[0]
        self.assertEqual((member["connection_mode"], member["native_preset"], member["workspace"]),
                         ("headless", None, None))

    def test_desktop_engine_uses_native_session_and_preset(self):
        jobs = []

        class Recorder:
            def run(self, job, emit, control):
                jobs.append(job)
                emit("session", job["native_id"] or "session-new")
                emit("permission", {"preset": job["preset"], "sandbox": "workspace-write", "approval": "on-request"})
                emit("text", "ok")

        engine = Engine(self.store, {"deepseek_desktop": Recorder()})
        member = dict(DESKTOP, native_id="session-bound", workspace=str(self.path))
        room = self.store.add_room(self.project, "Desk", "room", [member])
        self.store.post(room, "hello", [self.store.members(room)[0]["id"]])
        for _ in range(120):
            engine.tick()
            if not engine.tasks and not self.store.queued():
                break
            time.sleep(.02)
        self.assertEqual(len(jobs), 1)
        self.assertEqual((jobs[0]["native_id"], jobs[0]["preset"], jobs[0]["cwd"]),
                         ("session-bound", "workspace-write", str(self.path)))
        detail = json.loads(self.store.rows("SELECT detail FROM runs")[0]["detail"])
        self.assertEqual((detail["connection"], detail["mode"]), ("desktop", "workspace-write"))
        self.assertEqual(detail["preset"], "workspace-write")

    def test_desktop_adapter_streams_and_approves(self):
        fake = FakeBridge(self.path)
        self.addCleanup(fake.close)
        state = self.path / "bridge.json"
        fake.write_state(state)
        emitted = []
        control = Control()

        def emit(kind, data):
            emitted.append((kind, data))
            if kind == "approval":
                control.answers.put((data["id"], True))

        job = {"cwd": str(self.path), "prompt": "write the proof", "settings": {},
               "native_id": "session-native", "mode": "workspace-write", "model": "",
               "run_id": "run-1", "review": False, "approval": "on-request", "preset": "workspace-write"}
        with patch.object(bridge, "DEFAULT_STATE", str(state)):
            DeepSeekDesktop.run(job, emit, control)
        kinds = [kind for kind, _ in emitted]
        for expected in ("session", "permission", "accepted", "approval", "approval_resolved",
                         "command", "files", "text"):
            self.assertIn(expected, kinds)
        self.assertEqual([value for kind, value in emitted if kind == "text"][-1], "最终回复：文件已写入。")
        self.assertEqual((self.path / "proof.txt").read_text(encoding="utf-8"), "WRITTEN")
        self.assertEqual(fake.prompt["requestId"], "run-1")
        self.assertEqual(fake.approval["decision"], "allow_once")
        self.assertEqual(fake.permission_changes, ["workspace-write"])
        files = [value for kind, value in emitted if kind == "files"][0]
        self.assertEqual(files[0]["path"], str(self.path / "proof.txt"))
        self.assertEqual(files[0]["kind"], "create")

    def test_desktop_external_turn_becomes_room_history(self):
        member = dict(DESKTOP, native_id="session-native", workspace=str(self.path))
        room = self.store.add_room(self.project, "External", "room", [member])
        stored = self.store.members(room)[0]
        engine = Engine(self.store, {})
        engine.external.put((stored["id"], {"type": "message_received", "text": "typed in DSH", "seq": 1}))
        engine.external.put((stored["id"], {"type": "assistant_text", "text": "answered in DSH", "attemptId": "a"}))
        engine.external.put((stored["id"], {"type": "turn_completed", "seq": 2}))
        engine.tick()
        bodies = [(m["author"], m["body"]) for m in self.store.messages(room)]
        self.assertIn(("你", "typed in DSH"), bodies)
        self.assertIn((stored["label"], "answered in DSH"), bodies)
        engine.tick()
        self.assertEqual(len(self.store.messages(room)), 2)

    def test_desktop_matches_request_before_consuming_previous_turn(self):
        with patch("agents.bridge.Client") as make:
            client = make.return_value
            client.permissions.return_value = {}
            client.prompt.return_value = {"accepted": True, "requestId": "current"}
            client.stream.return_value.get.side_effect = [
                {"type": "hello"}, {"type": "turn_started", "turn": 1},
                {"type": "assistant_text", "text": "wrong", "turn": 1},
                {"type": "turn_completed", "turn": 1},
                {"type": "turn_started", "turn": 2},
                {"type": "message_received", "requestId": "current"},
                {"type": "turn_completed", "turn": 1},
                {"type": "assistant_text", "turn": 2, "text": "correct"},
                {"type": "turn_completed", "turn": 2},
            ]
            events = []
            job = dict(native_id="s", prompt="test", run_id="current")
            DeepSeekDesktop.run(job, lambda k, v: events.append((k, v)), Control())
            self.assertEqual(events[-1], ("text", "correct"))
            self.assertNotIn(("text", "wrong"), events)

    def test_desktop_rejected_and_custom_review(self):
        with patch("agents.bridge.Client") as make:
            client = make.return_value
            client.permissions.return_value = {"current": {"preset": "custom", "sandbox": "workspace-write"}}
            client.prompt.return_value = {"accepted": False, "requestId": "current"}
            client.stream.return_value.get.return_value = {"type": "hello"}
            job = dict(native_id="s", prompt="test", run_id="current")
            with self.assertRaisesRegex(RuntimeError, "自定义"):
                DeepSeekDesktop.run(dict(job, review=True), lambda *_: None, Control())
            client.prompt.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "未接受"):
                DeepSeekDesktop.run(job, lambda *_: None, Control())
            client.stream.return_value.close.assert_called_once()

    def test_collaboration_stops_after_one_revision(self):
        room = self.store.add_room(self.project, "Revision", "room", [CODEX, DSH])
        owner, reviewer = self.store.members(room)
        def request_changes(job, emit, control):
            self.test_dsh.calls.append(job)
            emit("text", "请核对输出。\n【请修订】")
        self.test_dsh.run = request_changes
        self.store.post(room, "Check result", [owner["id"]], reviewer["id"], collaborate=True)
        self.finished()
        self.assertEqual(len(self.test_dsh.calls), 2)
        self.assertEqual(len(self.test_codex.calls), 2)
        self.assertIn("请核对输出", self.test_codex.calls[-1]["prompt"])
        self.assertIn("Check result", self.test_dsh.calls[-1]["prompt"])
        self.assertTrue(all(job["review"] for job in self.test_dsh.calls))

    def test_switch_desktop_and_headless(self):
        room = self.store.add_room(self.project, "Switch", "direct", [DSH])
        member = self.store.members(room)[0]["id"]
        self.store.change_permissions(room, member, "workspace-write", "on-request",
                                      binding=dict(connection_mode="desktop", native_id="desktop-1"))
        self.assertEqual(self.store.member(member)["connection_mode"], "desktop")
        self.assertEqual(self.store.member(member)["native_id"], "desktop-1")
        self.store.change_permissions(room, member, "read-only", "never", binding=dict(connection_mode="headless"))
        self.assertIsNone(self.store.member(member)["native_id"])
        self.assertEqual(self.store.member(member)["connection_mode"], "headless")

    def test_stop_selected_leaves_other_member_queued(self):
        room = self.store.add_room(self.project, "Stop", "room", [CODEX, DSH])
        owner, reviewer = self.store.members(room)
        _, (first, second) = self.store.post(room, "Check", [owner["id"], reviewer["id"]])
        self.engine.stop(room, owner["id"])
        self.assertEqual(self.store.run(first)["state"], "interrupted")
        self.assertEqual(self.store.run(second)["state"], "queued")
        self.finished()
        self.assertEqual(self.store.run(second)["state"], "completed")

    def test_missing_bridge_reports_stream_failure(self):
        with patch.object(bridge, "DEFAULT_STATE", str(self.path / "missing.json")):
            stream = bridge.Client().stream("missing-session")
            try:
                self.assertEqual(stream.get(2)["type"], "__stream_error__")
            finally:
                stream.close()

    def test_desktop_review_restores_member_preset(self):
        fake = FakeBridge(self.path)
        self.addCleanup(fake.close)
        state = self.path / "bridge.json"
        fake.write_state(state)
        control = Control()

        def emit(kind, data):
            if kind == "approval":
                control.answers.put((data["id"], True))

        job = {"cwd": str(self.path), "prompt": "review it", "settings": {},
               "native_id": "session-native", "mode": "read-only", "model": "",
               "run_id": "run-review", "review": True, "approval": "never", "preset": None}
        with patch.object(bridge, "DEFAULT_STATE", str(state)):
            DeepSeekDesktop.run(job, emit, control)
        self.assertEqual(fake.permission_changes, ["read-only", "workspace-write"])

    def test_non_decidable_approval_is_not_sent_to_adapter(self):
        engine = Engine(self.store, {})
        control = Control()
        engine.tasks["run"] = {"control": control, "detail": {"approvals": {
            "audit-1": {"params": {"decidable": False, "reason": "desktop only"}},
        }}}
        with self.assertRaises(ValueError):
            engine.approval("run", "audit-1", True)
        self.assertTrue(control.answers.empty())

    def load_desktop(self):
        loader = importlib.machinery.SourceFileLoader("agent_desktop", str(Path(__file__).with_name("desktop.pyw")))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        desktop = importlib.util.module_from_spec(spec)
        loader.exec_module(desktop)
        return desktop

    def test_default_workspace_and_new_room_dialog(self):
        desktop = self.load_desktop()
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        with patch.object(desktop.Desk, "watch_bridge", return_value=None):
            desk = desktop.Desk(root, self.store)
        self.assertEqual(desk.preferred, desk.home_project)
        workspace = Path(desk.project_cwds[desk.home_project])
        self.assertTrue(workspace.is_dir())

        def create_direct():
            dialog = next(w for w in root.winfo_children() if isinstance(w, desktop.RoomDialog))
            dialog.quick_add("codex")
            dialog.ok()

        with patch.object(desktop.filedialog, "askdirectory", side_effect=AssertionError):
            root.after(80, create_direct)
            desk.new_room("direct")
        original = desk.room_id
        self.assertEqual(self.store.room(original)["cwd"], str(workspace))
        self.assertTrue(self.store.room(original)["name"])

        custom = self.path / "custom"
        custom.mkdir()
        def create_pair():
            dialog = next(w for w in root.winfo_children() if isinstance(w, desktop.RoomDialog))
            dialog.quick_add("codex")
            dialog.quick_add("deepseek")
            dialog.browse()
            dialog.name.insert(0, "Pair test")
            dialog.ok()

        with patch.object(desktop.filedialog, "askdirectory", return_value=str(custom)):
            root.after(80, create_pair)
            desk.new_room("room")
        pair = desk.room_id
        self.assertEqual(self.store.members(pair)[1]["workspace"], str(custom))
        self.assertEqual(self.store.room(original)["cwd"], str(workspace))
        desk.query.set("PAIR")
        self.assertTrue(desk.tree.exists(pair))
        self.assertFalse(desk.tree.exists(original))
        desk.query.set("")
        self.assertTrue(desk.tree.exists(original))
        desk.closing = True
        self.store.close()
        self.store = Store(self.path / "test.sqlite")
        with patch.object(desktop.Desk, "watch_bridge", return_value=None):
            restored = desktop.Desk(tk.Toplevel(root), self.store)
            self.assertEqual(restored.project_cwds[restored.preferred], str(custom))
            restored.closing = True
            custom.rmdir()
            fallback = desktop.Desk(tk.Toplevel(root), self.store)
            self.assertEqual(fallback.preferred, fallback.home_project)
            self.assertEqual(self.store.room(pair)["cwd"], str(custom))
            fallback.closing = True
        for timer in root.tk.call("after", "info"):
            root.tk.call("after", "cancel", timer)

    def test_room_leader_from_composer(self):
        desktop = self.load_desktop()
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        with patch.object(desktop.Desk, "watch_bridge", return_value=None):
            desk = desktop.Desk(root, self.store)
        desk.engine = self.engine
        wb = dict(provider="workbuddy", mode="read-only", label="WorkBuddy", model="")
        room = self.store.add_room(self.project, "Team", "room", [CODEX, DSH, wb])
        desk.open_room(room)
        desk.lead_btn.invoke()
        desk.recipient.set("WorkBuddy")
        desk.inspector.current(1)
        desk.input.insert("1.0", "Assign a task")
        desk.send()
        run, = self.store.queued()
        task = self.store.message(self.store.run(run)["message"])
        self.assertEqual(task["kind"], "plan")
        self.assertEqual(json.loads(task["meta"])["reviewer"], "WorkBuddy")
        self.assertFalse(desk.lead.get())
        desk.toggle_pause()
        desk.tick()
        self.assertEqual(self.store.queued(), [run])
        desk.stop()
        self.assertEqual(self.store.run(run)["state"], "interrupted")
        desk.closing = True
        for timer in root.tk.call("after", "info"):
            root.tk.call("after", "cancel", timer)

    def test_task_board_shows_live_dependencies_help_and_latest_verdict(self):
        from types import SimpleNamespace
        from task_board import TaskBoard

        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        room = self.store.add_room(self.project, "Board", "room", [CODEX, DSH])
        owner, worker = self.store.members(room)
        first, _ = self.store.post(room, "same goal", [owner["id"]], lead=True)
        second, _ = self.store.post(room, "same goal", [owner["id"]], lead=True)
        self.store.finish(self.store.queued()[0], "interrupted")
        board = TaskBoard(SimpleNamespace(root=root, store=self.store, details=lambda _: None), room)
        self.addCleanup(board.close)
        self.assertEqual(len(set(board.plan_box["values"])), 2)
        self.assertEqual(board.selected_id, second)

        def finish(body, run=None):
            if run is None:
                run, = self.store.queued()
                self.store.start(run)
            self.store.update_run(run, text=body)
            self.store.finish(run, "completed")
            board.refresh()

        def states():
            return [board.tree.item(i, "values")[2] for i in board.tree.get_children()]

        plan = {"tasks": [{"member": "DeepSeek", "task": "first"},
                          {"member": "Codex", "task": "second", "depends_on": [1]}],
                "reviewer": "Codex", "criteria": "verify result"}
        finish(json.dumps(plan))
        self.assertEqual(states(), ["排队中", "等待前置任务"])
        self.assertEqual(board.info["criteria"].cget("text"), "verify result")
        run, = self.store.queued()
        self.store.start(run)
        board.refresh()
        self.assertEqual(states()[0], "执行中")
        fence = chr(96) * 3
        finish(fence + 'consultation\n{"to":"Codex","question":"Need help"}\n' + fence, run)
        self.assertEqual(states(), ["求助中", "等待前置任务"])
        finish("Answer")
        self.assertEqual(states(), ["续做中", "等待前置任务"])
        finish("First done")
        finish("Second done")
        finish("Fix the result\n【未通过】")
        self.assertEqual(board.info["verdict"].cget("text"), "修订中")
        finish("First fixed")
        finish("Second fixed")
        finish("Good\n【验收通过】")
        self.assertEqual(board.info["verdict"].cget("text"), "【验收通过】")
        self.assertEqual(states()[:2], ["已完成", "已完成"])
        self.assertEqual(len(states()), 3)
        board.plan_box.current(1)
        board.render()
        self.assertEqual(board.selected_id, first)
        self.assertEqual(board.info["verdict"].cget("text"), "规划已中断")

    def test_ui_loads_and_switches(self):
        desktop = self.load_desktop()
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        desk = desktop.Desk(root, self.store)
        desk.engine = self.engine
        room_a = self.store.add_room(self.project, "界面房间 A", "room", [CODEX, DSH])
        room_b = self.store.add_room(self.project, "界面房间 B", "direct", [CODEX])
        desk.open_room(room_a)
        desk.refresh_list()
        desk.recipient.set("Codex")
        desk.refresh_handoff()
        desk.handoff.set("DeepSeek")
        desk.members_dialog()
        panel = next(w for w in root.winfo_children() if isinstance(w, tk.Toplevel))
        actions = next(w for w in panel.winfo_children() if isinstance(w, desktop.ttk.Frame))
        edit = next(w for w in actions.winfo_children() if w.cget("text") == "修改权限")

        def select_full():
            dialog = next(w for w in panel.winfo_children() if isinstance(w, desktop.MemberDialog))
            dialog.mode.set("完全访问")
            dialog.update_policy()
            dialog.ok()

        root.after(80, select_full)
        edit.invoke()
        self.assertEqual(self.store.members(room_a)[0]["mode"], "danger-full-access")
        self.assertEqual((desk.recipient.get(), desk.handoff.get()), ("Codex", "DeepSeek"))
        rows = next(w for w in panel.winfo_children() if isinstance(w, tk.Listbox))
        rows.selection_clear(0, "end")
        rows.selection_set(1)
        def choose_desktop():
            dialog = next(w for w in panel.winfo_children() if isinstance(w, desktop.MemberDialog))
            dialog.connection.set("DSH Desktop")
            dialog.update_connection()
            dialog.ok()

        with patch.object(bridge.Client, "request", return_value={
            "sessions": [], "catalog": {"options": [{"value": "read-only", "sandbox": "read-only", "approval": "ask"}]}
        }):
            root.after(250, choose_desktop)
            edit.invoke()
        self.assertEqual(self.store.members(room_a)[1]["connection_mode"], "desktop")

        def choose_headless():
            dialog = next(w for w in panel.winfo_children() if isinstance(w, desktop.MemberDialog))
            dialog.connection.set("DSH Headless")
            dialog.update_connection()
            dialog.ok()

        root.after(100, choose_headless)
        edit.invoke()
        self.assertEqual(self.store.members(room_a)[1]["connection_mode"], "headless")
        panel.destroy()
        desk.handoff.set("无")
        desk.input.insert("1.0", "@DeepSeek 界面可发消息")
        desk.send()
        self.finished()
        desk.tick()
        root.update_idletasks()
        self.assertIn("界面可发消息", desk.timeline.get("1.0", "end"))
        self.assertEqual([x["author"] for x in self.store.messages(room_a)], ["房间", "房间", "房间", "你", "DeepSeek"])
        desk.open_room(room_b)
        self.assertNotIn("界面可发消息", desk.timeline.get("1.0", "end"))
        desk.open_room(room_a)
        self.assertIn("界面可发消息", desk.timeline.get("1.0", "end"))


if __name__ == "__main__":
    unittest.main()
