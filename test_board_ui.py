"""负责人看板人工干预与恢复状态的 UI 验收测试（不触碰后端逻辑）。"""

import json
import tempfile
import tkinter as tk
import unittest
from pathlib import Path

from store import Store
from task_board import TaskBoard

CODEX = {"provider": "codex", "label": "Codex", "model": "test-model", "mode": "workspace-write"}
DSH = {"provider": "deepseek", "label": "DeepSeek", "model": "", "mode": "read-only"}


class FakeEngine:
    """只记录 manage 调用；真实调度由后端负责。"""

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
        self.refreshed = 0

    def details(self, run_id):
        pass

    def refresh_room(self):
        self.refreshed += 1


class BoardUiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "test.sqlite")
        self.addCleanup(self.store.close)
        project = self.store.add_project("Project", self.tmp.name)
        self.room = self.store.add_room(project, "Board", "room", [CODEX, DSH])
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.engine = FakeEngine()
        self.desk = FakeDesk(self.root, self.store, self.engine)

    def board(self):
        board = TaskBoard(self.desk, self.room)
        self.addCleanup(board.close)
        return board

    def plan(self, goal="goal"):
        owner, _ = self.store.members(self.room)
        plan, _ = self.store.post(self.room, goal, [owner["id"]], lead=True, reviewer="Codex")
        run = next(r for r in self.store.queued() if self.store.run(r)["message"] == plan)
        self.store.start(run)
        value = {"tasks": [{"member": "DeepSeek", "task": "first"},
                           {"member": "Codex", "task": "second", "depends_on": [1]}],
                 "reviewer": "Codex", "criteria": "verify"}
        self.store.update_run(run, text=json.dumps(value))
        self.store.finish(run, "completed")
        return plan

    def task_row(self, board):
        return next(i for i in board.tree.get_children() if i.startswith("task-"))

    def test_original_board_states_and_new_action_bar(self):
        plan = self.plan()
        board = self.board()
        states = [board.tree.item(i, "values")[2] for i in board.tree.get_children()]
        self.assertEqual(states, ["排队中", "等待前置任务"])
        self.assertEqual(board.info["criteria"].cget("text"), "verify")
        # 未选中任务时不露出干预控件
        self.assertEqual(board.action_bar.winfo_manager(), "")
        board.tree.selection_set(self.task_row(board))
        board.show_task()
        self.assertEqual(board.action_bar.winfo_manager(), "grid")
        self.assertTrue(board.is_current_plan)
        self.assertEqual(board.selected_id, plan)

    def test_manage_retry_reassign_and_cancel(self):
        plan = self.plan()
        board = self.board()
        board.tree.selection_set(self.task_row(board))
        board.show_task()

        board.retry()
        self.assertEqual(self.engine.calls[-1], (plan, 1, "retry", None))

        codex_id = next(m["id"] for m in self.store.members(self.room) if m["label"] == "Codex")
        board.member_box.set("Codex")
        board.reassign()
        self.assertEqual(self.engine.calls[-1], (plan, 1, "retry", codex_id))

        board.cancel()
        self.assertEqual(self.engine.calls[-1], (plan, 1, "cancel", None))
        self.assertEqual(len(self.engine.calls), 3)

    def test_old_plan_is_read_only(self):
        older = self.plan("older goal")
        newest = self.plan("newest goal")
        board = self.board()
        self.assertEqual(board.selected_id, newest)
        self.assertTrue(board.is_current_plan)
        # 切到旧计划：干预控件消失，manage 不会被调用
        board.plan_box.current(1)
        board.render()
        self.assertEqual(board.selected_id, older)
        self.assertFalse(board.is_current_plan)
        row = self.task_row(board)
        board.tree.selection_set(row)
        board.show_task()
        self.assertEqual(board.action_bar.winfo_manager(), "")
        board.cancel()
        self.assertEqual(self.engine.calls, [])
        board.plan_box.current(0)
        board.render()
        self.assertTrue(board.is_current_plan)

    def test_pause_resume_shows_immediate_state(self):
        self.plan()
        board = self.board()
        board.toggle_pause()
        self.assertIn(self.room, self.engine.paused_rooms)
        self.assertEqual(board.pause_text.get(), "继续派发")
        self.assertIn("暂停", board.pause_label.cget("text"))
        self.assertEqual(self.desk.refreshed, 1)
        board.toggle_pause()
        self.assertNotIn(self.room, self.engine.paused_rooms)
        self.assertEqual(board.pause_text.get(), "暂停派发")
        self.assertEqual(board.pause_label.cget("text"), "派发中")

    def test_replan_report_and_late_history(self):
        plan = self.plan()
        with self.store.db:
            self.store._message(self.room, "负责人", "replan", "新版规划", plan, {"round": 3})
            self.store._message(self.room, "负责人", "replan", "迟到旧规划", plan, {"round": 1})
            self.store._message(self.room, "负责人", "report", "最终汇报内容", plan, {"round": 3})
        board = self.board()
        self.assertEqual(board.info["replan"].cget("text"), "新版规划")
        self.assertEqual(board.info["report"].cget("text"), "最终汇报内容")
        rows = board.tree.get_children()
        self.assertTrue(any(i.startswith("replan-") for i in rows))
        self.assertTrue(any(i.startswith("report-") for i in rows))

    def test_blocking_reason_reassign_history_and_executor(self):
        plan = self.plan()
        meta = json.loads(self.store.message(plan)["meta"])
        meta["batch"]["tasks"][0]["attempts"] = [
            {"label": "Codex", "at": "2026-12-05T10:00:00", "reason": "改派"},
        ]
        meta["batch"]["tasks"][0]["error"] = "执行失败"
        with self.store.db:
            self.store.db.execute("UPDATE messages SET meta=? WHERE id=?",
                                  (json.dumps(meta, ensure_ascii=False), plan))
        board = self.board()
        board.tree.selection_set(self.task_row(board))
        board.show_task()
        detail = board.detail.get("1.0", "end")
        self.assertIn("阻塞原因：执行失败", detail)
        self.assertIn("分派记录", detail)
        self.assertIn("改派", detail)
        self.assertIn("当前执行人：DeepSeek", detail)
        self.assertIn("已改派 1 次", board.action_title.cget("text"))


if __name__ == "__main__":
    unittest.main()
