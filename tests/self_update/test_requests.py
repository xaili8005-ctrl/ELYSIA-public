"""Self-update request validation, quota, and lifecycle tests."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from self_update.requests import UpdateRequestManager
from storage.database import Database
from tests.helpers import SystemHarness


class UpdateRequestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = Database(self.root / "requests.db")
        self.manager = UpdateRequestManager(self.db)

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def _payload(self, **overrides):
        payload = {
            "source": "CONVERSATION_CORRECTION",
            "title": "群聊回复更简洁",
            "reason": "减少重复提示",
            "evidence": ["conv-123"],
            "acceptance": "相同输入下回复更短，测试通过",
            "risk_level": "LOW",
        }
        payload.update(overrides)
        return payload

    def test_schema_contains_request_and_run_tables(self) -> None:
        tables = {
            row["name"]
            for row in self.db.query(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        self.assertIn("update_requests", tables)
        self.assertIn("update_runs", tables)
        request_columns = {
            row["name"] for row in self.db.execute("PRAGMA table_info(update_requests)")
        }
        run_columns = {
            row["name"] for row in self.db.execute("PRAGMA table_info(update_runs)")
        }
        self.assertTrue({
            "id", "created_at", "source", "title", "reason", "evidence",
            "acceptance", "risk_level", "status", "reject_reason",
        }.issubset(request_columns))
        self.assertTrue({
            "id", "request_id", "started_at", "finished_at", "branch_or_dir",
            "model_name", "patch_path", "test_result", "review_result",
            "report_path", "status",
        }.issubset(run_columns))

    def test_legacy_update_runs_gain_release_result_column(self) -> None:
        path = self.root / "legacy.db"
        connection = sqlite3.connect(path)
        try:
            connection.execute(
                """CREATE TABLE update_runs (
                    id TEXT PRIMARY KEY, request_id TEXT NOT NULL,
                    started_at TEXT NOT NULL, finished_at TEXT,
                    branch_or_dir TEXT, model_name TEXT, patch_path TEXT,
                    test_result TEXT, review_result TEXT, report_path TEXT,
                    status TEXT NOT NULL
                )"""
            )
            connection.commit()
        finally:
            connection.close()
        migrated = Database(path)
        try:
            columns = {
                row["name"] for row in migrated.execute("PRAGMA table_info(update_runs)")
            }
            self.assertIn("release_result", columns)
        finally:
            migrated.close()

    def test_create_stores_only_evidence_ids(self) -> None:
        request = self.manager.create(**self._payload())
        self.assertEqual(request["status"], "QUEUED")
        self.assertEqual(json.loads(request["evidence"]), ["conv-123"])
        self.assertNotIn("对话原文", request["evidence"])
        self.assertEqual(self.manager.get(request["id"]), request)

    def test_missing_fields_are_rejected(self) -> None:
        for field in ("title", "reason", "evidence", "acceptance", "risk_level"):
            with self.subTest(field=field):
                payload = self._payload()
                payload[field] = ""
                with self.assertRaises(ValueError):
                    self.manager.create(**payload)
        self.assertEqual(self.manager.list(), [])

    def test_evidence_cannot_contain_dialogue_text(self) -> None:
        with self.assertRaisesRegex(ValueError, "对话 ID"):
            self.manager.create(**self._payload(evidence=["用户说我更喜欢诗歌"]))

    def test_daily_submission_limit_is_enforced(self) -> None:
        for index in range(3):
            self.manager.create(**self._payload(title=f"需求 {index}"))
        with self.assertRaisesRegex(ValueError, "上限 3"):
            self.manager.create(**self._payload(title="第四条"))
        self.assertEqual(len(self.manager.list()), 3)

    def test_state_transitions_are_guarded(self) -> None:
        request = self.manager.create(**self._payload())
        running = self.manager.transition(request["id"], "RUNNING")
        self.assertEqual(running["status"], "RUNNING")
        with self.assertRaises(ValueError):
            self.manager.transition(request["id"], "APPLIED")
        rejected = self.manager.transition(
            request["id"], "REJECTED", reject_reason="验收标准不清晰",
        )
        self.assertEqual(rejected["status"], "REJECTED")
        self.assertEqual(rejected["reject_reason"], "验收标准不清晰")
        with self.assertRaises(ValueError):
            self.manager.transition(request["id"], "RUNNING")

    def test_rejection_requires_reason(self) -> None:
        request = self.manager.create(**self._payload())
        with self.assertRaisesRegex(ValueError, "reject_reason"):
            self.manager.transition(request["id"], "REJECTED")

    def test_source_and_risk_aliases_are_normalized(self) -> None:
        request = self.manager.create(
            **self._payload(source="对话纠正", risk_level="低")
        )
        self.assertEqual(request["source"], "CONVERSATION_CORRECTION")
        self.assertEqual(request["risk_level"], "LOW")


class UpdateRequestFacadeTests(unittest.TestCase):
    def test_elysia_can_create_and_list_update_requests(self) -> None:
        harness = SystemHarness()
        self.addCleanup(harness.close)
        request = harness.elysia.propose_self_update(
            source="SELF_REFLECTION",
            title="改善表达节奏",
            reason="减少机械重复",
            evidence=["conv-self-1"],
            acceptance="语言回归测试通过",
            risk_level="MEDIUM",
        )
        self.assertEqual(request["status"], "QUEUED")
        self.assertEqual(harness.elysia.list_self_updates(), [request])
        events = harness.db.query(
            "SELECT event_type FROM blackbox_events WHERE event_type = ?",
            ("self_update_request_created",),
        )
        self.assertEqual(len(events), 1)


if __name__ == "__main__":
    unittest.main()
