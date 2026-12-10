import asyncio
import sqlite3
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.types import Update

from backend.bots.admin_bot import bot as admin
from backend.database import db_manager
from backend.services import airports, cabins
import test_admin


class FlightConfigTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_admin.AdminTests.asyncSetUp
    asyncTearDown = test_admin.AdminTests.asyncTearDown
    send = test_admin.AdminTests.send
    context = test_admin.AdminTests.context

    async def confirm(self, admin_id=8):
        state = await self.context(admin_id).get_data()
        await self.send(admin_id, callback=f"flightop:{state['nonce']}:confirm")

    async def upload(self, content):
        self.n += 1
        message = {"message_id": self.n, "date": 1, "chat": {"id": 8, "type": "private"},
                   "from": {"id": 8, "is_bot": False, "first_name": "A"},
                   "document": {"file_id": "test", "file_unique_id": "test", "file_name": "upload.txt",
                                "file_size": len(content)}}
        async def download(path, destination):
            destination.write(content)
        with patch.object(self.fake, "get_file", new_callable=AsyncMock,
                          return_value=SimpleNamespace(file_path="telegram-file", file_size=len(content))), \
                patch.object(self.fake, "download_file", side_effect=download):
            await admin.dp.feed_update(self.fake, Update.model_validate({"update_id": self.n, "message": message}))

    async def test_registry_validation_classification_and_crud(self):
        self.assertEqual(await airports.classify("alg", "orn"), "INTERNATIONAL")
        for code in ("", "AB", "A1B", "éaa", "ABCD"):
            with self.assertRaises(ValueError):
                await airports.add_airport(code, None, 8)
        alg = await airports.add_airport("alg", "Alger", 8)
        orn = await airports.add_airport("ORN", "Oran", 8)
        with self.assertRaises(ValueError):
            await airports.add_airport("ALG", None, 8)
        self.assertEqual((await airports.get_airport(alg))["code"], "ALG")
        for origin, destination, expected in (("ALG", "ORN", "DOMESTIC"), ("ORN", "ALG", "DOMESTIC"),
                                               ("ALG", "CDG", "INTERNATIONAL"), ("CDG", "LHR", "INTERNATIONAL"),
                                               ("ALG", "ALG", "DOMESTIC")):
            self.assertEqual(await airports.classify(origin, destination), expected)
        await airports.update_airport(orn, 0, "CZL", "Constantine", 8)
        self.assertEqual(await airports.classify("ALG", "ORN"), "INTERNATIONAL")
        self.assertEqual(await airports.classify("ALG", "CZL"), "DOMESTIC")
        rows, total, _, _ = await airports.list_airports(query="CONSTANT")
        self.assertEqual((total, rows[0]["code"]), (1, "CZL"))
        with self.assertRaises(airports.ConflictError):
            await airports.remove_airport(orn, 0, 8)
        await airports.remove_airport(orn, 1, 8)
        self.assertEqual(await airports.classify("ALG", "CZL"), "INTERNATIONAL")
        with sqlite3.connect(self.path) as db:
            actions = [row[0] for row in db.execute("SELECT action FROM admin_audit")]
        db.close()
        self.assertIn("AIRPORT_UPDATED", actions)
        self.assertIn("AIRPORT_REMOVED", actions)
        with self.assertRaises(ValueError):
            await airports.classify(None, "ALG")

    async def test_import_preview_conflicts_roundtrip_and_audit(self):
        await airports.add_airport("ALG", "Nom existant", 8)
        preview = await airports.preview_import(b"\xef\xbb\xbf# commentaire\r\nalg;Alger\r\nORN;Oran\nORN;Oran\nCZL\n")
        self.assertEqual((preview["analyzed"], preview["new_count"], preview["duplicates"],
                          len(preview["existing"]), preview["invalid"]), (4, 2, 1, 1, []))
        self.assertEqual((await airports.list_airports())[1], 1)
        self.assertEqual(await airports.confirm_import(preview, 8), 2)
        rows, _, _, _ = await airports.list_airports()
        self.assertEqual([(r["code"], r["display_name"]) for r in rows],
                         [("ALG", "Nom existant"), ("CZL", None), ("ORN", "Oran")])
        again = await airports.preview_import(await airports.export_txt())
        self.assertEqual((again["new_count"], len(again["existing"]), again["invalid"]), (0, 3, []))
        bad = await airports.preview_import(b"ABC;One\nABC;Two\n12X\n")
        self.assertEqual([x["line"] for x in bad["invalid"]], [2, 3])
        with self.assertRaises(ValueError):
            await airports.confirm_import(bad, 8)
        for raw in (b"\x00ABC", b"\xff", b"x" * (airports.MAX_IMPORT_BYTES + 1)):
            with self.assertRaises(ValueError):
                airports.parse_txt(raw)
        stale = await airports.preview_import(b"NEW\n")
        await airports.add_airport("NEW", None, 9)
        with self.assertRaises(airports.ConflictError):
            await airports.confirm_import(stale, 8)
        with sqlite3.connect(self.path) as db:
            actions = [row[0] for row in db.execute("SELECT action FROM admin_audit")]
        db.close()
        self.assertIn("AIRPORTS_IMPORTED", actions)
        self.assertIn("AIRPORT_ADDED", actions)

    async def test_cabin_defaults_persistence_independence_and_conflict(self):
        self.assertEqual(await cabins.enabled_cabins("DOMESTIC"), ["ECONOMY", "FIRST"])
        self.assertEqual(await cabins.enabled_cabins("INTERNATIONAL"), ["ECONOMY", "PREMIUM_ECONOMY", "FIRST"])
        await cabins.set_enabled("DOMESTIC", "BUSINESS", True, 0, 8)
        await db_manager.init_db()
        self.assertEqual(await cabins.enabled_cabins("DOMESTIC"), ["ECONOMY", "BUSINESS", "FIRST"])
        self.assertNotIn("BUSINESS", await cabins.enabled_cabins("INTERNATIONAL"))
        with self.assertRaises(airports.ConflictError):
            await cabins.apply_configuration("DOMESTIC", ["FIRST"], 0, 9)
        with self.assertRaises(ValueError):
            await cabins.apply_configuration("DOMESTIC", [], 1, 8)
        with self.assertRaises(ValueError):
            await cabins.set_enabled("DOMESTIC", "UNKNOWN", True, 1, 8)
        await cabins.apply_configuration("DOMESTIC", ["FIRST"], 1, 8)
        with self.assertRaises(ValueError):
            await cabins.set_enabled("DOMESTIC", "FIRST", False, 2, 8)
        await airports.add_airport("ALG", None, 8)
        await airports.add_airport("ORN", None, 8)
        self.assertEqual(await cabins.enabled_for_route("ALG", "ORN"), ["FIRST"])
        self.assertEqual(await cabins.enabled_for_route("ALG", "CDG"), ["ECONOMY", "PREMIUM_ECONOMY", "FIRST"])
        with sqlite3.connect(self.path) as db:
            actions = [row[0] for row in db.execute("SELECT action FROM admin_audit")]
        db.close()
        self.assertIn("CABINS_UPDATED", actions)

    async def test_airport_ui_and_stale_confirmations(self):
        await self.send(10, callback="flight_config")
        self.assertEqual(self.fake.calls, [])
        await self.send(callback="flight_config")
        self.assertIn("CONFIGURATION DES VOLS", self.fake.calls[-1].text)
        await self.send(callback="airports:0")
        self.assertIn("Aucun code", self.fake.calls[-1].text)
        await self.send(callback="airport_add")
        await self.send(text="alg;Alger")
        old_nonce = (await self.context().get_data())["nonce"]
        self.assertEqual((await airports.list_airports())[1], 0)
        await self.confirm()
        self.assertEqual((await airports.list_airports())[1], 1)
        await self.send(callback=f"flightop:{old_nonce}:confirm")
        self.assertEqual((await airports.list_airports())[1], 1)
        record = (await airports.list_airports())[0][0]
        await self.send(callback=f"airport_edit:{record['id']}")
        await self.send(text="alg;Alger Centre")
        await self.confirm()
        self.assertEqual((await airports.get_airport(record["id"]))["display_name"], "Alger Centre")
        await self.send(callback=f"airport_delete:{record['id']}")
        await self.confirm()
        self.assertEqual((await airports.list_airports())[1], 0)

    async def test_import_ui_preview_cancel_expiry_and_confirm(self):
        await self.send(callback="airport_import")
        await self.upload(b"ALG;Alger\nORN\n")
        self.assertIn("Aucune modification effectuée", self.fake.calls[-1].text)
        nonce = (await self.context().get_data())["nonce"]
        await self.send(callback=f"flightop:{nonce}:cancel")
        await self.send(callback=f"flightop:{nonce}:confirm")
        self.assertEqual((await airports.list_airports())[1], 0)
        await self.send(callback="airport_import")
        await self.upload(b"ALG\nbad!\n")
        self.assertIn("Ligne 2", self.fake.calls[-1].text)
        self.assertFalse(any("confirmer" in b.text.casefold()
                             for row in self.fake.calls[-1].reply_markup.inline_keyboard for b in row))
        await self.send(callback="airport_import")
        await self.upload(b"ALG\nORN\n")
        nonce = (await self.context().get_data())["nonce"]
        with patch.object(admin, "session_timeout", return_value=0):
            admin.reset_timer(8, self.context(), self.fake)
            await asyncio.sleep(.05)
        await self.send(callback=f"flightop:{nonce}:confirm")
        self.assertEqual((await airports.list_airports())[1], 0)
        await self.send(callback="airport_import")
        await self.upload(b"ALG\nORN\n")
        await self.confirm()
        self.assertEqual((await airports.list_airports())[1], 2)

    async def test_cabin_ui_temporary_conflict_and_no_empty(self):
        await self.send(callback="cabins:DOMESTIC")
        data = await self.context().get_data()
        stale = data["nonce"]
        await self.send(callback=f"flightop:{stale}:toggle2")
        await self.send(callback=f"flightop:{stale}:confirm")
        self.assertEqual(await cabins.enabled_cabins("DOMESTIC"), ["ECONOMY", "FIRST"])
        await self.send(9, callback="cabins:DOMESTIC")
        await self.confirm()
        await self.confirm(9)
        self.assertTrue(any("Les données ont changé" in (getattr(c, "text", None) or "") for c in self.fake.calls))
        self.assertIn("BUSINESS", await cabins.enabled_cabins("DOMESTIC"))
        await self.send(callback="cabins:INTERNATIONAL")
        for idx in (0, 1, 3):
            nonce = (await self.context().get_data())["nonce"]
            await self.send(callback=f"flightop:{nonce}:toggle{idx}")
        await self.confirm()
        self.assertEqual(await cabins.enabled_cabins("INTERNATIONAL"), ["ECONOMY", "PREMIUM_ECONOMY", "FIRST"])

    async def test_airport_search_and_cabin_cancel(self):
        await airports.add_airport("ALG", "Alger", 8)
        await airports.add_airport("ORN", "Oran", 8)
        await self.send(callback="airport_search")
        await self.send(text="oran")
        self.assertIn("ORN — Oran", self.fake.calls[-1].text)
        await self.send(callback="cabins:DOMESTIC")
        nonce = (await self.context().get_data())["nonce"]
        await self.send(callback=f"flightop:{nonce}:toggle2")
        nonce = (await self.context().get_data())["nonce"]
        await self.send(callback=f"flightop:{nonce}:cancel")
        self.assertEqual(await cabins.enabled_cabins("DOMESTIC"), ["ECONOMY", "FIRST"])

    async def test_v4_migration_backup_and_data_preservation(self):
        await db_manager.save_profile("P", 123, {"saved": True}, "")
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TABLE monitoring_notifications")
            db.execute("DROP TABLE monitoring_execution")
            db.execute("DROP TABLE monitoring_observations")
            db.execute("DROP TABLE monitoring_attempts")
            db.execute("DROP TABLE monitoring_task_history")
            db.execute("DROP TABLE monitoring_tasks")
            db.execute("DROP TRIGGER profiles_history_update")
            db.execute("DROP TRIGGER profiles_history_delete")
            db.execute("DROP TRIGGER profiles_revision_update")
            db.execute("DROP INDEX profiles_active_owner_idx")
            db.execute("DROP TABLE profile_history")
            db.execute("ALTER TABLE profiles DROP COLUMN revision")
            db.execute("ALTER TABLE profiles DROP COLUMN lifecycle")
            db.execute("DROP TABLE cabin_settings")
            db.execute("DROP TABLE cabin_configuration")
            db.execute("DROP TABLE domestic_airports")
            db.execute("PRAGMA user_version=4")
        db.close()
        await db_manager.init_db()
        await db_manager.init_db()
        self.assertEqual(await db_manager.get_profile("P", 123), ({"saved": True}, ""))
        self.assertEqual(len(list((Path(self.path).parent / "backend" / "backups").glob("volz-before-v5-*.db"))), 1)

    async def test_import_error_pagination_and_export_document(self):
        await self.send(callback="airport_import")
        await self.upload(b"\n".join(b"BAD!" for _ in range(25)))
        self.assertIn("Ligne 1", self.fake.calls[-1].text)
        nonce = (await self.context().get_data())["nonce"]
        await self.send(callback=f"flightop:{nonce}:invalid1")
        self.assertIn("Ligne 25", self.fake.calls[-1].text)
        self.assertFalse(any("confirmer" in b.text.casefold()
                             for row in self.fake.calls[-1].reply_markup.inline_keyboard for b in row))
        await airports.add_airport("GHA", "Ghardaïa", 8)
        await self.send(callback="airport_export")
        document = self.fake.calls[-1].document
        self.assertEqual(document.filename, "domestic_airports.txt")
        self.assertEqual((await airports.preview_import(document.data))["invalid"], [])

    async def test_conflicting_airport_edits_and_name_roundtrip(self):
        record_id = await airports.add_airport("GHA", "Ghardaïa", 8)
        await self.send(8, callback=f"airport_edit:{record_id}")
        await self.send(8, text="GHA;Gare A")
        nonce1 = (await self.context(8).get_data())["nonce"]
        await self.send(9, callback=f"airport_edit:{record_id}")
        await self.send(9, text="GHA;Gare B")
        nonce2 = (await self.context(9).get_data())["nonce"]
        await asyncio.gather(self.send(8, callback=f"flightop:{nonce1}:confirm"),
                             self.send(9, callback=f"flightop:{nonce2}:confirm"))
        record = await airports.get_airport(record_id)
        self.assertIn(record["display_name"], ("Gare A", "Gare B"))
        self.assertTrue(any("Les données ont changé" in (getattr(c, "text", None) or "") for c in self.fake.calls))
        self.assertEqual((await airports.preview_import(await airports.export_txt()))["invalid"], [])

    async def test_expired_upload_does_not_resume(self):
        await self.send(callback="airport_import")
        self.n += 1
        message = {"message_id": self.n, "date": 1, "chat": {"id": 8, "type": "private"},
                   "from": {"id": 8, "is_bot": False, "first_name": "A"},
                   "document": {"file_id": "test", "file_unique_id": "test",
                                "file_name": "upload.txt", "file_size": 4}}
        started, release = asyncio.Event(), asyncio.Event()
        async def download(path, destination):
            started.set()
            await release.wait()
            destination.write(b"ALG\n")
        with patch.object(self.fake, "get_file", new_callable=AsyncMock,
                          return_value=SimpleNamespace(file_path="telegram-file", file_size=4)), \
                patch.object(self.fake, "download_file", side_effect=download):
            task = asyncio.create_task(admin.dp.feed_update(
                self.fake, Update.model_validate({"update_id": self.n, "message": message})))
            await started.wait()
            with patch.object(admin, "session_timeout", return_value=0):
                admin.reset_timer(8, self.context(), self.fake)
                await asyncio.sleep(.05)
            release.set()
            await task
        self.assertIsNone(await self.context().get_state())
        self.assertEqual((await airports.list_airports())[1], 0)
