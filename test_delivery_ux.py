"""Unit tests for worktree setup commands, plan cleanup, git remotes/push, and terminal execution."""
import json
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

import git_workspace as git
import plan_worktrees
from store import Store

CODEX = {"provider": "codex", "label": "Codex", "model": "", "mode": "workspace-write"}


def init_repo(path, branch="main"):
    path.mkdir(parents=True, exist_ok=True)
    git.git(path, "init", "-b", branch)
    (path / "README.md").write_text("initial\n", encoding="utf-8")
    git.git(path, "add", ".")
    git.git(path, "commit", "-m", "initial")
    return path


class DeliveryUXTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.store = Store(self.path / "desk.sqlite")
        self.addCleanup(self.store.close)
        self.python = f'"{sys.executable}"'

    def test_project_setup_command_persistence_and_validation(self):
        project = self.store.add_project("App", self.path)
        self.assertEqual(self.store.project_setup_command(project), "")

        self.store.set_project_setup_command(project, "  npm ci  ")
        self.assertEqual(self.store.project_setup_command(project), "npm ci")
        self.assertEqual(self.store.settings().get(f"project-setup:{project}"), "npm ci")

        self.store.set_project_setup_command(project, "   ")
        self.assertEqual(self.store.project_setup_command(project), "")
        self.assertNotIn(f"project-setup:{project}", self.store.settings())

        with self.assertRaises(ValueError):
            self.store.set_project_setup_command(project, None)
        with self.assertRaises(ValueError):
            self.store.set_project_setup_command(project, 123)
        with self.assertRaises(ValueError):
            self.store.set_project_setup_command(project, "x" * 1001)

    def test_post_isolate_setup_command_and_prepare_runs_once(self):
        repo = init_repo(self.path / "repo")
        project = self.store.add_project("Repo", repo)
        room = self.store.add_room(project, "Team", "room", [CODEX])
        member = self.store.members(room)[0]["id"]

        msg_plain, _ = self.store.post(room, "plan without setup", [member], lead=True, isolate=True)
        iso_plain = json.loads(self.store.message(msg_plain)["meta"])["isolation"]
        self.assertNotIn("setup_command", iso_plain)

        setup_cmd = (
            f"{self.python} -c "
            "\"from pathlib import Path; p = Path('setup_runs.log'); "
            "p.write_text((p.read_text() if p.exists() else '') + 'ran\\n')\""
        )
        self.store.set_project_setup_command(project, setup_cmd)

        msg_setup, _ = self.store.post(room, "plan with setup", [member], lead=True, isolate=True)
        iso_setup = json.loads(self.store.message(msg_setup)["meta"])["isolation"]
        self.assertEqual(iso_setup["setup_command"], setup_cmd)

        tree = plan_worktrees.layout(iso_setup, "task-1")
        plan_worktrees.prepare(tree, [], lambda: False)
        log_file = Path(tree["cwd"]) / "setup_runs.log"
        self.assertEqual(log_file.read_text(encoding="utf-8").splitlines(), ["ran"])

        # Re-preparing the existing worktree must not re-run the setup command.
        plan_worktrees.prepare(tree, [], lambda: False)
        self.assertEqual(log_file.read_text(encoding="utf-8").splitlines(), ["ran"])

        failing_tree = plan_worktrees.layout(
            {**iso_setup, "setup_command": f"{self.python} -c \"import sys; print('boom-err'); sys.exit(3)\""},
            "task-fail",
        )
        with self.assertRaisesRegex(ValueError, "boom-err"):
            plan_worktrees.prepare(failing_tree, [], lambda: False)

        with self.assertRaisesRegex(ValueError, "超时"):
            git.run_setup(repo, f"{self.python} -c \"import time; time.sleep(5)\"", timeout=0.4)

    def test_plan_worktrees_info_and_cleanup_plan(self):
        repo = init_repo(self.path / "cleanup-repo")
        config_a = plan_worktrees.configure(repo)
        config_b = plan_worktrees.configure(repo)

        tree_a1 = plan_worktrees.layout(config_a, "task-1")
        tree_a2 = plan_worktrees.layout(config_a, "task-2")
        tree_b1 = plan_worktrees.layout(config_b, "task-1")
        for tree in (tree_a1, tree_a2, tree_b1):
            plan_worktrees.prepare(tree, [], lambda: False)

        info_a = plan_worktrees.plan_worktrees_info(config_a)
        self.assertEqual(len(info_a["worktrees"]), 2)
        self.assertEqual(len(info_a["branches"]), 2)
        self.assertEqual(info_a["count"], 4)

        plan_dir_a = Path(tree_a1["target"]).parent
        self.assertTrue(plan_dir_a.is_dir())

        removed = plan_worktrees.cleanup_plan(config_a)
        self.assertEqual(removed, {"removed_worktrees": 2, "removed_branches": 2})
        self.assertEqual(plan_worktrees.plan_worktrees_info(config_a), {"worktrees": [], "branches": [], "count": 0})
        self.assertFalse(plan_dir_a.exists())

        # Sibling plan must remain intact.
        info_b = plan_worktrees.plan_worktrees_info(config_b)
        self.assertEqual(info_b["count"], 2)

        # Deleting a worktree directory externally should still allow cleanup_plan to prune and delete branch.
        shutil.rmtree(tree_b1["target"])
        removed_b = plan_worktrees.cleanup_plan(config_b)
        self.assertEqual(removed_b["removed_worktrees"], 1)
        self.assertEqual(removed_b["removed_branches"], 1)
        self.assertEqual(plan_worktrees.plan_worktrees_info(config_b)["count"], 0)

    def test_remote_info_github_gitlab_and_dirty_state(self):
        non_git = self.path / "plain"
        non_git.mkdir()
        self.assertFalse(git.remote_info(non_git)["is_git"])

        repo = init_repo(self.path / "remote-repo", branch="main")
        git.git(repo, "checkout", "-b", "feat/ux-flow")

        base_info = git.remote_info(repo)
        self.assertTrue(base_info["is_git"])
        self.assertEqual(base_info["branch"], "feat/ux-flow")
        self.assertEqual(base_info["remote_url"], "")
        self.assertEqual(base_info["pr_url"], "")
        self.assertFalse(base_info["dirty"])

        cases = [
            ("https://github.com/acme/desk.git", "https://github.com/acme/desk/compare/feat/ux-flow?expand=1"),
            ("https://github.com/acme/desk", "https://github.com/acme/desk/compare/feat/ux-flow?expand=1"),
            ("git@github.com:acme/desk.git", "https://github.com/acme/desk/compare/feat/ux-flow?expand=1"),
            ("ssh://git@github.com/acme/desk.git", "https://github.com/acme/desk/compare/feat/ux-flow?expand=1"),
            (
                "https://gitlab.com/org/sub/desk.git",
                "https://gitlab.com/org/sub/desk/-/merge_requests/new?merge_request[source_branch]=feat/ux-flow",
            ),
            (
                "git@gitlab.com:org/desk.git",
                "https://gitlab.com/org/desk/-/merge_requests/new?merge_request[source_branch]=feat/ux-flow",
            ),
        ]
        git.git(repo, "remote", "add", "origin", cases[0][0])
        for url, expected_pr in cases:
            git.git(repo, "remote", "set-url", "origin", url)
            info = git.remote_info(repo)
            self.assertEqual(info["remote_url"], url)
            self.assertEqual(info["pr_url"], expected_pr)

        (repo / "draft.txt").write_text("untracked\n", encoding="utf-8")
        self.assertTrue(git.remote_info(repo)["dirty"])

    def test_push_branch_to_local_bare_remote(self):
        bare = self.path / "origin.git"
        bare.mkdir()
        git.git(bare, "init", "--bare")

        repo = init_repo(self.path / "local-repo", branch="main")
        git.git(repo, "remote", "add", "origin", str(bare))
        git.git(repo, "checkout", "-b", "feat/push-test")
        (repo / "change.txt").write_text("hello\n", encoding="utf-8")
        git.git(repo, "add", ".")
        git.git(repo, "commit", "-m", "add change")
        head = git.output(repo, "rev-parse", "HEAD")

        result = git.push_branch(repo)
        self.assertEqual(result["branch"], "feat/push-test")
        self.assertEqual(result["pr_url"], "")
        self.assertEqual(git.output(bare, "rev-parse", "refs/heads/feat/push-test"), head)

        synced = git.remote_info(repo)
        self.assertEqual(synced["ahead"], 0)
        self.assertEqual(synced["behind"], 0)

        (repo / "change.txt").write_text("hello 2\n", encoding="utf-8")
        git.git(repo, "add", ".")
        git.git(repo, "commit", "-m", "second commit")
        ahead_info = git.remote_info(repo)
        self.assertEqual(ahead_info["ahead"], 1)
        self.assertEqual(ahead_info["behind"], 0)

        # Explicit branch argument pushes a non-current branch too.
        explicit = git.push_branch(repo, branch="main")
        self.assertEqual(explicit["branch"], "main")
        self.assertEqual(git.output(bare, "rev-parse", "refs/heads/main"), git.output(repo, "rev-parse", "main"))

    def test_run_terminal_command_success_failure_timeout_and_validation(self):
        ok = git.run_terminal_command(self.path, f"{self.python} -c \"print('hello-terminal')\"")
        self.assertEqual(ok["exit"], 0)
        self.assertEqual(ok["cwd"], str(self.path))
        self.assertIn("hello-terminal", ok["output"])

        failed = git.run_terminal_command(
            self.path, f"{self.python} -c \"import sys; sys.stderr.write('bad-arg\\n'); sys.exit(7)\""
        )
        self.assertEqual(failed["exit"], 7)
        self.assertIn("bad-arg", failed["output"])

        started = time.monotonic()
        timed = git.run_terminal_command(self.path, f"{self.python} -c \"import time; time.sleep(10)\"", timeout=0.4)
        elapsed = time.monotonic() - started
        self.assertEqual(timed["exit"], 124)
        self.assertLess(elapsed, 5.0)

        for invalid in ("", "   ", None, "a" * 1001):
            with self.assertRaises(ValueError):
                git.run_terminal_command(self.path, invalid)
        with self.assertRaises(ValueError):
            git.run_terminal_command(self.path / "missing-dir", "echo hi")

    @unittest.skipUnless(Path("web/dist/index.html").is_file(), "build web assets first")
    def test_sse_stream_diagnostics_setup_and_terminal_api(self):
        import subprocess
        from urllib.request import Request, urlopen

        with tempfile.TemporaryDirectory() as temp:
            proc = subprocess.Popen(
                [sys.executable, "-B", "web_backend.py", "--data-dir", temp, "--parent-pipe"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                address = proc.stdout.readline().decode().strip()
                origin, token = address.split("/#")
                headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}

                def api(path, body=None):
                    payload = json.dumps(body).encode("utf-8") if body is not None else None
                    with urlopen(Request(origin + path, data=payload, headers=headers), timeout=10) as res:
                        return json.load(res)

                # Open SSE stream and verify ready event + live update event on action
                sse = urlopen(Request(origin + "/api/events?token=" + token), timeout=8)
                try:
                    first_event = sse.readline().decode("utf-8").strip()
                    first_data = sse.readline().decode("utf-8").strip()
                    sse.readline()
                    self.assertEqual(first_event, "event: ready")
                    self.assertIn("revision", first_data)

                    room = api("/api/action", {"action": "new", "folder": temp, "title": "SSE Room",
                                               "providers": ["codex", "claude"]})["room"]
                    ev_line = sse.readline().decode("utf-8").strip()
                    data_line = sse.readline().decode("utf-8").strip()
                    self.assertEqual(ev_line, "event: update")
                    self.assertIn("revision", data_line)
                finally:
                    sse.close()

                # Diagnostics endpoint
                diag = api("/api/diagnostics")
                providers = {item["provider"] for item in diag["agents"]}
                self.assertTrue({"codex", "claude", "deepseek", "workbuddy", "trae", "antigravity", "acp"} <= providers)

                # Setup command persistence & terminal command execution
                api("/api/action", {"action": "setup_command", "room": room, "command": "echo ready"})
                state = api("/api/state?room=" + room)
                self.assertEqual(state["setupCommand"], "echo ready")
                term = api("/api/action", {"action": "terminal", "room": room, "command": f"{self.python} -c \"print('ok-sse')\""})
                self.assertEqual(term["exit"], 0)
                self.assertIn("ok-sse", term["output"])
            finally:
                proc.stdin.close()
                proc.wait(timeout=12)
                proc.stdout.close()
                err = proc.stderr.read().decode("utf-8", errors="replace")
                proc.stderr.close()
            self.assertEqual(proc.returncode, 0, err)


if __name__ == "__main__":
    unittest.main()
