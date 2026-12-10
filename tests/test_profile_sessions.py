"""Deterministic offline tests for correlated profile-name sessions."""
import asyncio
import copy
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from backend.bots.user_bot import access, bot, profile_sessions
from backend.database import db_manager
from backend import main
from backend.services import profiles, users, volz_api
import test_access


class Clock:
    def __init__(self):
        self.value = 100.0
        self.waits = asyncio.Queue()
        self.woken = asyncio.Event()

    def now(self):
        return self.value

    async def wait(self, seconds):
        future = asyncio.get_running_loop().create_future()
        self.waits.put_nowait((seconds, future))
        await future
        self.woken.set()

    def advance(self, future, value):
        self.value = value
        future.set_result(None)


class ProfileSessionTests(unittest.IsolatedAsyncioTestCase):
    send = test_access.AccessTests.send
    authorize = test_access.AccessTests.authorize

    async def asyncSetUp(self):
        await test_access.AccessTests.asyncSetUp(self)
        self.clock = Clock()
        for item in (patch.object(profile_sessions, "monotonic", self.clock.now),
                     patch.object(profile_sessions, "wait", self.clock.wait)):
            item.start()
            self.addCleanup(item.stop)

    async def asyncTearDown(self):
        await test_access.AccessTests.asyncTearDown(self)

    def context(self, user=901):
        return bot.dp.fsm.get_context(bot=self.fake, chat_id=user, user_id=user)

    def payload(self):
        return {"trip_type": "OW", "adults": 1, "cabin": "ECONOMY",
                "destinations": [{"origin": "ALG", "destination": "CDG",
                                  "departure_date": "2026-07-25"}]}

    async def start_result(self, user=901, nonce="search"):
        state = self.context(user)
        await state.set_state(bot.FormRecherche.resultats_affiches)
        await state.set_data({"final_payload": self.payload(), "airline": "AH", "search_nonce": nonce})
        await self.send(user, callback="save_search_" + nonce)
        session = profile_sessions.current(user, user)
        seconds, future = await self.clock.waits.get()
        self.assertEqual(seconds, 180)
        return session, future

    async def exists(self, name, user=901):
        async with db_manager.connection() as db:
            row = await (await db.execute("SELECT lifecycle FROM profiles WHERE user_id=? AND profile_code=?",
                                          (user, name))).fetchone()
        return row

    def texts(self):
        return [call.text for call in self.fake.calls if isinstance(getattr(call, "text", None), str)]

    async def test_result_prompt_timeout_and_late_reply(self):
        await self.authorize(901)
        with patch.object(bot, "session_timeout", return_value=7):
            session, future = await self.start_result()
        self.assertEqual(session.deadline - session.started, 180)
        self.assertEqual(await self.context().get_state(), bot.FormRecherche.nom_profil.state)
        self.assertTrue(any("3 minutes" in text for text in self.texts()))
        self.clock.advance(future, session.deadline)
        await session.timer
        self.assertIsNone(profile_sessions.current(901, 901))
        self.assertIsNone(await self.context().get_state())
        self.assertNotIn(901, access.sessions)
        self.assertTrue(any("Délai dépassé" in text for text in self.texts()))
        await self.send(901, "TROP_TARD", reply_to=session.prompt_id)
        self.assertIsNone(await self.exists("TROP_TARD"))

    async def test_wizard_also_starts_dedicated_deadline_without_search(self):
        await self.authorize(901)
        state = self.context()
        await state.set_state(bot.FormRecherche.compagnie)
        await state.set_data({"profile_mode": "create", "profile_wizard_nonce": "fresh",
                              "origin": "ALG", "destination": "CDG", "trip_type": "OW",
                              "dep_date": "2026-07-25", "flex_days": 1, "adults": 1,
                              "max_conn": 0, "luggage": 0,
                              "cabin_selection": {"mode": "SELECTED", "classes": ["ECONOMY"]}})
        with patch.object(volz_api, "search_flights", new_callable=AsyncMock) as search:
            await self.send(901, "AH")
            search.assert_not_awaited()
        session = profile_sessions.current(901, 901)
        seconds, _ = await self.clock.waits.get()
        self.assertEqual((seconds, session.deadline - session.started), (180, 180))
        await self.send(901, "CREATED", reply_to=session.prompt_id)
        self.assertEqual(await self.exists("CREATED"), ("ACTIVE",))
        await asyncio.gather(session.timer, return_exceptions=True)
        self.assertTrue(session.timer.cancelled())

    async def test_deadline_begins_after_successful_prompt(self):
        await self.authorize(901)
        state = self.context()
        await state.set_state(bot.FormRecherche.resultats_affiches)
        entered, release = asyncio.Event(), asyncio.Event()
        async def answer(*args, **kwargs):
            entered.set()
            await release.wait()
            return SimpleNamespace(message_id=4321)
        message = SimpleNamespace(chat=SimpleNamespace(id=901), answer=answer)
        pending = asyncio.create_task(bot.begin_profile_name(message, state, 901, self.payload(), "",
                                                            lambda current, _: current == bot.FormRecherche.resultats_affiches.state))
        await entered.wait()
        self.assertIsNone(profile_sessions.current(901, 901))
        self.clock.value = 150.0
        release.set()
        self.assertTrue(await pending)
        session = profile_sessions.current(901, 901)
        self.assertEqual((session.started, session.deadline, session.prompt_id), (150.0, 330.0, 4321))
        await self.clock.waits.get()

    async def test_revocation_during_prompt_prevents_pending_session(self):
        await self.authorize(901)
        state = self.context()
        await state.set_state(bot.FormRecherche.resultats_affiches)
        entered, release = asyncio.Event(), asyncio.Event()
        async def answer(*args, **kwargs):
            entered.set()
            await release.wait()
            return SimpleNamespace(message_id=4321)
        message = SimpleNamespace(chat=SimpleNamespace(id=901), answer=answer)
        pending = asyncio.create_task(bot.begin_profile_name(message, state, 901, self.payload(), "",
                                                            lambda current, _: current == bot.FormRecherche.resultats_affiches.state))
        await entered.wait()
        async with db_manager.connection() as db:
            await db.execute("UPDATE users SET status='SUSPENDED' WHERE telegram_id=901")
            await db.commit()
        release.set()
        self.assertFalse(await pending)
        self.assertIsNone(profile_sessions.current(901, 901))
        self.assertIsNone(await state.get_state())

    async def test_delayed_prompt_cannot_replace_newer_state(self):
        await self.authorize(901)
        state = self.context()
        await state.set_state(bot.FormRecherche.resultats_affiches)
        await state.set_data({"search_nonce": "old"})
        entered, release = asyncio.Event(), asyncio.Event()
        async def answer(*args, **kwargs):
            entered.set()
            await release.wait()
            return SimpleNamespace(message_id=4321)
        message = SimpleNamespace(chat=SimpleNamespace(id=901), answer=answer)
        pending = asyncio.create_task(bot.begin_profile_name(
            message, state, 901, self.payload(), "",
            lambda current, data: current == bot.FormRecherche.resultats_affiches.state and data.get("search_nonce") == "old"))
        await entered.wait()
        await state.clear()
        await state.set_state(bot.FormRecherche.origine)
        await state.update_data(new_workflow=True)
        release.set()
        self.assertFalse(await pending)
        self.assertIsNone(profile_sessions.current(901, 901))
        self.assertEqual(await state.get_state(), bot.FormRecherche.origine.state)
        self.assertTrue((await state.get_data())["new_workflow"])

    async def test_reply_arriving_while_prompt_is_publishing_is_processed(self):
        await self.authorize(901)
        state = self.context()
        await state.set_state(bot.FormRecherche.resultats_affiches)
        entered, release, checking = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original_auth = access.authorized
        original_guard = profile_sessions.obsolete_prompt_reply
        calls = 0
        async def authorized(user_id):
            nonlocal calls
            calls += 1
            if calls == 2:
                entered.set()
                await release.wait()
            return await original_auth(user_id)
        async def guard(*args):
            checking.set()
            return await original_guard(*args)
        message = SimpleNamespace(chat=SimpleNamespace(id=901),
                                  answer=AsyncMock(return_value=SimpleNamespace(message_id=4321)))
        with patch.object(access, "authorized", side_effect=authorized), \
                patch.object(profile_sessions, "obsolete_prompt_reply", side_effect=guard):
            begin = asyncio.create_task(bot.begin_profile_name(
                message, state, 901, self.payload(), "",
                lambda current, _: current == bot.FormRecherche.resultats_affiches.state))
            await entered.wait()
            reply = asyncio.create_task(self.send(901, "FAST", reply_to=4321))
            await checking.wait()
            self.assertFalse(reply.done())
            release.set()
            self.assertTrue(await begin)
            await reply
        self.assertEqual(await self.exists("FAST"), ("ACTIVE",))

    async def test_failed_prompt_starts_no_session_or_timer(self):
        await self.authorize(901)
        state = self.context()
        await state.set_state(bot.FormRecherche.resultats_affiches)
        message = SimpleNamespace(chat=SimpleNamespace(id=901),
                                  answer=AsyncMock(side_effect=RuntimeError("telegram unavailable")))
        result = await bot.begin_profile_name(message, state, 901, self.payload(), "",
                                              lambda current, _: current == bot.FormRecherche.resultats_affiches.state)
        self.assertFalse(result)
        self.assertIsNone(profile_sessions.current(901, 901))
        self.assertIsNone(await state.get_state())
        self.assertTrue(self.clock.waits.empty())

    async def test_cancelled_prompt_does_not_clear_newer_workflow(self):
        await self.authorize(901)
        state = self.context()
        await state.set_state(bot.FormRecherche.resultats_affiches)
        entered = asyncio.Event()
        async def answer(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()
        message = SimpleNamespace(chat=SimpleNamespace(id=901), answer=answer)
        pending = asyncio.create_task(bot.begin_profile_name(message, state, 901, self.payload(), "",
                                                            lambda current, _: current == bot.FormRecherche.resultats_affiches.state))
        await entered.wait()
        await state.clear()
        await state.set_state(bot.FormRecherche.origine)
        await state.update_data(new_workflow=True)
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        self.assertEqual(await state.get_state(), bot.FormRecherche.origine.state)
        self.assertTrue((await state.get_data())["new_workflow"])
        self.assertIsNone(profile_sessions.current(901, 901))

    async def test_cancel_during_post_prompt_authorization_clears_state(self):
        await self.authorize(901)
        state = self.context()
        await state.set_state(bot.FormRecherche.resultats_affiches)
        entered = asyncio.Event()
        calls = 0
        original = access.authorized
        async def authorized(user_id):
            nonlocal calls
            calls += 1
            if calls == 2:
                entered.set()
                await asyncio.Event().wait()
            return await original(user_id)
        message = SimpleNamespace(chat=SimpleNamespace(id=901),
                                  answer=AsyncMock(return_value=SimpleNamespace(message_id=4321)))
        with patch.object(access, "authorized", side_effect=authorized):
            pending = asyncio.create_task(bot.begin_profile_name(
                message, state, 901, self.payload(), "",
                lambda current, _: current == bot.FormRecherche.resultats_affiches.state))
            await entered.wait()
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        self.assertIsNone(await state.get_state())
        self.assertIsNone(profile_sessions.current(901, 901))

    async def test_success_and_manual_cancel_clean_timers(self):
        await self.authorize(901)
        session, _ = await self.start_result()
        await self.send(901, "OK", reply_to=session.prompt_id)
        await asyncio.gather(session.timer, return_exceptions=True)
        self.assertTrue(session.timer.cancelled())
        self.assertEqual(await self.exists("OK"), ("ACTIVE",))
        self.assertIsNone(await self.context().get_state())
        session, _ = await self.start_result(nonce="next")
        await self.send(901, "/annuler")
        await asyncio.gather(session.timer, return_exceptions=True)
        self.assertTrue(session.timer.cancelled())
        self.assertIsNone(profile_sessions.current(901, 901))
        await self.send(901, "CANCELLED", reply_to=session.prompt_id)
        self.assertIsNone(await self.exists("CANCELLED"))

    async def test_wrong_and_obsolete_replies_do_not_affect_new_session(self):
        await self.authorize(901)
        first, first_future = await self.start_result()
        self.clock.advance(first_future, first.deadline)
        await first.timer
        second, _ = await self.start_result(nonce="second")
        await self.send(901, "OLD", reply_to=first.prompt_id)
        await self.send(901, "PLAIN")
        self.assertIs(profile_sessions.current(901, 901), second)
        self.assertIsNone(await self.exists("OLD"))
        self.assertIsNone(await self.exists("PLAIN"))
        await self.send(901, "NEW", reply_to=second.prompt_id)
        self.assertEqual(await self.exists("NEW"), ("ACTIVE",))

    async def test_old_prompt_reply_cannot_be_consumed_by_new_search(self):
        await self.authorize(901)
        first, future = await self.start_result()
        self.clock.advance(future, first.deadline)
        await first.timer
        await self.send(901, "/recherche")
        self.assertEqual(await self.context().get_state(), bot.FormRecherche.origine.state)
        await self.send(901, "ALG", reply_to=first.prompt_id)
        self.assertEqual(await self.context().get_state(), bot.FormRecherche.origine.state)
        self.assertNotIn("origin", await self.context().get_data())
        await self.send(901, "ALG")
        self.assertEqual(await self.context().get_state(), bot.FormRecherche.destination.state)

    async def test_old_timer_and_stale_callbacks_cannot_touch_new_session(self):
        await self.authorize(901)
        first, _ = await self.start_result()
        await self.send(901, "/annuler")
        second, _ = await self.start_result(nonce="second")
        self.clock.value = first.deadline
        await profile_sessions._expire(first)
        await self.send(901, callback="save_search_search")
        self.assertIs(profile_sessions.current(901, 901), second)
        self.assertEqual(await self.context().get_state(), bot.FormRecherche.nom_profil.state)

    async def test_expiration_preserves_unrelated_replacement_state(self):
        await self.authorize(901)
        session, future = await self.start_result()
        state = self.context()
        await state.set_state(bot.FormRecherche.origine)
        await state.update_data(new_workflow=True)
        self.clock.advance(future, session.deadline)
        await session.timer
        self.assertEqual(await state.get_state(), bot.FormRecherche.origine.state)
        data = await state.get_data()
        self.assertTrue(data["new_workflow"])
        self.assertNotIn("profile_name_session", data)

    async def test_duplicate_and_invalid_names_do_not_extend_deadline(self):
        await self.authorize(901)
        await profiles.create(901, 901, "EXISTE", self.payload(), "")
        session, future = await self.start_result()
        self.clock.value += 45
        await self.send(901, "EXISTE", reply_to=session.prompt_id)
        await self.send(901, "???", reply_to=session.prompt_id)
        self.assertIs(profile_sessions.current(901, 901), session)
        self.assertEqual(session.deadline, session.started + 180)
        self.assertFalse(session.timer.done())
        self.clock.advance(future, session.deadline)
        await session.timer
        self.assertIsNone(await self.exists("???"))

    async def test_unrelated_input_does_not_extend_deadline(self):
        await self.authorize(901)
        session, _ = await self.start_result()
        deadline = session.deadline
        self.clock.value += 60
        await self.send(901, "texte sans réponse")
        await self.send(901, callback="pf:000000000000:search")
        self.assertIs(profile_sessions.current(901, 901), session)
        self.assertEqual(session.deadline, deadline)
        await self.send(901, "OK", reply_to=session.prompt_id)
        self.assertEqual(await self.exists("OK"), ("ACTIVE",))

    async def test_session_keeps_independent_pending_parameters(self):
        await self.authorize(901)
        state = self.context()
        await state.set_state(bot.FormRecherche.resultats_affiches)
        payload = self.payload()
        original = copy.deepcopy(payload)
        message = SimpleNamespace(chat=SimpleNamespace(id=901),
                                  answer=AsyncMock(return_value=SimpleNamespace(message_id=4321)))
        self.assertTrue(await bot.begin_profile_name(message, state, 901, payload, "AH", lambda *_: True))
        await self.clock.waits.get()
        payload["destinations"][0]["origin"] = "ORN"
        await self.send(901, "COPY", reply_to=4321)
        self.assertEqual((await profiles.get(901, 901, "COPY"))["payload"], original)

    async def test_two_simultaneous_submissions_only_save_one(self):
        await self.authorize(901)
        session, _ = await self.start_result()
        entered, release, second_entered = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original_create, original_guard = profiles.create, profile_sessions.obsolete_prompt_reply
        async def slow_create(*args):
            entered.set()
            await release.wait()
            return await original_create(*args)
        async def track_guard(message, *args):
            if message.text == "SECOND":
                second_entered.set()
            return await original_guard(message, *args)
        with patch.object(profiles, "create", side_effect=slow_create), \
                patch.object(profile_sessions, "obsolete_prompt_reply", side_effect=track_guard):
            first = asyncio.create_task(self.send(901, "FIRST", reply_to=session.prompt_id))
            await entered.wait()
            second = asyncio.create_task(self.send(901, "SECOND", reply_to=session.prompt_id))
            await second_entered.wait()
            release.set()
            await asyncio.gather(first, second)
        self.assertEqual(await self.exists("FIRST"), ("ACTIVE",))
        self.assertIsNone(await self.exists("SECOND"))

    async def test_save_accepted_before_timeout_wins_after_deadline(self):
        await self.authorize(901)
        session, future = await self.start_result()
        entered, release = asyncio.Event(), asyncio.Event()
        original = profiles.create
        async def slow_create(*args):
            entered.set()
            await release.wait()
            return await original(*args)
        self.clock.value = session.deadline - 0.1
        with patch.object(profiles, "create", side_effect=slow_create):
            save = asyncio.create_task(self.send(901, "WIN", reply_to=session.prompt_id))
            await entered.wait()
            self.clock.advance(future, session.deadline)
            await self.clock.woken.wait()
            release.set()
            await save
        self.assertEqual(await self.exists("WIN"), ("ACTIVE",))
        self.assertFalse(any("Délai dépassé" in text for text in self.texts()))

    async def test_timeout_wins_at_deadline_before_submission(self):
        await self.authorize(901)
        session, future = await self.start_result()
        self.clock.advance(future, session.deadline)
        await session.timer
        await self.send(901, "LATE", reply_to=session.prompt_id)
        self.assertIsNone(await self.exists("LATE"))
        self.assertEqual(sum("Délai dépassé" in text for text in self.texts()), 1)

    async def test_deadline_rechecked_after_authorization_wait(self):
        await self.authorize(901)
        session, _ = await self.start_result()
        entered, release = asyncio.Event(), asyncio.Event()
        original = access.authorized
        async def delayed(user_id):
            entered.set()
            await release.wait()
            return await original(user_id)
        with patch.object(access, "authorized", side_effect=delayed):
            save = asyncio.create_task(self.send(901, "LATE", reply_to=session.prompt_id))
            await entered.wait()
            self.clock.value = session.deadline
            release.set()
            await save
        self.assertIsNone(await self.exists("LATE"))
        self.assertIsNone(profile_sessions.current(901, 901))
        self.assertEqual(sum("Délai dépassé" in text for text in self.texts()), 1)

    async def test_cancel_after_save_acceptance_waits_for_terminal_result(self):
        await self.authorize(901)
        session, _ = await self.start_result()
        entered, release, cancel_entered = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original_create, original_replace = profiles.create, profile_sessions.replace
        async def slow_create(*args):
            entered.set()
            await release.wait()
            return await original_create(*args)
        async def track_replace(*args, **kwargs):
            cancel_entered.set()
            return await original_replace(*args, **kwargs)
        with patch.object(profiles, "create", side_effect=slow_create), \
                patch.object(profile_sessions, "replace", side_effect=track_replace):
            save = asyncio.create_task(self.send(901, "SAVED", reply_to=session.prompt_id))
            await entered.wait()
            cancel = asyncio.create_task(self.send(901, "/annuler"))
            await cancel_entered.wait()
            self.assertFalse(cancel.done())
            release.set()
            await asyncio.gather(save, cancel)
        self.assertEqual(await self.exists("SAVED"), ("ACTIVE",))
        self.assertIsNone(profile_sessions.current(901, 901))

    async def test_navigation_invalidates_and_isolates_users(self):
        await self.authorize(901)
        await self.authorize(902)
        first, _ = await self.start_result(901, "a")
        second, _ = await self.start_result(902, "b")
        await self.send(901, "/recherche")
        self.assertIsNone(profile_sessions.current(901, 901))
        self.assertIs(profile_sessions.current(902, 902), second)
        await self.send(901, "OLD", reply_to=first.prompt_id)
        await self.send(902, "OTHER", reply_to=second.prompt_id)
        self.assertIsNone(await self.exists("OLD"))
        self.assertEqual(await self.exists("OTHER", 902), ("ACTIVE",))

    async def test_unrelated_user_is_not_blocked_by_pending_write(self):
        await self.authorize(901)
        await self.authorize(902)
        first, _ = await self.start_result(901, "a")
        second, _ = await self.start_result(902, "b")
        entered, release = asyncio.Event(), asyncio.Event()
        original = profiles.create
        async def delayed(actor, *args):
            if actor == 901:
                entered.set()
                await release.wait()
            return await original(actor, *args)
        with patch.object(profiles, "create", side_effect=delayed):
            slow = asyncio.create_task(self.send(901, "SLOW", reply_to=first.prompt_id))
            await entered.wait()
            await self.send(902, "OTHER", reply_to=second.prompt_id)
            self.assertEqual(await self.exists("OTHER", 902), ("ACTIVE",))
            release.set()
            await slow
        self.assertEqual(await self.exists("SLOW"), ("ACTIVE",))

    async def test_expiration_does_not_cancel_running_monitor(self):
        await self.authorize(901)
        started, release = asyncio.Event(), asyncio.Event()
        async def monitor():
            started.set()
            await release.wait()
        running = asyncio.create_task(monitor())
        access.track(901, running)
        await started.wait()
        session, future = await self.start_result()
        self.clock.advance(future, session.deadline)
        await session.timer
        self.assertFalse(running.done())
        release.set()
        await running

    async def test_revocation_prevents_blocked_write_and_clears_session(self):
        await self.authorize(901)
        session, _ = await self.start_result()
        entered, release, revoked = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original_create, original_revoke = profiles.create, access.revoke
        async def delayed_create(*args):
            entered.set()
            await release.wait()
            return await original_create(*args)
        async def notify_revoke(user_id):
            revoked.set()
            await original_revoke(user_id)
        with patch.object(profiles, "create", side_effect=delayed_create), \
                patch.object(access, "revoke", side_effect=notify_revoke):
            save = asyncio.create_task(self.send(901, "DENIED", reply_to=session.prompt_id))
            await entered.wait()
            revoke = asyncio.create_task(users.change_status(901, 8, "SUSPENDED"))
            await revoked.wait()
            release.set()
            await asyncio.gather(save, revoke, return_exceptions=True)
        self.assertIsNone(await self.exists("DENIED"))
        self.assertIsNone(profile_sessions.current(901, 901))
        self.assertIsNone(await self.context().get_state())
        await asyncio.gather(session.timer, return_exceptions=True)
        self.assertTrue(session.timer.cancelled())

    async def test_repeated_cancellation_waits_for_write_and_cleans_session(self):
        await self.authorize(901)
        session, _ = await self.start_result()
        entered, release, settling = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original_create = profiles.create
        original_finish = profile_sessions._finish_after_cancellation
        async def delayed_create(*args):
            entered.set()
            await release.wait()
            return await original_create(*args)
        async def track_finish(task):
            settling.set()
            await original_finish(task)
        with patch.object(profiles, "create", side_effect=delayed_create), \
                patch.object(profile_sessions, "_finish_after_cancellation", side_effect=track_finish):
            save = asyncio.create_task(self.send(901, "SAVED", reply_to=session.prompt_id))
            await entered.wait()
            save.cancel()
            await settling.wait()
            save.cancel()
            release.set()
            result = await asyncio.gather(save, return_exceptions=True)
        self.assertIsInstance(result[0], asyncio.CancelledError)
        self.assertEqual(await self.exists("SAVED"), ("ACTIVE",))
        self.assertIsNone(profile_sessions.current(901, 901))
        self.assertIsNone(await self.context().get_state())
        self.assertTrue(session.timer.cancelled())

    async def test_notification_failure_and_shutdown_cleanup(self):
        await self.authorize(901)
        session, future = await self.start_result()
        session.notify = AsyncMock(side_effect=RuntimeError("telegram unavailable"))
        self.clock.advance(future, session.deadline)
        await session.timer
        self.assertIsNone(profile_sessions.current(901, 901))
        self.assertIsNone(await self.context().get_state())
        session, _ = await self.start_result(nonce="again")
        await profile_sessions.shutdown()
        self.assertIsNone(profile_sessions.current(901, 901))
        self.assertTrue(session.timer.cancelled())
        self.assertFalse(profile_sessions.timers)
        self.assertIsNone(await self.context().get_state())

    async def test_application_shutdown_cancels_pending_name_timer(self):
        await self.authorize(901)
        session, _ = await self.start_result()
        instance = SimpleNamespace(session=SimpleNamespace(close=AsyncMock()))
        with patch("aiogram.Bot", return_value=instance), \
                patch.object(db_manager, "init_db", new_callable=AsyncMock), \
                patch.object(profiles, "archive_all", new_callable=AsyncMock), \
                patch.object(bot.dp, "start_polling", new_callable=AsyncMock), \
                patch.object(bot.dp, "stop_polling", new_callable=AsyncMock):
            await main.run_bots("mock-user-token", None, ())
        self.assertTrue(session.timer.cancelled())
        self.assertIsNone(profile_sessions.current(901, 901))
        self.assertIsNone(await self.context().get_state())
        instance.session.close.assert_awaited_once()

    async def test_general_timeout_cannot_cancel_name_session(self):
        await self.authorize(901)
        session, _ = await self.start_result()
        with patch.object(bot.asyncio, "sleep", new_callable=AsyncMock) as sleep:
            await bot.fsm_timeout_task(901, self.context())
        sleep.assert_awaited_once()
        self.assertIs(profile_sessions.current(901, 901), session)
        await self.send(901, "OK", reply_to=session.prompt_id)
        self.assertEqual(await self.exists("OK"), ("ACTIVE",))
