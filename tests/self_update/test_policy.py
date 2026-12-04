"""Self-update path allowlist and protected-boundary tests."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from self_update.policy import (
    ALLOWED_ROOTS,
    ChangeMetrics,
    changed_files,
    check_paths,
    parse_change_metrics,
    resolve_repo_path,
    validate_change_metrics,
    validate_patch,
    validate_patch_paths,
)


class PolicyPathTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_every_protected_path_is_rejected(self) -> None:
        paths = [
            "memory/dialogue_context.py", "mfrs/retention_engine.py",
            "memory_sovereignty/msm_manager.py", "data/elysia.db",
            "data/backups/release.zip", "data/.keys/master.key",
            "judgment/judgment_manager.py", "guardian/guardian.py",
            "ais/ais_manager.py", "blackbox/blackbox_manager.py",
            "permissions/permission_manager.py", "storage/database.py",
            ".env", ".env.local", ".env.production", "nested/.env",
            "self_update/policy.py", "scripts/self_update_nightly.py",
            "scripts/self_update_admin.py", "scripts/self_update.py",
            "scripts/install_nightly_task.ps1", "tests/self_update/test_policy.py",
            "personality/personality_manager.py", "config/settings.py",
            "config/personality_config.py", "core/subject_manager.py",
            "core/subject_state.py", "model/model_adapter.py",
            "model/usage.py", "scripts/model_usage_report.py",
            "scripts/evaluate_behavior_baseline.py", "tests/test_behavior_baseline.py",
            "tests/fixtures/behavior_baseline_30.jsonl",
            "tests/fixtures/behavior_baseline_30.schema.json",
            "tests/fixtures/behavior_baseline_0f_review.json",
            "tests/fixtures/behavior_images/I01_clear.png",
        ]
        for path in paths:
            with self.subTest(path=path):
                decision = check_paths([path], self.root)
                self.assertFalse(decision.allowed)
                self.assertTrue(decision.reason)

    def test_whitelist_paths_are_allowed(self) -> None:
        paths = [
            "language/rules.py", "interaction/presentation.py",
            "scripts/qq_bridge.py", "scripts/qq_group.py", "scripts/qq_proactive.py",
        ]
        self.assertTrue(check_paths(paths, self.root).allowed)

    def test_paths_outside_whitelist_are_rejected(self) -> None:
        for path in ("core/elysia.py", "README.md", "scripts/other.py", "language_extra/x.py"):
            with self.subTest(path=path):
                self.assertFalse(check_paths([path], self.root).allowed)

    def test_case_and_separator_variants_cannot_bypass_policy(self) -> None:
        for path in (
            "MEMORY/dialogue_context.py", "Language\\rules.py",
            "scripts\\QQ_GROUP.py", "judgment\\judgment_manager.py",
        ):
            with self.subTest(path=path):
                decision = check_paths([path], self.root)
                self.assertEqual(
                    decision.allowed,
                    path in {"Language\\rules.py", "scripts\\QQ_GROUP.py"},
                )

    def test_parent_traversal_is_rejected(self) -> None:
        for path in ("language/../memory/x.py", "../outside.py", "language\\..\\storage\\x.py"):
            with self.subTest(path=path):
                decision = check_paths([path], self.root)
                self.assertFalse(decision.allowed)
                self.assertIn("路径穿越", decision.reason)

    def test_absolute_and_symlink_escapes_are_rejected(self) -> None:
        outside = self.root.parent / f"{self.root.name}-outside.py"
        outside.write_text("secret = True\n", encoding="utf-8")
        self.addCleanup(outside.unlink, missing_ok=True)
        self.assertFalse(check_paths([str(outside)], self.root).allowed)
        try:
            (self.root / "escape").symlink_to(outside, target_is_directory=False)
        except OSError:
            self.skipTest("symlinks unavailable")
        self.assertFalse(check_paths(["escape"], self.root).allowed)

    def test_symlink_into_protected_directory_is_rejected(self) -> None:
        protected = self.root / "memory"
        protected.mkdir()
        try:
            (self.root / "alias").symlink_to(protected, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unavailable")
        decision = check_paths(["alias/dialogue_context.py"], self.root)
        self.assertFalse(decision.allowed)
        self.assertIn("memory", decision.reason)

    def test_absolute_paths_inside_root_follow_same_rules(self) -> None:
        allowed = check_paths([str(self.root / "language" / "rules.py")], self.root)
        blocked = check_paths([str(self.root / "storage" / "database.py")], self.root)
        self.assertTrue(allowed.allowed)
        self.assertFalse(blocked.allowed)
        resolved = resolve_repo_path(self.root / "language" / "rules.py", self.root)
        self.assertEqual(resolved, (self.root / "language" / "rules.py").resolve())

    def test_validate_patch_paths_raises(self) -> None:
        with self.assertRaises(PermissionError):
            validate_patch_paths(["memory/x.py"], self.root)


class PolicyMetricTests(unittest.TestCase):
    def test_metrics_ignore_patch_metadata(self) -> None:
        diff = """diff --git a/language/rules.py b/language/rules.py
