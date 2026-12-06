"""Live acceptance test with two independent rooms and real provider adapters."""

import json
import os
import sys
import time
from pathlib import Path

from engine import Engine
from store import Store

root = Path(sys.argv[1]).resolve()
root.mkdir(parents=True, exist_ok=True)
directory = root / "work"
directory.mkdir(exist_ok=True)
store = Store(root / "acceptance.sqlite")
engine = Engine(store)
codex = {"label": "Codex", "provider": "codex", "model": "", "mode": "workspace-write"}
deep = {"label": "DeepSeek", "provider": "deepseek", "model": "", "mode": "read-only"}
project = store.add_project("Acceptance", directory)
room_a = store.add_room(project, "Room A", "room", [codex, deep])
room_b = store.add_room(project, "Room B", "direct", [deep])
a_c, a_d = store.members(room_a)
b_d, = store.members(room_b)


def wait(room, *expected):
    deadline = time.monotonic() + 105
    failed = False
    while time.monotonic() < deadline:
        engine.tick()
        if not store.active_runs(room):
            break
        for row in store.active_runs(room):
            for request in store.run(row["id"])["detail"].get("approvals", {}):
                engine.approval(row["id"], request, False)
        time.sleep(0.14)
    else:
        engine.stop(room)
        stop_until = time.monotonic() + 13
        while engine.tasks and time.monotonic() < stop_until:
            engine.tick()
            time.sleep(0.15)
        print("Timeout", room, flush=True)
        failed = True
    for item in store.messages(room):
        if item["kind"] == "reply":
            run = store.run(json.loads(item["meta"])["run"])
            print(item["author"], run["state"], (run["error"] or item["body"])[:420], flush=True)
            failed |= run["state"] != "completed"
    body = "\n".join(x["body"] for x in store.messages(room))
    if failed or any(fragment.casefold() not in body.casefold() for fragment in expected):
        raise AssertionError("Acceptance did not meet requirements.")


mode = os.getenv("AGENT_DESK_SMOKE", "full")
if mode == "codex":
    _, _ = store.post(room_a, "在当前工作目录创建 desk-proof.txt，写入 DESK-742。然后运行命令读取文件验证。只操作这个文件，最后报告结果。", [a_c["id"]])
    wait(room_a, "DESK-742")
    assert "DESK-742" in (directory / "desk-proof.txt").read_text()
elif mode == "dsh":
    store.post(room_a, "记住下面这词作为本对话暗号。只回复这个词，不调用工具。桔梗四七", [a_d["id"]])
    wait(room_a, "桔梗四七")
    store.post(room_b, "这个新对话的暗号是远山八三。只回复暗号，不调用工具。", [b_d["id"]])
    wait(room_b, "远山八三")
    store.close()
    store = Store(root / "acceptance.sqlite")
    engine = Engine(store)
    assert store.member(a_d["id"])["native_id"] != store.member(b_d["id"])["native_id"]
    store.post(room_a, "只回复本会话第一轮的暗号，不调用工具。", [a_d["id"]])
    wait(room_a, "桔梗四七")
    assert [m for m in store.messages(room_a) if m["kind"] == "reply"][-1]["body"].strip() == "桔梗四七"
else:
    store.post(room_a, "在工作目录创建 desk-proof.txt，写 DESK-917，并运行命令读取验证，最后报告结果。只动这个文件。", [a_c["id"]], a_d["id"])
    wait(room_a, "DESK-917")
    assert "DESK-917" in (directory / "desk-proof.txt").read_text()
    delivered = store.messages(room_a)
    assert any(m["kind"] == "handoff" for m in delivered)
    codex_reply = next(m for m in delivered if m["author"] == "Codex" and m["kind"] == "reply")
    details = store.run(json.loads(codex_reply["meta"])["run"])["detail"]
    assert any(c.get("exit") == 0 and "DESK-917" in c.get("output", "") for c in details["commands"].values())
    assert details.get("diff") or details.get("files")
    review = next(m for m in delivered if m["author"] == "DeepSeek" and m["kind"] == "reply")
    assert "DESK-917" in review["body"] or "desk-proof.txt" in review["body"]
    assert store.member(a_c["id"])["native_id"] and store.member(a_d["id"])["native_id"]
    store.post(room_b, "只回复本房间暗号：晚霞九四。", [b_d["id"]])
    wait(room_b, "晚霞九四")
    store.close()
    store = Store(root / "acceptance.sqlite")
    engine = Engine(store)
    assert len(store.rooms()) >= 2
    store.post(room_b, "只重复你这个会话上次回复的暗号。", [b_d["id"]])
    wait(room_b, "晚霞九四")
    assert "晚霞九四" in store.messages(room_b)[-1]["body"]
store.close()
print("LIVE ACCEPTANCE PASSED", flush=True)
