"""黑匣哈希链、HMAC 检查点与读取权限（说明书 6 节）。"""
from __future__ import annotations

import unittest

from tests.helpers import SystemHarness


class BlackboxTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.blackbox = self.harness.system.blackbox

    def tearDown(self) -> None:
        self.harness.close()

    def test_initial_chain_is_valid(self) -> None:
        report = self.blackbox.verify_integrity()
        self.assertTrue(report["ok"])
        self.assertGreater(report["events"], 0)

    def test_chain_detects_payload_hash_tampering(self) -> None:
        self.blackbox.record(
            "test_event", actor="tester", summary="用于篡改测试的事件"
        )
        self.harness.db.execute(
            "UPDATE blackbox_events SET payload_hash = 'tampered' "
            "WHERE event_type = 'test_event'"
        )
        report = self.blackbox.verify_integrity()
        self.assertFalse(report["ok"])
        self.assertTrue(report["problems"])

    def test_chain_detects_prev_hash_tampering(self) -> None:
        self.blackbox.record("a", actor="tester", summary="事件 A")
        self.blackbox.record("b", actor="tester", summary="事件 B")
        self.harness.db.execute(
            "UPDATE blackbox_events SET prev_hash = 'broken' "
            "WHERE event_type = 'b'"
        )
        report = self.blackbox.verify_integrity()
        self.assertFalse(report["ok"])

    def test_checkpoint_signature_is_verified(self) -> None:
        for index in range(12):
            self.blackbox.record("tick", actor="tester", summary=f"事件 {index}")
        report = self.blackbox.verify_integrity()
        self.assertGreaterEqual(report["checkpoints"], 1)
        self.assertTrue(report["ok"])

    def test_read_requires_subject_approval(self) -> None:
        with self.assertRaises(PermissionError):
            self.blackbox.read_audit(approved_by="user", purpose="想看看")
        records = self.blackbox.read_audit(
            approved_by="elysia", purpose="主体自检"
        )
        self.assertTrue(any(row["event_type"] == "blackbox_read" for row in records))

    def test_redacted_summary_hides_payload(self) -> None:
        summary = self.blackbox.redacted_summary("elysia")
        self.assertIn("by_type", summary)
        self.assertNotIn("payload", str(summary.get("by_type", {})))


if __name__ == "__main__":
    unittest.main()
