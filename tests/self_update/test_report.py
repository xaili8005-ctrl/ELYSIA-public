"""Markdown report content and atomic storage tests."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from config.settings import Settings
from self_update.checks import CheckReport, CheckResult
from self_update.policy import ChangeMetrics
from self_update.report import ReportWriter
from self_update.reviewer import parse_review


class ReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.settings = Settings(data_dir=self.root / "data")
        self.writer = ReportWriter(self.settings)
        self.run = {"id": "run-1", "started_at": "2026-11-26T03:00:00"}
        self.request = {
            "id": "req-1",
            "source": "SELF_REFLECTION",
            "title": "缩短回复",
            "reason": "减少重复",
            "acceptance": "回复更短",
            "evidence": '["conv-1"]',
            "risk_level": "HIGH",
        }
        self.checks = CheckReport((
            CheckResult(
                "rules", True, "规则检查通过",
                {"files": ["scripts/qq_group.py"]},
            ),
            CheckResult("tests", True, "全部测试通过"),
            CheckResult("startup", True, "启动检查通过"),
        ))
        self.review = parse_review(
            '{"verdict":"pass","matches_request":true,'
            '"out_of_scope_changes":[],"side_effects":["回复长度变化"],'
            '"concerns":[],"reason":"符合需求"}',
            provider="qwen",
            model="qwen-test",
        )

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_report_contains_all_required_sections_and_no_application_claim(self) -> None:
        artifact = SimpleNamespace(
            provider="deepseek",
            model_name="deepseek-flash",
            attempts=1,
            workspace_mode="git-worktree",
            patch_path=self.root / "data" / "self_update" / "patches" / "run-1.patch",
            metrics=ChangeMetrics(1, 2, 1),
        )
        path = self.writer.write(
            self.run,
            self.request,
            status="PENDING_HUMAN",
            artifact=artifact,
            checks=self.checks,
            review=self.review,
        )
        content = path.read_text(encoding="utf-8")
        for expected in (
            "需求单摘要",
            "改动文件与行数",
            "规则、测试与启动检查",
            "独立模型审查",
            "风险提示",
            "如何确认或拒绝",
            "scripts/qq_group.py",
            "全部测试通过",
            "符合需求",
            "补丁尚未应用",
            "self_update_admin.py approve run-1",
            "self_update_admin.py reject run-1",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, content)
        self.assertFalse(path.with_suffix(".tmp").exists())

    def test_rejected_report_records_reason_and_cannot_be_approved(self) -> None:
        path = self.writer.write(
            self.run,
            self.request,
            status="REJECTED",
            error="启动检查失败",
        )
        content = path.read_text(encoding="utf-8")
        self.assertIn("启动检查失败", content)
        self.assertIn("不能确认生效", content)
        self.assertNotIn("self_update_admin.py approve", content)

    def test_append_resolution_marks_automatic_processing(self) -> None:
        path = self.writer.write(
            self.run, self.request, status="PENDING_HUMAN", error="等待处理"
        )
        self.writer.append_resolution(
            "run-1", status="APPLIED", reason="健康检查通过", automatic=True
        )
        content = path.read_text(encoding="utf-8")
        self.assertIn("自动处理与发布结果", content)
        self.assertNotIn("人工处理与发布结果", content)

    def test_append_resolution_failure_keeps_original_report_intact(self) -> None:
        path = self.writer.write(
            self.run, self.request, status="PENDING_HUMAN", error="等待人工确认"
        )
        original = path.read_bytes()
        with patch.object(Path, "replace", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.writer.append_resolution("run-1", status="REJECTED", reason="拒绝")
        self.assertEqual(path.read_bytes(), original)

    def test_invalid_run_id_cannot_escape_report_directory(self) -> None:
        with self.assertRaises(ValueError):
            self.writer.write(
                {"id": "../escape"}, self.request, status="REJECTED"
            )


if __name__ == "__main__":
    unittest.main()
