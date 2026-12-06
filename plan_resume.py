"""Persist the exact work outstanding when a plan is interrupted."""
import json
from datetime import datetime, timezone


def capture(store, room=None):
    candidates = store.rows("""SELECT m.id,m.room,m.meta FROM messages m JOIN rooms h ON h.id=m.room
        WHERE m.kind='plan' AND h.archived=0 AND (? IS NULL OR m.room=?)
        AND CASE WHEN json_valid(m.meta) THEN
          coalesce(json_extract(m.meta,'$.batch.finished'),0)=0
        ELSE 0 END""", (room, room))
    count = 0
    for plan in candidates:
        data = json.loads(plan["meta"])
        runs = store.rows("""SELECT r.id,r.member,r.message,r.state,t.kind
                FROM runs r JOIN messages t ON r.message=t.id
                WHERE r.room=? AND (t.quote=? OR t.id=?) AND r.state IN ('queued','running') ORDER BY r.rowid""",
                          (plan["room"], plan["id"], plan["id"]))
        if not runs:
            continue
        existing = store.one("SELECT runs FROM plan_recovery WHERE root=?", plan["id"])
        if existing and not any(r["state"] == "running" for r in runs):
            continue
        store.db.execute("INSERT OR REPLACE INTO plan_recovery VALUES (?,?,?,?,?)",
                         (plan["id"], plan["room"], json.dumps(data, ensure_ascii=False),
                          json.dumps(runs, ensure_ascii=False), datetime.now(timezone.utc).isoformat()))
        count += 1
    return count


def restore(store, root, allow_running):
    record = store.one("SELECT * FROM plan_recovery WHERE root=?", root)
    if not record:
        raise ValueError("这条计划没有可恢复的进度。")
    room = store.room(record["room"])
    if not room or room["archived"]:
        raise ValueError("请先恢复此房间。")
    if store.active_runs(room["id"]):
        raise ValueError("请等房间当前任务结束，再恢复这条计划。")
    runs = json.loads(record["runs"])
    if any(r["state"] == "running" for r in runs) and not allow_running:
        raise ValueError("有任务已开始执行。核对工作区后才能重试这些任务。")
    for run in runs:
        member = store.member(run["member"])
        if not member or not member["attached"]:
            raise ValueError("原执行成员已离开房间，无法恢复此计划。")
    data = json.loads(record["batch"])
    # Older terminal turns continue to point to their original replies.
    replacements = {run["id"]: store._queue(room["id"], run["member"], run["message"]) for run in runs}
    batch = data.get("batch")
    if batch:
        for task in batch["tasks"]:
            for key in ("run", "work_run", "check_run"):
                if task.get(key) in replacements:
                    task[key] = replacements[task[key]]
            for question in task.get("consultations", []):
                if question.get("continuation_run") in replacements:
                    question["continuation_run"] = replacements[question["continuation_run"]]
        for key in ("replan_run", "verifier_run", "acceptance_run", "report_run"):
            if batch.get(key) in replacements:
                batch[key] = replacements[batch[key]]
        data["children"] = [t["run"] for t in batch["tasks"] if t.get("run")]
    store.db.execute("UPDATE messages SET meta=? WHERE id=?", (json.dumps(data, ensure_ascii=False), root))
    store.db.execute("DELETE FROM plan_recovery WHERE root=?", (root,))
    store._message(room["id"], "房间", "notice", f"已恢复 {len(runs)} 个未完成回合。", root)
    return len(runs)
