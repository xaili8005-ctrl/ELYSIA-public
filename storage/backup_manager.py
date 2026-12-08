"""数据库备份与恢复（说明书 28、42 节）。

备份用于恢复数据完整性，不能借此强制回滚已经有效形成的自主决定。
恢复操作应在系统停止重要写入或维护窗口执行。
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from core.utils import now, new_id
from memory.group_memory import ensure_group_memory_schema, replay_group_entry_tombstones
from memory.public_safe_profile import ensure_public_safe_schema, replay_public_safe_tombstones
from storage.database import Database, migrate_schema


class BackupManager:
    def __init__(self, db: Database, backup_dir: Path) -> None:
        self.db = db
        self.backup_dir = Path(backup_dir)
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self.last_rollback_backup: Path | None = None
        self.after_restore = None

    @staticmethod
    def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
        return connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone() is not None

    @staticmethod
    def _remove_sqlite_files(path: Path) -> None:
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(str(path) + suffix).unlink(missing_ok=True)

    @staticmethod
    def _prepare_connection(connection: sqlite3.Connection) -> None:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA secure_delete = ON")
        connection.execute("PRAGMA journal_mode = DELETE").fetchone()

    @classmethod
    def _sanitize(cls, connection: sqlite3.Connection) -> None:
        if cls._table_exists(connection, "qq_group_materials"):
            connection.execute(
                "UPDATE qq_group_materials SET input_text = NULL, draft_json = NULL "
                "WHERE input_text IS NOT NULL OR draft_json IS NOT NULL"
            )

    @classmethod
    def _write_sanitized(cls, db: Database, destination: Path) -> None:
        db.backup_to(destination)
        with closing(sqlite3.connect(destination)) as connection:
            cls._prepare_connection(connection)
            with connection:
                cls._sanitize(connection)
            # 重建页并清空空闲页，避免原文以已删除单元格形式残留在文件字节中。
            connection.execute("VACUUM")

    def create(self, label: str = "manual") -> Path:
        name = f"{now().strftime('%Y%m%dT%H%M%S')}_{label}_{new_id()[:8]}.db"
        destination = self.backup_dir / name
        try:
            self._write_sanitized(self.db, destination)
        except BaseException:
            self._remove_sqlite_files(destination)
            raise
        return destination

    def _create_rollback_point(self) -> Path:
        rollback_dir = self.backup_dir / "rollback"
        rollback_dir.mkdir(parents=True, exist_ok=True)
        name = f"pre-restore-{now().strftime('%Y%m%dT%H%M%S')}_{new_id()[:8]}.db"
        destination = rollback_dir / name
        try:
            self.db.backup_to(destination)
            os.chmod(destination, 0o600)
        except BaseException:
            self._remove_sqlite_files(destination)
            raise
        self.last_rollback_backup = destination
        return destination

    def list(self) -> list[Path]:
        return sorted(self.backup_dir.glob("*.db"), reverse=True)

    @staticmethod
    def _rows(connection: sqlite3.Connection, table: str, where: str = "1 = 1") -> list[dict]:
        if not BackupManager._table_exists(connection, table):
            return []
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute(f"SELECT * FROM {table} WHERE {where}")]

    @staticmethod
    def _replace_rows(connection: sqlite3.Connection, table: str, rows: list[dict]) -> None:
        if not rows or not BackupManager._table_exists(connection, table):
            return
        columns = list(rows[0])
        primary_key = [
            column[1]
            for column in connection.execute(f"PRAGMA table_info({table})").fetchall()
            if column[5]
        ]
        if not primary_key:
            raise ValueError(f"恢复表缺少主键: {table}")
        quoted_columns = ", ".join(f'"{column}"' for column in columns)
        placeholders = ", ".join("?" for _ in columns)
        conflict = ", ".join(f'"{column}"' for column in primary_key)
        updates = [column for column in columns if column not in primary_key]
        action = (
            "DO UPDATE SET " + ", ".join(
                f'"{column}" = excluded."{column}"' for column in updates
            )
            if updates else "DO NOTHING"
        )
        statement = (
            f'INSERT INTO "{table}" ({quoted_columns}) VALUES ({placeholders}) '
            f"ON CONFLICT ({conflict}) {action}"
        )
        for row in rows:
            connection.execute(statement, [row[column] for column in columns])

    @classmethod
    def _purge_deleted_memory(cls, connection: sqlite3.Connection, memory_id: str) -> None:
        for table in (
            "memory_relations", "memory_reviews", "memory_revisions",
            "dream_source_links", "memory_vectors",
        ):
            if not cls._table_exists(connection, table):
                continue
            if table == "memory_relations":
                connection.execute(
                    "DELETE FROM memory_relations WHERE from_id = ? OR to_id = ?",
                    (memory_id, memory_id),
                )
            elif table == "dream_source_links":
                connection.execute(
                    "DELETE FROM dream_source_links WHERE content_id = ?", (memory_id,)
                )
            else:
                connection.execute(f"DELETE FROM {table} WHERE memory_id = ?", (memory_id,))
        if cls._table_exists(connection, "memories"):
            connection.execute(
                "UPDATE memories SET content = '', summary = '', lifecycle = 'DELETED', "
                "tags = '[\"deleted\"]', updated_at = ? WHERE id = ?",
                (now().isoformat(), memory_id),
            )
        if cls._table_exists(connection, "memory_conflicts"):
            connection.execute(
                "UPDATE memory_conflicts SET status = 'RESOLVED', resolved_at = ?, "
                "resolution = '记忆删除墓碑回放', resolved_by = 'backup_restore' "
                "WHERE status IN ('PENDING', 'CONFIRMED') "
                "AND (source_memory_id = ? OR target_memory_id = ?)",
                (now().isoformat(), memory_id, memory_id),
            )

        if cls._table_exists(connection, "qq_group_memory_entries"):
            connection.execute(
                "UPDATE qq_group_memory_entries SET status = 'RETRACTED', updated_at = ? "
                "WHERE memory_id = ? AND status <> 'RETRACTED'",
                (now().isoformat(), memory_id),
            )

    @classmethod
    def _backfill_group_safety(cls, connection: sqlite3.Connection) -> None:
        if (
            cls._table_exists(connection, "qq_group_materials")
            and cls._table_exists(connection, "qq_group_material_tombstones")
        ):
            connection.execute(
                """
                INSERT OR IGNORE INTO qq_group_material_tombstones
                (material_id, memory_id)
                SELECT id, memory_id FROM qq_group_materials
                WHERE status IN ('REJECTED', 'EXPIRED', 'WITHDRAWN', 'FAILED', 'REVOKED')
                """
            )

    @staticmethod
    def _apply_policy_watermarks(
        connection: sqlite3.Connection, watermarks: list[dict]
    ) -> None:
        for row in watermarks:
            connection.execute(
                """
                UPDATE qq_group_policies
                SET enabled = ?, revoked_at = ?, policy_version = ?, updated_at = ?
                WHERE group_key = ?
                """,
                (
                    row["enabled"], row["revoked_at"], row["policy_version"],
                    row["updated_at"], row["group_key"],
                ),
            )

    def restore(self, backup_file: Path) -> None:
        """在跨进程独占锁内原子恢复，并保留独立回滚点供人工恢复。"""
        backup_file = Path(backup_file)
        if not backup_file.exists():
            raise FileNotFoundError(backup_file)
        with self.db.locked():
            if self.db._conn.in_transaction:
                raise RuntimeError("当前数据库存在未完成事务，不能恢复备份")
        rollback_point = self._create_rollback_point()
        try:
            self._restore(backup_file)
        except BaseException as restore_error:
            restore_error.add_note(
                f"恢复事务已回滚；人工回滚点保留在 {rollback_point}"
            )
            raise
        else:
            self._remove_sqlite_files(rollback_point)
            self.last_rollback_backup = None
            if self.after_restore is not None:
                self.after_restore()

    def _restore(self, backup_file: Path) -> None:
        """在跨进程独占锁内快照、准备并原子替换数据库。"""
        temporary: Path | None = None
        attached = False

        def finalize() -> None:
            if attached:
                self.db._detach_restore_source()

        try:
            with self.db.exclusive(
                finalize=finalize, disable_foreign_keys=True
            ):
                policies = self._rows(self.db._conn, "qq_group_policies")
                watermarks = self._rows(self.db._conn, "qq_group_policy_watermarks")
                terminal_rows = self._rows(
                    self.db._conn,
                    "qq_group_materials",
                    "status IN ('REJECTED', 'EXPIRED', 'WITHDRAWN', 'FAILED', 'REVOKED')",
                )
                tombstones = self._rows(
                    self.db._conn, "qq_group_material_tombstones"
                )
                public_tombstones = self._rows(self.db._conn, "owner_public_safe_tombstones")
                personal_tombstones = self._rows(self.db._conn, "memory_tombstones")
                revocations = {row["consent_id"]: row for row in self._rows(
                    self.db._conn, "memory_consent_revocations"
                )}
                for row in self._rows(self.db._conn, "memory_permissions", "revoked = 1"):
                    consent_id = row["consent_id"]
                    revocations.setdefault(consent_id, {
                        "consent_id": consent_id,
                        "revoked_at": row["revoked_at"] or row["issued_at"],
                        "actor": None,
                    })
                fusion_breakers = self._rows(
                    self.db._conn, "runtime_flags", "key LIKE 'memory_fusion_halted:%'",
                )
                by_id = {row["material_id"]: row for row in tombstones}
                for row in terminal_rows:
                    row["input_text"] = None
                    row["draft_json"] = None
                    existing = by_id.get(row["id"])
                    if existing is None:
                        by_id[row["id"]] = {
                            "material_id": row["id"], "memory_id": row["memory_id"]
                        }
                    elif row["memory_id"]:
                        existing["memory_id"] = row["memory_id"]
                tombstones = list(by_id.values())
                handle, temporary_name = tempfile.mkstemp(
                    prefix=".restore-", suffix=".db", dir=self.backup_dir
                )
                os.close(handle)
                temporary = Path(temporary_name)
                with closing(sqlite3.connect(backup_file)) as source, closing(
                    sqlite3.connect(temporary)
                ) as target:
                    source.backup(target)
                    target.row_factory = sqlite3.Row
                    migrate_schema(target, str(temporary))
                    self._prepare_connection(target)
                    with target:
                        for table, ensure_schema in (
                            ("qq_group_memory_entries", ensure_group_memory_schema),
                            ("owner_public_safe_profiles", ensure_public_safe_schema),
                        ):
                            if self._table_exists(self.db._conn, table) or self._table_exists(target, table):
                                ensure_schema(self.db._conn)
                                ensure_schema(target)
                        self._backfill_group_safety(target)
                        self._sanitize(target)
                        # A restore must not revive an expired, revoked, or spent execution grant.
                        target.execute("DELETE FROM resource_grants")
                        target.execute("UPDATE goals SET execution_grant_id = NULL WHERE execution_grant_id IS NOT NULL")
                        self._replace_rows(target, "qq_group_policies", policies)
                        target.execute("DELETE FROM qq_group_policy_watermarks")
                        self._replace_rows(
                            target, "qq_group_policy_watermarks", watermarks
                        )
                        self._replace_rows(
                            target, "qq_group_material_tombstones", tombstones
                        )
                        for row in tombstones:
                            target.execute(
                                "DELETE FROM qq_group_materials WHERE id = ?",
                                (row["material_id"],),
                            )
                        self._replace_rows(target, "qq_group_materials", terminal_rows)
                        self._apply_policy_watermarks(target, watermarks)
                        self._replace_rows(target, "memory_tombstones", personal_tombstones)
                        target.executemany(
                            "INSERT INTO memory_consent_revocations (consent_id, revoked_at, actor) "
                            "VALUES (:consent_id, :revoked_at, :actor) "
                            "ON CONFLICT(consent_id) DO UPDATE SET revoked_at = excluded.revoked_at, "
                            "actor = excluded.actor WHERE excluded.revoked_at > memory_consent_revocations.revoked_at",
                            revocations.values(),
                        )
                        target.execute(
                            "UPDATE memory_permissions SET revoked = 1, revoked_at = MAX("
                            "COALESCE(revoked_at, ''), (SELECT revoked_at FROM memory_consent_revocations "
                            "WHERE consent_id = memory_permissions.consent_id)) "
                            "WHERE consent_id IN (SELECT consent_id FROM memory_consent_revocations)"
                        )
                        memory_ids = {row["memory_id"] for row in self._rows(
                            target, "qq_group_material_tombstones", "memory_id IS NOT NULL"
                        )}
                        memory_ids.update(row["memory_id"] for row in self._rows(target, "memory_tombstones"))
                        for memory_id in memory_ids:
                            self._purge_deleted_memory(target, memory_id)
                        if self._table_exists(target, "qq_group_memory_entries"):
                            replay_group_entry_tombstones(target, now().isoformat())
                        if self._table_exists(target, "owner_public_safe_profiles"):
                            for row in public_tombstones:
                                target.execute(
                                    "INSERT INTO owner_public_safe_tombstones VALUES (?, ?, ?) "
                                    "ON CONFLICT(profile_id) DO UPDATE SET "
                                    "source_memory_id=COALESCE(excluded.source_memory_id, source_memory_id), "
                                    "source_purged=MAX(excluded.source_purged, source_purged)",
                                    (row["profile_id"], row["source_memory_id"], row["source_purged"]),
                                )
                            for row in self._rows(target, "owner_public_safe_tombstones"):
                                if row["source_purged"] and row["source_memory_id"]:
                                    self._purge_deleted_memory(target, row["source_memory_id"])
                            replay_public_safe_tombstones(target)
                        self._replace_rows(target, "runtime_flags", fusion_breakers)
                    target.execute("VACUUM")
                    if target.execute("PRAGMA foreign_key_check").fetchall():
                        raise sqlite3.IntegrityError("恢复回放后外键校验失败")
                self.db._attach_restore_source(temporary)
                attached = True
                self.db._copy_restore_source()
        finally:
            if temporary is not None:
                self._remove_sqlite_files(temporary)

    def export_copy(self, destination: Path) -> Path:
        destination = Path(destination)
        if destination.exists() and destination.samefile(self.db.path):
            raise ValueError("导出路径不能与当前数据库相同")
        if any(Path(str(destination) + suffix).exists() for suffix in ("-wal", "-shm")):
            raise ValueError("导出目标存在未关闭的 SQLite 辅助文件")
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.parent / f".{destination.name}.{new_id()[:8]}.tmp"
        try:
            self._write_sanitized(self.db, temporary)
            os.replace(temporary, destination)
        finally:
            self._remove_sqlite_files(temporary)
        return destination
