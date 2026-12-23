"""Tests for dispatch ordering, waiting records, the waiter and status listing.

Run with: python3 -m pytest -q scripts/test_dispatch.py  (or python3 scripts/test_dispatch.py)
Subprocess calls are mocked and the state directory is a temp dir: no real session is launched.
"""

import contextlib
import datetime
import io
import json
import os
import re
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import dispatch  # noqa: E402
import slots  # noqa: E402
import stops  # noqa: E402
import status  # noqa: E402
from pathlib import Path  # noqa: E402


def plan_file(directory: str, groups: list[dict]) -> str:
    path = os.path.join(directory, "plan.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"cwd": directory, "groups": groups}, fh)
    return path


def read_records(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


class DispatchBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state_dir = os.path.join(self.tmp, "state")
        self.state_file = os.path.join(self.state_dir, "prompt-splitter.jsonl")
        meminfo = os.path.join(self.tmp, "meminfo")
        with open(meminfo, "w", encoding="utf-8") as fh:
            fh.write("MemTotal: 16280576 kB\nMemAvailable: 16000000 kB\n")
        pressure = os.path.join(self.tmp, "pressure")
        with open(pressure, "w", encoding="utf-8") as fh:
            fh.write("some avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")
        patches = [
            mock.patch.object(dispatch, "STATE_DIR", self.state_dir),
            mock.patch.object(dispatch, "STATE_FILE", self.state_file),
            mock.patch.object(dispatch, "find_parent_transcript", return_value=""),
            mock.patch.object(dispatch, "open_konsole"),
            mock.patch.object(dispatch, "load_live_agents", return_value={}),
            mock.patch.object(dispatch, "max_sessions", return_value=5),
            mock.patch.object(slots, "STATE_DIR", self.state_dir),
            mock.patch.object(slots, "STATE_FILE", self.state_file),
            mock.patch.object(slots, "LAUNCHES_FILE", os.path.join(self.state_dir, "launches.json")),
            mock.patch.object(slots, "LOCK_FILE", os.path.join(self.state_dir, "launch.lock")),
            mock.patch.object(stops, "STATE_DIR", self.state_dir),
            mock.patch.object(stops, "PROJECTS_DIR", os.path.join(self.tmp, "projects")),
            mock.patch.object(stops, "JOBS_DIR", os.path.join(self.tmp, "jobs")),
            mock.patch.object(slots, "CONFIG_PATH", os.path.join(self.tmp, "missing.json")),
            mock.patch.object(slots, "MEMINFO_PATH", meminfo),
            mock.patch.object(slots, "PRESSURE_PATH", pressure),
        ]
        self.start = mock.patch.object(dispatch, "start_group", side_effect=self._fake_start).start()
        self.spawn = mock.patch.object(dispatch, "spawn_waiter", return_value="log").start()
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(mock.patch.stopall)
        self.counter = 0

    def _fake_start(self, group, cwd, mode, parent=None):
        self.counter += 1
        return f"sid-{self.counter}", "split-" + group["name"]

    def run_main(self, groups, extra=None):
        path = plan_file(self.tmp, groups)
        argv = ["dispatch.py", path] + (extra or [])
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()):
            return dispatch.main()


class DispatchTest(DispatchBase):
    def test_order_is_topological_and_stable(self):
        groups = [
            {"name": "a", "prompt": "pa", "after": ["c"]},
            {"name": "b", "prompt": "pb"},
            {"name": "c", "prompt": "pc"},
        ]
        names = [g["name"] for g in dispatch.order_groups(groups)]
        self.assertEqual(names, ["b", "c", "a"])

    def test_sync_chain_waits_each_group_on_previous(self):
        groups = [
            {"name": "one", "prompt": "1"},
            {"name": "two", "prompt": "2", "after": ["one"]},
            {"name": "three", "prompt": "3", "after": ["two"]},
        ]
        self.assertEqual(self.run_main(groups), 0)
        records = read_records(self.state_file)
        self.assertEqual([r["index"] for r in records], [1, 2, 3])
        self.assertEqual(records[0]["after"], [])
        self.assertEqual(records[1]["after"], [1])
        self.assertEqual(records[2]["after"], [2])
        self.assertEqual([r["label"] for r in records], ["1.1", "1.2", "1.3"])
        self.assertEqual({r["mode"] for r in records}, {"sync"})
        self.assertEqual({r["chain_len"] for r in records}, {3})
        self.assertEqual(self.start.call_count, 1)  # only the first group launches now
        self.spawn.assert_called_once()

    def test_waiting_record_shape(self):
        groups = [
            {"name": "first", "title": "First", "prompt": "do first"},
            {"name": "second", "title": "Second", "prompt": "do second", "after": ["first"]},
        ]
        self.run_main(groups)
        waiting = read_records(self.state_file)[1]
        self.assertEqual(waiting["id"], "wait-" + waiting["group"] + "-2")
        self.assertEqual(waiting["state"], "waiting")
        for key in ("name", "title", "cwd", "prompt_head", "started", "parent", "group", "index",
                    "total", "parent_transcript", "parent_cwd", "after",
                    "chain", "step", "chain_len", "label", "mode"):
            self.assertIn(key, waiting)
        self.assertEqual(waiting["name"], "split-second")
        self.assertEqual(waiting["title"], "Second")
        self.assertEqual(waiting["total"], 2)

    def test_independent_groups_and_chain_are_contiguous(self):
        groups = [
            {"name": "solo1", "prompt": "s1"},
            {"name": "c1", "prompt": "c1"},
            {"name": "solo2", "prompt": "s2"},
            {"name": "c2", "prompt": "c2", "after": ["c1"]},
            {"name": "c3", "prompt": "c3", "after": ["c2"]},
        ]
        self.assertEqual(self.run_main(groups), 0)
        records = read_records(self.state_file)
        self.assertEqual([r["index"] for r in records], [1, 2, 3, 4, 5])
        self.assertEqual([r["name"] for r in records],
                         ["split-solo1", "split-c1", "split-c2", "split-c3", "split-solo2"])
        self.assertEqual([r["label"] for r in records], ["1", "2.1", "2.2", "2.3", "3"])
        self.assertEqual([r["mode"] for r in records], ["async", "sync", "sync", "sync", "async"])
        self.assertEqual([r["chain_len"] for r in records], [1, 3, 3, 3, 1])
        self.assertEqual([r["chain"] for r in records], [1, 2, 2, 2, 3])
        self.assertEqual([r["step"] for r in records], [1, 1, 2, 3, 1])
        self.assertEqual(records[2]["after"], [2])
        self.assertEqual(records[3]["after"], [3])
        self.assertEqual(self.start.call_count, 3)  # solo1, c1 and solo2 launch now

    def test_diamond_linearizes_chain(self):
        groups = [
            {"name": "a", "prompt": "a"},
            {"name": "b", "prompt": "b", "after": ["a"]},
            {"name": "c", "prompt": "c", "after": ["a"]},
            {"name": "d", "prompt": "d", "after": ["b", "c"]},
        ]
        items = dispatch.plan_items(groups)
        self.assertEqual([i["after"] for i in items], [[], [1], [1, 2], [2, 3]])
        self.assertEqual([i["label"] for i in items], ["1.1", "1.2", "1.3", "1.4"])

    def test_table_shows_marks_and_legend(self):
        groups = [
            {"name": "solo", "prompt": "s"},
            {"name": "first", "prompt": "f"},
            {"name": "second", "prompt": "g", "after": ["first"]},
        ]
        argv = ["dispatch.py", plan_file(self.tmp, groups)]
        out = io.StringIO()
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(out):
            self.assertEqual(dispatch.main(), 0)
        text = out.getvalue()
        rows = [line for line in text.splitlines() if line.startswith(dispatch.PENDING_MARK)]
        self.assertEqual(len(rows), 3)
        self.assertTrue(rows[0].startswith("○ 1 "))
        self.assertTrue(rows[1].startswith("○ 2.1 "))
        self.assertTrue(rows[2].startswith("○ 2.2 "))
        self.assertIn("aguardando", rows[2])
        self.assertIn(dispatch.LEGEND, text)
        self.assertNotIn("⇉", text)
        self.assertNotIn("→", text)

    def test_waiter_record_carries_chain_fields(self):
        groups = [
            {"name": "first", "prompt": "f"},
            {"name": "second", "prompt": "s", "after": ["first"]},
        ]
        items = dispatch.plan_items(groups)
        common = {"cwd": self.tmp, "parent": None, "group": "g1", "total": 2,
                  "parent_transcript": "", "parent_cwd": self.tmp}
        state = {"common": common, "permission_mode": None, "view": "none", "launched": {}}
        dispatch.launch_waiting(state, items[1])
        rec = read_records(self.state_file)[-1]
        self.assertEqual(rec["label"], "1.2")
        self.assertEqual((rec["chain"], rec["step"], rec["chain_len"]), (1, 2, 2))
        self.assertEqual(rec["mode"], "sync")
        self.assertEqual(rec["after"], [1])

    def test_unknown_name_exits_2_without_records(self):
        groups = [{"name": "a", "prompt": "x", "after": ["ghost"]}]
        with self.assertRaises(SystemExit) as ctx:
            self.run_main(groups)
        self.assertEqual(ctx.exception.code, 2)
        self.assertEqual(read_records(self.state_file), [])
        self.start.assert_not_called()

    def test_cycle_exits_2_without_records(self):
        groups = [
            {"name": "a", "prompt": "x", "after": ["b"]},
            {"name": "b", "prompt": "y", "after": ["a"]},
        ]
        with self.assertRaises(SystemExit) as ctx:
            self.run_main(groups)
        self.assertEqual(ctx.exception.code, 2)
        self.assertEqual(read_records(self.state_file), [])
        self.start.assert_not_called()

    def test_item_ended_rule(self):
        now = 1000.0
        self.assertFalse(dispatch.item_ended({"status": "busy"}, now - 500, now))
        self.assertFalse(dispatch.item_ended({"state": "working"}, now - 500, now))
        self.assertTrue(dispatch.item_ended({"status": "idle"}, now - 500, now))
        self.assertFalse(dispatch.item_ended(None, now - 60, now))
        self.assertTrue(dispatch.item_ended(None, now - 91, now))

    def test_waiter_launches_when_dependency_ends(self):
        state = {
            "common": {"cwd": self.tmp, "parent": None, "group": "g1", "total": 2,
                       "parent_transcript": "", "parent_cwd": self.tmp},
            "permission_mode": None,
            "view": "none",
            "deadline": time.time() + 3600,
            "launched": {"1": {"id": "dep-1", "started": time.time() - 500}},
            "pending": [{"index": 2, "after": [1], "group": {"name": "second", "prompt": "p2"},
                         "chain": 1, "step": 2, "chain_len": 2, "label": "1.2", "mode": "sync"}],
        }
        state_path = os.path.join(self.tmp, "wait.json")
        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        agents = {"dep-1": {"id": "dep-1", "status": "idle"}}
        with mock.patch.object(dispatch, "load_live_agents", return_value=agents), \
                mock.patch.object(dispatch.time, "sleep"), \
                mock.patch.object(dispatch, "MIN_RUN_S", 0), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(dispatch.wait_main(state_path), 0)
        self.assertEqual(self.start.call_count, 1)
        launched = read_records(self.state_file)
        self.assertEqual(len(launched), 1)
        self.assertEqual(launched[0]["id"], "sid-1")
        self.assertEqual(launched[0]["index"], 2)
        self.assertEqual(launched[0]["after"], [1])
        self.assertNotIn("state", launched[0])


    def test_waiter_resolves_dependency_on_existing_item(self):
        dispatch.record({"id": "old-1", "name": "split-old", "parent": "P", "group": "g1", "index": 1,
                         "started": "2026-01-01T00:00:00+00:00"})
        state = {
            "common": {"cwd": self.tmp, "parent": "P", "group": "g1", "total": 2, "batch": 2,
                       "parent_transcript": "", "parent_cwd": self.tmp},
            "permission_mode": None,
            "view": "none",
            "deadline": time.time() + 3600,
            "launched": {},
            "existing": [1],
            "pending": [{"index": 2, "after": [1], "group": {"name": "new", "prompt": "p2"},
                         "chain": 2, "step": 1, "chain_len": 1, "label": "2", "mode": "async"}],
        }
        state_path = os.path.join(self.tmp, "wait.json")
        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        agents = {"old-1": {"id": "old-1", "status": "idle"}}
        with mock.patch.object(dispatch, "load_live_agents", return_value=agents), \
                mock.patch.object(dispatch.time, "sleep"), \
                mock.patch.object(dispatch, "MIN_RUN_S", 0), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(dispatch.wait_main(state_path), 0)
        launched = read_records(self.state_file)[-1]
        self.assertEqual((launched["id"], launched["group"], launched["batch"]), ("sid-1", "g1", 2))


class AppendTest(DispatchBase):
    """A session that already belongs to a split run appends to that group instead of a new one."""

    PARENT = "aaaaaaaa-1111-2222-3333-444444444444"

    def _fake_start(self, group, cwd, mode, parent=None):
        self.counter += 1
        return f"c{self.counter:07d}", "split-" + group["name"]  # real ids are 8 chars

    def first_run(self):
        groups = [
            {"name": "a", "title": "A", "prompt": "pa"},
            {"name": "b", "title": "B", "prompt": "pb"},
            {"name": "c", "title": "C", "prompt": "pc", "after": ["b"]},
        ]
        self.assertEqual(self.run_main(groups, ["--parent", self.PARENT]), 0)
        return read_records(self.state_file)

    def test_parent_session_appends_to_its_group(self):
        first = self.first_run()
        group = first[0]["group"]
        self.assertEqual({r["batch"] for r in first}, {1})
        self.assertEqual(self.run_main([{"name": "d", "title": "D", "prompt": "pd"}], ["--parent", self.PARENT]), 0)
        new = read_records(self.state_file)[len(first):]
        self.assertEqual(len(new), 1)
        self.assertEqual(new[0]["group"], group)
        self.assertEqual(new[0]["parent"], self.PARENT)
        self.assertEqual((new[0]["index"], new[0]["label"], new[0]["chain"]), (4, "3", 3))
        self.assertEqual((new[0]["batch"], new[0]["total"]), (2, 4))

    def test_child_session_appends_to_the_group_of_its_parent(self):
        first = self.first_run()
        child = first[0]["id"] + "-rest-of-the-session-uuid"  # record ids are the short session id
        self.run_main([{"name": "d", "prompt": "pd"}, {"name": "e", "prompt": "pe"}], ["--parent", child])
        new = read_records(self.state_file)[len(first):]
        self.assertEqual({r["group"] for r in new}, {first[0]["group"]})
        self.assertEqual({r["parent"] for r in new}, {self.PARENT})
        self.assertEqual([r["index"] for r in new], [4, 5])
        self.assertEqual([r["label"] for r in new], ["3", "4"])
        self.assertEqual(self.start.call_args.kwargs["parent"], self.PARENT)

    def test_after_can_name_existing_items_and_waiter_key_is_per_batch(self):
        first = self.first_run()
        group = first[0]["group"]
        self.run_main([{"name": "d", "prompt": "pd", "after": ["c"]}], ["--parent", self.PARENT])
        waiting = read_records(self.state_file)[-1]
        self.assertEqual((waiting["state"], waiting["index"], waiting["after"]), ("waiting", 4, [3]))
        state, run_key = self.spawn.call_args.args
        self.assertEqual(run_key, f"{group}.2")
        self.assertEqual(state["existing"], [3])

    def test_new_group_flag_and_unrelated_session_start_fresh(self):
        first = self.first_run()
        self.run_main([{"name": "d", "prompt": "pd"}], ["--parent", self.PARENT, "--new-group"])
        self.run_main([{"name": "e", "prompt": "pe"}], ["--parent", "bbbbbbbb-other"])
        new = read_records(self.state_file)[len(first):]
        self.assertEqual(len({first[0]["group"], new[0]["group"], new[1]["group"]}), 3)
        self.assertEqual([(r["index"], r["batch"]) for r in new], [(1, 1), (1, 1)])

    def test_explicit_append_and_unknown_group(self):
        first = self.first_run()
        self.run_main([{"name": "d", "prompt": "pd"}], ["--parent", "bbbbbbbb-other", "--append", first[0]["group"]])
        self.assertEqual(read_records(self.state_file)[-1]["group"], first[0]["group"])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            self.run_main([{"name": "e", "prompt": "pe"}], ["--append", "nope1234"])
        self.assertEqual(ctx.exception.code, 2)


class StatusTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state_file = os.path.join(self.tmp, "prompt-splitter.jsonl")
        mock.patch.object(status, "STATE_FILE", self.state_file).start()
        mock.patch.object(status, "load_agents", return_value={}).start()
        mock.patch.object(status, "parent_title", return_value="Sessao teste").start()
        self.addCleanup(mock.patch.stopall)

    def write(self, records):
        with open(self.state_file, "w", encoding="utf-8") as fh:
            for rec in records:
                fh.write(json.dumps(rec) + "\n")

    def test_dedupe_order_and_no_item_counter(self):
        base = {"group": "g", "parent": None, "cwd": self.tmp, "parent_cwd": self.tmp, "total": 2}
        self.write([
            {**base, "id": "wait-g-2", "state": "waiting", "index": 2, "name": "split-two",
             "title": "Two", "after": [1]},
            {**base, "id": "sid-1", "index": 1, "name": "split-one", "title": "One", "after": []},
            {**base, "id": "sid-2", "index": 2, "name": "split-two", "title": "Two", "after": [1]},
        ])
        records = status.load_records(os.path.realpath(self.tmp))
        self.assertEqual(len(records), 2)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            for group_id, recs in status.group_records(records):
                status.print_group(group_id, recs, {})
        text = out.getvalue()
        self.assertLess(text.index("One"), text.index("Two"))
        self.assertIn("sid-2", text)
        self.assertNotIn("wait-g-2", text)
        self.assertIsNone(re.search(r"\d+ de \d+", text))
        self.assertNotIn("Item ", text)

    def test_waiting_shows_dependency_titles(self):
        base = {"group": "g", "parent": None, "cwd": self.tmp, "parent_cwd": self.tmp, "total": 2}
        self.write([
            {**base, "id": "sid-1", "index": 1, "name": "split-one", "title": "One", "after": []},
            {**base, "id": "wait-g-2", "state": "waiting", "index": 2, "name": "split-two",
             "title": "Two", "after": [1]},
        ])
        records = status.load_records(None)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            for group_id, recs in status.group_records(records):
                status.print_group(group_id, recs, {})
        self.assertIn("aguardando One", out.getvalue())

    def test_cwd_filter_and_var_home_alias(self):
        base = {"group": "g", "parent": None, "total": 1, "index": 1, "after": []}
        inside = os.path.join(self.tmp, "proj")
        os.makedirs(inside)
        self.write([
            {**base, "id": "in", "name": "split-a", "cwd": inside, "parent_cwd": inside},
            {**base, "group": "h", "id": "out", "name": "split-b", "cwd": "/elsewhere/x", "parent_cwd": "/elsewhere"},
        ])
        found = [r["id"] for r in status.load_records(status.normalize_path(self.tmp))]
        self.assertEqual(found, ["in"])
        self.assertEqual(len(status.load_records(None)), 2)
        self.assertEqual(status.normalize_path("/var/home/Orgo/x"), "/home/Orgo/x")
        self.assertEqual(status.normalize_path("/home/Orgo/x"), "/home/Orgo/x")


class StatusStateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cwd = os.path.join(self.tmp, "proj")
        os.makedirs(self.cwd)
        self.rec = {"id": "child-1", "cwd": self.cwd, "name": "split-x", "index": 1, "label": "2.1"}
        self.transcript = os.path.join(self.tmp, "child-1.jsonl")
        patcher = mock.patch.object(status, "child_transcript", return_value=self.transcript)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_transcript(self, lines):
        with open(self.transcript, "w", encoding="utf-8") as fh:
            for line in lines:
                fh.write(json.dumps(line) + "\n")

    def test_missing_agent_is_encerrada_and_complete(self):
        self.assertEqual(status.item_state(self.rec, {}), ("encerrada", True))

    def test_busy_agent_is_rodando_and_pending(self):
        agents = {"child-1": {"id": "child-1", "status": "busy", "state": "working"}}
        self.assertEqual(status.item_state(self.rec, agents), ("rodando", False))

    def test_failed_agent_is_falhou_and_pending(self):
        agents = {"child-1": {"id": "child-1", "status": "idle", "state": "failed"}}
        self.assertEqual(status.item_state(self.rec, agents), ("falhou", False))

    def test_done_agent_is_complete(self):
        agents = {"child-1": {"id": "child-1", "status": "idle", "state": "done"}}
        self.assertEqual(status.item_state(self.rec, agents), ("concluida", True))

    def test_blocked_agent_without_question_waits_for_user_and_is_complete(self):
        self.write_transcript([{"type": "assistant", "message": {"content": [{"type": "text", "text": "ok"}]}}])
        agents = {"child-1": {"id": "child-1", "status": "idle", "state": "blocked"}}
        self.assertEqual(status.item_state(self.rec, agents), ("concluida, aguarda voce", True))

    def test_ask_user_question_is_aguarda_sua_resposta(self):
        self.write_transcript([
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "t1", "name": "AskUserQuestion", "input": {}}]}},
        ])
        agents = {"child-1": {"id": "child-1", "status": "idle", "state": "blocked"}}
        self.assertEqual(status.item_state(self.rec, agents), ("aguarda sua resposta", False))

    def test_unanswered_tool_use_is_aguarda_sua_resposta(self):
        self.write_transcript([
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "t2", "name": "Bash", "input": {}}]}},
        ])
        agents = {"child-1": {"id": "child-1", "status": "idle", "state": "blocked"}}
        self.assertEqual(status.item_state(self.rec, agents), ("aguarda sua resposta", False))

    def test_answered_tool_use_is_not_a_question(self):
        self.write_transcript([
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "t3", "name": "Bash", "input": {}}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t3", "content": "ok"}]}},
        ])
        self.assertFalse(status.awaits_answer(self.transcript))

    def test_missing_transcript_is_not_a_question(self):
        self.assertFalse(status.awaits_answer(os.path.join(self.tmp, "nope.jsonl")))

    def test_print_group_shows_marks_and_legacy_fallback(self):
        recs = [
            {"id": "child-1", "cwd": self.cwd, "name": "split-a", "index": 1, "label": "1",
             "group": "g1", "parent": None, "title": "A"},
            {"id": "child-2", "cwd": self.cwd, "name": "split-b", "index": 2, "label": "2.1",
             "group": "g1", "parent": None, "title": "B"},
            {"id": "child-3", "cwd": self.cwd, "name": "split-c", "index": 3,
             "group": "g1", "parent": None, "title": "C"},
        ]
        agents = {
            "child-1": {"id": "child-1", "status": "idle", "state": "done"},
            "child-2": {"id": "child-2", "status": "busy", "state": "working"},
        }
        out = io.StringIO()
        with mock.patch.object(status, "parent_title", return_value="T"), \
                contextlib.redirect_stdout(out):
            status.print_group("g1", recs, agents)
        lines = out.getvalue().splitlines()
        self.assertIn(f"{status.DONE_MARK} 1  A  concluida  child-1", lines[2])
        self.assertIn(f"{status.PENDING_MARK} 2.1  B  rodando  child-2", lines[3])
        self.assertIn(f"{status.DONE_MARK} 3  C  encerrada  child-3", lines[4])
        self.assertEqual(status.LEGEND, "✓ completo   ○ em andamento ou aguardando")