--- a/language/rules.py
+++ b/language/rules.py
@@ -1,2 +1,2 @@
---old text
-+old text
++new text
+ new text
"""
        metrics = parse_change_metrics(diff)
        self.assertEqual(metrics.files, 1)
        self.assertEqual(metrics.added_lines, 2)
        self.assertEqual(metrics.deleted_lines, 2)

    def test_rename_counts_source_and_destination_paths(self) -> None:
        diff = """diff --git a/language/a.py b/language/b.py
similarity index 80%
rename from language/a.py
rename to language/b.py
--- a/language/a.py
+++ b/language/b.py
@@ -1 +1 @@
-old
+new
"""
        metrics = parse_change_metrics(diff)
        self.assertEqual(metrics.files, 2)
        self.assertEqual(changed_files(diff), ["language/a.py", "language/b.py"])

    def test_quoted_unicode_paths_are_decoded_once(self) -> None:
        diff = r'''diff --git "a/language/\346\227\245.py" "b/language/\346\227\245.py"
--- "a/language/\346\227\245.py"
+++ "b/language/\346\227\245.py"
@@ -1 +1 @@
-old
+new
'''
        self.assertEqual(parse_change_metrics(diff).files, 1)
        self.assertEqual(changed_files(diff), ["language/日.py"])

    def test_absolute_patch_paths_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            absolute = (Path(root) / "language" / "rules.py").as_posix()
            diff = f'''diff --git a/language/rules.py b/language/rules.py
--- {absolute}
+++ {absolute}
@@ -1 +1 @@
-old
+new
'''
            decision = validate_patch(diff, root)
            self.assertFalse(decision.allowed)
            self.assertIn("相对于仓库", decision.reason)

    def test_change_limits_reject_file_and_net_line_overflow(self) -> None:
        self.assertFalse(validate_change_metrics(ChangeMetrics(6, 1, 0)).allowed)
        self.assertFalse(validate_change_metrics(ChangeMetrics(1, 301, 0)).allowed)
        self.assertFalse(validate_change_metrics(ChangeMetrics(1, 0, 301)).allowed)
        self.assertTrue(validate_change_metrics(ChangeMetrics(5, 300, 0)).allowed)

    def test_validate_patch_rejects_protected_or_oversized_patch(self) -> None:
        protected = """diff --git a/memory/x.py b/memory/x.py
--- a/memory/x.py
+++ b/memory/x.py
@@ -1 +1 @@
-old
+new
"""
        allowed = protected.replace("memory/x.py", "language/x.py")
        with tempfile.TemporaryDirectory() as root:
            self.assertFalse(validate_patch(protected, root).allowed)
            self.assertTrue(validate_patch(allowed, root).allowed)
            self.assertFalse(validate_patch("not a patch", root).allowed)
            many = "".join(
                f"diff --git a/language/{i}.py b/language/{i}.py\n"
                f"--- a/language/{i}.py\n"
                f"+++ b/language/{i}.py\n"
                "@@ -1 +1 @@\n-old\n+new\n"
                for i in range(6)
            )
            self.assertFalse(validate_patch(many, root).allowed)

    def test_patch_header_cannot_hide_protected_file_marker(self) -> None:
        diff = """diff --git a/language/x.py b/language/x.py
--- a/memory/x.py
+++ b/memory/x.py
@@ -1 +1 @@
-old
+new
"""
        with tempfile.TemporaryDirectory() as root:
            decision = validate_patch(diff, root)
            self.assertFalse(decision.allowed)
            self.assertIn("memory", decision.reason)

    def test_malformed_patch_sections_are_rejected(self) -> None:
        invalid = (
            "diff --git a/language/x.py b/language/x.py\n",
            """diff --git a/language/x.py b/language/x.py
--- a/language/x.py
+++ b/language/x.py
@@ invalid @@
-old
+new
""",
            """diff --git a/language/x.py b/language/x.py
