"""Offline dispatcher tests for duration-based user task management."""
import asyncio
import copy
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiogram.types import Update

from backend.bots.user_bot import bot, task_management as ui
from backend.services import profiles, task_executor, tasks, users, volz_api
import test_access


class TaskTelegramTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUpBase = test_access.AccessTests.asyncSetUp
    asyncTearDown = test_access.AccessTests.asyncTearDown
    authorize = test_access.AccessTests.authorize

    async def asyncSetUp(self):
        await self.asyncSetUpBase()
        self.clock = [datetime(2026, 1, 3, 10, 0, tzinfo=timezone.utc)]
        for item in (patch.object(tasks, "utc_now", side_effect=lambda: self.clock[0]),
                     patch.object(ui, "configured_timezone", return_value="Africa/Algiers")):
            item.start()
            self.addCleanup(item.stop)
        self.executor = SimpleNamespace(closed=False, spawn=Mock())
        executor_patch = patch.object(bot, "monitor_executor", self.executor)
        executor_patch.start()
        self.addCleanup(executor_patch.stop)
        await self.authorize(901)
        await profiles.create(901, 901, "P", self.payload(), "AH")

    def payload(self):
        return {"trip_type": "OW", "adults": 1, "cabin": "ECONOMY",
                "destinations": [{"origin": "ALG", "destination": "CDG",
                                  "departure_date": "2026-07-25"}]}

    def context(self, user=901):
        return bot.dp.fsm.get_context(bot=self.fake, chat_id=user, user_id=user)

    async def send(self, user=901, text=None, callback=None, reply_to=None, reply_text=None):
        self.n += 1
        sender = {"id": user, "is_bot": False, "first_name": "Test"}
        chat = {"id": user, "type": "private"}
        message = {"message_id": self.n, "date": 1, "chat": chat, "from": sender}
        if callback is not None:
            update = {"update_id": self.n, "callback_query": {
                "id": str(self.n), "from": sender, "chat_instance": "test",
                "message": message, "data": callback}}
        else:
            message["text"] = text
            if reply_to is not None:
                message["reply_to_message"] = {
                    "message_id": reply_to, "date": 1, "chat": chat,
                    "from": {"id": 991, "is_bot": True, "first_name": "Bot"},
                    "text": reply_text or ui.PROMPT_PREFIX}
            update = {"update_id": self.n, "message": message}
        return await bot.dp.feed_update(self.fake, Update.model_validate(update))

    async def press(self, action, user=901, nonce=None):
        if nonce is None:
            nonce = (await self.context(user).get_data())["task_nonce"]
        await self.send(user, callback=f"tm:{nonce}:{action}")

    async def reply(self, text, user=901, prompt=None):
        data = await self.context(user).get_data()
        await self.send(user, text=text, reply_to=prompt or data.get("task_prompt"))

    def texts(self):
        return [call.text for call in self.fake.calls if isinstance(getattr(call, "text", None), str)]

    def actions(self):
        markup = self.fake.calls[-1].reply_markup
        return [button.callback_data.rsplit(":", 1)[-1]
                for row in markup.inline_keyboard for button in row]

    async def create(self, key, *, owner=901, profile="P", duration=600, interval=60, status="RUNNING"):
        task_id = await tasks.create_from_profile(owner, owner, profile, request_key=key,
            duration_seconds=duration, interval_seconds=interval, max_price=50000,
            time_range=("08:00", "20:00"), _launch=status != "CREATED")
        if status in ("PAUSED", "CANCELLED"):
            await tasks.transition(owner, owner, task_id, 0, status,
                                   reason="User cancelled" if status == "CANCELLED" else None)
        return task_id

    async def start_deadline(self, task_id, owner=901):
        executor = task_executor.TaskExecutor(AsyncMock(), now=lambda: self.clock[0])
        self.addAsyncCleanup(executor.shutdown)
        self.assertEqual(await executor._claim(task_id, owner, "test-lease"), "claimed")
        row = await tasks.get(owner, owner, task_id)
        attempt, _ = await executor._begin_attempt(task_id, owner, "test-lease", row["revision"])
        revision, deadline = await executor._start_request(task_id, owner, "test-lease", row["revision"], attempt)
        await tasks.transition(owner, owner, task_id, revision, "PAUSED")
        return deadline

    async def open_detail(self, task_id, *, user=901, group="active"):
        await self.send(user, "/taches")
        if group != "active":
            await self.press(group, user)
        refs = (await self.context(user).get_data())["task_refs"]
        self.assertIn(task_id, refs)
        await self.press(f"o{refs.index(task_id)}", user)

    async def begin_edit(self, field):
        await self.press("edit")
        await self.press(field)

    async def test_menu_lists_own_tasks_categories_empty_states_and_pagination(self):
        await self.send(text="/start")
        self.assertIn("menu_tasks", [b.callback_data for row in self.fake.calls[-1].reply_markup.inline_keyboard for b in row])
        await self.send(callback="menu_tasks")
        self.assertIn("Aucune tâche active", self.texts()[-1])
        active = [await self.create(f"a{i}") for i in range(6)]
        paused = await self.create("paused", status="PAUSED")
        historical = await self.create("old", status="CANCELLED")
        await self.authorize(902)
        await profiles.create(902, 902, "OTHER", self.payload(), "AH")
        foreign = await self.create("other", owner=902, profile="OTHER")
        await self.send(text="/taches")
        refs = (await self.context().get_data())["task_refs"]
        self.assertEqual(len(refs), 5)
        self.assertTrue(set(refs).issubset(active))
        self.assertNotIn(foreign, refs)
        self.assertIn("next", self.actions())
        await self.press("next")
        self.assertEqual(len((await self.context().get_data())["task_refs"]), 1)
        await self.press("prev")
        await self.press("paused")
        self.assertEqual((await self.context().get_data())["task_refs"], [paused])
        await self.press("history")
        self.assertEqual((await self.context().get_data())["task_refs"], [historical])
        await self.press("o0")
        self.assertIn("relaunch", self.actions())
        self.assertNotIn("resume", self.actions())
        await self.press("back")
        await self.press("home")
        self.assertIn("menu_tasks", [b.callback_data for row in self.fake.calls[-1].reply_markup.inline_keyboard for b in row])

    async def test_unstarted_detail_uses_duration_not_cycle_limit(self):
        task_id = await self.create("new", status="CREATED", duration=172800, interval=3600)
        await self.open_detail(task_id)
        text = self.texts()[-1]
        for item in (task_id, "Profil d'origine : P", "ALG → CDG", "2026-07-25", "Aller simple",
                     "Economy", "Créée", "02:00:00:00", "décompte non commencé",
                     "Début réel : Non défini", "Échéance : Non défini", "3600 secondes",
                     "50000 DZD", "08:00–20:00", "0 (information uniquement)"):
            self.assertIn(item, text)
        self.assertNotIn("/ 48", text)
        self.assertIn("resume", self.actions())

    async def test_started_detail_remaining_timezone_and_refresh(self):
        task_id = await self.create("started")
        deadline = await self.start_deadline(task_id)
        self.clock[0] += timedelta(seconds=125)
        await self.open_detail(task_id, group="paused")
        text = self.texts()[-1]
        for item in ("00:00:10:00", "00:00:07:55", "03/01/2026 11:00:00 CET",
                     "03/01/2026 11:10:00 CET",
                     "Prochaine exécution éligible : 03/01/2026 11:01:00 CET", "En pause"):
            self.assertIn(item, text)
        self.assertIn("resume", self.actions())
        self.clock[0] += timedelta(seconds=3)
        await self.press("refresh")
        self.assertIn("00:00:07:52", self.texts()[-1])
        self.assertEqual((await tasks.get(901, 901, task_id))["monitoring_deadline"], deadline)

    async def test_round_trip_and_qualifying_flight_detail(self):
        payload = copy.deepcopy(self.payload())
        payload["trip_type"] = "RT"
        payload["destinations"][0]["return_date"] = "2026-08-03"
        await profiles.create(901, 901, "RT", payload, "AH")
        task_id = await self.create("found", profile="RT")
        await tasks.record_attempt(901, 901, task_id, 0, attempt_id="found", executed_at=self.clock[0],
            outcome="FOUND", coverage={}, observations=[{"departure_date": "2026-07-25", "cabin": "ECONOMY",
                "outcome": "SUCCESS", "lowest_price": 1234, "currency": "DZD",
                "flight": {"message": "Vol AH100, 08:45"}}])
        await self.open_detail(task_id, group="history")
        for item in ("Aller-retour", "2026-08-03", "Vol correspondant trouvé",
                     "1234 DZD", "AH100", "1 (information uniquement)"):
            self.assertIn(item, self.texts()[-1])

    async def test_pause_resume_preserves_deadline_and_duplicate_resume_is_rejected(self):
        task_id = await self.create("pause")
        deadline = await self.start_deadline(task_id)
        await self.open_detail(task_id, group="paused")
        old = (await self.context().get_data())["task_nonce"]
        await asyncio.gather(self.press("resume", nonce=old), self.press("resume", nonce=old))
        row = await tasks.get(901, 901, task_id)
        self.assertEqual((row["status"], row["monitoring_deadline"]), ("RUNNING", deadline))
        self.assertEqual(self.executor.spawn.call_count, 1)
        await self.press("pause")
        row = await tasks.get(901, 901, task_id)
        self.assertEqual((row["status"], row["monitoring_deadline"]), ("PAUSED", deadline))

    async def test_expired_paused_task_cannot_resume(self):
        task_id = await self.create("expired", duration=120)
        deadline = await self.start_deadline(task_id)
        await self.open_detail(task_id, group="paused")
        self.clock[0] = datetime.fromisoformat(deadline)
        await self.press("resume")
        row = await tasks.get(901, 901, task_id)
        self.assertEqual((row["status"], row["reason"]), ("EXPIRED", "Monitoring duration elapsed"))
        self.assertEqual(self.executor.spawn.call_count, 0)

    async def test_extension_preview_confirm_and_duplicate_callback(self):
        task_id = await self.create("extend")
        deadline = await self.start_deadline(task_id)
        self.clock[0] += timedelta(seconds=30)
        await self.open_detail(task_id, group="paused")
        await self.press("extend")
        prompt = (await self.context().get_data())["task_prompt"]
        await self.reply("01:24:00:00", prompt=prompt)
        self.assertIn("Format invalide", self.texts()[-1])
        await self.reply("00:00:02:00", prompt=prompt)
        text = self.texts()[-1]
        for item in ("00:00:09:30", "00:00:02:00", "03/01/2026 11:10:00 CET", "03/01/2026 11:12:00 CET"):
            self.assertIn(item, text)
        self.assertEqual((await tasks.get(901, 901, task_id))["monitoring_deadline"], deadline)
        old = (await self.context().get_data())["task_nonce"]
        await asyncio.gather(self.press("yes", nonce=old), self.press("yes", nonce=old))
        row = await tasks.get(901, 901, task_id)
        self.assertEqual(row["duration_seconds"], 720)
        self.assertEqual(datetime.fromisoformat(row["monitoring_deadline"]),
                         datetime.fromisoformat(deadline) + timedelta(seconds=120))
        self.assertEqual([x["action"] for x in await tasks.history(901, 901, task_id)].count("EXTENDED"), 1)

    async def test_unstarted_extension_has_no_proposed_timestamp(self):
        task_id = await self.create("unstarted", status="CREATED")
        await self.open_detail(task_id)
        await self.press("extend")
        await self.reply("00:00:01:00")
        self.assertIn("Non fixée avant le premier cycle", self.texts()[-1])
        await self.press("yes")
        row = await tasks.get(901, 901, task_id)
        self.assertEqual((row["duration_seconds"], row["monitoring_deadline"]), (660, None))

    async def test_extension_permission_and_expiration_are_rechecked_at_confirmation(self):
        task_id = await self.create("limit", duration=120)
        deadline = await self.start_deadline(task_id)
        await self.open_detail(task_id, group="paused")
        await self.press("extend")
        await self.reply("00:00:01:00")
        user = await users.get_user(901)
        await users.update_field(901, 8, "max_attempts", 2, users.snapshot(user))
        await self.press("yes")
        row = await tasks.get(901, 901, task_id)
        self.assertEqual((row["duration_seconds"], row["monitoring_deadline"]), (120, deadline))
        self.assertIn("non autorisés", self.texts()[-1])
        await self.open_detail(task_id, group="paused")
        await self.press("extend")
        await self.reply("00:00:01:00")
        self.clock[0] = datetime.fromisoformat(deadline)
        await self.press("yes")
        self.assertEqual((await tasks.get(901, 901, task_id))["status"], "EXPIRED")

    async def test_edit_price_interval_and_time_preserves_deadline_and_profile(self):
        task_id = await self.create("modify")
        deadline = await self.start_deadline(task_id)
        before_profile = await profiles.get(901, 901, "P")
        await self.open_detail(task_id, group="paused")
        for field, value in (("price", "45000.5"), ("interval", "120"), ("time", "09:15-19:30")):
            await self.begin_edit(field)
            await self.reply(value)
        row = await tasks.get(901, 901, task_id)
        self.assertEqual((row["max_price"], row["interval_seconds"], row["time_start"], row["time_end"]),
                         (45000.5, 120, "09:15", "19:30"))
        self.assertEqual((row["duration_seconds"], row["monitoring_deadline"]), (600, deadline))
        self.assertEqual(await profiles.get(901, 901, "P"), before_profile)
        self.assertEqual(row["payload"], before_profile["payload"])

    async def test_edit_validation_and_current_permissions(self):
        task_id = await self.create("invalid", duration=120, status="PAUSED")
        await self.open_detail(task_id, group="paused")
        await self.begin_edit("price")
        prompt = (await self.context().get_data())["task_prompt"]
        await self.reply("-1", prompt=prompt)
        self.assertIn("Format invalide", self.texts()[-1])
        await self.reply("NaN", prompt=prompt)
        self.assertIn("Format invalide", self.texts()[-1])
        await self.reply("42000", prompt=prompt)
        await self.begin_edit("interval")
        await self.reply("59")
        self.assertIn("non autorisés", self.texts()[-1])
        self.assertEqual((await tasks.get(901, 901, task_id))["interval_seconds"], 60)
        await self.open_detail(task_id, group="paused")
        await self.begin_edit("time")
        await self.reply("25:00-20:00")
        self.assertIn("non autorisés", self.texts()[-1])
        self.assertEqual((await tasks.get(901, 901, task_id))["time_start"], "08:00")

    async def test_interval_edit_rechecks_theoretical_allowance(self):
        task_id = await self.create("interval-permission", duration=600, interval=300, status="PAUSED")
        user = await users.get_user(901)
        await users.update_field(901, 8, "max_attempts", 3, users.snapshot(user))
        await self.open_detail(task_id, group="paused")
        await self.begin_edit("interval")
        await self.reply("60")
        row = await tasks.get(901, 901, task_id)
        self.assertEqual((row["interval_seconds"], row["duration_seconds"]), (300, 600))
        self.assertIn("non autorisés", self.texts()[-1])

    async def test_concurrent_edit_or_completion_rejects_stale_input(self):
        task_id = await self.create("concurrent")
        await self.open_detail(task_id)
        await self.begin_edit("price")
        prompt = (await self.context().get_data())["task_prompt"]
        row = await tasks.get(901, 901, task_id)
        await tasks.update_controls(901, 901, task_id, row["revision"], max_price=100)
        await self.reply("10", prompt=prompt)
        self.assertIn("changé entre-temps", self.texts()[-1])
        self.assertEqual((await tasks.get(901, 901, task_id))["max_price"], 100)
        await self.open_detail(task_id)
        await self.begin_edit("price")
        prompt = (await self.context().get_data())["task_prompt"]
        row = await tasks.get(901, 901, task_id)
        await tasks.record_attempt(901, 901, task_id, row["revision"], attempt_id="winner",
            executed_at=self.clock[0], outcome="FOUND", coverage={}, observations=[{
                "departure_date": "2026-07-25", "cabin": "ECONOMY", "outcome": "SUCCESS",
                "lowest_price": 99, "currency": "DZD", "flight": {"message": "winner"}}])
        await self.reply("1", prompt=prompt)
        self.assertIn("changé entre-temps", self.texts()[-1])
        self.assertEqual((await tasks.get(901, 901, task_id))["status"], "FOUND")

    async def test_cancellation_requires_confirmation_and_old_confirmation_is_rejected(self):
        task_id = await self.create("cancel")
        await self.open_detail(task_id)
        await self.press("cancel")
        old = (await self.context().get_data())["task_nonce"]
        await self.press("back")
        self.assertEqual((await tasks.get(901, 901, task_id))["status"], "RUNNING")
        await self.press("yes", nonce=old)
        self.assertEqual((await tasks.get(901, 901, task_id))["status"], "RUNNING")
        await self.press("cancel")
        old = (await self.context().get_data())["task_nonce"]
        await asyncio.gather(self.press("yes", nonce=old), self.press("yes", nonce=old))
        self.assertEqual((await tasks.get(901, 901, task_id))["status"], "CANCELLED")
        self.assertEqual(len(await tasks.history(901, 901, task_id)), 2)

    async def test_confirmation_conflict_does_not_cancel_newer_revision(self):
        task_id = await self.create("stale-cancel")
        await self.open_detail(task_id)
        await self.press("cancel")
        await tasks.update_controls(901, 901, task_id, 0, max_price=100)
        await self.press("yes")
        self.assertIn("changé entre-temps", self.texts()[-1])
        self.assertEqual((await tasks.get(901, 901, task_id))["status"], "RUNNING")

    async def test_relaunch_confirmation_is_linked_fresh_and_not_duplicated(self):
        original = await self.create("old", status="CANCELLED")
        history = await tasks.history(901, 901, original)
        await self.open_detail(original, group="history")
        await self.press("relaunch")
        old = (await self.context().get_data())["task_nonce"]
        await self.press("back")
        await self.press("yes", nonce=old)
        self.assertEqual(len(await tasks.list_tasks(901, 901)), 1)
        await self.press("relaunch")
        nonce = (await self.context().get_data())["task_nonce"]
        await asyncio.gather(self.press("yes", nonce=nonce), self.press("yes", nonce=nonce))
        rows = await tasks.list_tasks(901, 901)
        self.assertEqual(len(rows), 2)
        linked = next(row for row in rows if row["parent_task_id"] == original)
        self.assertEqual((linked["status"], linked["duration_seconds"], linked["completed_attempts"],
                          linked["first_execution_started_at"], linked["monitoring_deadline"]),
                         ("RUNNING", 600, 0, None, None))
        self.assertEqual(await tasks.history(901, 901, original), history)
        self.assertEqual(self.executor.spawn.call_count, 1)

    async def test_relaunch_rechecks_current_permissions_and_dates(self):
        original = await self.create("old-limit", status="CANCELLED")
        await self.open_detail(original, group="history")
        await self.press("relaunch")
        user = await users.get_user(901)
        await users.update_field(901, 8, "max_attempts", 1, users.snapshot(user))
        await self.press("yes")
        self.assertIn("non autorisés", self.texts()[-1])
        self.assertEqual(len(await tasks.list_tasks(901, 901)), 1)
        user = await users.get_user(901)
        await users.update_field(901, 8, "max_attempts", 100, users.snapshot(user))
        await self.open_detail(original, group="history")
        await self.press("relaunch")
        with patch("backend.services.dates.today", return_value=datetime(2026, 8, 1).date()):
            await self.press("yes")
        self.assertIn("non autorisés", self.texts()[-1])
        self.assertEqual(len(await tasks.list_tasks(901, 901)), 1)

    async def test_relaunch_service_checks_revision_and_persistent_request_key(self):
        original = await self.create("idempotent", status="CANCELLED")
        row = await tasks.get(901, 901, original)
        with self.assertRaises(tasks.Conflict):
            await tasks.relaunch(901, 901, original, request_key="one",
                                 expected_revision=row["revision"] + 1, _launch=True)
        linked = await tasks.relaunch(901, 901, original, request_key="one",
                                      expected_revision=row["revision"], _launch=True)
        with self.assertRaises(tasks.Duplicate):
            await tasks.relaunch(901, 901, original, request_key="one",
                                 expected_revision=row["revision"], _launch=True)
        self.assertEqual((await tasks.get(901, 901, linked))["parent_task_id"], original)
        self.assertEqual(len(await tasks.list_tasks(901, 901)), 2)

    async def test_cross_user_tampered_stale_and_revoked_callbacks_are_rejected(self):
        task_id = await self.create("private")
        await self.authorize(902)
        await profiles.create(902, 902, "OTHER", self.payload(), "AH")
        own = await self.create("other", owner=902, profile="OTHER")
        await self.open_detail(task_id)
        token = (await self.context().get_data())["task_nonce"]
        await self.open_detail(own, user=902)
        await self.press("pause", user=902, nonce=token)
        await self.send(901, callback=f"tm:{token}:pause:tampered")
        self.assertEqual((await tasks.get(901, 901, task_id))["status"], "RUNNING")
        self.assertEqual((await tasks.get(902, 902, own))["status"], "RUNNING")
        with self.assertRaises(tasks.Missing):
            await tasks.get(902, 902, task_id)
        await users.change_status(901, 8, "SUSPENDED")
        await self.press("pause", nonce=token)
        await users.change_status(901, 8, "AUTHORIZED")
        self.assertEqual((await tasks.get(901, 901, task_id))["status"], "CANCELLED")

    async def test_unrendered_actions_with_valid_screen_nonce_are_rejected(self):
        task_id = await self.create("tampered-action")
        await self.open_detail(task_id)
        nonce = (await self.context().get_data())["task_nonce"]
        await self.press("price", nonce=nonce)
        self.assertEqual(await self.context().get_state(), ui.FormTasks.details.state)
        self.assertEqual(self.fake.calls[-1].text, "Bouton expiré.")
        await self.press("edit")
        edit_nonce = (await self.context().get_data())["task_nonce"]
        await self.press("pause", nonce=edit_nonce)
        self.assertEqual(self.fake.calls[-1].text, "Bouton expiré.")
        self.assertEqual((await tasks.get(901, 901, task_id))["status"], "RUNNING")
        await self.press("price", nonce=edit_nonce)
        self.assertEqual(await self.context().get_state(), ui.FormTasks.input.state)

    async def test_stale_prompt_and_wrong_reply_cannot_modify_a_task(self):
        task_id = await self.create("prompt")
        await self.open_detail(task_id)
        await self.begin_edit("price")
        prompt = (await self.context().get_data())["task_prompt"]
        await self.send(text="1", reply_to=prompt + 1)
        self.assertEqual((await tasks.get(901, 901, task_id))["max_price"], 50000)
        await self.press("back")
        await self.send(text="/recherche")
        self.assertEqual(await self.context().get_state(), bot.FormRecherche.origine.state)
        await self.reply("CDG", prompt=prompt)
        self.assertEqual(await self.context().get_state(), bot.FormRecherche.origine.state)
        self.assertEqual((await tasks.get(901, 901, task_id))["max_price"], 50000)

    async def test_cancel_fences_inflight_result_and_preserves_history(self):
        task_id = await self.create("inflight")
        entered = asyncio.Event()
        async def search(*args):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return [(volz_api.Price(1, "DZD"), "late offer")], "ok"
        executor = task_executor.TaskExecutor(AsyncMock(), now=lambda: self.clock[0], notification_delay=0)
        self.addAsyncCleanup(executor.shutdown)
        with patch.object(bot, "monitor_executor", executor), patch.object(volz_api, "search_flights", side_effect=search):
            await executor.start()
            await asyncio.wait_for(entered.wait(), 5)
            await self.open_detail(task_id)
            await self.press("cancel")
            await self.press("yes")
            worker = executor.controllers.get(task_id)
            if worker:
                await asyncio.gather(worker, return_exceptions=True)
            row = await tasks.get(901, 901, task_id)
            self.assertEqual((row["status"], row["completed_attempts"]), ("CANCELLED", 0))
            self.assertEqual([a["outcome"] for a in await tasks.attempts(901, 901, task_id)], ["INTERRUPTED"])

    async def test_pause_fences_inflight_and_resume_has_one_controller(self):
        task_id = await self.create("pause-inflight")
        entered, waiting = asyncio.Event(), asyncio.Event()
        async def search(*args):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return [(volz_api.Price(1, "DZD"), "late offer")], "ok"
        async def wait(_):
            waiting.set()
            await asyncio.Event().wait()
        executor = task_executor.TaskExecutor(AsyncMock(), now=lambda: self.clock[0], wait=wait, notification_delay=0)
        self.addAsyncCleanup(executor.shutdown)
        with patch.object(bot, "monitor_executor", executor), patch.object(volz_api, "search_flights", side_effect=search) as api:
            await executor.start()
            await asyncio.wait_for(entered.wait(), 5)
            before = await tasks.get(901, 901, task_id)
            worker = executor.controllers[task_id]
            await self.open_detail(task_id)
            await self.press("pause")
            await asyncio.gather(worker, return_exceptions=True)
            paused = await tasks.get(901, 901, task_id)
            self.assertEqual((paused["status"], paused["monitoring_deadline"], paused["completed_attempts"]),
                             ("PAUSED", before["monitoring_deadline"], 0))
            nonce = (await self.context().get_data())["task_nonce"]
            await asyncio.gather(self.press("resume", nonce=nonce), self.press("resume", nonce=nonce))
            await asyncio.wait_for(waiting.wait(), 5)
            controller = executor.controllers[task_id]
            self.assertIs(executor.spawn(task_id, 901), controller)
            self.assertEqual(api.await_count, 1)
            self.assertEqual((await tasks.get(901, 901, task_id))["monitoring_deadline"], before["monitoring_deadline"])

    async def test_concurrent_extension_and_expiration_are_serialized(self):
        task_id = await self.create("extend-race", duration=120)
        deadline = await self.start_deadline(task_id)
        await self.open_detail(task_id, group="paused")
        await self.press("extend")
        await self.reply("00:00:01:00")
        entered, release = asyncio.Event(), asyncio.Event()
        original = tasks._permissions
        async def delayed(db, owner):
            result = await original(db, owner)
            entered.set()
            await release.wait()
            return result
        with patch.object(tasks, "_permissions", side_effect=delayed):
            confirmation = asyncio.create_task(self.press("yes"))
            await asyncio.wait_for(entered.wait(), 5)
            self.clock[0] = datetime.fromisoformat(deadline)
            expiration = asyncio.create_task(tasks.expire_due(self.clock[0], task_id=task_id))
            release.set()
            await asyncio.gather(confirmation, expiration)
        row = await tasks.get(901, 901, task_id)
        self.assertEqual((row["status"], row["duration_seconds"]), ("EXPIRED", 120))
        self.assertNotIn("EXTENDED", [item["action"] for item in await tasks.history(901, 901, task_id)])

    async def test_running_edit_fences_inflight_result_and_keeps_captured_deadline(self):
        task_id = await self.create("running-edit")
        entered = asyncio.Event()
        async def search(*args):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return [(volz_api.Price(1, "DZD"), "late offer")], "ok"
        executor = task_executor.TaskExecutor(AsyncMock(), now=lambda: self.clock[0], notification_delay=0)
        self.addAsyncCleanup(executor.shutdown)
        with patch.object(bot, "monitor_executor", executor), patch.object(volz_api, "search_flights", side_effect=search):
            await executor.start()
            await asyncio.wait_for(entered.wait(), 5)
            before = await tasks.get(901, 901, task_id)
            worker = executor.controllers[task_id]
            await self.open_detail(task_id)
            await self.begin_edit("price")
            await self.reply("40000")
            await asyncio.gather(worker, return_exceptions=True)
            row = await tasks.get(901, 901, task_id)
            self.assertEqual((row["status"], row["max_price"], row["completed_attempts"]),
                             ("RUNNING", 40000, 0))
            self.assertEqual(row["monitoring_deadline"], before["monitoring_deadline"])
            self.assertEqual([a["outcome"] for a in await tasks.attempts(901, 901, task_id)], ["INTERRUPTED"])

    async def test_running_extension_fences_inflight_and_moves_deadline(self):
        task_id = await self.create("running-extend")
        entered = asyncio.Event()
        async def search(*args):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return [(volz_api.Price(1, "DZD"), "late offer")], "ok"
        executor = task_executor.TaskExecutor(AsyncMock(), now=lambda: self.clock[0], notification_delay=0)
        self.addAsyncCleanup(executor.shutdown)
        with patch.object(bot, "monitor_executor", executor), patch.object(volz_api, "search_flights", side_effect=search):
            await executor.start()
            await asyncio.wait_for(entered.wait(), 5)
            before = await tasks.get(901, 901, task_id)
            worker = executor.controllers[task_id]
            await self.open_detail(task_id)
            await self.press("extend")
            await self.reply("00:00:01:00")
            await self.press("yes")
            await asyncio.gather(worker, return_exceptions=True)
            row = await tasks.get(901, 901, task_id)
            self.assertEqual((row["status"], row["duration_seconds"], row["completed_attempts"]),
                             ("RUNNING", 660, 0))
            self.assertEqual(datetime.fromisoformat(row["monitoring_deadline"]),
                             datetime.fromisoformat(before["monitoring_deadline"]) + timedelta(seconds=60))
            self.assertEqual([a["outcome"] for a in await tasks.attempts(901, 901, task_id)], ["INTERRUPTED"])
