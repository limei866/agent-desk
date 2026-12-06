"""Isolated tests for leader failure reassignment and bounded recovery.

The suite uses one database file per test in the temporary directory (the same
pattern as ``test_managed``) so it runs without a writable temporary folder.
"""

import json
import os
import tempfile
import unittest
from pathlib import Path

import managed
from engine import Engine
from store import Store


CODEX = {"provider": "codex", "label": "Codex", "model": "test-model", "mode": "workspace-write"}
DSH = {"provider": "deepseek", "label": "DeepSeek", "model": "", "mode": "read-only"}


class Hold:
    """An adapter that starts a real run and holds it until cancelled."""

    def __init__(self):
        self.calls = []

    def run(self, job, emit, control):
        self.calls.append(job)
        control.cancel.wait(5)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.gettempdir()).resolve()
        handle, name = tempfile.mkstemp(prefix="_recovery_test_", suffix=".sqlite")
        os.close(handle)
        self.db_path = Path(name)
        self.store = Store(self.db_path)
        self.project = self.store.add_project("Project", self.path)
        self.engine = Engine(self.store, {})

    def tearDown(self):
        for info in list(self.engine.tasks.values()):
            info["control"].cancel.set()
        self.store.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                Path(str(self.db_path) + suffix).unlink()
            except FileNotFoundError:
                pass

    def room(self, members=(CODEX, DSH)):
        ident = self.store.add_room(self.project, "Team", "room", list(members))
        return ident, {member["label"]: member for member in self.store.members(ident)}

    def plan(self, room, owner, value):
        self.store.post(room, "用户目标", [owner["id"]], lead=True)
        run, = self.store.queued()
        self.store.start(run)
        self.store.update_run(run, text=json.dumps(value, ensure_ascii=False))
        self.store.finish(run, "completed")
        return self.store.run(run)["message"]

    def dependent_plan(self, room, members):
        return self.plan(room, members["Codex"], {
            "tasks": [
                {"member": "Codex", "task": "first"},
                {"member": "DeepSeek", "task": "second", "depends_on": [1]},
            ],
            "reviewer": "DeepSeek", "criteria": "done",
        })

    def batch(self, plan_id):
        return json.loads(self.store.message(plan_id)["meta"])["batch"]

    def task(self, plan_id, number):
        return next(item for item in self.batch(plan_id)["tasks"] if item["no"] == number)

    def messages(self, room, kind):
        return [item for item in self.store.messages(room) if item["kind"] == kind]

    def fail_first(self, text="partial"):
        run, = self.store.queued()
        self.store.start(run)
        self.store.update_run(run, text=text)
        self.store.finish(run, "failed", "boom")
        return run

    def queued_run(self):
        run, = self.store.queued()
        return run

    def complete_queued(self, text):
        run = self.queued_run()
        self.store.start(run)
        self.store.update_run(run, text=text)
        self.store.finish(run, "completed")
        return run

    def reply(self, run, text):
        self.store.start(run)
        self.store.update_run(run, text=text)
        self.store.finish(run, "completed")

    def test_failure_blocks_downstream_and_replans_the_original_leader(self):
        room, members = self.room()
        plan_id = self.dependent_plan(room, members)
        failed = self.fail_first()

        batch = self.batch(plan_id)
        self.assertEqual(batch["tasks"][0]["state"], "failed")
        self.assertEqual(batch["tasks"][1]["state"], "skipped")
        self.assertTrue(batch["tasks"][1]["blocked"])
        self.assertEqual(batch["tasks"][1]["blocked_by"], [1])
        self.assertEqual(self.store.queued(), [])
        self.assertTrue(any("未进入验收" in item["body"] for item in self.store.messages(room)))

        self.assertIn(room, managed.recover(self.store, self.engine.paused_rooms))
        replan_run = self.queued_run()
        replan = self.store.run(replan_run)
        self.assertEqual(replan["member"], members["Codex"]["id"])
        task = self.store.message(replan["message"])
        self.assertEqual(task["kind"], "replan")
        self.assertEqual(task["quote"], plan_id)
        self.assertEqual(self.batch(plan_id)["replan_run"], replan_run)

        prompt, _ = self.engine.build_prompt(replan, self.store.member(replan["member"]))
        self.assertIn("boom", prompt)
        self.assertIn("第 2 项", prompt)
        self.assertIn('"action":"retry"', prompt)

        self.reply(replan_run, '{"action":"retry","task":1,"reason":"try again"}')
        first = self.task(plan_id, 1)
        self.assertEqual(first["state"], "queued")
        self.assertEqual(first["attempts"], 2)
        self.assertNotEqual(first["message"], self.store.run(failed)["message"])
        self.assertEqual(first["attempt_history"][0]["run"], failed)
        self.assertEqual(len(self.messages(room, "assignment")), 3)
        self.assertNotEqual(first["run"], failed)

        self.reply(first["run"], "recovered")
        self.assertEqual(self.task(plan_id, 2)["state"], "queued")
        self.complete_queued("second result")
        self.assertEqual(self.task(plan_id, 2)["state"], "completed")
        self.assertEqual(len(self.messages(room, "acceptance")), 1)

    def test_remedy_task_resumes_blocked_downstream(self):
        room, members = self.room()
        plan_id = self.dependent_plan(room, members)
        failed = self.fail_first()
        managed.recover(self.store, set())
        replan = self.queued_run()
        self.reply(replan, json.dumps({
            "action": "remedy",
            "tasks": [{"member": "DeepSeek", "task": "repair the first step"}],
            "reason": "fix it",
        }, ensure_ascii=False))

        remedy = self.task(plan_id, 3)
        self.assertEqual(remedy["state"], "queued")
        self.assertEqual(remedy["remedies"], [1])
        self.assertTrue(self.task(plan_id, 2)["blocked"])

        self.reply(remedy["run"], "REPAIRED")
        first = self.task(plan_id, 1)
        self.assertEqual(first["state"], "completed")
        self.assertTrue(first["remedied"])
        self.assertEqual(first["remedied_by"], 3)
        self.assertEqual(first["work_run"], failed)
        self.assertEqual(self.task(plan_id, 2)["state"], "queued")

        run_two = self.task(plan_id, 2)["run"]
        prompt, _ = self.engine.build_prompt(
            self.store.run(run_two), self.store.member(self.task(plan_id, 2)["member"]))
        self.assertIn("REPAIRED", prompt)
        self.reply(run_two, "second result")
        self.assertEqual(len(self.messages(room, "acceptance")), 1)

    def test_automatic_recovery_stops_after_two_rounds(self):
        room, members = self.room()
        plan_id = self.dependent_plan(room, members)
        self.fail_first()

        managed.recover(self.store, set())
        self.reply(self.queued_run(), '{"action":"retry","task":1,"reason":"one"}')
        retry = self.task(plan_id, 1)["run"]
        self.store.start(retry)
        self.store.update_run(retry, text="still broken")
        self.store.finish(retry, "failed", "boom again")
        self.assertEqual(self.batch(plan_id)["recoveries"], 1)

        managed.recover(self.store, set())
        self.reply(self.queued_run(), json.dumps({
            "action": "remedy",
            "tasks": [{"member": "DeepSeek", "task": "repair"}],
            "reason": "two",
        }, ensure_ascii=False))
        remedy = self.task(plan_id, 3)["run"]
        self.store.start(remedy)
        self.store.update_run(remedy, text="not good")
        self.store.finish(remedy, "failed", "no good")
        self.assertEqual(self.batch(plan_id)["recoveries"], 2)

        self.assertIn(room, managed.recover(self.store, set()))
        self.assertEqual(self.store.queued(), [])
        batch = self.batch(plan_id)
        self.assertTrue(batch["finished"])
        self.assertTrue(batch["recovery_off"])
        self.assertEqual(self.task(plan_id, 2)["state"], "skipped")
        self.assertFalse(self.task(plan_id, 2)["blocked"])
        self.assertTrue(any("自动恢复已达上限" in item["body"]
                            for item in self.store.messages(room)))

    def test_invalid_replan_decision_ends_recovery_safely(self):
        room, members = self.room()
        plan_id = self.dependent_plan(room, members)
        self.fail_first()
        managed.recover(self.store, set())
        replan = self.queued_run()
        self.reply(replan, "not json at all")
        self.assertEqual(self.store.run(replan)["state"], "failed")
        self.assertTrue(self.batch(plan_id)["finished"])
        self.assertEqual(self.store.queued(), [])
        self.assertEqual(managed.recover(self.store, set()), set())

    def test_manual_retry_swaps_member_and_cancel_prevents_recovery(self):
        room, members = self.room()
        plan_id = self.dependent_plan(room, members)
        self.fail_first()
        self.engine.paused_rooms.add(room)

        result = self.engine.manage(plan_id, 1, "retry", members["DeepSeek"]["id"])
        self.assertEqual(result["state"], "queued")
        first = self.task(plan_id, 1)
        self.assertEqual(first["member"], members["DeepSeek"]["id"])
        self.assertEqual(first["label"], "DeepSeek")
        self.assertEqual(first["attempts"], 2)
        self.engine.paused_rooms.clear()

        self.engine.manage(plan_id, 1, "cancel")
        self.assertEqual(self.task(plan_id, 1)["state"], "cancelled")
        self.assertEqual(self.task(plan_id, 2)["state"], "skipped")
        self.assertFalse(self.task(plan_id, 2)["blocked"])
        self.assertEqual(self.store.queued(), [])
        self.assertEqual(managed.recover(self.store, set()), set())

        with self.assertRaises(ValueError):
            self.engine.manage(plan_id, 99, "retry")
        with self.assertRaises(ValueError):
            self.engine.manage(plan_id, 1, "explode")
        with self.assertRaises(ValueError):
            self.engine.manage(plan_id, 1, "retry")
        with self.assertRaises(ValueError):
            self.engine.manage(999999, 1, "retry")

    def test_manual_retry_is_bounded(self):
        room, members = self.room()
        plan_id = self.plan(room, members["Codex"], {
            "tasks": [{"member": "Codex", "task": "only"}],
            "reviewer": "DeepSeek", "criteria": "ok",
        })
        self.fail_first()
        self.engine.paused_rooms.add(room)
        self.engine.manage(plan_id, 1, "retry")
        self.engine.paused_rooms.clear()
        retry = self.task(plan_id, 1)["run"]
        self.store.start(retry)
        self.store.update_run(retry, text="again")
        self.store.finish(retry, "failed", "boom")
        with self.assertRaisesRegex(ValueError, "上限"):
            self.engine.manage(plan_id, 1, "retry")

    def test_interrupt_archive_and_new_request_never_spawn_recovery(self):
        room, members = self.room()
        plan_id = self.dependent_plan(room, members)
        run, = self.store.queued()
        self.store.start(run)
        self.store.update_run(run, text="partial")
        self.store.finish(run, "interrupted", "stopped")
        self.assertEqual(self.task(plan_id, 1)["state"], "interrupted")
        self.assertFalse(self.task(plan_id, 2)["blocked"])
        self.assertEqual(managed.recover(self.store, set()), set())
        self.assertEqual(self.store.queued(), [])

        room2, members2 = self.room()
        plan2 = self.dependent_plan(room2, members2)
        self.fail_first()
        self.engine.paused_rooms.add(room2)
        self.assertEqual(managed.recover(self.store, self.engine.paused_rooms), set())
        self.engine.paused_rooms.clear()
        self.assertEqual(self.store.queued(), [])
        self.store.archive(room2, True)
        self.assertEqual(managed.recover(self.store, set()), set())
        self.assertEqual(self.store.queued(), [])
        self.store.archive(room2, False)

        room3, members3 = self.room()
        plan3 = self.dependent_plan(room3, members3)
        self.fail_first()
        self.store.post(room3, "a brand new goal", [members3["DeepSeek"]["id"]])
        self.assertIn(room3, managed.recover(self.store, set()))
        self.assertEqual(self.messages(room3, "replan"), [])
        self.assertTrue(self.batch(plan3)["finished"])

    def test_third_party_acceptance_is_reported_by_the_leader(self):
        room, members = self.room()
        plan_id = self.plan(room, members["Codex"], {
            "tasks": [{"member": "Codex", "task": "work"}],
            "reviewer": "DeepSeek", "criteria": "ok",
        })
        self.complete_queued("done")
        acceptance = self.queued_run()
        self.reply(acceptance, "all good\n【验收通过】")

        report = self.queued_run()
        run = self.store.run(report)
        self.assertEqual(run["member"], members["Codex"]["id"])
        message = self.store.message(run["message"])
        self.assertEqual(message["kind"], "report")
        self.assertEqual(message["quote"], plan_id)
        prompt, _ = self.engine.build_prompt(run, self.store.member(run["member"]))
        self.assertIn("【验收通过】", prompt)
        self.assertIn("只读", prompt)
        self.assertFalse(self.batch(plan_id)["finished"])

        self.reply(report, "汇报完成")
        self.assertTrue(self.batch(plan_id)["finished"])
        self.assertTrue(any("负责人已向用户汇报" in item["body"]
                            for item in self.store.messages(room)))

    def test_leader_self_review_needs_no_report(self):
        room, members = self.room()
        plan_id = self.plan(room, members["Codex"], {
            "tasks": [{"member": "Codex", "task": "work"}],
            "reviewer": "Codex", "criteria": "ok",
        })
        self.complete_queued("done")
        self.reply(self.queued_run(), "ok\n【验收通过】")
        self.assertEqual(self.messages(room, "report"), [])
        self.assertEqual(self.store.queued(), [])
        self.assertTrue(self.batch(plan_id)["finished"])

    def test_engine_tick_runs_the_replan_read_only(self):
        hold = Hold()
        self.engine = Engine(self.store, {"codex": hold, "deepseek": hold})
        room, members = self.room()
        plan_id = self.dependent_plan(room, members)
        self.fail_first()
        self.engine.tick()
        replan = self.batch(plan_id)["replan_run"]
        self.assertIsNotNone(replan)
        self.assertIn(replan, self.engine.tasks)
        info = self.engine.tasks[replan]
        self.assertEqual(info["mode"], "read-only")
        self.assertEqual(info["detail"]["approval"], "never")
        self.engine.stop(room)

    def test_leader_can_explicitly_end_recovery(self):
        room, members = self.room()
        plan_id = self.dependent_plan(room, members)
        self.fail_first()
        managed.recover(self.store, set())
        self.reply(self.queued_run(),
                   '{"action":"finish","reason":"cannot be recovered"}')
        batch = self.batch(plan_id)
        self.assertTrue(batch["finished"])
        self.assertTrue(batch["recovery_off"])
        self.assertEqual(batch["tasks"][1]["state"], "skipped")
        self.assertFalse(batch["tasks"][1]["blocked"])
        self.assertEqual(self.store.queued(), [])
        self.assertTrue(any("cannot be recovered" in item["body"]
                            for item in self.store.messages(room)))

    def test_recovery_is_committed_for_a_second_connection(self):
        room, members = self.room()
        self.dependent_plan(room, members)
        self.fail_first()
        managed.recover(self.store, set())
        other = Store(self.db_path)
        try:
            queued = other.queued()
            self.assertEqual(len(queued), 1)
            self.assertEqual(other.run(queued[0])["member"], members["Codex"]["id"])
            self.assertEqual(other.message(other.run(queued[0])["message"])["kind"], "replan")
        finally:
            other.close()

    def test_late_results_from_old_rounds_are_ignored(self):
        room, members = self.room()
        plan_id = self.dependent_plan(room, members)
        failed = self.fail_first()
        managed.recover(self.store, set())
        replan = self.queued_run()
        self.reply(replan, '{"action":"retry","task":1,"reason":"again"}')
        retry = self.task(plan_id, 1)["run"]
        before = json.dumps(self.batch(plan_id), sort_keys=True)

        assignment = self.store.message(self.store.run(failed)["message"])
        managed.advance(self.store, self.store.run(failed), assignment,
                        {"root": plan_id, "task_no": 1})
        replan_message = self.store.message(self.store.run(replan)["message"])
        managed.advance(self.store, self.store.run(replan), replan_message, {"root": plan_id})

        self.assertEqual(json.dumps(self.batch(plan_id), sort_keys=True), before)
        self.assertEqual(self.task(plan_id, 1)["run"], retry)


    def test_stop_keeps_completed_work_and_disables_recovery_after_reopen(self):
        room, members = self.room()
        plan = self.dependent_plan(room, members)
        self.fail_first()
        self.engine.stop(room)
        self.assertTrue(self.batch(plan)["finished"])
        managed.recover(self.store)
        self.assertEqual(self.store.queued(), [])
        other = Store(self.db_path)
        try:
            other.interrupt_unfinished()
            self.assertEqual(managed.recover(other), set())
            self.assertEqual(other.queued(), [])
        finally:
            other.close()

    def test_running_assignment_can_be_swapped_and_old_result_cannot_resume_downstream(self):
        room, members = self.room()
        root = self.dependent_plan(room, members)
        original = self.queued_run()
        original_member = self.store.run(original)["member"]
        replacement = next(m["id"] for m in members.values() if m["id"] != original_member)
        self.store.start(original)
        self.engine.manage(root, 1, "retry", replacement)
        fresh = self.task(root, 1)
        self.assertEqual(fresh["member"], replacement)
        self.assertNotEqual(fresh["run"], original)
        self.store.update_run(original, text="LATE")
        self.store.finish(original, "completed")
        managed.advance(self.store, self.store.run(original),
                        self.store.message(self.store.run(original)["message"]),
                        {"root": root, "task_no": 1})
        self.assertEqual(self.task(root, 1)["run"], fresh["run"])
        self.assertIsNone(self.task(root, 2)["run"])

    def test_blocked_reply_schedules_recovery_instead_of_acceptance(self):
        room, members = self.room()
        root = self.dependent_plan(room, members)
        self.complete_queued("Some partial work.\n【任务阻塞】缺少输入")
        self.assertEqual(self.task(root, 1)["state"], "failed")
        self.assertTrue(self.task(root, 2)["blocked"])
        managed.recover(self.store)
        self.assertEqual(len(self.messages(room, "replan")), 1)
        self.assertEqual(self.messages(room, "acceptance"), [])

    def test_remedy_prevents_overlapping_replan(self):
        room, members = self.room()
        self.dependent_plan(room, members)
        self.fail_first()
        managed.recover(self.store)
        self.complete_queued('{"action":"remedy","task":1,"tasks":[{"member":"Codex","task":"repair it"}]}')
        managed.recover(self.store)
        self.assertEqual(len(self.messages(room, "replan")), 1)
        self.assertEqual(len(self.store.queued()), 1)


if __name__ == "__main__":
    unittest.main()
