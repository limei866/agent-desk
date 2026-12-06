"""Adapters for Codex, Claude Code, DeepSeek Harness, WorkBuddy, Trae, Antigravity and ACP sessions."""

import json
import difflib
import os
import queue
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib import request as url_request

import bridge
from usage_stats import measure


HIDE = getattr(subprocess, "CREATE_NO_WINDOW", 0)
PROVIDERS = {
    "codex": "Codex",
    "claude": "Claude Code",
    "deepseek": "DeepSeek",
    "workbuddy": "WorkBuddy",
    "trae": "Trae",
    "antigravity": "Antigravity",
    "acp": "ACP Agent",
}
TIMEOUT = 1800


def codex_command(settings=None):
    candidate = ((settings or {}).get("cli_path:codex") or os.environ.get("AGENT_DESK_CODEX") or "").strip()
    if candidate:
        return [candidate]
    roaming = Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming")
    npm = roaming / "npm/node_modules/@openai/codex"
    if not npm.is_dir():
        npm = Path.home() / "AppData/Roaming/npm/node_modules/@openai/codex"
    native = sorted(npm.glob("node_modules/@openai/codex-win32-*/vendor/*/bin/codex.exe"))
    if native:
        return [str(native[0])]
    script = npm / "bin/codex.js"
    if script.is_file() and shutil.which("node"):
        return ["node", str(script)]
    cli = shutil.which("codex.exe")
    if cli:
        return [cli]
    packaged = sorted(Path(os.environ.get("ProgramFiles", "C:/Program Files")).glob(
        "WindowsApps/OpenAI.Codex_*_x64__*/app/resources/codex.exe"), reverse=True)
    if packaged:
        return [str(packaged[0])]
    raise RuntimeError("找不到 Codex。请安装 Codex CLI，或设置 AGENT_DESK_CODEX 为 codex.exe 的路径。")


def dsh_command(settings=None):
    configured = ((settings or {}).get("cli_path:deepseek") or os.environ.get("AGENT_DESK_DSH") or "").strip()
    guesses = [Path(configured)] if configured else [
        Path.home() / "deepseek/DeepSeek Harness.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/DeepSeek Harness/DeepSeek Harness.exe",
    ]
    for exe in guesses:
        entry = exe.parent / "resources/app.asar/dsh/node_modules/@deepseek-ai/dsh-desktop-host/lib/cli.js"
        if exe.is_file() and (exe.parent / "resources/app.asar").is_file():
            return [str(exe), "--expose-internals", str(entry)]
    raise RuntimeError("找不到 DeepSeek Harness。请安装它，或设置 AGENT_DESK_DSH 为 DeepSeek Harness.exe 的路径。")


class Cancelled(Exception):
    pass


class Control:
    def __init__(self):
        self.cancel = threading.Event()
        self.answers = queue.Queue()


class Process:
    def __init__(self, args, cwd, env=None):
        self.child = subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                      creationflags=HIDE, bufsize=1)
        self.events = queue.Queue()
        self.errors = queue.Queue(maxsize=18)
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._stderr, daemon=True).start()

    def _read(self):
        for line in self.child.stdout:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict):
                self.events.put(event)
        self.events.put(None)

    def _stderr(self):
        for line in self.child.stderr:
            if self.errors.full():
                try:
                    self.errors.get_nowait()
                except queue.Empty:
                    pass
            self.errors.put(line.strip()[:700])

    def diagnostics(self):
        lines = []
        while True:
            try:
                lines.append(self.errors.get_nowait())
            except queue.Empty:
                break
        return "\n".join(line for line in lines[-4:] if line)

    def send(self, value):
        self.child.stdin.write(json.dumps(value, ensure_ascii=False) + "\n")
        self.child.stdin.flush()

    def stop(self):
        if self.child.poll() is not None:
            return
        if os.name == "nt":
            try:
                subprocess.run(["taskkill", "/PID", str(self.child.pid), "/T", "/F"], check=False,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=HIDE, timeout=6)
            except (OSError, subprocess.TimeoutExpired):
                self.child.kill()
        if self.child.poll() is None:
            self.child.terminate()

    def close(self):
        if self.child.stdin and not self.child.stdin.closed:
            self.child.stdin.close()
        try:
            self.child.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self.stop()
            self.child.wait(timeout=8)
        self.child.stdout.close()
        self.child.stderr.close()


def _err(value):
    if not value:
        return "Agent 未返回错误详情。"
    if isinstance(value, dict):
        return str(value.get("message") or value.get("kind") or value)[:2800]
    return str(value)[:2800]


