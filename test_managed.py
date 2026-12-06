"""Isolated unit tests for leader mode 2.0 (dependencies and consultation)."""

import json
import os
import tempfile
import unittest
from pathlib import Path

from engine import Engine
from store import Store


CODEX = {"provider": "codex", "label": "Codex", "model": "test-model", "mode": "workspace-write"}
DSH = {"provider": "deepseek", "label": "DeepSeek", "model": "", "mode": "read-only"}


def request(target, question):
    return "```consultation\n" + json.dumps({"to": target, "question": question},
                                             ensure_ascii=False) + "\n```"


class ManagedTests(unittest.TestCase):
    def setUp(self):
        # Use a database file (not a fresh temporary directory): some confined
        # Windows sandboxes allow writes to an existing temp root but not to a
        # directory created inside it.  Every test still gets its own database.
        self.path = Path(tempfile.gettempdir()).resolve()
        handle, name = tempfile.mkstemp(prefix="_managed_test_", suffix=".sqlite")
        os.close(handle)
        self.db_path = Path(name)
        self.store = Store(self.db_path)
        self.project = self.store.add_project("Project", self.path)
        self.engine = Engine(self.store, {})

    def tearDown(self):
        self.store.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                Path(str(self.db_path) + suffix).unlink()
            except FileNotFoundError:
                pass

    def room(self, members=(CODEX, DSH)):
        ident = self.store.add_room(self.project, "Team", "room", list(members))
        return ident, {member["label"]: member for member in self.store.members(ident)}

    def plan(self, room, owner, value, reviewer="Codex"):
        self.store.post(room, "用户目标", [owner["id"]], lead=True, reviewer=reviewer)
        run, = self.store.queued()
        self.store.start(run)
        self.store.update_run(run, text=json.dumps(value, ensure_ascii=False))
        self.store.finish(run, "completed")
        return self.store.run(run)["message"]

    def messages(self, room, kind):
        return [item for item in self.store.messages(room) if item["kind"] == kind]

    def batch(self, plan_id):
        return json.loads(self.store.message(plan_id)["meta"])["batch"]

    def task(self, plan_id, number):
        return next(item for item in self.batch(plan_id)["tasks"] if item["no"] == number)

    def start_reply(self, text):
        run, = self.store.queued()
        self.store.start(run)
        self.store.update_run(run, text=text)
        return run

    def test_invalid_dependencies_reject_the_whole_plan(self):
        room, members = self.room()
        cases = {
            "out-of-range": [{"member": "Codex", "task": "a"},
                             {"member": "DeepSeek", "task": "b", "depends_on": [3]}],
            "self": [{"member": "Codex", "task": "a"},
                     {"member": "DeepSeek", "task": "b", "depends_on": [2]}],
            "cycle": [{"member": "Codex", "task": "a", "depends_on": [2]},
                      {"member": "DeepSeek", "task": "b", "depends_on": [1]}],
            "not-int": [{"member": "Codex", "task": "a"},
                        {"member": "DeepSeek", "task": "b", "depends_on": [1.5]}],
        }
        for name, tasks in cases.items():
            with self.subTest(name=name):
                plan_id = self.plan(room, members["Codex"],
                                    {"tasks": tasks, "reviewer": "Codex", "criteria": "ok"})
                self.assertEqual(self.messages(room, "assignment"), [])
                self.assertEqual(self.store.queued(), [])
                latest = self.store.one(
                    "SELECT state FROM runs WHERE room=? ORDER BY rowid DESC LIMIT 1", room)
                self.assertEqual(latest["state"], "failed")
                self.assertTrue(self.store.messages(room)[-1]["body"])

    def test_dependencies_are_ordered_and_pass_evidence(self):
        room, members = self.room()
        plan_id = self.plan(room, members["Codex"], {
            "tasks": [
                {"member": "Codex", "task": "step one"},
                {"member": "DeepSeek", "task": "step two", "depends_on": [1]},
                {"member": "Codex", "task": "step three", "depends_on": [2]},
            ],
            "reviewer": "Codex", "criteria": "all done",
        })
        assignments = self.messages(room, "assignment")
        self.assertEqual([json.loads(item["meta"])["task_no"] for item in assignments], [1, 2, 3])
        self.assertEqual([json.loads(item["meta"])["depends_on"] for item in assignments], [[], [1], [2]])
        self.assertTrue(all(item["quote"] == plan_id for item in assignments))
        self.assertEqual(len(self.store.queued()), 1)

        run = self.start_reply("RESULT-ONE")
        self.store.finish(run, "completed")
        task_two = self.task(plan_id, 2)
        self.assertEqual(task_two["state"], "queued")
        run_two = task_two["run"]
        self.store.start(run_two)
        prompt, _ = self.engine.build_prompt(self.store.run(run_two), self.store.member(task_two["member"]))
        self.assertIn("RESULT-ONE", prompt)
        self.store.update_run(run_two, text="RESULT-TWO")
        self.store.finish(run_two, "completed")

        task_three = self.task(plan_id, 3)
        self.assertEqual(task_three["state"], "queued")
        run_three = task_three["run"]
        self.store.start(run_three)
        prompt, _ = self.engine.build_prompt(self.store.run(run_three), self.store.member(task_three["member"]))
        self.assertIn("RESULT-TWO", prompt)
        self.store.update_run(run_three, text="RESULT-THREE")
        self.store.finish(run_three, "completed")

        accepted = self.messages(room, "acceptance")
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0]["quote"], plan_id)
        self.assertTrue(self.batch(plan_id)["accepted"])

    def test_failure_and_interrupt_skip_downstream_without_stalling(self):
        for state in ("failed", "interrupted"):
            with self.subTest(state=state):
                room, members = self.room()
                plan_id = self.plan(room, members["Codex"], {
                    "tasks": [
                        {"member": "Codex", "task": "first"},
                        {"member": "DeepSeek", "task": "second", "depends_on": [1]},
                        {"member": "Codex", "task": "third", "depends_on": [2]},
                    ],
                    "reviewer": "DeepSeek", "criteria": "done",
                })
                run, = self.store.queued()
                self.store.start(run)
                self.store.update_run(run, text="partial")
                self.store.finish(run, state, "boom" if state == "failed" else "stopped")
                batch = self.batch(plan_id)
                self.assertEqual(batch["tasks"][0]["state"], state)
                self.assertEqual([item["state"] for item in batch["tasks"][1:]], ["skipped", "skipped"])
                self.assertEqual(self.store.queued(), [])
                self.assertEqual(self.messages(room, "acceptance"), [])
                self.assertTrue(any("未进入验收" in item["body"] for item in self.store.messages(room)))

    def test_failure_does_not_skip_an_independent_branch(self):
        room, members = self.room()
        plan_id = self.plan(room, members["Codex"], {
            "tasks": [
                {"member": "Codex", "task": "will fail"},
                {"member": "DeepSeek", "task": "downstream", "depends_on": [1]},
                {"member": "DeepSeek", "task": "independent"},
            ],
            "reviewer": "Codex", "criteria": "done",
        })
        self.assertEqual(len(self.store.queued()), 2)
        failed, _ = self.store.queued()
        self.store.start(failed)
        self.store.update_run(failed, text="broken")
        self.store.finish(failed, "failed", "boom")
        self.assertEqual(self.task(plan_id, 2)["state"], "skipped")
        self.assertEqual(len(self.store.queued()), 1)
        independent, = self.store.queued()
        self.store.start(independent)
        self.store.update_run(independent, text="independent result")
        self.store.finish(independent, "completed")
        self.assertEqual(self.task(plan_id, 3)["state"], "completed")
        self.assertEqual(self.messages(room, "acceptance"), [])
        self.assertTrue(any("未进入验收" in item["body"] for item in self.store.messages(room)))

    def test_consultation_answer_and_continuation_gate_acceptance(self):
        room, members = self.room()
        plan_id = self.plan(room, members["Codex"], {
            "tasks": [{"member": "Codex", "task": "investigate"}],
            "reviewer": "DeepSeek", "criteria": "answer is proven",
        })
        run, = self.store.queued()
        self.store.start(run)
        self.store.update_run(run, text="PARTIAL\n" + request("DeepSeek", "what is the answer?"))
        self.store.finish(run, "completed")

        consultation = self.messages(room, "consultation")
        self.assertEqual(len(consultation), 1)
        self.assertEqual(consultation[0]["quote"], plan_id)
        self.assertEqual(json.loads(consultation[0]["meta"])["task_no"], 1)
        self.assertEqual(len(self.store.queued()), 1)
        self.assertEqual(self.messages(room, "acceptance"), [])
        self.assertEqual(self.task(plan_id, 1)["state"], "consulting")

        answer_run, = self.store.queued()
        target = self.store.member(self.store.run(answer_run)["member"])
        prompt, _ = self.engine.build_prompt(self.store.run(answer_run), target)
        self.assertIn("what is the answer?", prompt)
        self.assertIn("PARTIAL", prompt)
        self.store.start(answer_run)
        self.store.update_run(answer_run, text="ANSWER-42")
        self.store.finish(answer_run, "completed")

        continuation = self.messages(room, "continuation")
        self.assertEqual(len(continuation), 1)
        self.assertEqual(continuation[0]["quote"], plan_id)
        self.assertEqual(json.loads(continuation[0]["meta"])["task_no"], 1)
        self.assertEqual(self.messages(room, "acceptance"), [])
        self.assertEqual(self.task(plan_id, 1)["state"], "continuing")

        continuation_run, = self.store.queued()
        worker = self.store.member(self.store.run(continuation_run)["member"])
        prompt, _ = self.engine.build_prompt(self.store.run(continuation_run), worker)
        self.assertIn("ANSWER-42", prompt)
        self.assertIn("PARTIAL", prompt)
        self.store.start(continuation_run)
        self.store.update_run(continuation_run, text="FINAL-42")
        self.store.finish(continuation_run, "completed")

        accepted = self.messages(room, "acceptance")
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0]["quote"], plan_id)
        self.assertEqual(self.task(plan_id, 1)["state"], "completed")
        self.assertTrue(self.batch(plan_id)["accepted"])

    def test_plain_chat_is_never_parsed_as_a_consultation(self):
        room, members = self.room()
        plan_id = self.plan(room, members["Codex"], {
            "tasks": [{"member": "Codex", "task": "say hi"}],
            "reviewer": "DeepSeek", "criteria": "hi",
        })
        run, = self.store.queued()
        self.store.start(run)
        self.store.update_run(
            run, text='DeepSeek，能帮我看看吗？{"to":"DeepSeek","question":"plain text"}')
        self.store.finish(run, "completed")
        self.assertEqual(self.messages(room, "consultation"), [])
        self.assertEqual(len(self.messages(room, "acceptance")), 1)
        self.assertEqual(self.task(plan_id, 1)["state"], "completed")

    def test_consultation_can_be_repeated_from_a_continuation(self):
        room, members = self.room()
        plan_id = self.plan(room, members["Codex"], {
            "tasks": [{"member": "Codex", "task": "investigate"}],
            "reviewer": "DeepSeek", "criteria": "done",
        })
        run, = self.store.queued()
        self.store.start(run)
        self.store.update_run(run, text=request("DeepSeek", "first question"))
        self.store.finish(run, "completed")
        answer, = self.store.queued()
        self.store.start(answer)
        self.store.update_run(answer, text="first answer")
        self.store.finish(answer, "completed")
        continuation, = self.store.queued()
        self.store.start(continuation)
        self.store.update_run(continuation, text=request("DeepSeek", "second question"))
        self.store.finish(continuation, "completed")
        consultations = self.messages(room, "consultation")
        self.assertEqual(len(consultations), 2)
        self.assertEqual(json.loads(consultations[-1]["meta"])["consultation_no"], 2)
        self.assertEqual(self.messages(room, "acceptance"), [])
        self.assertEqual(self.task(plan_id, 1)["state"], "consulting")

    def test_retry_round_keeps_dependencies(self):
        room, members = self.room()
        plan_id = self.plan(room, members["Codex"], {
            "tasks": [
                {"member": "Codex", "task": "first"},
                {"member": "DeepSeek", "task": "second", "depends_on": [1]},
            ],
            "reviewer": "Codex", "criteria": "done",
        })
        first, = self.store.queued()
        self.store.start(first)
        self.store.update_run(first, text="one")
        self.store.finish(first, "completed")
        second = self.task(plan_id, 2)["run"]
        self.store.start(second)
        self.store.update_run(second, text="two")
        self.store.finish(second, "completed")
        review, = self.store.queued()
        self.store.start(review)
        self.store.update_run(review, text="please fix\n【未通过】")
        self.store.finish(review, "completed")

        retry = [item for item in self.messages(room, "assignment")]
        self.assertEqual(len(retry), 4)
        self.assertEqual(len(self.store.queued()), 1)
        self.assertEqual(self.task(plan_id, 1)["state"], "queued")
        self.assertEqual(self.task(plan_id, 2)["state"], "pending")
        self.assertTrue(any("please fix" in item["body"] for item in retry[-2:]))


if __name__ == "__main__":
    unittest.main()
