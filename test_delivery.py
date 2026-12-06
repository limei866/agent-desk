"""Regression checks for the desktop delivery workflows."""
import io
import json
import os
import queue
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import git_workspace as git
import managed
import model_catalog
import plan_worktrees
import verify_plan
import workbuddy_desktop
from agents import Antigravity, Control, Trae
from engine import Engine
from store import Store

CODEX = {"provider": "codex", "label": "Codex", "model": "", "mode": "workspace-write"}
WB = {"provider": "workbuddy", "label": "WorkBuddy", "model": "", "mode": "read-only"}


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.store = Store(self.path / "desk.sqlite")
        self.addCleanup(self.store.close)
        self.project = self.store.add_project("Project", self.path)
        self.room = self.store.add_room(self.project, "Team", "room", [CODEX, WB])
        self.members = {m["label"]: m for m in self.store.members(self.room)}

    def complete(self, run, text, usage=None):
        self.assertTrue(self.store.start(run))
        self.store.update_run(run, text=text, detail={"usage": usage or {}})
        self.store.finish(run, "completed")

    def plan(self):
        root, [run] = self.store.post(self.room, "ship", [self.members["Codex"]["id"]], lead=True)
        self.complete(run, json.dumps({"tasks": [
            {"member": "Codex", "task": "first"},
            {"member": "WorkBuddy", "task": "second", "depends_on": [1]},
        ], "reviewer": "WorkBuddy", "criteria": "done"}), {"total": 30})
        return root

    def test_isolated_plan_runs_workers_in_parallel_and_applies_verified_commit(self):
        source = self.path / "isolation"
        source.mkdir()
        git.git(source, "init", "-b", "main")
        (source / "README.md").write_text("test", encoding="utf8")
        git.git(source, "add", ".")
        git.git(source, "commit", "-m", "initial")
        base = git.output(source, "rev-parse", "HEAD")
        project = self.store.add_project("Isolated", source)
        room = self.store.add_room(project, "Team", "room", [CODEX, dict(WB, mode="workspace-write")])
        members = {member["label"]: member for member in self.store.members(room)}
        self.store.set_project_checks(project, [{"file": "ready.txt"}, {"argv": [
            "python", "-B", "-c", "from pathlib import Path; assert Path('merged.txt').read_text() == 'alpha beta'"
        ]}])
        barrier = threading.Barrier(2, timeout=8)
        workspaces = {}

        class Adapter:
            def run(_, job, emit, control):
                cwd = Path(job["cwd"])
                stage = job["kind"]
                emit("session", "native-" + cwd.name + "-" + stage)
                if stage == "plan":
                    emit("text", json.dumps({"tasks": [
                        {"member": "Codex", "task": "WRITE_ALPHA"},
                        {"member": "WorkBuddy", "task": "WRITE_BETA"},
                        {"member": "Codex", "task": "COMBINE_RESULTS", "depends_on": [1, 2]},
                    ], "reviewer": "WorkBuddy", "criteria": "validate output"}))
                elif stage == "assignment":
                    if "\nWRITE_ALPHA\n" in job["prompt"]:
                        workspaces["alpha"] = cwd
                        barrier.wait()
                        (cwd / "alpha.txt").write_text("alpha", encoding="utf8")
                    elif "\nWRITE_BETA\n" in job["prompt"]:
                        workspaces["beta"] = cwd
                        barrier.wait()
                        (cwd / "beta.txt").write_text("beta", encoding="utf8")
                    else:
                        workspaces["dependent"] = cwd
                        words = [(cwd / f"{name}.txt").read_text(encoding="utf8") for name in ("alpha", "beta")]
                        (cwd / "merged.txt").write_text(" ".join(words), encoding="utf8")
                        if "上一次整体验证未通过" in job["prompt"]:
                            (cwd / "ready.txt").write_text("ready", encoding="utf8")
                    emit("text", "worker done")
                elif stage == "acceptance":
                    if not job["review"] or not (cwd / "merged.txt").is_file():
                        raise RuntimeError("Reviewer did not receive the verified checkout.")
                    emit("text", "【验收通过】")
                else:
                    emit("text", "delivered")

        engine = Engine(self.store, {"codex": Adapter(), "workbuddy": Adapter()})
        root, _ = self.store.post(room, "Deliver a combined file.", [members["Codex"]["id"]],
                                  lead=True, isolate=True)
        def wait_for_batch():
            cutoff = time.monotonic() + 30
            while time.monotonic() < cutoff:
                engine.tick()
                batch = json.loads(self.store.message(root)["meta"]).get("batch", {})
                if batch.get("finished"):
                    return batch
                time.sleep(.02)
            self.fail("Timed out waiting for the plan")

        failed = wait_for_batch()
        self.assertEqual(self.store.run(failed["verifier_run"])["state"], "failed")
        self.assertEqual(git.output(source, "rev-parse", "HEAD"), base)
        engine.manage(root, 3, "retry")
        batch = wait_for_batch()
        self.assertEqual(batch.get("review_verdict"), "【验收通过】", batch)
        self.assertEqual(len(set(workspaces.values())), 3)
        self.assertTrue(all(path != source for path in workspaces.values()))
        self.assertEqual(git.output(source, "rev-parse", "HEAD"), base)
        verifier = self.store.run(batch["verifier_run"])
        self.assertEqual(verifier["state"], "completed")
        self.assertIn("+alpha beta", verifier["detail"]["diff"])
        candidate = verifier["detail"]["plan_tree"]
        self.assertEqual(self.store.member(members["WorkBuddy"]["id"])["native_id"], None)

        (source / "dirty.txt").write_text("keep", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "未提交"):
            plan_worktrees.apply(candidate, lambda: False)
        (source / "dirty.txt").unlink()
        self.assertEqual(plan_worktrees.apply(candidate, lambda: False), candidate["head"])
        self.assertEqual(plan_worktrees.apply(candidate, lambda: False), candidate["head"])
        self.assertEqual((source / "merged.txt").read_text(encoding="utf8"), "alpha beta")

    def test_consultation_includes_target_own_task_evidence(self):
        root, [leader] = self.store.post(self.room, "parallel contract", [self.members["Codex"]["id"]], lead=True)
        self.complete(leader, json.dumps({"tasks": [
            {"member": "Codex", "task": "implement api"},
            {"member": "WorkBuddy", "task": "write tests"},
        ], "reviewer": "Codex", "criteria": "contract matches"}))
        runs = {self.store.member(self.store.run(r)["member"])["label"]: r for r in self.store.queued()}
        self.complete(runs["Codex"], "Implemented returning {'total': 42, 'by_category': {}}")
        fence = chr(96) * 3
        self.complete(runs["WorkBuddy"], fence + "consultation\n" +
                      json.dumps({"to": "Codex", "question": "What keys do you return?"}) + "\n" + fence)
        [consult_run] = self.store.queued()
        engine = Engine(self.store, {})
        prompt, _ = engine.build_prompt(self.store.run(consult_run), self.members["Codex"])
        self.assertIn("你在本次计划中负责的子任务与实际成果", prompt)
        self.assertIn("by_category", prompt)

    def test_isolated_plan_reopens_on_acceptance_rejection_and_reverify_on_latest_base(self):
        source = self.path / "recovery-iso"
        source.mkdir()
        git.git(source, "init", "-b", "main")
        (source / "README.md").write_text("v0\n", encoding="utf8")
        git.git(source, "add", ".")
        git.git(source, "commit", "-m", "initial")
        project = self.store.add_project("RecoveryIso", source)
        room = self.store.add_room(project, "Team", "room", [CODEX, dict(WB, mode="workspace-write")])
        members = {m["label"]: m for m in self.store.members(room)}
        self.store.set_project_checks(project, [{"file": "feature.txt"}])
        state = {"rejections": 0}

        class Adapter:
            def run(_, job, emit, control):
                cwd = Path(job["cwd"])
                stage = job["kind"]
                if stage == "plan":
                    emit("text", json.dumps({"tasks": [
                        {"member": "WorkBuddy", "task": "WRITE_FEATURE"},
                    ], "reviewer": "Codex", "criteria": "feature.txt contains v2"}))
                elif stage == "assignment":
                    content = "v2" if "上一次验收未通过" in job["prompt"] else "v1"
                    (cwd / "feature.txt").write_text(content, encoding="utf8")
                    emit("text", "wrote " + content)
                elif stage == "acceptance":
                    if (cwd / "feature.txt").read_text(encoding="utf8") != "v2":
                        state["rejections"] += 1
                        emit("text", "需要把内容改为 v2\n【未通过】")
                    else:
                        emit("text", "内容已为 v2\n【验收通过】")
                else:
                    emit("text", "reported")

        engine = Engine(self.store, {"codex": Adapter(), "workbuddy": Adapter()})
        root, _ = self.store.post(room, "Ship v2", [members["Codex"]["id"]], lead=True, isolate=True)

        def wait_done():
            cutoff = time.monotonic() + 25
            while time.monotonic() < cutoff:
                engine.tick()
                batch = json.loads(self.store.message(root)["meta"]).get("batch", {})
                if batch.get("finished") and not engine.tasks and not self.store.queued():
                    return batch
                time.sleep(.02)
            self.fail("Timed out waiting for plan")

        rejected = wait_done()
        self.assertEqual(rejected.get("review_verdict"), "【未通过】")
        self.assertEqual(state["rejections"], 2)  # round 1 + automatic round 2 retry

        # Reopen after final acceptance rejection via manual manage(retry)
        engine.manage(root, 1, "retry")
        passed = wait_done()
        self.assertEqual(passed.get("review_verdict"), "【验收通过】")

        # Advance main branch to simulate target branch updated before merge
        (source / "upstream.txt").write_text("new main commit\n", encoding="utf8")
        git.git(source, "add", ".")
        git.git(source, "commit", "-m", "upstream change")
        meta = json.loads(self.store.message(root)["meta"])
        status = plan_worktrees.target_status(meta["isolation"])
        self.assertEqual(status["state"], "branch_updated")

        # Re-verify on latest main branch and apply cleanly
        with self.store.db:
            managed.reverify_on_latest(self.store, room, root)
        reverified = wait_done()
        self.assertEqual(reverified.get("review_verdict"), "【验收通过】")
        candidate = self.store.run(reverified["verifier_run"])["detail"]["plan_tree"]
        applied = plan_worktrees.apply(candidate, lambda: False)
        self.assertEqual(applied, candidate["head"])
        self.assertEqual((source / "feature.txt").read_text(encoding="utf8"), "v2")
        self.assertTrue((source / "upstream.txt").is_file())

    def test_plan_runs_work_then_one_automatic_review_and_report(self):
        root, [leader] = self.store.post(self.room, "ship and report", [self.members["Codex"]["id"]], lead=True)
        self.complete(leader, json.dumps({"tasks": [
            {"phase": "work", "member": "Codex", "task": "implement"},
            {"phase": "acceptance", "member": "WorkBuddy", "task": "final review", "depends_on": [1, 3]},
            {"phase": "work", "member": "WorkBuddy", "task": "write tests", "depends_on": [1]},
            {"phase": "work", "member": "Codex", "task": "integrate", "depends_on": [3]},
            {"phase": "report", "member": "Codex", "task": "final report", "depends_on": [2, 4]},
        ], "reviewer": "WorkBuddy", "criteria": "done"}))
        for expected in ("implement", "write tests", "integrate"):
            [work] = self.store.queued()
            task = self.store.message(self.store.run(work)["message"])
            self.assertEqual(task["body"], expected)
            self.complete(work, "done")
        [review] = self.store.queued()
        self.assertEqual(self.store.message(self.store.run(review)["message"])["kind"], "acceptance")
        self.complete(review, "【验收通过】")
        [report] = self.store.queued()
        self.assertEqual(self.store.message(self.store.run(report)["message"])["kind"], "report")
        self.complete(report, "delivered")
        self.assertEqual(self.store.queued(), [])
        self.assertTrue(json.loads(self.store.message(root)["meta"])["batch"]["finished"])

    def test_failed_local_check_goes_directly_back_to_the_worker(self):
        self.store.set_project_checks(self.project, [{"argv": [
            "python", "-c", "import pathlib, sys; print('actual-project-result'); sys.exit(not pathlib.Path('done').exists())"
        ]}])
        root = self.plan()
        [first] = self.store.queued()
        self.complete(first, "implementation done")
        [worker_run] = self.store.queued()
        engine = Engine(self.store, {})
        prompt, _ = engine.build_prompt(self.store.run(worker_run), self.members["WorkBuddy"])
        self.assertIn(managed.CHECK_REQUEST, prompt)
        self.complete(worker_run, "tests ready\n" + managed.CHECK_REQUEST)
        [check] = self.store.queued()
        self.assertEqual(self.store.message(self.store.run(check)["message"])["kind"], "task_verify")
        cutoff = time.monotonic() + 8
        while self.store.run(check)["state"] in ("queued", "running") and time.monotonic() < cutoff:
            engine.dispatch()
            engine.tick(dispatch=False)
            time.sleep(.04)
        self.assertEqual(self.store.run(check)["state"], "failed")
        [next_run] = self.store.queued()
        next_record = self.store.run(next_run)
        self.assertEqual(next_record["member"], self.members["WorkBuddy"]["id"])
        prompt, _ = engine.build_prompt(next_record, self.members["WorkBuddy"])
        self.assertIn("actual-project-result", prompt)
        self.assertIn('"exit": 1', prompt)
        self.assertEqual(self.store.plan_dispatch_count(root)["runs"], 3)
        self.path.joinpath("done").touch()
        self.complete(next_run, "tests fixed")
        [final_check] = self.store.queued()
        self.assertEqual(self.store.message(self.store.run(final_check)["message"])["kind"], "verify")

    def test_requested_check_survives_recovery_without_repeating_work(self):
        self.store.set_project_checks(self.project, [{"file": "done"}])
        root = self.plan()
        [first] = self.store.queued()
        self.complete(first, "implementation done")
        [worker] = self.store.queued()
        self.complete(worker, managed.CHECK_REQUEST)
        [old_check] = self.store.queued()
        self.store.interrupt_unfinished()
        self.assertEqual(self.store.recover_plan(root), 1)
        [check] = self.store.queued()
        self.assertNotEqual(check, old_check)
        self.complete(check, "real result")
        [resumed] = self.store.queued()
        meta = json.loads(self.store.message(self.store.run(resumed)["message"])["meta"])
        self.assertEqual(meta["source_run"], worker)
        self.assertEqual(meta["check_run"], check)

    def test_delete_room_removes_only_its_history_and_requires_idle(self):
        sibling = self.store.add_room(self.project, "sibling", "direct", [CODEX])
        project_note = self.store.save_memory("project", self.project, "shared", "keep")
        self.store.save_memory("room", self.room, "private", "delete")
        root, [run] = self.store.post(self.room, "goal", [self.members["Codex"]["id"]], lead=True)
        self.store.set_dispatch_limits(self.room, 7, 0, root)
        self.store.setting("active_room", self.room)
        self.store.setting("workbuddy_history_room", self.room)
        self.store.record_history(sibling, "you", "history", "keep")
        workbuddy_desktop.import_history(self.store, self.room, [
            {"message_id": "1", "role": "assistant", "msg_type": "text", "content": ["local history"]}])
        engine = Engine(self.store, {})
        with self.assertRaises(ValueError):
            engine.delete_room(self.room)
        self.assertEqual(self.store.run(run)["state"], "queued")
        self.store.interrupt_unfinished()
        self.assertTrue(self.store.saved_plans(self.room))
        self.store.archive(self.room, True)
        engine.delete_room(self.room)
        self.assertIsNone(self.store.room(self.room))
        self.assertIsNone(self.store.run(run))
        self.assertEqual(self.store.messages(self.room), [])
        self.assertEqual(self.store.saved_plans(self.room), [])
        self.assertEqual(self.store.memory_notes("room", self.room), [])
        self.assertEqual(self.store.memory_notes("project", self.project)[0]["id"], project_note)
        self.assertEqual([m["body"] for m in self.store.messages(sibling)], ["keep"])
        self.assertNotIn("active_room", self.store.settings())
        self.assertNotIn("workbuddy_history_room", self.store.settings())
        self.assertNotIn(f"dispatch-limit:{root}", self.store.settings())
        self.assertEqual(self.store.rows("PRAGMA foreign_key_check"), [])

    def test_recovery_resumes_only_unfinished_work_and_gates_review(self):
        self.store.set_project_checks(self.project, [{"file": "fixture.txt"}])
        root = self.plan()
        [first] = self.store.queued()
        self.complete(first, "done")
        [second] = self.store.queued()
        self.store.start(second)
        self.store.interrupt_unfinished()
        with self.assertRaises(ValueError):
            self.store.recover_plan(root)
        self.assertEqual(self.store.recover_plan(root, True), 1)
        [new] = self.store.queued()
        self.assertNotEqual(new, second)
        self.assertEqual(self.store.run(first)["state"], "completed")
        self.complete(new, "done")
        [verifier] = self.store.queued()
        self.assertEqual(self.store.message(self.store.run(verifier)["message"])["kind"], "verify")
        engine = Engine(self.store, {})
        try:
            for _ in range(120):
                engine.tick()
                if self.store.run(verifier)["state"] == "failed":
                    break
                time.sleep(.02)
            self.assertEqual(self.store.run(verifier)["state"], "failed")
            self.assertEqual(self.store.queued(), [])
        finally:
            engine.stop_watchers()
        self.path.joinpath("fixture.txt").write_text("proof", encoding="utf8")
        with self.store.db:
            managed.retry_checks(self.store, self.room, root)
        [retry] = self.store.queued()
        self.assertEqual(self.store.message(self.store.run(retry)["message"])["kind"], "verify")
        self.complete(retry, "checks passed")
        [review] = self.store.queued()
        self.assertEqual(self.store.message(self.store.run(review)["message"])["kind"], "acceptance")

    def test_restart_before_initial_plan_is_generated(self):
        root, [run] = self.store.post(self.room, "plan first", [self.members["Codex"]["id"]], lead=True)
        self.store.interrupt_unfinished()
        self.assertEqual(self.store.run(run)["state"], "interrupted")
        self.assertEqual(self.store.recover_plan(root), 1)
        [resumed] = self.store.queued()
        self.assertNotEqual(resumed, run)
        self.assertEqual(self.store.run(resumed)["message"], root)

    def test_budget_blocks_and_explicitly_resumes_queue(self):
        self.store.set_dispatch_limits(self.room, 8, 30)
        root = self.plan()
        [run] = self.store.queued()
        engine = Engine(self.store, {})
        _, reason = engine._budget_block(self.store.room(self.room), self.store.message(self.store.run(run)["message"]))
        self.assertIn("30 tokens", reason)
        engine.dispatch()
        engine.dispatch()
        self.assertEqual(self.store.run(run)["state"], "queued")
        notices = [msg for msg in self.store.messages(self.room) if msg["author"] == "预算"]
        self.assertEqual(len(notices), 1)
        self.store.set_dispatch_limits(self.room, 2, 0, root)
        _, reason = engine._budget_block(self.store.room(self.room), self.store.message(self.store.run(run)["message"]))
        self.assertFalse(reason)
        self.complete(run, "done")
        [next_run] = self.store.queued()
        _, reason = engine._budget_block(self.store.room(self.room), self.store.message(self.store.run(next_run)["message"]))
        self.assertIn("2", reason)
        self.assertEqual(self.store.room_usage(self.room)["known_tokens"], 1)

    def test_discussion_crosses_tasks_but_stops_after_six_turns(self):
        self.store.record_history(self.room, "Codex", "history", "release includes draft schema")
        root = self.store.start_discussion(self.room, "review release", self.members["Codex"]["id"])
        engine = Engine(self.store, {})
        for step in range(6):
            [run] = self.store.queued()
            record = self.store.run(run)
            if step == 0:
                prompt, _ = engine.build_prompt(record, self.members["Codex"])
                self.assertIn("draft schema", prompt)
                self.assertEqual(record["message"], root)
            target = "WorkBuddy" if step % 2 == 0 else "Codex"
            fence = chr(96) * 3
            text = fence + "discussion\n" + json.dumps({"to": target, "question": f"round {step}"}) + "\n" + fence
            self.complete(run, text)
        self.assertEqual(self.store.queued(), [])

    def test_model_catalog_reads_runtime_values_and_ignores_hidden_options(self):
        class FakeCodex:
            def __init__(self):
                from queue import Queue
                self.events = Queue()
                self.closed = False

            def send(self, message):
                method = message["method"]
                if method == "initialize":
                    self.events.put({"id": message["id"], "result": {}})
                if method == "model/list":
                    opts = message["params"]
                    self.assert_request(opts)
                    page = {"data": [{"model": "gpt-visible", "displayName": "Visible", "isDefault": True},
                                     {"model": "gpt-hidden", "hidden": True}], "nextCursor": "next"}
                    if opts.get("cursor"):
                        page = {"data": [{"model": "gpt-more"}], "nextCursor": None}
                    self.events.put({"id": message["id"], "result": page})

            def assert_request(self, opts):
                if opts["includeHidden"] is not False:
                    raise AssertionError("Hidden catalog entries must not be requested.")

            def close(self):
                self.closed = True

        process = FakeCodex()
        with patch("agents.start_codex_server", return_value=process):
            entries, _ = model_catalog.discover("codex", "headless", self.path, {})
        self.assertEqual([m["value"] for m in entries], ["gpt-visible", "gpt-more"])
        self.assertTrue(entries[0]["default"])
        self.assertTrue(process.closed)
        catalog = {"groups": [{"id": "account", "models": [{"id": "a"}]},
                              {"id": "official", "models": [{"id": "b"}]},
                              {"id": "unavailable", "models": [{"id": "c"}]}],
                   "routableProviders": ["account", "official"]}
        with patch("bridge.Client.models", return_value=catalog):
            desktop, _ = model_catalog.discover("deepseek", "desktop", self.path, {})
            headless, _ = model_catalog.discover("deepseek", "headless", self.path, {"dsh_route": "official"})
        self.assertEqual([m["value"] for m in desktop], ["account/a", "official/b"])
        self.assertEqual([m["value"] for m in headless], ["b"])

    def test_antigravity_catalog_reads_cli_tab_and_aligned_space_output(self):
        listing = ("Model ID\tDisplay name\n"
                   "gemini-4-neon-high\tGemini 4 Neon (High)\n"
                   "gemini-4-carbon-low   Gemini 4 Carbon (Low)\n")
        result = subprocess.CompletedProcess([], 0, stdout=listing, stderr="Fetching available models...")
        with patch("agents.native_cli", return_value="agy.exe"), patch(
            "model_catalog.subprocess.run", return_value=result
        ):
            entries, origin = model_catalog.discover("antigravity", "headless", self.path, {})
        self.assertEqual(entries, [
            {"value": "gemini-4-neon-high", "label": "Gemini 4 Neon (High)"},
            {"value": "gemini-4-carbon-low", "label": "Gemini 4 Carbon (Low)"},
        ])
        self.assertEqual(origin, "Antigravity CLI")

    def test_antigravity_stream_resumes_native_id_and_keeps_read_only_mode(self):
        from types import SimpleNamespace

        class FakeProcess:
            def __init__(self):
                self.child = SimpleNamespace(stdin=io.StringIO())
                self.events = queue.Queue()
                for event in [
                    {"event": "init", "conversation_id": "g1"},
                    {"event": "step_update", "step_update": {
                        "step_index": 2, "step_type": "tool", "state": "DONE",
                        "tool_info": {"name": "view_file", "output": "sample"}}},
                    {"event": "result", "result": {
                        "conversation_id": "g1", "status": "SUCCESS", "response": "finished"}},
                ]:
                    self.events.put(event)

            def send(self, value):
                self.message = value

            def close(self):
                pass

        process = FakeProcess()
        events = []
        with patch("agents.native_cli", return_value="agy.exe"), patch("agents.Process", return_value=process) as run:
            Antigravity.run({"cwd": self.path, "mode": "read-only", "native_id": "g1", "run_id": "r1",
                             "model": "gemini-model", "prompt": "inspect"}, lambda k, v: events.append((k, v)), Control())
        args = run.call_args.args[0]
        self.assertEqual(args[args.index("--conversation") + 1], "g1")
        self.assertEqual(args[args.index("--mode") + 1], "plan")
        self.assertEqual(args[args.index("--model") + 1], "gemini-model")
        self.assertEqual(process.message["message"]["content"], "inspect")
        self.assertIn(("text", "finished"), events)

    def test_trae_opens_its_own_app_server(self):
        with patch("agents.native_cli", return_value="traecli.exe"), patch("agents.Process") as launch:
            Trae.open_server(self.path, {})
        launch.assert_called_once_with(["traecli.exe", "app-server", "--listen", "stdio://"], self.path)

    def test_workbuddy_catalog_extracts_only_the_model_argument(self):
        help_text = ("  --model <model> Model ID. Currently supported: (alpha,\n"
                     "    beta.2, vendor/code)\n  --text-to-image-model <model> Image ID")
        with patch("agents.workbuddy_command", return_value=["codebuddy"]), patch(
            "model_catalog.subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout=help_text)
        ):
            entries, origin = model_catalog.discover("workbuddy", "headless", self.path, {})
        self.assertEqual([m["value"] for m in entries], ["alpha", "beta.2", "vendor/code"])
        self.assertEqual(origin, "WorkBuddy Code CLI")

    def test_workbuddy_import_is_ordered_and_idempotent(self):
        items = [{"message_id": "2", "msg_type": "text", "role": "assistant",
                  "created_at": "2026-12-05T23:01:00Z", "content": ["answer"]},
                 {"message_id": "1", "msg_type": "text", "role": "user",
                  "created_at": "2026-12-05T23:00:00Z", "content": ["question"]}]
        self.assertEqual(workbuddy_desktop.import_history(self.store, self.room, items), 2)
        self.assertEqual(workbuddy_desktop.import_history(self.store, self.room, items), 0)
        messages = self.store.messages(self.room)
        self.assertEqual([m["body"] for m in messages], ["question", "answer"])

    def test_workbuddy_desktop_wire_protocol(self):
        responses = iter([{"online": True}, {"message_id": "2"}, {"messages": [{"message_id": "3"}]}])
        requests = []

        def response(request, *, timeout):
            self.assertEqual(timeout, 20)
            self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
            self.assertNotIn("Authorization", request.headers)
            requests.append((request.full_url, request.get_method(), request.data))
            return io.BytesIO(json.dumps({"code": 0, "data": next(responses)}).encode("utf-8"))

        with patch.dict(os.environ, {"AGENT_DESK_WORKBUDDY_TOKEN": "test-token"}), patch.object(
            workbuddy_desktop, "urlopen", side_effect=response
        ):
            self.assertTrue(workbuddy_desktop.online())
            self.assertEqual(workbuddy_desktop.send("测试"), "2")
            self.assertEqual(workbuddy_desktop.history("2"), [{"message_id": "3"}])
        base = "https://www.workbuddy.cn/openapi/v2/localassistant"
        self.assertEqual(requests[0], (base, "GET", None))
        self.assertEqual(requests[1][:2], (base + "/message", "POST"))
        self.assertEqual(json.loads(requests[1][2]), {"content": "测试", "msg_type": "text"})
        self.assertEqual(requests[2], (base + "/message?message_id=2", "GET", None))

    def test_git_worktree_merge_verification_and_conflict(self):
        root = self.path / "main"
        root.mkdir()
        git.git(root, "init", "-b", "main")
        artifact = root / "result.txt"
        artifact.write_text("base", encoding="utf8")
        git.git(root, "add", ".")
        git.git(root, "commit", "-m", "base")
        base = git.output(root, "rev-parse", "HEAD")
        left = git.add(root, self.path / "trees", "left")
        right = git.add(root, self.path / "trees", "right")
        Path(left["target"], "result.txt").write_text("left", encoding="utf8")
        Path(right["target"], "result.txt").write_text("right", encoding="utf8")
        diff = git.review(left)
        self.assertIn("result.txt", diff["status"])
        self.assertIn("+left", diff["uncommitted"])
        git.snapshot(left)
        git.snapshot(right)
        self.assertIn("+left", git.review(left)["committed"])

        def checks(candidate, status=0):
            verify_plan.run({"cwd": str(candidate), "checks": [{"file": "result.txt"},
                {"argv": ["python", "-c", f"raise SystemExit({status})"]}]}, lambda *_: None, Control())

        with self.assertRaises(RuntimeError):
            git.verified_merge(left, lambda candidate: checks(candidate, 3))
        self.assertEqual(git.output(root, "rev-parse", "HEAD"), base)
        self.assertEqual(artifact.read_text(encoding="utf8"), "base")
        with self.assertRaisesRegex(ValueError, "取消"):
            git.verified_merge(left, checks, cancelled=lambda: True)
        self.assertEqual(git.output(root, "rev-parse", "HEAD"), base)
        merged = git.verified_merge(left, checks)
        self.assertEqual(artifact.read_text(encoding="utf8"), "left")
        with self.assertRaises(ValueError):
            git.verified_merge(right, checks)
        self.assertEqual(git.output(root, "rev-parse", "HEAD"), merged)
        self.assertEqual(git.output(root, "status", "--porcelain"), "")