class SlotLimitTest(DispatchBase):
    def test_limit_launches_four_and_queues_sixteen(self):
        groups = [{"name": f"g{i}", "prompt": f"p{i}"} for i in range(20)]
        self.assertEqual(self.run_main(groups, ["--max", "4"]), 0)
        self.assertEqual(self.start.call_count, 4)
        queued = [r for r in read_records(self.state_file) if r.get("state") == "waiting"]
        self.assertEqual(len(queued), 16)
        self.assertTrue(all(not r.get("after") for r in queued))
        self.assertEqual(self.spawn.call_args[0][0]["max"], 4)
        self.assertEqual(len(self.spawn.call_args[0][0]["pending"]), 16)

    def test_waiter_drains_one_per_freed_slot_and_starts_each_once(self):
        groups = [{"name": f"g{i}", "prompt": f"p{i}"} for i in range(20)]
        self.run_main(groups, ["--max", "4"])
        state = self.spawn.call_args[0][0]
        state_path = os.path.join(self.state_dir, "prompt-splitter-wait-test.json")
        dispatch.write_state(state_path, state)
        allowance = {"slots": 0}

        def free(*_args, **_kwargs):
            if allowance["slots"] > 0:
                allowance["slots"] -= 1
                return 1
            return 0

        def tick(_seconds):
            allowance["slots"] = 1  # one slot frees between polls

        with mock.patch.object(dispatch, "free_slots", side_effect=free), \
                mock.patch.object(dispatch.time, "sleep", side_effect=tick), \
                mock.patch.object(dispatch, "MIN_RUN_S", 0), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(dispatch.wait_main(state_path), 0)
        self.assertEqual(self.start.call_count, 20)
        ids = [r["id"] for r in read_records(self.state_file) if r.get("state") != "waiting"]
        self.assertEqual(len(ids), 20)
        self.assertEqual(len(set(ids)), 20)