def start_codex_server(cwd, settings):
    args = codex_command(settings)
    mode = settings.get("codex_windows_sandbox", "unelevated")
    if os.name == "nt" and mode in ("elevated", "unelevated"):
        args += ["-c", f'windows.sandbox="{mode}"']
    args += ["app-server", "--listen", "stdio://"]
    env = os.environ.copy()
    proxy = settings.get("codex_proxy")
    if not proxy and os.name == "nt" and not (env.get("HTTPS_PROXY") or env.get("https_proxy") or env.get("ALL_PROXY")):
        system = url_request.getproxies_registry()
        proxy = system.get("https") or system.get("http")
    if proxy:
        proxy = proxy if "://" in proxy else "http://" + proxy
        env.update({name: proxy for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")})
        path = env.get("NO_PROXY", "")
        env["NO_PROXY"] = ",".join(filter(None, (path, "localhost,127.0.0.1,::1")))
    return Process(args, cwd, env)


class Codex:
    provider_label = "Codex"

    @staticmethod
    def open_server(cwd, settings):
        return start_codex_server(cwd, settings)

    @classmethod
    def run(cls, job, emit, control):
        process = cls.open_server(job["cwd"], job["settings"])
        phase = 0
        thread = job["native_id"]
        request_id = 0
        requests = {}
        turn = None
        pending_interrupt = None
        text = {}
        waiting = {}
        deadline = time.monotonic() + TIMEOUT
        accepted = False
        run_message_id = job["run_id"]

        def request(method, params):
            nonlocal request_id
            request_id += 1
            requests[request_id] = method
            process.send({"id": request_id, "method": method, "params": params})
            return request_id

        def respond(ident, result):
            process.send({"id": ident, "result": result})

        def open_thread(model=""):
            opts = {"cwd": job["cwd"], "sandbox": job["mode"], "approvalPolicy": job["approval"]}
            if model:
                opts["model"] = model
            if thread:
                opts["threadId"] = thread
            request("thread/resume" if thread else "thread/start", opts)

        def answer_approval(ident, allow):
            method, params = waiting.pop(ident)
            if method == "item/permissions/requestApproval":
                result = {"permissions": params.get("permissions", {}) if allow else {}, "scope": "turn"}
            else:
                decisions = params.get("availableDecisions")
                decision = "accept" if allow else "decline"
                if decisions and decision not in decisions:
                    decision = "cancel" if "cancel" in decisions else "decline"
                result = {"decision": decision}
            respond(ident, result)
            emit("approval_resolved", str(ident))

        try:
            request("initialize", {"clientInfo": {"name": "agent-desk", "title": "Agent Desk", "version": "0.1.0"}})
            while time.monotonic() < deadline:
                while not control.answers.empty():
                    answer_id, allow = control.answers.get_nowait()
                    actual = next((x for x in waiting if str(x) == answer_id), None)
                    if actual is not None:
                        answer_approval(actual, allow)
                if control.cancel.is_set():
                    if phase < 3:
                        raise Cancelled("已停止。")
                    if pending_interrupt is None and turn:
                        request("turn/interrupt", {"threadId": thread, "turnId": turn})
                        pending_interrupt = time.monotonic()
                    if pending_interrupt and time.monotonic() - pending_interrupt > 8:
                        raise Cancelled("已停止。")
                try:
                    event = process.events.get(timeout=0.12)
                except queue.Empty:
                    continue
                if event is None:
                    detail = process.diagnostics()
                    raise RuntimeError(detail or f"{cls.provider_label} App Server 在回合完成前退出。")
                method = event.get("method")
                params = event.get("params") or {}
                ident = event.get("id")
                if not method and ident is not None:
                    response_to = requests.pop(ident, None)
                    if response_to is None:
                        continue
                    if "error" in event and response_to != "model/list":
                        if response_to == "turn/interrupt":
                            raise Cancelled("已停止。")
                        raise RuntimeError(_err(event["error"]))
                    result = event.get("result", {})
                    if response_to == "initialize":
                        process.send({"method": "initialized"})
                        if job["model"]:
                            open_thread(job["model"])
                        else:
                            request("model/list", {"includeHidden": False, "limit": 50})
                    elif response_to == "model/list":
                        models = [m for m in result.get("data", []) if not m.get("hidden") and m.get("model")]
                        selected = next((m for m in models if m.get("isDefault")), models[0] if models else {})
                        open_thread(selected.get("model", ""))
                    elif response_to in ("thread/start", "thread/resume"):
                        thread = result["thread"]["id"]
                        emit("session", thread)
                        phase = 2
                        sandbox = {
                            "read-only": {"type": "readOnly"},
                            "workspace-write": {"type": "workspaceWrite", "writableRoots": [job["cwd"]]},
                            "danger-full-access": {"type": "dangerFullAccess"},
                        }[job["mode"]]
                        request("turn/start", {
                            "threadId": thread, "cwd": job["cwd"], "clientUserMessageId": run_message_id,
                            "input": [{"type": "text", "text": job["prompt"], "text_elements": []}],
                            "approvalPolicy": job["approval"],
                            "sandboxPolicy": sandbox,
                        })
                    elif response_to == "turn/start":
                        phase = 3
                        turn = result["turn"]["id"]
                        if not accepted:
                            accepted = True
                            emit("accepted", turn)
                    continue
                if method is None or (params.get("threadId") and params.get("threadId") != thread):
                    continue
                if ident is not None:
                    if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval",
                                  "item/permissions/requestApproval"):
                        waiting[ident] = (method, params)
                        emit("approval", {"id": str(ident), "method": method, "params": params})
                    else:
                        process.send({"id": ident, "error": {"code": -32601, "message": "Agent Desk does not support this interaction"}})
                    continue
                if method == "turn/started":
                    turn = params["turn"]["id"]
                    phase = 3
                    if not accepted:
                        accepted = True
                        emit("accepted", turn)
                elif method == "item/agentMessage/delta":
                    key = params["itemId"]
                    text[key] = text.get(key, "") + params["delta"]
                    emit("text", "\n\n".join(text.values()))
                elif method in ("item/started", "item/completed"):
                    item = params.get("item") or {}
                    kind = item.get("type")
                    if kind == "agentMessage" and method == "item/completed":
                        text[item["id"]] = item.get("text", "")
                        emit("text", "\n\n".join(text.values()))
                    elif kind == "commandExecution":
                        emit("command", {"id": item["id"], "name": item.get("command", ""), "status": item.get("status", ""),
                                         "output": (item.get("aggregatedOutput") or "")[-12000:], "exit": item.get("exitCode")})
                    elif kind == "fileChange" and item.get("changes"):
                        emit("files", [{"path": x.get("path"), "kind": x.get("kind"), "diff": x.get("diff") or "", "item": item["id"], "status": item.get("status")}
                                       for x in item.get("changes", [])])
                elif method == "item/commandExecution/outputDelta":
                    emit("output", (params["itemId"], params.get("delta", "")))
                elif method == "error":
                    emit("provider_error", _err(params.get("error")))
                elif method == "thread/tokenUsage/updated" and params.get("turnId") == turn:
                    usage = params.get("tokenUsage") or {}
                    total = measure(usage.get("total"))
                    last = measure(usage.get("last"))
                    if total:
                        emit("usage_total", {"total": total, "last": last})
                elif method == "turn/diff/updated":
                    emit("diff", params.get("diff", ""))
                elif method == "serverRequest/resolved":
                    for actual in list(waiting):
                        if str(actual) == str(params.get("requestId")):
                            waiting.pop(actual)
                    emit("approval_resolved", str(params.get("requestId")))
                elif method == "turn/completed":
                    result = params["turn"]
                    phase = 4
                    if control.cancel.is_set():
                        raise Cancelled("已停止。")
                    if result["status"] == "interrupted":
                        raise Cancelled("Codex 回合中断，可在执行详情查看命令和权限结果。")
                    if result["status"] != "completed":
                        raise RuntimeError(_err(result.get("error")))
                    return
            raise RuntimeError(f"{cls.provider_label} 回合超时。")
        finally:
            if phase < 4:
                process.stop()
            process.close()


class DeepSeek:
    @staticmethod
    def run(job, emit, control):
        args = ["--json", "--permission-mode", job["mode"], "--approval-policy", job["approval"]]
        if job["native_id"]:
            args += ["--session-id", job["native_id"]]
        env = os.environ.copy()
        env["ELECTRON_RUN_AS_NODE"] = "1"
        overlay_dir = TemporaryDirectory(prefix="agent-desk-dsh-")
        try:
            overlay = Path(overlay_dir.name) / "model.json"
            route = job["settings"].get("dsh_route", "deepseek-account")
            patches = [{"id": "credentials", "disabled": False}]
            if route == "deepseek-account":
                patches.extend({"id": key, "disabled": False} for key in ("authorization", "deepseek-account"))
            if job.get("review"):
                patches.extend({"id": key, "disabled": True} for key in (
                    "tool-bash", "tool-pwsh", "tool-jobs", "tool-fs", "tool-fs-search", "tool-web",
                    "tool-agent-team", "tool-subagent", "tool-subagent-fork", "tool-workflow",
                ))
            patches.append({
                "id": "agent-default-model", "name": "@deepseek-ai/dsh-agent-default-model",
                "config": {"provider": route, "model": job["model"] or "deepseek-flash"},
            })
            overlay.write_text(json.dumps(patches), encoding="utf-8")
            process = Process(dsh_command(job.get("settings")) + ["--profile", "headless", "--patch", str(overlay), *args, "-"], job["cwd"], env)
        except Exception:
            overlay_dir.cleanup()
            raise
        deadline = time.monotonic() + TIMEOUT
        final = None
        text = []
        try:
            process.child.stdin.write(job["prompt"])
            process.child.stdin.close()
            while time.monotonic() < deadline:
                if control.cancel.is_set():
                    raise Cancelled("已停止。")
                try:
                    event = process.events.get(timeout=0.12)
                except queue.Empty:
                    continue
                if event is None:
                    if final and (final.get("reason") or {}).get("kind") == "completed":
                        return
                    if final:
                        raise RuntimeError(_err((final.get("reason") or {}).get("error") or final.get("reason")))
                    raise RuntimeError(process.diagnostics() or "DeepSeek Harness 在回合结束前退出。")
                kind = event.get("type")
                if kind == "session":
                    emit("session", event["sessionId"])
                elif kind == "status" and event.get("phase") == "turn_start":
                    emit("accepted", event["turn"])
                elif kind == "text":
                    text.append(event.get("text", ""))
                    emit("text", "\n\n".join(text))
                elif kind == "tool_call":
                    emit("command", {"id": event["callId"], "name": event.get("tool", ""), "status": "running"})
                elif kind == "tool_result":
                    emit("command", {"id": event["callId"], "status": event.get("status", ""),
                                     "output": str(event.get("content", ""))[:12000]})
                elif kind == "final":
                    final = event
                    usage = measure(event.get("usage"))
                    if usage:
                        emit("usage", usage)
                    emit("text", event.get("text") or "\n\n".join(text))
                elif kind == "error":
                    raise RuntimeError(_err(event.get("message")))
            raise RuntimeError("DeepSeek 回合超时。")
        finally:
            try:
                if final is None:
                    process.stop()
                process.close()
            finally:
                overlay_dir.cleanup()


def _joined_text(parts, order):
    return "\n\n".join(parts[key].strip() for key in order if parts.get(key, "").strip())


def _last_text(parts, order):
    for key in reversed(order):
        text = (parts.get(key) or "").strip()
        if text:
            return text
    return ""


WRITE_TOOLS = {"write", "edit", "apply_patch", "str_replace_editor", "create_file", "delete_file"}


def _desktop_files(event, call_id, tool_name=""):
    """Turn a file tool's result metadata into Agent Desk file-change cards."""
    meta = event.get("meta") or {}
    entries = []

    def add(path, kind, diff):
        if not path:
            return
        if any(item["path"] == path for item in entries):
            return
        status = {"create": "新增", "modified": "修改", "delete": "删除"}.get(kind, kind or "修改")
        entries.append({"path": path, "kind": kind or "modified", "diff": diff or "",
                        "item": call_id, "status": status})

    for key in ("diffs", "changes"):
        values = meta.get(key) if isinstance(meta, dict) else None
        if not isinstance(values, list):
            continue
        for value in values:
            if not isinstance(value, dict):
                continue
            add(value.get("path") or meta.get("path"), value.get("operation") or value.get("kind") or "modified",
                value.get("diff") or value.get("patch") or "")
    if not entries and isinstance(meta, dict) and meta.get("path") and tool_name in WRITE_TOOLS:
        add(meta["path"], meta.get("operation"), "")
    return entries


def _desktop_model(client, current, value):
    """Resolve a member model setting to a provider/model pair."""
    if "/" in value:
        provider, model = value.split("/", 1)
        if provider.strip() and model.strip():
            return provider.strip(), model.strip()
    catalog = client.models()
    for group in catalog.get("groups", []):
        for item in group.get("models", []):
            if item.get("id") == value:
                return group.get("id"), value
    provider = (current.get("model") or {}).get("provider") or (catalog.get("default") or {}).get("provider")
    if not provider:
        raise RuntimeError(f"无法确定模型 {value} 的提供商，请写成 provider/model。")
    return provider, value


class DeepSeekDesktop:
    """Runs one turn through the bridge inside the already-open DSH Desktop."""

    @staticmethod
    def run(job, emit, control):
        client = bridge.Client()
        session_id = job.get("native_id")
        if not session_id:
            created = client.create_session(job["cwd"])
            session_id = created["sessionId"]
            emit("session", session_id)
        else:
            client.watch(session_id)

        stream = None
        review = job.get("review")
        restore = None
        if control.cancel.is_set():
            raise Cancelled("已停止。")
        try:
            state = client.permissions(session_id)
            if state.get("archived"):
                raise RuntimeError("绑定的 DSH 原生会话已归档。请先在 DSH 恢复它，或改绑其他会话。")
            catalog = {item.get("value"): item for item in (state.get("catalog") or {}).get("options", [])}
            wanted = "read-only" if job.get("review") else (job.get("preset") or None)
            if review:
                original = state.get("current") or {}
                old_preset = original.get("preset")
                if original.get("sandbox") == "read-only":
                    wanted = None
                elif not old_preset or old_preset not in catalog or any(
                    original.get(key) != catalog[old_preset].get(key) for key in ("sandbox", "approval")
                ):
                    raise RuntimeError("无法安全还原自定义权限。请在 DSH 选择只读预设后再复核。")
            if wanted:
                if wanted not in catalog:
                    raise RuntimeError(
                        "DSH 没有可用的权限预设 %s。可用：%s" % (wanted, "、".join(catalog) or "无")
                    )
                applied = client.set_permissions(session_id, wanted)
                if review:
                    restore = old_preset
                if not applied.get("verified"):
                    raise RuntimeError(
                        "DSH 没有确认权限切换（请求 %s，实际 %s）。" % (wanted, applied.get("applied"))
                    )
                state = client.permissions(session_id)

            current = state.get("current") or {}
            if review and current.get("sandbox") != "read-only":
                raise RuntimeError("DSH 未确认只读权限，已停止复核。")
            emit("permission", {
                "preset": current.get("preset"), "sandbox": current.get("sandbox"),
                "approval": current.get("approval"),
                "source": "review" if job.get("review") else ("member" if wanted else "native"),
                "model": current.get("model"), "title": current.get("title"),
            })
            if current.get("title"):
                emit("session_title", current["title"])

            model_value = (job.get("model") or "").strip()
            if model_value:
                provider, model = _desktop_model(client, current, model_value)
                client.select_model(session_id, provider, model)
                emit("permission", {"model": {"provider": provider, "model": model}})

            emit("session", session_id)
            stream = client.stream(session_id)
            # Register the SSE viewer before prompting: the bridge only routes
            # approvals to Agent Desk while a viewer is attached.
            for _ in range(80):
                opening = stream.get(0.1)
                if opening is None:
                    continue
                if opening.get("type") == "hello":
                    break
                if opening.get("type") in ("__stream_error__", "__stream_closed__"):
                    raise RuntimeError("无法建立桌面事件流：%s" % opening.get("message", "连接失败"))
            else:
                raise RuntimeError("DSH 事件流握手超时，消息未发送。")
            parts, order = {}, []
            tools = {}
            last_seq = None
            last_emit = 0.0
            accepted = False
            cancel_at = None
            reconnects = 0
            deadline = time.monotonic() + TIMEOUT
            try:
                if control.cancel.is_set():
                    raise Cancelled("已停止。")
                receipt = client.prompt(session_id, job["prompt"], job["run_id"])
                if receipt.get("accepted") is not True or receipt.get("requestId") != job["run_id"]:
                    raise RuntimeError("DSH 未接受本次请求，请检查原生会话状态。")
                active_turn = None
                candidate = None
                ack_deadline = time.monotonic() + 90
                while time.monotonic() < deadline:
                    while True:
                        try:
                            approval_id, allow = control.answers.get_nowait()
                        except queue.Empty:
                            break
                        try:
                            client.decide(str(approval_id), "allow_once" if allow and not review else "reject")
                        except bridge.BridgeError as exc:
                            emit("provider_error", f"审批未送达，请在 DSH 核对：{exc}")
                    if not accepted and time.monotonic() > ack_deadline:
                        raise RuntimeError("未收到匹配的 DSH 回执，请在原生会话核对排队状态后再试。")
                    if control.cancel.is_set() and cancel_at is None:
                        if not accepted:
                            raise Cancelled("已停止等待，原生请求可能仍在排队，请在 DSH 核对。")
                        try:
                            client.cancel(session_id)
                        except bridge.BridgeError as exc:
                            raise RuntimeError(f"取消未送达，请在 DSH 核对：{exc}") from exc
                        cancel_at = time.monotonic()
                    if cancel_at is not None and time.monotonic() - cancel_at > 12:
                        raise Cancelled("已停止。")

                    event = stream.get(0.2)
                    if event is None:
                        continue
                    kind = event.get("type")
                    if kind in ("__stream_error__", "__stream_closed__"):
                        if control.cancel.is_set():
                            continue
                        stream.close()
                        if reconnects >= 3:
                            raise RuntimeError("桌面事件流中断，且无法重新连接。请检查 DSH 是否仍在运行。")
                        reconnects += 1
                        time.sleep(0.4 * reconnects)
                        stream = client.stream(session_id, since=last_seq)
                        continue
                    seq = event.get("seq")
                    if isinstance(seq, int):
                        if last_seq is not None and seq <= last_seq:
                            continue
                        last_seq = seq

                    if event.get("sessionId", session_id) != session_id:
                        continue
                    if kind == "turn_started":
                        candidate = event.get("turn")
                        if accepted and active_turn is None:
                            active_turn = candidate
                        continue
                    if not accepted:
                        if kind == "message_received" and event.get("requestId") == job["run_id"]:
                            accepted = True
                            active_turn = event.get("turn") or candidate
                            emit("accepted", job["run_id"])
                        elif kind in ("turn_completed", "turn_failed", "turn_cancelled"):
                            candidate = None
                        continue
                    if active_turn is not None and event.get("turn") not in (None, active_turn):
                        continue
                    if kind == "approval_requested" and review and event.get("decidable", True):
                        client.decide(str(event["approvalId"]), "reject")
                        continue
                    if kind == "stream_started":
                        attempt = event.get("attemptId") or ("attempt-%d" % len(order))
                        if attempt not in parts:
                            parts[attempt] = ""
                            order.append(attempt)
                    elif kind == "text_delta":
                        attempt = event.get("attemptId")
                        if attempt not in parts:
                            parts[attempt] = ""
                            order.append(attempt)
                        parts[attempt] += event.get("text") or ""
                        if time.monotonic() - last_emit > 0.08:
                            last_emit = time.monotonic()
                            emit("text", _joined_text(parts, order))
                    elif kind == "assistant_text":
                        usage = measure(event.get("usage"))
                        if usage:
                            emit("usage_delta", usage)
                        attempt = event.get("attemptId") or (order[-1] if order else "attempt-0")
                        if attempt not in parts:
                            parts[attempt] = ""
                            order.append(attempt)
                        parts[attempt] = event.get("text") or ""
                        emit("text", _joined_text(parts, order))
                    elif kind == "tool_started":
                        call_id = str(event.get("callId") or "")
                        name = event.get("command") or event.get("name") or "工具"
                        tools[call_id] = name
                        emit("command", {"id": call_id, "name": name, "status": "running"})
                    elif kind == "tool_completed":
                        call_id = str(event.get("callId") or "")
                        emit("command", {
                            "id": call_id, "name": tools.get(call_id, "工具"),
                            "status": "failed" if event.get("isError") else "completed",
                            "output": (event.get("output") or "")[-12000:], "exit": event.get("exit"),
                        })
                        files = _desktop_files(event, call_id, tools.get(call_id, ""))
                        if files:
                            emit("files", files)
                    elif kind == "approval_requested":
                        arguments = event.get("toolArguments") if isinstance(event.get("toolArguments"), dict) else {}
                        params = {
                            "toolName": event.get("toolName"), "callId": event.get("callId"),
                            "command": event.get("command") or arguments.get("command"),
                            "cwd": job["cwd"], "reason": event.get("reason") or "",
                            "decidable": bool(event.get("decidable")),
                        }
                        emit("approval", {"id": str(event.get("approvalId")), "method": "desktop", "params": params})
                    elif kind == "approval_resolved":
                        emit("approval_resolved", str(event.get("approvalId") or ""))
                        if event.get("auditId"):
                            emit("approval_resolved", str(event["auditId"]))
                    elif kind == "session_updated":
                        if event.get("title"):
                            emit("session_title", event["title"])
                    elif kind == "turn_completed":
                        if control.cancel.is_set():
                            raise Cancelled("已停止。")
                        final = _last_text(parts, order) or _joined_text(parts, order)
                        if final:
                            emit("text", final)
                        return
                    elif kind == "turn_failed":
                        if control.cancel.is_set():
                            raise Cancelled("已停止。")
                        raise RuntimeError(event.get("error") or "DSH 回合失败。")
                    elif kind == "turn_cancelled":
                        if control.cancel.is_set():
                            raise Cancelled("已停止。")
                        raise RuntimeError("DSH 回合被取消。")
                raise RuntimeError("DeepSeek Desktop 回合超时。")
            finally:
                stream.close()
                stream = None
        finally:
            if stream:
                stream.close()
            if restore and restore != wanted:
                latest = client.permissions(session_id).get("current") or {}
                if latest.get("preset") == wanted and latest.get("sandbox") == "read-only":
                    restored = client.set_permissions(session_id, restore)
                    if not restored.get("verified"):
                        raise RuntimeError("DSH 未确认恢复原权限，请在原生会话核对。")


def workbuddy_command():
    base = Path(os.getenv("LOCALAPPDATA", Path.home())) / "AgentDesk/workbuddy"
    entry = base / "node_modules/@tencent-ai/codebuddy-code/bin/codebuddy"
    node = shutil.which("node.exe") or shutil.which("node")
    if node and entry.is_file():
        return [node, str(entry)]
    binary = shutil.which("codebuddy.exe") or shutil.which("cbc.exe")
    if binary:
        return [binary]
    raise RuntimeError("未找到 WorkBuddy Code CLI，请按 README 安装。")


def login_workbuddy():
    subprocess.Popen([*workbuddy_command(), "/login"], cwd=Path.home(),
                     creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))


