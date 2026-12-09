"""Offline integration checks for the existing search and monitoring workflow."""
import copy
from datetime import date
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

from backend.bots.user_bot import bot
from backend.database import db_manager
from backend.services import volz_api, users
from test_foundation import Response, Session


def synthetic_flight(index, price, carrier="AH"):
    segment = {
        "id": str(index), "carrier": carrier, "aircraft": "738",
        "departure": {"iataCode": "ALG", "at": "2026-07-25T08:45:00"},
        "arrival": {"iataCode": "PAR", "at": "2026-07-25T10:45:00"},
    }
    return {
        "id": str(index), "price": {"acTotal": str(price), "currency": "DZD"},
        "itineraries": [{"segments": [segment], "numOfStops": 0}],
        "travelerPricings": [{"fareDetailsBySegment": [{
            "segmentId": str(index), "class": "Y", "cabin": "ECONOMY",
            "includedCheckedBags": {"quantity": 1},
        }]}],
    }


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = self.root / "nested" / "fresh.db"
        self.root_patch = patch.object(db_manager, "ROOT", self.root)
        self.db_patch = patch.object(db_manager, "database_path", return_value=self.db)
        self.timer_patch = patch.object(bot, "reset_fsm_timeout")
        self.clear_patch = patch.object(bot, "clear_fsm_timeout")
        self.date_patch = patch("backend.services.dates.today", return_value=date(2026, 1, 1))
        for item in (self.root_patch, self.db_patch, self.timer_patch, self.clear_patch, self.date_patch):
            item.start()
            self.addCleanup(item.stop)
        self.addCleanup(self.temp.cleanup)
        self.storage = MemoryStorage()
        self.state = FSMContext(self.storage, StorageKey(bot_id=1, chat_id=10, user_id=20))
        self.message = SimpleNamespace(
            chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=20), text="",
            answer=AsyncMock(), edit_text=AsyncMock(), edit_reply_markup=AsyncMock())
        await db_manager.init_db()
        await users.create_request(20, None, "Test", None, [])
        await users.approve(20, 1, "Test", "123", None, {})

    def callback(self, data):
        return SimpleNamespace(data=data, message=self.message,
                               from_user=self.message.from_user, answer=AsyncMock())

    async def fill_search(self, trip="OW"):
        await bot.start_recherche(self.message, self.state)
        self.assertEqual(await self.state.get_state(), bot.FormRecherche.origine.state)
        self.message.text = " alg "
        await bot.process_origine(self.message, self.state)
        self.message.text = " par "
        await bot.process_destination(self.message, self.state)
        await bot.process_type_voyage(self.callback("type_" + trip), self.state)
        self.message.text = "2026-07-25"
        await bot.process_date_aller(self.message, self.state)
        if trip == "RT":
            self.assertEqual(await self.state.get_state(), bot.FormRecherche.date_retour.state)
            self.message.text = "2026-08-03"
            await bot.process_date_retour(self.message, self.state)
        self.assertEqual(await self.state.get_state(), bot.FormRecherche.passagers.state)
        self.message.text = "2"
        await bot.process_passengers(self.message, self.state)
        await bot.process_bagages(self.callback("bag_1"), self.state)
        await bot.process_escales(self.callback("esc_1"), self.state)
        nonce = (await self.state.get_data())["cabin_nonce"]
        await bot.process_classe_vol(self.callback(f"cs:{nonce}:t0"), self.state)
        nonce = (await self.state.get_data())["cabin_nonce"]
        await bot.process_classe_vol(self.callback(f"cs:{nonce}:t1"), self.state)
        nonce = (await self.state.get_data())["cabin_nonce"]
        await bot.process_classe_vol(self.callback(f"cs:{nonce}:confirm"), self.state)
        self.assertEqual(await self.state.get_state(), bot.FormRecherche.compagnie.state)

    def expected_payload(self, trip):
        destination = {"origin": "ALG", "destination": "PAR", "departure_date": "2026-07-25"}
        if trip == "RT":
            destination["return_date"] = "2026-08-03"
        return {"trip_type": trip, "adults": 2, "children": 0, "held_infants": 0,
                "seated_infants": 0, "max_connections": 1, "refundable": 0,
                "luggage_included": 1, "cabin_selection": {"mode": "SELECTED", "classes": ["PREMIUM_ECONOMY"]},
                "destinations": [destination], "sort": "price", "desc": False,
                "itinerary_stops": {}, **({"departure_flexibility": {"days": 1}} if trip == "OW" else {})}

    async def test_one_way_search_pagination_save_and_monitor(self):
        await self.fill_search()
        flights = [synthetic_flight(i, 100 - i * 10) for i in range(1, 7)]
        flights.append(synthetic_flight(7, 1, "XX"))
        session = Session([Response({"data": flights[:4], "dictionaries": {"aircraft": {"738": "Boeing"}}}),
                           Response({"data": flights[4:]}), Response({"data": []})])
        self.message.text = " ah "
        with patch.object(volz_api.aiohttp, "ClientSession", return_value=session):
            await bot.process_compagnie(self.message, self.state)
        data = await self.state.get_data()
        expected = self.expected_payload("OW")
        self.assertEqual(data["final_payload"], expected)
        self.assertEqual([p["page"] for p in session.payloads], [1, 2, 3])
        for request in session.payloads:
            request = copy.deepcopy(request)
            request.pop("page")
            expected_request = copy.deepcopy(expected)
            expected_request.pop("cabin_selection")
            expected_request.pop("departure_flexibility", None)
            expected_request["cabin"] = "PREMIUM_ECONOMY"
            self.assertEqual(request, expected_request)
        results = data["flight_results"]
        self.assertEqual([price for price, _ in results], [40, 50, 60, 70, 80, 90])
        text = results[0][1]
        for expected_text in ("COMPAGNIE: AH", "Bagage Inclus", "40 DZD", "[ALLER] ALG ➔ PAR",
                              "25/07/2026", "08:45", "10:45", "ECONOMY", "Booking Class: Y",
                              "Boeing", "Vol Direct"):
            self.assertIn(expected_text, text)
        sent = [call.args[0] for call in self.message.answer.await_args_list]
        self.assertTrue(any("Afficher la suite" in str(call.kwargs.get("reply_markup"))
                            for call in self.message.answer.await_args_list))
        self.assertEqual(sum("MONTANT TTC" in s for s in sent), 5)
        self.message.answer.reset_mock()
        nonce = data["search_nonce"]
        await bot.paginate_flights(self.callback("next_vols_1_" + nonce), self.state)
        self.assertEqual(sum("MONTANT TTC" in call.args[0] for call in self.message.answer.await_args_list), 1)

        await bot.ask_profile_name(self.callback("save_search_" + nonce), self.state)
        self.message.text = "ete 26"
        await bot.save_profile_final(self.message, self.state)
        saved, airline = await db_manager.get_profile("ETE_26", 20)
        self.assertEqual((saved, airline), (expected, "AH"))
        confirmation = self.message.answer.await_args_list[-1].args[0]
        example = confirmation.split("`")[3]
        self.assertIsNotNone(bot.MONITORING_REGEX.fullmatch(example))
        self.message.text = "ETE_26-2(60)-50-[08:00-20:00]"
        tasks = []
        sender = AsyncMock()
        monitoring_session = Session([Response({"data": [synthetic_flight(8, 40)]}), Response({"data": []})])
        create_task = bot.asyncio.create_task
        def capture(coro):
            task = create_task(coro)
            tasks.append(task)
            return task
        with patch.object(bot.asyncio, "create_task", side_effect=capture), \
                patch.object(bot.asyncio, "sleep", new_callable=AsyncMock), \
                patch.object(bot, "bot", sender), \
                patch.object(volz_api.aiohttp, "ClientSession", return_value=monitoring_session):
            await bot.handle_monitoring(self.message, self.state)
            self.assertEqual(len(tasks), 1)
            await tasks[0]
        self.assertEqual(sender.send_message.await_count, 6)
        self.assertIn("ALERTE PRIX", sender.send_message.await_args_list[0].args[1])
        self.assertEqual(monitoring_session.payloads[0]["destinations"], expected["destinations"])

    async def test_round_trip_payload_and_no_airline(self):
        await self.fill_search("RT")
        self.message.text = "non"
        flight = synthetic_flight(10, 100)
        returning = copy.deepcopy(flight["itineraries"][0])
        returning["segments"][0]["departure"] = {"iataCode": "PAR", "at": "2026-08-03T11:00:00"}
        returning["segments"][0]["arrival"] = {"iataCode": "ALG", "at": "2026-08-03T13:00:00"}
        flight["itineraries"].append(returning)
        session = Session([Response({"data": [flight]}), Response({"data": []})])
        with patch.object(volz_api.aiohttp, "ClientSession", return_value=session):
            await bot.process_compagnie(self.message, self.state)
        data = await self.state.get_data()
        self.assertEqual(data["final_payload"], self.expected_payload("RT"))
        self.assertEqual(data["airline"], "")
        self.assertEqual(await self.state.get_state(), bot.FormRecherche.resultats_affiches.state)
        self.assertIn("[RETOUR] PAR ➔ ALG", data["flight_results"][0][1])
        self.assertIn("03/08/2026", data["flight_results"][0][1])

    async def test_empty_offers_save(self):
        await self.fill_search("RT")
        self.message.text = "non"
        session = Session([Response({"data": []})])
        with patch.object(volz_api.aiohttp, "ClientSession", return_value=session):
            await bot.process_compagnie(self.message, self.state)
        self.assertTrue(any("Aucun vol trouvé" in call.args[0] for call in self.message.answer.await_args_list))
        self.assertTrue(any("save_search" in str(call.kwargs.get("reply_markup")) for call in self.message.answer.await_args_list))

    async def test_search_error_is_not_empty(self):
        await self.fill_search()
        self.message.text = "AH"
        session = Session([Response({}, status=500)])
        self.message.answer.reset_mock()
        with patch.object(volz_api.aiohttp, "ClientSession", return_value=session):
            await bot.process_compagnie(self.message, self.state)
        self.assertEqual(await self.state.get_state(), bot.FormRecherche.resultats_affiches.state)
        self.assertTrue(any("ÉCHEC TECHNIQUE" in call.args[0] for call in self.message.answer.await_args_list))
        self.assertTrue(any("save_search" in str(call.kwargs.get("reply_markup")) for call in self.message.answer.await_args_list))

    async def test_fresh_database_repeat_initialization(self):
        self.assertTrue(self.db.is_file())
        await db_manager.save_profile("TEST", 1, {"hello": "world"}, "AH")
        await db_manager.init_db()
        self.assertEqual(await db_manager.get_profile("TEST", 1), ({"hello": "world"}, "AH"))
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 6)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        db.close()
        self.assertFalse((self.root / "backend" / "backups").exists())
