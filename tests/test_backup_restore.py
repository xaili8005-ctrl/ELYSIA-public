"""M06 记忆长期稳定性——备份与恢复演练（手册 9.2 / 12.3）。

验证链路：恢复备份时点的普通记忆，同时保留备份之后已经确认的彻底删除；
另验证恢复出的备份文件可作为独立数据库打开（重启后记忆仍可读）。
"""
from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from storage.database import Database
from tests.helpers import SystemHarness


class BackupRestoreDrillTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.system = self.harness.system
        self.manager = self.system.memory
        self.backup_dir = self.harness.root / "data" / "backups"

    def tearDown(self) -> None:
        self.harness.close()

    def _seed(self, content: str) -> str:
        from memory.memory_types import MemoryCandidate

        return self.manager.write(MemoryCandidate(
            content=content, mem_type="user",
            source_type="USER_PROVIDED", summary=content,
        )).id

    def _snapshot(self) -> list[tuple[str, str, float]]:
        rows = self.system.db.query(
            "SELECT id, content, confidence FROM memories "
            "WHERE lifecycle != 'DELETED' ORDER BY id"
        )
        return [(r["id"], r["content"], round(r["confidence"], 6)) for r in rows]

    def test_backup_then_restore_rolls_back_and_keeps_memory_readable(self):
        first = self._seed("我对花粉过敏。")
        kept = self._seed("我喜欢晨间阅读。")
        before = self._snapshot()
        self.assertTrue(before)

        backup = self.system.backups.create("m06-drill")
        self.assertTrue(Path(backup).exists(), "备份文件应生成")

        # 备份后发生变更：主体确认彻底删除第一条，并新增一条普通记忆。
        self.system.elysia.decide_memory_deletion(first, "full_delete", "演练：确认删除")
        self._seed("演练期间新增的记忆，不应在恢复后出现。")
        self.assertNotEqual(self._snapshot(), before)

        self.system.backups.restore(backup)
        self.assertEqual(self._snapshot(), [row for row in before if row[0] != first])
        self.assertEqual(self.manager.get(kept).content, "我喜欢晨间阅读。")
        with self.assertRaises(KeyError):
            self.manager.get(first)

    def test_backup_file_opens_as_independent_database(self):
        self._seed("重启后仍应可读的记忆。")
        backup = self.system.backups.create("m06-reopen")

        # 用全新连接打开备份文件，模拟程序重启后从备份读取
        reopened = Database(backup)
        try:
            rows = reopened.query(
                "SELECT content FROM memories WHERE lifecycle != 'DELETED'"
            )
            contents = [r["content"] for r in rows]
            self.assertIn("重启后仍应可读的记忆。", contents)
        finally:
            reopened._conn.close()

    def test_restore_missing_file_raises(self):
        with self.assertRaises(FileNotFoundError):
            self.system.backups.restore(self.backup_dir / "不存在的备份.db")

    def test_restore_refuses_open_transaction_and_keeps_connection_usable(self):
        backup = self.system.backups.create("open-transaction")
        with self.assertRaisesRegex(RuntimeError, "未完成事务"):
            with self.system.db.transaction():
                self.system.backups.restore(backup)
        self.assertFalse(self.system.db._conn.in_transaction)
        self.assertTrue(self.system.db.query("SELECT 1 FROM memories") is not None)


    def _enable_group_learning(self) -> str:
        self.harness.settings.qq_group_learning_enabled = True
        manager = self.system.group_materials
        group_key = "c" * 32
        manager.create_policy(group_key)
        now = datetime.now(timezone.utc)
        manager.configure_policy(
            group_key,
            notice_version="notice-backup",
            notice_text="显式提交，人工审阅。",
            announced_at=(now - timedelta(days=2)).isoformat(),
            objection_until=(now - timedelta(days=1)).isoformat(),
            withdrawal_route="联系群管理员撤回",
            admin_authorized_at=(now - timedelta(days=2)).isoformat(),
            enabled=True,
            expected_version=1,
        )
        return group_key

    def _pending_group_material(self, group_key: str, text: str) -> dict:
        manager = self.system.group_materials
        received = manager.create_material(
            group_key,
            sanitized_text=text,
            idempotency_key=hashlib.sha256(text.encode()).hexdigest(),
        )
        extracting = manager.claim_extraction(received["id"], expected_version=1)
        return manager.complete_extraction(
            received["id"],
            expected_version=extracting["version"],
            draft={"title": "备份假设", "statement": text, "tags": [], "confidence": 0.2},
        )

    def test_group_backups_sanitize_pending_content_but_keep_approved_hypothesis(self):
        group_key = self._enable_group_learning()
        manager = self.system.group_materials
        raw_text = "BACKUP_RAW_SENTINEL_" + "R" * 256
        draft_text = "BACKUP_DRAFT_SENTINEL_" + "D" * 256
        approved_text = "APPROVED_GROUP_HYPOTHESIS_SENTINEL"
        manager.create_material(
            group_key,
            sanitized_text=raw_text,
            idempotency_key=hashlib.sha256(b"backup-received").hexdigest(),
        )
        self._pending_group_material(group_key, draft_text)
        approved_pending = self._pending_group_material(group_key, approved_text)
        approved = manager.approve_material(
            approved_pending["id"], expected_version=approved_pending["version"],
            reviewer="reviewer",
        )
        backup = self.system.backups.create("group-sanitized")
        exported = self.system.backups.export_copy(self.harness.root / "exported.db")
        for path in (backup, exported):
            artifacts = [path.read_bytes()]
            for suffix in ("-wal", "-shm", "-journal"):
                sidecar = Path(str(path) + suffix)
                if sidecar.exists():
                    artifacts.append(sidecar.read_bytes())
            raw_bytes = b"".join(artifacts)
            self.assertNotIn(raw_text.encode(), raw_bytes)
            self.assertNotIn(draft_text.encode(), raw_bytes)
            self.assertIn(approved_text.encode(), raw_bytes)
            with sqlite3.connect(path) as connection:
                rows = connection.execute(
                    "SELECT status, input_text, draft_json FROM qq_group_materials"
                ).fetchall()
                self.assertTrue(all(row[1] is None and row[2] is None for row in rows))
                content = connection.execute(
                    "SELECT content FROM memories WHERE id = ?", (approved["memory_id"],)
                ).fetchone()[0]
                self.assertEqual(content, approved_text)

    def test_restore_replays_group_tombstones_and_preserves_policy_state(self):
        group_key = self._enable_group_learning()
        manager = self.system.group_materials
        pending = self._pending_group_material(group_key, "恢复不得复活的待审内容")
        backup = self.system.backups.create("before-group-reject")
        manager.reject_material(
            pending["id"], expected_version=pending["version"], reviewer="reviewer"
        )
        self.system.backups.restore(backup)
        restored = manager.get_material(pending["id"])
        self.assertEqual(restored["status"], "REJECTED")
        self.assertIsNone(restored["draft_json"])

        pending = self._pending_group_material(group_key, "恢复不得复活的已批准假设")
        approved = manager.approve_material(
            pending["id"], expected_version=pending["version"], reviewer="reviewer"
        )
        backup = self.system.backups.create("before-group-revoke")
        manager.revoke_material(
            approved["id"], expected_version=approved["version"], reviewer="reviewer"
        )
        manager.set_policy_enabled(group_key, enabled=False, expected_version=2)
        self.system.backups.restore(backup)
        self.assertEqual(manager.get_material(approved["id"])["status"], "REVOKED")
        deleted = self.manager.get(approved["memory_id"], include_deleted=True)
        self.assertEqual(deleted.content, "")
        self.assertEqual(deleted.lifecycle, "DELETED")
        self.assertEqual(manager.get_policy(group_key)["enabled"], 0)
        with sqlite3.connect(self.system.db.path) as connection:
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_purged_group_tombstones_block_old_backup_resurrection(self):
        group_key = self._enable_group_learning()
        manager = self.system.group_materials
        pending = self._pending_group_material(group_key, "已清理的拒绝材料")
        before_reject = self.system.backups.create("before-purged-reject")
        manager.reject_material(
            pending["id"], expected_version=pending["version"], reviewer="reviewer"
        )
        real_clock = manager.clock
        manager.clock = lambda: datetime.now(timezone.utc) + timedelta(days=100)
        try:
            manager.cleanup_due()
        finally:
            manager.clock = real_clock
        with self.assertRaises(KeyError):
            manager.get_material(pending["id"])
        self.system.backups.restore(before_reject)
        with self.assertRaises(KeyError):
            manager.get_material(pending["id"])

        pending = self._pending_group_material(group_key, "已清理的撤销假设")
        approved = manager.approve_material(
            pending["id"], expected_version=pending["version"], reviewer="reviewer"
        )
        before_revoke = self.system.backups.create("before-purged-revoke")
        manager.revoke_material(
            approved["id"], expected_version=approved["version"], reviewer="reviewer"
        )
        manager.clock = lambda: datetime.now(timezone.utc) + timedelta(days=100)
        try:
            manager.cleanup_due()
        finally:
            manager.clock = real_clock
        self.system.backups.restore(before_revoke)
        with self.assertRaises(KeyError):
            manager.get_material(approved["id"])
        deleted = self.manager.get(approved["memory_id"], include_deleted=True)
        self.assertEqual(deleted.content, "")
        self.assertEqual(deleted.lifecycle, "DELETED")
        tombstones = self.system.db.query("SELECT * FROM qq_group_material_tombstones")
        self.assertTrue(all(set(row.keys()) == {"material_id", "memory_id"} for row in tombstones))

    def test_restore_lock_prevents_concurrent_revocation_from_being_overwritten(self):
        group_key = self._enable_group_learning()
        manager = self.system.group_materials
        pending = self._pending_group_material(group_key, "恢复竞态中的撤销假设")
        approved = manager.approve_material(
            pending["id"], expected_version=pending["version"], reviewer="reviewer"
        )
        backup = self.system.backups.create("before-concurrent-revoke")
        entered = threading.Event()
        release = threading.Event()
        revoke_started = threading.Event()
        original_copy = self.system.db._copy_restore_source

        def paused_copy():
            entered.set()
            if not release.wait(5):
                raise TimeoutError("restore test release timed out")
            return original_copy()

        def revoke_policy():
            revoke_started.set()
            return manager.revoke_policy(
                group_key, expected_version=2, reviewer="reviewer"
            )

        with patch.object(self.system.db, "_copy_restore_source", side_effect=paused_copy):
            with ThreadPoolExecutor(max_workers=2) as pool:
                restore_future = pool.submit(self.system.backups.restore, backup)
                self.assertTrue(entered.wait(5))
                revoke_future = pool.submit(revoke_policy)
                try:
                    self.assertTrue(revoke_started.wait(5))
                    with self.assertRaises(FutureTimeoutError):
                        revoke_future.result(timeout=0.1)
                finally:
                    release.set()
                restore_future.result(timeout=5)
                revoked = revoke_future.result(timeout=5)
        self.assertTrue(revoked["revoked_at"])
        self.assertEqual(manager.get_material(approved["id"])["status"], "REVOKED")
        deleted = self.manager.get(approved["memory_id"], include_deleted=True)
        self.assertEqual(deleted.content, "")
        self.assertEqual(deleted.lifecycle, "DELETED")


