"""Tests for the room send (only to the room's parent session, never a broadcast) and the batch job of the office viewer, with a mock sender."""
import contextlib
import os
import sys
import time
import types
import unittest
from datetime import datetime
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    import slots  # noqa: F401,E402  (scripts/slots.py may still be in progress; the gate is patched below anyway)
except ImportError:
    slots = types.ModuleType("slots")
    slots.free_slots = lambda agents, records, now=None, limit=None: 0
    slots.note_launch = lambda session_id: None
    slots.launch_lock = contextlib.nullcontext
    slots.load_live_agents = lambda: {}
    slots.load_records = lambda: []
    sys.modules["slots"] = slots

from office.model import Worker  # noqa: E402
from office import notice  # noqa: E402
from office.office import DEFERRED_RETRY_S, Office  # noqa: E402


def make(wid, state="done", session="abc", attachable=False, parent="p1"):
    return Worker(id=wid, session_id=session, name="n", title=f"Split {wid}", item_label="1", group="g", index=1,
                  cwd="/work", started_ms=0.0, state=state, parent=parent, attachable=attachable)


class RoomSendTest(unittest.TestCase):
    def office(self, workers, code=0, output=""):
        sender = mock.Mock(return_value=(code, output))
        isolate_stops(self)
        patch = mock.patch("office.office.full_session_id", side_effect=lambda value: value)  # no real transcripts
        patch.start()
        self.addCleanup(patch.stop)
        agents = mock.patch("office.office.load_agents_once", return_value=[])  # no real agent registry
        agents.start()
        self.addCleanup(agents.stop)
        # no real RAM reading, live registry or dispatch records: the batch must not depend on the machine
        for name, value in (("load_live_agents", []), ("free_slots", 5), ("load_records", [])):
            patch = mock.patch(f"office.office.{name}", return_value=value)
            patch.start()
            self.addCleanup(patch.stop)
        office = Office(200, 60, sender=sender)
        office.mode = "room"
        office.door_key = "p1"
        office.set_workers(workers)
        office.composer.focus()
        office.composer.insert("oi a todos")
        return office, sender

    def run_submit(self, office):
        office.submit()
        for _ in range(500):
            if not office.inflight:
                break
            time.sleep(0.01)
        office.drain()

    def test_room_message_goes_only_to_the_parent_session(self):
        office, sender = self.office([make("a"), make("b", state="working"), make("c", state="waiting"), make("d")])
        self.assertTrue(office._destination().startswith("Para: sessao da sala"))
        with mock.patch("office.office.subprocess.run") as run:
            self.run_submit(office)
        run.assert_not_called()  # no item of the room is stopped or resumed
        self.assertEqual(sender.call_count, 1)
        argv = sender.call_args.args[0]
        self.assertEqual(argv[:4], ["claude", "--bg", "--resume", "p1"])
        self.assertTrue(argv[4].endswith("oi a todos"))

    def test_registered_idle_parent_is_stopped_before_resume(self):
        office, sender = self.office([make("a")])
        agents = [{"id": "p1short", "sessionId": "p1", "state": "blocked"}]
        with mock.patch("office.office.load_agents_once", return_value=agents), \
                mock.patch("office.office.subprocess.run") as run:
            self.run_submit(office)
        self.assertEqual(run.call_args.args[0], ["claude", "stop", "p1short"])
        self.assertEqual(sender.call_count, 1)

    def test_running_parent_refuses_instead_of_copying(self):
        office, sender = self.office([make("a")])
        agents = [{"id": "p1short", "sessionId": "p1", "state": "working"}]
        with mock.patch("office.office.load_agents_once", return_value=agents), \
                mock.patch.object(office, "notify") as notify:
            self.run_submit(office)
        self.assertEqual(sender.call_count, 0)
        notify.assert_called_with("A sessao da sala esta rodando: envie quando ela parar")
        self.assertEqual(office.composer.text, "oi a todos")

    def test_batch_shape_is_generic(self):
        office, _ = self.office([make("a")])
        job = {"kind": "room", "batch": True, "draft": None, "prompt": "x", "total": 1,
               "counts": {"busy": 0, "waiting": 0, "no_session": 0},
               "targets": [{"worker_id": "a", "session_id": "abc", "cwd": "/work", "attachable": False, "title": "t"}]}
        office._run_batch(job)
        _, ok, _ = office.results.get_nowait()
        self.assertTrue(ok)
        self.assertEqual(job["outcomes"][0]["ok"], True)

    def test_failed_send_restores_draft(self):
        office, _ = self.office([make("a")], code=1)
        self.run_submit(office)
        self.assertEqual(office.composer.text, "oi a todos")


