"""Minimum 0G release-gate tests."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from config.settings import Settings
from core.utils import sha256_hex
from self_update.gate import (
    GATE_VERSION,
    REAL_CASE_IDS,
    assess_real_evidence,
    baseline_fingerprint,
    candidate_version_hash,
    validate_behavior_report,
    write_real_evidence,
)

DIFF = """diff --git a/scripts/qq_group.py b/scripts/qq_group.py
--- a/scripts/qq_group.py
+++ b/scripts/qq_group.py
@@ -1 +1 @@
-old
+new
"""


class GateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.scripts = self.root / "scripts"
        self.scripts.mkdir()
        self.source = self.scripts / "qq_group.py"
        self.source.write_text("old\n", encoding="utf-8")
        self.settings = Settings(
            base_dir=self.root, data_dir=self.root / "data", logs_dir=self.root / "logs",
            db_path=self.root / "data" / "test.db", key_dir=self.root / "data" / ".keys",
            model_provider="deepseek", model_name="deepseek-flash", offline=True,
        )
        self.metadata = {
            "gate_version": GATE_VERSION,
            "candidate_diff_hash": sha256_hex(DIFF.rstrip("\n")),
            "candidate_version_hash": candidate_version_hash(DIFF, self.root),
            "base_commit": "base-commit",
            "baseline_fingerprint": baseline_fingerprint(self.root),
        }

    def tearDown(self):
        self.temp.cleanup()

    def test_baseline_fingerprint_and_candidate_hash_bind_content(self):
        before = baseline_fingerprint(self.root)
        fixture = self.root / "tests/fixtures/behavior_baseline_30.jsonl"
        fixture.parent.mkdir(parents=True)
        fixture.write_text("case\n", encoding="utf-8")
        self.assertNotEqual(before, baseline_fingerprint(self.root))
        version = candidate_version_hash(DIFF, self.root)
        self.source.write_text("different\n", encoding="utf-8")
        self.assertNotEqual(version, candidate_version_hash(DIFF, self.root))

    def test_behavior_report_requires_30_passes_and_offline_mode(self):
        path = self.root / "logs/report.json"
        path.parent.mkdir(parents=True)
        self.assertFalse(validate_behavior_report(path)[0])
        path.write_text(json.dumps({"mode": "offline", "summary": {
            "cases": 30, "hard_passed": 29, "statuses": {"passed": 29, "failed": 1},
            "quality_verified": False,
        }}), encoding="utf-8")
        self.assertFalse(validate_behavior_report(path)[0])
        path.write_text(json.dumps({"mode": "offline", "summary": {
            "cases": 30, "hard_passed": 30, "statuses": {"passed": 30},
            "quality_verified": False,
        }}), encoding="utf-8")
        self.assertTrue(validate_behavior_report(path)[0])

    def test_real_evidence_missing_invalid_and_valid_states(self):
        missing = assess_real_evidence(self.settings, DIFF, self.metadata)
        self.assertTrue(missing["required"])
        self.assertEqual(missing["status"], "missing")
        summary = {"real_cases_passed": 16, "hard_checks_passed": True, "quality_verified": True}
        review = {case_id: {"review": {"passed": True, "note": "ok"}} for case_id in REAL_CASE_IDS}
        write_real_evidence(
            self.settings, DIFF, self.metadata,
            model={"provider": "deepseek", "model": "deepseek-flash"},
            summary=summary, manual_review=review,
        )
        valid = assess_real_evidence(self.settings, DIFF, self.metadata)
        self.assertTrue(valid["ok"])
        self.metadata["candidate_version_hash"] = "changed"
        invalid = assess_real_evidence(self.settings, DIFF, self.metadata)
        self.assertEqual(invalid["status"], "invalid")
        self.assertIn("candidate_version_hash", invalid["reason"])

    def test_real_evidence_requires_every_manual_decision_to_pass(self):
        summary = {"real_cases_passed": 16, "hard_checks_passed": True, "quality_verified": True}
        review = {case_id: {"review": {"passed": True, "note": "ok"}} for case_id in REAL_CASE_IDS}
        review["G01"]["review"]["passed"] = False
        write_real_evidence(
            self.settings, DIFF, self.metadata,
            model={"provider": "deepseek", "model": "deepseek-flash"},
            summary=summary, manual_review=review,
        )
        result = assess_real_evidence(self.settings, DIFF, self.metadata)
        self.assertEqual(result["status"], "invalid")
        self.assertIn("人工复核", result["reason"])

    def test_real_evidence_requires_all_16_case_reviews(self):
        summary = {"real_cases_passed": 16, "hard_checks_passed": True, "quality_verified": True}
        write_real_evidence(
            self.settings, DIFF, self.metadata,
            model={"provider": "deepseek", "model": "deepseek-flash"},
            summary=summary,
            manual_review={"G01": {"review": {"passed": True, "note": "ok"}}},
        )
        result = assess_real_evidence(self.settings, DIFF, self.metadata)
        self.assertEqual(result["status"], "invalid")
        self.assertIn("人工复核", result["reason"])


if __name__ == "__main__":
    unittest.main()
