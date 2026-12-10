import asyncio
from datetime import date
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.types import ForceReply, Update

from backend.bots.user_bot import access, bot
from backend.database import db_manager
from backend.services import users, volz_api, task_executor
import executor_support


class OfflineBot(Bot):
    def __init__(self):
        self.calls = []
        self.prompt_id = 100000

    @property
    def id(self):
        return 991

    async def __call__(self, method, **kwargs):
        self.calls.append(method)
        if isinstance(getattr(method, "reply_markup", None), ForceReply):
            self.prompt_id += 1
            return SimpleNamespace(message_id=self.prompt_id)
        return True


class AccessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        Update.event_type.fget.cache_clear()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.path = root / "test.db"
        for item in (patch.object(db_manager, "ROOT", root),
                     patch.object(db_manager, "database_path", return_value=self.path),
                     patch("backend.bots.user_bot.access.admin_ids", return_value=(8, 9)),
                     patch("backend.services.dates.today", return_value=date(2026, 1, 1))):
            item.start()
            self.addCleanup(item.stop)
        await db_manager.init_db()
        self.fake = OfflineBot()
        self.fake_patch = patch.object(bot, "bot", self.fake)
        self.fake_patch.start()
        self.addCleanup(self.fake_patch.stop)
        self.n = 0

    async def start_monitor_executor(self):
        async def send_monitor(owner, text):
            await bot.bot.send_message(owner, text, parse_mode=None)
        executor = task_executor.TaskExecutor(send_monitor, track=access.track, notification_delay=0)
        executor_patch = patch.object(bot, "monitor_executor", executor)
        executor_patch.start()
        self.addCleanup(executor_patch.stop)
        self.addAsyncCleanup(executor.shutdown)
        await executor.start()

    async def asyncTearDown(self):
        for user_id in tuple(access.active):
            await access.revoke(user_id)
        for state in tuple(access.sessions.values()):
            await state.clear()
        access.sessions.clear()
        await bot.profile_sessions.shutdown()
        for task in tuple(bot.fsm_timeouts.values()):
            task.cancel()
        bot.fsm_timeouts.clear()

    async def send(self, user_id, text=None, callback=None, group=False, reply_to=None):
        self.n += 1
        sender = {"id": user_id, "is_bot": False, "first_name": "Test"}
        chat = {"id": -77 if group else user_id, "type": "group" if group else "private"}
        message = {"message_id": self.n, "date": 1, "chat": chat, "from": sender}
        if callback is None:
            message["text"] = text
            if reply_to is not None:
                message["reply_to_message"] = {"message_id": reply_to, "date": 1, "chat": chat,
                                               "from": {"id": 991, "is_bot": True, "first_name": "Bot"},
                                               "text": bot.profile_sessions.PROMPT_TEXT}
            data = {"update_id": self.n, "message": message}
        else:
            data = {"update_id": self.n, "callback_query": {
                "id": str(self.n), "from": sender, "chat_instance": "test",
                "message": message, "data": callback}}
        return await bot.dp.feed_update(self.fake, Update.model_validate(data))

    async def authorize(self, user_id):
        await users.create_request(user_id, None, "Test", None, (8, 9))
        self.assertTrue(await users.approve(user_id, 8, "Test", "123", None, {}))

    async def test_registration_silent_and_deduplicated(self):
        await self.send(101, "hello")
        await self.send(102, "/start", group=True)
        self.assertIsNone(await users.get_user(101))
        self.assertIsNone(await users.get_user(102))
        await self.send(101, "/start")
        await self.send(101, "/start")
        self.assertEqual((await users.get_user(101))["status"], "PENDING")
        self.assertEqual(self.fake.calls, [])
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM access_requests").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM request_deliveries").fetchone()[0], 2)
        db.close()

    async def test_blocked_statuses_and_fail_closed(self):
        await users.create_request(201, None, "Test", None, ())
        context = bot.dp.fsm.get_context(bot=self.fake, chat_id=201, user_id=201)
        await context.set_state(bot.FormRecherche.origine)
        for status in ("PENDING", "REJECTED", "SUSPENDED", "BANNED"):
            if status != "PENDING":
                await users.change_status(201, 8, status)
            self.fake.calls.clear()
            await self.send(201, "/recherche")
            await self.send(201, "ALG")
            await self.send(201, callback="save_search")
            await self.send(201, callback="cs:untrusted:t0")
            self.assertEqual([type(call).__name__ for call in self.fake.calls],
                             ["AnswerCallbackQuery", "AnswerCallbackQuery"])
            self.assertNotIn("origin", await context.get_data())
        self.fake.calls.clear()
        with patch.object(users, "get_user", new_callable=AsyncMock, side_effect=RuntimeError):
            await self.send(201, "/start")
        self.assertEqual(self.fake.calls, [])

    async def test_authorized_menu_search_and_stale_callbacks(self):
        await self.authorize(301)
        await self.send(301, "/start")
        self.assertEqual(type(self.fake.calls[-1]).__name__, "SendMessage")
        self.assertEqual([row[0].callback_data for row in self.fake.calls[-1].reply_markup.inline_keyboard],
                         ["menu_search", "menu_profiles", "menu_tasks"])
        await self.send(301, callback="menu_search")
        self.assertIn("départ", self.fake.calls[-1].text)
        await self.send(301, "ALG")
        self.assertIn("arrivée", self.fake.calls[-1].text)
        await self.send(301, "/start")
        self.fake.calls.clear()
        await self.send(301, callback="save_search")
        self.assertEqual(self.fake.calls, [])
        await self.send(301, callback="menu_profiles")
        self.assertTrue(any("aucun profil" in getattr(call, "text", "") for call in self.fake.calls))

    async def test_revocation_cancels_monitor_and_reactivation(self):
        await self.authorize(401)
        started = asyncio.Event()
        async def blocked(*args):
            started.set()
            await asyncio.Event().wait()
        with patch.object(volz_api, "search_flights", side_effect=blocked):
            payload = {"trip_type": "OW", "adults": 1, "cabin": "ECONOMY",
                       "destinations": [{"origin": "ALG", "destination": "CDG", "departure_date": "2026-07-25"}]}
            executor, task_id, task = await executor_support.start(
                self, payload, owner=401, profile="A", times=("00:00", "23:59"), sender=self.fake)
            await started.wait()
            self.assertTrue(await users.change_status(401, 8, "SUSPENDED"))
            self.assertTrue(task.cancelled())
            self.assertNotIn(401, access.active)
            await users.change_status(401, 8, "AUTHORIZED")
            self.assertNotIn(401, access.active)
            self.fake.calls.clear()
            await self.send(401, "/start")
            self.assertEqual(type(self.fake.calls[-1]).__name__, "SendMessage")

    async def test_multiple_monitoring_tasks_are_cancelled_and_cleaned(self):
        await self.authorize(402)
        started = [asyncio.Event(), asyncio.Event()]
        async def blocked(index):
            started[index].set()
            await asyncio.Event().wait()
        tasks = [asyncio.create_task(blocked(index)) for index in range(2)]
        for task in tasks:
            access.track(402, task)
        await asyncio.gather(*(event.wait() for event in started))
        await users.change_status(402, 8, "SUSPENDED")
        self.assertTrue(all(task.cancelled() for task in tasks))
        self.assertNotIn(402, access.active)

    async def test_revocation_during_search_cancels_result(self):
        await self.authorize(501)
        await self.send(501, "/recherche")
        await self.send(501, "ALG")
        await self.send(501, "PAR")
        await self.send(501, callback="type_OW")
        await self.send(501, "2026-07-25")
        await self.send(501, "1")
        await self.send(501, callback="bag_0")
        await self.send(501, callback="esc_0")
        ctx = bot.dp.fsm.get_context(bot=self.fake, chat_id=501, user_id=501)
        nonce = (await ctx.get_data())["cabin_nonce"]
        await self.send(501, callback=f"cs:{nonce}:confirm")
        started = asyncio.Event()
        async def blocked(*args):
            started.set()
            await asyncio.Event().wait()
        with patch.object(volz_api, "search_flights", side_effect=blocked):
            task = asyncio.create_task(self.send(501, "NON"))
            await started.wait()
            self.fake.calls.clear()
            await users.change_status(501, 8, "SUSPENDED")
            self.assertTrue(task.cancelled())
            self.assertFalse(any("MONTANT" in getattr(call, "text", "") for call in self.fake.calls))

    async def test_authorized_complete_search_through_dispatcher(self):
        await self.authorize(502)
        await self.send(502, "/recherche")
        await self.send(502, "ALG")
        await self.send(502, "PAR")
        await self.send(502, callback="type_OW")
        await self.send(502, "2026-07-25")
        await self.send(502, "1")
        await self.send(502, callback="bag_0")
        await self.send(502, callback="esc_0")
        ctx = bot.dp.fsm.get_context(bot=self.fake, chat_id=502, user_id=502)
        nonce = (await ctx.get_data())["cabin_nonce"]
        await self.send(502, callback=f"cs:{nonce}:confirm")
        search = AsyncMock(return_value=([(volz_api.Price(50, "DZD"), "VOL DE TEST")], "Résultats"))
        with patch.object(volz_api, "search_flights", search):
            await self.send(502, "NON")
        search.assert_awaited_once()
        self.assertTrue(any("VOL DE TEST" in (getattr(call, "text", None) or "") for call in self.fake.calls))

    async def test_cabin_callbacks_stale_and_expired(self):
        await self.authorize(503)
        await self.send(503, "/recherche")
        await self.send(503, "ALG")
        await self.send(503, "CDG")
        await self.send(503, callback="type_OW")
        await self.send(503, "2026-07-25")
        await self.send(503, "1")
        await self.send(503, callback="bag_0")
        await self.send(503, callback="esc_0")
        context = bot.dp.fsm.get_context(bot=self.fake, chat_id=503, user_id=503)
        old_nonce = (await context.get_data())["cabin_nonce"]
        await self.send(503, callback=f"cs:{old_nonce}:t3")
        data = await context.get_data()
        self.assertNotEqual(data["cabin_nonce"], old_nonce)
        await self.send(503, callback=f"cs:{old_nonce}:confirm")
        self.assertEqual(await context.get_state(), bot.FormRecherche.classe_vol.state)
        nonce = data["cabin_nonce"]
        await context.clear()
        await self.send(503, callback=f"cs:{nonce}:confirm")
        self.assertIsNone(await context.get_state())

    async def test_revocation_during_multiclass_monitoring(self):
        await self.authorize(504)
        reached_second = asyncio.Event()
        async def service(payload, airline, time_range):
            if payload["cabin"] == "ECONOMY":
                return None, "empty"
            reached_second.set()
            await asyncio.Event().wait()
        with patch.object(volz_api, "search_flights", side_effect=service) as search:
            payload = {"trip_type": "OW", "adults": 1, "cabin_selection": {"mode": "SELECTED", "classes": ["ECONOMY", "PREMIUM_ECONOMY", "FIRST"]},
                       "destinations": [{"origin": "ALG", "destination": "CDG", "departure_date": "2026-07-25"}]}
            executor, task_id, task = await executor_support.start(self, payload, owner=504, sender=self.fake)
            await reached_second.wait()
            self.fake.calls.clear()
            await users.change_status(504, 8, "SUSPENDED")
            self.assertTrue(task.cancelled())
            self.assertEqual(search.await_count, 2)
            self.assertEqual(self.fake.calls, [])

    async def test_profile_timeout_and_stale_buttons(self):
        await self.authorize(601)
        context = bot.dp.fsm.get_context(bot=self.fake, chat_id=601, user_id=601)
        await context.set_state(bot.FormRecherche.nom_profil)
        await context.set_data({"final_payload": {"old": True}, "airline": "", "search_nonce": "old"})
        with patch.object(bot.asyncio, "sleep", new_callable=AsyncMock) as sleep:
            await bot.fsm_timeout_task(601, context)
        sleep.assert_awaited_once_with(180)
        self.assertIsNone(await context.get_state())
        self.fake.calls.clear()
        await self.send(601, callback="save_search_old")
        await self.send(601, "PROFILE")
        self.assertEqual(await db_manager.get_profile("PROFILE", 601), (None, None))
        await context.set_state(bot.FormRecherche.resultats_affiches)
        await context.set_data({"final_payload": {}, "airline": "", "search_nonce": "new"})
        await self.send(601, callback="save_search_old")
        self.assertEqual(await context.get_state(), bot.FormRecherche.resultats_affiches.state)

    async def test_profile_ownership_and_revoked_writes(self):
        await self.authorize(701)
        await self.authorize(702)
        await db_manager.save_profile("P", 701, {"destinations": []}, "")
        self.assertEqual(await db_manager.get_profile("P", 702), (None, None))
        await self.send(702, "P-1(60)-20-[08:00-20:00]")
        self.assertTrue(any("n'existe pas" in getattr(call, "text", "") for call in self.fake.calls))
        await users.change_status(701, 8, "SUSPENDED")
        self.assertFalse(await db_manager.save_profile_if_authorized("P", 701, {"changed": True}, ""))
        self.assertFalse(await db_manager.delete_profile_if_authorized("P", 701))
        self.assertEqual(await db_manager.get_profile("P", 701), ({"destinations": []}, ""))

    async def test_authorized_own_profile_menu(self):
        await self.authorize(801)
        payload = {"trip_type": "OW", "destinations": [
            {"origin": "ALG", "destination": "PAR", "departure_date": "2026-07-25"}]}
        await db_manager.save_profile("MYPROFILE", 801, payload, "")
        await self.send(801, callback="menu_profiles")
        self.assertTrue(any("MYPROFILE" in getattr(call, "text", "") for call in self.fake.calls))


if __name__ == "__main__":
    unittest.main()
