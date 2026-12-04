import unittest
from unittest.mock import patch

from core.utils import hash_payload
from blackbox.event_chain import compute_event_hash
from tests.helpers import SystemHarness


class AuditNumericRiskTests(unittest.TestCase):
    def setUp(self):
        self.harness = SystemHarness()
        self.addCleanup(self.harness.close)
        self.blackbox = self.harness.system.blackbox

    def test_learning_gap_keeps_audit_valid(self):
        self.harness.system.learning.enqueue("合成知识缺口", reason="test", source="dialogue_uncertainty")
        self.assertTrue(self.blackbox.verify_integrity()["content_verified"])

    def test_existing_numeric_hash_is_verified_without_rewriting_original(self):
        def legacy_hash(content):
            return hash_payload({**content, "risk": 0.1})

        with patch("blackbox.blackbox_manager.hash_payload", side_effect=legacy_hash):
            event_id = self.blackbox.record("curiosity_enqueued", "learning", "测试", risk=0.1)
        row = self.harness.db.query_one(
            "SELECT payload_hash, event_hash FROM blackbox_events WHERE event_id = ?", (event_id,),
        )
        self.assertTrue(self.blackbox.verify_integrity()["content_verified"])
        self.assertEqual(tuple(row), tuple(self.harness.db.query_one(
            "SELECT payload_hash, event_hash FROM blackbox_events WHERE event_id = ?", (event_id,),
        )))
        self.harness.db.execute("UPDATE blackbox_events SET risk = ? WHERE event_id = ?", ("0.2", event_id))
        self.assertFalse(self.blackbox.verify_integrity()["ok"])

    def test_legacy_encrypted_event_accepts_original_numeric_risk(self):
        payload = {"source": "dialogue_uncertainty"}
        event_id = self.blackbox.record("curiosity_enqueued", "learning", "旧格式", risk=0.1, payload=payload)
        row = self.harness.db.query_one("SELECT * FROM blackbox_events WHERE event_id = ?", (event_id,))
        payload_hash = hash_payload({
            "summary": "旧格式", "decision": None, "risk": 0.1,
            "evidence_refs": [], "result": None, "payload": payload,
        })
        event_hash = compute_event_hash(
            row["prev_hash"], event_id, row["event_type"], row["actor"],
            payload_hash, row["created_at"], row["rule_version"],
        )
        self.harness.db.execute(
            "UPDATE blackbox_events SET payload_hash = ?, event_hash = ? WHERE event_id = ?",
            (payload_hash, event_hash, event_id),
        )
        self.assertTrue(self.blackbox.verify_integrity()["content_verified"])
        self.harness.db.execute("UPDATE blackbox_events SET risk = '0.10' WHERE event_id = ?", (event_id,))
        self.assertFalse(self.blackbox.verify_integrity()["ok"])