def workbuddy_change(cwd, call, output):
    """Verify a reported file write against the actual workspace before attaching evidence."""
    args = call.get("input") or {}
    name = args.get("file_path")
    if not isinstance(name, str) or not name:
        return None
    root = Path(cwd).resolve()
    try:
        path = (root / name).resolve(strict=True)
        relative = path.relative_to(root).as_posix()
        if not path.is_file():
            return None
        size = path.stat().st_size
        change = {"item": call["id"], "path": str(path), "status": "completed",
                  "kind": "update", "diff": "", "bytes": size}
        if size <= 512000 and call["name"] == "Write" and isinstance(args.get("content"), str):
            text = path.read_text(encoding="utf-8-sig")
            if text != args["content"].replace("\r\n", "\n"):
                change["status"] = "content_mismatch"
            elif "created and wrote to new file:" in output.lower():
                change["kind"] = "create"
                change["diff"] = "".join(difflib.unified_diff(
                    [], text.splitlines(keepends=True), fromfile="/dev/null", tofile="b/" + relative))[:10000]
        return change
    except (OSError, ValueError, RuntimeError):
        return None


class WorkBuddy:
    @staticmethod
    def run(job, emit, control):
        writable = job["mode"] == "workspace-write" and not job.get("review")
        tools = "Read,Glob,Grep,Edit,Write" if writable else "Read,Glob,Grep"
        if job.get("review"):
            tools = ""
        cmd = [*workbuddy_command(), "-p", "--verbose", "--output-format", "stream-json",
               "--strict-mcp-config", "--tools", tools, "--permission-mode",
               "acceptEdits" if writable else "dontAsk"]
        if job.get("native_id"):
            cmd.extend(["--resume", job["native_id"]])
        if job.get("model"):
            cmd.extend(["--model", job["model"]])
        proc = Process(cmd, job["cwd"])
        deadline = time.monotonic() + TIMEOUT
        session = None
        calls = {}
        answer = ""
        completed = False
        try:
            proc.child.stdin.write(job["prompt"])
            proc.child.stdin.close()
            while time.monotonic() < deadline:
                if control.cancel.is_set():
                    raise Cancelled("WorkBuddy 已停止。")
                try:
                    event = proc.events.get(timeout=.15)
                except queue.Empty:
                    continue
                if event is None:
                    raise RuntimeError("WorkBuddy 未返回完成回执，请检查 CLI 登录和网络。")
                session = event.get("session_id") or session
                if session and job.get("native_id") and session != job["native_id"]:
                    raise RuntimeError("WorkBuddy 返回的会话与绑定不一致。")
                kind = event.get("type")
                if kind in ("assistant", "user"):
                    blocks = (event.get("message") or {}).get("content") or []
                    for block in blocks:
                        if not isinstance(block, dict):
                            continue
                        if block.get("type") == "tool_use":
                            calls[block["id"]] = block
                            name = block["name"]
                            path = (block.get("input") or {}).get("file_path")
                            emit("command", {"id": block["id"], "name": f"{name} {path}" if path else name,
                                             "status": "running"})
                        elif block.get("type") == "tool_result":
                            ident = block["tool_use_id"]
                            call = calls.pop(ident, {})
                            content = block.get("content", "")
                            if isinstance(content, list):
                                content = "\n".join(x.get("text", "") for x in content if isinstance(x, dict))
                            output = str(content).split("<system-reminder", 1)[0].strip()
                            failed = block.get("is_error")
                            emit("command", {"id": ident, "output": output[:8000],
                                             "status": "failed" if failed else "completed"})
                            if not failed and call.get("name") in ("Write", "Edit"):
                                change = workbuddy_change(job["cwd"], call, output)
                                if change:
                                    emit("files", [change])
                        elif kind == "assistant" and block.get("type") == "text":
                            answer = block.get("text", "")
                            if "authentication required" not in answer.lower():
                                emit("text", answer)
                elif kind == "result":
                    usage = measure(event.get("usage"), usd=event.get("total_cost_usd"))
                    if usage:
                        emit("usage", usage)
                    if event.get("is_error") or event.get("subtype") != "success":
                        error = str(event.get("errors") or event.get("result") or answer or "执行失败")
                        if "authentication required" in error.lower() or "/login" in error:
                            raise RuntimeError("WorkBuddy Code 需要登录。请打开「连接设置 → 登录 WorkBuddy」完成授权。")
                        raise RuntimeError(error[:800])
                    answer = event.get("result") or answer
                    if not session or not answer.strip():
                        raise RuntimeError("WorkBuddy 缺少会话标识或有效回复。")
                    emit("session", session)
                    emit("accepted", job["run_id"])
                    emit("text", answer)
                    completed = True
                    return
            raise RuntimeError("WorkBuddy 响应超时。")
        finally:
            if not completed:
                proc.stop()
            proc.close()