class NoticeTest(unittest.TestCase):
    def office(self, cols=200, rows=60, workers=()):
        isolate_stops(self)
        patch = mock.patch("office.office.full_session_id", side_effect=lambda value: value)  # no real transcripts
        patch.start()
        self.addCleanup(patch.stop)
        office = Office(cols, rows, sender=mock.Mock(return_value=(0, "")))
        office.workers = list(workers)
        return office

    def test_limit_text_plural_and_known_reset(self):
        reset = now_ms() + HOUR
        workers = [limited(f"w{i}", reset=reset) for i in range(3)]
        plate, lines = notice.limit_content(workers)
        when = datetime.fromtimestamp(reset / 1000).strftime("%H:%M")
        self.assertEqual(plate, "Limite de uso")
        self.assertEqual(lines, ("3 sessões pararam no limite de 5 horas", f"Libera às {when}. Continuo sozinho quando você voltar."))

    def test_limit_text_singular_and_unknown_reset(self):
        plate, lines = notice.limit_content([limited("a", limit="weekly")])
        self.assertEqual(lines[0], "1 sessão parou no limite semanal")
        self.assertEqual(lines[1], "Libera em breve. Continuo sozinho quando você voltar.")

    def test_limit_text_mixed_kinds_uses_most_common(self):
        workers = [limited("a", limit="session"), limited("b", limit="weekly"), limited("c", limit="session")]
        self.assertEqual(notice.limit_content(workers)[1][0], "3 sessões pararam no limite da sessão")

    def test_resume_text_with_and_without_failures(self):
        self.assertEqual(notice.resume_content(2, 0), ("Limite liberado", ("Continuando 2 sessões",)))
        self.assertEqual(notice.resume_content(1, 2), ("Limite liberado", ("Continuando 1 sessão", "2 não puderam continuar")))
        self.assertEqual(notice.resume_content(0, 1), ("Limite liberado", ("1 não pôde continuar",)))
        self.assertIsNone(notice.resume_content(0, 0))

    def test_new_limit_key_shows_once(self):
        worker = limited("a", reset=now_ms() + HOUR)
        office = self.office()
        office.workers = [worker]
        office._announce_limits()
        self.assertTrue(office.notice.visible(office.tick))
        office.notice.close()
        office._announce_limits()  # same key again: stays hidden.
        self.assertFalse(office.notice.visible(office.tick))

    def test_first_load_with_limited_worker_shows(self):
        worker = limited("a", reset=now_ms() + HOUR)
        office = self.office()
        office.set_workers([worker])
        self.assertTrue(office.notice.visible(office.tick))

    def test_auto_hide_after_tick_budget(self):
        office = self.office()
        office.notice.show("Limite de uso", ("x",), office.tick)
        office.tick += notice.SHOW_TICKS - 1
        self.assertTrue(office.notice.visible(office.tick))
        office.tick += 1
        self.assertFalse(office.notice.visible(office.tick))

    def test_esc_closes_only_when_composer_not_focused(self):
        import claude_office
        office = self.office()
        office.notice.show("Limite de uso", ("x",), office.tick)
        office.composer.focus()
        claude_office.handle_key(office, "\x1b")
        self.assertTrue(office.notice.visible(office.tick))  # the field keeps Esc.
        office.composer.blur()
        claude_office.handle_key(office, "\x1b")
        self.assertFalse(office.notice.visible(office.tick))

    def test_click_inside_closes_and_does_not_select(self):
        import claude_office
        office = self.office()
        office.notice.show("Limite de uso", ("x",), office.tick)
        placed = office.notice_place()
        with mock.patch.object(office, "click") as click:
            claude_office.handle_key(office, f"\x1b[<0;{placed.col + 2};{placed.top + 2}M")
            claude_office.handle_key(office, f"\x1b[<0;{placed.col + 2};{placed.top + 2}m")
        click.assert_not_called()
        self.assertFalse(office.notice.visible(office.tick))

    def test_render_fits_frame_at_two_sizes(self):
        for cols, rows in ((200, 60), (80, 24)):
            office = self.office(cols, rows)
            office.notice.show("Limite liberado", ("Continuando 3 sessões", "1 não pôde continuar"), office.tick)
            frame = office.render()
            self.assertEqual((frame.cols, frame.nrows), (cols, rows))
            placed = office.notice_place()
            self.assertIsNotNone(placed)
            self.assertLessEqual(placed.col + placed.width, cols)
            self.assertGreaterEqual(placed.top, 0)
            self.assertLessEqual(placed.top + placed.rows, rows)

    def test_hidden_when_viewer_too_small(self):
        office = self.office(30, 12)
        office.notice.show("Limite liberado", ("Continuando 1 sessão",), office.tick)
        self.assertIsNone(office.notice_place())
        office.render()


