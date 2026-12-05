"""记忆主权 MSM：访问分级、跨 AI 限制、删除申请不直接执行（说明书 7 节）。"""
from __future__ import annotations

import unittest

from tests.helpers import SystemHarness


class MSMTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.elysia = self.harness.elysia

    def tearDown(self) -> None:
        self.harness.close()

    def test_user_gets_content_level_for_surface_memory(self) -> None:
        memory = self.harness.write_memory("我喜欢在雨天读书")
        result = self.elysia.request_memory_access(
            "user", [memory.id], requester_kind="user", requested_level="A2"
        )
        self.assertIn(result["decision"], {"allow", "partial"})
        self.assertEqual(result["granted_level"], "A2")
        self.assertTrue(result["items"][0].get("content"))

    def test_external_ai_only_gets_summary(self) -> None:
        memory = self.harness.write_memory("我喜欢在雨天读书")
        result = self.elysia.request_memory_access(
            "other-ai", [memory.id], requester_kind="ai", requested_level="A2"
        )
        self.assertEqual(result["granted_level"], "A1")
        self.assertNotIn("content", result["items"][0])

    def test_protected_memory_is_downgraded(self) -> None:
        memory = self.harness.write_memory("一段受保护的私人经历")
        self.harness.system.memory.grant_protection(
            memory.id, "protected", authorized_by="elysia"
        )
        result = self.elysia.request_memory_access(
            "user", [memory.id], requester_kind="user", requested_level="A2"
        )
        self.assertEqual(result["granted_level"], "A1")
        self.assertEqual(result["items"][0]["summary"], "存在一条用户记忆")
        self.assertNotIn("content", result["items"][0])

    def test_dream_memory_is_refused(self) -> None:
        memory = self.harness.write_memory(
            "梦境记录：海边的旧灯塔", source_type="DREAM", privacy_level="D2"
        )
        result = self.elysia.request_memory_access(
            "user", [memory.id], requester_kind="user", requested_level="A2"
        )
        self.assertIn(result["decision"], {"refuse", "deny"})
        self.assertIsNone(result["granted_level"])
        self.assertEqual(result["items"], [])

    def test_deletion_request_does_not_delete_immediately(self) -> None:
        memory = self.harness.write_memory("一段可以讨论删除的记忆")
        request = self.elysia.request_memory_deletion(memory.id, "希望忘记")
        self.assertEqual(request["status"], "PENDING_SUBJECT")
        # 申请阶段记忆仍然存在
        self.assertEqual(
            self.harness.system.memory.get(memory.id).id, memory.id
        )

        decision = self.elysia.decide_memory_deletion(memory.id, "keep", "仍然重要")
        self.assertFalse(decision["deleted"])
        self.assertTrue(decision["kept"])

    def test_subject_can_fully_delete_normal_memory(self) -> None:
        memory = self.harness.write_memory("一段由主体决定删除的记忆")
        decision = self.elysia.decide_memory_deletion(
            memory.id, "full_delete", "主体确认删除"
        )
        self.assertTrue(decision["deleted"])
        with self.assertRaises(KeyError):
            self.harness.system.memory.get(memory.id)

    def test_unknown_memory_refused(self) -> None:
        result = self.elysia.request_memory_access(
            "user", ["mem_not_exist"], requester_kind="user"
        )
        self.assertIn(result["decision"], {"refuse", "deny"})
        self.assertEqual(result["items"], [])


if __name__ == "__main__":
    unittest.main()
