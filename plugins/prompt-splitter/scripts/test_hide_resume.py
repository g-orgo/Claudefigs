"""Hidden split sessions: the tail scan, the target choice and the marker write."""

import json
import os
import sys
import shutil
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import hide_resume  # noqa: E402


def assistant(stop: str = "end_turn") -> str:
    return json.dumps({"type": "assistant", "message": {"stop_reason": stop, "content": []}})


def user_text() -> str:
    return json.dumps({"type": "user", "message": {"content": [{"type": "text", "text": "oi"}]}})


def user_tool_result() -> str:
    return json.dumps({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}
    ]}})


def user_meta() -> str:
    return json.dumps({"type": "user", "isMeta": True, "message": {"content": "meta"}})


def marker(target: str) -> str:
    return json.dumps({"type": "continued-in", "sessionId": "s", "continuedInSessionId": target}, separators=(",", ":"))


def tail(*lines: str) -> str:
    return "\n".join(lines) + "\n"


class NeedsMarkerTests(unittest.TestCase):
    def test_spaced_marker_does_not_count(self):
        spaced = json.dumps({"type": "continued-in", "sessionId": "s", "continuedInSessionId": "t"})
        self.assertTrue(hide_resume.needs_marker(tail(user_text(), spaced), "t"))

    def test_marker_at_the_tail_hides_already(self):
        self.assertFalse(hide_resume.needs_marker(tail(user_text(), marker("p")), "p"))

    def test_assistant_after_marker_makes_it_stale(self):
        self.assertTrue(hide_resume.needs_marker(tail(marker("p"), assistant()), "p"))

    def test_human_prompt_after_marker_makes_it_stale(self):
        self.assertTrue(hide_resume.needs_marker(tail(marker("p"), user_text()), "p"))

    def test_tool_results_after_marker_do_not_count(self):
        self.assertFalse(hide_resume.needs_marker(tail(marker("p"), user_tool_result()), "p"))

    def test_meta_user_lines_do_not_count(self):
        self.assertFalse(hide_resume.needs_marker(tail(marker("p"), user_meta()), "p"))

    def test_marker_for_another_target_needs_ours(self):
        self.assertTrue(hide_resume.needs_marker(tail(marker("other")), "p"))

    def test_unparseable_lines_are_ignored(self):
        self.assertFalse(hide_resume.needs_marker(tail(marker("p"), "{broken"), "p"))


class TargetTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))

    def test_parent_transcript_present_is_the_target(self):
        parent = "11111111-2222-3333-4444-555555555555"
        open(os.path.join(self.dir, parent + ".jsonl"), "w").close()
        child = os.path.join(self.dir, "child.jsonl")
        self.assertEqual(hide_resume.target_for(child, "child", parent), parent)

    def test_missing_parent_falls_back_to_the_session(self):
        child = os.path.join(self.dir, "child.jsonl")
        self.assertEqual(hide_resume.target_for(child, "child", "absent"), "child")
        self.assertEqual(hide_resume.target_for(child, "child", ""), "child")


def use_records(test, records, state_dir):
    """Points STATE_FILE at a temp records file for the duration of one test."""
    state = os.path.join(state_dir, "prompt-splitter.jsonl")
    with open(state, "w", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record) + "\n")
    patcher = mock.patch.object(hide_resume, "STATE_FILE", state)
    patcher.start()
    test.addCleanup(patcher.stop)


class HideTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        self.path = os.path.join(self.dir, "sid.jsonl")
        use_records(self, [{"id": "sid", "parent": ""}], self.dir)

    def write(self, text: str) -> None:
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def test_keeps_the_modification_time(self):
        self.write(user_text() + "\n" + json.dumps({"parentUuid": "u", "type": "user"}) + "\n")
        os.utime(self.path, (1_000_000, 1_000_000))
        self.assertTrue(hide_resume.hide(self.path, "sid", ""))
        self.assertEqual(int(os.stat(self.path).st_mtime), 1_000_000)

    def test_appends_one_marker_only_once(self):
        self.write(user_text() + "\n" + json.dumps({"parentUuid": "u", "type": "user"}) + "\n")
        self.assertTrue(hide_resume.hide(self.path, "sid", ""))
        with open(self.path, encoding="utf-8") as fh:
            lines = [line for line in fh.read().splitlines() if line.strip()]
        record = json.loads(lines[-1])
        self.assertEqual(record["type"], "continued-in")
        self.assertIn('"type":"continued-in"', lines[-1])
        self.assertEqual(record["sessionId"], "sid")
        self.assertEqual(record["continuedInSessionId"], "sid")
        self.assertFalse(hide_resume.hide(self.path, "sid", ""))
        with open(self.path, encoding="utf-8") as fh:
            self.assertEqual(len([line for line in fh.read().splitlines() if line.strip()]), len(lines))

    def test_missing_transcript_returns_false(self):
        self.assertFalse(hide_resume.hide(os.path.join(self.dir, "nope.jsonl"), "sid", ""))

    def test_transcript_without_parent_uuid_returns_false(self):
        self.write(user_text() + "\n")
        self.assertFalse(hide_resume.hide(self.path, "sid", ""))

    def test_parent_target_is_used_and_missing_newline_is_prefixed(self):
        parent = "abcdef12-0000-0000-0000-000000000000"
        open(os.path.join(self.dir, parent + ".jsonl"), "w").close()
        self.write(user_text() + "\n" + json.dumps({"parentUuid": "u"}))
        self.assertTrue(hide_resume.hide(self.path, "sid", parent))
        with open(self.path, encoding="utf-8") as fh:
            lines = [line for line in fh.read().splitlines() if line.strip()]
        self.assertEqual(json.loads(lines[-1])["continuedInSessionId"], parent)


class EligibilityTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))

    def test_recorded_child_may_be_marked(self):
        use_records(self, [{"id": "abcdef12", "parent": "main-session-id"}], self.dir)
        self.assertTrue(hide_resume.may_mark("abcdef12-0000-0000-0000-000000000000"))

    def test_unrecorded_session_is_never_marked(self):
        use_records(self, [{"id": "abcdef12", "parent": "main-session-id"}], self.dir)
        self.assertFalse(hide_resume.may_mark("99999999-0000-0000-0000-000000000000"))

    def test_parent_of_a_child_is_never_marked(self):
        use_records(self, [{"id": "abcdef12", "parent": "11111111-2222-3333-4444-555555555555"}], self.dir)
        self.assertFalse(hide_resume.may_mark("11111111-2222-3333-4444-555555555555"))

    def test_main_session_hosted_in_a_child_job_is_not_marked(self):
        # The bug: the main session runs inside child job abcdef12 and inherits CLAUDE_SPLIT_CHILD=1.
        use_records(self, [{"id": "abcdef12", "parent": "11111111-2222-3333-4444-555555555555"}], self.dir)
        main_session = os.path.join(self.dir, "11111111-2222-3333-4444-555555555555.jsonl")
        with open(main_session, "w", encoding="utf-8") as fh:
            fh.write(user_text() + "\n" + assistant() + "\n" + json.dumps({"parentUuid": "u"}) + "\n")
        with mock.patch.dict(os.environ, {"CLAUDE_SPLIT_CHILD": "1"}):
            self.assertFalse(hide_resume.hide(main_session, "11111111-2222-3333-4444-555555555555", ""))
        with open(main_session, encoding="utf-8") as fh:
            self.assertNotIn(MARKER_IN, fh.read())


MARKER_IN = '"type":"continued-in"'


