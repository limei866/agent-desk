"""任务内多轮协作可视化验收：按任务聚合问答、轮次、历史区分与主时间线标记。

只写数据库与看板 UI，不启动任何 Agent，也不改后端协议。
"""

import importlib.util
import json
import tempfile
import tkinter as tk
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path

import managed
from store import Store
from task_board import TaskBoard, collaboration_mark, consultation_round, parse_meta

CODEX = {"provider": "codex", "label": "Codex", "model": "test-model", "mode": "workspace-write"}
DEEPSEEK = {"provider": "deepseek", "label": "DeepSeek", "model": "", "mode": "read-only",
            "connection_mode": "headless", "approval": "never"}


def load_desktop():
    """desktop.pyw 不是 .py，按源码文件加载，只取纯函数做回归。"""
    path = Path(__file__).with_name("desktop.pyw")
    loader = SourceFileLoader("desktop_for_dialogue_test", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class FakeEngine:
    def __init__(self):
        self.paused_rooms = set()
        self.calls = []

    def manage(self, root_id, task_no, action, member_id=None):
        self.calls.append((root_id, task_no, action, member_id))


class FakeDesk:
    def __init__(self, root, store, engine):
        self.root = root
        self.store = store
        self.engine = engine
        self.detail_calls = []
        self.refreshed = 0

    def details(self, run_id):
        self.detail_calls.append(run_id)

    def refresh_room(self):
        self.refreshed += 1


class BoardDialogueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "test.sqlite")
        self.addCleanup(self.store.close)
        project = self.store.add_project("Project", self.tmp.name)
        self.room = self.store.add_room(project, "Dialogue", "room", [CODEX, DEEPSEEK])
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.engine = FakeEngine()
        self.desk = FakeDesk(self.root, self.store, self.engine)

    def board(self):
        board = TaskBoard(self.desk, self.room)
        self.addCleanup(board.close)
        return board

    def set_meta(self, message_id, updates):
        meta = parse_meta(self.store.message(message_id)["meta"])
        meta.update(updates)
        with self.store.db:
            self.store.db.execute("UPDATE messages SET meta=? WHERE id=?",
                                  (json.dumps(meta, ensure_ascii=False), message_id))

    def plan(self, goal="goal"):
        owner = self.store.members(self.room)[0]
        plan, _ = self.store.post(self.room, goal, [owner["id"]], lead=True, reviewer="Codex")
        run = next(r for r in self.store.queued() if self.store.run(r)["message"] == plan)
        self.store.start(run)
        value = {"tasks": [{"member": "DeepSeek", "task": "first"},
                           {"member": "Codex", "task": "second"}],
                 "reviewer": "Codex", "criteria": "verify"}
        self.store.update_run(run, text=json.dumps(value, ensure_ascii=False))
        self.store.finish(run, "completed")
        return plan

    def item(self, plan, no):
        for task in parse_meta(self.store.message(plan)["meta"])["batch"]["tasks"]:
            if task["no"] == no:
                return task
        raise AssertionError("任务不存在")

    def ask(self, plan, no, question, target="Codex", round_no=None):
        """执行者输出求助块，后端生成 consultation 消息并排队答复。"""
        run = self.item(plan, no)["run"]
        self.store.start(run)
        block = json.dumps({"to": target, "question": question}, ensure_ascii=False)
        self.store.update_run(run, text=f"working\n```consultation\n{block}\n```")
        self.store.finish(run, "completed")
        message = self.item(plan, no)["consultation"]["message"]
        if round_no is not None:
            self.set_meta(message, {"consultation_no": round_no})
        return message

    def answer(self, plan, no, text):
        run = self.item(plan, no)["run"]
        self.store.start(run)
        self.store.update_run(run, text=text)
        self.store.finish(run, "completed")

    def continue_task(self, plan, no, text="done"):
        run = self.item(plan, no)["run"]
        self.store.start(run)
        self.store.update_run(run, text=text)
        self.store.finish(run, "completed")

    def fail_continuation(self, plan, no, reason="续做失败"):
        run = self.item(plan, no)["run"]
        self.store.start(run)
        self.store.finish(run, "failed", reason)

    def task_row(self, board, no):
        for iid in board.tree.get_children():
            if iid.startswith("task-") and board.tree.item(iid, "values")[0] == f"#{no}":
                return iid
        raise AssertionError("看板没有该任务行")

    def test_rounds_grouped_by_task_with_question_answer_and_double_click(self):
        plan = self.plan()
        self.ask(plan, 1, "为什么失败？")
        self.answer(plan, 1, "因为配置缺失")
        self.continue_task(plan, 1)
        board = self.board()

        rows = board.follow.get_children()
        self.assertEqual(len(rows), 1)
        values = board.follow.item(rows[0], "values")
        self.assertEqual(values[0], "#1")
        self.assertEqual(values[1], "第1轮")  # 旧数据缺 consultation_no，兼容为第 1 次
        self.assertEqual(values[2], "DeepSeek → Codex")
        self.assertEqual(values[3], "已续做")
        self.assertEqual(values[4], "—")

        board.follow.selection_set(rows[0])
        board.show_follow()
        detail = board.detail.get("1.0", "end")
        self.assertIn("【问题】", detail)
        self.assertIn("为什么失败？", detail)
        self.assertIn("【答复】", detail)
        self.assertIn("因为配置缺失", detail)

        # 双击仍打开原执行详情，不换成新弹窗
        board.open_follow_details()
        self.assertEqual(len(self.desk.detail_calls), 1)

    def test_reassignment_keeps_old_rounds_as_history_not_new_progress(self):
        plan = self.plan()
        self.ask(plan, 1, "第一轮问题")
        self.answer(plan, 1, "第一轮答复")
        self.fail_continuation(plan, 1)
        codex_id = next(m["id"] for m in self.store.members(self.room) if m["label"] == "Codex")
        managed.manage(self.store, None, plan, 1, "retry", codex_id)
        self.ask(plan, 1, "第二轮问题", target="DeepSeek", round_no=2)
        board = self.board()

        rows = board.follow.get_children()
        self.assertEqual(len(rows), 2)
        old, new = [board.follow.item(i, "values") for i in rows]
        self.assertEqual((old[0], old[1]), ("#1", "第1轮"))
        self.assertTrue(old[3].startswith("历史"))
        self.assertEqual(old[4], "—")
        self.assertEqual((new[0], new[1]), ("#1", "第2轮"))
        self.assertEqual(new[3], "求助中")
        self.assertEqual(new[4], "DeepSeek")

        row = self.task_row(board, 1)
        # 当前任务状态来自本轮分派，不被历史轮次的迟到结果覆盖
        self.assertEqual(board.tree.item(row, "values")[2], "求助中")
        board.tree.selection_set(row)
        board.show_task()
        self.assertIn("已改派 1 次", board.action_title.cget("text"))
        self.assertNotIn("已改派 2 次", board.action_title.cget("text"))

    def test_task_filter_and_show_all(self):
        plan = self.plan()
        self.ask(plan, 1, "任务一的问题")
        self.answer(plan, 1, "任务一的答复")
        self.continue_task(plan, 1)
        self.ask(plan, 2, "任务二的问题", target="DeepSeek")
        self.answer(plan, 2, "任务二的答复")
        self.continue_task(plan, 2)
        board = self.board()

        self.assertEqual(len(board.follow.get_children()), 2)
        board.tree.selection_set(self.task_row(board, 1))
        board.show_task()
        self.assertEqual(len(board.follow.get_children()), 1)
        self.assertIn("仅第 1 项", board.follow_caption.cget("text"))

        board.tree.selection_set(self.task_row(board, 2))
        board.show_task()
        self.assertEqual(board.follow.item(board.follow.get_children()[0], "values")[0], "#2")

        board.clear_follow_filter()
        self.assertEqual(len(board.follow.get_children()), 2)
        self.assertNotIn("仅第", board.follow_caption.cget("text"))

    def test_timeline_marks_and_compat_rules(self):
        plan = self.plan()
        consult = self.store.message(self.ask(plan, 1, "时间线问题"))
        item = self.item(plan, 1)
        assignment = self.store.message(item["message"])
        self.assertIn("第1项", collaboration_mark(
            self.store, assignment, parse_meta(assignment["meta"])))
        mark = collaboration_mark(self.store, consult, parse_meta(consult["meta"]))
        self.assertIn("第1项", mark)
        self.assertIn("第1轮求助", mark)
        self.assertIn("等待Codex", mark)

        self.answer(plan, 1, "答复")
        cont = self.store.rows(
            "SELECT * FROM messages WHERE room=? AND kind='continuation' ORDER BY id DESC LIMIT 1",
            (self.room,))[0]
        self.assertIn("第1轮续做", collaboration_mark(
            self.store, cont, parse_meta(cont["meta"])))
        self.assertIn("续做中", collaboration_mark(
            self.store, cont, parse_meta(cont["meta"])))

        self.assertEqual(consultation_round({}), 1)
        self.assertEqual(consultation_round({"consultation_no": 3}), 3)
        self.assertEqual(consultation_round({"consultation_no": 0}), 1)
        self.assertEqual(consultation_round({"consultation_no": True}), 1)

    def test_normal_at_mention_and_window_min_height(self):
        board = self.board()
        self.assertEqual(board.win.wm_minsize(), (760, 620))

        desktop = load_desktop()
        members = self.store.members(self.room)
        body, targets = desktop.resolve_recipients("@Codex 做这件事", "所有成员", members)
        self.assertEqual(body, "做这件事")
        self.assertEqual(targets, [next(m["id"] for m in members if m["label"] == "Codex")])
        body, targets = desktop.resolve_recipients("普通任务", "所有成员", members)
        self.assertEqual(body, "普通任务")
        self.assertEqual(len(targets), 2)


if __name__ == "__main__":
    unittest.main()
