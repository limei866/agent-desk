"""Local service for the React desktop interface."""
import argparse
from concurrent.futures import Future
import hmac
import json
import mimetypes
import os
import queue
import secrets
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import agents
from agents import Control, PROVIDERS, login_native_cli, login_workbuddy
from engine import Engine
import git_workspace
import managed
import plan_worktrees
from model_catalog import Catalog
from store import Store

# 目录选择窗口可以停留多久；超时就结束子进程，界面不至于一直停在“正在选择”。
PICKER_TIMEOUT = 600


class Service(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    timeout = .13

    def __init__(self, store, assets):
        self.store = store
        self.engine = Engine(store)
        self.models = Catalog()
        self.folder_picker = None
        self.git_job = None
        self.git_results = {}
        self.assets = assets
        self.token = secrets.token_urlsafe(32)
        self._main_thread = threading.get_ident()
        self._jobs = queue.Queue()
        self._sub_lock = threading.Lock()
        self._subscribers = set()
        self._closing = False
        self.revision = 0
        super().__init__(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self.server_port}"
        self.address = f"127.0.0.1:{self.server_port}"
        for room in store.rooms():
            for member in store.members(room["id"]):
                self.engine.watch_member(member["id"])

    def run_on_main(self, fn):
        if threading.get_ident() == self._main_thread:
            return fn()
        result = Future()
        self._jobs.put((fn, result))
        return result.result(timeout=20)

    def drain_jobs(self, timeout=0.04):
        try:
            fn, result = self._jobs.get(timeout=timeout)
        except queue.Empty:
            return False
        ran = False
        while True:
            ran = True
            if not result.cancelled():
                try:
                    result.set_result(fn())
                except Exception as exc:
                    result.set_exception(exc)
            try:
                fn, result = self._jobs.get_nowait()
            except queue.Empty:
                break
        return ran

    def subscribe(self):
        q = queue.Queue(maxsize=32)
        with self._sub_lock:
            if self._closing:
                return None
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q):
        with self._sub_lock:
            self._subscribers.discard(q)

    def notify_change(self, rooms=None):
        with self._sub_lock:
            self.revision += 1
            payload = {"revision": self.revision, "rooms": list(rooms or [])}
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(payload)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(payload)
                except queue.Full:
                    pass

    def close_subscribers(self):
        with self._sub_lock:
            self._closing = True
            subs = list(self._subscribers)
            self._subscribers.clear()
        for q in subs:
            try:
                q.put_nowait(None)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(None)
                except (queue.Empty, queue.Full):
                    pass

    def get_request(self):
        connection, addr = super().get_request()
        connection.settimeout(3)
        return connection, addr

    def room_data(self, room):
        if not room:
            return {}
        store = self.store
        ident = room["id"]
        messages = store.messages(ident, limit=180)
        for msg in messages:
            msg["meta"] = json.loads(msg["meta"])
            if msg["kind"] == "reply":
                msg["run"] = store.run(msg["meta"]["run"])
        plans = [m for m in messages if m["kind"] == "plan"]
        plan_data = plans[-1]["meta"] if plans else {}
        latest = plan_data.get("batch", {})
        verifier = store.run(latest["verifier_run"]) if latest.get("verifier_run") else None
        acceptance = store.run(latest["acceptance_run"]) if latest.get("acceptance_run") else None
        review_verdict = latest.get("review_verdict")
        review_feedback = ""
        if acceptance:
            reply_msg = store.message(acceptance["reply"]) if acceptance.get("reply") else None
            review_feedback = ((reply_msg["body"].strip() if reply_msg else "") or (acceptance.get("error") or ""))[:1200]
        plan_rejected = bool(review_verdict and review_verdict != "【验收通过】") or bool(
            acceptance and acceptance["state"] in ("failed", "interrupted"))
        isolation = plan_data.get("isolation")
        target_status = plan_worktrees.target_status(isolation, plan_data.get("applied_commit")) if isolation else None
        plan_wt_info = plan_worktrees.plan_worktrees_info(isolation) if isolation else None
        for item in latest.get("tasks", []):
            run = store.run(item["run"]) if item.get("run") else None
            item["run_state"] = run["state"] if run else None
            if run and run["detail"].get("workspace"):
                item["workspace"] = run["detail"]["workspace"]
        tree = store.project_worktree(room["project"])
        remote = git_workspace.remote_info(room["cwd"])
        return {
            "worktree": tree, "worktreeParent": str(Path(room["cwd"]).parent / "Agent Desk Worktrees"),
            "gitJob": self.git_results.get(ident), "gitRemote": remote,
            "setupCommand": store.project_setup_command(room["project"]),
            "checksToMerge": len(store.project_checks(tree["parent"])) if tree else None,
            "room": room, "members": store.members(ident), "messages": messages, "tasks": latest.get("tasks", []),
            "root": plans[-1]["id"] if plans else None,
            "budget": store.dispatch_limits(room["project"], plans[-1]["id"] if plans else None),
            "verifier": verifier, "acceptance": acceptance, "reviewVerdict": review_verdict,
            "reviewFeedback": review_feedback, "planRejected": plan_rejected,
            "planTargetStatus": target_status, "planWorktreeInfo": plan_wt_info,
            "paused": ident in self.engine.paused_rooms,
            "planWorktree": isolation, "planApplied": plan_data.get("applied_commit"),
            "planCanApply": bool(verifier and verifier["state"] == "completed"
                                 and verifier["detail"].get("plan_tree")
                                 and review_verdict == "【验收通过】"
                                 and (not target_status or target_status["state"] == "ready")),
            "saved": store.saved_plans(ident), "usage": store.room_usage(ident),
            "checks": store.project_checks(room["project"]), "notes": {
                "project": store.memory_notes("project", room["project"]),
                "room": store.memory_notes("room", ident),
            },
        }

    @staticmethod
    def member_defaults(provider):
        name = PROVIDERS.get(provider)
        if not name:
            raise ValueError("请选择支持的 Agent。")
        member = {"label": name, "provider": provider, "model": "", "mode": "read-only", "approval": "never"}
        if provider == "codex":
            member.update(mode="workspace-write", approval="on-request")
        if provider == "claude":
            member.update(mode="workspace-write", approval="never")
        if provider == "deepseek":
            member.update(connection_mode="desktop", native_preset="read-only")
        return member

    def models_for(self, query):
        room = self.store.room(query.get("room", [None])[0])
        member = self.store.member(query.get("member", [None])[0])
        if not room or room["archived"] or not member or not member["attached"] or member["room"] != room["id"]:
            raise ValueError("请选择当前房间的成员。")
        connection = query.get("connection", [member["connection_mode"]])[0]
        if connection not in ("headless", "desktop") or (connection == "desktop" and member["provider"] != "deepseek"):
            raise ValueError("当前成员不支持此运行方式。")
        return self.models.poll(member["provider"], connection, room["cwd"], self.store.settings(),
                                refresh=query.get("refresh") == ["1"])

    def start_picker(self, data, room):
        picker = {"process": None, "result": Future()}
        self.folder_picker = picker

        def open_dialog():
            result = picker["result"]
            try:
                initial = Path(data.get("folder") or "")
                if not initial.is_absolute() or not initial.is_dir():
                    initial = Path(room["cwd"]) if room else Path.home() / "Documents"
                process = subprocess.Popen(
                    [sys.executable, "-B", str(Path(__file__).resolve()), "--pick-directory", str(initial)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                picker["process"] = process
                if self.folder_picker is not picker:
                    process.terminate()
                    return
                output, _ = process.communicate(timeout=PICKER_TIMEOUT)
                if process.returncode:
                    raise ValueError("无法打开目录选择窗口。")
                folder = json.loads(output)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                self.fail_picker(picker, "目录选择窗口无响应，已关闭。")
            except (OSError, ValueError) as exc:
                self.fail_picker(picker, str(exc) or "无法打开目录选择窗口。")
            else:
                if not result.done():
                    result.set_result(folder)

        # 目录选择放在后台线程里：既让 HTTP 服务继续响应，也避免校验路径时卡住轮询。
        threading.Thread(target=open_dialog, daemon=True).start()

    @staticmethod
    def fail_picker(picker, message):
        result = picker["result"]
        if not result.done():
            result.set_exception(ValueError(message))

    @staticmethod
    def stop_picker(picker):
        process = picker.get("process")
        if process is not None and process.poll() is None:
            process.terminate()

    def choose_directory(self, data, room):
        picker = self.folder_picker
        if data.get("cancel"):
            self.folder_picker = None
            if picker:
                self.stop_picker(picker)
            return {"folder": ""}
        if picker:
            if not picker["result"].done():
                return {"selecting": True}
            self.folder_picker = None
            return {"folder": picker["result"].result()}
        if data.get("pending"):
            return {"folder": ""}
        self.start_picker(data, room)
        return {"selecting": True}

    def server_close(self):
        self.close_subscribers()
        if self.folder_picker:
            self.stop_picker(self.folder_picker)
            self.folder_picker = None
        super().server_close()

    def start_git_job(self, room, operation, folder=None, plan_id=None, branch=None):
        if self.git_job:
            raise ValueError("已有工作树操作，请等待完成。")
        tree = self.store.project_worktree(room["project"])
        control = Control()
        if operation == "create":
            parent = Path(folder or "")
            if not parent.is_absolute():
                raise ValueError("请输入存放工作树的绝对目录。")
            paths = (room["cwd"],)
            work = lambda: git_workspace.add(room["cwd"], parent, room["name"] + " · 工作树")
        elif operation == "apply_plan":
            plan = self.store.message(plan_id)
            if not plan or plan["room"] != room["id"] or plan["kind"] != "plan":
                raise ValueError("请指定当前会话的负责人计划。")
            data = json.loads(plan["meta"])
            batch = data.get("batch", {})
            verifier = self.store.run(batch.get("verifier_run"))
            candidate = (verifier or {}).get("detail", {}).get("plan_tree")
            if (not data.get("isolation") or not candidate or not verifier or verifier["state"] != "completed"
                    or batch.get("review_verdict") != "【验收通过】"):
                raise ValueError("请先通过整体验证和成员验收。")
            paths = (candidate["source"], candidate["target"])
            def work():
                return {"plan": plan_id, "head": plan_worktrees.apply(candidate, control.cancel.is_set)}
        elif operation == "cleanup_plan":
            plan = self.store.message(plan_id)
            if not plan or plan["room"] != room["id"] or plan["kind"] != "plan":
                raise ValueError("请指定当前会话的负责人计划。")
            data = json.loads(plan["meta"])
            isolation = data.get("isolation")
            if not isolation:
                raise ValueError("当前计划没有独立工作树。")
            if self.store.active_runs(room["id"]):
                raise ValueError("请先等待或停止当前会话中的任务再清理工作树。")
            paths = (isolation["source"],)
            work = lambda: plan_worktrees.cleanup_plan(isolation)
        elif operation == "push":
            paths = (room["cwd"],)
            work = lambda: git_workspace.push_branch(room["cwd"], branch)
        elif not tree:
            raise ValueError("请先打开工作树会话。")
        elif operation == "review":
            paths = (tree["target"],)
            work = lambda: git_workspace.review(tree)
        elif operation == "commit":
            paths = (tree["target"],)
            work = lambda: git_workspace.snapshot(tree)
        elif operation == "merge":
            paths = (tree["source"], tree["target"])
            rules = self.store.project_checks(tree["parent"])
            work = lambda: git_workspace.checked_merge(tree, rules, control)
        else:
            raise ValueError("未知的工作树操作。")
        paths = {str(Path(path).resolve()) for path in paths}
        if paths & self.engine.workspace_ops or any(
                str(Path(task["workspace"]).resolve()) in paths for task in self.engine.tasks.values()):
            raise ValueError("相关工作区正在执行任务。")
        self.engine.workspace_ops.update(paths)
        result = Future()
        ident = room["id"]
        self.git_job = (ident, operation, paths, control, result)
        self.git_results[ident] = {"state": "running", "operation": operation}

        def run():
            try:
                result.set_result(work())
            except Exception as exc:
                result.set_exception(exc)
        threading.Thread(target=run, daemon=True).start()

    def settle_git_job(self):
        if not self.git_job:
            return False
        room, operation, paths, _, result = self.git_job
        if not result.done():
            return False
        self.git_job = None
        self.engine.workspace_ops.difference_update(paths)
        try:
            value = result.result()
            if operation == "create":
                value = self.store.add_worktree_room(room, value)
            elif operation in ("commit", "merge"):
                caption = "工作树提交" if operation == "commit" else "工作树已验证并合并"
                self.store.record_history(room, "Git", "notice", f"{caption} · {value}")
            elif operation == "cleanup_plan":
                self.store.record_history(
                    room, "Git", "notice",
                    f"已清理计划工作树 {value['removed_worktrees']} 个、临时分支 {value['removed_branches']} 个。",
                )
            elif operation == "push":
                note = f"已推送分支 {value['branch']}"
                if value.get("pr_url"):
                    note += f" · PR 链接：{value['pr_url']}"
                self.store.record_history(room, "Git", "notice", note)
            elif operation == "apply_plan":
                plan = self.store.message(value["plan"])
                metadata = json.loads(plan["meta"])
                with self.store.db:
                    metadata["applied_commit"] = value["head"]
                    self.store.db.execute("UPDATE messages SET meta=? WHERE id=?",
                                          (json.dumps(metadata, ensure_ascii=False), plan["id"]))
                    self.store._message(room, "Git", "notice", f"已合并验收通过的成果 · {value['head']}", plan["id"])
        except Exception as exc:
            self.git_results[room] = {"state": "failed", "operation": operation, "error": str(exc)}
        else:
            self.git_results[room] = {"state": "completed", "operation": operation, "value": value}
        return room

    def action(self, data):
        store, engine = self.store, self.engine
        action, room_id = data.get("action"), data.get("room")
        room = store.room(room_id) if room_id else None
        if action == "choose_directory":
            return self.choose_directory(data, room)
        if action == "provider_login":
            provider = data.get("provider", "")
            cwd = room["cwd"] if room else str(Path.home())
            try:
                if provider == "workbuddy":
                    login_workbuddy()
                elif provider in ("trae", "antigravity", "claude"):
                    login_native_cli(provider, cwd, store.settings())
                else:
                    raise ValueError("该平台请在对应客户端完成登录。")
            except RuntimeError as exc:
                raise ValueError(str(exc)) from exc
            return {"ok": True}
        if action == "cli_path":
            provider = str(data.get("provider") or "").strip()
            if provider not in ("codex", "claude", "deepseek", "trae", "antigravity"):
                raise ValueError("不支持为该平台配置自定义 CLI 路径。")
            path = str(data.get("path") or "").strip()
            if len(path) > 500:
                raise ValueError("路径过长。")
            if path and not Path(path).is_file():
                raise ValueError(f"找不到指定文件：{path}")
            store.setting(f"cli_path:{provider}", path)
            return {"ok": True}
        if action == "acp_settings":
            cmd = str(data.get("command") or "").strip()
            if len(cmd) > 500:
                raise ValueError("ACP 命令过长。")
            store.setting("acp_command", cmd)
            return {"ok": True}
        if action == "new":
            project = store.add_project(Path(data["folder"]).name, data["folder"])
            members = [self.member_defaults(provider) for provider in dict.fromkeys(data["providers"])]
            ident = store.add_room(project, data["title"], "room" if len(members) > 1 else "direct", members)
            return {"room": ident}
        if not room:
            raise ValueError("请选择房间。")
        if action in ("delete_room", "archive_room"):
            if self.git_job and self.git_job[0] == room_id:
                raise ValueError("请等待该会话的工作树操作完成。")
            if action == "delete_room":
                engine.delete_room(room_id)
                self.git_results.pop(room_id, None)
                return {"deleted": room_id}
            target = data.get("archived") is True
            store.archive(room_id, target)
            for member in store.members(room_id):
                if target:
                    engine.stop_watcher(member["id"])
                else:
                    engine.watch_member(member["id"])
            return {"archived": target}
        if room["archived"]:
            raise ValueError("请先恢复归档会话。")
        if action == "worktree":
            self.start_git_job(room, data["operation"], data.get("folder"), data.get("root"), data.get("branch"))
        elif action == "setup_command":
            store.set_project_setup_command(room["project"], data.get("command", ""))
        elif action == "message":
            store.post(room_id, data["body"], data["recipients"], lead=bool(data.get("lead")),
                       reviewer=data.get("reviewer"), isolate=data.get("isolate") is True)
        elif action == "add_member":
            member = self.member_defaults(data["provider"])
            label = data.get("label", "").strip()
            if len(label) > 80:
                raise ValueError("成员名称最多 80 字。")
            if label:
                member["label"] = label
            engine.watch_member(store.add_member(room_id, member))
        elif action in ("member_settings", "remove_member", "native_login"):
            member = store.member(data["member"])
            if not member or member["room"] != room_id or not member["attached"]:
                raise ValueError("请选择当前房间的成员。")
            if action == "remove_member":
                store.remove_member(room_id, member["id"])
            elif action == "native_login":
                try:
                    if member["provider"] == "workbuddy":
                        login_workbuddy()
                    elif member["provider"] in ("trae", "antigravity", "claude"):
                        login_native_cli(member["provider"], room["cwd"], store.settings())
                    else:
                        raise ValueError("请用对应平台的登录入口。")
                except RuntimeError as exc:
                    raise ValueError(str(exc)) from exc
            else:
                connection = data["connection"]
                if member["provider"] != "deepseek" and connection != "headless":
                    raise ValueError("此成员使用独立运行时。")
                binding = None
                if connection != member["connection_mode"] or data.get("reset_native"):
                    binding = {"connection_mode": connection, "workspace": room["cwd"]}
                store.change_permissions(room_id, member["id"], data["mode"], data["approval"],
                                         data.get("preset"), data.get("model"), binding)
                engine.watch_member(member["id"], restart=True)
        elif action == "stop":
            engine.stop(room_id)
        elif action == "pause":
            if room_id in engine.paused_rooms:
                engine.paused_rooms.remove(room_id)
            else:
                engine.paused_rooms.add(room_id)
        elif action == "approve":
            run = store.run(data["run"])
            if not run or run["room"] != room_id:
                raise ValueError("审批请求不属于当前房间。")
            engine.approval(data["run"], data["request"], data.get("allow") is True)
        elif action == "resume":
            if int(data["root"]) not in {r["root"] for r in store.saved_plans(room_id)}:
                raise ValueError("请选择当前房间的恢复记录。")
            store.recover_plan(int(data["root"]), allow_running=data.get("allow_running") is True)
        elif action == "manage":
            plan = store.message(int(data["root"]))
            if not plan or plan["room"] != room_id:
                raise ValueError("计划不属于当前房间。")
            engine.manage(plan["id"], int(data["number"]), data["operation"], data.get("member"))
        elif action == "discuss":
            store.start_discussion(room_id, data["body"], data["first"])
        elif action == "checks":
            store.set_project_checks(room["project"], data["checks"])
        elif action == "retry_checks":
            with store.db:
                managed.retry_checks(store, room_id, int(data["root"]))
        elif action == "reverify_latest":
            with store.db:
                managed.reverify_on_latest(store, room_id, int(data["root"]))
        elif action == "budget":
            store.set_dispatch_limits(room_id, data["rounds"], data["tokens"], data.get("root"))
        elif action in ("save_note", "delete_note"):
            scope = data["scope"]
            owner = room["project"] if scope == "project" else room_id
            if action == "save_note":
                store.save_memory(scope, owner, data["title"], data["body"], note=data.get("note"), revision=data.get("revision"))
            else:
                store.delete_memory(scope, owner, data["note"], data["revision"])
        else:
            raise ValueError("未知操作。")
        return {"ok": True}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def respond(self, status, payload, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(payload)

    def json(self, status, payload):
        self.respond(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def authorized(self, query=None):
        if self.headers.get("Host") != self.server.address:
            return False
        if self.headers.get("Origin") not in (None, self.server.origin):
            return False
        if hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + self.server.token):
            return True
        if query and query.get("token"):
            return hmac.compare_digest(query["token"][0], self.server.token)
        return False

    def serve_sse(self):
        q = self.server.subscribe()
        if q is None:
            self.json(503, {"error": "服务正在关闭。"})
            return
        self.connection.settimeout(None)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        try:
            ready = json.dumps({"revision": self.server.revision}, ensure_ascii=False)
            self.wfile.write(f"event: ready\ndata: {ready}\n\n".encode("utf-8"))
            self.wfile.flush()
            while True:
                try:
                    event = q.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                if event is None:
                    break
                payload = json.dumps(event, ensure_ascii=False)
                self.wfile.write(f"event: update\ndata: {payload}\n\n".encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            self.server.unsubscribe(q)

    def do_GET(self):
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        if self.headers.get("Host") != self.server.address:
            self.json(403, {"error": "无效的本地地址。"})
            return
        if url.path == "/api/events":
            if not self.authorized(query):
                self.json(403, {"error": "请从 Agent Desk 桌面启动入口打开。"})
                return
            self.serve_sse()
            return
        if url.path in ("/api/state", "/api/models", "/api/diagnostics") and not self.authorized():
            self.json(403, {"error": "请从 Agent Desk 桌面启动入口打开。"})
            return
        if url.path == "/api/diagnostics":
            settings = self.server.run_on_main(lambda: self.server.store.settings())
            self.json(200, {
                "agents": agents.diagnose_agents(settings),
                "acpCommand": settings.get("acp_command", ""),
                "cliPaths": {p: settings.get(f"cli_path:{p}", "")
                             for p in ("codex", "claude", "deepseek", "trae", "antigravity")},
            })
            return
        if url.path == "/api/models":
            try:
                result = self.server.run_on_main(lambda: self.server.models_for(query))
            except ValueError as exc:
                self.json(400, {"error": str(exc)})
            else:
                self.json(200, result)
            return
        if url.path == "/api/state":
            def build_state():
                store = self.server.store
                archived = query.get("archived") == ["1"]
                rooms = store.rooms(archived)
                ident = query.get("room", [""])[0]
                active = next((room for room in rooms if room["id"] == ident), rooms[0] if rooms else None)
                return {
                    "revision": self.server.revision,
                    "providers": list(PROVIDERS.items()),
                    "rooms": rooms, "projects": store.projects(), **self.server.room_data(active),
                }
            self.json(200, self.server.run_on_main(build_state))
            return
        path = (self.server.assets / (url.path.lstrip("/") or "index.html")).resolve()
        if not path.is_relative_to(self.server.assets) or not path.is_file():
            self.json(404, {"error": "页面不存在。"})
            return
        self.respond(200, path.read_bytes(), mimetypes.guess_type(path)[0] or "application/octet-stream")

    def do_POST(self):
        if self.path != "/api/action" or not self.authorized():
            self.json(403, {"error": "未授权。"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 150_000:
                raise ValueError("请求长度无效。")
            data = json.loads(self.rfile.read(length))
            if data.get("action") == "terminal":
                def resolve_cwd():
                    room = self.server.store.room(data.get("room")) if data.get("room") else None
                    if not room or room["archived"]:
                        raise ValueError("请选择使用中的会话。")
                    return room["cwd"]
                cwd = self.server.run_on_main(resolve_cwd)
                self.connection.settimeout(70)
                result = git_workspace.run_terminal_command(cwd, data.get("command", ""))
                self.json(200, result)
                return
            result = self.server.run_on_main(lambda: self.server.action(data))
            if data.get("action") != "choose_directory":
                self.server.notify_change([data["room"]] if data.get("room") else None)
        except (ValueError, TypeError, KeyError, OSError) as exc:
            self.json(400, {"error": str(exc)})
        else:
            self.json(200, result)


def pick_directory(initial):
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        folder = filedialog.askdirectory(title="选择工作目录", initialdir=initial, mustexist=True, parent=root)
        print(json.dumps(folder or ""))
    finally:
        root.destroy()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--parent-pipe", action="store_true")
    parser.add_argument("--pick-directory", type=Path)
    args = parser.parse_args()
    if args.pick_directory:
        pick_directory(args.pick_directory)
        return
    assets = Path(__file__).parent.joinpath("web", "dist").resolve()
    if not assets.joinpath("index.html").is_file():
        raise SystemExit("请先构建 React 界面。")
    data = args.data_dir or Path(os.getenv("LOCALAPPDATA", Path.home())) / "AgentDesk"
    data.mkdir(parents=True, exist_ok=True)
    with data.joinpath("application.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise SystemExit("已有 Agent Desk 实例使用此数据目录。")
        store = Store(data / "rooms.sqlite")
        store.interrupt_unfinished()
        workspace = data / "Workspace" if args.data_dir else Path.home() / "Documents" / "AgentDesk Workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        store.add_project("默认工作区", workspace)
        with Service(store, assets) as server:
            http_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
            http_thread.start()
            print(server.origin + "/#" + server.token, flush=True)
            stop = threading.Event()
            if args.parent_pipe:
                def watch_parent():
                    sys.stdin.buffer.read(1)
                    stop.set()
                threading.Thread(target=watch_parent, daemon=True).start()
            try:
                while not stop.is_set():
                    server.drain_jobs(timeout=0.04)
                    settled = server.settle_git_job()
                    changed = server.engine.tick()
                    if settled:
                        changed.add(settled)
                    if changed:
                        server.notify_change(changed)
            except KeyboardInterrupt:
                pass
            finally:
                server.close_subscribers()
                server.shutdown()
                http_thread.join(timeout=2)
                store.checkpoint()
                for running in server.engine.tasks.values():
                    running["control"].cancel.set()
                if server.git_job:
                    server.git_job[3].cancel.set()
                deadline = time.monotonic() + 3
                while (server.engine.tasks or server.git_job) and time.monotonic() < deadline:
                    server.settle_git_job()
                    server.engine.tick(dispatch=False)
                    time.sleep(.04)
                server.engine.stop_watchers()
                store.interrupt_unfinished()
                store.close()


if __name__ == "__main__":
    main()
