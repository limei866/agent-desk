"""Read model lists from the same native runtimes that execute room turns."""
from concurrent.futures import Future
import queue
import re
import subprocess
import threading
import time

import agents
import bridge


def _app_server_models(cwd, settings, provider):
    runtime = agents.Trae if provider == "trae" else agents.Codex
    name = runtime.provider_label
    process = runtime.open_server(cwd, settings)
    deadline = time.monotonic() + 9

    def request(ident, method, params):
        process.send({"id": ident, "method": method, "params": params})
        while time.monotonic() < deadline:
            try:
                event = process.events.get(timeout=max(.01, deadline - time.monotonic()))
            except queue.Empty:
                break
            if event is None:
                raise RuntimeError(f"{name} App Server 在返回模型目录前退出。")
            if event.get("id") != ident or event.get("method"):
                continue
            if not isinstance(event.get("result"), dict):
                raise RuntimeError(f"{name} 未返回可读的模型目录。")
            return event["result"]
        raise RuntimeError(f"{name} 模型目录读取超时。")

    try:
        request(1, "initialize", {"clientInfo": {"name": "agent-desk", "title": "Agent Desk", "version": "0.1.0"}})
        process.send({"method": "initialized"})
        options = []
        params = {"includeHidden": False, "limit": 50}
        for ident in range(2, 8):
            page = request(ident, "model/list", params)
            for item in page.get("data", []):
                if not item.get("hidden") and item.get("model"):
                    options.append({"value": item["model"], "label": item.get("displayName") or item["model"],
                                    "default": item.get("isDefault") is True})
            cursor = page.get("nextCursor")
            if not cursor or cursor == params.get("cursor"):
                break
            params["cursor"] = cursor
        if not options and provider == "trae":
            raise RuntimeError("Trae CLI 尚未返回模型。请登录 CLI 后刷新列表。")
        return options
    finally:
        process.close()


_DEEPSEEK_HEADLESS_DEFAULTS = (
    {"value": "deepseek-flash", "label": "DeepSeek Flash", "default": True},
    {"value": "deepseek-chat", "label": "DeepSeek Chat", "default": False},
    {"value": "deepseek-reasoner", "label": "DeepSeek Reasoner", "default": False},
)

_CLAUDE_MODELS = (
    {"value": "sonnet", "label": "Claude Sonnet", "default": True},
    {"value": "opus", "label": "Claude Opus", "default": False},
    {"value": "haiku", "label": "Claude Haiku", "default": False},
)


def _deepseek_models(connection, settings):
    try:
        catalog = bridge.Client().models(timeout=8)
    except bridge.BridgeError:
        if connection == "headless":
            return [dict(item) for item in _DEEPSEEK_HEADLESS_DEFAULTS], "DeepSeek Headless (默认列表)"
        raise
    route = settings.get("dsh_route", "deepseek-account")
    default = catalog.get("default") or {}
    available = catalog.get("routableProviders")
    items = []
    for group in catalog.get("groups", []):
        provider = group["id"]
        if connection == "headless" and provider != route:
            continue
        if isinstance(available, list) and provider not in available:
            continue
        for model in group.get("models", []):
            native_id = model["id"]
            value = f"{provider}/{native_id}" if connection == "desktop" else native_id
            label = model.get("name") or native_id
            items.append({"value": value, "label": label, "group": group.get("name") or provider,
                          "default": provider == default.get("provider") and native_id == default.get("model")})
    return items, "DeepSeek Harness"


def _workbuddy_models(cwd):
    try:
        result = subprocess.run([*agents.workbuddy_command(), "--help"], cwd=cwd, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=12, creationflags=agents.HIDE)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("WorkBuddy 模型列表读取超时。可刷新或手填模型 ID。") from exc
    if result.returncode:
        raise RuntimeError("WorkBuddy Code CLI 无法返回模型列表。")
    field = re.search(r"(?ms)^[ \t]*--model[ \t]+<[^>]+>(.*?)(?=^[ \t]+--|\Z)", result.stdout)
    match = re.search(r"Currently supported:\s*\(([^)]+)\)", field[1]) if field else None
    if not match:
        raise RuntimeError("当前 WorkBuddy Code CLI 的帮助未公布模型列表。")
    values = (value.strip() for value in match[1].split(","))
    return [{"value": value, "label": value} for value in values if re.fullmatch(r"[\w./:-]+", value)]


def _antigravity_models(cwd, settings=None):
    try:
        result = subprocess.run([agents.native_cli("antigravity", settings), "models"], cwd=cwd, stdin=subprocess.DEVNULL,
                                capture_output=True, encoding="utf-8", errors="replace", timeout=20,
                                creationflags=agents.HIDE)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Antigravity 模型目录读取超时。请检查 CLI 登录后刷新。") from exc
    if result.returncode:
        message = (result.stderr + result.stdout).lower()
        if "sign in" in message or "authentication" in message:
            raise RuntimeError("Antigravity CLI 需要先登录 Google 账号。")
        raise RuntimeError("Antigravity CLI 未返回模型目录。请检查登录状态和网络。")
    options = []
    for line in result.stdout.splitlines():
        match = re.fullmatch(r"\s*([\w./:-]+)(?: *\t[ \t]*| {2,})(.+?)\s*", line)
        if match and match[1].lower() not in ("model", "slug", "id"):
            options.append({"value": match[1], "label": match[2]})
    if not options:
        raise RuntimeError("Antigravity CLI 未返回可选模型。")
    return options


def _claude_models(settings=None):
    agents.claude_command(settings)
    return [dict(item) for item in _CLAUDE_MODELS]


def _acp_models(settings):
    agents.acp_command(settings)
    return []


def discover(provider, connection, cwd, settings):
    if provider in ("codex", "trae"):
        return _app_server_models(cwd, settings, provider), f"{agents.PROVIDERS[provider]} App Server"
    if provider == "claude":
        return _claude_models(settings), "Claude Code CLI"
    if provider == "antigravity":
        return _antigravity_models(cwd, settings), "Antigravity CLI"
    if provider == "deepseek":
        return _deepseek_models(connection, settings)
    if provider == "workbuddy":
        return _workbuddy_models(cwd), "WorkBuddy Code CLI"
    if provider == "acp":
        return _acp_models(settings), "ACP Runtime"
    raise ValueError("该成员没有可用的模型目录。")


class Catalog:
    """Cache background lookups without delaying room dispatch or SQLite operations."""

    def __init__(self):
        self.jobs = {}

    def poll(self, provider, connection, cwd, settings, refresh=False):
        acp = settings.get("acp_command")
        if isinstance(acp, list):
            acp = tuple(acp)
        cli_path = settings.get(f"cli_path:{provider}")
        key = (provider, connection, str(cwd), settings.get("dsh_route"), settings.get("codex_proxy"), acp, cli_path)
        future, started = self.jobs.get(key, (None, 0))
        now = time.monotonic()
        if future is None or (future.done() and (refresh or now - started > 300)):
            if sum(not job.done() for job, _ in self.jobs.values()) >= 3:
                return {"state": "loading"}
            self.jobs = {k: pair for k, pair in self.jobs.items() if not pair[0].done() or now - pair[1] <= 300}
            future = Future()
            self.jobs[key] = (future, now)

            def collect():
                try:
                    models, source = discover(provider, connection, cwd, settings)
                    unique = {option["value"]: option for option in models}
                    future.set_result({"state": "ready", "models": list(unique.values()), "source": source})
                except Exception as exc:
                    future.set_result({"state": "error", "error": str(exc)[:400]})

            threading.Thread(target=collect, daemon=True).start()
        return future.result() if future.done() else {"state": "loading"}