RESUME_PROMPT = "Continue de onde parou: o limite de uso foi liberado."
HOUR = 3600 * 1000


def now_ms() -> float:
    return time.time() * 1000


def limited(wid, limit="5-hour", at=None, reset=0.0, state="done", session="abc"):
    worker = make(wid, state=state, session=session)
    worker.limit = limit
    worker.limit_at_ms = now_ms() - HOUR if at is None else at
    worker.limit_reset_ms = reset
    return worker


class FakeSlots:
    """Stands in for scripts/slots.py: each launch takes one free slot."""

    def __init__(self, free: int, known: bool = True):
        self.free = free
        self.known = known

    def free_slots(self, agents, records, now=None, limit=None) -> int:
        return self.free

    def note_launch(self, session_id: str) -> None:
        self.free -= 1

    def load_live_agents(self):
        return {} if self.known else None


def isolate_stops(testcase) -> None:
    """Keep the resume bookkeeping of the office out of the real stops file, so tests do not depend on past runs."""
    for name in ("record_resume", "load_stops"):
        patcher = mock.patch(f"office.office.stops.{name}", return_value={})
        patcher.start()
        testcase.addCleanup(patcher.stop)


def patch_gate(testcase, free: int = 99, known: bool = True) -> FakeSlots:
    fake = FakeSlots(free, known)
    patches = {"free_slots": fake.free_slots, "note_launch": fake.note_launch, "load_live_agents": fake.load_live_agents,
               "load_records": lambda: [], "launch_lock": contextlib.nullcontext}
    for name, new in patches.items():
        patcher = mock.patch(f"office.office.{name}", new=new)
        patcher.start()
        testcase.addCleanup(patcher.stop)
    return fake


