"""Unit tests for SQLite database persistence and v1 schema migration."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.database import Database
from app.security import SecretBox


class DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "mirror.sqlite3"
        self.box = SecretBox("test-master-secret-key-000111222333")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_v1_database_migration_preserves_progress_and_history(self) -> None:
        # Simulate pre-existing v1 database created by original main.py
        raw_conn = sqlite3.connect(str(self.db_path))
        raw_conn.execute(
            """CREATE TABLE progress (
                pair_key TEXT PRIMARY KEY,
                last_id INTEGER NOT NULL DEFAULT 0
            )"""
        )
        raw_conn.execute(
            """CREATE TABLE copied_messages (
                pair_key TEXT NOT NULL,
                source_message_id INTEGER NOT NULL,
                destination_message_id INTEGER,
                status TEXT NOT NULL,
                error TEXT,
                processed_at INTEGER NOT NULL,
                PRIMARY KEY (pair_key, source_message_id)
            )"""
        )
        raw_conn.execute(
            "INSERT INTO progress(pair_key, last_id) VALUES ('-1001:-1002', 42)"
        )
        raw_conn.execute(
            """INSERT INTO copied_messages
               (pair_key, source_message_id, destination_message_id, status, error, processed_at)
               VALUES ('-1001:-1002', 42, 99, 'copied', NULL, 1700000000)"""
        )
        raw_conn.commit()
        raw_conn.close()

        db = Database(self.db_path, self.box)
        try:
            pair = db.create_pair({"source_ref": "@src", "destination_ref": "-1002"})
            pair_key = db.update_pair_resolution(
                pair["id"], -1001, -1002, "Source", "Dest"
            )
            self.assertEqual(pair_key, "-1001:-1002")

            refreshed = db.get_pair(pair["id"])
            assert refreshed is not None
            self.assertEqual(refreshed["last_message_id"], 42)
            self.assertEqual(refreshed["stats"]["copied"], 1)

            history = db.list_messages(pair_id=pair["id"])
            self.assertEqual(history["total"], 1)
            self.assertEqual(history["items"][0]["source_message_id"], 42)
        finally:
            db.close()

    def test_users_sessions_and_credentials_lifecycle(self) -> None:
        db = Database(self.db_path, self.box)
        try:
            self.assertFalse(db.has_users())
            user = db.create_user("admin", "StrongPass#1")
            self.assertTrue(db.has_users())

            self.assertIsNotNone(db.authenticate_user("ADMIN", "StrongPass#1"))
            self.assertIsNone(db.authenticate_user("admin", "WrongPass#1"))

            tok1, csrf1, _ = db.create_session(user["id"], 24, "127.0.0.1", "TestUA/1")
            tok2, _, _ = db.create_session(user["id"], 24, "127.0.0.2", "TestUA/2")

            s1 = db.get_session(tok1)
            assert s1 is not None
            self.assertEqual(s1["csrf_token"], csrf1)

            sessions = db.list_user_sessions(user["id"], s1["token_hash"])
            self.assertEqual(len(sessions), 2)

            revoked = db.delete_all_user_sessions(
                user["id"], except_token_hash=s1["token_hash"]
            )
            self.assertEqual(revoked, 1)
            self.assertIsNone(db.get_session(tok2))
            self.assertIsNotNone(db.get_session(tok1))

            db.update_user_credentials(
                user["id"], "StrongPass#1", new_password="NewStrongPass#2"
            )
            self.assertIsNotNone(db.authenticate_user("admin", "NewStrongPass#2"))
            self.assertIsNone(db.authenticate_user("admin", "StrongPass#1"))
        finally:
            db.close()

    def test_pair_crud_and_message_pagination(self) -> None:
        db = Database(self.db_path, self.box)
        try:
            pair = db.create_pair(
                {
                    "name": "Tech Feed",
                    "source_ref": "@tech_src",
                    "destination_ref": "-100999",
                    "replace_rules": [{"find": "@old", "replace": "@new"}],
                }
            )
            db.record_message(
                pair["id"], "-1001:-100999", 10, "copied", 100, preview="Hello world"
            )
            db.record_message(
                pair["id"],
                "-1001:-100999",
                11,
                "failed",
                error="Network error",
                preview="Second",
            )
            db.record_message(
                pair["id"], "-1001:-100999", 12, "skipped", error="filtered"
            )

            failed_ids = db.list_failed_message_ids(pair["id"])
            self.assertEqual(failed_ids, [11])

            page = db.list_messages(pair_id=pair["id"], status="failed")
            self.assertEqual(page["total"], 1)
            self.assertEqual(page["items"][0]["source_message_id"], 11)

            search_page = db.list_messages(search="Hello")
            self.assertEqual(search_page["total"], 1)

            db.reset_pair_cursor(pair["id"], new_last_id=5, clear_history=True)
            after_reset = db.get_pair(pair["id"])
            assert after_reset is not None
            self.assertEqual(after_reset["last_message_id"], 5)
            self.assertEqual(db.list_messages(pair_id=pair["id"])["total"], 0)
        finally:
            db.close()

    def test_take_legacy_protected_failed_ids(self) -> None:
        db = Database(self.db_path, self.box)
        try:
            pair = db.create_pair(
                {
                    "name": "Legacy",
                    "source_ref": "@src",
                    "destination_ref": "-100999",
                }
            )
            key = "-1001:-100999"
            old_error = "کانال مبدا دارای محدودیت محافظت محتوا است (دور زده نمی‌شود)."
            db.record_message(pair["id"], key, 20, "failed", error=old_error)
            db.record_message(pair["id"], key, 21, "failed", error="Network error")
            db.record_message(pair["id"], key, 22, "failed", error=old_error)

            self.assertEqual(
                db.take_legacy_protected_failed_ids(pair["id"], limit=1), [20]
            )
            self.assertEqual(db.list_failed_message_ids(pair["id"]), [21, 22])
            self.assertEqual(db.take_legacy_protected_failed_ids(pair["id"]), [22])
            self.assertEqual(db.list_failed_message_ids(pair["id"]), [21])
            self.assertEqual(db.take_legacy_protected_failed_ids(pair["id"]), [])
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
