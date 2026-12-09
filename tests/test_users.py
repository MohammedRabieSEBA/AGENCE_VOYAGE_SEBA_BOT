import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.database import db_manager
from backend.services import users


class UserFoundationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "database.db"
        for item in (patch.object(db_manager, "ROOT", self.root),
                     patch.object(db_manager, "database_path", return_value=self.path)):
            item.start()
            self.addCleanup(item.stop)
        await db_manager.init_db()

    async def test_duplicate_requests_and_atomic_approval(self):
        results = await asyncio.gather(*[
            users.create_request(42, "user", "First", None, [10, 11]) for _ in range(3)])
        self.assertEqual(sum(results), 1)
        user = await users.get_user(42)
        self.assertEqual(user["status"], "PENDING")
        self.assertEqual((user["max_running"], user["max_days"], user["max_queued"],
                          user["max_attempts"], user["min_interval"], user["priority"]),
                         (3, 1, 5, 100, 60, 50))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM access_requests").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM request_deliveries").fetchone()[0], 2)
        db.close()
        with self.assertRaises(ValueError):
            await users.approve(42, 10, "", "123", None, {})
        with self.assertRaises(ValueError):
            await users.approve(42, 10, "Name", "", None, {})
        with self.assertRaises(ValueError):
            await users.approve(42, 10, "Name", "123", None, {"max_days": 8})
        self.assertEqual((await users.get_user(42))["status"], "PENDING")
        decisions = await asyncio.gather(*[
            users.approve(42, actor, "Name", "123", None, {"max_days": 7})
            for actor in (10, 11)])
        self.assertEqual(sum(decisions), 1)
        self.assertEqual((await users.get_user(42))["status"], "AUTHORIZED")
        with sqlite3.connect(self.path) as db:
            self.assertEqual(
                [row[0] for row in db.execute("SELECT action FROM admin_audit ORDER BY id")],
                ["ACCESS_REQUEST_CREATED", "USER_APPROVED"])
        db.close()

    async def test_v1_migration_preserves_profiles(self):
        legacy = self.root / "old.db"
        with sqlite3.connect(legacy) as db:
            db.execute("CREATE TABLE profiles (profile_code TEXT, user_id INTEGER, payload TEXT, airline_filter TEXT, PRIMARY KEY(user_id,profile_code))")
            db.execute("INSERT INTO profiles VALUES ('OLD', 123, '{}', '')")
            db.execute("PRAGMA user_version=1")
        db.close()
        with patch.object(db_manager, "database_path", return_value=legacy):
            await db_manager.init_db()
            await db_manager.init_db()
            self.assertEqual(await db_manager.get_profile("OLD", 123), ({}, ""))
            self.assertIsNone(await users.get_user(123))
        backups = list((self.root / "backend" / "backups").glob("volz-before-v2-*.db"))
        self.assertEqual(len(backups), 1)


if __name__ == "__main__":
    unittest.main()