class ReviveTest(DispatchBase):
    def write_waiter_state(self, name, **fields):
        os.makedirs(self.state_dir, exist_ok=True)
        path = os.path.join(self.state_dir, f"prompt-splitter-wait-{name}.json")
        state = {"v": 2, "pid": None, "pending": [{"index": 1, "after": []}], "deadline": 0,
                 "common": {"group": "g"}, "launched": {}}
        state.update(fields)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        return path

    def revive(self, *flags):
        with mock.patch.object(dispatch, "start_waiter_process", return_value="log") as start, \
                mock.patch.object(sys, "argv", ["dispatch.py", "--revive", *flags]), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(dispatch.main(), 0)
        return start

    def read_state(self, path):
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)

    def test_old_state_file_keeps_only_the_items_still_waiting(self):
        rec = {"group": "g", "started": "2026-01-01T00:00:00+00:00"}
        dispatch.record({**rec, "id": "a", "index": 1})
        dispatch.record({**rec, "id": "wait-g-2", "index": 2, "state": "waiting"})
        dispatch.record({**rec, "id": "b", "index": 2})
        dispatch.record({**rec, "id": "wait-g-3", "index": 3, "state": "waiting"})
        pending = [{"index": 2, "after": [1]}, {"index": 3, "after": [2]}, {"index": 4, "after": []}]
        path = self.write_waiter_state("g", v=None, pending=pending)
        self.revive().assert_called_once_with(path, "g")
        state = self.read_state(path)
        self.assertEqual([i["index"] for i in state["pending"]], [3])
        self.assertEqual(state["launched"]["2"]["id"], "b")
        self.assertEqual(state["v"], 2)

    def test_finished_queue_is_not_revived(self):
        dispatch.record({"group": "g", "id": "a", "index": 1, "started": "2026-01-01T00:00:00+00:00"})
        self.write_waiter_state("g", v=None)
        self.write_waiter_state("g.2")
        self.revive().assert_not_called()

    def test_live_waiter_is_not_duplicated(self):
        self.write_waiter_state("g")
        with mock.patch.object(dispatch, "pid_alive", return_value=True):
            self.revive().assert_not_called()
            self.write_waiter_state("g", v=None)
            dispatch.record({"group": "g", "id": "w", "index": 1, "state": "waiting"})
            self.revive().assert_not_called()

    def test_auto_skips_abandoned_queues_and_manual_does_not(self):
        path = self.write_waiter_state("g")
        old = time.time() - dispatch.AUTO_REVIVE_MAX_AGE_S - 60
        os.utime(path, (old, old))
        self.revive("--auto").assert_not_called()
        self.revive().assert_called_once_with(path, "g")

    def test_item_started_by_someone_else_is_not_started_again(self):
        dispatch.record({"group": "g", "id": "a", "index": 1, "started": "2026-01-01T00:00:00+00:00"})
        path = self.write_waiter_state("g", deadline=time.time() + 60)
        with mock.patch.object(dispatch, "load_live_agents", return_value={}), \
                mock.patch.object(dispatch.time, "sleep"), \
                mock.patch.object(dispatch, "MIN_RUN_S", 0), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(dispatch.wait_main(path), 0)
        self.assertEqual(self.start.call_count, 0)

    def test_revive_resets_an_expired_deadline(self):
        path = self.write_waiter_state("old-deadline")
        with mock.patch.object(dispatch, "start_waiter_process", return_value="log"), \
                contextlib.redirect_stdout(io.StringIO()):
            dispatch.revive_main()
        with open(path, encoding="utf-8") as fh:
            deadline = json.load(fh)["deadline"]
        self.assertGreater(deadline, time.time() + dispatch.RUN_WINDOW_S - 60)

    def test_pid_must_run_the_same_waiter_on_proc(self):
        proc = os.path.join(self.tmp, "proc")
        state_path = os.path.join(self.state_dir, "prompt-splitter-wait-x.json")
        cases = {
            111: b"python3\0/x/dispatch.py\0--wait\0" + os.path.abspath(state_path).encode() + b"\0",
            222: b"bash\0-c\0sleep 1000\0",
            333: b"python3\0/x/dispatch.py\0--wait\0/other/state.json\0",
        }
        for pid, cmd in cases.items():
            os.makedirs(os.path.join(proc, str(pid)))
            with open(os.path.join(proc, str(pid), "cmdline"), "wb") as fh:
                fh.write(cmd)
        with mock.patch.object(dispatch, "PROC_DIR", proc):
            self.assertTrue(dispatch.pid_alive(111, state_path))
            self.assertFalse(dispatch.pid_alive(222, state_path))  # reused pid, other program
            self.assertFalse(dispatch.pid_alive(333, state_path))  # waiter of another queue
            self.assertFalse(dispatch.pid_alive(444, state_path))  # no such process
            self.assertFalse(dispatch.pid_alive(None, state_path))

    def test_pid_falls_back_to_signal_without_proc(self):
        with mock.patch.object(dispatch, "PROC_DIR", os.path.join(self.tmp, "no-proc")):
            self.assertTrue(dispatch.pid_alive(os.getpid(), "any"))

    def test_quick_double_revive_starts_one_waiter(self):
        path = self.write_waiter_state("twice")
        fake = mock.Mock(pid=4242)
        alive = lambda pid, _path: pid == 4242  # noqa: E731
        with mock.patch.object(dispatch.subprocess, "Popen", return_value=fake) as popen, \
                mock.patch.object(dispatch, "pid_alive", side_effect=alive), \
                mock.patch.object(sys, "argv", ["dispatch.py", "--revive"]), \
                contextlib.redirect_stdout(io.StringIO()):
            dispatch.main()
            dispatch.main()
        self.assertEqual(popen.call_count, 1)
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["pid"], 4242)