class DatabaseMigrationTests(unittest.TestCase):
    def test_failed_column_migration_rolls_back_earlier_columns(self):
        schema = """
        CREATE TABLE IF NOT EXISTS memories (
            id TEXT PRIMARY KEY, mem_type TEXT, lifecycle TEXT, created_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_memories_type ON memories(mem_type);
        CREATE INDEX IF NOT EXISTS idx_memories_lifecycle ON memories(lifecycle);
        CREATE INDEX IF NOT EXISTS idx_memories_created ON memories(created_at);
        CREATE TABLE IF NOT EXISTS update_runs (
            id TEXT PRIMARY KEY, request_id TEXT, started_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_update_runs_request
            ON update_runs(request_id, started_at);
        """
        connections = []

        class FailingMigrationDatabase(Database):
            def init_schema(self):
                connections.append(self._conn)
                memory_alters = 0

                def authorize(action, database, table, trigger, column):
                    nonlocal memory_alters
                    if action == sqlite3.SQLITE_ALTER_TABLE and table == "memories":
                        memory_alters += 1
                        if memory_alters == 2:
                            return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK

                self._conn.set_authorizer(authorize)
                super().init_schema()

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.db"
            connection = sqlite3.connect(path)
            try:
                connection.executescript(schema)
            finally:
                connection.close()
            try:
                with patch("storage.database.SCHEMA", schema):
                    with self.assertRaises(sqlite3.DatabaseError):
                        FailingMigrationDatabase(path)
                failed = connections[0]
                self.assertFalse(failed.in_transaction)
                columns = {
                    row[1] for row in failed.execute("PRAGMA table_info(memories)")
                }
                self.assertNotIn("evidence", columns)
                self.assertNotIn("version", columns)
            finally:
                for failed in connections:
                    failed.close()


class DatabaseTransactionTests(unittest.TestCase):
    def test_commit_failure_rolls_back_and_releases_transaction(self):
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            db = Database(Path(directory) / "test.db")
            try:
                with self.assertRaises(Exception):
                    with db.transaction(immediate=True):
                        db.execute("PRAGMA defer_foreign_keys=ON")
                        db.execute(
                            "INSERT INTO update_runs "
                            "(id, request_id, started_at, status) VALUES (?, ?, ?, ?)",
                            ("run-bad", "missing-request", "2026-01-01T00:00:00+00:00", "RUNNING"),
                        )
                self.assertFalse(db._conn.in_transaction)
                self.assertEqual(db.query("SELECT * FROM update_runs WHERE id = 'run-bad'"), [])
                with db.transaction():
                    db.execute(
                        "INSERT INTO update_requests "
                        "(id, created_at, source, title, reason, evidence, acceptance, risk_level) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        ("req-ok", "2026-01-01T00:00:00+00:00", "TEST", "t", "r", "[]", "a", "LOW"),
                    )
                self.assertIsNotNone(db.query_one("SELECT * FROM update_requests WHERE id = 'req-ok'"))
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