def native_cli(provider, settings=None):
    if provider == "trae":
        name, variable = "traecli", "AGENT_DESK_TRAE"
        locations = [
            Path(os.getenv("LOCALAPPDATA", "")) / "Programs/TraeCLI/bin/traecli.exe",
        ]
    else:
        name, variable = "agy", "AGENT_DESK_ANTIGRAVITY"
        locations = [
            Path(os.getenv("LOCALAPPDATA", "")) / "agy/bin/agy.exe",
        ]
    custom = ((settings or {}).get(f"cli_path:{provider}") or "").strip()
    override = custom or os.getenv(variable)
    if override:
        locations.insert(0, Path(override))
    for path in locations:
        if path.is_file():
            return str(path.resolve())
    binary = shutil.which(name + ".exe") or shutil.which(name)
    if binary:
        return binary
    raise RuntimeError(f"找不到 {PROVIDERS[provider]} 官方 CLI。请在「Agent 体检」中指定路径，或设置环境变量 {variable}。")


def login_native_cli(provider, cwd, settings=None):
    if provider == "claude":
        login_claude(cwd, settings)
        return
    if provider == "workbuddy":
        login_workbuddy()
        return
    command = [native_cli(provider, settings)]
    if provider == "trae":
        command.append("login")
    subprocess.Popen(command, cwd=cwd, creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))