class DepEndedTest(unittest.TestCase):
    """A dependency releases its dependents only when classify says finished (rule 1)."""

    NOW = 10_000.0

    def setUp(self):
        self.state = {"launched": {"1": {"id": "c1", "started": self.NOW - 500}}}
        self.latest = {1: {"id": "c1", "cwd": "/x"}}
        self.agents = {"c1": {"id": "c1", "status": "idle"}}

    def kind(self, kind):
        return mock.patch.object(dispatch, "classify", return_value=mock.Mock(kind=kind))

    def test_finished_releases(self):
        with self.kind("finished"):
            self.assertTrue(dispatch.dep_ended(self.state, 1, self.agents, self.NOW, self.latest))

    def test_unfinished_kinds_do_not_release(self):
        for kind in ("limit", "error", "cut", "thrashing", "asking", "running", "user_stopped", "displaced"):
            with self.subTest(kind=kind), self.kind(kind):
                self.assertFalse(dispatch.dep_ended(self.state, 1, self.agents, self.NOW, self.latest))

    def test_unknown_keeps_old_rule(self):
        with self.kind("unknown"):
            self.assertTrue(dispatch.dep_ended(self.state, 1, self.agents, self.NOW, self.latest))
            busy = {"c1": {"id": "c1", "status": "busy"}}
            self.assertFalse(dispatch.dep_ended(self.state, 1, busy, self.NOW, self.latest))

    def test_grace_period_for_just_launched_child(self):
        self.state["launched"]["1"]["started"] = self.NOW - 10
        with self.kind("finished"):
            self.assertFalse(dispatch.dep_ended(self.state, 1, self.agents, self.NOW, self.latest))

    def test_classify_error_does_not_release(self):
        with mock.patch.object(dispatch, "classify", side_effect=RuntimeError("boom")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(dispatch.dep_ended(self.state, 1, self.agents, self.NOW, self.latest))

    def test_missing_record_uses_unknown_path(self):
        with self.kind("finished") as patched:
            dispatch.dep_ended(self.state, 1, self.agents, self.NOW, {})
            rec = patched.call_args[0][0]
            self.assertEqual(rec, {"id": "c1"})


class ResumeBase(unittest.TestCase):
    """Resume tests: temp state, mocked `claude` calls, mocked clock (explicit `now`) and sleep."""

    NOW = 1_800_000_000.0  # a real epoch: iso_epoch of the fixture records must be far in the past

    def patch(self, obj, name, *args, **kwargs):
        patcher = mock.patch.object(obj, name, *args, **kwargs)
        mocked = patcher.start()
        self.addCleanup(patcher.stop)
        return mocked

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.state_dir = os.path.join(self.tmp, "state")
        self.patch(stops, "STATE_DIR", self.state_dir)
        self.patch(stops, "PROJECTS_DIR", os.path.join(self.tmp, "projects"))
        self.patch(stops, "JOBS_DIR", os.path.join(self.tmp, "jobs"))
        self.patch(stops, "_stops_path", return_value=os.path.join(self.tmp, "stops.json"))
        self.patch(slots, "LOCK_FILE", os.path.join(self.tmp, "launch.lock"))
        self.patch(slots, "LAUNCHES_FILE", os.path.join(self.tmp, "launches.json"))
        self.patch(dispatch, "free_slots", return_value=1)
        self.patch(dispatch, "load_records", return_value=[])
        self.live = self.patch(dispatch, "load_live_agents", return_value={})
        self.classify = self.patch(dispatch, "classify")
        self.patch(dispatch, "own_transcript", side_effect=lambda rec: Path(self.tmp) / f"sess-{rec['id']}.jsonl")
        self.run = self.patch(
            dispatch.subprocess, "run",
            side_effect=lambda *a, **k: mock.Mock(stdout="backgrounded · c1 · sess-c1", stderr=""),
        )
        self.sleep = self.patch(dispatch.time, "sleep")
        self.state = {"common": {"group": "G"}, "permission_mode": None, "max": None, "pending": [], "launched": {}}
        self.rec = {"id": "c1", "cwd": "/work", "parent": "p1", "group": "G", "index": 1}

    def classify_as(self, kind, at=None, resume_at=None):
        self.classify.return_value = stops.Stop(kind, self.NOW if at is None else at, resume_at)

    def store(self, kind, at, resume_at=None, child="c1"):
        return stops.record_stop(child, stops.Stop(kind, at, resume_at), at)

    def resume_calls(self):
        return [c for c in self.run.call_args_list if c.args and c.args[0][:2] == ["claude", "--bg"]]


class ResumeTest(ResumeBase):
    def test_limit_known_reset_waits_one_minute(self):
        reset = self.NOW + 1000
        self.store("limit", self.NOW, reset)
        self.classify_as("limit", self.NOW, reset)
        dispatch.resume_child(self.state, self.rec, reset + 59)
        self.assertEqual(self.resume_calls(), [])
        dispatch.resume_child(self.state, self.rec, reset + 60)
        self.assertEqual(len(self.resume_calls()), 1)

    def test_unknown_reset_waits_fifteen_minutes(self):
        self.store("limit", self.NOW, None)
        self.classify_as("limit", self.NOW)
        dispatch.resume_child(self.state, self.rec, self.NOW + 899)
        self.assertEqual(self.resume_calls(), [])
        dispatch.resume_child(self.state, self.rec, self.NOW + 900)
        self.assertEqual(len(self.resume_calls()), 1)

    def test_exact_argv_cwd_env_and_permission_mode(self):
        self.store("limit", self.NOW, self.NOW)
        self.classify_as("limit", self.NOW, self.NOW)
        self.state["permission_mode"] = "auto"
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "parent-sess"}):
            dispatch.resume_child(self.state, self.rec, self.NOW + 120)
        call = self.resume_calls()[0]
        self.assertEqual(
            call.args[0],
            ["claude", "--bg", "--resume", "sess-c1", "--permission-mode", "auto", dispatch.resume_prompt("limit")],
        )
        self.assertEqual(call.kwargs["cwd"], "/work")
        self.assertEqual(call.kwargs["env"]["CLAUDE_SPLIT_CHILD"], "1")
        self.assertEqual(call.kwargs["env"]["CLAUDE_SPLIT_PARENT"], "p1")
        self.assertNotIn("CLAUDE_CODE_SESSION_ID", call.kwargs["env"])
        self.assertEqual(call.kwargs["timeout"], 300)

    def test_busy_at_recheck_runs_nothing(self):
        self.store("limit", self.NOW, self.NOW)
        self.classify_as("limit", self.NOW, self.NOW)
        self.live.return_value = {"c1": {"id": "c1", "status": "busy"}}
        dispatch.resume_child(self.state, self.rec, self.NOW + 120)
        self.assertEqual(self.run.call_args_list, [])

    def test_full_slots_runs_nothing_and_counts_no_attempt(self):
        self.store("limit", self.NOW, self.NOW)
        self.classify_as("limit", self.NOW, self.NOW)
        with mock.patch.object(dispatch, "free_slots", return_value=0):
            dispatch.resume_child(self.state, self.rec, self.NOW + 120)
        self.assertEqual(self.run.call_args_list, [])
        self.assertEqual(stops.load_stops()["c1"]["attempts"], 0)

    def test_idle_live_job_is_stopped_before_resume(self):
        self.store("limit", self.NOW, self.NOW)
        self.classify_as("limit", self.NOW, self.NOW)
        self.live.side_effect = [{"c1": {"id": "c1", "pid": 5}}, {"c1": {"id": "c1", "pid": 5}}, {}]
        dispatch.resume_child(self.state, self.rec, self.NOW + 120)
        self.assertEqual(self.run.call_args_list[0].args[0], ["claude", "stop", "c1"])
        self.assertEqual(self.run.call_args_list[1].args[0][:2], ["claude", "--bg"])

    def test_pid_that_stays_means_no_resume(self):
        self.store("limit", self.NOW, self.NOW)
        self.classify_as("limit", self.NOW, self.NOW)
        self.live.return_value = {"c1": {"id": "c1", "pid": 5}}
        dispatch.resume_child(self.state, self.rec, self.NOW + 120)
        self.assertEqual([c.args[0] for c in self.run.call_args_list], [["claude", "stop", "c1"]])
        self.assertEqual(self.sleep.call_count, dispatch.STOP_WAIT_S)

    def test_settled_kinds_and_marked_or_hosting_jobs_are_never_touched(self):
        cases = [
            ("displaced", {}), ("asking", {}), ("user_stopped", {}), ("finished", {}),
            ("running", {}), ("unknown", {}), ("limit", {"sessionId": "other-session"}),
        ]
        for kind, agent_extra in cases:
            with self.subTest(kind=kind, agent=agent_extra):
                self.run.reset_mock()
                self.store(kind, self.NOW, self.NOW)
                self.classify_as(kind, self.NOW, self.NOW)
                self.live.return_value = {"c1": {"id": "c1", **agent_extra}}
                dispatch.resume_child(self.state, self.rec, self.NOW + 120)
                self.assertEqual(self.run.call_args_list, [])
        self.run.reset_mock()
        self.store("limit", self.NOW, self.NOW)
        self.classify_as("finished", self.NOW)  # a marked job classifies as finished
        self.live.return_value = {"c1": {"id": "c1", "marked": True}}
        dispatch.resume_child(self.state, self.rec, self.NOW + 120)
        self.assertEqual(self.run.call_args_list, [])

    def test_two_supervisors_resume_once(self):
        self.store("limit", self.NOW, self.NOW)
        self.classify_as("limit", self.NOW, self.NOW)
        dispatch.resume_child(self.state, self.rec, self.NOW + 120)
        dispatch.resume_child(self.state, self.rec, self.NOW + 120)
        self.assertEqual(len(self.resume_calls()), 1)

    def test_error_gives_up_after_four_attempts(self):
        t = self.NOW
        for _ in range(4):
            self.store("error", t)
            self.classify_as("error", t)
            dispatch.resume_child(self.state, self.rec, t + 4000)
            t += 5000
        self.assertEqual(len(self.resume_calls()), 4)
        self.assertTrue(self.store("error", t)["gave_up"])
        self.classify_as("error", t)
        self.assertTrue(dispatch.child_settled(self.rec, self.classify.return_value, stops.load_stops()["c1"]))

    def test_bad_child_does_not_affect_another(self):
        def classify(rec, agent, now, entry=None):
            if rec["id"] == "c1":
                raise RuntimeError("boom")
            return stops.Stop("limit", self.NOW, self.NOW)

        self.classify.side_effect = classify
        self.store("limit", self.NOW, self.NOW, child="c2")
        recs = [
            {"id": "c1", "group": "G", "index": 1, "cwd": "/work", "parent": "p1",
             "started": "2000-01-01T00:00:00+00:00"},
            {"id": "c2", "group": "G", "index": 2, "cwd": "/work", "parent": "p1",
             "started": "2000-01-01T00:00:00+00:00"},
        ]
        dispatch.supervise(self.state, {}, recs, self.NOW + 120)
        self.assertEqual(len(self.resume_calls()), 1)
        self.assertEqual(self.resume_calls()[0].args[0][3], "sess-c2")

    def test_abandoned_run_does_not_tick_fast(self):
        self.store("error", self.NOW, None)
        self.classify_as("error", self.NOW)
        recs = [{"id": "c1", "group": "G", "index": 1, "cwd": "/work", "parent": "p1",
                 "started": "2000-01-01T00:00:00+00:00"}]
        with mock.patch.object(dispatch, "resume_child") as resume:
            settled, soon = dispatch.supervise(self.state, {}, recs, self.NOW + 2 * stops.STALE_S)
        resume.assert_not_called()
        self.assertFalse(soon)