class LimitResumeTest(unittest.TestCase):
    def office(self, workers=(), code=0, demo=False):
        sender = mock.Mock(return_value=(code, ""))
        isolate_stops(self)
        patch = mock.patch("office.office.full_session_id", side_effect=lambda value: value)  # no real transcripts
        patch.start()
        self.addCleanup(patch.stop)
        patch_gate(self)  # no real RAM registry or state file
        office = Office(200, 60, sender=sender, demo=demo)
        office.workers = list(workers)  # direct, so the first-set_workers trigger stays out of these tests.
        return office, sender

    def drain_batch(self, office):
        item = office.results.get(timeout=5)  # the batch thread reports here; put it back for drain().
        office.results.put(item)
        office.drain()

    def test_reset_passed_is_due_and_not_passed_is_not(self):
        due = limited("a", reset=now_ms() - 60_000)
        later = limited("b", reset=now_ms() + HOUR)
        office, _ = self.office([due, later])
        self.assertEqual([w.id for w in office._resume_due(now_ms())], ["a"])

    def test_unknown_reset_waits_fifteen_minutes(self):
        early = limited("a", at=now_ms() - 10 * 60_000)
        late = limited("b", at=now_ms() - 20 * 60_000)
        office, _ = self.office([early, late])
        self.assertEqual([w.id for w in office._resume_due(now_ms())], ["b"])

    def test_recency_is_24_hours_or_8_days_for_weekly(self):
        old = limited("a", at=now_ms() - 25 * HOUR)
        weekly = limited("b", limit="weekly", at=now_ms() - 25 * HOUR)
        too_old = limited("c", limit="weekly", at=now_ms() - 9 * 24 * HOUR)
        office, _ = self.office([old, weekly, too_old])
        self.assertEqual([w.id for w in office.limited_workers()], ["b"])

    def test_resumed_key_and_busy_or_waiting_are_excluded(self):
        done = limited("a", reset=now_ms() - 1)
        busy = limited("b", reset=now_ms() - 1, state="working")
        waiting = limited("c", reset=now_ms() - 1, state="waiting")
        office, _ = self.office([done, busy, waiting])
        office.resumed.add((done.id, done.limit_at_ms))
        self.assertEqual(office._resume_due(now_ms()), [])

    def test_user_active_sends_one_batch_with_exact_argv(self):
        worker = limited("a", reset=now_ms() - 1)
        office, sender = self.office([worker])
        office.user_active()
        self.drain_batch(office)
        sender.assert_called_once_with(["claude", "--bg", "--resume", "abc", RESUME_PROMPT], "/work")
        self.assertEqual(office.last_resume, (1, 0))

    def test_user_active_does_nothing_in_demo_or_while_inflight(self):
        worker = limited("a", reset=now_ms() - 1)
        office, sender = self.office([worker], demo=True)
        office.user_active()
        self.assertFalse(sender.called)
        office.demo = False
        office.inflight = True
        office.user_active()
        self.assertFalse(sender.called)

    def test_failed_outcome_leaves_resumed_so_it_retries(self):
        worker = limited("a", reset=now_ms() - 1)
        office, sender = self.office([worker], code=1)
        office.user_active()
        self.drain_batch(office)
        self.assertNotIn((worker.id, worker.limit_at_ms), office.resumed)
        self.assertEqual(office.last_resume, (0, 1))
        sender.return_value = (0, "")
        office.user_active()
        self.drain_batch(office)
        self.assertEqual(sender.call_count, 2)

    def test_screen_change_triggers_user_active(self):
        worker = limited("a", reset=now_ms() - 1)
        office, sender = self.office([worker])
        office._go("p1")
        self.drain_batch(office)
        self.assertEqual(sender.call_count, 1)

    def test_first_non_empty_set_workers_triggers_user_active(self):
        worker = limited("a", reset=now_ms() - 1)
        office, sender = self.office([])
        office.set_workers([worker])
        self.drain_batch(office)
        self.assertEqual(sender.call_count, 1)