def claude_command(settings=None):
    candidate = ((settings or {}).get("cli_path:claude") or os.environ.get("AGENT_DESK_CLAUDE") or "").strip()
    if candidate:
        return [candidate]
    binary = shutil.which("claude.exe") or shutil.which("claude")
    if binary:
        return [binary]
    roaming = Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming")
    for path in (
        roaming / "npm/claude.cmd",
        Path.home() / ".local/bin/claude.exe",
        Path.home() / ".local/bin/claude",
    ):
        if path.is_file():
            return [str(path)]
    raise RuntimeError(
        "找不到 Claude Code CLI。请安装 Claude Code（npm install -g @anthropic-ai/claude-code），或在「Agent 体检」中指定路径。"
    )


def login_claude(cwd=None, settings=None):
    subprocess.Popen([*claude_command(settings), "/login"], cwd=cwd or Path.home(),
                     creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))


_CLAUDE_AUTH_MARKERS = ("authentication", "unauthorized", "not logged in", "invalid api key", "/login", "oauth")


class ClaudeCode:
    @staticmethod
    def run(job, emit, control):
        if job.get("review") or job["mode"] == "read-only":
            perm_mode = "plan"
        elif job["mode"] == "danger-full-access":
            perm_mode = "bypassPermissions"
        else:
            perm_mode = "acceptEdits"
        cmd = [*claude_command(job.get("settings")), "-p", "--verbose", "--output-format", "stream-json",
               "--permission-mode", perm_mode]
        if job.get("native_id"):
            cmd.extend(["--resume", job["native_id"]])
        if job.get("model"):
            cmd.extend(["--model", job["model"]])
        proc = Process(cmd, job["cwd"])
        deadline = time.monotonic() + TIMEOUT
        session = job.get("native_id")
        accepted = False
        calls = {}
        answer = ""
        completed = False
        try:
            proc.child.stdin.write(job["prompt"])
            proc.child.stdin.close()
            while time.monotonic() < deadline:
                if control.cancel.is_set():
                    raise Cancelled("Claude Code 已停止。")
                try:
                    event = proc.events.get(timeout=0.15)
                except queue.Empty:
                    continue
                if event is None:
                    detail = proc.diagnostics()
                    if detail and any(marker in detail.lower() for marker in _CLAUDE_AUTH_MARKERS):
                        raise RuntimeError("Claude Code 需要登录或配置授权。请运行 claude /login，或设置 ANTHROPIC_API_KEY。")
                    raise RuntimeError(detail or "Claude Code 未返回完成回执，请检查 CLI 登录和网络。")
                if event.get("session_id"):
                    session = event["session_id"]
                kind = event.get("type")
                if kind == "system":
                    if event.get("subtype") == "init" and session:
                        emit("session", session)
                        if not accepted:
                            accepted = True
                            emit("accepted", job["run_id"])
                elif kind in ("assistant", "user"):
                    blocks = (event.get("message") or {}).get("content") or []
                    text_parts = []
                    for block in blocks:
                        if not isinstance(block, dict):
                            continue
                        btype = block.get("type")
                        if btype == "tool_use":
                            ident = block.get("id") or f"tool-{len(calls)}"
                            calls[ident] = block
                            name = block.get("name") or "工具"
                            inp = block.get("input") or {}
                            target = inp.get("file_path") or inp.get("path") or inp.get("command") or ""
                            label = f"{name} {target}".strip()[:200] if target else name
                            emit("command", {"id": ident, "name": label, "status": "running"})
                        elif btype == "tool_result":
                            ident = block.get("tool_use_id") or ""
                            call = calls.pop(ident, {})
                            content = block.get("content", "")
                            if isinstance(content, list):
                                content = "\n".join(x.get("text", "") for x in content if isinstance(x, dict))
                            output = str(content).strip()
                            failed = bool(block.get("is_error"))
                            emit("command", {"id": ident, "output": output[:12000],
                                             "status": "failed" if failed else "completed"})
                            if not failed and call.get("name") in ("Write", "Edit"):
                                change = workbuddy_change(job["cwd"], call, output)
                                if change:
                                    emit("files", [change])
                        elif kind == "assistant" and btype == "text":
                            chunk = block.get("text", "")
                            if chunk:
                                text_parts.append(chunk)
                    if text_parts:
                        answer = "\n\n".join(text_parts)
                        low = answer.lower()
                        if not any(marker in low for marker in _CLAUDE_AUTH_MARKERS):
                            emit("text", answer)
                elif kind == "result":
                    usage = measure(event.get("usage"), usd=event.get("total_cost_usd"))
                    if usage:
                        emit("usage", usage)
                    if event.get("is_error") or (event.get("subtype") and event.get("subtype") != "success"):
                        raw_error = event.get("errors") or event.get("result") or answer or "执行失败"
                        if isinstance(raw_error, list):
                            error = "; ".join(str(item) for item in raw_error if item) or "执行失败"
                        else:
                            error = str(raw_error)
                        if any(marker in error.lower() for marker in _CLAUDE_AUTH_MARKERS):
                            raise RuntimeError("Claude Code 需要登录或配置授权。请运行 claude /login，或设置 ANTHROPIC_API_KEY。")
                        raise RuntimeError(error[:800])
                    final_text = event.get("result") or answer
                    if session:
                        emit("session", session)
                    if not accepted:
                        accepted = True
                        emit("accepted", job["run_id"])
                    if final_text:
                        emit("text", final_text)
                    completed = True
                    return
            raise RuntimeError("Claude Code 响应超时。")
        finally:
            if not completed:
                proc.stop()
            proc.close()


