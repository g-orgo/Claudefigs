"""Tests for the launch slot gate: auto cap, RAM and pressure checks, noted launches, config fallback.

Run with: python3 scripts/test_slots.py
Every path is a temp file: no real ~/.claude/state, /proc value or session is touched.
"""

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import slots  # noqa: E402

BUSY = {"status": "busy"}


class SlotsBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state_dir = os.path.join(self.tmp, "state")
        os.makedirs(self.state_dir)
        self.meminfo = os.path.join(self.tmp, "meminfo")
        self.pressure = os.path.join(self.tmp, "pressure")
        self.set_mem(16280576, 16000000)
        self.set_pressure(0.0)
        patches = [
            mock.patch.object(slots, "STATE_DIR", self.state_dir),
            mock.patch.object(slots, "LAUNCHES_FILE", os.path.join(self.state_dir, "launches.json")),
            mock.patch.object(slots, "LOCK_FILE", os.path.join(self.state_dir, "launch.lock")),
            mock.patch.object(slots, "CONFIG_PATH", os.path.join(self.tmp, "missing.json")),
            mock.patch.object(slots, "MEMINFO_PATH", self.meminfo),
            mock.patch.object(slots, "PRESSURE_PATH", self.pressure),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def set_mem(self, total_kb, available_kb):
        with open(self.meminfo, "w", encoding="utf-8") as fh:
            fh.write(f"MemTotal:       {total_kb} kB\nMemAvailable:   {available_kb} kB\n")

    def set_pressure(self, avg10):
        with open(self.pressure, "w", encoding="utf-8") as fh:
            fh.write(f"some avg10={avg10:.2f} avg60=0.00 avg300=0.00 total=0\n")

    def record(self, group, index, rid):
        return {"group": group, "index": index, "id": rid, "state": "running"}


class AutoCapTest(SlotsBase):
    def test_auto_cap_is_five_with_16gb_and_12_cpus(self):
        with mock.patch.object(slots.os, "cpu_count", return_value=12):
            self.assertEqual(slots.max_sessions(slots.load_config()), 5)

    def test_configured_integer_overrides_auto(self):
        self.assertEqual(slots.max_sessions({"max_sessions": 3}), 3)

    def test_config_fallback_on_invalid_values(self):
        with open(slots.CONFIG_PATH, "w", encoding="utf-8") as fh:
            json.dump({"max_sessions": "many", "session_mb": -4, "reserve_mb": True}, fh)
        cfg = slots.load_config()
        self.assertEqual(cfg["max_sessions"], "auto")
        self.assertEqual(cfg["session_mb"], slots.DEFAULT_SESSION_MB)
        self.assertEqual(cfg["reserve_mb"], slots.default_reserve(15899.0))

    def test_config_fallback_on_unreadable_file(self):
        with open(slots.CONFIG_PATH, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        self.assertEqual(slots.load_config()["max_sessions"], "auto")


class FreeSlotsTest(SlotsBase):
    def test_low_ram_with_running_session_gives_zero(self):
        self.set_mem(16280576, 2000 * 1024)
        agents = {"a1": BUSY}
        records = [self.record("g", 1, "a1")]
        self.assertEqual(slots.free_slots(agents, records, limit=5), 0)

    def test_memory_pressure_gives_zero(self):
        self.set_pressure(15.0)
        self.assertEqual(slots.free_slots({}, [], limit=5), 0)

    def test_nothing_running_gives_one_even_with_low_ram(self):
        self.set_mem(16280576, 100 * 1024)
        self.assertEqual(slots.free_slots({}, [], limit=5), 1)

    def test_idle_group_gets_one_slot_with_low_ram_while_another_group_runs(self):
        # Seen on 2026-12-24: 2973 MB available, one busy session of another group, the queue never moved.
        self.set_mem(16280576, 2973 * 1024)
        agents = {"a1": {"status": "idle", "state": "done"}, "b1": BUSY}
        records = [self.record("a", 1, "a1"), self.record("b", 1, "b1")]
        self.assertEqual(slots.free_slots(agents, records, limit=5), 0)
        self.assertEqual(slots.free_slots(agents, records, limit=5, group="a"), 1)
        self.assertEqual(slots.free_slots(agents, records, limit=5, group="b"), 0)

    def test_idle_group_slot_keeps_the_safety_limits(self):
        agents = {"b1": BUSY}
        records = [self.record("a", 1, "a1"), self.record("b", 1, "b1")]
        self.set_mem(16280576, 2973 * 1024)
        self.assertEqual(slots.free_slots(agents, records, limit=1, group="a"), 0)
        slots.note_launch("a1")
        self.assertEqual(slots.free_slots(agents, records, limit=5, group="a"), 0)
        self.set_mem(16280576, 900 * 1024)
        self.assertEqual(slots.free_slots(agents, records, limit=5, group="c"), 0)
        self.set_mem(16280576, 2973 * 1024)
        self.set_pressure(15.0)
        self.assertEqual(slots.free_slots(agents, records, limit=5, group="c"), 0)

    def test_recent_launches_reserve_ram(self):
        # About 2385 MB reserve (15% of 15899 MB) plus 4 sessions of 1500 MB free: 4 slots.
        self.set_mem(16280576, 8500 * 1024)
        self.assertEqual(slots.free_slots({}, [], limit=5), 4)
        slots.note_launch("n1")
        slots.note_launch("n2")
        # Two noted launches count as running and reserve 3000 MB: 3 slots by cap, 2 by RAM.
        self.assertEqual(slots.free_slots({}, [], limit=5), 2)

    def test_noted_launch_counts_as_running_for_its_window(self):
        slots.note_launch("n1")
        self.assertEqual(slots.free_slots({}, [], limit=2), 1)

    def test_two_groups_share_the_limit(self):
        agents = {"a1": BUSY, "a2": BUSY, "b1": BUSY}
        records = [self.record("a", 1, "a1"), self.record("a", 2, "a2"), self.record("b", 1, "b1")]
        self.assertEqual(slots.free_slots(agents, records, limit=3), 0)
        self.assertEqual(slots.free_slots(agents, records, limit=4), 1)

    def test_stale_snapshot_still_counts_a_launch_noted_after_it(self):
        # The agent list was read 60 s ago; a launch noted since then is newer than the snapshot.
        agents_at = slots.time.time() - 60
        slots.note_launch("n1")
        self.assertEqual(slots.free_slots({}, [], now=agents_at, limit=1), 0)

    def test_waiting_records_do_not_occupy_slots(self):
        records = [{"group": "g", "index": 1, "id": "w1", "state": "waiting"}]
        self.assertEqual(slots.free_slots({"w1": BUSY}, records, limit=1), 1)


if __name__ == "__main__":
    unittest.main(verbosity=1)
