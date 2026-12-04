"""Administrative list/show/reject command tests."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from config.settings import Settings
from self_update.admin import AdminManager
from self_update.report import ReportWriter
from self_update.requests import UpdateRequestManager, UpdateRunManager
from scripts.self_update_admin import build_parser
from storage.database import Database


class FakeBlackbox:
    def record(self, *args, **kwargs):
        return "bb-1"


class AdminTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.settings = Settings(data_dir=root / "data")
        self.db = Database(root / "data" / "test.db")
        self.requests = UpdateRequestManager(self.db)
        self.runs = UpdateRunManager(self.db)
        self.reports = ReportWriter(self.settings)
        self.release = Mock()
        self.admin = AdminManager(
            self.settings, self.requests, self.runs, self.reports,
            self.release, blackbox=FakeBlackbox(),
        )
        self.request = self.requests.create(
            source="SELF_REFLECTION", title="测试更新", reason="测试",
            evidence=["conv-1"], acceptance="通过", risk_level="LOW",
        )
        self.requests.transition(self.request["id"], "RUNNING")
        self.requests.transition(self.request["id"], "PENDING_HUMAN")
        self.run = self.runs.create(self.request["id"])
        self.report = self.reports.write(
            self.run, self.request, status="PENDING_HUMAN"
        )
        self.runs.finish(
            self.run["id"], status="PENDING_HUMAN", report_path=str(self.report)
        )

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def test_list_and_show_expose_run_and_report(self) -> None:
        items = self.admin.list()
        self.assertEqual(items[0]["run_id"], self.run["id"])
        self.assertEqual(items[0]["title"], "测试更新")
        self.assertIn("PENDING_HUMAN", self.admin.show(self.run["id"]))

    def test_reject_requires_reason_and_updates_run_and_report(self) -> None:
        with self.assertRaises(ValueError):
            self.admin.reject(self.run["id"], "")
        run = self.admin.reject(self.run["id"], "人工拒绝")
        self.assertEqual(run["status"], "REJECTED")
        self.assertEqual(self.requests.get(self.request["id"])["status"], "REJECTED")
        self.assertIn("人工拒绝", self.report.read_text(encoding="utf-8"))

    def test_approve_cli_requires_explicit_confirmation(self) -> None:
        with self.assertRaises(SystemExit):
            build_parser().parse_args(["approve", "run-1"])
        args = build_parser().parse_args(["approve", "run-1", "--confirm", "run-1"])
        self.assertEqual(args.confirm, "run-1")

    def test_approve_and_rollback_delegate_to_release_manager(self) -> None:
        self.admin.approve(self.run["id"], self.run["id"])
        self.release.approve.assert_called_once_with(self.run["id"], confirmation=self.run["id"])
        self.admin.rollback()
        self.release.rollback.assert_called_once_with(None)


if __name__ == "__main__":
    unittest.main()
