from __future__ import annotations

import sqlite3
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from storage.database import Database, migrate_schema
from tests.helpers import SystemHarness


class BackupRestoreSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.addCleanup(self.harness.close)
        self.system = self.harness.system
        self.db = self.harness.db
        self.backups = self.system.backups

    def _seed(self, content: str) -> str:
        from memory.memory_types import MemoryCandidate

        return self.system.memory.write(MemoryCandidate(
            content=content,
            mem_type="user",
            source_type="USER_PROVIDED",
            summary=content,
        )).id

    def test_deleted_memory_survives_repeated_older_restores(self) -> None:
        old = self.backups.create("before_memory")
        memory_id = self._seed("synthetic personal memory")
        with_memory = self.backups.create("with_memory")
        self.assertTrue(self.system.elysia.decide_memory_deletion(memory_id, "full_delete")["deleted"])
        self.backups.restore(old)
        self.backups.restore(with_memory)
        deleted = self.system.memory.get(memory_id, include_deleted=True)
        self.assertEqual((deleted.lifecycle, deleted.content, deleted.summary), ("DELETED", "", ""))
        for table in ("memory_reviews", "memory_revisions", "memory_vectors"):
            self.assertIsNone(self.db.query_one(f"SELECT 1 FROM {table} WHERE memory_id=?", (memory_id,)))

    def test_revoked_consent_survives_repeated_older_restores(self) -> None:
        memory_id = self._seed("synthetic consent fixture")
        old = self.backups.create("before_consent")
        granted = self.system.elysia.request_memory_access(
            "user", [memory_id], requester_kind="user", requested_level="A2"
        )
        consent_id = granted["consent_id"]
        self.assertTrue(self.system.msm.validate_consent(consent_id, memory_id)[0])
        with_consent = self.backups.create("with_consent")
        self.system.msm.revoke_consent(consent_id)
        self.backups.restore(old)
        self.backups.restore(with_consent)
        self.assertFalse(self.system.msm.validate_consent(consent_id, memory_id)[0])
        row = self.db.query_one("SELECT revoked FROM memory_permissions WHERE consent_id=?", (consent_id,))
        self.assertEqual(row["revoked"], 1)

    def test_migration_backfills_legacy_deleted_and_revoked_rows(self) -> None:
        memory_id = self._seed("synthetic legacy fixture")
        grant = self.system.elysia.request_memory_access(
            "user", [memory_id], requester_kind="user", requested_level="A2"
        )
        consent_id = grant["consent_id"]
        self.system.msm.revoke_consent(consent_id)
        self.system.elysia.decide_memory_deletion(memory_id, "full_delete")
        for table in ("memory_tombstones", "memory_consent_revocations"):
            self.db.execute(f"DROP TABLE {table}")
        self.db.init_schema()
        self.db.init_schema()
        self.assertEqual(self.db.query_one("SELECT memory_id FROM memory_tombstones")[0], memory_id)
        self.assertEqual(self.db.query_one("SELECT consent_id FROM memory_consent_revocations")[0], consent_id)

    def test_restore_before_optional_group_schema(self):
        from memory.group_memory import ensure_group_memory_schema

        backup = self.backups.create("before_group_schema")
        with self.db.transaction() as connection:
            ensure_group_memory_schema(connection)
        self.backups.restore(backup)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM qq_group_memory_entries")[0], 0)

    def _snapshot(self) -> list[tuple]:
        rows = self.db.query(
            "SELECT id, content, lifecycle FROM memories ORDER BY id"
        )
        return [tuple(row) for row in rows]

    def test_restore_exclusive_lock_blocks_other_connection_writes(self) -> None:
        self._seed("恢复锁测试原始记忆")
        goal = self.system.goals.create_goal("恢复锁测试目标")
        backup = self.backups.create("exclusive-lock")
        second_db = Database(self.db.path)
        entered = threading.Event()
        release = threading.Event()
        original_exclusive = self.db.exclusive

        @contextmanager
        def paused_exclusive(*, finalize=None, disable_foreign_keys=False):
            with original_exclusive(
                finalize=finalize,
                disable_foreign_keys=disable_foreign_keys,
            ):
                entered.set()
                if not release.wait(5):
                    raise TimeoutError("restore lock test release timed out")
                yield

        try:
            with patch.object(self.db, "exclusive", new=paused_exclusive):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    restore_future = pool.submit(self.backups.restore, backup)
                    try:
                        self.assertTrue(entered.wait(timeout=5))
                        write_future = pool.submit(
                            second_db.execute,
                            "UPDATE goals SET title = ? WHERE goal_id = ?",
                            ("恢复期间的外部写入", goal["goal_id"]),
                        )
                        with self.assertRaises(FutureTimeoutError):
                            write_future.result(timeout=0.1)
                    finally:
                        release.set()
                    restore_future.result(timeout=5)
                    write_future.result(timeout=5)
        finally:
            second_db._conn.close()

        self.assertEqual(
            self.system.goals.get(goal["goal_id"])["title"], "恢复期间的外部写入"
        )

    def _schema_snapshot(self, db: Database) -> dict[str, list[str]]:
        tables = [
            row["name"] for row in db.query(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        return {
            table: sorted(
                row["name"] for row in db.query(f'PRAGMA table_info("{table}")')
            )
            for table in tables
        }

    def test_old_backup_restore_runs_full_idempotent_migrations(self) -> None:
        self._seed("旧备份迁移测试记忆")
        backup = self.backups.create("legacy-schema")
        with sqlite3.connect(backup) as connection:
            connection.execute("DROP TABLE memory_revisions")
            connection.execute("ALTER TABLE memories DROP COLUMN evidence")
            connection.execute("ALTER TABLE memories DROP COLUMN version")
            connection.execute("ALTER TABLE update_runs DROP COLUMN release_result")
            connection.execute("ALTER TABLE goals DROP COLUMN user_authorized")
            connection.execute("ALTER TABLE goals DROP COLUMN authorized_at")
            connection.execute("ALTER TABLE goals DROP COLUMN execution_lease_owner")
            connection.execute("ALTER TABLE goals DROP COLUMN execution_lease_until")
            connection.execute("DROP INDEX idx_memories_active_content_hash")
        with sqlite3.connect(backup) as check:
            check.row_factory = sqlite3.Row
            migrate_schema(check, str(backup))
            goal_columns = {
                row["name"] for row in check.execute("PRAGMA table_info(goals)")
            }
        self.assertIn("user_authorized", goal_columns)
        self.assertIn("execution_lease_until", goal_columns)

        fresh_harness = SystemHarness()
        try:
            expected = self._schema_snapshot(fresh_harness.db)
        finally:
            fresh_harness.close()

        self.backups.restore(backup)
        self.assertEqual(self._schema_snapshot(self.db), expected)
        index = self.db.query_one(
            "SELECT name FROM sqlite_master WHERE type = 'index' "
            "AND name = 'idx_memories_active_content_hash'"
        )
        self.assertIsNotNone(index)

        self.backups.restore(backup)
        self.assertEqual(self._schema_snapshot(self.db), expected)
        self.assertEqual(
            self.system.memory.search("旧备份迁移测试记忆")[0].memory.content,
            "旧备份迁移测试记忆",
        )

    def test_restore_lock_covers_safety_snapshot_and_final_replace(self) -> None:
        from storage.database import migrate_schema

        self._seed("恢复锁范围测试")
        self.db.execute(
            "INSERT INTO qq_group_policy_watermarks "
            "(group_key, policy_version, enabled, revoked_at, updated_at) "
            "VALUES ('lock-group', 1, 1, NULL, '2026-01-01T00:00:00+00:00')"
        )
        backup = self.backups.create("snapshot-lock")
        second_db = Database(self.db.path)
        entered = threading.Event()
        release = threading.Event()
        write_started = threading.Event()
        write_finished = threading.Event()

        def paused_migrate(connection, database_path):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("migration release timed out")
            return migrate_schema(connection, database_path)

        def write_watermark():
            write_started.set()
            second_db.execute(
                "UPDATE qq_group_policy_watermarks SET policy_version = 2 "
                "WHERE group_key = 'lock-group'"
            )
            write_finished.set()

        try:
            with patch(
                "storage.backup_manager.migrate_schema", side_effect=paused_migrate
            ):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    restore_future = pool.submit(self.backups.restore, backup)
                    try:
                        self.assertTrue(entered.wait(timeout=5))
                        write_future = pool.submit(write_watermark)
                        self.assertTrue(write_started.wait(timeout=5))
                        with self.assertRaises(FutureTimeoutError):
                            write_future.result(timeout=0.1)
                    finally:
                        release.set()
                    restore_future.result(timeout=5)
                    write_future.result(timeout=5)
        finally:
            second_db._conn.close()

        self.assertTrue(write_finished.is_set())
        row = self.db.query_one(
            "SELECT policy_version FROM qq_group_policy_watermarks "
            "WHERE group_key = 'lock-group'"
        )
        self.assertEqual(row["policy_version"], 2)

    def test_restore_failure_does_not_discard_writes_after_rollback_snapshot(self) -> None:
        self._seed("锁前写入保留测试")
        backup = self.backups.create("rollback-stale-write")
        second_db = Database(self.db.path)
        original_create = self.backups._create_rollback_point
        original_copy = self.db._copy_restore_source
        copy_calls = 0

        def create_then_write():
            rollback = original_create()
            second_db.execute(
                "INSERT INTO runtime_flags (key, value, updated_at) "
                "VALUES ('review-write-marker', 'keep', '2026-01-01T00:00:00+00:00')"
            )
            return rollback

        def fail_copy():
            nonlocal copy_calls
            copy_calls += 1
            original_copy()
            if copy_calls == 1:
                raise RuntimeError("simulated restore failure")

        try:
            with patch.object(
                self.backups, "_create_rollback_point", side_effect=create_then_write
            ), patch.object(self.db, "_copy_restore_source", side_effect=fail_copy):
                with self.assertRaisesRegex(RuntimeError, "simulated restore failure"):
                    self.backups.restore(backup)
        finally:
            second_db._conn.close()

        marker = self.db.query_one(
            "SELECT value FROM runtime_flags WHERE key = 'review-write-marker'"
        )
        self.assertEqual(marker["value"], "keep")

    def test_successful_restore_removes_private_rollback_copy(self) -> None:
        self._seed("成功恢复后应清理回滚副本")
        backup = self.backups.create("rollback-cleanup")

        self.backups.restore(backup)

        self.assertIsNone(self.backups.last_rollback_backup)
        self.assertEqual(
            list((self.backups.backup_dir / "rollback").glob("*.db")),
            [],
        )
        self.assertFalse(any(
            path.name.startswith("pre-restore-")
            for path in self.backups.list()
        ))

    def test_restore_failure_rolls_back_to_pre_restore_snapshot(self) -> None:
        self._seed("恢复前原始记忆")
        backup = self.backups.create("rollback-source")
        self._seed("恢复前新增记忆")
        before = self._snapshot()
        original_copy = self.db._copy_restore_source
        calls = 0

        def fail_after_first_copy():
            nonlocal calls
            calls += 1
            original_copy()
            if calls == 1:
                raise RuntimeError("simulated failure after restore")

        with patch.object(
            self.db, "_copy_restore_source", side_effect=fail_after_first_copy
        ):
            with self.assertRaisesRegex(RuntimeError, "simulated failure after restore"):
                self.backups.restore(backup)

        self.assertEqual(self._snapshot(), before)
        rollback_files = list(
            (self.backups.backup_dir / "rollback").glob("pre-restore-*.db")
        )
        self.assertTrue(rollback_files)
        self.assertTrue(all(path.stat().st_size > 0 for path in rollback_files))
        self.assertFalse(any(
            path in rollback_files for path in self.backups.list()
        ))
        with sqlite3.connect(rollback_files[-1]) as connection:
            self.assertEqual(
                connection.execute("PRAGMA foreign_key_check").fetchall(), []
            )


if __name__ == "__main__":
    unittest.main()
