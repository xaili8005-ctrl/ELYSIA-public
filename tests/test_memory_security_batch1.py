from __future__ import annotations

import sqlite3
import subprocess
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from memory.memory_manager import MemoryManager
from memory.memory_types import MemoryCandidate
from memory_sovereignty.msm_manager import AccessRequest, SubjectDecision
from storage.database import Database
from tests.helpers import SystemHarness


class MSMSecurityRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.memory = self.harness.system.memory
        self.msm = self.harness.system.msm

    def tearDown(self) -> None:
        self.harness.close()

    def _request(self, provider, target_ids: list[str]):
        self.msm.set_decision_provider(provider)
        return self.msm.request_access(AccessRequest(
            requester="security-test",
            requester_kind="user",
            purpose="batch-one-regression",
            target_ids=target_ids,
            requested_level="A2",
            scope="content",
            duration_hours=1.0,
        ))

    def test_unknown_subject_choices_fail_closed(self) -> None:
        memory = self.harness.write_memory("异常主体决策不得披露正文")
        for choice in ("unknown", "", None):
            with self.subTest(choice=choice):
                result = self._request(
                    lambda request, evaluation, value=choice: SubjectDecision(
                        choice=value, granted_level="A2"
                    ),
                    [memory.id],
                )
                self.assertEqual(result.decision, "deny")
                self.assertEqual(result.items, [])
                row = self.harness.db.query_one(
                    "SELECT decision FROM memory_access_requests WHERE request_id = ?",
                    (result.request_id,),
                )
                self.assertEqual(row["decision"], "DENIED")

    def test_explicit_empty_allowed_ids_do_not_expand_to_all(self) -> None:
        memory = self.harness.write_memory("空授权范围必须保持为空")
        result = self._request(
            lambda request, evaluation: SubjectDecision(
                choice="partial", granted_level="A2", allowed_ids=[]
            ),
            [memory.id],
        )
        self.assertEqual(result.decision, "deny")
        self.assertEqual(result.items, [])

    def test_none_allowed_ids_keep_existing_all_targets_behavior(self) -> None:
        memory = self.harness.write_memory("未指定范围时保持原有行为")
        result = self._request(
            lambda request, evaluation: SubjectDecision(
                choice="partial", granted_level="A2", allowed_ids=None
            ),
            [memory.id],
        )
        self.assertEqual(result.decision, "partial")
        self.assertEqual([item["id"] for item in result.items], [memory.id])

    def test_memory_deleted_during_subject_decision_is_not_disclosed(self) -> None:
        memory = self.harness.write_memory("决策期间被删除的记忆")

        def provider(request, evaluation):
            self.memory.delete(
                memory.id,
                reason="decision-race-regression",
                authorized_by="elysia",
                force=True,
            )
            return SubjectDecision(
                choice="partial", granted_level="A2", allowed_ids=[memory.id]
            )

        result = self._request(provider, [memory.id])
        self.assertEqual(result.decision, "deny")
        self.assertEqual(result.items, [])

    def test_memory_protected_during_subject_decision_is_excluded(self) -> None:
        changed = self.harness.write_memory("决策期间提升保护等级的记忆")
        unchanged = self.harness.write_memory("授权期间保持不变的记忆")

        def provider(request, evaluation):
            self.memory.grant_protection(
                changed.id, "protected", authorized_by="elysia"
            )
            return SubjectDecision(
                choice="partial",
                granted_level="A2",
                allowed_ids=[changed.id, unchanged.id],
            )

        result = self._request(provider, [changed.id, unchanged.id])
        self.assertEqual(result.decision, "partial")
        self.assertEqual([item["id"] for item in result.items], [unchanged.id])


class MemorySecurityRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.memory = self.harness.system.memory
        self.db = self.harness.db

    def tearDown(self) -> None:
        self.harness.close()

    @staticmethod
    def _candidate(content: str) -> MemoryCandidate:
        return MemoryCandidate(
            content=content,
            mem_type="user",
            source_type="USER_PROVIDED",
            summary=content,
        )

    def test_full_delete_purges_content_from_all_revisions(self) -> None:
        content = "完整删除前生成的修订不得残留原文"
        memory = self.memory.write(self._candidate(content))
        self.memory.grant_protection(
            memory.id, "protected", authorized_by="elysia"
        )
        result = self.memory.delete(
            memory.id,
            reason="revision-purge-regression",
            authorized_by="elysia",
            force=True,
        )
        self.assertTrue(result["deleted"])
        revisions = self.db.query(
            "SELECT old_content, old_summary FROM memory_revisions WHERE memory_id = ?",
            (memory.id,),
        )
        self.assertTrue(revisions)
        self.assertTrue(all(not row["old_content"] for row in revisions))
        self.assertTrue(all(not row["old_summary"] for row in revisions))
        leaked = self.db.query_one(
            "SELECT COUNT(*) AS count FROM memory_revisions "
            "WHERE memory_id = ? AND (old_content = ? OR old_summary = ?)",
            (memory.id, content, content),
        )
        self.assertEqual(leaked["count"], 0)

    def test_decay_snapshot_cannot_resurrect_concurrently_deleted_memory(self) -> None:
        memory = self.memory.write(self._candidate("衰减快照不得复活已删除记忆"))
        entered = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []
        original_compute = self.memory.retention.compute

        def blocking_compute(snapshot):
            entered.set()
            if not release.wait(timeout=5):
                raise RuntimeError("decay test release timed out")
            return original_compute(snapshot)

        def run_decay() -> None:
            try:
                self.memory.decay_tick()
            except BaseException as exc:
                errors.append(exc)

        with patch.object(self.memory.retention, "compute", side_effect=blocking_compute):
            worker = threading.Thread(target=run_decay)
            worker.start()
            self.assertTrue(entered.wait(timeout=5))
            deleted = self.memory.delete(
                memory.id,
                reason="decay-race-regression",
                authorized_by="elysia",
                force=True,
            )
            self.assertTrue(deleted["deleted"])
            release.set()
            worker.join(timeout=5)

        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        row = self.db.query_one(
            "SELECT lifecycle FROM memories WHERE id = ?", (memory.id,)
        )
        self.assertEqual(row["lifecycle"], "DELETED")

    @staticmethod
    def _insert_duplicate_hash(db: Database, digest: str) -> None:
        db.execute(
            """
            INSERT INTO memories
            (id, subject_id, mem_type, content, summary, source_type, confidence,
             importance, context_score, stability, personal, emotion, quality,
             usage_score, retention_strength, stability_multiplier, retention_score,
             retrieval_score, lifecycle, reinforcement, protection_level,
             privacy_level, tags, content_hash, version, created_at, updated_at,
             access_count)
            VALUES ('mem-duplicate-hash', 'elysia', 'user', '重复内容', '重复内容',
                    'USER_PROVIDED', 0.6, 0.5, 0.5, 0.5, 0.5, 0.0, 0.5,
                    0.0, 1.0, 1.0, 0.0, 0.0, 'ACTIVE', 0, 'normal', 'normal',
                    '[]', ?, 1, '2026-01-01T00:00:00', '2026-01-01T00:00:00', 0)
            """,
            (digest,),
        )

    def test_active_content_hash_has_unique_constraint(self) -> None:
        memory = self.memory.write(self._candidate("活动记忆内容哈希必须唯一"))
        digest = self.db.query_one(
            "SELECT content_hash FROM memories WHERE id = ?", (memory.id,)
        )["content_hash"]
        with self.assertRaises(sqlite3.IntegrityError):
            self._insert_duplicate_hash(self.db, digest)

    def test_existing_duplicates_block_startup_until_maintenance_runs(self) -> None:
        path = self.harness.root / "legacy-duplicates.db"
        legacy_db = Database(path)
        legacy_manager = MemoryManager(legacy_db, self.harness.settings)
        try:
            legacy_db.execute("DROP INDEX IF EXISTS idx_memories_active_content_hash")
            memory = legacy_manager.write(self._candidate("旧库重复哈希迁移"))
            digest = legacy_db.query_one(
                "SELECT content_hash FROM memories WHERE id = ?", (memory.id,)
            )["content_hash"]
            self._insert_duplicate_hash(legacy_db, digest)
        finally:
            legacy_db._conn.close()

        with self.assertRaisesRegex(RuntimeError, "dedupe_memories"):
            Database(path)

        root = Path(__file__).resolve().parents[1]
        applied = subprocess.run(
            [sys.executable, str(root / "scripts" / "dedupe_memories.py"),
             "--db", str(path), "--apply"],
            cwd=root, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(applied.returncode, 0, applied.stderr)

        reopened = Database(path)
        try:
            active = reopened.query_one(
                "SELECT COUNT(*) AS count FROM memories WHERE content_hash = ? "
                "AND lifecycle NOT IN ('DELETED', 'ARCHIVED')",
                (digest,),
            )
            archived = reopened.query_one(
                "SELECT COUNT(*) AS count FROM memories WHERE content_hash = ? "
                "AND lifecycle = 'ARCHIVED'",
                (digest,),
            )
            index = reopened.query_one(
                "SELECT name FROM sqlite_master WHERE type = 'index' "
                "AND name = 'idx_memories_active_content_hash'"
            )
            self.assertEqual(active["count"], 1)
            self.assertEqual(archived["count"], 1)
            self.assertIsNotNone(index)
        finally:
            reopened._conn.close()

    def test_dedupe_script_dry_run_then_apply_creates_backup(self) -> None:
        path = self.harness.root / "script-dedupe.db"
        legacy_db = Database(path)
        legacy_manager = MemoryManager(legacy_db, self.harness.settings)
        try:
            legacy_db.execute("DROP INDEX IF EXISTS idx_memories_active_content_hash")
            memory = legacy_manager.write(self._candidate("维护脚本重复哈希预演"))
            digest = legacy_db.query_one(
                "SELECT content_hash FROM memories WHERE id = ?", (memory.id,)
            )["content_hash"]
            self._insert_duplicate_hash(legacy_db, digest)
        finally:
            legacy_db._conn.close()

        root = Path(__file__).resolve().parents[1]
        command = [sys.executable, str(root / "scripts" / "dedupe_memories.py"),
                   "--db", str(path)]
        dry_run = subprocess.run(
            command, cwd=root, capture_output=True, text=True, encoding="utf-8"
        )
        self.assertEqual(dry_run.returncode, 0, dry_run.stderr)
        self.assertIn("待归档重复记忆：1 条", dry_run.stdout)
        self.assertFalse(list(path.parent.glob(f"{path.name}.pre-dedupe-*.bak")))

        applied = subprocess.run(
            [*command, "--apply"], cwd=root, capture_output=True, text=True,
            encoding="utf-8",
        )
        self.assertEqual(applied.returncode, 0, applied.stderr)
        backups = list(path.parent.glob(f"{path.name}.pre-dedupe-*.bak"))
        self.assertEqual(len(backups), 1)

        reopened = Database(path)
        try:
            active = reopened.query_one(
                "SELECT COUNT(*) AS count FROM memories WHERE content_hash = ? "
                "AND lifecycle NOT IN ('DELETED', 'ARCHIVED')",
                (digest,),
            )
            archived = reopened.query_one(
                "SELECT COUNT(*) AS count FROM memories WHERE content_hash = ? "
                "AND lifecycle = 'ARCHIVED'",
                (digest,),
            )
            self.assertEqual(active["count"], 1)
            self.assertEqual(archived["count"], 1)
        finally:
            reopened._conn.close()

    def test_concurrent_writes_reuse_one_memory_across_connections(self) -> None:
        content = "两个数据库连接并发写入同一内容"
        candidate = self._candidate(content)
        second_db = Database(self.harness.settings.db_path)
        second_manager = MemoryManager(second_db, self.harness.settings)
        barrier = threading.Barrier(2)
        first_query_one = self.db.query_one
        second_query_one = second_db.query_one

        def synchronized(query_one):
            waited = False

            def wrapper(sql, params=None):
                nonlocal waited
                if "content_hash" in sql and "SELECT * FROM memories" in sql and not waited:
                    waited = True
                    barrier.wait(timeout=5)
                return query_one(sql, params)
            return wrapper

        try:
            with patch.object(
                self.db, "query_one", side_effect=synchronized(first_query_one)
            ), patch.object(
                second_db, "query_one", side_effect=synchronized(second_query_one)
            ):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    first = pool.submit(self.memory.write, candidate)
                    second = pool.submit(second_manager.write, candidate)
                    memories = [first.result(timeout=10), second.result(timeout=10)]
        finally:
            second_db._conn.close()

        self.assertEqual(len({memory.id for memory in memories}), 1)
        count = self.db.query_one(
            "SELECT COUNT(*) AS count FROM memories WHERE content_hash = ? "
            "AND lifecycle NOT IN ('DELETED', 'ARCHIVED')",
            (self.db.query_one(
                "SELECT content_hash FROM memories WHERE id = ?",
                (memories[0].id,),
            )["content_hash"],),
        )
        self.assertEqual(count["count"], 1)


if __name__ == "__main__":
    unittest.main()
