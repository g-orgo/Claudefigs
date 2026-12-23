"""Tests for the manual done mark: slots.apply_done_marks, dispatch.item_ended and mark_done.resolve.

Run with: python3 scripts/test_mark_done.py
Every path is a temp file: no real ~/.claude/state is touched.
"""

import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import dispatch  # noqa: E402
import mark_done  # noqa: E402
import slots  # noqa: E402


class MarkDoneTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.done = os.path.join(self.tmp, "done.json")
        for target in (slots, mark_done):
            patcher = mock.patch.object(target, "DONE_FILE", self.done)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write_marks(self, marks: dict) -> None:
        with open(self.done, "w", encoding="utf-8") as fh:
            json.dump(marks, fh)

    def test_no_file_changes_nothing(self):
        agents = {"a1": {"id": "a1", "status": "busy", "state": "working"}}
        self.assertEqual(slots.apply_done_marks(dict(agents)), agents)

    def test_marked_busy_agent_counts_as_ended(self):
        self.write_marks({"a1": {"name": "split-x"}})
        agents = slots.apply_done_marks({"a1": {"id": "a1", "status": "busy", "state": "working"}})
        self.assertFalse(slots.is_busy(agents["a1"]))
        self.assertTrue(agents["a1"]["marked"])
        self.assertTrue(dispatch.item_ended(agents["a1"], time.time() - 600, time.time()))

    def test_marked_missing_agent_is_added_as_done(self):
        self.write_marks({"gone1234": {}})
        agents = slots.apply_done_marks({})
        self.assertEqual(agents["gone1234"]["state"], "done")

    def test_marked_agent_frees_its_slot(self):
        self.write_marks({"a1": {}})
        agents = slots.apply_done_marks({"a1": {"id": "a1", "status": "busy"}})
        records = [{"id": "a1", "name": "split-x"}]
        self.assertEqual(slots._busy_ids(agents, records), set())

    def test_corrupt_file_is_ignored(self):
        with open(self.done, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        self.assertEqual(slots.load_done_marks(), {})

    def test_resolve_by_id_name_short_name_and_full_session(self):
        records = [
            {"id": "wait-1", "name": "split-x", "state": "waiting"},
            {"id": "9acfcde1", "name": "split-icones"},
        ]
        for ref in ("9acfcde1", "split-icones", "icones", "9acfcde1-0760-4e19-8677-804d11aecad6"):
            self.assertEqual(mark_done.resolve(ref, records)["id"], "9acfcde1", ref)
        self.assertIsNone(mark_done.resolve("nada", records))

    def test_save_round_trip(self):
        mark_done.save({"a1": {"name": "split-x", "at": "now"}})
        self.assertEqual(slots.load_done_marks(), {"a1": {"name": "split-x", "at": "now"}})


if __name__ == "__main__":
    unittest.main(verbosity=1)
