"""WorkBuddy Open API access to the account's desktop local assistant."""
import json
import os
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = "https://www.workbuddy.cn/openapi/v2/localassistant"


def call(path="", *, query=None, body=None):
    token = os.getenv("AGENT_DESK_WORKBUDDY_TOKEN", "").strip()
    if not token:
        raise ValueError("WorkBuddy 开放平台尚未授权。需要配置本地助理访问令牌。")
    url = ROOT + path + ("?" + urlencode(query) if query else "")
    headers = {"Accept": "application/json"}
    payload = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = Request(url, data=payload, headers=headers)
    request.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with urlopen(request, timeout=20) as response:
            raw = response.read(4_000_001)
    except HTTPError as exc:
        raise ValueError(f"WorkBuddy 平台返回 HTTP {exc.code}。请核对授权范围与令牌有效期。") from exc
    except URLError as exc:
        raise ValueError("无法连接 WorkBuddy 开放平台。") from exc
    if len(raw) > 4_000_000:
        raise ValueError("WorkBuddy 历史响应过大，请减少同步条数。")
    result = json.loads(raw)
    if result.get("code") != 0:
        raise ValueError(f"WorkBuddy 平台拒绝当前操作（返回码 {result.get('code')}）。")
    return result.get("data") or {}


def online():
    return call().get("online") is True


def history(after=None):
    query = {"message_id": after} if after else {"limit": 40, "offset": 0}
    return call("/message", query=query).get("messages", [])


def send(text):
    if not text.strip() or len(text) > 12000:
        raise ValueError("请输入消息，最长 12000 字。")
    return call("/message", body={"content": text.strip(), "msg_type": "text"})["message_id"]


def import_history(store, room, items):
    with store.db:
        count = 0
        for item in sorted(items, key=lambda m: (m.get("created_at") or "", m.get("message_id") or "")):
            ident, kind = item.get("message_id"), item.get("msg_type")
            if not ident or kind != "text" or item.get("role") not in ("assistant", "user"):
                continue
            if store.one("SELECT message FROM external_history WHERE room=? AND source=? AND external_id=?",
                         room, "workbuddy", ident):
                continue
            text = "\n".join(part for part in item.get("content", []) if isinstance(part, str)).strip()
            if not text:
                continue
            who = "WorkBuddy 本地助理" if item["role"] == "assistant" else "WorkBuddy 桌面 · 你"
            msg = store._message(room, who, "history", text, detail={"source": "workbuddy"})
            store.db.execute("INSERT INTO external_history VALUES (?,?,?,?)", (room, "workbuddy", ident, msg))
            count += 1
        return count