class WaitMainTest(ResumeBase):
    def write_state(self, launched, deadline):
        path = os.path.join(self.tmp, "wait.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"common": {"group": "G", "cwd": "/work", "parent": "p1"}, "pending": [],
                       "launched": launched, "deadline": deadline, "view": "none"}, fh)
        return path

    def test_finished_run_exits_and_old_deadline_gets_seven_days(self):
        started = time.time() - 3600
        path = self.write_state({"1": {"id": "c1", "started": started}}, started + 12 * 3600)
        self.classify_as("finished")
        self.assertEqual(dispatch.wait_main(path), 0)
        with open(path, encoding="utf-8") as fh:
            deadline = json.load(fh)["deadline"]
        self.assertAlmostEqual(deadline, started + stops.RUN_WINDOW_S, delta=1)

    def test_idle_sleep_is_sixty_seconds(self):
        started = time.time() - 3600
        path = self.write_state({"1": {"id": "c1", "started": started}}, started + stops.RUN_WINDOW_S)
        self.classify_as("limit", self.NOW, self.NOW + 3600)  # waits far away: not settled, not soon
        started_iso = datetime.datetime.fromtimestamp(started, datetime.timezone.utc).isoformat()
        self.patch(dispatch, "load_records", return_value=[
            {"id": "c1", "group": "G", "index": 1, "cwd": "/work", "parent": "p1", "started": started_iso}])
        def finish(_seconds):
            self.classify_as("finished")
        self.sleep.side_effect = finish
        self.assertEqual(dispatch.wait_main(path), 0)
        self.sleep.assert_called_with(dispatch.IDLE_POLL_S)


