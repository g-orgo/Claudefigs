"""Unit tests for status.item_state: a stopped child must not read as done."""
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import status  # noqa: E402
import stops  # noqa: E402

REC = {"id": "abc123", "cwd": "/tmp/nowhere"}
AGENT = {"id": "abc123", "state": "blocked", "status": "idle", "sessionId": "abc123"}


def state_for(stop: stops.Stop, agent: dict = AGENT, stored: dict | None = None) -> tuple[str, bool]:
    if not stop.at:  # a stop without a time is recent: keep it inside the auto-resume horizon
        stop = stops.Stop(stop.kind, time.time(), stop.resume_at, stop.reason)
    with mock.patch.object(stops, "classify", return_value=stop), \
            mock.patch.object(stops, "load_stops", return_value=stored or {}), \
            mock.patch.object(status, "awaits_answer", return_value=False):
        return status.item_state(REC, {agent["id"]: agent})


class StoppedItemTest(unittest.TestCase):
    def test_limit_with_known_time(self):
        text, done = state_for(stops.Stop("limit", time.time(), time.time() + 600))
        self.assertFalse(done)
        self.assertTrue(text.startswith("parou no limite de uso, retoma as "))

    def test_limit_without_time(self):
        self.assertEqual(state_for(stops.Stop("limit")), ("parou no limite de uso, retoma sozinho", False))

    def test_simple_stop_kinds(self):
        cases = {
            "error": "parou por erro, retoma sozinho",
            "cut": "interrompida, retoma sozinho",
            "thrashing": "contexto cheio, retoma sozinho",
            "user_stopped": "parada por voce, nao terminou",
            "displaced": "nao terminou, a sessao foi trocada",
        }
        for kind, label in cases.items():
            self.assertEqual(state_for(stops.Stop(kind)), (label, False), kind)

    def test_stored_gave_up_shows_reason(self):
        stored = {"abc123": {"kind": "error", "gave_up": True, "reason": "boom"}}
        self.assertEqual(state_for(stops.Stop("error"), stored=stored), ("parou sem terminar: boom", False))

    def test_finished_and_running_keep_today_text(self):
        self.assertEqual(state_for(stops.Stop("finished")), ("concluida, aguarda voce", True))
        busy = dict(AGENT, state="working", status="busy")
        self.assertEqual(state_for(stops.Stop("running"), busy), ("rodando", False))


class StopTextTest(unittest.TestCase):
    def test_stored_entry_is_passed_to_classify_during_the_window(self):
        stored = {"kind": "cut", "attempts": 1, "gave_up": False, "last_resume": 1_700_000_000.0}
        with mock.patch.object(stops, "load_stops", return_value={"abc123": stored}), \
                mock.patch.object(stops, "classify", return_value=stops.Stop("cut", 0.0)) as classify:
            status.stop_text(REC, AGENT)
        self.assertEqual(classify.call_args.args[3], stored)


class MissingAndBusyTest(unittest.TestCase):
    def test_missing_agent_with_own_limit_is_not_complete(self):
        with mock.patch.object(stops, "classify", return_value=stops.Stop("limit", time.time())), \
                mock.patch.object(stops, "load_stops", return_value={}):
            self.assertEqual(status.item_state(REC, {}), ("parou no limite de uso, retoma sozinho", False))

    def test_missing_agent_without_transcript_is_closed(self):
        with mock.patch.object(stops, "classify", return_value=stops.Stop("unknown", 0.0)), \
                mock.patch.object(stops, "load_stops", return_value={}):
            self.assertEqual(status.item_state(REC, {}), ("encerrada", True))

    def test_busy_finished_child_with_leftover_shell_is_done(self):
        busy = {"id": "abc123", "state": "working", "status": "busy"}
        self.assertEqual(state_for(stops.Stop("finished", 0.0), busy), ("concluida", True))

    def test_really_running_child_keeps_the_original_text(self):
        busy = {"id": "abc123", "state": "working", "status": "busy"}
        self.assertEqual(state_for(stops.Stop("running", 0.0), busy), (status.STATE_LABELS.get("working", "working"), False))

class HorizonLabelTest(unittest.TestCase):
    NOW = 1_800_000_000.0

    def label(self, stop, stored=None):
        with mock.patch.object(status.time, "time", return_value=self.NOW):
            return state_for(stop, stored={REC["id"]: stored} if stored else None)

    def test_cut_inside_horizon_keeps_auto_resume_label(self):
        self.assertEqual(self.label(stops.Stop("cut", self.NOW - stops.STALE_S + 60))[0], "interrompida, retoma sozinho")

    def test_cut_past_horizon_says_not_finished(self):
        self.assertEqual(self.label(stops.Stop("cut", self.NOW - stops.STALE_S - 60))[0], "interrompida, nao terminou")

    def test_error_past_horizon_uses_later_last_resume(self):
        stored = {"last_resume": self.NOW - 60}
        self.assertEqual(self.label(stops.Stop("error", self.NOW - stops.STALE_S - 600), stored)[0], "parou por erro, retoma sozinho")
        stored = {"last_resume": self.NOW - stops.STALE_S - 60}
        self.assertEqual(self.label(stops.Stop("error", self.NOW - stops.STALE_S - 600), stored)[0], "parou por erro, nao terminou")

    def test_thrashing_past_horizon(self):
        self.assertEqual(self.label(stops.Stop("thrashing", self.NOW - stops.STALE_S - 60))[0], "contexto cheio, nao terminou")

    def test_limit_known_reset_measured_from_reset(self):
        inside = stops.Stop("limit", self.NOW - 10, self.NOW - stops.STALE_S + 60)
        past = stops.Stop("limit", self.NOW - 10, self.NOW - stops.STALE_S - 60)
        self.assertEqual(self.label(inside)[0], "parou no limite de uso, retoma as " + time.strftime("%H:%M", time.localtime(inside.resume_at)))
        self.assertEqual(self.label(past)[0], "parou no limite de uso, nao terminou")

    def test_limit_unknown_reset_past_horizon(self):
        self.assertEqual(self.label(stops.Stop("limit", self.NOW - stops.STALE_S - 60))[0], "parou no limite de uso, nao terminou")

if __name__ == "__main__":
    unittest.main()
