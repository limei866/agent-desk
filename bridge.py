"""Client for the Agent Desk bridge running inside DeepSeek Harness Desktop.

The bridge plugin writes a discovery file with a loopback URL and a bearer
token. This module only uses the Python standard library and never starts a
Harness runtime; it attaches to the one the user already has open.
"""

import json
import os
import queue
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


DEFAULT_STATE = os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/AppData/Local"),
    "AgentDesk",
    "bridge.json",
)

PROTOCOL = 1
CONNECT_TIMEOUT = 4
REQUEST_TIMEOUT = 45


class BridgeError(RuntimeError):
    """A bridge call failed; `code` is the wire code when one was supplied."""

    def __init__(self, message, code="bridge/error", status=None):
        super().__init__(message)
        self.code = code
        self.status = status


class BridgeUnavailable(BridgeError):
    """The Desktop app or the bridge plugin is not reachable."""


def _quote(value):
    return urllib.parse.quote(str(value), safe="")


class Client:
    """One bridge connection description, re-read on demand."""

    def __init__(self, state_file=None):
        self.state_file = state_file or os.environ.get("AGENT_DESK_BRIDGE_STATE") or DEFAULT_STATE
        self._state = None
        self._state_mtime = None
        self._lock = threading.Lock()

    # ---- discovery ---------------------------------------------------------

    def state(self, refresh=False):
        """Read the discovery file, refreshing when Desktop rewrote it."""
        with self._lock:
            try:
                mtime = os.path.getmtime(self.state_file)
            except OSError as exc:
                raise BridgeUnavailable(
                    "没有找到 DeepSeek Harness 桌面桥接。请确认 DSH 桌面已启动，并在插件里启用 Agent Desk 桥接。"
                ) from exc
            if refresh or self._state is None or self._state_mtime != mtime:
                try:
                    with open(self.state_file, encoding="utf-8") as stream:
                        value = json.load(stream)
                except (OSError, ValueError) as exc:
                    raise BridgeUnavailable(f"无法读取桌面桥接配置：{exc}") from exc
                if not isinstance(value, dict) or not value.get("url") or not value.get("token"):
                    raise BridgeUnavailable("桌面桥接尚未就绪（缺少 url 或 token）。请重启 DeepSeek Harness 桌面端。")
                if value.get("protocol") != PROTOCOL:
                    raise BridgeUnavailable(
                        f"桌面桥接协议版本不兼容：应用需要 {PROTOCOL}，实际 {value.get('protocol')}。"
                    )
                self._state = value
                self._state_mtime = mtime
            return self._state

    def invalidate(self):
        with self._lock:
            self._state = None
            self._state_mtime = None

    @property
    def base_url(self):
        return self.state()["url"].rstrip("/")

    # ---- HTTP --------------------------------------------------------------

    def request(self, method, path, body=None, timeout=REQUEST_TIMEOUT):
        """Call one bridge route and return its JSON payload."""
        state = self.state()
        data = None
        headers = {"Authorization": "Bearer " + state["token"], "Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        request = urllib.request.Request(state["url"].rstrip("/") + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            payload = {}
            try:
                payload = json.loads(exc.read().decode("utf-8"))
            except (ValueError, OSError):
                pass
            error = payload.get("error") if isinstance(payload, dict) else None
            code = (error or {}).get("code", "http-%d" % exc.code)
            message = (error or {}).get("message") or "桌面桥接返回 HTTP %d。" % exc.code
            if exc.code == 401:
                self.invalidate()
            if exc.code in (502, 503, 504):
                raise BridgeUnavailable(message)
            raise BridgeError(message, code, exc.code) from exc
        except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError) as exc:
            self.invalidate()
            raise BridgeUnavailable(f"无法连接 DeepSeek Harness 桌面端：{exc}") from exc
        try:
            value = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise BridgeError("桌面桥接返回了无法解析的响应。") from exc
        if isinstance(value, dict) and value.get("ok") is False:
            error = value.get("error") or {}
            raise BridgeError(error.get("message") or "桌面桥接拒绝了请求。", error.get("code", "bridge/error"))
        return value

    # ---- routes ------------------------------------------------------------

    def health(self):
        return self.request("GET", "/agent-desk/health", timeout=CONNECT_TIMEOUT)

    def sessions(self):
        return self.request("GET", "/agent-desk/sessions").get("sessions", [])

    def create_session(self, cwd, agent_preset=None):
        body = {"cwd": cwd}
        if agent_preset:
            body["agentPreset"] = agent_preset
        return self.request("POST", "/agent-desk/sessions", body)

    def prompt(self, session_id, text, request_id):
        return self.request("POST", "/agent-desk/prompt", {
            "sessionId": session_id, "text": text, "requestId": request_id,
        })

    def cancel(self, session_id):
        return self.request("POST", "/agent-desk/cancel", {"sessionId": session_id})

    def history(self, session_id, after_seq=0, limit=200):
        return self.request(
            "GET",
            "/agent-desk/history?sessionId=%s&afterSeq=%d&limit=%d" % (_quote(session_id), after_seq, limit),
        )

    def permissions(self, session_id):
        return self.request("GET", "/agent-desk/permissions?sessionId=" + _quote(session_id))

    def set_permissions(self, session_id, preset):
        return self.request("POST", "/agent-desk/permissions", {"sessionId": session_id, "preset": preset})

    def models(self, timeout=REQUEST_TIMEOUT):
        return self.request("GET", "/agent-desk/models", timeout=timeout)

    def select_model(self, session_id, provider, model, reasoning_effort=None):
        body = {"sessionId": session_id, "provider": provider, "model": model}
        if reasoning_effort:
            body["reasoningEffort"] = reasoning_effort
        return self.request("POST", "/agent-desk/model", body)

    def watch(self, session_id, watch=True):
        return self.request("POST", "/agent-desk/watch", {"sessionId": session_id, "watch": watch})

    def approvals(self, session_id=None):
        path = "/agent-desk/approvals"
        if session_id:
            path += "?sessionId=" + _quote(session_id)
        return self.request("GET", path).get("approvals", [])

    def decide(self, approval_id, decision):
        return self.request("POST", "/agent-desk/approval", {"approvalId": approval_id, "decision": decision})

    # ---- streaming ---------------------------------------------------------

    def stream(self, session_id, since=None):
        """Open an SSE stream; returns a `Stream` whose events are read from a queue."""
        return Stream(self, session_id, since)


