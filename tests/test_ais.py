"""AIS 主体完整性监控与受控变化（说明书 6.4、27 节）。"""
from __future__ import annotations

import unittest

from tests.helpers import SystemHarness


class AISTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.ais = self.harness.system.ais

    def tearDown(self) -> None:
        self.harness.close()

    def test_fresh_system_is_consistent(self) -> None:
        report = self.ais.verify()
        self.assertTrue(report["ok"])
        self.assertFalse(report["safe_mode"])

    def test_unconfirmed_memory_change_is_detected(self) -> None:
        self.harness.write_memory("绕过 AIS 基线确认写入的记忆")
        report = self.ais.verify()
        self.assertFalse(report["ok"])
        self.assertIn("memory_hash", report["mismatches"])
        # 普通记忆变化不属于身份/人格/状态级致命异常
        self.assertFalse(report["critical"])

    def test_confirm_after_change_restores_consistency(self) -> None:
        self.harness.write_memory("受控写入的记忆")
        self.ais.confirm_after_change("测试用受控写入")
        self.assertTrue(self.ais.verify()["ok"])

    def test_identity_tampering_triggers_safe_mode(self) -> None:
        import json

        row = self.harness.db.query_one(
            "SELECT identity_json FROM subject_identity WHERE subject_id = 'elysia'"
        )
        identity = json.loads(row["identity_json"])
        identity["name"] = "冒名者"
        self.harness.db.execute(
            "UPDATE subject_identity SET identity_json = ? WHERE subject_id = 'elysia'",
            (json.dumps(identity, ensure_ascii=False),),
        )
        report = self.ais.verify()
        self.assertFalse(report["ok"])
        self.assertTrue(report["critical"])
        self.assertTrue(report["safe_mode"])
        self.assertTrue(self.harness.system.subject.state.important_writes_paused)

    def test_conversation_write_keeps_ais_consistent(self) -> None:
        self.harness.elysia.chat("你好，我叫凛，我喜欢在雨天读书。")
        self.assertTrue(self.ais.verify()["ok"])


if __name__ == "__main__":
    unittest.main()