class ChildPromptTest(ResumeBase):
    LEGACY = (
        "You were started by prompt-splitter as one of 3 prompts in a split, "
        "and do not commit or push."
    )

    def test_legacy_paragraph_removed_and_scope_added_once(self):
        text = f"Pedido X: fazer A.\n\n{self.LEGACY}\n\nFaca Y, sem mudar nada.\n\n\n"
        out = dispatch.child_prompt(text)
        self.assertNotIn("You were started", out)
        self.assertIn("Pedido X: fazer A.", out)
        self.assertIn("Faca Y, sem mudar nada.", out)
        self.assertEqual(out.count(dispatch.SCOPE_LINE), 1)
        self.assertTrue(out.endswith("\n\n" + dispatch.SCOPE_LINE))
        self.assertEqual(dispatch.child_prompt(out), out)

    def test_waiting_item_gets_the_short_prompt(self):
        group = {"prompt": f"Pedido Z.\n\n{self.LEGACY}\n", "name": "z"}
        with mock.patch.object(dispatch, "session_name", return_value="z"), \
                mock.patch.object(dispatch.subprocess, "run",
                                  return_value=mock.Mock(stdout="backgrounded · c9 · x", stderr="")) as run:
            sid, _ = dispatch.start_group(group, "/work", None, parent="p1")
        self.assertEqual(sid, "c9")
        self.assertEqual(run.call_args.args[0][-1], dispatch.child_prompt(group["prompt"]))
        self.assertIn(dispatch.SCOPE_LINE, run.call_args.args[0][-1])