class Stream:
    """SSE reader on a background thread.

    A desktop approval can wait for minutes, so the socket timeout is short and
    the reader treats a read timeout as an idle heartbeat rather than an error.
    """

    def __init__(self, client, session_id, since=None, timeout=60):
        self.client = client
        self.session_id = session_id
        self.since = since
        self.timeout = timeout
        self.events = queue.Queue()
        self.response = None
        self.closed = threading.Event()
        self.thread = None
        self.error = None
        self._start()

    def _start(self):
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()

    def _read(self):
        try:
            state = self.client.state()
            path = "/agent-desk/events?sessionId=" + _quote(self.session_id)
            if self.since is not None:
                path += "&since=%d" % int(self.since)
            request = urllib.request.Request(
                state["url"].rstrip("/") + path,
                headers={"Authorization": "Bearer " + state["token"], "Accept": "text/event-stream"},
            )
            self.response = urllib.request.urlopen(request, timeout=self.timeout)
            while not self.closed.is_set():
                raw = self.response.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if not line.startswith("data: "):
                    continue
                try:
                    value = json.loads(line[6:])
                except ValueError:
                    continue
                if isinstance(value, dict):
                    self.events.put(value)
        except Exception as exc:  # the response may be closed from another thread
            if not self.closed.is_set():
                self.error = exc
                self.events.put({"type": "__stream_error__", "message": str(exc)})
        finally:
            try:
                if self.response is not None:
                    self.response.close()
            except OSError:
                pass
            if not self.closed.is_set():
                self.events.put({"type": "__stream_closed__"})

    def get(self, timeout=0.2):
        try:
            return self.events.get(timeout=timeout)
        except queue.Empty:
            return None

    def close(self):
        """Stop the reader without blocking on a socket another thread is reading.

        Closing the HTTP response from this thread can wait for the socket lock
        on Windows (the reader is inside `readinto`). Shutting the underlying
        socket down unblocks that read and lets the reader close the response.
        """
        self.closed.set()
        response = self.response
        if response is not None:
            try:
                sock = response.fp.raw._sock
            except AttributeError:
                sock = None
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        if self.thread is not None:
            self.thread.join(timeout=2)


def probe():
    """Return a short human-readable connection status for the UI."""
    client = Client()
    try:
        health = client.health()
    except BridgeError as exc:
        return False, str(exc), None
    version = (health.get("plugin") or {}).get("version", "?")
    dsh = (health.get("dsh") or {}).get("version") or "桌面端"
    return True, f"DSH {dsh} · 桥接 {version}", health
