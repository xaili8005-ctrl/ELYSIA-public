import json
from pathlib import Path
import tempfile
import unittest

from scripts import evaluate_cost_baseline as cost


class CostBaselineTests(unittest.TestCase):
    def setUp(self):
        self.protocol, self.entries, self.cases, self.prices, self.identities = cost.load_inputs()

    def test_frozen_inputs_cover_16_cases_and_42_task_runs(self):
        self.assertEqual(len(self.entries), 16)
        self.assertEqual(self.identities["task_runs"], 42)
        self.assertEqual(self.prices["snapshot_id"], "deepseek-flash-2026-11-29-offpeak")
        self.assertEqual(self.prices["models"]["deepseek/deepseek-flash"]["cached_input_per_million"], "0.02")

    def test_unknown_usage_and_missing_price_invalidate_cost(self):
        row = {"outcome": "ok", "input_tokens": 10, "output_tokens": 2, "total_tokens": None,
               "cached_input_tokens": None, "latency_ms": 5, "price_snapshot": None,
               "estimated_cost": None}
        summary = cost.summarize_rows([row])
        self.assertEqual(summary["unknown_usage_attempts"], 1)
        self.assertEqual(summary["unpriced_attempts"], 1)
        self.assertFalse(summary["cost_complete"])

    def test_cost_per_success_uses_all_attempt_costs(self):
        tasks = []
        for success, amount in ((True, "0.10"), (False, "0.20")):
            tasks.append({"success": success, "quality_score": 1.0, "transport_timeouts": 0,
                          "attempts": {"remote_attempts": 1, "local_fallbacks": 0,
                                       "known_tokens": {"input_tokens": 1, "output_tokens": 1,
                                                       "total_tokens": 2, "cached_input_tokens": 0},
                                       "unknown_usage_attempts": 0, "pending_attempts": 0,
                                       "unpriced_attempts": 0, "unknown_cost_attempts": 0,
                                       "estimated_cost_by_currency": {"CNY": amount},
                                       "cost_complete": True, "retry_count": 0,
                                       "failed_attempts": 0 if success else 1,
                                       "mean_latency_ms": 10, "p95_latency_ms": 10}})
        summary = cost.aggregate_tasks(tasks)
        self.assertEqual(summary["successful_tasks"], 1)
        self.assertEqual(summary["estimated_cost_by_currency"], {"CNY": "0.30"})
        self.assertEqual(summary["cost_per_successful_task"], {"CNY": "0.30"})

    def test_comparison_rejects_unknown_usage_and_input_mismatch(self):
        baseline, _ = cost.run_arm("baseline", self.entries, self.cases, None, None, self.prices, "offline")
        candidate, _ = cost.run_arm("candidate", self.entries, self.cases, None, None, self.prices, "offline")
        candidate[0]["ledger"][0]["total_tokens"] = None
        candidate[0]["ledger"][0]["estimated_cost"] = None
        invalid = cost.compare_arms(baseline, candidate, self.identities)
        self.assertFalse(invalid["savings_valid"])
        self.assertIn("cost accounting incomplete", invalid["reasons"])
        candidate, _ = cost.run_arm("candidate", self.entries, self.cases, None, None, self.prices, "offline")
        candidate[0]["input_fingerprint"] = "changed"
        invalid = cost.compare_arms(baseline, candidate, self.identities)
        self.assertFalse(invalid["savings_valid"])
        self.assertIn("frozen task inputs differ", invalid["reasons"])

    def test_comparison_rejects_task_failures(self):
        baseline, _ = cost.run_arm("baseline", self.entries, self.cases, None, None, self.prices, "offline")
        candidate, _ = cost.run_arm("candidate", self.entries, self.cases, None, None, self.prices, "offline")
        candidate[0]["success"] = False
        result = cost.compare_arms(baseline, candidate, self.identities)
        self.assertFalse(result["savings_valid"])
        self.assertIn("task failures present", result["reasons"])

    def test_offline_both_arms_validate_identity_comparator(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "report.json"
            code = cost.main(["--mode", "offline", "--arm", "both", "--output", str(output)])
            self.assertEqual(code, 0)
            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertTrue(report["synthetic"])
            self.assertTrue(report["comparison"]["savings_valid"])
            self.assertAlmostEqual(report["comparison"]["input_tokens_savings_percent"], 25.0, delta=0.1)
            self.assertEqual(report["dataset"]["task_runs"], 42)

    def test_candidate_context_filter_marks_transform_and_claim(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "report.json"
            code = cost.main(["--mode", "offline", "--arm", "both", "--candidate-context-filter",
                              "--output", str(output)])
            self.assertEqual(code, 0)
            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(report["transform"], "context_filter_rules_v1")
            self.assertTrue(report["comparison"]["optimization_claim_valid"])

    def test_candidate_profiles_marks_transform_and_claim(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "report.json"
            code = cost.main(["--mode", "offline", "--arm", "both", "--candidate-profiles",
                              "--output", str(output)])
            self.assertEqual(code, 0)
            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(report["transform"], "task_profiles_v1")
            self.assertTrue(report["candidate_model"]["profiles"]["chat"])
            self.assertTrue(report["comparison"]["optimization_claim_valid"])

    def test_difficulty_audit_keeps_every_task_on_flash(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "report.json"
            code = cost.main([
                "--mode", "offline", "--arm", "both", "--difficulty-audit",
                "--output", str(output),
            ])
            self.assertEqual(code, 0)
            report = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(report["transform"], "difficulty_audit_v1")
        self.assertEqual(report["comparison"]["model_attempts"]["candidate"], {"deepseek-flash": 42})
        self.assertEqual(report["comparison"]["cost_savings_percent"], 0.0)
        self.assertFalse(report["comparison"]["optimization_claim_valid"])
        self.assertTrue(report["difficulty_audit"]["changes_model"] is False)
        for task in report["tasks"]["candidate"]:
            self.assertEqual(task["routed_models"], ["deepseek-flash"])
            self.assertEqual(task["difficulty_route"]["route"], "flash")

    def test_comparison_rejects_per_category_quality_regression(self):
        baseline, _ = cost.run_arm("baseline", self.entries, self.cases, None, None, self.prices, "offline")
        candidate, _ = cost.run_arm("candidate", self.entries, self.cases, None, None, self.prices, "offline")
        for task in candidate:
            if task["category"] == "group":
                task["quality_score"] = 0.0
        result = cost.compare_arms(baseline, candidate, self.identities)
        self.assertFalse(result["savings_valid"])
        self.assertIn("quality regression:group", result["reasons"])

    def test_baseline_only_does_not_claim_savings(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "report.json"
            self.assertEqual(cost.main(["--mode", "offline", "--output", str(output)]), 0)
            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(report["comparison"]["status"], "baseline_only")
            self.assertFalse(report["comparison"]["savings_valid"])


if __name__ == "__main__":
    unittest.main()
