"""权限令牌与 ETLT 紧急令牌约束（说明书 7.4、10 节）。"""
from __future__ import annotations

import unittest
from concurrent.futures import ThreadPoolExecutor

from permissions.permission_manager import ETLTManager, PermissionDenied
from tests.helpers import SystemHarness


class PermissionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.permissions = self.harness.system.permissions
        self.etlt = ETLTManager(self.permissions)

    def tearDown(self) -> None:
        self.harness.close()

    def test_normal_token_is_valid(self) -> None:
        token = self.permissions.issue(
            "user", "memory:read", ttl_seconds=60, max_uses=1
        )
        ok, reason, _ = self.permissions.validate(
            token.token_id, "memory:read", consume=True
        )
        self.assertTrue(ok)
        self.assertEqual(reason, "ok")

        # 次数耗尽后失效
        ok_again, reason_again, _ = self.permissions.validate(
            token.token_id, "memory:read", consume=True
        )
        self.assertFalse(ok_again)
        self.assertIn("次数", reason_again)

    def test_single_use_token_is_consumed_once_under_concurrency(self) -> None:
        token = self.permissions.issue(
            "user", "memory:read", ttl_seconds=60, max_uses=1
        )
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(
                lambda _: self.permissions.validate(
                    token.token_id, "memory:read", consume=True
                )[0],
                range(8),
            ))
        self.assertEqual(sum(results), 1)
        self.assertEqual(self.permissions.get(token.token_id).uses, 1)

    def test_scope_must_cover_required(self) -> None:
        token = self.permissions.issue("user", "memory:read", ttl_seconds=60)
        ok, reason, _ = self.permissions.validate(token.token_id, "memory:delete")
        self.assertFalse(ok)
        self.assertIn("范围", reason)

    def test_revoked_token_is_rejected(self) -> None:
        token = self.permissions.issue("user", "memory:read", ttl_seconds=60)
        self.permissions.revoke(token.token_id, "测试撤销")
        ok, reason, _ = self.permissions.validate(token.token_id)
        self.assertFalse(ok)
        self.assertIn("撤销", reason)

    def test_expired_token_is_rejected(self) -> None:
        token = self.permissions.issue("user", "memory:read", ttl_seconds=60)
        self.harness.db.execute(
            "UPDATE permission_tokens SET expires_at = '2000-01-01T00:00:00+00:00' "
            "WHERE token_id = ?",
            (token.token_id,),
        )
        ok, reason, _ = self.permissions.validate(token.token_id)
        self.assertFalse(ok)
        self.assertIn("过期", reason)

    def test_etlt_requires_guardian_ack(self) -> None:
        with self.assertRaises(PermissionDenied):
            self.etlt.issue("user", "memory:read", reason="紧急情况")

    def test_etlt_cannot_get_unlimited_memory(self) -> None:
        with self.assertRaises(PermissionDenied):
            self.etlt.issue(
                "user", "memory:all", reason="紧急情况", guardian_ack=True
            )
        with self.assertRaises(PermissionDenied):
            self.etlt.issue(
                "user", "memory:delete", reason="紧急情况", guardian_ack=True
            )

    def test_etlt_is_time_limited(self) -> None:
        token = self.etlt.issue(
            "user", "memory:read", ttl_seconds=10_000,
            reason="火灾报警需要临时读取", guardian_ack=True,
        )
        self.assertTrue(token.emergency)
        self.assertEqual(token.level, "A3")
        from core.utils import parse_iso

        ttl = (parse_iso(token.expires_at) - parse_iso(token.issued_at)).total_seconds()
        self.assertLessEqual(ttl, 3600)


if __name__ == "__main__":
    unittest.main()
