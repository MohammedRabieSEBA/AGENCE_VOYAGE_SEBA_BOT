"""Offline profile-service checks using the existing isolated workflow fixture."""
import copy
import asyncio
import json
import sqlite3
import tempfile
import unittest
from contextlib import asynccontextmanager, closing
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from backend.database import db_manager
from backend.services import airports, cabins, date_search, dates, profiles, users, volz_api
import test_workflow


class ProfileMigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_v5_backup_migration_and_repeated_initialization(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "v5.db"
            original = json.dumps({"trip_type": "OW", "cabin": "ECONOMY", "adults": 1,
                                   "destinations": [{"origin": "ALG", "destination": "CDG",
                                                     "departure_date": "2026-07-25"}]})
            with closing(sqlite3.connect(path)) as db:
                db.execute("""CREATE TABLE profiles(profile_code TEXT NOT NULL,user_id INTEGER NOT NULL,
                    payload TEXT,airline_filter TEXT,PRIMARY KEY(user_id,profile_code))""")
                db.execute("INSERT INTO profiles VALUES(?,?,?,?)", ("SAME", 20, original, "AH"))
                db.execute("INSERT INTO profiles VALUES(?,?,?,?)", ("SAME", 21, "malformed", None))
                db.execute("CREATE TABLE existing_history(id INTEGER PRIMARY KEY, detail TEXT)")
                db.execute("INSERT INTO existing_history VALUES(1,'keep')")
                db.execute("PRAGMA user_version=5")
                db.commit()
            with patch.object(db_manager, "ROOT", root), patch.object(db_manager, "database_path", return_value=path):
                await db_manager.init_db()
                await db_manager.init_db()
                async with db_manager.connection() as db:
                    version = (await (await db.execute("PRAGMA user_version")).fetchone())[0]
                    rows = await (await db.execute(
                        "SELECT user_id,payload,airline_filter,lifecycle,revision FROM profiles ORDER BY user_id")).fetchall()
                    historic = await (await db.execute("SELECT * FROM existing_history")).fetchall()
                    changes = await (await db.execute("SELECT count(*) FROM profile_history")).fetchone()
                self.assertEqual(version, 9)
                self.assertEqual(rows, [(20, original, "AH", "ACTIVE", 0), (21, "malformed", None, "ACTIVE", 0)])
                self.assertEqual(historic, [(1, "keep")])
                self.assertEqual(changes[0], 0)
                backups = list((root / "backend" / "backups").glob("volz-before-v6-*.db"))
                self.assertEqual(len(backups), 1)
                with closing(sqlite3.connect(backups[0])) as backup:
                    self.assertEqual(backup.execute("PRAGMA user_version").fetchone()[0], 5)
                    self.assertEqual(backup.execute("SELECT count(*) FROM profiles").fetchone()[0], 2)


class ProfileTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_workflow.WorkflowTests.asyncSetUp

    def payload(self):
        return {"trip_type": "OW", "adults": 1, "cabin": "ECONOMY",
                "destinations": [{"origin": "ALG", "destination": "CDG",
                                  "departure_date": "2026-07-25"}]}

    async def limit(self, value):
        user = await users.get_user(20)
        self.assertTrue(await users.update_field(20, 1, "max_days", value, users.snapshot(user)))

    async def raw_profile(self, name):
        async with db_manager.connection() as db:
            return await (await db.execute(
                "SELECT payload,airline_filter,lifecycle,revision FROM profiles WHERE user_id=? AND profile_code=?",
                (20, name))).fetchone()

    async def test_crud_revision_history_and_snapshot(self):
        payload = self.payload()
        await profiles.create(20, 20, "P", payload)
        with self.assertRaises(profiles.Duplicate):
            await profiles.create(20, 20, "P", payload)
        saved = await profiles.get(20, 20, "P")
        snapshot = await profiles.prepare(20, 20, "P")
        edited = copy.deepcopy(payload)
        edited["destinations"][0]["departure_date"] = "2026-07-26"
        await profiles.modify(20, 20, "P", saved["revision"], edited)
        self.assertEqual(snapshot.payload, payload)
        with self.assertRaises(profiles.Conflict):
            await profiles.delete(20, 20, "P", saved["revision"])
        current = await profiles.get(20, 20, "P")
        await profiles.delete(20, 20, "P", current["revision"])
        with self.assertRaises(profiles.Duplicate):
            await profiles.create(20, 20, "P", payload)
        async with db_manager.connection() as db:
            row = await (await db.execute("SELECT count(*) FROM profile_history WHERE user_id=20")).fetchone()
        self.assertEqual(row[0], 2)

    async def test_isolation_and_expiration(self):
        await profiles.create(20, 20, "P", self.payload())
        with self.assertRaises(profiles.Unauthorized):
            await profiles.get(21, 20, "P")
        with patch("backend.services.dates.today", return_value=date(2026, 7, 26)):
            await profiles.archive_all()
            self.assertEqual(await profiles.list_active(20, 20), [])
            with self.assertRaises(profiles.Expired):
                await profiles.prepare(20, 20, "P")

    async def test_history_revision_noop_and_deletion_cannot_reactivate(self):
        payload = self.payload()
        await profiles.create(20, 20, "P", payload, "AH")
        await profiles.modify(20, 20, "P", 0, payload, "AH")
        self.assertEqual((await profiles.get(20, 20, "P"))["revision"], 0)
        changed = copy.deepcopy(payload)
        changed["adults"] = 2
        await profiles.modify(20, 20, "P", 0, changed, "XX")
        await profiles.delete(20, 20, "P", 1)
        await db_manager.save_profile("P", 20, payload, "AH")
        self.assertFalse(await db_manager.save_profile_if_authorized("P", 20, payload, "AH"))
        with self.assertRaises(profiles.Duplicate):
            await profiles.create(20, 20, "P", payload)
        async with db_manager.connection() as db:
            row = await (await db.execute(
                "SELECT payload,airline_filter,lifecycle,revision FROM profiles WHERE user_id=20 AND profile_code='P'")).fetchone()
            history = await (await db.execute(
                "SELECT payload,airline_filter,lifecycle,revision FROM profile_history WHERE user_id=20 ORDER BY id")).fetchall()
        self.assertEqual((json.loads(row[0]), *row[1:]), (changed, "XX", "DELETED", 2))
        self.assertEqual([(json.loads(r[0]), *r[1:]) for r in history],
                         [(payload, "AH", "ACTIVE", 0), (changed, "XX", "ACTIVE", 1)])

    async def test_v6_trigger_repair_preserves_data_and_identity(self):
        await profiles.create(20, 20, "P", self.payload())
        async with db_manager.connection() as db:
            await db.execute("DROP TRIGGER profiles_revision_update")
            await db.execute("""CREATE TRIGGER profiles_revision_update AFTER UPDATE ON profiles
                WHEN NEW.revision=OLD.revision BEGIN UPDATE profiles SET revision=OLD.revision+1
                WHERE user_id=OLD.user_id AND profile_code=OLD.profile_code; END""")
            await db.commit()
        await db_manager.init_db()
        await db_manager.init_db()
        await profiles.modify(20, 20, "P", 0, self.payload())
        self.assertEqual((await self.raw_profile("P"))[3], 0)
        async with db_manager.connection() as db:
            with self.assertRaises(sqlite3.IntegrityError):
                await db.execute("UPDATE profiles SET user_id=21 WHERE user_id=20 AND profile_code='P'")
            await db.rollback()
        self.assertEqual((await profiles.get(20, 20, "P"))["payload"], self.payload())

    async def test_parallel_revisions_allow_only_one_writer(self):
        await profiles.create(20, 20, "P", self.payload())
        first, second = self.payload(), self.payload()
        first["adults"], second["adults"] = 2, 3
        outcomes = await asyncio.gather(profiles.modify(20, 20, "P", 0, first),
                                        profiles.modify(20, 20, "P", 0, second),
                                        return_exceptions=True)
        self.assertEqual(sum(value is None for value in outcomes), 1)
        self.assertEqual(sum(isinstance(value, profiles.Conflict) for value in outcomes), 1)
        self.assertEqual((await profiles.get(20, 20, "P"))["revision"], 1)
        async with db_manager.connection() as db:
            count = (await (await db.execute("SELECT count(*) FROM profile_history WHERE user_id=20")).fetchone())[0]
        self.assertEqual(count, 1)

    async def test_cross_user_and_admin_owner_boundaries(self):
        await users.create_request(21, None, "Other", None, ())
        await users.approve(21, 1, "Other", "123", None, {})
        await profiles.create(20, 20, "P", self.payload())
        with patch.object(profiles, "admin_ids", return_value=(8,)):
            for operation in (profiles.list_active(21, 20), profiles.get(21, 20, "P"),
                              profiles.create(21, 20, "Q", self.payload()),
                              profiles.modify(21, 20, "P", 0, self.payload()),
                              profiles.delete(21, 20, "P", 0),
                              profiles.prepare(21, 20, "P")):
                with self.assertRaises(profiles.Unauthorized):
                    await operation
            await profiles.create(8, 20, "ADMIN", self.payload())
            await profiles.create(21, 21, "P", self.payload(), "OTHER")
            self.assertEqual((await profiles.get(8, 21, "P"))["airline"], "OTHER")
            self.assertEqual((await profiles.get(8, 20, "P"))["airline"], "")
            with self.assertRaises(profiles.Missing):
                await profiles.get(20, 20, "ADMIN_OTHER")
            with self.assertRaises(profiles.Missing):
                await profiles.get(20, 20, "P' OR 1=1 --")
            self.assertEqual((await profiles.get(8, 20, "ADMIN"))["name"], "ADMIN")
            changed = copy.deepcopy(self.payload())
            changed["adults"] = 2
            await profiles.modify(8, 20, "ADMIN", 0, changed, "AH")
            await profiles.delete(8, 20, "ADMIN", 1)
            self.assertEqual([p["name"] for p in await profiles.list_active(8, 21)], ["P"])
            with self.assertRaises(profiles.Unauthorized):
                await profiles.get(True, 20, "P")
            with self.assertRaises(profiles.Unauthorized):
                await profiles.create(9, 20, "X", self.payload())
        self.assertEqual((await self.raw_profile("P"))[2], "ACTIVE")

    async def test_admin_removed_during_validation_cannot_write(self):
        admins = [8]
        entered, release = asyncio.Event(), asyncio.Event()
        original = profiles._validate
        async def paused(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)
        with patch.object(profiles, "admin_ids", side_effect=lambda: tuple(admins)), \
                patch.object(profiles, "_validate", side_effect=paused):
            pending = asyncio.create_task(profiles.create(8, 20, "ADMIN", self.payload()))
            await entered.wait()
            admins.clear()
            release.set()
            with self.assertRaises(profiles.Unauthorized):
                await pending
        self.assertIsNone(await self.raw_profile("ADMIN"))

    async def test_revoked_user_cannot_read_write_or_prepare_even_for_admin(self):
        await profiles.create(20, 20, "P", self.payload())
        await users.change_status(20, 1, "SUSPENDED")
        for operation in (profiles.create(20, 20, "Q", self.payload()),
                          profiles.modify(20, 20, "P", 0, self.payload()),
                          profiles.delete(20, 20, "P", 0),
                          profiles.list_active(20, 20), profiles.prepare(20, 20, "P")):
            with self.assertRaises(profiles.Unauthorized):
                await operation
        with patch.object(profiles, "admin_ids", return_value=(8,)):
            with self.assertRaises(profiles.Unauthorized):
                await profiles.prepare(8, 20, "P")
        self.assertEqual((await self.raw_profile("P"))[2:], ("ACTIVE", 0))

    async def test_revocation_and_limit_changes_waiting_for_write_lock(self):
        await self.limit(3)
        payload = self.payload()
        payload["departure_flexibility"] = {"days": 3}
        async with db_manager.connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute("UPDATE users SET max_days=1 WHERE telegram_id=20")
            pending = asyncio.create_task(profiles.create(20, 20, "P", payload))
            await asyncio.sleep(0.03)
            await db.commit()
        with self.assertRaises(profiles.Invalid):
            await pending
        async with db_manager.connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute("UPDATE users SET status='SUSPENDED' WHERE telegram_id=20")
            pending = asyncio.create_task(profiles.create(20, 20, "Q", self.payload()))
            await asyncio.sleep(0.03)
            await db.commit()
        with self.assertRaises(profiles.Unauthorized):
            await pending
        self.assertIsNone(await self.raw_profile("P"))
        self.assertIsNone(await self.raw_profile("Q"))

    async def test_cabin_change_waiting_for_write_lock(self):
        payload = self.payload()
        payload["cabin"] = "FIRST"
        async with db_manager.connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute("UPDATE cabin_settings SET enabled=0 WHERE classification='INTERNATIONAL' AND cabin='FIRST'")
            pending = asyncio.create_task(profiles.create(20, 20, "P", payload))
            await asyncio.sleep(0.03)
            await db.commit()
        with self.assertRaises(profiles.Invalid):
            await pending
        self.assertIsNone(await self.raw_profile("P"))

    async def test_changes_during_validation_serialize_after_write(self):
        entered, release = asyncio.Event(), asyncio.Event()
        original = profiles._validate
        async def paused(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)
        with patch.object(profiles, "_validate", side_effect=paused):
            save = asyncio.create_task(profiles.create(20, 20, "P", self.payload()))
            await entered.wait()
            revoke = asyncio.create_task(users.change_status(20, 1, "SUSPENDED"))
            await asyncio.sleep(0.03)
            self.assertFalse(revoke.done())
            release.set()
            await save
            self.assertTrue(await revoke)
        with self.assertRaises(profiles.Unauthorized):
            await profiles.prepare(20, 20, "P")
        self.assertEqual((await self.raw_profile("P"))[2], "ACTIVE")

    async def test_duration_and_cabins_revalidated_on_save_and_prepare(self):
        payload = self.payload()
        payload["departure_flexibility"] = {"days": 3}
        with self.assertRaises(profiles.Invalid):
            await profiles.create(20, 20, "P", payload)
        await self.limit(3)
        payload["cabin_selection"] = {"mode": "SELECTED", "classes": ["ECONOMY", "FIRST"]}
        payload.pop("cabin")
        await profiles.create(20, 20, "P", payload, "AH")
        self.assertEqual((await profiles.get(20, 20, "P"))["payload"], payload)
        self.assertEqual((await profiles.prepare(20, 20, "P")).execution.cabins, ("ECONOMY", "FIRST"))
        await self.limit(2)
        with self.assertRaises(profiles.Invalid):
            await profiles.prepare(20, 20, "P")
        await self.limit(3)
        await cabins.set_enabled("INTERNATIONAL", "FIRST", False, 0, 1)
        with self.assertRaises(profiles.Invalid):
            await profiles.prepare(20, 20, "P")
        with self.assertRaises(profiles.Invalid):
            await profiles.modify(20, 20, "P", 0, payload)
        self.assertEqual((await profiles.get(20, 20, "P"))["payload"], payload)

    async def test_dynamic_cabins_and_domestic_configuration(self):
        await airports.add_airport("ALG", None, 1)
        await airports.add_airport("ORN", None, 1)
        payload = self.payload()
        payload["destinations"][0]["destination"] = "ORN"
        payload.pop("cabin")
        payload["cabin_selection"] = {"mode": "ALL"}
        await profiles.create(20, 20, "P", payload)
        first = await profiles.prepare(20, 20, "P")
        self.assertEqual(first.execution.classification, "DOMESTIC")
        self.assertEqual(first.execution.cabins, ("ECONOMY", "FIRST"))
        await cabins.set_enabled("DOMESTIC", "BUSINESS", True, 0, 1)
        second = await profiles.prepare(20, 20, "P")
        self.assertEqual(second.execution.cabins, ("ECONOMY", "BUSINESS", "FIRST"))
        self.assertEqual(first.execution.cabins, ("ECONOMY", "FIRST"))
        self.assertEqual((await profiles.get(20, 20, "P"))["payload"], payload)

    async def test_legacy_and_malformed_history(self):
        legacy = self.payload()
        legacy.update(children=0, held_infants=0, seated_infants=0, luggage_included=1,
                      refundable=0, max_connections=1, sort="price", desc=False, itinerary_stops={})
        await db_manager.save_profile("LEGACY", 20, legacy, "AH")
        async with db_manager.connection() as db:
            await db.execute("INSERT INTO profiles(profile_code,user_id,payload,airline_filter) VALUES(?,?,?,?)",
                             ("BAD", 20, "{broken", ""))
            await db.execute("INSERT INTO profiles(profile_code,user_id,payload,airline_filter) VALUES(?,?,?,?)",
                             ("DEEP", 20, "[" * 1500 + "]" * 1500, ""))
            await db.commit()
        await profiles.archive_all()
        listed = {p["name"]: p for p in await profiles.list_active(20, 20)}
        self.assertEqual(listed["LEGACY"]["payload"], legacy)
        self.assertTrue(listed["BAD"]["invalid"])
        self.assertTrue(listed["DEEP"]["invalid"])
        with self.assertRaises(profiles.Invalid):
            await profiles.prepare(20, 20, "BAD")
        self.assertEqual((await profiles.prepare(20, 20, "LEGACY")).payload, legacy)
        self.assertEqual((await self.raw_profile("BAD"))[0], "{broken")
        # A JSON object with invalid non-date fields must not launch either.
        bad = self.payload()
        bad["adults"] = "many"
        await db_manager.save_profile("BADFIELDS", 20, bad, "")
        with self.assertRaises(profiles.Invalid):
            await profiles.prepare(20, 20, "BADFIELDS")
        self.assertEqual(json.loads((await self.raw_profile("BADFIELDS"))[0]), bad)

    async def test_invalid_payloads_and_fixed_round_trip_rules(self):
        bad = []
        for key, value in (("adults", 0), ("adults", True), ("children", -1),
                           ("max_connections", "bad"), ("luggage_included", 2),
                           ("desc", "false"), ("itinerary_stops", []), ("page", 0)):
            item = self.payload()
            item[key] = value
            bad.append(item)
        broken_route = self.payload()
        broken_route["destinations"][0]["origin"] = "A!"
        bad.append(broken_route)
        round_trip = self.payload()
        round_trip["trip_type"] = "RT"
        round_trip["destinations"][0]["return_date"] = "2026-07-24"
        bad.append(round_trip)
        round_flex = copy.deepcopy(round_trip)
        round_flex["destinations"][0]["return_date"] = "2026-08-01"
        round_flex["departure_flexibility"] = {"days": 1}
        bad.append(round_flex)
        for index, value in enumerate(bad):
            with self.subTest(value=value), self.assertRaises(profiles.Invalid):
                await profiles.create(20, 20, f"BAD{index}", value)
        valid = copy.deepcopy(round_trip)
        valid["destinations"][0]["return_date"] = "2026-08-01"
        await profiles.create(20, 20, "RT", valid)
        self.assertEqual((await profiles.prepare(20, 20, "RT")).payload, valid)

    async def test_conflicting_modification_and_deletion(self):
        await profiles.create(20, 20, "P", self.payload())
        updated = self.payload()
        updated["adults"] = 2
        await profiles.modify(20, 20, "P", 0, updated)
        with self.assertRaises(profiles.Conflict):
            await profiles.modify(20, 20, "P", 0, self.payload())
        with self.assertRaises(profiles.Conflict):
            await profiles.delete(20, 20, "P", 0)
        with self.assertRaises(profiles.Invalid):
            await profiles.modify(20, 20, "P", True, updated)
        with self.assertRaises(profiles.Invalid):
            await profiles.get(20, 20, ["P"])
        with self.assertRaises(profiles.Invalid):
            await profiles.delete(20, 20, ["P"], 1)
        self.assertEqual((await profiles.get(20, 20, "P"))["payload"], updated)

    async def test_flexible_expiration_midnight_restart_and_idempotence(self):
        await self.limit(3)
        payload = self.payload()
        payload["departure_flexibility"] = {"days": 3}
        await profiles.create(20, 20, "FLEX", payload)
        await profiles.create(20, 20, "FIXED", self.payload())
        with patch.object(dates, "today", return_value=date(2026, 7, 26)):
            await profiles.archive_all()
            self.assertEqual((await self.raw_profile("FIXED"))[2:], ("ARCHIVED", 1))
            self.assertEqual((await self.raw_profile("FLEX"))[2:], ("ACTIVE", 0))
            self.assertEqual((await profiles.prepare(20, 20, "FLEX")).execution.dates[-1], date(2026, 7, 27))
            with self.assertRaises(profiles.Expired):
                await profiles.prepare(20, 20, "FIXED")
            with self.assertRaises(profiles.Expired):
                await profiles.modify(20, 20, "FIXED", 1, self.payload())
            with self.assertRaises(profiles.Expired):
                await profiles.delete(20, 20, "FIXED", 1)
        with patch.object(dates, "today", return_value=date(2026, 7, 28)):
            await db_manager.init_db()
            await profiles.archive_all()
            await profiles.archive_all()
            self.assertEqual(await profiles.list_active(20, 20), [])
            self.assertEqual((await self.raw_profile("FLEX"))[2:], ("ARCHIVED", 1))
            with self.assertRaises(profiles.Expired):
                await profiles.prepare(20, 20, "FLEX")
            with self.assertRaises(profiles.Duplicate):
                await profiles.create(20, 20, "FLEX", self.payload())
            await db_manager.save_profile("FLEX", 20, self.payload(), "")
            self.assertFalse(await db_manager.save_profile_if_authorized("FLEX", 20, self.payload(), ""))
            self.assertEqual((await self.raw_profile("FLEX"))[2:], ("ARCHIVED", 1))
        async with db_manager.connection() as db:
            count = (await (await db.execute("SELECT count(*) FROM profile_history WHERE user_id=20")).fetchone())[0]
        self.assertEqual(count, 2)

    async def test_timezone_boundary_controls_archive(self):
        payload = self.payload()
        await profiles.create(20, 20, "P", payload)
        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 7, 26, 0, 30, tzinfo=timezone.utc).astimezone(tz)
        with patch.object(dates, "today", self.date_patch.temp_original), patch.object(dates, "datetime", FixedDatetime):
            with patch.object(dates, "timezone", return_value="America/New_York"):
                await profiles.archive_all()
                self.assertEqual((await self.raw_profile("P"))[2], "ACTIVE")
            with patch.object(dates, "timezone", return_value="Africa/Algiers"):
                await profiles.archive_all()
                self.assertEqual((await self.raw_profile("P"))[2], "ARCHIVED")

    async def test_unavailable_timezone_fails_closed_without_archiving(self):
        await profiles.create(20, 20, "P", self.payload())
        with patch.object(dates, "today", self.date_patch.temp_original), \
                patch.object(dates, "timezone", return_value="not/a/timezone"):
            with self.assertRaises(dates.DateError):
                await profiles.archive_all()
            with self.assertRaises(dates.DateError):
                await profiles.prepare(20, 20, "P")
        self.assertEqual((await self.raw_profile("P"))[2:], ("ACTIVE", 0))

    async def test_archive_compare_and_swap_preserves_concurrent_edit(self):
        await profiles.create(20, 20, "P", self.payload())
        reached, release = asyncio.Event(), asyncio.Event()
        original_connection = db_manager.connection

        class Proxy:
            def __init__(self, db):
                self.db = db

            def __getattr__(self, key):
                return getattr(self.db, key)

            async def execute(self, sql, *args):
                if "UPDATE profiles SET lifecycle='ARCHIVED'" in sql:
                    reached.set()
                    await release.wait()
                return await self.db.execute(sql, *args)

        @asynccontextmanager
        async def controlled_connection():
            async with original_connection() as db:
                yield Proxy(db)

        with patch.object(dates, "today", return_value=date(2026, 7, 26)), \
                patch.object(db_manager, "connection", controlled_connection):
            archive = asyncio.create_task(db_manager.archive_expired_profiles(20))
            await reached.wait()
            updated = self.payload()
            updated["destinations"][0]["departure_date"] = "2026-08-01"
            await profiles.modify(20, 20, "P", 0, updated)
            release.set()
            await archive
        row = await self.raw_profile("P")
        self.assertEqual((json.loads(row[0]), row[2:]), (updated, ("ACTIVE", 1)))

    async def test_deleted_or_revoked_during_preparation_cannot_launch(self):
        await profiles.create(20, 20, "P", self.payload())
        entered, release = asyncio.Event(), asyncio.Event()
        real_get = profiles.get
        async def paused_get(*args):
            result = await real_get(*args)
            entered.set()
            await release.wait()
            return result
        with patch.object(profiles, "get", side_effect=paused_get):
            pending = asyncio.create_task(profiles.prepare(20, 20, "P"))
            await entered.wait()
            await profiles.delete(20, 20, "P", 0)
            release.set()
            with self.assertRaises(profiles.Missing):
                await pending

        await profiles.create(20, 20, "Q", self.payload())
        entered, release = asyncio.Event(), asyncio.Event()
        with patch.object(profiles, "get", side_effect=paused_get):
            pending = asyncio.create_task(profiles.prepare(20, 20, "Q"))
            await entered.wait()
            await users.change_status(20, 1, "SUSPENDED")
            release.set()
            with self.assertRaises(profiles.Unauthorized):
                await pending

    async def test_midnight_during_preparation_archives_profile(self):
        await profiles.create(20, 20, "P", self.payload())
        entered, release = asyncio.Event(), asyncio.Event()
        real_get = profiles.get
        async def paused_get(*args):
            result = await real_get(*args)
            entered.set()
            await release.wait()
            return result
        current = [date(2026, 7, 25)]
        with patch.object(dates, "today", side_effect=lambda: current[0]), \
                patch.object(profiles, "get", side_effect=paused_get):
            pending = asyncio.create_task(profiles.prepare(20, 20, "P"))
            await entered.wait()
            current[0] = date(2026, 7, 26)
            release.set()
            with self.assertRaises(profiles.Expired):
                await pending
        self.assertEqual((await self.raw_profile("P"))[2:], ("ARCHIVED", 1))

    async def test_snapshot_executes_original_criteria_after_edit(self):
        original = self.payload()
        await profiles.create(20, 20, "P", original, "AH")
        captured = await profiles.prepare(20, 20, "P")
        revised = self.payload()
        revised["destinations"][0]["departure_date"] = "2026-08-01"
        await profiles.modify(20, 20, "P", 0, revised, "XX")
        with patch.object(volz_api, "search_flights", new_callable=AsyncMock, return_value=(None, "")) as search:
            await date_search.search(captured.payload, captured.execution, captured.airline,
                                     authorized=AsyncMock(return_value=True))
        self.assertEqual(search.await_args.args[0]["destinations"][0]["departure_date"], "2026-07-25")
        self.assertEqual(search.await_args.args[1], "AH")
        self.assertEqual((await profiles.get(20, 20, "P"))["payload"], revised)

    async def test_periodic_sweep_archives_without_profile_access(self):
        await profiles.create(20, 20, "P", self.payload())
        entered, release, completed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls = 0
        async def fake_sleep(seconds):
            nonlocal calls
            self.assertEqual(seconds, 60)
            calls += 1
            if calls == 1:
                entered.set()
                await release.wait()
            else:
                completed.set()
                await asyncio.Event().wait()
        current = [date(2026, 7, 25)]
        with patch.object(dates, "today", side_effect=lambda: current[0]), \
                patch.object(profiles.asyncio, "sleep", side_effect=fake_sleep):
            worker = asyncio.create_task(profiles.archive_worker())
            await entered.wait()
            current[0] = date(2026, 7, 26)
            release.set()
            await completed.wait()
            worker.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await worker
        self.assertEqual((await self.raw_profile("P"))[2:], ("ARCHIVED", 1))
