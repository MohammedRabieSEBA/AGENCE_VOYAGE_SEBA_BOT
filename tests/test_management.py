import asyncio
import sqlite3
import unittest
from unittest.mock import patch

from backend.bots.admin_bot import bot as admin
from backend.bots.user_bot import access
from backend.database import db_manager
from backend.services import users
import test_admin
import test_access


class ManagementTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_admin.AdminTests.asyncSetUp
    asyncTearDown = test_admin.AdminTests.asyncTearDown
    send = test_admin.AdminTests.send
    context = test_admin.AdminTests.context
    request = test_admin.AdminTests.request
    action = test_admin.AdminTests.action

    async def approved(self, user_id=100, name="Élodie Client", phone="+213555123456"):
        await self.request(user_id)
        await users.approve(user_id, 8, name, phone, "Note", {})

    async def confirm(self, admin_id=8):
        data = await self.context(admin_id).get_data()
        await self.send(admin_id, callback=f"manage:{data['nonce']}:confirm")

    async def test_directory_filter_pagination_details(self):
        for uid in range(100, 107):
            await self.request(uid)
        await users.approve(100, 8, "Élodie Client", "+213555123456", "Note", {})
        await self.send(text="/start")
        buttons = self.fake.calls[-1].reply_markup.inline_keyboard
        self.assertEqual([row[0].callback_data for row in buttons],
                         ["dashboard", "pending:0", "directory:ALL:0", "search", "admin_tasks", "flight_config"])
        await self.send(callback="directory:ALL:0")
        text = self.fake.calls[-1].text
        self.assertIn("Page 1/2", text)
        self.assertIn("Élodie Client", text)
        self.assertIn("Telegram : Test", text)
        await self.send(callback="directory:ALL:1")
        self.assertIn("Page 2/2", self.fake.calls[-1].text)
        await self.send(callback="directory:AUTHORIZED:0")
        self.assertIn("Total : 1 utilisateurs", self.fake.calls[-1].text)
        await self.send(callback="directory:BANNED:0")
        self.assertIn("Aucun utilisateur", self.fake.calls[-1].text)
        await self.send(callback="user:100")
        text = self.fake.calls[-1].text
        for expected in ("Élodie Client", "+213555123456", "Note", "Tentatives maximales : 100", "Intervalle minimal : 60"):
            self.assertIn(expected, text)
        self.assertTrue(any(button.text == "📋 Gérer les tâches" and button.callback_data.startswith("atopen:")
                            for row in self.fake.calls[-1].reply_markup.inline_keyboard for button in row))
        before = len(self.fake.calls)
        await self.send(callback="directory:ALL:-1")
        self.assertEqual(type(self.fake.calls[-1]).__name__, "AnswerCallbackQuery")
        self.assertGreater(len(self.fake.calls), before)

    async def test_search_unicode_exact_id_phone_username_and_empty(self):
        await self.approved()
        for query in ("100", "élODIE", "555123", "@EXAMPLE"):
            rows, total, _, _ = await users.list_users(query=query)
            self.assertEqual((total, rows[0]["telegram_id"]), (1, 100))
        rows, total, _, _ = await users.list_users(query="101")
        self.assertEqual((rows, total), ([], 0))
        await self.send(callback="search")
        await self.send(text="ÉLODIE")
        nav = (await self.context().get_data())["nav"]
        await self.send(callback=f"results:{nav['key']}:0")
        self.assertIn("Élodie Client", self.fake.calls[-1].text)
        await self.send(callback="user:100")
        self.assertEqual(self.fake.calls[-1].reply_markup.inline_keyboard[-1][-1].callback_data,
                         f"results:{nav['key']}:0")

    async def test_identity_permissions_priority_and_audit(self):
        await self.approved()
        for field, value in (("full_name", "Nouveau Nom"), ("phone", "+441234567890"),
                             ("description", "Nouvelle note"), ("max_running", "5"),
                             ("max_days", "7"), ("max_queued", "10"), ("max_attempts", "200"),
                             ("min_interval", "120"), ("priority", "75")):
            await self.send(callback=f"edit:100:{field}")
            await self.send(text=value)
            await self.confirm()
        user = await users.get_user(100)
        self.assertEqual((user["full_name"], user["phone"], user["description"], user["priority"]),
                         ("Nouveau Nom", "+441234567890", "Nouvelle note", 75))
        self.assertEqual(tuple(user[f] for f in ("max_running", "max_days", "max_queued", "max_attempts", "min_interval")),
                         (5, 7, 10, 200, 120))
        await self.send(callback="edit:100:description")
        data = await self.context().get_data()
        await self.send(callback=f"manage:{data['nonce']}:clear")
        await self.confirm()
        self.assertIsNone((await users.get_user(100))["description"])
        with sqlite3.connect(self.path) as db:
            actions = [x[0] for x in db.execute("SELECT action FROM admin_audit")]
        db.close()
        self.assertIn("IDENTITY_MODIFIED", actions)
        self.assertIn("PERMISSIONS_MODIFIED", actions)
        self.assertIn("PRIORITY_MODIFIED", actions)
        with self.assertRaises(ValueError):
            await users.update_field(100, 8, "telegram_id", 9, users.snapshot(user))
        with sqlite3.connect(self.path) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE users SET telegram_id=9 WHERE telegram_id=100")
        db.close()

    async def test_invalid_cancel_stale_and_conflicting_updates(self):
        await self.approved()
        await self.send(callback="edit:100:phone")
        await self.send(text="bad")
        self.assertEqual(await self.context().get_state(), "Manage:input")
        await self.send(text="+33123456789")
        nonce = (await self.context().get_data())["nonce"]
        await self.send(callback="menu")
        await self.send(callback=f"manage:{nonce}:confirm")
        self.assertEqual((await users.get_user(100))["phone"], "+213555123456")
        await self.send(callback="edit:100:max_days")
        await self.send(text="8")
        self.assertEqual((await users.get_user(100))["max_days"], 1)
        await self.send(text="-1")
        self.assertEqual((await users.get_user(100))["max_days"], 1)
        await self.send(callback="edit:100:full_name")
        await self.send(text="First")
        first_nonce = (await self.context().get_data())["nonce"]
        await self.send(9, callback="edit:100:full_name")
        await self.send(9, text="Second")
        second_nonce = (await self.context(9).get_data())["nonce"]
        await asyncio.gather(self.send(8, callback=f"manage:{first_nonce}:confirm"),
                             self.send(9, callback=f"manage:{second_nonce}:confirm"))
        user = await users.get_user(100)
        self.assertIn(user["full_name"], ("First", "Second"))
        self.assertTrue(any("Les données ont changé" in (getattr(c, "text", None) or "") for c in self.fake.calls))

    async def test_actual_suspension_handler_cancels_monitor_and_preserves_profile(self):
        await self.approved()
        await db_manager.save_profile("P", 100, {"saved": True}, "")
        started = asyncio.Event()
        async def running():
            started.set()
            await asyncio.Event().wait()
        task = asyncio.create_task(running())
        access.track(100, task)
        await started.wait()
        await self.send(callback="status:100:SUSPENDED")
        self.assertEqual((await users.get_user(100))["status"], "AUTHORIZED")
        await self.confirm()
        self.assertTrue(task.cancelled())
        self.assertEqual((await users.get_user(100))["status"], "SUSPENDED")
        self.assertFalse(await access.authorized(100))
        self.assertEqual(await db_manager.get_profile("P", 100), ({"saved": True}, ""))
        await self.send(callback="status:100:AUTHORIZED")
        await self.confirm()
        self.assertTrue(await access.authorized(100))
        self.assertNotIn(100, access.active)
        await self.send(callback="status:100:BANNED")
        await self.confirm()
        self.assertFalse(await access.authorized(100))
        self.assertEqual(await db_manager.get_profile("P", 100), ({"saved": True}, ""))

    async def test_reauthorization_requires_approval_and_session_expires(self):
        await self.request()
        await users.change_status(100, 8, "REJECTED")
        await self.send(callback="status:100:AUTHORIZED")
        self.assertEqual((await users.get_user(100))["status"], "REJECTED")
        await self.send(callback="reauthorize:100")
        self.assertEqual(await self.context().get_state(), admin.Approval.editing.state)
        self.assertEqual((await users.get_user(100))["status"], "REJECTED")
        await self.send(callback="edit:100:full_name")
        await self.send(text="Name")
        nonce = (await self.context().get_data())["nonce"]
        with patch.object(admin, "session_timeout", return_value=0):
            admin.reset_timer(8, self.context(), self.fake)
            await asyncio.sleep(0.05)
        await self.send(callback=f"manage:{nonce}:confirm")
        self.assertIsNone((await users.get_user(100))["full_name"])
        self.assertEqual((await users.get_user(100))["status"], "REJECTED")

    async def test_rejected_and_banned_reauthorization_requires_complete_workflow(self):
        for target, status in ((100, "REJECTED"), (101, "BANNED")):
            await self.request(target)
            await users.change_status(target, 8, status)
            await self.send(callback=f"reauthorize:{target}")
            self.assertEqual((await users.get_user(target))["status"], status)
            await self.send(text="Example Name")
            await self.send(text="+213 555 123 456")
            await self.action("skip")
            await self.action("v3")
            await self.action("v1")
            await self.action("v50")
            self.assertEqual((await users.get_user(target))["status"], status)
            await self.action("confirm")
            self.assertEqual((await users.get_user(target))["status"], "AUTHORIZED")

    async def test_directory_all_status_filters_and_page_changes(self):
        for uid, status in enumerate(users.STATUSES, start=200):
            await self.request(uid)
            if status == "AUTHORIZED":
                await users.approve(uid, 8, "Person", "+123456789", None, {})
            elif status != "PENDING":
                await users.change_status(uid, 8, status)
        for status in users.STATUSES:
            rows, total, _, _ = await users.list_users(status=status)
            self.assertEqual(total, 1)
            self.assertEqual(rows[0]["status"], status)
        await self.send(callback="directory:ALL:7")
        self.assertIn("page n'est plus disponible", self.fake.calls[-1].text)

    async def test_v3_revision_migration_backup(self):
        existing = await users.create_request(999, "example", "Test", None, ())
        self.assertTrue(existing)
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
            db.execute("DROP TRIGGER users_revision_update")
            db.execute("DROP TRIGGER users_id_immutable")
            db.execute("ALTER TABLE users DROP COLUMN revision")
            db.execute("PRAGMA user_version=3")
        db.close()
        await db_manager.init_db()
        await db_manager.init_db()
        self.assertEqual((await users.get_user(999))["revision"], 0)
        self.assertEqual(len(list((self.path.parent / "backend" / "backups").glob("volz-before-v4-*.db"))), 1)

    async def test_unauthorized_management_and_banned_user_are_blocked(self):
        await self.approved()
        await self.send(10, callback="directory:ALL:0")
        await self.send(10, callback="edit:100:full_name")
        self.assertEqual(self.fake.calls, [])
        await self.send(callback="status:100:BANNED")
        await self.confirm()
        self.fake.calls.clear()
        await test_access.AccessTests.send(self, 100, text="/recherche")
        self.assertEqual(self.fake.calls, [])

    async def test_search_pagination_and_timeout(self):
        for uid in range(300, 306):
            await self.approved(uid, f"Client {uid}")
        await self.send(callback="search")
        await self.send(text="client")
        self.assertIn("Page 1/2", self.fake.calls[-1].text)
        nav = (await self.context().get_data())["nav"]
        await self.send(callback=f"results:{nav['key']}:1")
        self.assertIn("Page 2/2", self.fake.calls[-1].text)
        with patch.object(admin, "session_timeout", return_value=0):
            admin.reset_timer(8, self.context(), self.fake)
            await asyncio.sleep(0.05)
        await self.send(callback=f"results:{nav['key']}:0")
        self.assertEqual(self.fake.calls[-1].text, "Recherche expirée.")
