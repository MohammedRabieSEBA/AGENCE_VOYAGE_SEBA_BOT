import copy
import unittest
from unittest.mock import AsyncMock, patch

from backend.bots.user_bot import bot
from backend.database import db_manager
from backend.services import airports, cabin_search, cabins, volz_api
import test_workflow


class MultiCabinTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_workflow.WorkflowTests.asyncSetUp
    callback = test_workflow.WorkflowTests.callback

    def payload(self, selection=None):
        payload = {"trip_type": "OW", "destinations": [{"origin": "ALG", "destination": "CDG",
                    "departure_date": "2026-07-25"}], "adults": 1}
        payload.update(selection or {"cabin_selection": {"mode": "ALL"}})
        return payload

    async def open_selector(self, domestic=False):
        if domestic:
            await airports.add_airport("ALG", None, 1)
            await airports.add_airport("CDG", None, 1)
        await self.state.set_data({"origin": "ALG", "destination": "CDG"})
        await bot.process_escales(self.callback("esc_0"), self.state)

    async def press(self, action):
        nonce = (await self.state.get_data())["cabin_nonce"]
        await bot.process_classe_vol(self.callback(f"cs:{nonce}:{action}"), self.state)

    async def test_selector_route_options_and_config_refresh(self):
        await self.open_selector(domestic=True)
        data = await self.state.get_data()
        self.assertEqual(data["cabin_options"], ["ECONOMY", "FIRST"])
        self.assertEqual(data["cabin_selected"], ["ECONOMY"])
        stale = data["cabin_nonce"]
        await bot.process_classe_vol(self.callback(f"cs:{stale}:t1"), self.state)
        self.assertEqual((await self.state.get_data())["cabin_selected"], ["ECONOMY"])
        await self.press("t3")
        self.assertEqual((await self.state.get_data())["cabin_selected"], ["ECONOMY", "FIRST"])
        await bot.process_classe_vol(self.callback(f"cs:{stale}:confirm"), self.state)
        self.assertEqual(await self.state.get_state(), bot.FormRecherche.classe_vol.state)
        await cabins.set_enabled("DOMESTIC", "BUSINESS", True, 0, 1)
        await self.press("confirm")
        data = await self.state.get_data()
        self.assertEqual(data["cabin_options"], ["ECONOMY", "BUSINESS", "FIRST"])
        self.assertEqual(await self.state.get_state(), bot.FormRecherche.classe_vol.state)
        await self.press("confirm")
        self.assertEqual((await self.state.get_data())["cabin_selection"],
                         {"mode": "SELECTED", "classes": ["ECONOMY", "FIRST"]})

    async def test_all_empty_and_selection_persistence(self):
        await self.open_selector()
        self.assertEqual((await self.state.get_data())["cabin_options"],
                         ["ECONOMY", "PREMIUM_ECONOMY", "FIRST"])
        await self.press("all")
        data = await self.state.get_data()
        self.assertEqual(data["cabin_mode"], "ALL")
        await self.press("all")
        await self.press("confirm")
        self.assertEqual(await self.state.get_state(), bot.FormRecherche.classe_vol.state)
        await self.press("all")
        await self.press("confirm")
        selection = (await self.state.get_data())["cabin_selection"]
        self.assertEqual(selection, {"mode": "ALL"})
        payload = self.payload({"cabin_selection": selection})
        await db_manager.save_profile("MULTI", 20, payload, "")
        self.assertEqual((await db_manager.get_profile("MULTI", 20))[0], payload)
        self.assertEqual(await db_manager.get_profile("MULTI", 21), (None, None))

    async def test_resolution_legacy_disabled_and_all_updates(self):
        legacy = self.payload({"cabin": "ECONOMY"})
        self.assertEqual((await cabin_search.resolve(legacy))[0], ("ECONOMY",))
        with self.assertRaises(cabin_search.SelectionError):
            await cabin_search.resolve(self.payload({"cabin_selection": {"mode": "SELECTED", "classes": ["UNKNOWN"]}}))
        await cabins.set_enabled("INTERNATIONAL", "BUSINESS", True, 0, 1)
        self.assertEqual((await cabin_search.resolve(self.payload()))[0],
                         ("ECONOMY", "PREMIUM_ECONOMY", "BUSINESS", "FIRST"))
        await cabins.set_enabled("INTERNATIONAL", "ECONOMY", False, 1, 1)
        with self.assertRaises(cabin_search.SelectionError):
            await cabin_search.resolve(legacy)
        self.assertEqual(legacy["cabin"], "ECONOMY")

    async def test_sequential_aggregate_partial_sort_and_payload_isolation(self):
        payload = self.payload({"cabin_selection": {"mode": "SELECTED", "classes": ["ECONOMY", "FIRST"]}})
        original = copy.deepcopy(payload)
        shared = volz_api.FlightResult(volz_api.Price(40, "DZD"), "Economy Y", "same")
        other = volz_api.FlightResult(volz_api.Price(20, "DZD"), "First F", "different")
        eur = volz_api.FlightResult(volz_api.Price(1, "EUR"), "EUR", "eur")
        async def service(request, airline, time_range):
            self.assertNotIn("cabin_selection", request)
            if request["cabin"] == "ECONOMY":
                return [shared, eur], "ok"
            return [shared, other], "ok"
        mock = AsyncMock(side_effect=service)
        with patch.object(volz_api, "search_flights", mock):
            results, outcomes = await cabin_search.search(payload, ("ECONOMY", "FIRST"))
        self.assertEqual(payload, original)
        self.assertEqual([x[1] for x in results], ["First F", "Economy Y", "EUR"])
        self.assertEqual([c.args[0]["cabin"] for c in mock.await_args_list], ["ECONOMY", "FIRST"])
        mock.side_effect = [(None, "empty"), volz_api.SearchError()]
        with patch.object(volz_api, "search_flights", mock):
            results, outcomes = await cabin_search.search(payload, ("ECONOMY", "FIRST"))
        header = cabin_search.summary(payload, "INTERNATIONAL", ("ECONOMY", "FIRST"), outcomes, results)
        self.assertIn("RECHERCHE PARTIELLE", header)
        self.assertIn("Erreur temporaire", header)
        self.assertNotIn("Aucun vol trouvé pour ces critères", header)

    async def test_monitoring_early_stop_and_frozen_cabins(self):
        payload = self.payload()
        original = copy.deepcopy(payload)
        calls = []
        async def service(request, airline, time_range):
            calls.append(request["cabin"])
            if len(calls) == 1:
                await cabins.set_enabled("INTERNATIONAL", "BUSINESS", True, 0, 1)
                return None, "empty"
            return [(volz_api.Price(40, "DZD"), "Actual First")], "ok"
        sender = AsyncMock()
        with patch.object(volz_api, "search_flights", side_effect=service), \
                patch.object(bot.access, "authorized", new_callable=AsyncMock, return_value=True), \
                patch.object(bot, "bot", sender), patch.object(bot.asyncio, "sleep", new_callable=AsyncMock):
            await bot.monitor_task(20, "PROFILE", payload, "", 3, 60, 50, ("08:00", "22:00"),
                                   20, ("ECONOMY", "PREMIUM_ECONOMY", "FIRST"))
        self.assertEqual(calls, ["ECONOMY", "PREMIUM_ECONOMY"])
        self.assertEqual(sender.send_message.await_count, 6)
        self.assertIn("Actual First", sender.send_message.await_args_list[0].args[1])
        self.assertEqual(payload, original)

    async def test_monitoring_partial_failure_and_revocation(self):
        payload = self.payload({"cabin_selection": {"mode": "SELECTED", "classes": ["ECONOMY", "FIRST"]}})
        sender = AsyncMock()
        mock = AsyncMock(side_effect=[volz_api.SearchError(), (None, "empty")])
        with patch.object(volz_api, "search_flights", mock), \
                patch.object(bot.access, "authorized", new_callable=AsyncMock, return_value=True), \
                patch.object(bot, "bot", sender):
            await bot.monitor_task(20, "PROFILE", payload, "", 1, 0, 50, ("08:00", "22:00"),
                                   20, ("ECONOMY", "FIRST"))
        self.assertIn("incomplète", sender.send_message.await_args.args[1])
        mock.reset_mock(side_effect=True)
        mock.return_value = (None, "empty")
        sender.reset_mock()
        with patch.object(volz_api, "search_flights", mock), \
                patch.object(bot.access, "authorized", new_callable=AsyncMock, side_effect=[True, True, True, False]), \
                patch.object(bot, "bot", sender):
            await bot.monitor_task(20, "PROFILE", payload, "", 1, 0, 50, ("08:00", "22:00"),
                                   20, ("ECONOMY", "FIRST"))
        self.assertEqual(mock.await_count, 1)
        sender.send_message.assert_not_awaited()

    async def test_monitoring_attempts_are_cycles(self):
        payload = self.payload({"cabin_selection": {"mode": "SELECTED", "classes": ["ECONOMY", "FIRST"]}})
        sender = AsyncMock()
        mock = AsyncMock(return_value=(None, "empty"))
        with patch.object(volz_api, "search_flights", mock), \
                patch.object(bot.access, "authorized", new_callable=AsyncMock, return_value=True), \
                patch.object(bot, "bot", sender), \
                patch.object(bot.asyncio, "sleep", new_callable=AsyncMock) as sleep:
            await bot.monitor_task(20, "PROFILE", payload, "", 2, 60, 50, ("08:00", "22:00"),
                                   20, ("ECONOMY", "FIRST"))
        self.assertEqual([x.args[0]["cabin"] for x in mock.await_args_list],
                         ["ECONOMY", "FIRST", "ECONOMY", "FIRST"])
        sleep.assert_awaited_once_with(60)
        self.assertIn("Aucun vol trouvé", sender.send_message.await_args.args[1])

    async def test_disabled_legacy_profile_is_not_executed(self):
        payload = self.payload({"cabin": "ECONOMY"})
        await db_manager.save_profile("LEGACY", 20, payload, "")
        await cabins.set_enabled("INTERNATIONAL", "ECONOMY", False, 0, 1)
        self.message.text = "LEGACY-2(60)-50-[08:00-20:00]"
        with patch.object(bot.asyncio, "create_task") as task:
            await bot.handle_monitoring(self.message, self.state)
        task.assert_not_called()
        self.assertIn("plus autorisées", self.message.answer.await_args.args[0])
        self.assertEqual((await db_manager.get_profile("LEGACY", 20))[0], payload)

    async def test_changed_configuration_rejects_old_toggle(self):
        await self.open_selector(domestic=True)
        nonce = (await self.state.get_data())["cabin_nonce"]
        await cabins.set_enabled("DOMESTIC", "FIRST", False, 0, 1)
        await bot.process_classe_vol(self.callback(f"cs:{nonce}:t3"), self.state)
        data = await self.state.get_data()
        self.assertEqual(data["cabin_options"], ["ECONOMY"])
        self.assertNotIn("FIRST", data["cabin_selected"])
        self.assertEqual(await self.state.get_state(), bot.FormRecherche.classe_vol.state)

    async def test_all_intent_survives_configuration_refresh(self):
        await self.open_selector(domestic=True)
        await self.press("all")
        await cabins.set_enabled("DOMESTIC", "BUSINESS", True, 0, 1)
        await self.press("confirm")
        data = await self.state.get_data()
        self.assertEqual(data["cabin_mode"], "ALL")
        self.assertEqual(data["cabin_selected"], ["ECONOMY", "BUSINESS", "FIRST"])
        await self.press("confirm")
        self.assertEqual((await self.state.get_data())["cabin_selection"], {"mode": "ALL"})

    async def test_immediate_partial_results_remain_saveable(self):
        await self.state.set_data({"origin": "ALG", "destination": "CDG", "trip_type": "OW",
                                   "dep_date": "2026-07-25", "adults": 1, "max_conn": 0,
                                   "luggage": 0, "cabin_selection": {"mode": "SELECTED",
                                   "classes": ["ECONOMY", "FIRST"]}})
        self.message.text = "NON"
        mock = AsyncMock(side_effect=[([(volz_api.Price(40, "DZD"), "Offre réelle")], "ok"),
                                      volz_api.SearchError()])
        with patch.object(volz_api, "search_flights", mock):
            await bot.process_compagnie(self.message, self.state)
        texts = [call.args[0] for call in self.message.answer.await_args_list]
        self.assertTrue(any("RECHERCHE PARTIELLE" in text for text in texts))
        self.assertIn("Offre réelle", texts)
        data = await self.state.get_data()
        await bot.ask_profile_name(self.callback("save_search_" + data["search_nonce"]), self.state)
        self.message.text = "PARTIAL"
        await bot.save_profile_final(self.message, self.state)
        saved, _ = await db_manager.get_profile("PARTIAL", 20)
        self.assertEqual(saved["cabin_selection"], {"mode": "SELECTED", "classes": ["ECONOMY", "FIRST"]})

    async def test_total_technical_failure_is_not_empty_and_remains_saveable(self):
        await self.state.set_data({"origin": "ALG", "destination": "CDG", "trip_type": "OW",
                                   "dep_date": "2026-07-25", "adults": 1, "max_conn": 0,
                                   "luggage": 0, "cabin_selection": {"mode": "ALL"}})
        self.message.text = "NON"
        with patch.object(volz_api, "search_flights", new_callable=AsyncMock, side_effect=volz_api.SearchError()):
            await bot.process_compagnie(self.message, self.state)
        texts = [call.args[0] for call in self.message.answer.await_args_list]
        self.assertTrue(any("ÉCHEC TECHNIQUE" in text for text in texts))
        self.assertFalse(any("Aucun vol trouvé" in text for text in texts))
        self.assertTrue(any("save_search" in str(call.kwargs.get("reply_markup"))
                            for call in self.message.answer.await_args_list))

    async def test_profile_display_for_legacy_explicit_and_all(self):
        base_payload = self.payload()
        sender = AsyncMock()
        with patch.object(bot, "bot", sender):
            for selection, expected in (({"cabin": "ECONOMY"}, "Classe : Economy"),
                                        ({"cabin_selection": {"mode": "SELECTED", "classes": ["ECONOMY", "FIRST"]}},
                                         "Classes : Economy, First"),
                                        ({"cabin_selection": {"mode": "ALL"}}, "Toutes les classes autorisées")):
                payload = copy.deepcopy(base_payload)
                payload.pop("cabin_selection")
                payload.update(selection)
                await bot.send_profile_page(20, [{"code": "P", "payload": payload}], 0)
                self.assertIn(expected, sender.send_message.await_args.kwargs["text"])
            await cabins.set_enabled("INTERNATIONAL", "ECONOMY", False, 0, 1)
            payload = self.payload({"cabin": "ECONOMY"})
            await bot.send_profile_page(20, [{"code": "P", "payload": payload}], 0)
            self.assertIn("Sélection indisponible", sender.send_message.await_args.kwargs["text"])