def acp_command(settings=None):
    raw = (settings or {}).get("acp_command") or os.environ.get("AGENT_DESK_ACP")
    if isinstance(raw, (list, tuple)):
        parts = [str(item).strip() for item in raw if str(item).strip()]
    elif isinstance(raw, str) and raw.strip():
        parts = [
            tok[1:-1] if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'") else tok
            for tok in shlex.split(raw.strip(), posix=False)
        ]
    else:
        parts = []
    if not parts:
        raise RuntimeError("未配置 ACP Agent 命令。请在「连接设置」填写 ACP 启动命令，或设置环境变量 AGENT_DESK_ACP。")
    return parts


def _acp_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        if content.get("type") == "content" and isinstance(content.get("content"), dict):
            return _acp_text(content["content"])
        if content.get("type", "text") == "text":
            return str(content.get("text") or "")
        return ""
    if isinstance(content, list):
        return "".join(_acp_text(item) for item in content)
    return ""


class ACP:
    @staticmethod
    def run(job, emit, control):
        process = Process(acp_command(job.get("settings")), job["cwd"])
        phase = 0
        request_id = 0
        requests = {}
        session_id = job.get("native_id")
        fragments = []
        cancel_at = None
        deadline = time.monotonic() + TIMEOUT

        def request(method, params):
            nonlocal request_id
            request_id += 1
            requests[request_id] = method
            process.send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            return request_id

        def notify(method, params):
            process.send({"jsonrpc": "2.0", "method": method, "params": params})

        def handle_server_request(ident, method, params):
            if method == "session/request_permission":
                options = params.get("options") or []
                writable = not job.get("review") and job["mode"] in ("workspace-write", "danger-full-access")
                preferred = ("allow_once", "allow_always") if writable else ("reject_once", "reject_always")
                chosen = next((opt for kind in preferred for opt in options
                               if isinstance(opt, dict) and opt.get("kind") == kind and opt.get("optionId")), None)
                outcome = {"outcome": "selected", "optionId": chosen["optionId"]} if chosen else {"outcome": "cancelled"}
                process.send({"jsonrpc": "2.0", "id": ident, "result": {"outcome": outcome}})
                return
            process.send({"jsonrpc": "2.0", "id": ident,
                          "error": {"code": -32601, "message": "Agent Desk does not support this method"}})

        try:
            request("initialize", {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "agent-desk", "title": "Agent Desk", "version": "0.1.0"},
            })
            while time.monotonic() < deadline:
                if control.cancel.is_set():
                    if phase < 2:
                        raise Cancelled("ACP Agent 已停止。")
                    if cancel_at is None and session_id:
                        notify("session/cancel", {"sessionId": session_id})
                        cancel_at = time.monotonic()
                    if cancel_at is not None and time.monotonic() - cancel_at > 5:
                        raise Cancelled("ACP Agent 已停止。")
                try:
                    event = process.events.get(timeout=0.12)
                except queue.Empty:
                    continue
                if event is None:
                    if control.cancel.is_set():
                        raise Cancelled("ACP Agent 已停止。")
                    detail = process.diagnostics()
                    raise RuntimeError(detail or "ACP Agent 在回合完成前退出。")
                method = event.get("method")
                params = event.get("params") or {}
                ident = event.get("id")
                if not method and ident is not None:
                    response_to = requests.pop(ident, None)
                    if response_to is None:
                        continue
                    if "error" in event:
                        if control.cancel.is_set():
                            raise Cancelled("ACP Agent 已停止。")
                        raise RuntimeError(_err(event["error"]))
                    result = event.get("result") or {}
                    if response_to == "initialize":
                        phase = 1
                        if session_id:
                            request("session/load", {"sessionId": session_id, "cwd": job["cwd"], "mcpServers": []})
                        else:
                            request("session/new", {"cwd": job["cwd"], "mcpServers": []})
                    elif response_to in ("session/new", "session/load"):
                        if isinstance(result, dict) and result.get("sessionId"):
                            session_id = result["sessionId"]
                        if not session_id:
                            raise RuntimeError("ACP Agent 未返回有效 sessionId。")
                        emit("session", session_id)
                        phase = 2
                        request("session/prompt", {
                            "sessionId": session_id,
                            "prompt": [{"type": "text", "text": job["prompt"]}],
                        })
                        emit("accepted", job["run_id"])
                    elif response_to == "session/prompt":
                        phase = 4
                        if control.cancel.is_set():
                            raise Cancelled("ACP Agent 已停止。")
                        if isinstance(result, dict):
                            if result.get("stopReason") == "cancelled":
                                raise Cancelled("ACP Agent 回合已取消。")
                            usage = measure(result.get("usage"))
                            if usage:
                                emit("usage", usage)
                        return
                    continue
                if method is None:
                    continue
                if ident is not None:
                    handle_server_request(ident, method, params)
                    continue
                if method == "session/update":
                    if params.get("sessionId") and session_id and params["sessionId"] != session_id:
                        continue
                    update = params.get("update") or {}
                    kind = update.get("sessionUpdate") or update.get("type")
                    if kind == "agent_message_chunk":
                        chunk = _acp_text(update.get("content")) if "content" in update else str(update.get("text") or "")
                        if chunk:
                            fragments.append(chunk)
                            emit("text", "".join(fragments))
                    elif kind in ("tool_call", "tool_call_update"):
                        call_id = str(update.get("toolCallId") or update.get("id") or "")
                        if not call_id:
                            continue
                        cmd = {"id": call_id}
                        title = update.get("title") or update.get("name")
                        if title:
                            cmd["name"] = str(title)
                        status = update.get("status") or ("running" if kind == "tool_call" else "")
                        if status:
                            cmd["status"] = {"in_progress": "running", "pending": "running"}.get(status, status)
                        output = _acp_text(update.get("content")) if "content" in update else ""
                        if not output and update.get("rawOutput") is not None:
                            raw = update["rawOutput"]
                            output = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
                        if output:
                            cmd["output"] = output[:12000]
                        emit("command", cmd)
            raise RuntimeError("ACP Agent 回合超时。")
        finally:
            if phase < 4:
                process.stop()
            process.close()