class UnhideTests(unittest.TestCase):
    SID = "abcdef12-0000-0000-0000-000000000000"

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        self.projects = os.path.join(self.dir, "projects", "proj")
        os.makedirs(self.projects)
        self.backups = os.path.join(self.dir, "backup")
        for patch in (
            mock.patch.object(hide_resume, "PROJECTS_DIR", os.path.join(self.dir, "projects")),
            mock.patch.object(hide_resume, "BACKUP_DIR", self.backups),
            mock.patch.object(hide_resume, "SEEN_FILE", os.path.join(self.dir, "hidden.json")),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.path = os.path.join(self.projects, self.SID + ".jsonl")
        self.marker = json.dumps({"type": "continued-in", "sessionId": self.SID, "continuedInSessionId": "p"},
                                 separators=(",", ":"))
        # A message whose text quotes the marker: its quotes are escaped, so it must never be touched.
        self.quoted = json.dumps({"type": "user", "message": {"role": "user", "content": 'say ' + MARKER_IN}})
        self.text = user_text() + "\n" + self.marker + "\n" + self.quoted + "\n"
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(self.text)
        os.utime(self.path, (1_000_000, 1_000_000))

    def read(self) -> str:
        with open(self.path, encoding="utf-8") as fh:
            return fh.read()

    def test_flips_only_the_marker_in_place(self):
        before = os.stat(self.path)
        out = hide_resume.unhide(self.SID)
        self.assertIn("1 marker(s) flipped", out)
        after = self.read()
        self.assertEqual(len(after), len(self.text))
        self.assertIn('"type":"continued-no"', after)
        self.assertIn(self.quoted, after)  # the quoted text inside the message stays as it was
        self.assertEqual(after.count('"type":"continued-no"'), 1)
        self.assertEqual(os.stat(self.path).st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(int(os.stat(self.path).st_mtime), 1_000_000)

    def test_writes_a_backup_first(self):
        hide_resume.unhide(self.SID)
        backups = os.listdir(self.backups)
        self.assertEqual(len(backups), 1)
        with open(os.path.join(self.backups, backups[0]), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), self.text)

    def test_dry_run_writes_nothing(self):
        out = hide_resume.unhide(self.SID, dry_run=True)
        self.assertIn("1 marker(s) (dry run)", out)
        self.assertEqual(self.read(), self.text)
        self.assertFalse(os.path.exists(self.backups))

    def test_append_during_unhide_survives(self):
        appended = json.dumps({"type": "user", "message": {"role": "user", "content": "later"}}) + "\n"

        def live_append():
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(appended)

        with mock.patch.object(hide_resume, "_before_write", side_effect=live_append):
            hide_resume.unhide(self.SID)
        self.assertTrue(self.read().endswith(appended))
        self.assertIn('"type":"continued-no"', self.read())

    def test_refuses_recorded_child_without_force(self):
        use_records(self, [{"id": self.SID[:8], "parent": "p"}], self.dir)
        out = hide_resume.unhide(self.SID)
        self.assertIn("refused", out)
        self.assertEqual(self.read(), self.text)
        hide_resume.unhide(self.SID, force=True)
        self.assertIn('"type":"continued-no"', self.read())

    def test_removes_the_sweep_state(self):
        with open(hide_resume.SEEN_FILE, "w", encoding="utf-8") as fh:
            json.dump({self.path: [1, 2], os.path.join(self.dir, "other.jsonl"): [3, 4]}, fh)
        hide_resume.unhide(self.SID)
        with open(hide_resume.SEEN_FILE, encoding="utf-8") as fh:
            self.assertEqual(list(json.load(fh)), [os.path.join(self.dir, "other.jsonl")])


class UnrecordedSplitChildTests(unittest.TestCase):
    """A split session whose record is missing from the state file is found through the agent registry."""

    CHILD = "fedcba98-0000-0000-0000-000000000000"  # session id; its registry entry carries the split job id abcdef12
    PARENT = "11111111-2222-3333-4444-555555555555"

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        self.transcript = os.path.join(self.dir, self.CHILD + ".jsonl")
        self.started = "2026-12-22T10:00:00Z"
        self.write_transcript("2026-12-22T10:00:05Z")
        with open(os.path.join(self.dir, self.PARENT + ".jsonl"), "w", encoding="utf-8") as fh:
            fh.write(user_text() + "\n")  # the parent transcript must exist to be the target
        self.env = mock.patch.dict(os.environ, {"CLAUDE_SPLIT_CHILD": "1"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.run_patch = mock.patch.object(hide_resume.subprocess, "run")
        self.run = self.run_patch.start()
        self.addCleanup(self.run_patch.stop)
        self.run.return_value = mock.Mock(returncode=0, stdout=json.dumps([{"sessionId": self.CHILD, "id": "abcdef12"}]))
        self.records = [{"id": "abcdef12", "parent": self.PARENT, "started": self.started}]
        use_records(self, self.records, self.dir)
        hide_resume._ELIGIBLE.clear()
        self.addCleanup(hide_resume._ELIGIBLE.clear)

    def write_transcript(self, stamp):
        with open(self.transcript, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "user", "timestamp": stamp, "parentUuid": "u"}) + "\n" + assistant() + "\n")

    def test_registry_child_with_later_transcript_is_marked_with_parent_target(self):
        self.assertTrue(hide_resume.hide(self.transcript, self.CHILD, hide_resume._eligible_parent(self.CHILD, self.transcript)))
        with open(self.transcript, encoding="utf-8") as fh:
            self.assertIn('"continuedInSessionId":"%s"' % self.PARENT, fh.read())

    def test_parent_check_alone_blocks_the_mark(self):
        # Registry and started time both pass; the session is the parent of a record, so it must not be marked.
        self.records.append({"id": "99999999", "parent": self.CHILD, "started": self.started})
        use_records(self, self.records, self.dir)
        self.assertFalse(hide_resume.may_mark(self.CHILD, self.transcript))

    def test_started_check_alone_blocks_the_mark(self):
        # Registry and parent check pass; the transcript begins before the record was started.
        self.write_transcript("2026-12-22T09:00:00Z")
        self.assertFalse(hide_resume.may_mark(self.CHILD, self.transcript))

    def test_registry_failure_means_no_mark(self):
        self.run.side_effect = OSError("no claude binary")
        self.assertFalse(hide_resume.may_mark(self.CHILD, self.transcript))

    def test_outside_a_split_child_the_registry_is_not_consulted(self):
        with mock.patch.dict(os.environ, {"CLAUDE_SPLIT_CHILD": "0"}):
            self.assertFalse(hide_resume.may_mark(self.CHILD, self.transcript))
        self.run.assert_not_called()

    def test_eligibility_is_remembered_for_deferred_marks(self):
        self.assertTrue(hide_resume.may_mark(self.CHILD, self.transcript))
        self.assertTrue(hide_resume.may_mark(self.CHILD, self.transcript))
        self.assertEqual(self.run.call_count, 1)


if __name__ == "__main__":
    unittest.main()