class SlotGateTest(unittest.TestCase):
    def office(self, count=5, free=2, known=True):
        isolate_stops(self)
        patch = mock.patch("office.office.full_session_id", side_effect=lambda value: value)  # no real transcripts
        patch.start()
        self.addCleanup(patch.stop)
        fake = patch_gate(self, free, known)
        sender = mock.Mock(return_value=(0, ""))
        office = Office(200, 60, sender=sender)
        office.workers = [limited(f"w{i}", reset=now_ms() - 1, session=f"s{i}") for i in range(count)]
        office.notify = mock.Mock()
        return office, sender, fake

    def drain_batch(self, office):
        item = office.results.get(timeout=5)
        office.results.put(item)
        office.drain()

    def sent_ids(self, sender):
        return [c.args[0][3] for c in sender.call_args_list]

    def test_five_targets_two_slots_send_two_and_defer_three(self):
        office, sender, _ = self.office(count=5, free=2)
        office.user_active()
        self.drain_batch(office)
        self.assertEqual(sender.call_count, 2)
        self.assertEqual(len(office.deferred), 3)
        self.assertEqual(office.last_resume, (2, 0))
        office.notify.assert_called_with("3 na fila, esperando memoria")

    def test_deferred_go_out_once_each_when_slots_free(self):
        office, sender, fake = self.office(count=5, free=2)
        office.user_active()
        self.drain_batch(office)
        fake.free = 5
        office._start_retry()
        self.drain_batch(office)
        self.assertEqual(sender.call_count, 5)
        self.assertEqual(len(set(self.sent_ids(sender))), 5)  # nothing sent twice
        self.assertEqual(office.deferred, [])
        office.user_active()  # resumed keys keep the batch from picking them up again
        self.assertEqual(sender.call_count, 5)

    def test_retry_without_free_slot_keeps_targets_queued(self):
        office, sender, fake = self.office(count=5, free=2)
        office.user_active()
        self.drain_batch(office)
        fake.free = 0
        office._start_retry()
        self.drain_batch(office)
        self.assertEqual(sender.call_count, 2)
        self.assertEqual(len(office.deferred), 3)  # no duplicate deferral

    def test_agents_none_defers_all(self):
        office, sender, _ = self.office(count=5, free=2, known=False)
        office.user_active()
        self.drain_batch(office)
        sender.assert_not_called()
        self.assertEqual(len(office.deferred), 5)
        self.assertEqual(office.last_resume, (0, 0))
        office.notify.assert_called_with("5 na fila, esperando memoria")

    def test_inflight_is_released_with_deferred_pending(self):
        office, _, _ = self.office(count=5, free=2)
        office.user_active()
        self.drain_batch(office)
        self.assertFalse(office.inflight)
        self.assertEqual(len(office.deferred), 3)

    def test_busy_target_on_retry_is_dropped(self):
        office, sender, fake = self.office(count=5, free=2)
        office.user_active()
        self.drain_batch(office)
        for worker in office.workers:
            if worker.id in {item["target"]["worker_id"] for item in office.deferred}:
                worker.state = "working"
                break
        fake.free = 5
        office._start_retry()
        self.drain_batch(office)
        self.assertEqual(sender.call_count, 4)
        self.assertEqual(office.deferred, [])

    def test_target_skipped_in_first_batch_leaves_resumed(self):
        office, sender, _ = self.office(count=5, free=5)
        first = office.workers[0]
        key = (first.id, first.limit_at_ms)
        with mock.patch.object(office, "_busy", side_effect=lambda wid: wid == first.id):
            office.user_active()
            self.drain_batch(office)
        self.assertEqual(sender.call_count, 4)
        self.assertNotIn(key, office.resumed)
        self.assertEqual(office.last_resume, (4, 0))

    def test_target_skipped_on_retry_leaves_resumed(self):
        office, sender, fake = self.office(count=5, free=2)
        office.user_active()
        self.drain_batch(office)
        target_id = office.deferred[0]["target"]["worker_id"]
        worker = next(w for w in office.workers if w.id == target_id)
        key = (worker.id, worker.limit_at_ms)
        self.assertIn(key, office.resumed)  # deferred keys stay reserved while waiting
        fake.free = 5
        with mock.patch.object(office, "_busy", side_effect=lambda wid: wid == target_id):
            office._start_retry()
            self.drain_batch(office)
        self.assertNotIn(key, office.resumed)
        self.assertEqual(office.deferred, [])

    def test_step_starts_retry_after_deferred_retry_interval(self):
        office, _, _ = self.office(count=5, free=2)
        office.user_active()
        self.drain_batch(office)
        office.demo = False
        office.workers = []  # no scene actors needed: only the retry trigger is under test
        office._deferred_at = 100.0
        with mock.patch.object(office, "_start_retry") as start, \
                mock.patch("office.office.time.monotonic", return_value=100.0 + DEFERRED_RETRY_S - 1):
            office.step()
        start.assert_not_called()
        with mock.patch.object(office, "_start_retry") as start, \
                mock.patch("office.office.time.monotonic", return_value=100.0 + DEFERRED_RETRY_S):
            office.step()
        start.assert_called_once()


class FocusKeysTest(unittest.TestCase):
    def test_focus_tokens_are_single_keys(self):
        import claude_office
        self.assertEqual(claude_office.keys_of("\x1b[I"), ["\x1b[I"])
        self.assertEqual(claude_office.keys_of("a\x1b[Ob"), ["a", "\x1b[O", "b"])

    def test_cut_focus_token_stays_pending(self):
        import claude_office
        keys = claude_office.keys_of("\x1b[")
        self.assertTrue(claude_office.PARTIAL.fullmatch(keys[-1]))


if __name__ == "__main__":
    unittest.main()