class Trae(Codex):
    provider_label = "Trae"

    @staticmethod
    def open_server(cwd, settings):
        return Process([native_cli("trae", settings), "app-server", "--listen", "stdio://"], cwd)


class Antigravity:
    @staticmethod
    def run(job, emit, control):
        mode = "plan" if job["mode"] == "read-only" else "accept-edits"
        command = [native_cli("antigravity", job.get("settings")), "--mode", mode, "--sandbox", "--disable-slash-commands",
                   "--input-format", "stream-json", "--output-format", "stream-json",
                   "--settings", json.dumps({"toolPermission": "request-review", "allowNonWorkspaceAccess": False})]
        if job.get("model"):
            command += ["--model", job["model"]]
        if job.get("native_id"):
            command += ["--conversation", job["native_id"]]
        proc = Process(command, job["cwd"])
        seen = set()
        fragments = []
        session = job.get("native_id")
        ended = False
        deadline = time.monotonic() + TIMEOUT
        try:
            proc.send({"event": "user", "message": {"content": job["prompt"]}})
            proc.child.stdin.close()
            while time.monotonic() < deadline:
                if control.cancel.is_set():
                    raise Cancelled("Antigravity 已停止。")
                try:
                    event = proc.events.get(timeout=.15)
                except queue.Empty:
                    continue
                if event is None:
                    raise RuntimeError(proc.diagnostics() or "Antigravity CLI 未返回完成回执。")
                kind = event.get("event")
                if kind == "init":
                    ident = event.get("conversation_id")
                    if ident:
                        if session and ident != session:
                            raise RuntimeError("Antigravity 返回的会话与绑定不一致。")
                        session = ident
                        emit("session", ident)
                        emit("accepted", job["run_id"])
                elif kind == "step_update":
                    step = event.get("step_update") or {}
                    if step.get("step_type") == "agent_response" and isinstance(step.get("text_delta"), str):
                        fragments.append(step["text_delta"])
                        emit("text", "".join(fragments))
                    key = step.get("step_index")
                    done = step.get("state") == "DONE"
                    if step.get("step_type") == "tool" and key is not None:
                        info = step.get("tool_info") or {}
                        params = info.get("parameters") or {}
                        name = params.get("CommandLine") or step.get("tool_name") or info.get("name") or "工具"
                        output = info.get("output") or ""
                        emit("command", {"id": f"agy-{key}", "name": name, "status": "completed" if done else "running",
                                         "output": str(output)[:12000]})
                    if done and key is not None and key not in seen:
                        seen.add(key)
                        usage = measure(step.get("usage"))
                        if usage:
                            emit("usage_delta", usage)
                elif kind == "result":
                    result = event.get("result") or {}
                    if result.get("status") in ("CANCELED", "INTERRUPTED"):
                        raise Cancelled(_err(result.get("error")) if result.get("error") else "Antigravity 回合已中断。")
                    if result.get("status") != "SUCCESS":
                        raise RuntimeError(_err(result.get("error")))
                    if not session or (result.get("conversation_id") and result["conversation_id"] != session):
                        raise RuntimeError("Antigravity 缺少有效的会话回执。")
                    reply = result.get("response") or "".join(fragments)
                    if not reply.strip():
                        raise RuntimeError("Antigravity 未返回有效回复。")
                    if not job.get("native_id"):
                        usage = measure(result.get("usage"))
                        if usage:
                            emit("usage", usage)
                    emit("text", reply)
                    ended = True
                    return
            raise RuntimeError("Antigravity CLI 执行超时。")
        finally:
            if not ended:
                proc.stop()
            proc.close()


