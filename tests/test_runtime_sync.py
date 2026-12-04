"""多设备同步的一致性优先策略（说明书 11、26 节）。"""
from __future__ import annotations

import unittest
from threading import Event, Thread

from tests.helpers import SystemHarness


class SyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.sync = self.harness.system.runtime.sync

    def tearDown(self) -> None:
        self.harness.close()

    def test_first_state_is_accepted(self) -> None:
        result = self.sync.submit("conversation_state", "device-A", 1, "state-A")
        self.assertEqual(result["status"], "accepted")

    def test_identical_content_is_noop(self) -> None:
        self.sync.submit("conversation_state", "device-A", 1, "state-A")
        result = self.sync.submit("conversation_state", "device-B", 2, "state-A")
        self.assertEqual(result["status"], "noop")

    def test_divergent_state_creates_conflict_and_pauses_writes(self) -> None:
        self.sync.submit("conversation_state", "device-A", 1, "state-A")
        result = self.sync.submit("conversation_state", "device-B", 1, "state-B")
        self.assertEqual(result["status"], "conflict")
        self.assertTrue(self.sync.important_writes_paused)
        self.assertTrue(self.harness.system.subject.state.important_writes_paused)
        self.assertTrue(self.sync.conflicts())

    def test_conflict_requires_explicit_resolution(self) -> None:
        self.sync.submit("conversation_state", "device-A", 1, "state-A")
        conflict = self.sync.submit("conversation_state", "device-B", 1, "state-B")
        resolved = self.sync.resolve(
            conflict["conflict_group"], conflict["sync_id"]
        )
        self.assertTrue(resolved["resolved"])
        self.assertFalse(self.sync.important_writes_paused)
        self.assertFalse(self.harness.system.subject.state.important_writes_paused)

    def test_resolving_one_conflict_keeps_writes_paused_until_all_are_resolved(self) -> None:
        self.sync.submit("state-A", "device-A", 1, "A1")
        first = self.sync.submit("state-A", "device-B", 1, "A2")
        self.sync.submit("state-B", "device-A", 1, "B1")
        second = self.sync.submit("state-B", "device-B", 1, "B2")

        self.sync.resolve(first["conflict_group"], first["sync_id"])
        self.assertTrue(self.sync.important_writes_paused)
        self.sync.resolve(second["conflict_group"], second["sync_id"])
        self.assertFalse(self.sync.important_writes_paused)

    def test_resolving_conflict_does_not_leave_ais_safe_mode(self) -> None:
        self.system = self.harness.system
        self.sync.submit("state-A", "device-A", 1, "A1")
        conflict = self.sync.submit("state-A", "device-B", 1, "A2")
        self.system.subject.update(important_writes_paused=True, safe_mode=True)
        self.sync.resolve(conflict["conflict_group"], conflict["sync_id"])
        self.assertTrue(self.sync.important_writes_paused)
        self.assertTrue(self.system.subject.state.safe_mode)

    def test_important_write_pause_has_one_source_of_truth(self) -> None:
        self.system = self.harness.system
        self.system.subject.update(important_writes_paused=True)
        self.assertTrue(self.sync.important_writes_paused)
        self.assertTrue(self.system.runtime.status()["important_writes_paused"])
        self.system.subject.update(important_writes_paused=False)
        self.assertFalse(self.sync.important_writes_paused)

    def test_pause_update_cannot_interleave_important_write_guard(self) -> None:
        subject = self.harness.system.subject
        entered = Event()
        release = Event()
        updater_started = Event()
        updater_done = Event()
        errors = []

        def important_write() -> None:
            try:
                with subject.important_write_guard() as allowed:
                    self.assertTrue(allowed)
                    entered.set()
                    release.wait(2)
            except Exception as exc:
                errors.append(exc)

        def pause() -> None:
            updater_started.set()
            subject.update(important_writes_paused=True)
            updater_done.set()

        writer = Thread(target=important_write)
        writer.start()
        self.assertTrue(entered.wait(2))
        updater = Thread(target=pause)
        updater.start()
        try:
            self.assertTrue(updater_started.wait(2))
            self.assertFalse(updater_done.wait(0.1))
        finally:
            release.set()
            writer.join(2)
            updater.join(2)
        self.assertFalse(writer.is_alive())
        self.assertFalse(updater.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(subject.state.important_writes_paused)

    def test_conflict_blocks_new_memory_writes_in_chat(self) -> None:
        self.sync.submit("conversation_state", "device-A", 1, "state-A")
        self.sync.submit("conversation_state", "device-B", 1, "state-B")
        before = self.harness.system.memory.stats()["total"]
        result = self.harness.elysia.chat("我叫凛，我喜欢在雨天读书。")
        self.assertTrue(
            any("重要写入已暂停" in note for note in result.get("notes", []))
        )
        self.assertEqual(self.harness.system.memory.stats()["total"], before)


if __name__ == "__main__":
    unittest.main()
