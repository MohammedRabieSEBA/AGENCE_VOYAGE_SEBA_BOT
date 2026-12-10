"""Offline administrator profile UI and ownership checks."""
import asyncio
import copy
import json
import unittest
from datetime import date
from unittest.mock import AsyncMock, patch

from aiogram.types import Update

from backend.bots.admin_bot import bot as admin, delivery, profile_management as ui, profile_name_sessions as names
from backend.bots.user_bot import access, bot as user_bot, profile_sessions as user_sessions
from backend.database import db_manager
from backend.services import profiles, users, volz_api
from backend import main
from types import SimpleNamespace
import test_admin


class Clock:
    def __init__(self):
        self.value = 10.0
        self.waits = asyncio.Queue()
        self.woken = asyncio.Event()

    def now(self):
        return self.value

    async def wait(self, seconds):
        future = asyncio.get_running_loop().create_future()
        self.waits.put_nowait((seconds, future))
        await future
        self.woken.set()


class AdminProfileTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await test_admin.AdminTests.asyncSetUp(self)
        self.clock = Clock()
        for item in (patch.object(profiles, "admin_ids", return_value=(8, 9)),
                     patch.object(names, "admin_ids", return_value=(8, 9)),
                     patch.object(names, "now", self.clock.now),
                     patch.object(names, "wait", self.clock.wait),
                     patch("backend.services.dates.today", return_value=date(2026, 1, 1))):
            item.start()
            self.addCleanup(item.stop)
        await users.create_request(100, None, "Client", None, ())
        await users.approve(100, 8, "Client", "123", None, {"max_days": 3})

    async def asyncTearDown(self):
        await names.shutdown()
        await user_sessions.shutdown()
        await test_admin.AdminTests.asyncTearDown(self)

    context = test_admin.AdminTests.context

    async def send(self, sender=8, text=None, callback=None, reply_to=None):
        self.n += 1
        user = {"id": sender, "is_bot": False, "first_name": "A"}
        chat = {"id": sender, "type": "private"}
        message = {"message_id": self.n, "date": 1, "chat": chat, "from": user}
        if callback is None:
            message["text"] = text
            if reply_to is not None:
                message["reply_to_message"] = {"message_id": reply_to, "date": 1, "chat": chat,
                                               "from": {"id": self.fake.id, "is_bot": True, "first_name": "Bot"},
                                               "text": names.PROMPT}
            update = {"update_id": self.n, "message": message}
        else:
            update = {"update_id": self.n, "callback_query": {"id": str(self.n), "from": user,
                      "chat_instance": "test", "message": message, "data": callback}}
        await admin.dp.feed_update(self.fake, Update.model_validate(update))

    def payload(self):
        return {"trip_type": "OW", "adults": 1, "children": 2, "held_infants": 0,
                "seated_infants": 0, "max_connections": 1, "refundable": 0,
                "luggage_included": 1, "cabin_selection": {"mode": "SELECTED", "classes": ["ECONOMY", "FIRST"]},
                "destinations": [{"origin": "ALG", "destination": "CDG", "departure_date": "2026-07-25"}],
                "departure_flexibility": {"days": 3}}

    async def open_profiles(self, target=100, actor=8):
        await self.send(actor, callback=f"user:{target}")
        data = await self.context(actor).get_data()
        await self.send(actor, callback=f"apopen:{data['ap_open_nonce']}")

    async def press(self, action, actor=8):
        nonce = (await self.context(actor).get_data())["ap_nonce"]
        await self.send(actor, callback=f"ap:{nonce}:{action}")

    async def field(self, field, value, actor=8):
        await self.press(f"f{ui.KEYS.index(field)}", actor)
        await self.send(actor, text=value)

    def texts(self):
        return [c.text for c in self.fake.calls if isinstance(getattr(c, "text", None), str)]

    async def prepare_new(self):
        await self.open_profiles()
        await self.press("new")
        for field, value in (("origin", "ALG"), ("destination", "CDG"), ("departure_date", "2026-07-25")):
            await self.field(field, value)
        await self.press("save")
        session = names.sessions[8]
        seconds, future = await self.clock.waits.get()
        self.assertEqual(seconds, 180)
        return session, future

    async def test_empty_list_create_for_owner_and_duplicate(self):
        with patch.object(volz_api, "search_flights", new_callable=AsyncMock) as search:
            session, _ = await self.prepare_new()
            await self.send(text="ETE", reply_to=session.prompt_id)
            search.assert_not_awaited()
        profile = await profiles.get(8, 100, "ETE")
        self.assertEqual(profile["payload"]["destinations"][0]["origin"], "ALG")
        self.assertEqual(await profiles.list_active(8, 8) if await users.get_user(8) else [], [])
        session, _ = await self.prepare_new()
        await self.send(text="ETE", reply_to=session.prompt_id)
        self.assertIn("déjà utilisé", self.texts()[-1])
        self.assertEqual((await profiles.get(8, 100, "ETE"))["revision"], 0)
        await self.send(text="/annuler")
        self.assertNotIn(8, names.sessions)

    async def test_details_edit_preserves_other_fields_and_conflict(self):
        payload = self.payload()
        await profiles.create(8, 100, "P", payload, "AH")
        await self.open_profiles()
        await self.press("o0")
        for term in ("100", "ALG", "CDG", "Economy", "First", "enfants", "AH"):
            self.assertIn(term, self.texts()[-1])
        await self.press("edit")
        await self.field("adults", "2")
        await self.press("save")
        changed = await profiles.get(8, 100, "P")
        self.assertEqual(changed["payload"]["adults"], 2)
        for field in ("children", "cabin_selection", "departure_flexibility", "destinations"):
            self.assertEqual(changed["payload"][field], payload[field])
        self.assertEqual(changed["airline"], "AH")
        await self.press("o0")
        await self.press("edit")
        await self.field("adults", "4")
        user_change = copy.deepcopy(changed["payload"])
        user_change["children"] = 3
        await profiles.modify(100, 100, "P", 1, user_change, "AH")
        await self.press("save")
        self.assertIn("modifié entre-temps", self.texts()[-1])
        self.assertEqual((await profiles.get(8, 100, "P"))["payload"], user_change)

    async def test_two_administrators_cannot_overwrite_each_other(self):
        await profiles.create(8, 100, "P", self.payload(), "")
        for actor, value in ((8, "2"), (9, "4")):
            await self.open_profiles(actor=actor)
            await self.press("o0", actor)
            await self.press("edit", actor)
            await self.field("adults", value, actor)
        await asyncio.gather(self.press("save", 8), self.press("save", 9))
        profile = await profiles.get(8, 100, "P")
        self.assertIn(profile["payload"]["adults"], (2, 4))
        self.assertEqual(profile["revision"], 1)
        self.assertTrue(any("modifié entre-temps" in text for text in self.texts()))

    async def test_delete_confirmation_cancel_stale_and_history(self):
        await profiles.create(8, 100, "P", self.payload(), "AH")
        await self.open_profiles()
        await self.press("o0")
        await self.press("delete")
        self.assertIn("Utilisateur : 100", self.texts()[-1])
        old = (await self.context().get_data())["ap_nonce"]
        await self.press("list")
        await self.send(callback=f"ap:{old}:confirm")
        self.assertEqual((await profiles.get(8, 100, "P"))["revision"], 0)
        await self.press("o0")
        await self.press("delete")
        old = (await self.context().get_data())["ap_nonce"]
        await self.press("confirm")
        await self.send(callback=f"ap:{old}:confirm")
        with self.assertRaises(profiles.Missing):
            await profiles.get(8, 100, "P")
        async with db_manager.connection() as db:
            row = await (await db.execute("SELECT payload,lifecycle FROM profiles WHERE user_id=100 AND profile_code='P'")).fetchone()
            history = (await (await db.execute("SELECT count(*) FROM profile_history WHERE user_id=100")).fetchone())[0]
        self.assertEqual((json.loads(row[0]), row[1], history), (self.payload(), "DELETED", 1))

    async def test_delete_conflict_and_switch_target_stale_token(self):
        await users.create_request(101, None, "Second", None, ())
        await users.approve(101, 8, "Second", "123", None, {})
        await profiles.create(8, 100, "P", self.payload(), "")
        await self.open_profiles()
        await self.press("o0")
        await self.press("delete")
        old = (await self.context().get_data())["ap_nonce"]
        updated = self.payload()
        updated["adults"] = 2
        await profiles.modify(100, 100, "P", 0, updated)
        await self.press("confirm")
        self.assertIn("modifié", self.texts()[-1])
        await self.send(callback="user:101")
        await self.send(callback=f"ap:{old}:confirm")
        self.assertEqual((await profiles.get(8, 100, "P"))["payload"], updated)
        self.assertEqual(await profiles.list_active(8, 101), [])

    async def test_concurrent_owner_edit_and_admin_delete_have_one_winner(self):
        payload = self.payload()
        await profiles.create(8, 100, "P", payload, "")
        await self.open_profiles()
        await self.press("o0")
        await self.press("delete")
        updated = copy.deepcopy(payload)
        updated["adults"] = 2
        _, owner_result = await asyncio.gather(
            self.press("confirm"), profiles.modify(100, 100, "P", 0, updated), return_exceptions=True)
        async with db_manager.connection() as db:
            row = await (await db.execute("SELECT payload,lifecycle,revision FROM profiles WHERE user_id=100 AND profile_code='P'")).fetchone()
        if row[1] == "DELETED":
            self.assertIsInstance(owner_result, profiles.Missing)
            self.assertEqual(json.loads(row[0]), payload)
        else:
            self.assertIsNone(owner_result)
            self.assertEqual((row[1], json.loads(row[0])), ("ACTIVE", updated))
        self.assertEqual(row[2], 1)

    async def test_admin_authorization_and_tampered_callbacks(self):
        await profiles.create(8, 100, "P", self.payload(), "")
        await self.open_profiles()
        token = (await self.context().get_data())["ap_nonce"]
        before = len(self.fake.calls)
        await self.send(10, callback=f"ap:{token}:o0")
        self.assertEqual(len(self.fake.calls), before)
        await self.send(8, callback=f"ap:{token}:o999999")
        await self.send(8, callback=f"ap:{token}:confirm")
        self.assertEqual((await profiles.get(8, 100, "P"))["revision"], 0)
        for method in self.fake.calls:
            markup = getattr(method, "reply_markup", None)
            for row in getattr(markup, "inline_keyboard", ()):
                for button in row:
                    if button.callback_data:
                        self.assertLessEqual(len(button.callback_data.encode()), 64)

    async def test_flexible_dates_cabin_and_permission_validation(self):
        await self.open_profiles()
        await self.press("new")
        for field, value in (("origin", "ALG"), ("destination", "CDG"), ("departure_date", "2026-07-25"),
                             ("days", "4"), ("cabin", "ECONOMY,FIRST")):
            await self.field(field, value)
        await self.press("save")
        self.assertIn("Critères invalides", self.texts()[-1])
        self.assertNotIn(8, names.sessions)
        await self.press("editor")
        await self.field("days", "3")
        await self.press("save")
        session = names.sessions[8]
        await self.clock.waits.get()
        await self.send(text="P", reply_to=session.prompt_id)
        saved = (await profiles.get(8, 100, "P"))["payload"]
        self.assertEqual(saved["departure_flexibility"], {"days": 3})
        self.assertEqual(saved["cabin_selection"]["classes"], ["ECONOMY", "FIRST"])

    async def test_disabled_cabin_is_rejected_before_name_prompt(self):
        await self.open_profiles()
        await self.press("new")
        for field, value in (("origin", "ALG"), ("destination", "CDG"),
                             ("departure_date", "2026-07-25"), ("cabin", "BUSINESS")):
            await self.field(field, value)
        await self.press("save")
        self.assertIn("Critères invalides", self.texts()[-1])
        self.assertNotIn(8, names.sessions)
        self.assertEqual(await profiles.list_active(8, 100), [])

    async def test_profile_name_timeout_late_reply_and_admin_isolation(self):
        session, future = await self.prepare_new()
        self.clock.value = session.deadline
        future.set_result(None)
        await session.timer
        self.assertNotIn(8, names.sessions)
        self.assertIsNone(await self.context().get_state())
        await self.send(text="LATE", reply_to=session.prompt_id)
        self.assertEqual(await profiles.list_active(8, 100), [])
        self.assertTrue(any("Délai dépassé" in text for text in self.texts()))

    async def test_old_name_reply_cannot_complete_new_name_session(self):
        first, _ = await self.prepare_new()
        await self.send(text="/annuler")
        second, _ = await self.prepare_new()
        await self.send(text="OLD", reply_to=first.prompt_id)
        await self.send(text="PLAIN")
        self.assertIs(names.sessions.get(8), second)
        self.assertEqual(await profiles.list_active(8, 100), [])
        await self.send(text="NEW", reply_to=second.prompt_id)
        self.assertEqual((await profiles.get(8, 100, "NEW"))["name"], "NEW")

    async def test_duplicate_name_does_not_extend_admin_deadline(self):
        await profiles.create(8, 100, "TAKEN", self.payload(), "")
        session, future = await self.prepare_new()
        self.clock.value += 70
        deadline = session.deadline
        await self.send(text="TAKEN", reply_to=session.prompt_id)
        self.assertEqual(names.sessions[8].deadline, deadline)
        self.clock.value = deadline
        future.set_result(None)
        await session.timer
        self.assertNotIn(8, names.sessions)
        self.assertEqual((await profiles.get(8, 100, "TAKEN"))["revision"], 0)

    async def test_admin_and_user_name_sessions_are_separate(self):
        await users.create_request(8, None, "Admin", None, ())
        await users.approve(8, 8, "Admin", "123", None, {"max_days": 3})
        admin_session, _ = await self.prepare_new()
        user_state = user_bot.dp.fsm.get_context(bot=self.fake, chat_id=8, user_id=8)
        await user_state.set_state(user_bot.FormRecherche.resultats_affiches)
        message = type("Prompt", (), {"chat": type("Chat", (), {"id": 8})(),
                                     "answer": AsyncMock(return_value=type("Reply", (), {"message_id": 700})())})()
        await user_bot.begin_profile_name(message, user_state, 8, self.payload(), "", lambda *_: True)
        user_session = user_sessions.current(8, 8)
        self.assertIsNotNone(user_session)
        self.assertIs(names.sessions[8], admin_session)
        await self.send(text="/annuler")
        self.assertNotIn(8, names.sessions)
        self.assertIs(user_sessions.current(8, 8), user_session)

    async def test_admin_allowlist_revocation_and_self_target_are_enforced(self):
        await users.create_request(8, None, "Admin", None, ())
        await users.approve(8, 8, "Admin", "123", None, {"max_days": 3})
        await profiles.create(8, 8, "SELF", self.payload(), "")
        with patch.object(profiles, "admin_ids", return_value=()):
            with self.assertRaises(profiles.Unauthorized):
                await profiles.modify(8, 8, "SELF", 0, self.payload(), as_admin=True)
        session, _ = await self.prepare_new()
        with patch.object(names, "admin_ids", return_value=()):
            await self.send(text="DENIED", reply_to=session.prompt_id)
        self.assertNotIn(8, names.sessions)
        self.assertEqual(await profiles.list_active(8, 100), [])

    async def test_timeout_and_save_are_serialized(self):
        session, future = await self.prepare_new()
        entered, release = asyncio.Event(), asyncio.Event()
        original = profiles.create
        async def delayed(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)
        with patch.object(profiles, "create", side_effect=delayed):
            save = asyncio.create_task(self.send(text="WIN", reply_to=session.prompt_id))
            await entered.wait()
            self.clock.value = session.deadline
            future.set_result(None)
            await self.clock.woken.wait()
            release.set()
            await save
        self.assertEqual((await profiles.get(8, 100, "WIN"))["name"], "WIN")
        self.assertFalse(any("Délai dépassé" in text for text in self.texts()))

    async def test_cancel_before_and_after_save_acceptance(self):
        first, _ = await self.prepare_new()
        await self.send(text="/annuler")
        await self.send(text="LATE", reply_to=first.prompt_id)
        self.assertEqual(await profiles.list_active(8, 100), [])
        second, _ = await self.prepare_new()
        entered, release, cancellation_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original = profiles.create
        async def delayed(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)
        async def cancel():
            cancellation_started.set()
            await self.send(text="/annuler")
        with patch.object(profiles, "create", side_effect=delayed):
            save = asyncio.create_task(self.send(text="SAVED", reply_to=second.prompt_id))
            await entered.wait()
            pending_cancel = asyncio.create_task(cancel())
            await cancellation_started.wait()
            release.set()
            await asyncio.gather(save, pending_cancel)
        self.assertEqual((await profiles.get(8, 100, "SAVED"))["name"], "SAVED")
        self.assertNotIn(8, names.sessions)

    async def test_admin_removed_while_write_waits_cannot_create(self):
        session, _ = await self.prepare_new()
        entered, release = asyncio.Event(), asyncio.Event()
        allowed = [8, 9]
        original = profiles.create
        async def delayed(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)
        with patch.object(profiles, "create", side_effect=delayed), \
                patch.object(profiles, "admin_ids", side_effect=lambda: tuple(allowed)), \
                patch.object(names, "admin_ids", side_effect=lambda: tuple(allowed)):
            pending = asyncio.create_task(self.send(text="DENIED", reply_to=session.prompt_id))
            await entered.wait()
            allowed.remove(8)
            release.set()
            await pending
        self.assertNotIn(8, names.sessions)
        self.assertEqual(await profiles.list_active(8, 100), [])

    async def test_target_revoked_during_name_entry_prevents_write(self):
        session, _ = await self.prepare_new()
        await users.change_status(100, 8, "SUSPENDED")
        await self.send(text="DENIED", reply_to=session.prompt_id)
        async with db_manager.connection() as db:
            count = (await (await db.execute("SELECT count(*) FROM profiles WHERE user_id=100")).fetchone())[0]
        self.assertEqual(count, 0)
        self.assertNotIn(8, names.sessions)

    async def test_obsolete_name_reply_does_not_target_new_user(self):
        await users.create_request(101, None, "Second", None, ())
        await users.approve(101, 8, "Second", "123", None, {})
        first, _ = await self.prepare_new()
        await self.send(callback="user:101")
        await self.open_profiles(101)
        await self.press("new")
        await self.send(text="OLD", reply_to=first.prompt_id)
        data = await self.context().get_data()
        self.assertEqual(data["ap_owner"], 101)
        self.assertEqual(await profiles.list_active(8, 100), [])
        self.assertEqual(await profiles.list_active(8, 101), [])

    async def test_created_profile_persists_after_reinitialization(self):
        session, _ = await self.prepare_new()
        await self.send(text="PERSIST", reply_to=session.prompt_id)
        before = await profiles.get(8, 100, "PERSIST")
        await db_manager.init_db()
        self.assertEqual(await profiles.get(8, 100, "PERSIST"), before)

    async def test_expiration_during_name_prompt_prevents_creation(self):
        session, _ = await self.prepare_new()
        with patch("backend.services.dates.today", return_value=date(2026, 7, 26)):
            await self.send(text="EXPIRED", reply_to=session.prompt_id)
        self.assertEqual(await profiles.list_active(8, 100), [])
        self.assertNotIn(8, names.sessions)
        self.assertTrue(any("expiré" in text for text in self.texts()))

    async def test_suspended_target_profile_access_fails_closed(self):
        await profiles.create(8, 100, "P", self.payload(), "")
        await users.change_status(100, 8, "SUSPENDED")
        await self.open_profiles()
        self.assertIn("non autorisé", self.texts()[-1])

    async def test_target_revoked_or_profile_expired_during_edit(self):
        await profiles.create(8, 100, "P", self.payload(), "")
        await self.open_profiles()
        await self.press("o0")
        await self.press("edit")
        await self.field("adults", "2")
        with patch("backend.services.dates.today", return_value=date(2026, 7, 29)):
            await self.press("save")
        self.assertIn("Critères invalides", self.texts()[-1])
        self.assertEqual(await profiles.list_active(8, 100), [])

    async def test_expiration_between_editor_read_and_write_is_archived(self):
        payload = self.payload()
        await profiles.create(8, 100, "P", payload, "")
        await self.open_profiles()
        await self.press("o0")
        await self.press("edit")
        await self.field("departure_date", "2026-08-01")
        clock = [date(2026, 7, 27)]
        original_validate = profiles._validate
        async def cross_midnight(*args, **kwargs):
            raw = await original_validate(*args, **kwargs)
            clock[0] = date(2026, 7, 28)
            return raw
        with patch("backend.services.dates.today", side_effect=lambda: clock[0]), \
                patch.object(profiles, "_validate", side_effect=cross_midnight):
            await self.press("save")
        async with db_manager.connection() as db:
            row = await (await db.execute("SELECT payload,lifecycle,revision FROM profiles WHERE user_id=100 AND profile_code='P'")).fetchone()
        self.assertEqual((json.loads(row[0]), row[1:]), (payload, ("ARCHIVED", 1)))

    async def test_round_trip_creation_preserves_passengers_and_airline(self):
        await self.open_profiles()
        await self.press("new")
        for field, value in (("origin", "ALG"), ("destination", "CDG"), ("trip_type", "RT"),
                             ("departure_date", "2026-07-25"), ("return_date", "2026-08-03"),
                             ("adults", "2"), ("children", "1"), ("held_infants", "1"),
                             ("seated_infants", "0"), ("cabin", "TOUTES"), ("airline", "AH")):
            await self.field(field, value)
        await self.press("save")
        session = names.sessions[8]
        await self.clock.waits.get()
        await self.send(text="RETOUR", reply_to=session.prompt_id)
        profile = await profiles.get(8, 100, "RETOUR")
        self.assertEqual((profile["payload"]["trip_type"], profile["payload"]["children"], profile["airline"]), ("RT", 1, "AH"))
        self.assertNotIn("departure_flexibility", profile["payload"])
        self.assertEqual(profile["payload"]["destinations"][0]["return_date"], "2026-08-03")

    async def test_running_monitor_not_changed_by_admin_edit(self):
        payload = self.payload()
        await profiles.create(8, 100, "P", payload, "")
        snapshot = await profiles.prepare(100, 100, "P")
        await self.open_profiles()
        await self.press("o0")
        await self.press("edit")
        await self.field("adults", "4")
        await self.press("save")
        self.assertEqual(snapshot.payload, payload)
        self.assertEqual(snapshot.execution.owner, 100)

    async def test_shutdown_cancels_name_session(self):
        session, _ = await self.prepare_new()
        await names.shutdown()
        self.assertTrue(session.timer.cancelled())
        self.assertNotIn(8, names.sessions)
        self.assertIsNone(await self.context().get_state())

    async def test_shared_application_shutdown_cancels_admin_name_timer(self):
        session, _ = await self.prepare_new()
        user_instance = SimpleNamespace(session=SimpleNamespace(close=AsyncMock()))
        admin_instance = SimpleNamespace(session=SimpleNamespace(close=AsyncMock()))
        async def idle_worker(*args):
            await asyncio.Event().wait()
        with patch("aiogram.Bot", side_effect=[user_instance, admin_instance]), \
                patch.object(user_bot, "bot", None), \
                patch.object(db_manager, "init_db", new_callable=AsyncMock), \
                patch.object(profiles, "archive_all", new_callable=AsyncMock), \
                patch.object(user_bot.dp, "start_polling", new_callable=AsyncMock), \
                patch.object(user_bot.dp, "stop_polling", new_callable=AsyncMock), \
                patch.object(admin.dp, "start_polling", new_callable=AsyncMock), \
                patch.object(admin.dp, "stop_polling", new_callable=AsyncMock), \
                patch.object(delivery, "worker", side_effect=idle_worker):
            await main.run_bots("user-token", "admin-token", (8,))
        self.assertTrue(session.timer.cancelled())
        self.assertNotIn(8, names.sessions)
        self.assertIsNone(await self.context().get_state())
