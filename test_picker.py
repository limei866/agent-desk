"""Directory picker tests: the 新建会话 浏览… flow must never freeze the window."""
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import web_backend


class FakePicker:
    """Stand-in for the `--pick-directory` child process."""

    def __init__(self, block=None, output='""', hang=False):
        self.block = block
        self.output = output
        self.hang = hang
        self.pid = 4242
        self.returncode = None
        self.terminated = False
        self.killed = False

    def communicate(self, timeout=None):
        if self.hang and not self.killed:
            raise subprocess.TimeoutExpired("picker", timeout)
        if self.block is not None:
            self.block.wait(5)
        if self.killed or self.terminated:
            self.returncode = 1
        else:
            self.returncode = 0
        return self.output, ""

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        if self.block is not None:
            self.block.set()

    def kill(self):
        self.killed = True
        if self.block is not None:
            self.block.set()


class DirectoryPickerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        server = object.__new__(web_backend.Service)
        server.folder_picker = None
        self.server = server

    def start(self, popen):
        patcher = patch.object(web_backend.subprocess, "Popen", side_effect=popen)
        patcher.start()
        self.addCleanup(patcher.stop)
        answer = self.server.choose_directory({"folder": self.folder.as_posix()}, None)
        self.assertEqual(answer, {"selecting": True})

    def wait_for(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return False

    def test_picker_gets_its_own_stdin(self):
        """继承服务的 stdin 管道会让 Python 启动卡在 seek 上：子进程必须用 DEVNULL。"""
        calls = []
        started = threading.Event()

        def popen(argv, **kwargs):
            calls.append((argv, kwargs))
            started.set()
            return FakePicker()

        self.start(popen)
        self.assertTrue(started.wait(5))
        self.assertIs(calls[0][1]["stdin"], subprocess.DEVNULL)
        self.assertEqual(calls[0][1]["stdout"], subprocess.PIPE)
        self.assertTrue(self.wait_for(lambda: self.server.folder_picker["result"].done()))
        self.assertEqual(self.server.choose_directory({"pending": True}, None), {"folder": ""})

    def test_cancel_stops_a_picker_that_never_answers(self):
        block = threading.Event()
        children = []

        def popen(argv, **kwargs):
            child = FakePicker(block=block)
            children.append(child)
            return child

        self.start(popen)
        self.assertTrue(self.wait_for(lambda: children))
        self.assertEqual(self.server.choose_directory({"pending": True}, None), {"selecting": True})
        self.assertEqual(self.server.choose_directory({"cancel": True}, None), {"folder": ""})
        self.assertTrue(children[0].terminated)
        self.assertIsNone(self.server.folder_picker)
        time.sleep(0.1)
        self.assertIsNone(self.server.folder_picker)
        self.assertEqual(self.server.choose_directory({"pending": True}, None), {"folder": ""})

    def test_picker_timeout_reports_an_error_instead_of_hanging(self):
        with patch.object(web_backend, "PICKER_TIMEOUT", 0.05):
            self.start(lambda argv, **kwargs: FakePicker(hang=True))
            self.assertTrue(self.wait_for(lambda: self.server.folder_picker["result"].done()))
        with self.assertRaises(ValueError) as raised:
            self.server.choose_directory({"pending": True}, None)
        self.assertIn("目录选择窗口无响应", str(raised.exception))
        self.assertIsNone(self.server.folder_picker)

    def test_choosing_a_folder_returns_it_once(self):
        self.start(lambda argv, **kwargs: FakePicker(output='"C:\\\\Work\\\\Demo"'))
        self.assertTrue(self.wait_for(lambda: self.server.folder_picker["result"].done()))
        self.assertEqual(self.server.choose_directory({"pending": True}, None),
                         {"folder": "C:\\Work\\Demo"})
        self.assertEqual(self.server.choose_directory({"pending": True}, None), {"folder": ""})


if __name__ == "__main__":
    unittest.main()