def _probe_binary(provider, settings):
    if provider == "codex":
        return codex_command(settings)[0]
    if provider == "claude":
        return claude_command(settings)[0]
    if provider == "workbuddy":
        cmd = workbuddy_command()
        return cmd[1] if len(cmd) > 1 else cmd[0]
    if provider in ("trae", "antigravity"):
        return native_cli(provider, settings)
    raise RuntimeError("未知提供商。")


def diagnose_agents(settings=None):
    settings = settings or {}
    login_hints = {
        "claude": "若未登录请运行 claude /login 或配置 ANTHROPIC_API_KEY。",
        "workbuddy": "若未登录请点击登录 WorkBuddy 完成授权。",
        "trae": "若未登录请运行 traecli login。",
        "antigravity": "若未登录请运行 agy 完成登录。",
    }
    report = []
    for provider in ("codex", "claude", "deepseek", "workbuddy", "trae", "antigravity", "acp"):
        label = PROVIDERS[provider]
        if provider == "deepseek":
            try:
                dsh_bin = dsh_command(settings)[0]
                dsh_err = ""
            except RuntimeError as exc:
                dsh_bin = ""
                dsh_err = str(exc)
            bridge_ok = False
            try:
                bridge.Client().health()
                bridge_ok = True
            except Exception:
                bridge_ok = False
            installed = bool(dsh_bin or bridge_ok)
            if bridge_ok and dsh_bin:
                status = "DSH Desktop 桥接已连接 · Headless 可用"
                hint = ""
            elif bridge_ok:
                status = "DSH Desktop 桥接已连接"
                hint = "未检测到 DSH Headless，仅可使用 Desktop 模式。"
            elif dsh_bin:
                status = "DSH Headless 可用（Desktop 桥接未连接）"
                hint = "如需桌面端实时同步，请启动 DSH Desktop 并启用桥接插件。"
            else:
                status = "未安装且 Desktop 桥接未连接"
                hint = dsh_err
            report.append({
                "provider": provider, "label": label, "installed": installed, "ready": installed,
                "binary": dsh_bin or ("bridge" if bridge_ok else ""), "status": status, "hint": hint,
                "can_login": False,
            })
            continue
        if provider == "acp":
            try:
                cmd = acp_command(settings)
            except RuntimeError as exc:
                report.append({
                    "provider": provider, "label": label, "installed": False, "ready": False,
                    "binary": "", "status": "未配置", "hint": str(exc), "can_login": False,
                })
                continue
            exe = cmd[0]
            available = Path(exe).is_file() or bool(shutil.which(exe))
            report.append({
                "provider": provider, "label": label, "installed": available, "ready": available,
                "binary": " ".join(cmd),
                "status": "已配置 ACP 命令" if available else "命令不可用",
                "hint": "" if available else f"找不到可执行文件：{exe}",
                "can_login": False,
            })
            continue
        try:
            binary = _probe_binary(provider, settings)
            can_login = provider in login_hints
            report.append({
                "provider": provider, "label": label, "installed": True, "ready": True,
                "binary": binary, "status": "已检测到 CLI", "hint": login_hints.get(provider, ""),
                "can_login": can_login,
            })
        except RuntimeError as exc:
            report.append({
                "provider": provider, "label": label, "installed": False, "ready": False,
                "binary": "", "status": "未安装", "hint": str(exc), "can_login": False,
            })
    return report


ADAPTERS = {
    "workbuddy": WorkBuddy,
    "codex": Codex,
    "claude": ClaudeCode,
    "deepseek": DeepSeek,
    "deepseek_desktop": DeepSeekDesktop,
    "trae": Trae,
    "antigravity": Antigravity,
    "acp": ACP,
}
