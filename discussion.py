"""Bounded, read-only member discussions across a room's task history."""
import json
import re

MAX_TURNS = 6
OPEN = chr(96) * 3
REQUEST = re.compile(r"(?ms)^" + OPEN + r"discussion[ \t]*\n(.+?)\n" + OPEN + r"[ \t]*\Z")


def prompt(store, task, meta):
    names = [m["label"] for m in store.members(task["room"]) if m["id"] in meta["roster"]]
    previous = store.message(task["quote"]) if task["quote"] else None
    return [
        "讨论目标：" + store.message(meta["root"])["body"] if meta.get("root") else "讨论目标：" + task["body"],
        "上一位成员的问题或结论：" + json.dumps(previous["body"][:4000], ensure_ascii=False)
        if previous else "",
        "当前请求：" + task["body"],
        "这是只读讨论。结合房间近期任务，回答问题或给出结论。"
        "若需要另一位成员继续，请在末尾单独输出 "
        + OPEN + 'discussion 代码块，内容为 {"to":"成员昵称","question":"问题"}。'
        "可参与的人：" + "、".join(names) + f"。剩余自动交接 {MAX_TURNS - meta['turn']} 次。",
    ]


def advance(store, run, task, meta):
    if run["state"] != "completed" or meta["turn"] >= MAX_TURNS:
        return
    reply = store.message(run["reply"])
    match = REQUEST.search(reply["body"].strip())
    if not match:
        return
    root = meta.get("root", task["id"])
    current = store.room(task["room"])
    if not current or current["archived"]:
        return
    try:
        request = json.loads(match[1])
        if not isinstance(request, dict) or set(request) != {"to", "question"}:
            raise ValueError()
        question = request["question"]
        if not isinstance(question, str) or not 0 < len(question.strip()) <= 2000:
            raise ValueError()
        recipient = next((m for m in store.members(task["room"]) if m["label"] == request["to"]
                          and m["id"] in meta["roster"] and m["id"] != run["member"]), None)
        if not recipient:
            raise ValueError()
    except ValueError:
        store._message(task["room"], "讨论", "notice", "交接对象或问题无效，讨论已结束。", root)
        return
    source = store.member(run["member"])
    data = {"root": root, "turn": meta["turn"] + 1, "roster": meta["roster"], "to": [recipient["label"]]}
    message = store._message(task["room"], source["label"], "discussion", question.strip(), reply["id"], data)
    store._queue(task["room"], recipient["id"], message)
