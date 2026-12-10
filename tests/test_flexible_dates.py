import asyncio
import copy
import unittest
from dataclasses import replace
from datetime import date, datetime, timezone
from unittest.mock import AsyncMock, patch

from backend.bots.user_bot import bot
from backend.database import db_manager
from backend.services import cabin_search, date_search, dates, tasks, users, volz_api
import executor_support
import test_workflow


class FlexibleDateTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_workflow.WorkflowTests.asyncSetUp
    callback = test_workflow.WorkflowTests.callback
    reply_name = test_workflow.WorkflowTests.reply_name

    def payload(self, days=3, trip="OW"):
        destination = {"origin": "ALG", "destination": "CDG", "departure_date": "2026-12-30"}
        payload = {"trip_type": trip, "destinations": [destination], "adults": 1,
                   "cabin_selection": {"mode": "SELECTED", "classes": ["ECONOMY", "FIRST"]}}
        if trip == "OW":
            payload["departure_flexibility"] = {"days": days}
        else:
            destination["return_date"] = "2027-01-10"
        return payload

    async def limit(self, value):
        user = await users.get_user(20)
        self.assertTrue(await users.update_field(20, 1, "max_days", value, users.snapshot(user)))

    async def flex_action(self, action):
        data = await self.state.get_data()
        await bot.process_flex(self.callback(f"df:{data['flex_nonce']}:{action}"), self.state)

    async def test_date_validation_calendar_and_timezone(self):
        self.assertEqual([d.isoformat() for d in dates.date_range("2026-12-30", 3)],
                         ["2026-12-30", "2026-12-31", "2027-01-01"])
        self.assertEqual([d.isoformat() for d in dates.date_range("2028-02-28", 3)],
                         ["2028-02-28", "2028-02-29", "2028-03-01"])
        for value in (0, -1, 8, 1.5, True, "2"):
            with self.assertRaises(dates.DateError):
                dates.validate_duration(value, 7)
        for value in ("2026-02-29", "2026-1-01", "2026-13-01", None):
            with self.assertRaises(dates.DateError):
                dates.parse_iso(value)
        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2027, 1, 1, 0, 30, tzinfo=timezone.utc).astimezone(tz)
        with patch.object(dates, "today", self.date_patch.temp_original), patch.object(dates, "datetime", FixedDatetime):
            with patch.object(dates, "timezone", return_value="America/New_York"):
                self.assertEqual(dates.today(), date(2026, 12, 31))
            with patch.object(dates, "timezone", return_value="Africa/Algiers"):
                self.assertEqual(dates.today(), date(2027, 1, 1))

    async def test_ui_default_limit_refresh_and_stale_callbacks(self):
        await self.state.set_state(bot.FormRecherche.date_aller)
        await self.state.update_data(trip_type="OW")
        self.message.text = "2026-12-30"
        await bot.process_date_aller(self.message, self.state)
        self.assertEqual(await self.state.get_state(), bot.FormRecherche.passagers.state)
        self.assertEqual((await self.state.get_data())["flex_days"], 1)
        await self.limit(3)
        await self.state.set_state(bot.FormRecherche.date_aller)
        await self.state.update_data(trip_type="OW")
        await bot.process_date_aller(self.message, self.state)
        self.assertEqual(await self.state.get_state(), bot.FormRecherche.date_flex.state)
        markup = self.message.answer.await_args.kwargs["reply_markup"]
        labels = [button.text for row in markup.inline_keyboard for button in row]
        self.assertIn("3 jours", labels)
        self.assertNotIn("4 jours", labels)
        old = (await self.state.get_data())["flex_nonce"]
        await self.flex_action("v7")
        self.assertEqual((await self.state.get_data())["flex_stage"], "options")
        await self.flex_action("v3")
        self.assertIn("01/01/2027", self.message.edit_text.await_args.args[0])
        await bot.process_flex(self.callback(f"df:{old}:confirm"), self.state)
        self.assertEqual(await self.state.get_state(), bot.FormRecherche.date_flex.state)
        await self.limit(2)
        await self.flex_action("confirm")
        self.assertEqual((await self.state.get_data())["flex_limit"], 2)
        self.assertEqual((await self.state.get_data())["flex_stage"], "options")
        await self.flex_action("v2")
        await self.flex_action("confirm")
        self.assertEqual(await self.state.get_state(), bot.FormRecherche.passagers.state)
        self.assertEqual((await self.state.get_data())["flex_days"], 2)
        await self.state.clear()
        await self.flex_action_if_possible(old)
        self.assertIsNone(await self.state.get_state())

    async def test_duration_keyboard_matches_each_permission(self):
        for limit in (2, 3, 5, 7):
            await self.limit(limit)
            await self.state.set_state(bot.FormRecherche.date_aller)
            await self.state.update_data(trip_type="OW")
            self.message.text = "2026-12-30"
            await bot.process_date_aller(self.message, self.state)
            markup = self.message.answer.await_args.kwargs["reply_markup"]
            options = [button.text for row in markup.inline_keyboard for button in row
                       if button.callback_data.split(":")[-1].startswith("v")]
            self.assertEqual(len(options), limit)

    async def flex_action_if_possible(self, nonce):
        await bot.process_flex(self.callback(f"df:{nonce}:confirm"), self.state)

    async def test_ui_invalid_past_today_and_fixed_round_trip(self):
        await self.state.set_state(bot.FormRecherche.date_aller)
        await self.state.update_data(trip_type="RT")
        with patch.object(dates, "today", return_value=date(2026, 12, 30)):
            self.message.text = "2026-12-29"
            await bot.process_date_aller(self.message, self.state)
            self.assertEqual(await self.state.get_state(), bot.FormRecherche.date_aller.state)
            self.message.text = "2026-12-30"
            await bot.process_date_aller(self.message, self.state)
            self.assertEqual(await self.state.get_state(), bot.FormRecherche.date_retour.state)
            self.message.text = "2026-12-29"
            await bot.process_date_retour(self.message, self.state)
            self.assertEqual(await self.state.get_state(), bot.FormRecherche.date_retour.state)
            self.message.text = "2027-01-03"
            await bot.process_date_retour(self.message, self.state)
            self.assertEqual(await self.state.get_state(), bot.FormRecherche.passagers.state)
        self.assertEqual(len(dates.plan(self.payload(trip="RT"), 7)), 1)
        injected = self.payload(trip="RT")
        injected["departure_flexibility"] = {"days": 2}
        with self.assertRaises(dates.DateError):
            dates.plan(injected, 7)

    async def test_permission_reduction_legacy_and_atomic_save(self):
        await self.limit(3)
        payload = self.payload()
        legacy = self.payload()
        legacy.pop("departure_flexibility")
        self.assertEqual(len(dates.plan(legacy, 1)), 1)
        self.assertEqual(len((await date_search.prepare(payload, 20)).dates), 3)
        await self.limit(2)
        with self.assertRaises(dates.DateError):
            await date_search.prepare(payload, 20)
        self.assertFalse(await db_manager.save_profile_if_authorized("P", 20, payload, "", required_days=3))
        self.assertFalse(await db_manager.save_profile_if_authorized("P", 20, payload, "", required_days=1))
        self.assertEqual(await db_manager.get_profile("P", 20), (None, None))
        with self.assertRaises(dates.DateError):
            await date_search.prepare(payload, 999)

    async def test_flexible_profile_saved_and_permission_rechecked(self):
        await self.limit(3)
        payload = self.payload()
        await self.state.set_data({"final_payload": payload, "airline": "AH"})
        await self.state.set_state(bot.FormRecherche.compagnie)
        await bot.begin_profile_name(self.message, self.state, 20, payload, "AH", lambda *_: True)
        self.reply_name()
        self.message.text = "FLEX"
        await bot.save_profile_final(self.message, self.state)
        self.assertEqual((await db_manager.get_profile("FLEX", 20))[0], payload)
        await self.state.set_data({"final_payload": payload, "airline": "AH"})
        await self.state.set_state(bot.FormRecherche.compagnie)
        await bot.begin_profile_name(self.message, self.state, 20, payload, "AH", lambda *_: True)
        self.reply_name()
        await self.limit(1)
        self.message.text = "DENIED"
        await bot.save_profile_final(self.message, self.state)
        self.assertEqual(await db_manager.get_profile("DENIED", 20), (None, None))

    async def test_combinations_coverage_dedup_and_immutable_payload(self):
        await self.limit(3)
        payload = self.payload()
        original = copy.deepcopy(payload)
        execution = await date_search.prepare(payload, 20)
        calls = []
        async def service(request, airline, time_range):
            calls.append((request["destinations"][0]["departure_date"], request["cabin"]))
            self.assertNotIn("departure_flexibility", request)
            self.assertNotIn("cabin_selection", request)
            if len(calls) == 4:
                raise volz_api.SearchError()
            return [volz_api.FlightResult(volz_api.Price(100 - len(calls), "DZD"),
                                          f"Offre {calls[-1]}", "same")], "ok"
        progress = AsyncMock()
        with patch.object(volz_api, "search_flights", side_effect=service):
            results, outcomes = await date_search.search(payload, execution, authorized=AsyncMock(return_value=True), progress=progress)
        self.assertEqual(calls, [(day, cabin) for day in ("2026-12-30", "2026-12-31", "2027-01-01")
                                 for cabin in ("ECONOMY", "FIRST")])
        self.assertEqual(payload, original)
        self.assertEqual(len(results), 3)
        self.assertEqual([price for price, _ in results], sorted(price for price, _ in results))
        self.assertEqual(progress.await_count, 6)
        header = date_search.summary(payload, execution, outcomes, results)
        self.assertIn("RECHERCHE PARTIELLE", header)
        self.assertIn("31/12/2026 — First", header)
        self.assertIn("Combinaisons terminées : 5/6", header)
        with self.assertRaises(dates.DateError):
            await date_search.search(payload, replace(execution, dates=execution.dates * 3), authorized=AsyncMock(return_value=True))
        with self.assertRaises(cabin_search.SelectionError):
            cabin_search.api_payload(payload, "ECONOMY")
        invalid = self.payload(trip="RT")
        invalid["destinations"][0]["departure_date"] = ["2026-12-30", "2026-12-31"]
        with self.assertRaises(dates.DateError):
            cabin_search.api_payload(invalid, "ECONOMY")

    async def test_monitoring_early_stop_and_captured_permission(self):
        await self.limit(3)
        payload = self.payload()
        await date_search.prepare(payload, 20)
        await self.limit(1)
        with self.assertRaises(dates.DateError):
            await date_search.prepare(payload, 20)
        # A persistent launch must recheck the current permission.
        await self.limit(3)
        calls = []
        async def service(request, airline, time_range):
            calls.append((request["destinations"][0]["departure_date"], request["cabin"]))
            if len(calls) == 3:
                return [(volz_api.Price(40, "DZD"), "Départ 31/12/2026 — First")], "ok"
            return None, "empty"
        sender = AsyncMock()
        with patch.object(volz_api, "search_flights", side_effect=service):
            executor, task_id, controller = await executor_support.start(self, payload, attempts=2, sender=sender)
            await executor_support.finish(executor, task_id, controller)
        self.assertEqual(calls, [("2026-12-30", "ECONOMY"), ("2026-12-30", "FIRST"),
                                 ("2026-12-31", "ECONOMY")])
        self.assertEqual(sender.send_message.await_count, 6)
        self.assertIn("31/12/2026 — First", sender.send_message.await_args_list[0].args[1])

    async def test_each_monitoring_attempt_is_a_complete_multiday_cycle(self):
        await self.limit(3)
        payload = self.payload()
        sender = AsyncMock()
        with patch.object(volz_api, "search_flights", new_callable=AsyncMock, return_value=(None, "empty")) as search:
            executor, task_id, controller = await executor_support.start(self, payload, attempts=2, sender=sender)
            await executor_support.finish(executor, task_id, controller)
        self.assertEqual(search.await_count, 12)
        cycles = await tasks.attempts(20, 20, task_id)
        self.assertGreaterEqual((datetime.fromisoformat(cycles[1]["executed_at"])
                                 - datetime.fromisoformat(cycles[0]["executed_at"])).total_seconds(), 60)

    async def test_revocation_cancels_running_multiday_execution(self):
        await self.limit(3)
        payload = self.payload()
        started = asyncio.Event()
        sender = AsyncMock()
        async def service(*args):
            started.set()
            await asyncio.Event().wait()
        with patch.object(volz_api, "search_flights", side_effect=service) as search:
            executor, task_id, task = await executor_support.start(self, payload, sender=sender)
            await started.wait()
            await users.change_status(20, 1, "SUSPENDED")
            self.assertTrue(task.cancelled())
            self.assertEqual(search.await_count, 1)
            sender.send_message.assert_not_awaited()

    async def test_expiration_skips_dates_and_stops_monitor(self):
        await self.limit(3)
        payload = self.payload()
        clock = [date(2026, 12, 30)]
        calls = []
        sender = AsyncMock()
        async def service(request, airline, time_range):
            calls.append(request["destinations"][0]["departure_date"])
            clock[0] = date(2027, 1, 2)
            return None, "empty"
        with patch.object(dates, "today", side_effect=lambda: clock[0]):
            with patch.object(volz_api, "search_flights", side_effect=service):
                executor, task_id, controller = await executor_support.start(self, payload, attempts=2, sender=sender)
                await executor_support.finish(executor, task_id, controller)
            self.assertEqual(calls, ["2026-12-30"])
            self.assertIn("expirées", sender.send_message.await_args.args[1])
            with self.assertRaises(dates.DateError):
                await date_search.prepare(payload, 20)

    async def test_partially_elapsed_saved_period_and_new_search_rejection(self):
        await self.limit(3)
        payload = self.payload()
        with patch.object(dates, "today", return_value=date(2027, 1, 1)):
            with self.assertRaises(dates.DateError):
                await date_search.prepare(payload, 20)
            execution = await date_search.prepare(payload, 20, allow_elapsed=True)
            self.assertEqual([x.isoformat() for x in dates.eligible(execution.dates)], ["2027-01-01"])
            sender = AsyncMock()
            with patch.object(bot, "bot", sender):
                await bot.send_profile_page(20, [{"code": "P", "payload": payload}], 0)
            self.assertIn("Dates encore éligibles", sender.send_message.await_args.kwargs["text"])

    async def test_obsolete_search_cannot_continue_or_overwrite_new_session(self):
        await self.limit(3)
        await self.state.set_data({"origin": "ALG", "destination": "CDG", "trip_type": "OW",
                                   "dep_date": "2026-12-30", "flex_days": 3, "adults": 1,
                                   "max_conn": 0, "luggage": 0,
                                   "cabin_selection": {"mode": "ALL"}})
        self.message.text = "NON"
        started, release = asyncio.Event(), asyncio.Event()
        async def service(*args):
            started.set()
            await release.wait()
            return None, "empty"
        with patch.object(volz_api, "search_flights", side_effect=service) as search:
            task = asyncio.create_task(bot.process_compagnie(self.message, self.state))
            await started.wait()
            await self.state.clear()
            await self.state.update_data(new_session=True)
            release.set()
            await task
        self.assertEqual(search.await_count, 1)
        self.assertEqual(await self.state.get_data(), {"new_session": True})

    async def test_progress_updates_one_message_and_partial_coverage(self):
        await self.limit(2)
        await self.state.set_data({"origin": "ALG", "destination": "CDG", "trip_type": "OW",
                                   "dep_date": "2026-12-30", "flex_days": 2, "adults": 1,
                                   "max_conn": 0, "luggage": 0,
                                   "cabin_selection": {"mode": "SELECTED", "classes": ["ECONOMY", "FIRST"]}})
        self.message.text = "NON"
        progress = AsyncMock()
        self.message.answer.return_value = progress
        responses = [(None, "empty"), volz_api.SearchError(), (None, "empty"), (None, "empty")]
        with patch.object(volz_api, "search_flights", new_callable=AsyncMock, side_effect=responses):
            await bot.process_compagnie(self.message, self.state)
        self.assertGreaterEqual(progress.edit_text.await_count, 1)
        self.assertLess(progress.edit_text.await_count, 4)
        self.assertIn("4/4", progress.edit_text.await_args.args[0])
        messages = [call.args[0] for call in self.message.answer.await_args_list]
        self.assertTrue(any("RECHERCHE PARTIELLE" in text for text in messages))
        self.assertTrue(any("30/12/2026 — First" in text for text in messages))

    async def test_revocation_prevents_later_combinations(self):
        await self.limit(3)
        payload = self.payload()
        execution = await date_search.prepare(payload, 20)
        authorized = AsyncMock(side_effect=[True, True, True, False])
        with patch.object(volz_api, "search_flights", new_callable=AsyncMock, return_value=(None, "empty")) as search:
            with self.assertRaises(cabin_search.AccessRevoked):
                await date_search.search(payload, execution, authorized=authorized)
        self.assertEqual(search.await_count, 1)
