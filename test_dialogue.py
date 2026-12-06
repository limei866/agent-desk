"""Multi-round consultation/continuation regression tests.

A planned task may ask other members of the same plan up to three times, from
its assignment or from any continuation.  These tests exercise the dialogue
ledger, the round cap, duplicate receipts, cancellation/reassignment/pause and
compatibility with batches persisted by the old single-round implementation.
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
WB = {"provider": "workbuddy", "label": "WorkBuddy", "model": "", "mode": "read-only"}


def request(target, question):
    return "```consultation\n" + json.dumps(
        {"to": target, "question": question}, ensure_ascii=False) + "\n```"


class DialogueTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.gettempdir()).resolve()
        handle, name = tempfile.mkstemp(prefix="_dialogue_test_", suffix=".sqlite")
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

    # -- helpers ---------------------------------------------------------

    def room(self, members=(CODEX, DSH, WB)):
        ident = self.store.add_room(self.project, "Team", "room", list(members))
        return ident, {member["label"]: member for member in self.store.members(ident)}

    def plan(self, room, owner, value, reviewer="DeepSeek"):
        self.store.post(room, "用户目标", [owner["id"]], lead=True, reviewer=reviewer)
        run, = self.store.queued()
        self.store.start(run)
        self.store.update_run(run, text=json.dumps(value, ensure_ascii=False))
        self.store.finish(run, "completed")
        return self.store.run(run)["message"]

    def batch(self, plan_id):
        return json.loads(self.store.message(plan_id)["meta"])["batch"]

    def task(self, plan_id, number):
        return next(item for item in self.batch(plan_id)["tasks"] if item["no"] == number)

    def messages(self, room, kind):
        return [item for item in self.store.messages(room) if item["kind"] == kind]

    def one_queued(self):
        queued = self.store.queued()
        self.assertEqual(len(queued), 1, queued)
        return queued[0]

    def start_reply(self, run, text):
        self.store.start(run)
        self.store.update_run(run, text=text)
        return run

    def finish_reply(self, run, text, state="completed"):
        self.start_reply(run, text)
        self.store.finish(run, state)
        return run

    def queued_prompt(self):
        run = self.one_queued()
        return run, self.prompt_for(run)

    def prompt_for(self, run_id):
        run = self.store.run(run_id)
        prompt, _ = self.engine.build_prompt(run, self.store.member(run["member"]))
        return prompt

    def rounds(self, plan_id, number=1):
        return self.task(plan_id, number).get("consultations") or []

    # -- three rounds, ledger and gating ---------------------------------

    def test_three_rounds_are_recorded_and_gate_downstream_and_acceptance(self):
        room, members = self.room()
        plan_id = self.plan(room, members["Codex"], {
            "tasks": [
                {"member": "Codex", "task": "investigate"},
                {"member": "DeepSeek", "task": "downstream", "depends_on": [1]},
            ],
            "reviewer": "WorkBuddy", "criteria": "all proven",
        })
        self.assertEqual(self.messages(room, "acceptance"), [])

        # Round 1: assignment asks DeepSeek.
        assignment = self.one_queued()
        self.finish_reply(assignment, "PARTIAL-1\n" + request("DeepSeek", "Q1?"))
        first = self.messages(room, "consultation")[-1]
        first_meta = json.loads(first["meta"])
        self.assertEqual((first_meta["consultation_no"], first_meta["task_no"]), (1, 1))
        self.assertEqual(self.task(plan_id, 1)["state"], "consulting")
        self.assertEqual(self.task(plan_id, 2)["state"], "pending")
        self.assertEqual(self.messages(room, "acceptance"), [])

        answer1 = self.one_queued()
        self.assertIn("不要输出 consultation 代码块", self.prompt_for(answer1))
        self.finish_reply(answer1, "ANSWER-1")
        continuation1 = self.messages(room, "continuation")[-1]
        continuation_meta = json.loads(continuation1["meta"])
        self.assertEqual((continuation_meta["consultation_no"], continuation_meta["task_no"]), (1, 1))
        self.assertEqual(continuation_meta["answer_run"], answer1)
        run, prompt = self.queued_prompt()
        self.assertIn("还可以继续求助 2 次", prompt)
        self.assertIn("ANSWER-1", prompt)

        # Round 2: the continuation asks a different member.
        self.finish_reply(run, "PARTIAL-2\n" + request("WorkBuddy", "Q2?"))
        second = self.messages(room, "consultation")[-1]
        self.assertEqual(json.loads(second["meta"])["consultation_no"], 2)
        answer2 = self.one_queued()
        self.finish_reply(answer2, "ANSWER-2")
        run, prompt = self.queued_prompt()
        self.assertIn("还可以继续求助 1 次", prompt)
        self.assertIn("Q1?", prompt)
        self.assertIn("ANSWER-1", prompt)
        self.assertIn("Q2?", prompt)
        self.assertIn("ANSWER-2", prompt)

        # Round 3: ask the same member again, then the final continuation.
        self.finish_reply(run, request("DeepSeek", "Q3?"))
        third = self.messages(room, "consultation")[-1]
        self.assertEqual(json.loads(third["meta"])["consultation_no"], 3)
        answer3 = self.one_queued()
        self.finish_reply(answer3, "ANSWER-3")
        final, prompt = self.queued_prompt()
        self.assertIn("求助次数已用完", prompt)
        self.assertNotIn("还可以继续求助", prompt)
        for text in ("Q1?", "ANSWER-1", "Q2?", "ANSWER-2", "Q3?", "ANSWER-3"):
            self.assertIn(text, prompt)
        self.assertEqual(self.task(plan_id, 2)["state"], "pending")
        self.assertEqual(self.messages(room, "acceptance"), [])

        self.finish_reply(final, "FINAL-3")
        self.assertEqual(self.task(plan_id, 1)["state"], "completed")
        self.assertEqual(self.task(plan_id, 2)["state"], "queued")
        self.assertEqual(self.messages(room, "acceptance"), [])

        # The dependency runs only after the dialogue truly ended.
        downstream = self.one_queued()
        self.assertIn("FINAL-3", self.prompt_for(downstream))
        self.finish_reply(downstream, "DOWNSTREAM")
        acceptance = self.messages(room, "acceptance")
        self.assertEqual(len(acceptance), 1)
        acceptance_prompt = self.prompt_for(self.one_queued())
        for text in ("Q1?", "ANSWER-1", "Q2?", "ANSWER-2", "Q3?", "ANSWER-3"):
            self.assertIn(text, acceptance_prompt)
        self.assertIn("Codex", acceptance_prompt)
        self.assertEqual(self.task(plan_id, 1)["state"], "completed")

        self.finish_reply(self.one_queued(), "DONE\n【验收通过】")
        report, _ = self.queued_prompt()
        self.finish_reply(report, "REPORTED")
        self.assertTrue(self.batch(plan_id)["finished"])

        rounds = self.rounds(plan_id)
        self.assertEqual([record["no"] for record in rounds], [1, 2, 3])
        for number, record in enumerate(rounds, 1):
            self.assertEqual(record["no"], number)
            self.assertEqual(record["executor"], members["Codex"]["id"])
            self.assertEqual(record["executor_label"], "Codex")
            self.assertTrue(record["source_run"])
            self.assertTrue(record["answer_run"])
            self.assertTrue(record["continuation_run"])
            self.assertEqual(record["answer_excerpt"], f"ANSWER-{number}")
        self.assertEqual(self.task(plan_id, 1)["consultation_no"], 3)
        self.assertEqual(self.task(plan_id, 1)["consultation"]["no"], 3)
        for message in self.messages(room, "consultation") + self.messages(room, "continuation"):
            meta = json.loads(message["meta"])
            self.assertEqual(meta["task_no"], 1)
            self.assertIn(meta["consultation_no"], (1, 2, 3))

    # -- cap -------------------------------------------------------------

    def test_three_round_cap_rejects_a_fourth_question(self):
        room, members = self.room()
        plan_id = self.plan(room, members["Codex"], {
            "tasks": [
                {"member": "Codex", "task": "investigate"},
                {"member": "DeepSeek", "task": "downstream", "depends_on": [1]},
            ],
            "reviewer": "WorkBuddy", "criteria": "done",
        })
        self.finish_reply(self.one_queued(), request("DeepSeek", "Q1?"))
        self.finish_reply(self.one_queued(), "ANSWER-1")
        self.finish_reply(self.one_queued(), request("WorkBuddy", "Q2?"))
        self.finish_reply(self.one_queued(), "ANSWER-2")
        self.finish_reply(self.one_queued(), request("DeepSeek", "Q3?"))
        self.finish_reply(self.one_queued(), "ANSWER-3")
        final = self.one_queued()

        # store.finish must turn the malformed/fourth request into a failure,
        # not into another consultation or a completion.
        self.finish_reply(final, request("WorkBuddy", "Q4?"))
        self.assertEqual(self.store.run(final)["state"], "failed")
        self.assertEqual(self.task(plan_id, 1)["state"], "failed")
        self.assertEqual(len(self.messages(room, "consultation")), 3)
        self.assertEqual(len(self.messages(room, "continuation")), 3)
        self.assertEqual(self.messages(room, "acceptance"), [])
        self.assertEqual(self.task(plan_id, 2)["state"], "skipped")
        self.assertEqual(len(self.rounds(plan_id)), 3)
        self.assertTrue(any("最多向其他成员求助 3 次" in item["body"]
                            for item in self.store.messages(room)))

    # -- the answerer cannot start a new round ---------------------------

    def test_answer_protocol_is_data_and_never_wakes_a_third_member(self):
        room, members = self.room()
        plan_id = self.plan(room, members["Codex"], {
            "tasks": [{"member": "Codex", "task": "investigate"}],
            "reviewer": "WorkBuddy", "criteria": "done",
        })
        assignment = self.one_queued()
        self.finish_reply(assignment, "PARTIAL\n" + request("DeepSeek", "Q1?"))
        answer = self.one_queued()
        answer_prompt = self.prompt_for(answer)
        self.assertIn("只回答上面的问题", answer_prompt)
        self.assertIn("不要输出 consultation 代码块", answer_prompt)
        self.finish_reply(answer, "ANSWER-1\n" + request("WorkBuddy", "SHOULD-NOT-RUN"))

        self.assertEqual(len(self.messages(room, "consultation")), 1)
        self.assertEqual(self.task(plan_id, 1)["state"], "continuing")
        continuation = self.one_queued()
        prompt = self.prompt_for(continuation)
        self.assertIn("ANSWER-1", prompt)
        self.assertIn("不会被当成新的求助执行", prompt)
        self.finish_reply(continuation, "FINAL")
        self.assertEqual(self.task(plan_id, 1)["state"], "completed")
        self.assertEqual(len(self.messages(room, "consultation")), 1)
        self.assertEqual(len(self.messages(room, "acceptance")), 1)

    # -- ordinary chat is never parsed -----------------------------------

    def test_plain_chat_mention_and_protocol_are_not_executed(self):
        room, members = self.room()
        text = "@Codex 帮我看一下\n" + request("DeepSeek", "普通聊天里的问题？")
        message, _ = self.store.post(room, text, [members["Codex"]["id"]])
        run, = self.store.queued()
        self.assertEqual(self.store.message(self.store.run(run)["message"])["kind"], "user")
        self.assertEqual(self.store.message(self.store.run(run)["message"])["id"], message)
        self.finish_reply(run, "普通回答\n" + request("DeepSeek", "不应执行"))

        self.assertEqual(self.store.run(run)["state"], "completed")
        self.assertEqual(self.messages(room, "consultation"), [])
        self.assertEqual(self.messages(room, "continuation"), [])
        self.assertEqual(self.messages(room, "acceptance"), [])
        self.assertEqual(self.store.queued(), [])

    # -- duplicate receipts ----------------------------------------------

    def test_duplicate_completions_do_not_create_extra_rounds(self):
        room, members = self.room()
        plan_id = self.plan(room, members["Codex"], {
            "tasks": [{"member": "Codex", "task": "investigate"}],
            "reviewer": "WorkBuddy", "criteria": "done",
        })
        assignment = self.one_queued()
        self.finish_reply(assignment, request("DeepSeek", "Q1?"))
        task_message = self.store.message(self.store.run(assignment)["message"])
        meta = json.loads(task_message["meta"])
        managed.advance(self.store, self.store.run(assignment), task_message, meta)
        self.store.finish(assignment, "completed")
        self.assertEqual(len(self.messages(room, "consultation")), 1)

        answer = self.one_queued()
        self.finish_reply(answer, "ANSWER-1")
        answer_message = self.store.message(self.store.run(answer)["message"])
        answer_meta = json.loads(answer_message["meta"])
        managed.advance(self.store, self.store.run(answer), answer_message, answer_meta)
        self.store.finish(answer, "completed")
        self.assertEqual(len(self.messages(room, "continuation")), 1)

        final = self.one_queued()
        self.finish_reply(final, "FINAL")
        final_message = self.store.message(self.store.run(final)["message"])
        final_meta = json.loads(final_message["meta"])
        managed.advance(self.store, self.store.run(final), final_message, final_meta)
        self.store.finish(final, "completed")
        self.assertEqual(len(self.messages(room, "acceptance")), 1)
        self.assertEqual(self.task(plan_id, 1)["state"], "completed")
        self.assertEqual(len(self.rounds(plan_id)), 1)

    # -- cancel / pause / reassign ---------------------------------------

    def test_cancel_during_consultation_halts_the_answer_and_downstream(self):
        room, members = self.room()
        plan_id = self.plan(room, members["Codex"], {
            "tasks": [
                {"member": "Codex", "task": "investigate"},
                {"member": "DeepSeek", "task": "downstream", "depends_on": [1]},
            ],
            "reviewer": "WorkBuddy", "criteria": "done",
        })
        self.finish_reply(self.one_queued(), request("DeepSeek", "Q1?"))
        answer = self.one_queued()
        self.engine.manage(plan_id, 1, "cancel")
        self.assertEqual(self.store.run(answer)["state"], "interrupted")
        self.assertEqual(self.task(plan_id, 1)["state"], "cancelled")
        self.assertEqual(self.task(plan_id, 2)["state"], "skipped")
        self.assertEqual(self.messages(room, "continuation"), [])
        self.assertEqual(self.messages(room, "acceptance"), [])
        self.assertEqual(self.store.queued(), [])

    def test_cancel_during_continuation_keeps_the_round_and_skips_acceptance(self):
        room, members = self.room()
        plan_id = self.plan(room, members["Codex"], {
            "tasks": [
                {"member": "Codex", "task": "investigate"},
                {"member": "DeepSeek", "task": "downstream", "depends_on": [1]},
            ],
            "reviewer": "WorkBuddy", "criteria": "done",
        })
        self.finish_reply(self.one_queued(), request("DeepSeek", "Q1?"))
        self.finish_reply(self.one_queued(), "ANSWER-1")
        continuation = self.one_queued()
        self.engine.manage(plan_id, 1, "cancel")
        self.assertEqual(self.store.run(continuation)["state"], "interrupted")
        self.assertEqual(self.task(plan_id, 1)["state"], "cancelled")
        self.assertEqual(self.task(plan_id, 2)["state"], "skipped")
        self.assertEqual(len(self.rounds(plan_id)), 1)
        self.assertEqual(self.messages(room, "acceptance"), [])
        self.assertEqual(self.store.queued(), [])

    def test_pause_keeps_the_next_continuation_queued(self):
        room, members = self.room()
        plan_id = self.plan(room, members["Codex"], {
            "tasks": [{"member": "Codex", "task": "investigate"}],
            "reviewer": "WorkBuddy", "criteria": "done",
        })
        self.finish_reply(self.one_queued(), request("DeepSeek", "Q1?"))
        answer = self.one_queued()
        self.engine.paused_rooms.add(room)
        self.finish_reply(answer, "ANSWER-1")
        continuation = self.one_queued()
        self.engine.dispatch()
        self.assertEqual(self.store.run(continuation)["state"], "queued")
        self.assertEqual(self.task(plan_id, 1)["state"], "continuing")
        self.engine.paused_rooms.discard(room)

    def test_reassign_during_consultation_keeps_the_used_round(self):
        room, members = self.room()
        plan_id = self.plan(room, members["Codex"], {
            "tasks": [{"member": "Codex", "task": "investigate"}],
            "reviewer": "DeepSeek", "criteria": "done",
        })
        self.finish_reply(self.one_queued(), request("DeepSeek", "Q1?"))
        answer = self.one_queued()
        self.engine.manage(plan_id, 1, "retry", members["WorkBuddy"]["id"])

        self.assertEqual(self.store.run(answer)["state"], "interrupted")
        task = self.task(plan_id, 1)
        self.assertEqual(task["member"], members["WorkBuddy"]["id"])
        self.assertEqual(task["state"], "queued")
        self.assertEqual(len(task["consultations"]), 1)
        self.assertTrue(task["consultations"][0]["aborted"])
        run, prompt = self.queued_prompt()
        self.assertIn("已用 1 次，剩余 2 次", prompt)

        self.finish_reply(run, request("DeepSeek", "Q2?"))
        second = self.messages(room, "consultation")[-1]
        self.assertEqual(json.loads(second["meta"])["consultation_no"], 2)
        self.assertEqual(len(self.rounds(plan_id)), 2)
        self.finish_reply(self.one_queued(), "ANSWER-2")
        self.assertEqual(self.messages(room, "acceptance"), [])
        self.finish_reply(self.one_queued(), "FINAL-2")
        self.assertEqual(self.task(plan_id, 1)["state"], "completed")
        self.assertEqual(len(self.rounds(plan_id)), 2)
        self.assertEqual(len(self.messages(room, "acceptance")), 1)

    # -- old single-round batches ----------------------------------------

    def test_legacy_single_round_batch_is_readable_and_can_use_remaining_rounds(self):
        room, members = self.room()
        plan_id = self.plan(room, members["Codex"], {
            "tasks": [{"member": "Codex", "task": "investigate"}],
            "reviewer": "DeepSeek", "criteria": "done",
        })
        self.finish_reply(self.one_queued(), "PARTIAL-1\n" + request("DeepSeek", "Q1?"))
        answer1 = self.one_queued()

        # Rewrite the persisted batch in the shape written by the old
        # single-round implementation: consultation/answer, no consultations.
        data = json.loads(self.store.message(plan_id)["meta"])
        task = data["batch"]["tasks"][0]
        round_one = dict(task["consultations"][0])
        legacy = {key: round_one[key] for key in
                  ("message", "question", "target", "target_label", "source_run")}
        task["consultation"] = legacy
        task["consulted"] = True
        task["answer"] = None
        task.pop("consultations", None)
        task.pop("consultation_no", None)
        with self.store.db:
            self.store.db.execute("UPDATE messages SET meta=? WHERE id=?",
                                  (json.dumps(data, ensure_ascii=False), plan_id))

        prompt = self.prompt_for(answer1)
        self.assertIn("Q1?", prompt)
        self.assertIn("PARTIAL-1", prompt)
        self.finish_reply(answer1, "ANSWER-1")
        continuation = self.messages(room, "continuation")[-1]
        self.assertEqual(json.loads(continuation["meta"])["consultation_no"], 1)
        self.assertEqual(len(self.rounds(plan_id)), 1)
        self.assertEqual(self.rounds(plan_id)[0]["question"], "Q1?")
        self.assertEqual(self.rounds(plan_id)[0]["answer_excerpt"], "ANSWER-1")

        run, prompt = self.queued_prompt()
        self.assertIn("还可以继续求助 2 次", prompt)
        self.finish_reply(run, request("DeepSeek", "Q2?"))
        self.assertEqual(json.loads(self.messages(room, "consultation")[-1]["meta"])["consultation_no"], 2)
        self.assertEqual(len(self.rounds(plan_id)), 2)
        self.finish_reply(self.one_queued(), "ANSWER-2")
        self.finish_reply(self.one_queued(), "FINAL-2")

        acceptance = self.messages(room, "acceptance")
        self.assertEqual(len(acceptance), 1)
        acceptance_prompt = self.prompt_for(self.one_queued())
        for text in ("Q1?", "ANSWER-1", "Q2?", "ANSWER-2"):
            self.assertIn(text, acceptance_prompt)
        self.finish_reply(self.one_queued(), "OK\n【验收通过】")
        self.assertEqual(self.task(plan_id, 1)["state"], "completed")
        self.assertEqual(len(self.rounds(plan_id)), 2)


class DecisionEnvelopeTests(unittest.TestCase):
    def test_provider_progress_before_final_decision(self):
        final = '{"tasks":[],"reviewer":"A","criteria":"test"}'
        broken = '{"tasks":[{"member":"A"'
        fence = chr(96) * 3
        for reply in (broken + "\n\n" + final, "Progress\n\n" + fence + "json\n" + final + "\n" + fence):
            self.assertEqual(managed._decision_json(reply, "invalid")["reviewer"], "A")
        with self.assertRaises(ValueError):
            managed._decision_json(final + "\nSome trailing commentary", "invalid")


if __name__ == "__main__":
    unittest.main()
