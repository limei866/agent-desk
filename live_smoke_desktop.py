"""Live acceptance test for the DSH Desktop native bridge.

Usage: python -B live_smoke_desktop.py <empty test directory>

It attaches to the already-running DeepSeek Harness Desktop, creates a native
session, performs a real file write, a real approval, a native permission
switch, a Desktop-originated turn, and a restart/reuse check.
"""

import json
import os
import sys
import time
from pathlib import Path

import bridge
from engine import Engine
from store import Store

root = Path(sys.argv[1]).resolve()
root.mkdir(parents=True, exist_ok=True)
work = root / "work"
work.mkdir(exist_ok=True)
state = root / "desktop.sqlite"

client = bridge.Client()
health = client.health()
print("Bridge", health.get("plugin"), "DSH", (health.get("dsh") or {}).get("version"), flush=True)

store = Store(state)
engine = Engine(store)
project = store.add_project("Desktop acceptance", work)
room = store.add_room(project, "Desktop room", "room", [{
    "provider": "deepseek", "label": "DeepSeek Desktop", "model": "",
    "mode": "workspace-write", "approval": "on-request",
    "connection_mode": "desktop", "native_preset": "workspace-write",
}])
member, = store.members(room)
engine.watch_member(member["id"])


def drain(room_id, expect_text=None, approve=True, timeout=180):
    deadline = time.monotonic() + timeout
    approved = 0
    while time.monotonic() < deadline:
        engine.tick()
        for run_id, task in list(engine.tasks.items()):
            for approval_id, approval in list(task["detail"].get("approvals", {}).items()):
                decidable = approval["params"].get("decidable", True)
                print("approval", "decidable" if decidable else "desktop-only",
                      (approval["params"].get("reason") or "")[:100], flush=True)
                if decidable and approve:
                    engine.approval(run_id, approval_id, True)
                    approved += 1
        if not store.active_runs(room_id) and not engine.tasks:
            break
        time.sleep(0.15)
    else:
        engine.stop(room_id)
        raise AssertionError("run did not settle in time")
    body = "\n".join(item["body"] for item in store.messages(room_id))
    if expect_text and expect_text.casefold() not in body.casefold():
        raise AssertionError("missing expected text %r in %r" % (expect_text, body[-800:]))
    return approved


# 1. A new native session, a real file write, and a native command.
store.post(room, "在工作目录创建 desktop-proof.txt，写入 DESKTOP-918；"
                 "然后运行命令读取它验证。只操作这个文件，最后报告结果。", [member["id"]])
drain(room, "desktop-proof.txt")
assert (work / "desktop-proof.txt").read_text(encoding="utf-8").strip() == "DESKTOP-918"
native = store.member(member["id"])["native_id"]
run = store.rows("SELECT * FROM runs ORDER BY rowid DESC LIMIT 1")[0]
detail = json.loads(run["detail"])
assert detail.get("connection") == "desktop" and native
assert any((c.get("output") or "").find("DESKTOP-918") >= 0 for c in detail.get("commands", {}).values()), detail
print("native session", native, "| commands", len(detail.get("commands", {})), flush=True)

# 2. The member permission is written into the native session and read back.
changed = client.set_permissions(native, "read-only")
assert changed.get("verified"), changed
assert client.permissions(native)["current"]["preset"] == "read-only"
client.set_permissions(native, "workspace-write")
assert client.permissions(native)["current"]["preset"] == "workspace-write"
print("permission round-trip ok", flush=True)

# 3. A real approval for a path outside the workspace, answered from Agent Desk.
outside = root / "desktop-outside.txt"
if outside.exists():
    outside.unlink()
before = len(store.messages(room))
store.post(room, "真实写入测试：把 DESKTOP-APPROVED 写入绝对路径 %s。"
                 "该路径在工作目录之外，需要额外授权。只做这一件事。" % outside, [member["id"]])
approved = drain(room)
assert approved >= 1, "no approval was routed to Agent Desk"
assert outside.read_text(encoding="utf-8").strip() == "DESKTOP-APPROVED"
print("approval answered from Agent Desk:", approved, flush=True)

# 4. A turn started outside Agent Desk (as if typed in DSH Desktop) appears here.
print("watchers", [(k, v["thread"].is_alive(), v["session"]) for k, v in engine.watchers.items()], flush=True)
client.prompt(native, "请只回复：DESKTOP-SYNC-OK。不要调用任何工具。", "desktop-sync-" + str(int(time.time())))
deadline = time.monotonic() + 120
while time.monotonic() < deadline:
    engine.tick()
    body = "\n".join(item["body"] for item in store.messages(room))
    if "DESKTOP-SYNC-OK" in body:
        break
    time.sleep(0.2)
else:
    print("messages", [(m["author"], m["kind"], (m["body"] or "")[:80]) for m in store.messages(room)], flush=True)
    print("history", [(e.get("type"), (e.get("text") or "")[:60]) for e in client.history(native)["events"]][-8:], flush=True)
    print("watchers after", [(k, v["thread"].is_alive()) for k, v in engine.watchers.items()], flush=True)
    raise AssertionError("Desktop-originated turn was not synced")
print("Desktop-originated turn synced", flush=True)

# 5. Reopening the store keeps the native binding and continues the same session.
store.close()
store = Store(state)
engine = Engine(store)
room = store.rooms()[0]["id"]
member = store.members(room)[0]
assert member["native_id"] == native
engine.watch_member(member["id"])
store.post(room, "只回复本会话第一轮写入的文件名，不调用工具。", [member["id"]])
drain(room, "desktop-proof.txt")
assert store.member(member["id"])["native_id"] == native
engine.stop_watchers()
store.close()
print("LIVE DESKTOP ACCEPTANCE PASSED", flush=True)
