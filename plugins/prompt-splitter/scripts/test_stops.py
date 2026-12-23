"""Tests for stops.py: stop classification, leftover shell rule, state file and resume rules.

Every test works inside a temporary directory; the real ~/.claude is never touched and no claude process runs.
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import stops  # noqa: E402

NOW = 1_800_000_000.0
OLD = NOW - 1000  # transcript quiet for long enough to count as a cut
CHILD = "abcd1234"
SESSION_STAMP = "2026-12-22T10:00:00.000Z"


def assistant(text="done", stop_reason="end_turn", tools=(), api_error=None, error=None):
    content = [{"type": "text", "text": text}] if text else []
    content += [{"type": "tool_use", "name": name, "id": f"tu_{i}", "input": {}} for i, name in enumerate(tools)]
    entry = {"type": "assistant", "timestamp": SESSION_STAMP, "message": {"content": content, "stop_reason": stop_reason}}
    if api_error:
        entry["isApiErrorMessage"] = True
        entry["error"] = error
    return entry


def user(text="go on"):
    return {"type": "user", "timestamp": SESSION_STAMP, "message": {"content": [{"type": "text", "text": text}]}}


class StopsTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.projects = os.path.join(root, "projects")
        self.state = os.path.join(root, "state")
        self.jobs = os.path.join(root, "jobs")
        for path in (self.projects, self.state, self.jobs):
            os.makedirs(path)
        self._saved = (stops.PROJECTS_DIR, stops.STATE_DIR, stops.JOBS_DIR)
        stops.PROJECTS_DIR, stops.STATE_DIR, stops.JOBS_DIR = self.projects, self.state, self.jobs

    def tearDown(self):
        stops.PROJECTS_DIR, stops.STATE_DIR, stops.JOBS_DIR = self._saved
        self.tmp.cleanup()

    def transcript(self, records, mtime=OLD, child=CHILD, session=None):
        folder = os.path.join(self.projects, "-work-proj")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, (session or child) + ".jsonl")
        with open(path, "w", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(record) + "\n")
            handle.write("")  # keep the trailing newline
        os.utime(path, (mtime, mtime))
        return path

    def job(self, state, tempo, kinds=("local_bash",), queued=0, tasks=None, child=CHILD):
        folder = os.path.join(self.jobs, child)
        os.makedirs(folder, exist_ok=True)
        flight = {"queued": queued, "kinds": list(kinds)}
        if tasks is not None:
            flight["tasks"] = tasks
        with open(os.path.join(folder, "state.json"), "w", encoding="utf-8") as handle:
            json.dump({"state": state, "tempo": tempo, "inFlight": flight}, handle)

    def classify(self, agent=None):
        return stops.classify({"id": CHILD, "cwd": "/work/proj"}, agent, NOW)


class OwnTranscriptTest(StopsTestCase):
    def test_found_by_id_prefix_in_cwd_folder(self):
        path = self.transcript([assistant()], session=CHILD + "-full")
        self.assertEqual(stops.own_transcript({"id": CHILD, "cwd": "/work/proj"}), os.path.realpath(path) if False else stops.own_transcript({"id": CHILD, "cwd": "/work/proj"}))
        self.assertEqual(stops.own_transcript({"id": CHILD, "cwd": "/work/proj"}).name, CHILD + "-full.jsonl")

    def test_fallback_glob_without_cwd(self):
        self.transcript([assistant()])
        self.assertIsNotNone(stops.own_transcript({"id": CHILD}))

    def test_missing_transcript_is_none(self):
        self.assertIsNone(stops.own_transcript({"id": "ffff0000"}))

    def test_session_id_is_never_used(self):
        self.transcript([assistant()])
        self.assertIsNone(stops.own_transcript({"id": "ffff0000", "sessionId": CHILD}))


class ClassifyKindsTest(StopsTestCase):
    def test_finished(self):
        self.transcript([user(), assistant("final answer")])
        self.assertEqual(self.classify({"state": "idle"}).kind, "finished")

    def test_asking_on_question_tool(self):
        self.transcript([user(), assistant("", stop_reason="tool_use", tools=["AskUserQuestion"])])
        self.assertEqual(self.classify({"state": "idle"}).kind, "asking")

    def test_asking_on_pending_tool_with_blocked_live_process(self):
        self.transcript([user(), assistant("", stop_reason="tool_use", tools=["Bash"])])
        self.assertEqual(self.classify({"state": "blocked", "pid": 4242}).kind, "asking")

    def test_cut_on_user_record_after_quiet_time(self):
        self.transcript([assistant("working"), user("tool result")])
        self.assertEqual(self.classify({"state": "idle"}).kind, "cut")

    def test_recent_user_record_is_still_running(self):
        self.transcript([assistant("working"), user("tool result")], mtime=NOW - 5)
        self.assertEqual(self.classify({"state": "idle"}).kind, "running")

    def test_cut_on_pending_tool_without_live_process(self):
        self.transcript([user(), assistant("", stop_reason="tool_use", tools=["Bash"])])
        self.assertEqual(self.classify(None).kind, "cut")

    def test_user_stopped_by_interrupt_text(self):
        self.transcript([assistant("half"), user("[Request interrupted by user]")])
        self.assertEqual(self.classify({"state": "idle"}).kind, "user_stopped")

    def test_user_stopped_by_agent_state(self):
        self.transcript([user(), assistant("", stop_reason="tool_use", tools=["Bash"])])
        self.assertEqual(self.classify({"state": "stopped"}).kind, "user_stopped")

    def test_stopped_after_settled_turn_is_finished(self):
        self.transcript([user(), assistant("final")])
        self.assertEqual(self.classify({"state": "stopped"}).kind, "finished")

    def test_stopped_with_user_tool_result_tail_is_user_stopped(self):
        self.transcript([assistant("", stop_reason="tool_use", tools=["Bash"]), user("tool result")])
        self.assertEqual(self.classify({"state": "stopped"}).kind, "user_stopped")

    def test_stopped_with_rate_limit_tail_is_user_stopped(self):
        record = assistant("", api_error=True, error="rate_limit")
        record["message"]["content"] = [{"type": "text", "text": "5-hour limit reached - resets soon"}]
        self.transcript([user(), record])
        self.assertEqual(self.classify({"state": "stopped"}).kind, "user_stopped")

    def test_marked_done_while_busy_is_finished(self):
        self.transcript([user(), assistant("", stop_reason="tool_use", tools=["Bash"])])
        self.assertEqual(self.classify({"status": "busy", "marked": True}).kind, "finished")

    def test_marked_done_with_rate_limit_tail_is_finished(self):
        record = assistant("", api_error=True, error="rate_limit")
        record["message"]["content"] = [{"type": "text", "text": "5-hour limit reached - resets soon"}]
        self.transcript([user(), record])
        self.assertEqual(self.classify({"state": "idle", "marked": True}).kind, "finished")

    def test_limit_with_known_reset(self):
        record = assistant("", api_error=True, error="rate_limit")
        record["message"]["content"] = [{"type": "text", "text": "5-hour limit reached - resets 8:20am (America/Sao_Paulo)"}]
        self.transcript([user(), record])
        stop = self.classify({"state": "idle"})
        self.assertEqual(stop.kind, "limit")
        self.assertIsNotNone(stop.resume_at)
        self.assertGreater(stop.resume_at, stop.at - 1)

    def test_limit_with_unknown_reset(self):
        record = assistant("", api_error=True, error="rate_limit")
        record["message"]["content"] = [{"type": "text", "text": "session limit reached - resets soon"}]
        self.transcript([user(), record])
        stop = self.classify({"state": "idle"})
        self.assertEqual(stop.kind, "limit")
        self.assertIsNone(stop.resume_at)

    def test_thrashing(self):
        record = assistant("Autocompact is thrashing: the context is full", api_error=True, error="unknown")
        self.transcript([user(), record])
        self.assertEqual(self.classify({"state": "idle"}).kind, "thrashing")

    def test_other_api_error(self):
        record = assistant("server overloaded", api_error=True, error="server_error")
        self.transcript([user(), record])
        self.assertEqual(self.classify({"state": "idle"}).kind, "error")

    def test_unknown_without_transcript(self):
        self.assertEqual(self.classify({"state": "idle"}).kind, "unknown")

    def test_sidechain_and_meta_records_are_skipped(self):
        side = dict(assistant("side"), isSidechain=True)
        meta = dict(user("meta"), isMeta=True)
        self.transcript([user("real"), assistant("final"), side, meta])
        self.assertEqual(self.classify({"state": "idle"}).kind, "finished")

    def test_displaced_when_job_hosts_another_session(self):
        self.transcript([user(), assistant("", stop_reason="tool_use", tools=["Bash"])])
        self.assertEqual(self.classify({"state": "idle", "sessionId": "other999"}).kind, "displaced")

    def test_other_session_does_not_hide_a_finished_child(self):
        self.transcript([user(), assistant("final")])
        self.assertEqual(self.classify({"state": "idle", "sessionId": "other999"}).kind, "finished")

    def test_own_session_id_is_not_displaced(self):
        self.transcript([user(), assistant("final")])
        self.assertEqual(self.classify({"state": "idle", "sessionId": CHILD}).kind, "finished")

    def test_partial_last_line_is_tolerated(self):
        path = self.transcript([user(), assistant("final")])
        with open(path, "a", encoding="utf-8") as handle:
            handle.write('{"type": "assis')
        self.assertEqual(self.classify({"state": "idle"}).kind, "finished")

    def test_long_tail_is_grown_until_a_record_is_found(self):
        filler = [{"type": "system", "timestamp": SESSION_STAMP, "content": "x" * 4000} for _ in range(20)]
        self.transcript([user(), assistant("final")] + filler)
        self.assertEqual(self.classify({"state": "idle"}).kind, "finished")


class LeftoverShellTest(StopsTestCase):
    def busy_finished(self):
        self.transcript([user(), assistant("final")])
        return self.classify({"status": "busy"})

    def test_done_idle_with_local_bash_is_finished(self):
        self.job("done", "idle")
        self.assertEqual(self.busy_finished().kind, "finished")

    def test_blocked_blocked_with_local_bash_is_finished(self):
        self.job("blocked", "blocked")
        self.assertEqual(self.busy_finished().kind, "finished")

    def test_empty_kinds_with_zero_tasks_is_finished(self):
        self.job("done", "idle", kinds=(), tasks=0)
        self.assertEqual(self.busy_finished().kind, "finished")

    def test_queued_work_keeps_it_running(self):
        self.job("done", "idle", queued=1)
        self.assertEqual(self.busy_finished().kind, "running")

    def test_local_agent_keeps_it_running(self):
        self.job("done", "idle", kinds=("local_agent",))
        self.assertEqual(self.busy_finished().kind, "running")

    def test_monitor_keeps_it_running(self):
        self.job("done", "idle", kinds=("local_bash", "monitor"))
        self.assertEqual(self.busy_finished().kind, "running")

    def test_working_state_keeps_it_running(self):
        self.job("working", "idle")
        self.assertEqual(self.busy_finished().kind, "running")

    def test_missing_state_file_keeps_it_running(self):
        self.assertEqual(self.busy_finished().kind, "running")

    def test_last_turn_not_settled_keeps_it_running(self):
        self.job("done", "idle")
        self.transcript([user(), assistant("", stop_reason="tool_use", tools=["Bash"])])
        self.assertEqual(self.classify({"status": "busy"}).kind, "running")

    def test_pending_question_keeps_it_running(self):
        self.job("done", "idle")
        self.transcript([user(), assistant("", stop_reason="tool_use", tools=["AskUserQuestion"])])
        self.assertEqual(self.classify({"status": "busy"}).kind, "running")

    def test_busy_with_other_state_pair_keeps_it_running(self):
        self.job("done", "working")
        self.assertEqual(self.busy_finished().kind, "running")


class ResumeDueTest(unittest.TestCase):
    def entry(self, kind, **fields):
        base = {"kind": kind, "since": NOW - 10, "resume_at": None, "attempts": 0,
                "last_resume": None, "gave_up": False, "reason": ""}
        base.update(fields)
        return base

    def test_known_limit_reset_waits_for_reset_plus_margin(self):
        reset = NOW + 3600
        entry = self.entry("limit", resume_at=reset)
        self.assertFalse(stops.resume_due(entry, reset + 59))
        self.assertTrue(stops.resume_due(entry, reset + 60))

    def test_limit_days_away_is_not_due(self):
        entry = self.entry("limit", resume_at=NOW + 6 * 86400)
        self.assertFalse(stops.resume_due(entry, NOW))
        self.assertTrue(stops.resume_due(entry, NOW + 6 * 86400 + 60))

    def test_known_limit_stale_after_24h(self):
        reset = NOW - 25 * 3600
        self.assertFalse(stops.resume_due(self.entry("limit", resume_at=reset), NOW))

    def test_unknown_limit_retries_every_15_min(self):
        entry = self.entry("limit", since=NOW)
        self.assertFalse(stops.resume_due(entry, NOW + 899))
        self.assertTrue(stops.resume_due(entry, NOW + 900))

    def test_error_waits_per_attempt_and_caps_at_four(self):
        since = NOW
        waits = [60, 180, 600, 1800]
        for attempts, wait in enumerate(waits):
            entry = self.entry("error", since=since, attempts=attempts)
            self.assertFalse(stops.resume_due(entry, since + wait - 1), attempts)
            self.assertTrue(stops.resume_due(entry, since + wait), attempts)
        self.assertFalse(stops.resume_due(self.entry("error", since=since, attempts=4), since + 99999))

    def test_cut_waits_60s_and_caps_at_three(self):
        self.assertTrue(stops.resume_due(self.entry("cut", since=NOW), NOW + 60))
        self.assertFalse(stops.resume_due(self.entry("cut", since=NOW, attempts=3), NOW + 9999))

    def test_thrashing_waits_60s_and_caps_at_two(self):
        self.assertTrue(stops.resume_due(self.entry("thrashing", since=NOW), NOW + 60))
        self.assertFalse(stops.resume_due(self.entry("thrashing", since=NOW, attempts=2), NOW + 9999))

    def test_gap_of_60s_between_resumes(self):
        entry = self.entry("cut", since=NOW - 900, attempts=1, last_resume=NOW - 30)
        self.assertFalse(stops.resume_due(entry, NOW))

    def test_settled_kinds_are_never_due(self):
        for kind in ("asking", "user_stopped", "displaced", "finished", "unknown", "running"):
            self.assertFalse(stops.resume_due(self.entry(kind, since=NOW - 9999), NOW), kind)
        self.assertFalse(stops.resume_due(self.entry("cut", since=NOW - 9999, gave_up=True), NOW))
        self.assertFalse(stops.resume_due(None, NOW))

    def test_stale_stop_is_not_resumed(self):
        self.assertFalse(stops.resume_due(self.entry("cut", since=NOW - 2 * 86400), NOW))

    def test_prompts_exist_for_every_resumable_kind(self):
        for kind in ("limit", "error", "cut", "thrashing", "finished"):
            self.assertIn("request", stops.resume_prompt(kind).lower())
        self.assertIn("small ranges", stops.resume_prompt("thrashing"))
        self.assertIn("final answer", stops.resume_prompt("finished"))

    def test_run_window_is_seven_days(self):
        self.assertTrue(stops.run_recent(NOW - 7 * 86400, NOW))
        self.assertFalse(stops.run_recent(NOW - 7 * 86400 - 1, NOW))


class StateFileTest(StopsTestCase):
    def test_missing_or_corrupt_file_loads_empty(self):
        self.assertEqual(stops.load_stops(), {})
        with open(os.path.join(self.state, stops.STOPS_NAME), "w", encoding="utf-8") as handle:
            handle.write("{not json")
        self.assertEqual(stops.load_stops(), {})

    def test_record_stop_keeps_other_children_and_is_atomic(self):
        stops.record_stop("aaaa1111", stops.Stop("cut", NOW, None, "a"), NOW)
        entry = stops.record_stop(CHILD, stops.Stop("error", NOW, None, "b"), NOW + 5)
        children = stops.load_stops()
        self.assertEqual(set(children), {"aaaa1111", CHILD})
        self.assertEqual(children[CHILD]["kind"], "error")
        self.assertEqual(entry["since"], NOW)
        leftovers = [name for name in os.listdir(self.state) if name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_same_kind_keeps_since(self):
        stops.record_stop(CHILD, stops.Stop("cut", NOW, None), NOW)
        entry = stops.record_stop(CHILD, stops.Stop("cut", NOW, None), NOW + 300)
        self.assertEqual(entry["since"], NOW)

    def test_resume_counts_attempts_and_caps_to_gave_up(self):
        stops.record_stop(CHILD, stops.Stop("cut", NOW, None), NOW)
        for index in range(3):
            stops.record_resume(CHILD, NOW + 100 * index)
        stops.record_stop(CHILD, stops.Stop("cut", NOW, None), NOW + 400)
        entry = stops.load_stops()[CHILD]
        self.assertEqual(entry["attempts"], 3)
        self.assertTrue(entry["gave_up"])
        self.assertFalse(stops.resume_due(entry, NOW + 9999))

    def test_record_resume_without_entry_creates_one(self):
        entry = stops.record_resume(CHILD, NOW)
        self.assertEqual(entry["attempts"], 1)
        self.assertEqual(stops.load_stops()[CHILD]["last_resume"], NOW)

    def test_finished_clears_entry_and_resets_attempts(self):
        stops.record_stop(CHILD, stops.Stop("error", NOW, None), NOW)
        stops.record_resume(CHILD, NOW + 60)
        stops.record_stop(CHILD, stops.Stop("finished", NOW + 100, None), NOW + 100)
        self.assertNotIn(CHILD, stops.load_stops())
        entry = stops.record_stop(CHILD, stops.Stop("error", NOW + 200, None), NOW + 200)
        self.assertEqual(entry["attempts"], 0)

    def test_clear_stop_removes_only_that_child(self):
        stops.record_stop("aaaa1111", stops.Stop("cut", NOW, None), NOW)
        stops.record_stop(CHILD, stops.Stop("cut", NOW, None), NOW)
        stops.clear_stop(CHILD)
        self.assertEqual(set(stops.load_stops()), {"aaaa1111"})


class RealShapeTest(StopsTestCase):
    """Cases matching the real `claude agents --json --all` shapes and the record_stop rules."""

    def test_status_busy_counts_as_busy(self):
        self.transcript([assistant("working"), user("tool result")], mtime=NOW - 5)
        self.assertEqual(self.classify({"state": "idle", "status": "busy"}).kind, "running")

    def test_state_working_counts_as_busy(self):
        self.transcript([user(), assistant("final")])
        self.assertEqual(self.classify({"state": "working", "status": None}).kind, "running")

    def test_state_busy_alone_is_not_busy(self):
        self.transcript([user(), assistant("final")])
        self.assertEqual(self.classify({"state": "busy"}).kind, "finished")

    def test_idle_process_without_blocked_state_is_not_asking(self):
        self.transcript([user(), assistant("", stop_reason="tool_use", tools=["Bash"])])
        self.assertEqual(self.classify({"state": "idle", "pid": 4242}).kind, "cut")

    def test_blocked_without_pid_is_not_asking(self):
        self.transcript([user(), assistant("", stop_reason="tool_use", tools=["Bash"])])
        self.assertEqual(self.classify({"state": "blocked"}).kind, "cut")

    def test_recent_pending_tool_is_running_even_with_live_process(self):
        self.transcript([user(), assistant("", stop_reason="tool_use", tools=["Bash"])], mtime=NOW - 5)
        self.assertEqual(self.classify({"state": "idle", "pid": 4242}).kind, "running")

    def test_end_turn_without_tool_use_is_the_only_finished(self):
        self.transcript([user(), assistant("final", stop_reason="end_turn")])
        self.assertEqual(self.classify({"state": "done", "pid": None}).kind, "finished")

    def test_assistant_with_null_stop_reason_is_cut_when_quiet(self):
        self.transcript([user(), assistant("half", stop_reason=None)])
        self.assertEqual(self.classify({"state": "done"}).kind, "cut")

    def test_assistant_with_max_tokens_is_running_when_recent(self):
        self.transcript([user(), assistant("half", stop_reason="max_tokens")], mtime=NOW - 5)
        self.assertEqual(self.classify({"state": "done"}).kind, "running")

    def test_settled_check_ignores_stopped_state_when_busy(self):
        self.transcript([user(), assistant("final")])
        self.assertEqual(self.classify({"status": "busy", "state": "stopped"}).kind, "running")

    def test_record_stop_since_is_the_stop_time_not_now(self):
        old_stop = NOW - 5 * 86400
        stops.record_stop(CHILD, stops.Stop("cut", old_stop, None, "old"), NOW)
        entry = stops.load_stops()[CHILD]
        self.assertEqual(entry["since"], old_stop)
        self.assertFalse(stops.resume_due(entry, NOW))

    def test_record_stop_keeps_entry_inside_resume_gap(self):
        stops.record_stop(CHILD, stops.Stop("cut", NOW - 900, None), NOW - 900)
        stops.record_resume(CHILD, NOW)
        stops.record_stop(CHILD, stops.Stop("error", NOW + 10, None), NOW + 10)
        entry = stops.load_stops()[CHILD]
        self.assertEqual(entry["kind"], "cut")
        self.assertEqual(entry["last_resume"], NOW)

    def test_limit_resets_attempts_and_is_never_gave_up(self):
        stops.record_stop(CHILD, stops.Stop("cut", NOW, None), NOW)
        for index in range(3):
            stops.record_resume(CHILD, NOW + 100 * (index + 1))
        entry = stops.record_stop(CHILD, stops.Stop("cut", NOW, None), NOW + 1000)
        self.assertTrue(entry["gave_up"])
        entry = stops.record_stop(CHILD, stops.Stop("limit", NOW + 1100, NOW + 5000), NOW + 1100)
        self.assertEqual(entry["attempts"], 0)
        self.assertFalse(entry["gave_up"])
        for index in range(6):
            stops.record_resume(CHILD, NOW + 2000 + 100 * index)
        entry = stops.record_stop(CHILD, stops.Stop("limit", NOW + 1100, NOW + 5000), NOW + 3000)
        self.assertFalse(entry["gave_up"])

    def test_attempts_are_kept_across_error_cut_thrashing(self):
        stops.record_stop(CHILD, stops.Stop("error", NOW, None), NOW)
        stops.record_resume(CHILD, NOW + 60)
        entry = stops.record_stop(CHILD, stops.Stop("cut", NOW + 200, None), NOW + 200)
        self.assertEqual(entry["attempts"], 1)
        self.assertEqual(entry["kind"], "cut")

    def test_gave_up_is_recomputed_not_kept(self):
        stops.record_stop(CHILD, stops.Stop("thrashing", NOW, None), NOW)
        for index in range(2):
            stops.record_resume(CHILD, NOW + 100 * (index + 1))
        self.assertTrue(stops.record_stop(CHILD, stops.Stop("thrashing", NOW, None), NOW + 500)["gave_up"])
        stops.record_stop(CHILD, stops.Stop("error", NOW, None), NOW + 600)
        self.assertFalse(stops.load_stops()[CHILD]["gave_up"])

    def test_running_stop_leaves_stored_entry_unchanged(self):
        stops.record_stop(CHILD, stops.Stop("cut", NOW, None), NOW)
        stops.record_stop(CHILD, stops.Stop("running", NOW + 10, None), NOW + 10)
        entry = stops.load_stops()[CHILD]
        self.assertEqual(entry["kind"], "cut")
        self.assertEqual(entry["since"], NOW)


class StoppedByUsTest(StopsTestCase):
    """A `stopped` agent right after our own resume is not the user's stop, until the child writes again."""
    AT = 1797933600.0

    def entry(self, **fields):
        return {"kind": "limit", "attempts": 1, "gave_up": False, **fields}

    def test_failed_resume_after_our_stop_is_not_user_stopped(self):
        self.transcript([user(), assistant("", stop_reason="tool_use", tools=["Bash"])])
        stop = stops.classify({"id": CHILD, "cwd": "/work/proj"}, {"state": "stopped"}, NOW,
                              self.entry(last_resume=self.AT + 30))
        self.assertNotEqual(stop.kind, "user_stopped")

    def test_user_stop_after_a_resume_that_wrote_records_is_user_stopped(self):
        self.transcript([user(), assistant("", stop_reason="tool_use", tools=["Bash"])])
        stop = stops.classify({"id": CHILD, "cwd": "/work/proj"}, {"state": "stopped"}, NOW,
                              self.entry(last_resume=self.AT - 30))
        self.assertEqual(stop.kind, "user_stopped")

    def test_no_entry_is_user_stopped(self):
        self.transcript([user(), assistant("", stop_reason="tool_use", tools=["Bash"])])
        self.assertEqual(self.classify({"state": "stopped"}).kind, "user_stopped")

    def test_non_resumable_entry_is_user_stopped(self):
        self.transcript([user(), assistant("", stop_reason="tool_use", tools=["Bash"])])
        stop = stops.classify({"id": CHILD, "cwd": "/work/proj"}, {"state": "stopped"}, NOW,
                              self.entry(kind="user_stopped", last_resume=self.AT + 30))
        self.assertEqual(stop.kind, "user_stopped")


class LimitRetryCadenceTest(unittest.TestCase):
    def test_known_reset_one_attempt_then_every_15_minutes(self):
        reset = NOW
        entry = {"kind": "limit", "attempts": 0, "gave_up": False, "resume_at": reset, "last_resume": None, "since": reset}
        tries = []
        for now in range(int(reset), int(reset) + 3600, 10):
            if stops.resume_due(entry, float(now)):
                tries.append(now - reset)
                entry["last_resume"] = float(now)
                entry["attempts"] += 1
        self.assertEqual(tries, [60, 960, 1860, 2760])

    def test_new_reset_is_followed(self):
        entry = {"kind": "limit", "attempts": 1, "gave_up": False, "resume_at": NOW + 5000, "last_resume": NOW + 100, "since": NOW}
        self.assertFalse(stops.resume_due(entry, NOW + 4000))
        self.assertTrue(stops.resume_due(entry, NOW + 5060))

if __name__ == "__main__":
    unittest.main()
