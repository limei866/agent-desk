"""Persistence, scoping and prompt tests for shared memory."""
import json
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

from engine import Engine, memory_context
from memory_panel import MemoryPanel
from store import Store


MEMBER = dict(label="Agent", provider="codex", model="", mode="read-only")


class SharedMemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.store = Store(self.path / "test.sqlite")
        self.addCleanup(lambda: self.store.close())
        self.project = self.store.add_project("Project", self.path)
        sibling = self.path / "other"
        sibling.mkdir()
        self.other = self.store.add_project("Other", sibling)
        self.first = self.store.add_room(self.project, "First", "direct", [MEMBER])
        self.next = self.store.add_room(self.project, "Next", "direct", [MEMBER])
        self.isolated = self.store.add_room(self.other, "Isolated", "direct", [MEMBER])

    def prompt_for(self, room, *, lead=False):
        member, = self.store.members(room)
        _, (run,) = self.store.post(room, "Check current memory", [member["id"]], lead=lead)
        text, _ = Engine(self.store).build_prompt(self.store.run(run), member)
        return text

    def test_cross_room_and_project_isolation_after_reopen(self):
        self.store.save_memory("project", self.project, "Shared", "SHARED-PROJECT")
        self.store.save_memory("room", self.first, "First only", "FIRST-ROOM")
        self.store.save_memory("room", self.next, "Next only", "NEXT-ROOM")
        self.store.save_memory("project", self.other, "Other", "OTHER-PROJECT")
        self.store.close()
        self.store = Store(self.path / "test.sqlite")
        first = self.prompt_for(self.first)
        self.assertIn("SHARED-PROJECT", first)
        self.assertIn("FIRST-ROOM", first)
        self.assertNotIn("NEXT-ROOM", first)
        second = self.prompt_for(self.next, lead=True)
        self.assertIn("SHARED-PROJECT", second)
        self.assertIn("NEXT-ROOM", second)
        self.assertNotIn("FIRST-ROOM", second)
        self.assertNotIn("OTHER-PROJECT", second)
        self.assertNotIn("SHARED-PROJECT", self.prompt_for(self.isolated))

    def test_edit_delete_and_stale_revision(self):
        ident = self.store.save_memory("project", self.project, "Contract", "FIRST-VALUE")
        old, = self.store.memory_notes("project", self.project)
        self.store.save_memory("project", self.project, "Contract", "NEW-VALUE",
                               note=ident, revision=old["updated"])
        for project in (self.project, self.other):
            with self.subTest(project=project), self.assertRaises(ValueError):
                self.store.delete_memory("project", project, ident, old["updated"])
        middle = self.prompt_for(self.next)
        self.assertIn("NEW-VALUE", middle)
        self.assertNotIn("FIRST-VALUE", middle)
        current, = self.store.memory_notes("project", self.project)
        self.store.delete_memory("project", self.project, ident, current["updated"])
        end = self.prompt_for(self.next)
        self.assertNotIn("NEW-VALUE", end)
        self.assertIn('"项目约定": []', end)

    def test_bounds_and_priority_across_scopes(self):
        self.store.save_memory("room", self.next, "One room note", "KEEP-ROOM")
        for i in range(4):
            self.store.save_memory("project", self.project, f"Entry {i}", str(i) * 2000)
        text = memory_context(self.store.memory_for_room(self.next))
        data = json.loads(text.split("\n", 1)[-1])
        self.assertEqual(data["项目约定"][0]["标题"], "Entry 3")
        self.assertEqual(data["房间决策"][0]["内容"], "KEEP-ROOM")
        self.assertEqual(data["受长度限制未载入的条数"], 3)
        with self.assertRaises(ValueError):
            self.store.save_memory("room", self.next, "Bad", "x" * 2001)

    def test_existing_database_gains_memory_table(self):
        with self.store.db:
            self.store.db.execute("DROP TABLE memory_notes")
        self.store.close()
        self.store = Store(self.path / "test.sqlite")
        self.store.save_memory("project", self.project, "New", "No migration replacement")
        self.assertEqual(len(self.store.memory_for_room(self.first)), 1)
        self.assertEqual(self.store.room(self.first)["name"], "First")

    def test_editor_can_switch_scope_save_edit_and_delete(self):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        pane = MemoryPanel(root, self.store, self.store.room(self.first))
        self.addCleanup(pane.win.destroy)
        pane.note_title.insert(0, "Build")
        pane.body.insert("1.0", "PROJECT-555")
        pane.save()
        self.assertEqual(pane.fields(), ("Build", "PROJECT-555"))
        pane.scope_choice.current(1)
        pane.change_scope()
        self.assertEqual(pane.fields(), ("", ""))
        pane.note_title.insert(0, "Design")
        pane.body.insert("1.0", "ROOM-444")
        pane.save()
        pane.body.delete("1.0", "end")
        pane.body.insert("1.0", "ROOM-333")
        pane.save()
        self.assertEqual(self.store.memory_notes("room", self.first)[0]["body"], "ROOM-333")
        with patch("memory_panel.messagebox.askyesno", return_value=True):
            pane.delete()
        self.assertEqual(self.store.memory_notes("room", self.first), [])
        self.assertEqual(self.store.memory_notes("project", self.project)[0]["body"], "PROJECT-555")