class StateIsolationTest(DispatchBase):
    def test_suite_stops_path_is_not_under_real_home(self):
        real_claude = os.path.join(os.path.expanduser("~"), ".claude")
        for path in (stops._stops_path(), stops.PROJECTS_DIR, stops.JOBS_DIR, stops.STATE_DIR):
            self.assertFalse(os.path.abspath(path).startswith(real_claude), path)


class CopyAndRevivalTest(ResumeBase):
    def stop_calls(self):
        return [c for c in self.run.call_args_list if c.args and c.args[0][:2] == ["claude", "stop"]]

    def test_copy_returned_by_resume_is_stopped(self):
        self.store("error", self.NOW)
        self.classify_as("error", self.NOW)
        self.run.side_effect = lambda *a, **k: mock.Mock(stdout="backgrounded · copy9 · sess-copy", stderr="")
        dispatch.resume_child(self.state, self.rec, self.NOW + 4000)
        self.assertEqual([c.args[0][2] for c in self.stop_calls()], ["copy9"])

    def test_preexisting_id_returned_by_resume_is_never_stopped(self):
        self.live.return_value = {"other": {"id": "other"}}
        self.store("error", self.NOW)
        self.classify_as("error", self.NOW)
        self.run.side_effect = lambda *a, **k: mock.Mock(stdout="backgrounded · other · sess-other", stderr="")
        dispatch.resume_child(self.state, self.rec, self.NOW + 4000)
        self.assertEqual(self.stop_calls(), [])

    def test_reboot_with_running_children_needs_a_supervisor(self):
        started = datetime.datetime.fromtimestamp(self.NOW - 600, datetime.timezone.utc).isoformat()
        recs = [{"id": "c1", "group": "G", "index": 1, "started": started}]
        self.patch(dispatch.time, "time", return_value=self.NOW)
        self.classify_as("running", self.NOW)
        self.assertTrue(dispatch.has_resumable("G", recs))

    def test_old_finished_run_is_not_revived(self):
        started = datetime.datetime.fromtimestamp(self.NOW - 8 * 24 * 3600, datetime.timezone.utc).isoformat()
        recs = [{"id": "c1", "group": "G", "index": 1, "started": started}]
        self.patch(dispatch.time, "time", return_value=self.NOW)
        self.classify_as("running", self.NOW)
        self.assertFalse(dispatch.has_resumable("G", recs))
        self.classify.assert_not_called()

if __name__ == "__main__":
    unittest.main()
