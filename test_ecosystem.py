"""Unit tests for Claude Code, ACP, agent diagnostics, permissions and model catalog."""

import os
import queue
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import agents
import bridge
import model_catalog
import permissions
from agents import ACP, ADAPTERS, Cancelled, ClaudeCode, Control, PROVIDERS, acp_command, claude_command, diagnose_agents


class ClaudeCodeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)

    def test_claude_command_resolution_and_missing_hint(self):
        with patch.dict(os.environ, {"AGENT_DESK_CLAUDE": "C:/tools/claude.exe"}, clear=False):
            self.assertEqual(claude_command(), ["C:/tools/claude.exe"])

        with patch.dict(os.environ, {"AGENT_DESK_CLAUDE": ""}, clear=False), \
             patch("agents.shutil.which", side_effect=lambda name: "C:/bin/claude.exe" if name == "claude.exe" else None):
            self.assertEqual(claude_command(), ["C:/bin/claude.exe"])

        npm_cmd = self.path / "npm" / "claude.cmd"
        npm_cmd.parent.mkdir(parents=True)
        npm_cmd.write_text("@echo off\n", encoding="utf-8")
        with patch.dict(os.environ, {"AGENT_DESK_CLAUDE": "", "APPDATA": str(self.path)}, clear=False), \
             patch("agents.shutil.which", return_value=None):
            self.assertEqual(claude_command(), [str(npm_cmd)])

        local_bin = self.path / "home" / ".local" / "bin" / "claude.exe"
        local_bin.parent.mkdir(parents=True)
        local_bin.write_text("", encoding="utf-8")
        with patch.dict(os.environ, {"AGENT_DESK_CLAUDE": "", "APPDATA": str(self.path / "empty")}, clear=False), \
             patch("agents.shutil.which", return_value=None), \
             patch("agents.Path.home", return_value=self.path / "home"):
            self.assertEqual(claude_command(), [str(local_bin)])

        with patch.dict(os.environ, {"AGENT_DESK_CLAUDE": "", "APPDATA": str(self.path / "empty")}, clear=False), \
             patch("agents.shutil.which", return_value=None), \
             patch("agents.Path.home", return_value=self.path / "no-home"):
            with self.assertRaisesRegex(RuntimeError, "Claude Code"):
                claude_command()

    def test_claude_stream_json_resume_tools_and_usage(self):
        (self.path / "note.txt").write_text("hello", encoding="utf-8")
        job = {
            "cwd": str(self.path),
            "mode": "workspace-write",
            "native_id": "claude-sess-1",
            "model": "sonnet",
            "run_id": "run-1",
            "prompt": "Write note",
            "review": False,
        }
        with patch("agents.claude_command", return_value=["claude"]), patch("agents.Process") as spawn:
            proc = spawn.return_value
            proc.events = queue.Queue()
            for event in [
                {"type": "system", "subtype": "init", "session_id": "claude-sess-1"},
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "tu-1", "name": "Write",
                     "input": {"file_path": "note.txt", "content": "hello"}},
                ]}},
                {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "tu-1",
                     "content": "Successfully created and wrote to new file: note.txt"},
                ]}},
                {"type": "assistant", "message": {"content": [
                    {"type": "text", "text": "Draft reply"},
                ]}},
                {"type": "result", "subtype": "success", "session_id": "claude-sess-1",
                 "result": "Final reply", "total_cost_usd": 0.012,
                 "usage": {"input_tokens": 120, "output_tokens": 30}},
            ]:
                proc.events.put(event)

            emitted = []
            ClaudeCode.run(job, lambda k, v: emitted.append((k, v)), Control())

            args = spawn.call_args.args[0]
            self.assertEqual(args[args.index("--output-format") + 1], "stream-json")
            self.assertEqual(args[args.index("--permission-mode") + 1], "acceptEdits")
            self.assertEqual(args[args.index("--resume") + 1], "claude-sess-1")
            self.assertEqual(args[args.index("--model") + 1], "sonnet")
            proc.child.stdin.write.assert_called_once_with("Write note")

            by_kind = {}
            for kind, val in emitted:
                by_kind.setdefault(kind, []).append(val)
            self.assertEqual(by_kind["session"][0], "claude-sess-1")
            self.assertEqual(by_kind["accepted"], ["run-1"])
            self.assertEqual(by_kind["text"][-1], "Final reply")
            self.assertEqual(by_kind["usage"][0]["total"], 150)
            self.assertEqual(by_kind["usage"][0]["usd"], 0.012)
            self.assertEqual(by_kind["command"][0]["status"], "running")
            self.assertEqual(by_kind["command"][1]["status"], "completed")
            self.assertIn("+hello", by_kind["files"][0][0]["diff"])

    def test_claude_permission_modes_and_auth_error(self):
        base = {"cwd": str(self.path), "native_id": None, "model": "", "run_id": "r1", "prompt": "hi"}
        cases = [
            ({"mode": "read-only", "review": False}, "plan"),
            ({"mode": "workspace-write", "review": True}, "plan"),
            ({"mode": "workspace-write", "review": False}, "acceptEdits"),
            ({"mode": "danger-full-access", "review": False}, "bypassPermissions"),
        ]
        for overrides, expected_mode in cases:
            with patch("agents.claude_command", return_value=["claude"]), patch("agents.Process") as spawn:
                proc = spawn.return_value
                proc.events = queue.Queue()
                proc.events.put({"type": "result", "subtype": "success", "session_id": "s1", "result": "ok"})
                ClaudeCode.run({**base, **overrides}, lambda *_: None, Control())
                args = spawn.call_args.args[0]
                self.assertEqual(args[args.index("--permission-mode") + 1], expected_mode)

        with patch("agents.claude_command", return_value=["claude"]), patch("agents.Process") as spawn:
            proc = spawn.return_value
            proc.events = queue.Queue()
            proc.events.put({"type": "result", "is_error": True, "errors": ["Invalid API key · Please run /login"]})
            with self.assertRaisesRegex(RuntimeError, "/login"):
                ClaudeCode.run({**base, "mode": "read-only"}, lambda *_: None, Control())

    def test_claude_login_opens_terminal(self):
        with patch("agents.claude_command", return_value=["claude"]), patch("agents.subprocess.Popen") as popen:
            agents.login_native_cli("claude", str(self.path))
            self.assertEqual(popen.call_args.args[0], ["claude", "/login"])
            self.assertEqual(popen.call_args.kwargs["cwd"], str(self.path))


class ACPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)

    def test_acp_command_parsing(self):
        self.assertEqual(acp_command({"acp_command": ["python", "agent.py"]}), ["python", "agent.py"])
        self.assertEqual(
            acp_command({"acp_command": '"C:\\Program Files\\ACP\\agent.exe" --stdio'}),
            ["C:\\Program Files\\ACP\\agent.exe", "--stdio"],
        )
        with patch.dict(os.environ, {"AGENT_DESK_ACP": "my-acp --mode stdio"}, clear=False):
            self.assertEqual(acp_command({}), ["my-acp", "--mode", "stdio"])
        with patch.dict(os.environ, {"AGENT_DESK_ACP": ""}, clear=False):
            with self.assertRaisesRegex(RuntimeError, "ACP"):
                acp_command({})

    def test_acp_jsonrpc_lifecycle_updates_and_resume(self):
        job = {
            "cwd": str(self.path),
            "settings": {"acp_command": "fake-acp --stdio"},
            "native_id": None,
            "mode": "workspace-write",
            "model": "",
            "run_id": "run-acp",
            "prompt": "Explain ACP",
            "review": False,
        }
        with patch("agents.Process") as spawn:
            proc = spawn.return_value
            proc.events = queue.Queue()
            sent = []

            def on_send(msg):
                sent.append(msg)
                method = msg.get("method")
                if method == "initialize":
                    proc.events.put({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": 1}})
                elif method == "session/new":
                    proc.events.put({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "acp-s1"}})
                elif method == "session/prompt":
                    proc.events.put({
                        "jsonrpc": "2.0", "method": "session/update",
                        "params": {"sessionId": "acp-s1", "update": {
                            "sessionUpdate": "tool_call", "toolCallId": "tc-1",
                            "title": "Read file", "status": "in_progress",
                        }},
                    })
                    proc.events.put({
                        "jsonrpc": "2.0", "method": "session/update",
                        "params": {"sessionId": "acp-s1", "update": {
                            "sessionUpdate": "tool_call_update", "toolCallId": "tc-1",
                            "status": "completed",
                            "content": [{"type": "content", "content": {"type": "text", "text": "file body"}}],
                        }},
                    })
                    proc.events.put({
                        "jsonrpc": "2.0", "method": "session/update",
                        "params": {"sessionId": "acp-s1", "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "Hello "},
                        }},
                    })
                    proc.events.put({
                        "jsonrpc": "2.0", "method": "session/update",
                        "params": {"sessionId": "acp-s1", "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "ACP!"},
                        }},
                    })
                    proc.events.put({
                        "jsonrpc": "2.0", "id": msg["id"],
                        "result": {"stopReason": "end_turn"},
                    })

            proc.send.side_effect = on_send
            emitted = []
            ACP.run(job, lambda k, v: emitted.append((k, v)), Control())

            methods = [m["method"] for m in sent]
            self.assertEqual(methods, ["initialize", "session/new", "session/prompt"])
            self.assertEqual(sent[1]["params"]["cwd"], str(self.path))
            self.assertEqual(sent[2]["params"]["prompt"], [{"type": "text", "text": "Explain ACP"}])

            by_kind = {}
            for kind, val in emitted:
                by_kind.setdefault(kind, []).append(val)
            self.assertEqual(by_kind["session"], ["acp-s1"])
            self.assertEqual(by_kind["accepted"], ["run-acp"])
            self.assertEqual(by_kind["text"][-1], "Hello ACP!")
            self.assertEqual(by_kind["command"][0], {"id": "tc-1", "name": "Read file", "status": "running"})
            self.assertEqual(by_kind["command"][1], {"id": "tc-1", "status": "completed", "output": "file body"})

        # Verify session/load when native_id is present
        with patch("agents.Process") as spawn:
            proc = spawn.return_value
            proc.events = queue.Queue()
            sent = []

            def on_send_load(msg):
                sent.append(msg)
                method = msg.get("method")
                if method == "initialize":
                    proc.events.put({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": 1}})
                elif method == "session/load":
                    proc.events.put({"jsonrpc": "2.0", "id": msg["id"], "result": {}})
                elif method == "session/prompt":
                    proc.events.put({"jsonrpc": "2.0", "id": msg["id"], "result": {"stopReason": "end_turn"}})

            proc.send.side_effect = on_send_load
            ACP.run({**job, "native_id": "existing-acp"}, lambda *_: None, Control())
            self.assertEqual([m["method"] for m in sent], ["initialize", "session/load", "session/prompt"])
            self.assertEqual(sent[1]["params"]["sessionId"], "existing-acp")

    def test_acp_cancel_sends_session_cancel(self):
        job = {
            "cwd": str(self.path),
            "settings": {"acp_command": "fake-acp"},
            "native_id": None,
            "mode": "read-only",
            "model": "",
            "run_id": "run-cancel",
            "prompt": "Long task",
            "review": False,
        }
        control = Control()
        with patch("agents.Process") as spawn:
            proc = spawn.return_value
            proc.events = queue.Queue()
            sent = []
            prompt_id = None

            def on_send(msg):
                nonlocal prompt_id
                sent.append(msg)
                method = msg.get("method")
                if method == "initialize":
                    proc.events.put({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": 1}})
                elif method == "session/new":
                    proc.events.put({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "acp-cancel"}})
                elif method == "session/prompt":
                    prompt_id = msg["id"]
                    control.cancel.set()
                elif method == "session/cancel":
                    proc.events.put({"jsonrpc": "2.0", "id": prompt_id, "result": {"stopReason": "cancelled"}})

            proc.send.side_effect = on_send
            with self.assertRaises(Cancelled):
                ACP.run(job, lambda *_: None, control)

            cancel_msgs = [m for m in sent if m.get("method") == "session/cancel"]
            self.assertEqual(len(cancel_msgs), 1)
            self.assertEqual(cancel_msgs[0]["params"], {"sessionId": "acp-cancel"})
            self.assertNotIn("id", cancel_msgs[0])


class EcosystemRegistryAndDiagnosticsTests(unittest.TestCase):
    def test_providers_and_adapters_registered(self):
        self.assertEqual(PROVIDERS["claude"], "Claude Code")
        self.assertEqual(PROVIDERS["acp"], "ACP Agent")
        self.assertIs(ADAPTERS["claude"], ClaudeCode)
        self.assertIs(ADAPTERS["acp"], ACP)

    def test_diagnose_agents_reports_all_providers(self):
        fake_client = MagicMock()
        fake_client.health.side_effect = bridge.BridgeUnavailable("not running")
        with patch("agents.codex_command", return_value=["C:/codex.exe"]), \
             patch("agents.claude_command", return_value=["C:/claude.exe"]), \
             patch("agents.dsh_command", return_value=["C:/dsh.exe"]), \
             patch("agents.workbuddy_command", side_effect=RuntimeError("missing wb")), \
             patch("agents.native_cli", side_effect=RuntimeError("missing native")), \
             patch("agents.bridge.Client", return_value=fake_client), \
             patch.dict(os.environ, {"AGENT_DESK_ACP": ""}, clear=False):
            items = diagnose_agents({})

        self.assertEqual(
            [row["provider"] for row in items],
            ["codex", "claude", "deepseek", "workbuddy", "trae", "antigravity", "acp"],
        )
        required_keys = {"provider", "label", "installed", "ready", "binary", "status", "hint", "can_login"}
        for row in items:
            self.assertEqual(set(row.keys()), required_keys)

        by_id = {row["provider"]: row for row in items}
        self.assertTrue(by_id["codex"]["ready"])
        self.assertTrue(by_id["claude"]["ready"])
        self.assertTrue(by_id["claude"]["can_login"])
        self.assertTrue(by_id["deepseek"]["ready"])
        self.assertIn("Headless", by_id["deepseek"]["status"])
        self.assertIn("未连接", by_id["deepseek"]["status"])
        self.assertFalse(by_id["workbuddy"]["installed"])
        self.assertFalse(by_id["workbuddy"]["can_login"])
        self.assertFalse(by_id["acp"]["installed"])

        # Desktop bridge connected + ACP command configured
        fake_client.health.side_effect = None
        fake_client.health.return_value = {"ok": True}
        with patch("agents.codex_command", side_effect=RuntimeError("no")), \
             patch("agents.claude_command", side_effect=RuntimeError("no")), \
             patch("agents.dsh_command", side_effect=RuntimeError("no dsh")), \
             patch("agents.workbuddy_command", side_effect=RuntimeError("no")), \
             patch("agents.native_cli", side_effect=RuntimeError("no")), \
             patch("agents.bridge.Client", return_value=fake_client), \
             patch("agents.shutil.which", return_value="C:/bin/my-acp.exe"):
            items2 = diagnose_agents({"acp_command": "my-acp --stdio"})
        by_id2 = {row["provider"]: row for row in items2}
        self.assertTrue(by_id2["deepseek"]["ready"])
        self.assertIn("Desktop 桥接已连接", by_id2["deepseek"]["status"])
        self.assertTrue(by_id2["acp"]["ready"])
        self.assertEqual(by_id2["acp"]["binary"], "my-acp --stdio")


class ModelCatalogAndPermissionsTests(unittest.TestCase):
    def test_deepseek_headless_fallback_and_desktop_error(self):
        fake_client = MagicMock()
        fake_client.models.side_effect = bridge.BridgeUnavailable("DSH Desktop not running")
        with patch("model_catalog.bridge.Client", return_value=fake_client):
            models, source = model_catalog.discover("deepseek", "headless", ".", {})
            self.assertEqual(source, "DeepSeek Headless (默认列表)")
            self.assertEqual(
                [m["value"] for m in models],
                ["deepseek-flash", "deepseek-chat", "deepseek-reasoner"],
            )
            self.assertTrue(models[0]["default"])
            with self.assertRaises(bridge.BridgeError):
                model_catalog.discover("deepseek", "desktop", ".", {})

    def test_claude_and_acp_model_catalog(self):
        with patch("agents.claude_command", return_value=["claude"]):
            models, source = model_catalog.discover("claude", "headless", ".", {})
            self.assertEqual(source, "Claude Code CLI")
            self.assertEqual([m["value"] for m in models], ["sonnet", "opus", "haiku"])

        with patch("agents.claude_command", side_effect=RuntimeError("missing claude")):
            with self.assertRaises(RuntimeError):
                model_catalog.discover("claude", "headless", ".", {})

        models, source = model_catalog.discover("acp", "headless", ".", {"acp_command": "my-acp"})
        self.assertEqual(models, [])
        self.assertEqual(source, "ACP Runtime")

        with patch.dict(os.environ, {"AGENT_DESK_ACP": ""}, clear=False):
            with self.assertRaises(RuntimeError):
                model_catalog.discover("acp", "headless", ".", {})

    def test_permissions_for_claude_and_acp(self):
        for provider in ("claude", "acp"):
            self.assertEqual(permissions.default_approval(provider, "read-only"), "never")
            self.assertEqual(permissions.default_approval(provider, "workspace-write"), "never")
            for mode in ("read-only", "workspace-write", "danger-full-access"):
                permissions.validate(provider, mode, "never", "headless")
            with self.assertRaises(ValueError):
                permissions.validate(provider, "workspace-write", "on-request", "headless")
            with self.assertRaises(ValueError):
                permissions.validate(provider, "workspace-write", "never", "desktop")


if __name__ == "__main__":
    unittest.main()