--- a/language/x.py
+++ b/language/x.py
@@ -1 +1 @@
invalid
""",
            """diff --git /dev/null /dev/null
--- /dev/null
+++ /dev/null
@@ -0,0 +1 @@
+new
""",
        )
        with tempfile.TemporaryDirectory() as root:
            for diff in invalid:
                with self.subTest(diff=diff):
                    self.assertFalse(validate_patch(diff, root).allowed)

    def test_hunk_cannot_hide_a_second_file_section(self) -> None:
        diff = """diff --git a/language/a.py b/language/a.py
--- a/language/a.py
+++ b/language/a.py
@@ -1 +1 @@
-old
+new
--- a/memory/b.py
+++ b/memory/b.py
@@ -1 +1 @@
-old
+new
"""
        with tempfile.TemporaryDirectory() as root:
            decision = validate_patch(diff, root)
            self.assertFalse(decision.allowed)
            self.assertIn("额外文件段", decision.reason)
            with self.assertRaisesRegex(ValueError, "额外文件段"):
                changed_files(diff)

    def test_hunk_line_count_mismatch_is_rejected(self) -> None:
        diff = """diff --git a/language/a.py b/language/a.py
--- a/language/a.py
+++ b/language/a.py
@@ -1 +1 @@
-old
+new
+extra
"""
        with tempfile.TemporaryDirectory() as root:
            self.assertFalse(validate_patch(diff, root).allowed)

    def test_non_regular_file_modes_are_rejected(self) -> None:
        patches = (
            """diff --git a/language/link b/language/link
new file mode 120000
--- /dev/null
+++ b/language/link
@@ -0,0 +1 @@
+/etc/hostname
\\ No newline at end of file
""",
            """diff --git a/language/run.py b/language/run.py
new file mode 100755
--- /dev/null
+++ b/language/run.py
@@ -0,0 +1 @@
+print("run")
""",
            """diff --git a/language/submodule b/language/submodule
new file mode 160000
--- /dev/null
+++ b/language/submodule
@@ -0,0 +1 @@
+Subproject commit 0123456789abcdef
""",
            """diff --git a/language/a.py b/language/a.py
old mode 100644
new mode 100755
--- a/language/a.py
+++ b/language/a.py
@@ -1 +1 @@
-old
+new
""",
        )
        with tempfile.TemporaryDirectory() as root:
            for diff in patches:
                with self.subTest(diff=diff):
                    decision = validate_patch(diff, root)
                    self.assertFalse(decision.allowed)
                    self.assertIn("模式", decision.reason)

    def test_binary_patch_is_rejected(self) -> None:
        diff = """diff --git a/language/a.bin b/language/a.bin
new file mode 100644
index 0000000..1234567
GIT binary patch
literal 1
A$123
"""
        with tempfile.TemporaryDirectory() as root:
            decision = validate_patch(diff, root)
            self.assertFalse(decision.allowed)
            self.assertIn("二进制", decision.reason)

    def test_new_and_deleted_files_are_checked(self) -> None:
        patches = (
            """diff --git a/language/new.py b/language/new.py
new file mode 100644
--- /dev/null
+++ b/language/new.py
@@ -0,0 +1 @@
+new
""",
            """diff --git a/language/old.py b/language/old.py
deleted file mode 100644
--- a/language/old.py
+++ /dev/null
@@ -1 +0,0 @@
-old
""",
        )
        with tempfile.TemporaryDirectory() as root:
            for diff in patches:
                with self.subTest(diff=diff):
                    self.assertTrue(validate_patch(diff, root).allowed)

    def test_quoted_traversal_is_decoded_before_policy_checks(self) -> None:
        diff = r'''diff --git "a/language/\056\056/memory/x.py" "b/language/x.py"
--- "a/language/\056\056/memory/x.py"
+++ b/language/x.py
@@ -1 +1 @@
-old
+new
'''
        with tempfile.TemporaryDirectory() as root:
            decision = validate_patch(diff, root)
            self.assertFalse(decision.allowed)
            self.assertIn("路径穿越", decision.reason)

    def test_blacklist_takes_priority_over_custom_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            decision = check_paths(
                ["memory/x.py"], root, allowed_roots=["memory", "language"]
            )
            self.assertFalse(decision.allowed)
            self.assertIn("保护区", decision.reason)

    def test_default_allowlist_excludes_model_code(self) -> None:
        self.assertFalse(any(path.startswith("model") for path in ALLOWED_ROOTS))


if __name__ == "__main__":
    unittest.main()
