"""通用表操作封装，减少各模块重复的 SQL 样板。"""
from __future__ import annotations

from typing import Any, Sequence

from storage.database import Database


class Repository:
    def __init__(self, db: Database) -> None:
        self.db = db

    def insert(self, table: str, values: dict[str, Any]) -> None:
        columns = ", ".join(values.keys())
        placeholders = ", ".join("?" for _ in values)
        self.db.execute(
            f"INSERT INTO {table} ({columns}) VALUES ({placeholders})",
            list(values.values()),
        )

    def insert_or_replace(self, table: str, values: dict[str, Any]) -> None:
        columns = ", ".join(values.keys())
        placeholders = ", ".join("?" for _ in values)
        self.db.execute(
            f"INSERT OR REPLACE INTO {table} ({columns}) VALUES ({placeholders})",
            list(values.values()),
        )

    def update(
        self,
        table: str,
        values: dict[str, Any],
        where: str,
        params: Sequence[Any],
    ) -> int:
        assignments = ", ".join(f"{key}=?" for key in values)
        cursor = self.db.execute(
            f"UPDATE {table} SET {assignments} WHERE {where}",
            list(values.values()) + list(params),
        )
        return cursor.rowcount

    def fetch_one(self, sql: str, params: Sequence[Any] | None = None) -> dict | None:
        row = self.db.query_one(sql, params)
        return dict(row) if row else None

    def fetch_all(self, sql: str, params: Sequence[Any] | None = None) -> list[dict]:
        return [dict(row) for row in self.db.query(sql, params)]

    def delete(self, table: str, where: str, params: Sequence[Any]) -> int:
        cursor = self.db.execute(f"DELETE FROM {table} WHERE {where}", list(params))
        return cursor.rowcount
