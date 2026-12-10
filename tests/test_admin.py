import asyncio
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage
from aiogram.types import Update

from backend.bots.admin_bot import bot as admin, delivery
from backend.bots.user_bot import bot as user_bot
from backend.database import db_manager
from backend.services import users
from backend import main
from test_access import OfflineBot


class AdminTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        Update.event_type.fget.cache_clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.path = root / "test.db"
        for item in (patch.object(db_manager, "ROOT", root),
                     patch.object(db_manager, "database_path", return_value=self.path),
                     patch.object(admin, "admin_ids", return_value=(8, 9))):
            item.start()
            self.addCleanup(item.stop)
        await db_manager.init_db()
        self.fake = OfflineBot()
        self.user_sender = AsyncMock()
        self.sender_patch = patch.object(admin, "user_bot", self.user_sender)
        self.sender_patch.start()
        self.addCleanup(self.sender_patch.stop)
        self.n = 0

    async def asyncTearDown(self):
        tasks = list(admin.timers.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        admin.timers.clear()
        for user_id in (8, 9, 10):
            state = admin.dp.fsm.get_context(bot=self.fake, chat_id=user_id, user_id=user_id)
            await state.clear()

    async def send(self, sender=8, text=None, callback=None, group=False):
        self.n += 1
        u = {"id": sender, "is_bot": False, "first_name": "A"}
        message = {"message_id": self.n, "date": 1, "chat": {
            "id": -1 if group else sender, "type": "group" if group else "private"}, "from": u}
        if callback is None:
            message["text"] = text
            data = {"update_id": self.n, "message": message}
        else:
            data = {"update_id": self.n, "callback_query": {"id": str(self.n), "from": u,
                    "chat_instance": "test", "message": message, "data": callback}}
        return await admin.dp.feed_update(self.fake, Update.model_validate(data))

    def context(self, admin_id=8):
        return admin.dp.fsm.get_context(bot=self.fake, chat_id=admin_id, user_id=admin_id)

    async def request(self, target=100):
        await users.create_request(target, "example", "Test", None, (8, 9))

    async def action(self, value, admin_id=8):
        data = await self.context(admin_id).get_data()
        await self.send(admin_id, callback=f"w:{data['nonce']}:{value}")

    async def fill_approval(self, target=100):
        await self.send(callback=f"approve:{target}")
        await self.send(text="Example Name")
        await self.send(text="+213 555 123 456")
        await self.action("skip")
        await self.action("v3")
        await self.action("v1")
        await self.action("v50")

    async def test_admin_isolation_and_allowlist(self):
        self.assertIsNot(admin.dp, user_bot.dp)
        self.assertIsNot(admin.dp.storage, user_bot.dp.storage)
        await self.send(10, text="/start")
        await self.send(8, text="/start", group=True)
        await self.send(10, callback="dashboard")
        self.assertEqual(self.fake.calls, [])
        await self.send(8, text="/start")
        self.assertEqual(type(self.fake.calls[-1]).__name__, "SendMessage")

    async def test_notification_success_retry_and_no_resend(self):
        await self.request()
        sender = AsyncMock()
        sender.send_message.side_effect = [SimpleNamespace(message_id=7), RuntimeError(), SimpleNamespace(message_id=8)]
        await delivery.deliver_one(sender, (8, 9))
        await delivery.deliver_one(sender, (8, 9))
        with sqlite3.connect(self.path) as db:
            states = db.execute("SELECT admin_id,state,message_id FROM request_deliveries ORDER BY admin_id").fetchall()
            db.execute("UPDATE request_deliveries SET next_attempt=0 WHERE state='WAITING'")
        db.close()
        self.assertEqual(states, [(8, "DELIVERED", 7), (9, "WAITING", None)])
        await delivery.deliver_one(sender, (8, 9))
        self.assertFalse(await delivery.deliver_one(sender, (8, 9)))
        self.assertEqual(sender.send_message.await_count, 3)

    async def test_permanent_failure_and_rate_limit(self):
        await self.request()
        method = SendMessage(chat_id=8, text="x")
        sender = AsyncMock()
        sender.send_message.side_effect = [TelegramForbiddenError(method, "failure"),
                                           TelegramRetryAfter(method, "retry", 60)]
        await delivery.deliver_one(sender, (8, 9))
        await delivery.deliver_one(sender, (8, 9))
        with sqlite3.connect(self.path) as db:
            rows = db.execute("SELECT state,next_attempt FROM request_deliveries ORDER BY admin_id").fetchall()
        db.close()
        self.assertEqual(rows[0][0], "FAILED")
        self.assertEqual(rows[1][0], "WAITING")
        self.assertGreater(rows[1][1], 0)
        self.assertFalse(await delivery.deliver_one(sender, (8, 9)))

    async def test_dashboard_and_pagination(self):
        for uid in range(100, 107):
            await self.request(uid)
        await self.send(callback="dashboard")
        self.assertTrue(any("Total : 7" in (getattr(c, "text", None) or "") for c in self.fake.calls))
        await self.send(callback="pending:0")
        menu = next(c.reply_markup for c in reversed(self.fake.calls) if getattr(c, "reply_markup", None))
        self.assertTrue(any(b.callback_data == "pending:1" for row in menu.inline_keyboard for b in row))
        await self.send(callback="pending:1")
        menu = next(c.reply_markup for c in reversed(self.fake.calls) if getattr(c, "reply_markup", None))
        self.assertTrue(any(b.callback_data == "pending:0" for row in menu.inline_keyboard for b in row))

    async def test_approval_and_failed_user_notification(self):
        await self.request()
        self.user_sender.send_message.side_effect = RuntimeError()
        await self.fill_approval()
        self.assertEqual((await users.get_user(100))["status"], "PENDING")
        await self.action("confirm")
        user = await users.get_user(100)
        self.assertEqual(user["status"], "AUTHORIZED")
        self.assertEqual((user["full_name"], user["phone"], user["max_days"], user["max_queued"],
                          user["max_attempts"], user["min_interval"], user["priority"]),
                         ("Example Name", "+213 555 123 456", 1, 5, 100, 60, 50))
        with sqlite3.connect(self.path) as db:
            actions = [r[0] for r in db.execute("SELECT action FROM admin_audit")]
        db.close()
        self.assertIn("USER_APPROVED", actions)
        self.assertIn("APPROVAL_NOTIFICATION_FAILED", actions)

    async def test_cancel_stale_and_reject_confirmation(self):
        await self.request()
        await self.send(callback="approve:100")
        nonce = (await self.context().get_data())["nonce"]
        await self.action("cancel")
        await self.send(callback=f"w:{nonce}:confirm")
        self.assertEqual((await users.get_user(100))["status"], "PENDING")
        await self.send(callback="reject:100")
        self.assertEqual((await users.get_user(100))["status"], "PENDING")
        nonce = (await self.context().get_data())["nonce"]
        await self.send(callback=f"r:{nonce}:yes")
        self.assertEqual((await users.get_user(100))["status"], "REJECTED")
        await self.send(callback=f"approve:100")
        self.assertEqual((await users.get_user(100))["status"], "REJECTED")
    async def test_timeout_and_field_validation(self):
        await self.request()
        await self.send(callback="approve:100")
        await self.send(text="   ")
        self.assertEqual((await self.context().get_data())["field"], "full_name")
        await self.send(text="Name")
        await self.send(text="not a phone")
        self.assertEqual((await self.context().get_data())["field"], "phone")
        nonce = (await self.context().get_data())["nonce"]
        with patch.object(admin, "session_timeout", return_value=0):
            admin.reset_timer(8, self.context(), self.fake)
            await asyncio.sleep(0.05)
        self.assertIsNone(await self.context().get_state())
        await self.send(callback=f"w:{nonce}:confirm")
        self.assertEqual((await users.get_user(100))["status"], "PENDING")

    async def test_modify_and_invalid_days(self):
        await self.request()
        await self.fill_approval()
        await self.action("modify")
        await self.action("edit_max_days")
        await self.action("v8")
        self.assertEqual((await self.context().get_data())["max_days"], 1)
        await self.action("v7")
        data = await self.context().get_data()
        self.assertEqual(data["max_days"], 7)
        self.assertEqual(data["full_name"], "Example Name")
        await self.action("confirm")
        self.assertEqual((await users.get_user(100))["max_days"], 7)

    async def test_concurrent_admin_decisions_and_user_access(self):
        await self.request()
        await self.fill_approval()
        await self.send(9, callback="approve:100")
        await self.send(9, text="Another Name")
        await self.send(9, text="+213555123456")
        await self.action("skip", 9)
        await self.action("v5", 9)
        await self.action("v2", 9)
        await self.action("v75", 9)
        first = (await self.context(8).get_data())["nonce"]
        second = (await self.context(9).get_data())["nonce"]
        await asyncio.gather(self.send(8, callback=f"w:{first}:confirm"),
                             self.send(9, callback=f"w:{second}:confirm"))
        user = await users.get_user(100)
        self.assertEqual(user["status"], "AUTHORIZED")
        self.assertIn(user["full_name"], ("Example Name", "Another Name"))
        with sqlite3.connect(self.path) as db:
            count = db.execute("SELECT COUNT(*) FROM admin_audit WHERE action='USER_APPROVED'").fetchone()[0]
        db.close()
        self.assertEqual(count, 1)
        from backend.bots.user_bot import access
        self.assertTrue(await access.authorized(100))

    async def test_delivery_claims_are_exclusive_and_resolved_skipped(self):
        await self.request()
        first, second = await asyncio.gather(delivery.claim((8,)), delivery.claim((8,)))
        self.assertEqual(sum(item is not None for item in (first, second)), 1)
        await delivery.finish(first or second, retry_after=0, error="temporary")
        await users.change_status(100, 8, "REJECTED", expected_status="PENDING")
        sender = AsyncMock()
        self.assertFalse(await delivery.deliver_one(sender, (8, 9)))
        sender.send_message.assert_not_awaited()

    async def test_shared_lifecycle_closes_sessions(self):
        user_instance = SimpleNamespace(session=SimpleNamespace(close=AsyncMock()))
        admin_instance = SimpleNamespace(session=SimpleNamespace(close=AsyncMock()))
        entered = []
        both = asyncio.Event()
        worker_started = asyncio.Event()
        cleaned = []
        async def polling(label, *args, **kwargs):
            entered.append((label, asyncio.get_running_loop(), kwargs))
            if len(entered) == 2:
                both.set()
            await both.wait()
            await worker_started.wait()
            if label == "user":
                return
            try:
                await asyncio.Event().wait()
            finally:
                cleaned.append("polling")
        async def worker(*args):
            worker_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaned.append("worker")
        async def user_polling(*args, **kwargs):
            return await polling("user", *args, **kwargs)
        async def admin_polling(*args, **kwargs):
            return await polling("admin", *args, **kwargs)
        with patch("aiogram.Bot", side_effect=[user_instance, admin_instance]), \
                patch.object(db_manager, "init_db", new_callable=AsyncMock) as initialize, \
                patch.object(user_bot.dp, "start_polling", side_effect=user_polling), \
                patch.object(admin.dp, "start_polling", side_effect=admin_polling), \
                patch.object(delivery, "worker", side_effect=worker):
            await main.run_bots("user", "admin", (8,))
        initialize.assert_awaited_once()
        user_instance.session.close.assert_awaited_once()
        admin_instance.session.close.assert_awaited_once()
        self.assertEqual(len(entered), 2)
        self.assertIs(entered[0][1], entered[1][1])
        self.assertTrue(all(not info[2]["handle_signals"] for info in entered))
        self.assertCountEqual(cleaned, ["polling", "worker"])

    async def test_same_token_configuration_is_rejected(self):
        with patch.dict(os.environ, {"USER_BOT_TOKEN": "private-value",
                                    "ADMIN_BOT_TOKEN": "private-value",
                                    "ADMIN_TELEGRAM_IDS": "8"}), \
                patch.object(main, "configure_logging"), \
                patch.object(main.asyncio, "run") as run, \
                patch("sys.stderr"):
            self.assertEqual(main.main(), 1)
            run.assert_not_called()

    async def test_v2_delivery_migration_preserves_data(self):
        old = self.path.parent / "version2.db"
        with sqlite3.connect(old) as db:
            db.execute("CREATE TABLE request_deliveries (user_id INTEGER, admin_id INTEGER, delivered_at TEXT, attempts INTEGER DEFAULT 0, last_attempt_at TEXT, PRIMARY KEY(user_id,admin_id))")
            db.execute("INSERT INTO request_deliveries VALUES (1,8,'2026-01-01',2,NULL)")
            db.execute("CREATE TABLE profiles (profile_code TEXT, user_id INTEGER, payload TEXT, airline_filter TEXT, PRIMARY KEY(user_id,profile_code))")
            db.execute("CREATE TABLE users (telegram_id INTEGER PRIMARY KEY)")
            db.execute("INSERT INTO profiles VALUES ('P',1,'{}','')")
            db.execute("PRAGMA user_version=2")
        db.close()
        with patch.object(db_manager, "database_path", return_value=old):
            await db_manager.init_db()
            await db_manager.init_db()
            self.assertEqual(await db_manager.get_profile("P", 1), ({}, ""))
        with sqlite3.connect(old) as db:
            self.assertEqual(db.execute("SELECT state,delivered_at FROM request_deliveries").fetchone(),
                             ("DELIVERED", "2026-01-01"))
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 9)
        db.close()
        self.assertEqual(len(list((self.path.parent / "backend" / "backups").glob("volz-before-v3-*.db"))), 1)


if __name__ == "__main__":
    unittest.main()
