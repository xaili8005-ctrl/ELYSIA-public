"""End-to-end Phase 3 orchestration without applying formal code."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from config.settings import Settings
from core.utils import sha256_hex
from model.model_adapter import ModelCallError, ModelResponse
from self_update.checks import CheckReport, CheckResult
from self_update.executor import PatchExecutor, PatchGenerationError
from self_update.requests import UpdateRequestManager
from self_update.reviewer import ReviewResult
from storage.database import Database


VALID_DIFF = """diff --git a/scripts/qq_group.py b/scripts/qq_group.py
--- a/scripts/qq_group.py
+++ b/scripts/qq_group.py
@@ -1,2 +1,2 @@
 def reply():
-    return "long"
+    return "short"
"""


def model_response(text=VALID_DIFF):
    return ModelResponse(
        text=text,
        provider="deepseek",
        model="deepseek-flash",
        latency_ms=1,
    )


def review_result(verdict="pass", reason="独立审查通过"):
    return ReviewResult(
        verdict=verdict,
        matches_request=verdict == "pass",
        out_of_scope_changes=() if verdict == "pass" else ("memory/x.py",),
        side_effects=(),
        concerns=(),
        reason=reason,
        provider="qwen",
        model="qwen-test",
    )


class FakeModel:
    def __init__(self, responses) -> None:
        self.responses = list(responses)
        self.calls = []

    def generate_strict(self, messages):
        self.calls.append(list(messages))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeChecker:
    def __init__(self, report: CheckReport) -> None:
        self.report = report
        self.calls = []

    def run(self, diff, workspace, *, base_commit=None):
        self.calls.append((diff, workspace, base_commit))
        return self.report


class FakeReviewer:
    def __init__(self, result: ReviewResult) -> None:
        self.result = result
        self.calls = []

    def review(self, request, diff, checks, *, run_id=""):
        self.calls.append((request, diff, checks, run_id))
        return self.result


class FakeBlackbox:
    def __init__(self) -> None:
        self.events = []

    def record(self, event_type, actor, summary, **kwargs):
        self.events.append((event_type, actor, summary, kwargs))
        return f"bb-{len(self.events)}"


class FailingReportWriter:
    def write(self, *args, **kwargs):
        raise OSError("disk full")


class FailingWorkspaceManager:
    def create(self):
        raise OSError("copy failed")


class PipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "scripts").mkdir()
        self.source = self.root / "scripts" / "qq_group.py"
        self.source.write_text(
            'def reply():\n    return "long"\n', encoding="utf-8"
        )
        self.settings = Settings(
            base_dir=self.root,
            data_dir=self.root / "data",
            logs_dir=self.root / "logs",
            db_path=self.root / "data" / "test.db",
            key_dir=self.root / "data" / ".keys",
            offline=True,
        )
        self.db = Database(self.settings.db_path)
        self.blackbox = FakeBlackbox()
        self.requests = UpdateRequestManager(self.db, blackbox=self.blackbox)
        self.request = self.requests.create(
            source="CONVERSATION_CORRECTION",
            title="qq_group 回复更简洁",
            reason="减少群聊重复",
            evidence=["conv-1"],
            acceptance="回复更短且测试通过",
            risk_level="LOW",
        )
        self.passing_checks = CheckReport((
            CheckResult(
                "rules", True, "规则检查通过",
                {"files": ["scripts/qq_group.py"]},
            ),
            CheckResult("tests", True, "全部测试通过"),
            CheckResult("startup", True, "启动检查通过"),
        ))

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def _executor(self, model, checker, reviewer, **kwargs):
        return PatchExecutor(
            self.settings,
            model,
            self.requests,
            checker=checker,
            reviewer=reviewer,
            blackbox=self.blackbox,
            **kwargs,
        )

    def test_pass_records_run_and_report_without_applying_formal_code(self) -> None:
        model = FakeModel([model_response()])
        checker = FakeChecker(self.passing_checks)
        reviewer = FakeReviewer(review_result())
        result = self._executor(model, checker, reviewer).process(self.request["id"])

        self.assertEqual(result.request["status"], "PENDING_HUMAN")
        self.assertEqual(result.run["status"], "PENDING_HUMAN")
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(len(checker.calls), 1)
        self.assertEqual(len(reviewer.calls), 1)
        self.assertEqual(reviewer.calls[0][1], VALID_DIFF.rstrip("\n"))
        self.assertEqual(reviewer.calls[0][3], result.run["id"])
        self.assertNotEqual(model.calls, reviewer.calls)
        self.assertIn('return "long"', self.source.read_text(encoding="utf-8"))
        self.assertFalse(result.artifact.workspace_path.exists())
        self.assertTrue(result.report_path.is_file())
        self.assertEqual(result.run["report_path"], str(result.report_path))
        self.assertEqual(json.loads(result.run["test_result"])["ok"], True)
        self.assertEqual(json.loads(result.run["review_result"])["verdict"], "pass")
        self.assertEqual(
            json.loads(result.run["review_result"])["diff_hash"],
            sha256_hex(VALID_DIFF.rstrip("\n")),
        )
        content = result.report_path.read_text(encoding="utf-8")
        self.assertIn("PENDING_HUMAN", content)
        self.assertIn("补丁尚未应用", content)

    def test_check_failure_rejects_and_skips_independent_review(self) -> None:
        checks = CheckReport((CheckResult("rules", False, "新增危险调用"),))
        model = FakeModel([model_response()])
        checker = FakeChecker(checks)
        reviewer = FakeReviewer(review_result())
        result = self._executor(model, checker, reviewer).process(self.request["id"])

        self.assertEqual(result.request["status"], "REJECTED")
        self.assertEqual(result.request["reject_reason"], "新增危险调用")
        self.assertEqual(result.run["status"], "REJECTED")
        self.assertEqual(reviewer.calls, [])
        self.assertTrue(result.report_path.is_file())
        self.assertFalse(result.artifact.workspace_path.exists())

    def test_independent_rejection_is_recorded(self) -> None:
        model = FakeModel([model_response()])
        reviewer = FakeReviewer(review_result("reject", "范围外改动"))
        result = self._executor(
            model, FakeChecker(self.passing_checks), reviewer
        ).process(self.request["id"])
        self.assertEqual(result.request["status"], "REJECTED")
        self.assertEqual(result.request["reject_reason"], "范围外改动")
        self.assertEqual(json.loads(result.run["review_result"])["verdict"], "reject")

    def test_model_failure_rejects_without_mock_or_review(self) -> None:
        model = FakeModel([ModelCallError("circuit open")])
        checker = FakeChecker(self.passing_checks)
        reviewer = FakeReviewer(review_result())
        result = self._executor(model, checker, reviewer).process(self.request["id"])
        self.assertEqual(result.request["status"], "REJECTED")
        self.assertEqual(result.run["status"], "REJECTED")
        self.assertIsNone(result.artifact)
        self.assertEqual(checker.calls, [])
        self.assertEqual(reviewer.calls, [])
        self.assertIn("circuit open", result.request["reject_reason"])

    def test_workspace_failure_still_records_rejected_run(self) -> None:
        model = FakeModel([model_response()])
        result = self._executor(
            model,
            FakeChecker(self.passing_checks),
            FakeReviewer(review_result()),
            workspace_manager=FailingWorkspaceManager(),
        ).process(self.request["id"])
        self.assertEqual(result.request["status"], "REJECTED")
        self.assertEqual(result.run["status"], "REJECTED")
        self.assertIn("copy failed", result.request["reject_reason"])
        self.assertEqual(model.calls, [])

    def test_report_failure_changes_pass_to_rejected(self) -> None:
        result = self._executor(
            FakeModel([model_response()]),
            FakeChecker(self.passing_checks),
            FakeReviewer(review_result()),
            report_writer=FailingReportWriter(),
        ).process(self.request["id"])
        self.assertEqual(result.request["status"], "REJECTED")
        self.assertIn("disk full", result.request["reject_reason"])
        self.assertIsNone(result.report_path)

    def test_non_queued_request_is_not_processed_again(self) -> None:
        self.requests.transition(self.request["id"], "REJECTED", reject_reason="test")
        model = FakeModel([model_response()])
        with self.assertRaises(PatchGenerationError):
            self._executor(
                model, FakeChecker(self.passing_checks), FakeReviewer(review_result())
            ).process(self.request["id"])
        self.assertEqual(model.calls, [])


if __name__ == "__main__":
    unittest.main()
