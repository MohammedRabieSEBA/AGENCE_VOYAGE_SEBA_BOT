"""Offline dispatcher integration for user profile management."""
import asyncio
import copy
import json
import unittest
from datetime import date
from unittest.mock import AsyncMock, patch

from backend.bots.user_bot import access, bot
from backend.database import db_manager
from backend.services import profiles, tasks, users, volz_api
import test_access


class ProfileTelegramTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_access.AccessTests.asyncSetUp
    asyncTearDown = test_access.AccessTests.asyncTearDown
    authorize = test_access.AccessTests.authorize
    start_monitor_executor = test_access.AccessTests.start_monitor_executor

    async def send(self, user_id, text=None, callback=None, group=False, reply_to=None):
        if callback is None and text and not text.startswith("/") and reply_to is None:
            session = bot.profile_sessions.current(user_id, user_id)
            if session:
                reply_to = session.prompt_id
        return await test_access.AccessTests.send(self, user_id, text, callback, group, reply_to)

    def context(self, user=901):
        return bot.dp.fsm.get_context(bot=self.fake, chat_id=user, user_id=user)

    def payload(self):
        return {"trip_type": "OW", "adults": 1, "children": 2, "held_infants": 0,
                "seated_infants": 1, "max_connections": 1, "refundable": 1,
                "luggage_included": 1, "cabin_selection": {"mode": "SELECTED",
                    "classes": ["ECONOMY", "FIRST"]},
                "destinations": [{"origin": "ALG", "destination": "CDG",
                                  "departure_date": "2026-07-25"}],
                "sort": "price", "desc": False, "itinerary_stops": {},
                "departure_flexibility": {"days": 2}}

    async def setup_user(self, user=901):
        await self.authorize(user)
        row = await users.get_user(user)
        await users.update_field(user, 8, "max_days", 2, users.snapshot(row))

    async def press(self, action, user=901):
        nonce = (await self.context(user).get_data())["profile_nonce"]
        await self.send(user, callback=f"pf:{nonce}:{action}")

    async def open_detail(self, user=901, index=0):
        await self.send(user, "/profils")
        await self.press(f"o{index}", user)

    async def wizard(self, user=901, *, airline="AH", flex=2, toggle=True, submit=True):
        await self.send(user, "ALG")
        await self.send(user, "CDG")
        data = await self.context(user).get_data()
        await self.send(user, callback=bot.search_choice("type_OW", data.get("choice_nonce")))
        await self.send(user, "2026-07-25")
        data = await self.context(user).get_data()
        if await self.context(user).get_state() == bot.FormRecherche.date_flex.state:
            await self.send(user, callback=f"df:{data['flex_nonce']}:v{flex}")
            data = await self.context(user).get_data()
            await self.send(user, callback=f"df:{data['flex_nonce']}:confirm")
        await self.send(user, "1")
        data = await self.context(user).get_data()
        await self.send(user, callback=bot.search_choice("bag_1", data.get("choice_nonce")))
        data = await self.context(user).get_data()
        await self.send(user, callback=bot.search_choice("esc_1", data.get("choice_nonce")))
        data = await self.context(user).get_data()
        if toggle:
            await self.send(user, callback=f"cs:{data['cabin_nonce']}:t3")
            data = await self.context(user).get_data()
        await self.send(user, callback=f"cs:{data['cabin_nonce']}:confirm")
        if submit:
            await self.send(user, airline)

    def texts(self):
        return [call.text for call in self.fake.calls if isinstance(getattr(call, "text", None), str)]

    async def test_creation_without_search_duplicate_and_complete_detail(self):
        await self.setup_user()
        await self.send(901, "/profils")
        self.assertIn("aucun profil", self.texts()[-1])
        await self.press("new")
        with patch.object(volz_api, "search_flights", new_callable=AsyncMock) as search:
            await self.wizard()
            search.assert_not_awaited()
        self.assertEqual(await self.context().get_state(), bot.FormRecherche.nom_profil.state)
        await self.send(901, "ETE")
        saved = await profiles.get(901, 901, "ETE")
        self.assertEqual(saved["payload"]["departure_flexibility"], {"days": 2})
        self.assertEqual(saved["payload"]["cabin_selection"]["classes"], ["ECONOMY", "FIRST"])
        await self.send(901, "/profils")
        await self.press("new")
        with patch.object(volz_api, "search_flights", new_callable=AsyncMock) as search:
            await self.wizard(airline="XX")
            await self.send(901, "ETE")
            search.assert_not_awaited()
        self.assertTrue(any("existe déjà" in text for text in self.texts()))
        self.assertEqual(await profiles.get(901, 901, "ETE"), saved)
        await self.send(901, "/annuler")
        await self.open_detail()
        summary = self.texts()[-1]
        for token in ("ETE", "ALG", "CDG", "Flexibilité", "Economy", "First",
                      "adultes", "enfants", "Bagage", "Escales", "Compagnie", "AH"):
            self.assertIn(token, summary)

    async def test_creation_from_search_results_uses_service(self):
        await self.setup_user()
        await self.send(901, "/recherche")
        with patch.object(volz_api, "search_flights", new_callable=AsyncMock, return_value=(None, "")):
            await self.wizard()
        data = await self.context().get_data()
        await self.send(901, callback="save_search_" + data["search_nonce"])
        with patch.object(profiles, "create", wraps=profiles.create) as create:
            await self.send(901, "RESULTAT")
        self.assertEqual(create.await_count, 1)
        self.assertEqual((await profiles.get(901, 901, "RESULTAT"))["airline"], "AH")

    async def test_edit_preserves_unedited_preferences_and_revision_conflict(self):
        await self.setup_user()
        original = self.payload()
        await profiles.create(901, 901, "P", original, "AH")
        await self.open_detail()
        await self.press("edit")
        self.assertTrue(any("paramètres enregistrés seront conservés" in text for text in self.texts()))
        with patch.object(volz_api, "search_flights", new_callable=AsyncMock) as search:
            await self.wizard(airline="XX")
            search.assert_not_awaited()
        updated = await profiles.get(901, 901, "P")
        for key in ("children", "held_infants", "seated_infants", "refundable", "sort", "desc", "itinerary_stops"):
            self.assertEqual(updated["payload"][key], original[key])
        self.assertEqual(updated["airline"], "XX")
        self.assertEqual(updated["revision"], 1)
        await self.open_detail()
        await self.press("edit")
        later = copy.deepcopy(updated["payload"])
        later["adults"] = 3
        await profiles.modify(901, 901, "P", 1, later, "AH")
        await self.wizard()
        self.assertTrue(any("changé entre-temps" in text for text in self.texts()))
        self.assertEqual((await profiles.get(901, 901, "P"))["payload"], later)

    async def test_edit_keeps_legacy_cabin_and_fixed_date_metadata(self):
        await self.setup_user()
        payload = self.payload()
        payload.pop("departure_flexibility")
        payload.pop("cabin_selection")
        payload["cabin"] = "ECONOMY"
        await profiles.create(901, 901, "LEGACY", payload, "AH")
        await self.open_detail()
        await self.press("edit")
        await self.wizard(flex=1, toggle=False)
        saved = await profiles.get(901, 901, "LEGACY")
        self.assertEqual(saved["payload"], payload)
        self.assertEqual(saved["revision"], 0)

    async def test_edit_rechecks_expiry_before_saving(self):
        await self.setup_user()
        await profiles.create(901, 901, "P", self.payload(), "AH")
        await self.open_detail()
        await self.press("edit")
        await self.wizard(submit=False)
        with patch("backend.services.dates.today", return_value=date(2026, 7, 28)):
            await self.send(901, "AH")
        self.assertTrue(any("expiré" in text for text in self.texts()))
        async with db_manager.connection() as db:
            row = await (await db.execute("SELECT lifecycle FROM profiles WHERE user_id=901 AND profile_code='P'")).fetchone()
        self.assertEqual(row[0], "ARCHIVED")

    async def test_profile_wizard_rejects_stale_static_choice_buttons(self):
        await self.setup_user()
        await self.send(901, "/profils")
        await self.press("new")
        await self.send(901, "ALG")
        await self.send(901, "CDG")
        self.assertEqual(await self.context().get_state(), bot.FormRecherche.type_voyage.state)
        await self.send(901, callback="type_OW")
        self.assertEqual(await self.context().get_state(), bot.FormRecherche.type_voyage.state)
        nonce = (await self.context().get_data())["choice_nonce"]
        await self.send(901, callback=f"type_OW:{nonce}")
        self.assertEqual(await self.context().get_state(), bot.FormRecherche.date_aller.state)

    async def test_delete_confirmation_cancel_stale_and_history(self):
        await self.setup_user()
        await profiles.create(901, 901, "P", self.payload(), "AH")
        await self.open_detail()
        await self.press("delete")
        self.assertIn("Supprimer", self.texts()[-1])
        old = (await self.context().get_data())["profile_nonce"]
        self.assertEqual((await profiles.get(901, 901, "P"))["revision"], 0)
        await self.press("no")
        await self.send(901, callback=f"pf:{old}:yes")
        self.assertEqual((await profiles.get(901, 901, "P"))["revision"], 0)
        await self.press("o0")
        await self.press("delete")
        nonce = (await self.context().get_data())["profile_nonce"]
        await self.press("yes")
        await self.send(901, callback=f"pf:{nonce}:yes")
        with self.assertRaises(profiles.Missing):
            await profiles.get(901, 901, "P")
        with patch.object(volz_api, "search_flights", new_callable=AsyncMock) as search:
            await self.send(901, callback=f"pf:{nonce}:search")
            await self.send(901, "P-1(60)-50-[08:00-20:00]")
            search.assert_not_awaited()
        async with db_manager.connection() as db:
            row = await (await db.execute("SELECT lifecycle,payload FROM profiles WHERE user_id=901 AND profile_code='P'")).fetchone()
            history = (await (await db.execute("SELECT count(*) FROM profile_history WHERE user_id=901")).fetchone())[0]
        self.assertEqual(row[0], "DELETED")
        self.assertEqual(json.loads(row[1]), self.payload())
        self.assertEqual(history, 1)

    async def test_cancel_during_delete_precheck_keeps_profile(self):
        await self.setup_user()
        await profiles.create(901, 901, "P", self.payload(), "")
        await self.open_detail()
        await self.press("delete")
        nonce = (await self.context().get_data())["profile_nonce"]
        entered, release = asyncio.Event(), asyncio.Event()
        original = profiles.get
        async def delayed(*args):
            profile = await original(*args)
            entered.set()
            await release.wait()
            return profile
        with patch.object(profiles, "get", side_effect=delayed):
            pending = asyncio.create_task(self.send(901, callback=f"pf:{nonce}:yes"))
            await entered.wait()
            await self.send(901, "/annuler")
            release.set()
            await pending
        self.assertEqual((await profiles.get(901, 901, "P"))["revision"], 0)
        self.assertIsNone(await self.context().get_state())

    async def test_search_from_profile_runs_each_date_and_cabin(self):
        await self.setup_user()
        await profiles.create(901, 901, "P", self.payload(), "AH")
        await self.open_detail()
        with patch.object(volz_api, "search_flights", new_callable=AsyncMock, return_value=(None, "")) as search:
            await self.press("search")
        self.assertEqual(search.await_count, 4)
        seen = [(call.args[0]["destinations"][0]["departure_date"], call.args[0]["cabin"], call.args[1])
                for call in search.await_args_list]
        self.assertEqual(seen, [("2026-07-25", "ECONOMY", "AH"), ("2026-07-25", "FIRST", "AH"),
                                ("2026-07-26", "ECONOMY", "AH"), ("2026-07-26", "FIRST", "AH")])
        self.assertTrue(any("RECHERCHE TERMINÉE" in text for text in self.texts()))

    async def test_monitor_button_and_snapshot_isolation(self):
        await self.start_monitor_executor()
        await self.setup_user()
        original = self.payload()
        await profiles.create(901, 901, "P", original, "AH")
        await self.open_detail()
        await self.press("monitor")
        self.assertEqual(await self.context().get_state(), bot.FormProfil.surveillance.state)
        started, release = asyncio.Event(), asyncio.Event()
        async def monitor(*args):
            started.set()
            await release.wait()
            return None, "empty"
        with patch.object(volz_api, "search_flights", side_effect=monitor):
            await self.send(901, "2(60)-50-[08:00-20:00]")
            await started.wait()
            changed = copy.deepcopy(original)
            changed["adults"] = 3
            await profiles.modify(901, 901, "P", 0, changed, "XX")
            captured = (await tasks.list_tasks(901, 901))[0]
            self.assertEqual(captured["payload"], original)
            self.assertEqual(captured["airline_filter"], "AH")
            self.assertEqual(captured["resolved_cabins"], ["ECONOMY", "FIRST"])
            # Stop after the snapshot assertion rather than waiting for the
            # second, interval-delayed cycle.
            await tasks.transition(901, 901, captured["task_id"], captured["revision"], "CANCELLED", reason="test")
            release.set()
            await asyncio.gather(*tuple(access.active.get(901, ())), return_exceptions=True)

    async def test_running_monitor_uses_original_payload_after_edit(self):
        await self.start_monitor_executor()
        await self.setup_user()
        original = self.payload()
        await profiles.create(901, 901, "P", original, "AH")
        await self.open_detail()
        await self.press("monitor")
        entered, release, completed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        seen = []
        async def service(payload, airline, time_range):
            seen.append((copy.deepcopy(payload), airline))
            if len(seen) == 1:
                entered.set()
                await release.wait()
            if len(seen) == 4:
                completed.set()
            return None, ""
        with patch.object(volz_api, "search_flights", side_effect=service):
            await self.send(901, "1(60)-50-[08:00-20:00]")
            await entered.wait()
            changed = copy.deepcopy(original)
            changed["destinations"][0]["departure_date"] = "2026-08-01"
            changed["cabin_selection"] = {"mode": "SELECTED", "classes": ["ECONOMY"]}
            await profiles.modify(901, 901, "P", 0, changed, "XX")
            release.set()
            await asyncio.wait_for(completed.wait(), 5)
            for _ in range(100):
                captured = (await tasks.list_tasks(901, 901))[0]
                if captured["completed_attempts"] == 1:
                    break
                await asyncio.sleep(.01)
            self.assertEqual(captured["completed_attempts"], 1)
            await tasks.transition(901, 901, captured["task_id"], captured["revision"], "CANCELLED", reason="test")
            await asyncio.gather(*tuple(access.active.get(901, ())), return_exceptions=True)
        self.assertEqual(len(seen), 4)
        self.assertEqual([item[0]["destinations"][0]["departure_date"] for item in seen],
                         ["2026-07-25", "2026-07-25", "2026-07-26", "2026-07-26"])
        self.assertEqual([item[0]["cabin"] for item in seen], ["ECONOMY", "FIRST", "ECONOMY", "FIRST"])
        self.assertEqual([item[1] for item in seen], ["AH"] * 4)

    async def test_stale_tampered_cross_user_and_archived_callbacks(self):
        await self.setup_user()
        await self.setup_user(902)
        await profiles.create(901, 901, "P", self.payload(), "AH")
        await self.open_detail()
        token = (await self.context().get_data())["profile_nonce"]
        await self.send(902, callback=f"pf:{token}:delete")
        await self.send(901, callback=f"pf:{token}:yes")
        await self.send(901, callback="pf:bad:search")
        self.assertEqual((await profiles.get(901, 901, "P"))["revision"], 0)
        for method in self.fake.calls:
            markup = getattr(method, "reply_markup", None)
            for row in getattr(markup, "inline_keyboard", ()):
                for button in row:
                    if button.callback_data:
                        self.assertLessEqual(len(button.callback_data.encode()), 64)
        with patch("backend.services.dates.today", return_value=date(2026, 7, 28)), \
                patch.object(volz_api, "search_flights", new_callable=AsyncMock) as search:
            await self.send(901, callback=f"pf:{token}:search")
            search.assert_not_awaited()
        self.assertTrue(any("expiré" in text for text in self.texts()))

    async def test_profile_list_pagination_and_old_page_buttons(self):
        await self.setup_user()
        for index in range(6):
            await profiles.create(901, 901, f"P{index}", self.payload())
        await self.send(901, "/profils")
        previous = (await self.context().get_data())["profile_nonce"]
        await self.press("next")
        self.assertIn("P5", self.texts()[-1])
        await self.send(901, callback=f"pf:{previous}:o0")
        self.assertEqual(await self.context().get_state(), bot.FormProfil.liste.state)
        await self.press("o5")
        self.assertIn("P5", self.texts()[-1])
        await self.press("back")
        self.assertEqual(await self.context().get_state(), bot.FormProfil.liste.state)

    async def test_obsolete_profile_search_cannot_override_new_session(self):
        await self.setup_user()
        await profiles.create(901, 901, "P", self.payload(), "")
        await self.open_detail()
        nonce = (await self.context().get_data())["profile_nonce"]
        entered, release = asyncio.Event(), asyncio.Event()
        original = bot.prepare_profile
        async def delayed(*args):
            snapshot = await original(*args)
            entered.set()
            await release.wait()
            return snapshot
        with patch.object(bot, "prepare_profile", side_effect=delayed), \
                patch.object(volz_api, "search_flights", new_callable=AsyncMock) as search:
            pending = asyncio.create_task(self.send(901, callback=f"pf:{nonce}:search"))
            await entered.wait()
            await self.send(901, "/recherche")
            release.set()
            await pending
            search.assert_not_awaited()
        self.assertEqual(await self.context().get_state(), bot.FormRecherche.origine.state)

    async def test_repeated_search_button_does_not_start_second_search(self):
        await self.setup_user()
        await profiles.create(901, 901, "P", self.payload(), "")
        await self.open_detail()
        nonce = (await self.context().get_data())["profile_nonce"]
        entered, release = asyncio.Event(), asyncio.Event()
        async def service(*args):
            entered.set()
            await release.wait()
            return None, ""
        with patch.object(volz_api, "search_flights", side_effect=service) as search:
            pending = asyncio.create_task(self.send(901, callback=f"pf:{nonce}:search"))
            await entered.wait()
            await self.send(901, callback=f"pf:{nonce}:search")
            self.assertEqual(search.await_count, 1)
            release.set()
            await pending
        self.assertEqual(search.await_count, 4)

    async def test_revision_and_revocation_reject_launch_or_delete(self):
        await self.setup_user()
        payload = self.payload()
        await profiles.create(901, 901, "P", payload, "")
        await self.open_detail()
        await self.press("delete")
        changed = copy.deepcopy(payload)
        changed["adults"] = 2
        await profiles.modify(901, 901, "P", 0, changed)
        await self.press("yes")
        self.assertTrue(any("a changé" in text for text in self.texts()))
        self.assertEqual((await profiles.get(901, 901, "P"))["revision"], 1)
        await self.open_detail()
        newer = copy.deepcopy(changed)
        newer["adults"] = 3
        await profiles.modify(901, 901, "P", 1, newer)
        with patch.object(volz_api, "search_flights", new_callable=AsyncMock) as search:
            await self.press("search")
            search.assert_not_awaited()
        self.assertTrue(any("a changé" in text for text in self.texts()))
        await self.open_detail()
        token = (await self.context().get_data())["profile_nonce"]
        await users.change_status(901, 8, "SUSPENDED")
        with patch.object(volz_api, "search_flights", new_callable=AsyncMock) as search:
            await self.send(901, callback=f"pf:{token}:search")
            search.assert_not_awaited()

    async def test_reduced_permission_blocks_profile_search_and_monitor(self):
        await self.setup_user()
        await profiles.create(901, 901, "P", self.payload(), "")
        await self.open_detail()
        row = await users.get_user(901)
        await users.update_field(901, 8, "max_days", 1, users.snapshot(row))
        with patch.object(volz_api, "search_flights", new_callable=AsyncMock) as search:
            await self.press("search")
            search.assert_not_awaited()
        self.assertTrue(any("non autorisés" in text for text in self.texts()))
        await self.open_detail()
        with patch.object(volz_api, "search_flights", new_callable=AsyncMock) as search:
            await self.press("monitor")
            search.assert_not_awaited()
        self.assertNotEqual(await self.context().get_state(), bot.FormProfil.surveillance.state)

    async def test_empty_back_cancel_and_invalid_profile(self):
        await self.setup_user()
        await self.send(901, "/profils")
        await self.press("home")
        self.assertTrue(any("Choisissez une action" in text for text in self.texts()))
        await self.send(901, "/profils")
        await self.press("cancel")
        self.assertIsNone(await self.context().get_state())
        async with db_manager.connection() as db:
            await db.execute("INSERT INTO profiles(profile_code,user_id,payload,airline_filter) VALUES(?,?,?,?)",
                             ("BAD", 901, "{broken", ""))
            await db.commit()
        await self.open_detail()
        self.assertIn("invalide", self.texts()[-1])
        await self.press("delete")
        await self.press("yes")
        self.assertEqual(await profiles.list_active(901, 901), [])
