from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import unittest

from scripts.qq_observation import summarize_outbound_states


class QQObservationTests(unittest.TestCase):
    def setUp(self):
        self.start = datetime(2026, 11, 29, tzinfo=timezone(timedelta(hours=8)))
        self.end = self.start + timedelta(days=1)
        self.labels = {1: "primary", 2: "additional-1"}

    def connect(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        return db

    def create_table(self, db, *, state=True):
        columns = "group_id INTEGER, at REAL, id TEXT"
        if state:
            columns += ", state TEXT"
        columns += ", body TEXT"
        db.execute(f"CREATE TABLE qq_group_outbound ({columns})")

    def test_missing_table_is_reported(self):
        with closing(self.connect()) as db:
            result = summarize_outbound_states(db, self.start, self.end, self.labels)
        self.assertEqual(result["status"], "unavailable_legacy_schema")
        self.assertEqual(result["reason"], "table_missing")

    def test_legacy_table_without_state_is_reported(self):
        with closing(self.connect()) as db:
            self.create_table(db, state=False)
            result = summarize_outbound_states(db, self.start, self.end, self.labels)
        self.assertEqual(result["status"], "unavailable_legacy_schema")
        self.assertEqual(result["reason"], "state_column_missing")

    def test_empty_table_returns_zero_counts(self):
        with closing(self.connect()) as db:
            self.create_table(db)
            result = summarize_outbound_states(db, self.start, self.end, self.labels)
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["groups"], [])
        self.assertEqual(sum(result["totals"].values()), 0)

    def test_known_states_are_grouped_by_group(self):
        with closing(self.connect()) as db:
            self.create_table(db)
            db.executemany(
                "INSERT INTO qq_group_outbound VALUES (?,?,?,?,?)",
                [
                    (1, self.start.timestamp() + 1, "id-a", "pending", "body-a"),
                    (1, self.start.timestamp() + 2, "id-b", "sent", "body-b"),
                    (2, self.start.timestamp() + 3, "id-c", "not_sent", "body-c"),
                    (2, self.start.timestamp() + 4, "id-d", "uncertain", "body-d"),
                ],
            )
            result = summarize_outbound_states(db, self.start, self.end, self.labels)
        self.assertEqual(result["totals"], {
            "pending": 1, "sent": 1, "not_sent": 1, "uncertain": 1, "unknown_or_null": 0,
        })
        self.assertEqual([group["group"] for group in result["groups"]], ["primary", "additional-1"])

    def test_unknown_and_null_states_are_explicit(self):
        with closing(self.connect()) as db:
            self.create_table(db)
            db.executemany(
                "INSERT INTO qq_group_outbound VALUES (?,?,?,?,?)",
                [
                    (1, self.start.timestamp() + 1, "id-a", "mystery", "body-a"),
                    (1, self.start.timestamp() + 2, "id-b", None, "body-b"),
                ],
            )
            result = summarize_outbound_states(db, self.start, self.end, self.labels)
        self.assertEqual(result["totals"]["unknown_or_null"], 2)
        self.assertNotIn("mystery", json.dumps(result))

    def test_date_filter_excludes_other_days(self):
        with closing(self.connect()) as db:
            self.create_table(db)
            db.executemany(
                "INSERT INTO qq_group_outbound VALUES (?,?,?,?,?)",
                [
                    (1, self.start.timestamp() - 1, "before", "sent", "before-body"),
                    (1, self.start.timestamp() + 1, "inside", "sent", "inside-body"),
                    (1, self.end.timestamp(), "after", "sent", "after-body"),
                ],
            )
            result = summarize_outbound_states(db, self.start, self.end, self.labels)
        self.assertEqual(result["totals"]["sent"], 1)

    def test_output_contains_no_ids_bodies_or_unmapped_group_ids(self):
        with closing(self.connect()) as db:
            self.create_table(db)
            db.execute(
                "INSERT INTO qq_group_outbound VALUES (?,?,?,?,?)",
                (99, self.start.timestamp() + 1, "private-message-id", "sent", "private-body"),
            )
            result = summarize_outbound_states(db, self.start, self.end, self.labels)
        output = json.dumps(result)
        self.assertNotIn("private-message-id", output)
        self.assertNotIn("private-body", output)
        self.assertNotIn("99", output)
        self.assertEqual(result["groups"][0]["group"], "unmapped")

    def test_invalid_range_is_rejected(self):
        with closing(self.connect()) as db:
            with self.assertRaises(ValueError):
                summarize_outbound_states(db, self.end, self.start, self.labels)


if __name__ == "__main__":
    unittest.main()