class ServiceTests(unittest.TestCase):
    @unittest.skipUnless(Path("web/dist/index.html").is_file(), "build web assets first")
    def test_local_api_login_persistence_and_graceful_parent_exit(self):
        with tempfile.TemporaryDirectory() as temp:
            for attempt in range(2):
                service = subprocess.Popen([sys.executable, "-B", "web_backend.py", "--data-dir", temp,
                                            "--parent-pipe"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE)
                try:
                    address = service.stdout.readline().decode().strip()
                    self.assertTrue(address, service.stderr.peek(512).decode(errors="replace") if not address else "")
                    origin, token = address.split("/#")
                    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}

                    def get(path, options=headers, data=None):
                        payload = json.dumps(data).encode() if data is not None else None
                        with urlopen(Request(origin + path, data=payload, headers=options), timeout=8) as res:
                            return json.load(res)

                    with self.assertRaises(HTTPError) as rejected:
                        get("/api/state", {})
                    self.assertEqual(rejected.exception.code, 403)
                    rejected.exception.close()
                    with self.assertRaises(HTTPError) as rejected:
                        get("/api/state", {**headers, "Origin": "https://example.org"})
                    self.assertEqual(rejected.exception.code, 403)
                    rejected.exception.close()
                    if not attempt:
                        room = get("/api/action", data={"action": "new", "folder": temp, "title": "Persistent",
                                                        "providers": ["codex", "workbuddy"]})["room"]
                        self.assertEqual(len(get("/api/state?room=" + room)["members"]), 2)
                        get("/api/action", data={"action": "checks", "room": room, "checks": [{"file": "done"}]})
                    state = get("/api/state?room=" + room)
                    self.assertEqual(state["room"]["name"], "Persistent")
                    self.assertEqual(state["checks"], [{"file": "done"}])
                finally:
                    service.stdin.close()
                    service.wait(timeout=12)
                    service.stdout.close()
                    error = service.stderr.read().decode(errors="replace")
                    service.stderr.close()
                self.assertEqual(service.returncode, 0, error)


if __name__ == "__main__":
    unittest.main()
