"""Guarded offline administrator task-management and integration checks."""
import asyncio
import json
import unittest
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiogram.types import Update

from backend.bots.admin_bot import bot as admin, profile_name_sessions as names, task_management as ui
from backend.bots.user_bot import bot as user_bot, task_management as user_view
from backend.database import db_manager
from backend.services import profiles, task_executor, tasks, users, volz_api
import test_admin


class AdminTaskTests(unittest.IsolatedAsyncioTestCase):
    context = test_admin.AdminTests.context

    async def asyncSetUp(self):
        # The production dispatcher lives on one event loop; unittest creates a
        # fresh loop per case. Drop only idle locks left by earlier cases.
        await admin.dp.fsm.events_isolation.close()
        await test_admin.AdminTests.asyncSetUp(self)
        self.clock = [datetime(2026, 1, 3, 10, tzinfo=timezone.utc)]
        for item in (patch.object(profiles, "admin_ids", return_value=(8, 9)),
                     patch.object(names, "admin_ids", return_value=(8, 9)),
                     patch.object(tasks, "utc_now", side_effect=lambda: self.clock[0]),
                     patch.object(user_view, "configured_timezone", return_value="Africa/Algiers"),
                     patch("backend.services.dates.today", return_value=date(2026, 1, 1))):
            item.start()
            self.addCleanup(item.stop)
        self.executor = SimpleNamespace(closed=False, spawn=Mock())
        executor_patch = patch.object(user_bot, "monitor_executor", self.executor)
        executor_patch.start()
        self.addCleanup(executor_patch.stop)
        for owner in (100, 101):
            await users.create_request(owner, None, f"Client {owner}", None, ())
            await users.approve(owner, 8, f"Client {owner}", "123", None, {})
            await profiles.create(owner, owner, "P", self.payload(), "AH")

    async def asyncTearDown(self):
        await test_admin.AdminTests.asyncTearDown(self)
        await admin.dp.fsm.events_isolation.close()

    @staticmethod
    def payload():
        return {"trip_type": "OW", "adults": 1, "cabin": "ECONOMY",
                "destinations": [{"origin": "ALG", "destination": "CDG",
                                  "departure_date": "2026-07-25"}]}

    async def send(self, actor=8, text=None, callback=None, reply_to=None, reply_text=None, group=False):
        self.n += 1
        sender = {"id": actor, "is_bot": False, "first_name": "A"}
        chat = {"id": -1 if group else actor, "type": "group" if group else "private"}
        message = {"message_id": self.n, "date": 1, "chat": chat, "from": sender}
        if callback is not None:
            data = {"update_id": self.n, "callback_query": {
                "id": str(self.n), "from": sender, "chat_instance": "test",
                "message": message, "data": callback}}
        else:
            message["text"] = text
            if reply_to is not None:
                message["reply_to_message"] = {"message_id": reply_to, "date": 1, "chat": chat,
                    "from": {"id": self.fake.id, "is_bot": True, "first_name": "Bot"},
                    "text": reply_text or ui.PROMPT_PREFIX}
            data = {"update_id": self.n, "message": message}
        return await admin.dp.feed_update(self.fake, Update.model_validate(data))

    async def press(self, action, actor=8, nonce=None):
        nonce = nonce or (await self.context(actor).get_data())["at_nonce"]
        await self.send(actor, callback=f"at:{nonce}:{action}")

    async def reply(self, text, actor=8, prompt=None):
        prompt = prompt or (await self.context(actor).get_data())["at_prompt"]
        await self.send(actor, text=text, reply_to=prompt)

    def texts(self):
        return [call.text for call in self.fake.calls if isinstance(getattr(call, "text", None), str)]

    def buttons(self):
        markup = self.fake.calls[-1].reply_markup
        return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]

    async def open_owner(self, owner=100, actor=8):
        await self.send(actor, callback=f"user:{owner}")
        data = await self.context(actor).get_data()
        await self.send(actor, callback=f"atopen:{data['at_open_nonce']}")

    async def open_detail(self, task_id, owner=100, actor=8):
        await self.open_owner(owner, actor)
        refs = (await self.context(actor).get_data())["at_refs"]
        index = next(i for i, ref in enumerate(refs) if ref["task"] == task_id)
        await self.press(f"o{index}", actor)

    async def create(self, key, *, owner=100, status="RUNNING", duration=600, interval=60):
        task_id = await tasks.create_from_profile(owner, owner, "P", request_key=key,
            duration_seconds=duration, interval_seconds=interval, max_price=50000,
            time_range=("08:00", "20:00"), _launch=status != "CREATED")
        if status in ("PAUSED", "CANCELLED"):
            await tasks.transition(owner, owner, task_id, 0, status,
                                   reason="User cancelled" if status == "CANCELLED" else None)
        return task_id

    async def start_paused(self, task_id, owner=100):
        executor = task_executor.TaskExecutor(AsyncMock(), now=lambda: self.clock[0])
        self.addAsyncCleanup(executor.shutdown)
        self.assertEqual(await executor._claim(task_id, owner, "lease"), "claimed")
        row = await tasks.get(owner, owner, task_id)
        attempt, _ = await executor._begin_attempt(task_id, owner, "lease", row["revision"])
        revision, deadline = await executor._start_request(task_id, owner, "lease", row["revision"], attempt)
        await tasks.transition(owner, owner, task_id, revision, "PAUSED")
        return deadline

    async def begin_creation(self, owner=100):
        await self.open_owner(owner)
        await self.press("new")
        await self.press("p0")

    async def begin_edit(self, field):
        await self.press("edit")
        await self.press(field)

    async def audit(self, action=None):
        async with db_manager.connection() as db:
            sql = "SELECT actor_id,target_id,action,fields,created_at FROM admin_audit WHERE action LIKE 'TASK_%'"
            rows = await (await db.execute(sql + " ORDER BY id")).fetchall()
        values = [(r[0], r[1], r[2], json.loads(r[3]), r[4]) for r in rows]
        return [r for r in values if action is None or r[2] == action]

    async def test_dashboard_counts_filters_pagination_search_and_empty_states(self):
        await self.send(text="/start")
        self.assertIn("admin_tasks", [data for _, data in self.buttons()])
        await self.send(callback="admin_tasks")
        self.assertIn("Aucune tâche", self.texts()[-1])
        active = [await self.create(f"a{i}") for i in range(6)]
        paused = await self.create("paused", owner=101, status="PAUSED")
        terminal = await self.create("terminal", owner=101, status="CANCELLED")
        await self.press("refresh")
        text = self.texts()[-1]
        for expected in ("Total : 8", "En cours : 6", "En pause : 1", "Annulée : 1", "Page 1/2"):
            self.assertIn(expected, text)
        self.assertIn("next", (await self.context().get_data())["at_actions"])
        await self.press("next")
        self.assertEqual(len((await self.context().get_data())["at_refs"]), 3)
        await self.press("filter")
        await self.press(f"s{tasks.STATES.index('PAUSED')}")
        self.assertEqual((await self.context().get_data())["at_refs"], [{"owner": 101, "task": paused}])
        await self.press("search")
        await self.reply(terminal)
        self.assertEqual((await self.context().get_data())["at_refs"], [{"owner": 101, "task": terminal}])
        self.assertNotEqual(active[0], terminal)
        await self.press("search")
        await self.reply("f" * 32)
        self.assertIn("Aucune tâche", self.texts()[-1])
        await self.send(callback="dashboard")
        self.assertIn("TABLEAU DE BORD", self.texts()[-1])
        self.assertIsNone(await self.context().get_state())

    async def test_owner_scope_and_revoked_historical_reads(self):
        mine = await self.create("one", owner=100)
        other = await self.create("two", owner=101)
        await users.change_status(101, 8, "SUSPENDED")
        revoked_audit = (await self.audit("TASK_AUTHORIZATION_REVOKED"))[0]
        self.assertEqual((revoked_audit[0], revoked_audit[1], revoked_audit[3]["task_id"]), (8, 101, other))
        await self.open_owner(100)
        self.assertEqual((await self.context().get_data())["at_refs"], [{"owner": 100, "task": mine}])
        await self.open_owner(101)
        self.assertEqual((await self.context().get_data())["at_refs"], [{"owner": 101, "task": other}])
        self.assertNotIn("new", (await self.context().get_data())["at_actions"])
        await self.press("o0")
        self.assertIn("Suspendu", self.texts()[-1])
        self.assertIn("Annulée", self.texts()[-1])
        self.assertEqual((await self.context().get_data())["at_actions"], ["refresh", "list"])
        with self.assertRaises(tasks.Unauthorized):
            await tasks.get(101, 101, other)
        self.assertEqual((await tasks.admin_get(8, 101, other))["status"], "CANCELLED")

    async def test_details_show_duration_timestamps_progress_and_owner(self):
        task_id = await self.create("detail", duration=600)
        deadline = await self.start_paused(task_id)
        self.clock[0] += timedelta(seconds=125)
        await self.open_detail(task_id)
        text = self.texts()[-1]
        for expected in (task_id, "Client 100", "100", "ALG → CDG", "2026-07-25", "Economy",
                         "En pause", "00:00:10:00", "00:00:07:55",
                         "03/01/2026 11:00:00 CET", "03/01/2026 11:10:00 CET",
                         "50000 DZD", "08:00–20:00", "information uniquement"):
            self.assertIn(expected, text)
        self.assertEqual((await tasks.admin_get(8, 100, task_id))["monitoring_deadline"], deadline)
        self.clock[0] += timedelta(seconds=3)
        await self.press("refresh")
        self.assertIn("00:00:07:52", self.texts()[-1])

    async def test_unstarted_details_and_contextual_actions(self):
        task_id = await self.create("unstarted", status="CREATED")
        await self.open_detail(task_id)
        self.assertIn("décompte non commencé", self.texts()[-1])
        self.assertIn("Début réel : Non défini", self.texts()[-1])
        actions = (await self.context().get_data())["at_actions"]
        self.assertIn("resume", actions)
        self.assertNotIn("pause", actions)

    async def test_revoked_owner_found_observation_remains_readable_only_by_admin(self):
        task_id = await self.create("revoked-found")
        await tasks.record_attempt(100, 100, task_id, 0, attempt_id="found", executed_at=self.clock[0],
            outcome="FOUND", coverage={}, observations=[{"departure_date": "2026-07-25",
                "cabin": "ECONOMY", "outcome": "SUCCESS", "lowest_price": 123,
                "currency": "DZD", "flight": {"message": "AH-RETAINED"}}])
        await users.change_status(100, 8, "SUSPENDED")
        await self.open_detail(task_id)
        self.assertIn("AH-RETAINED", self.texts()[-1])
        self.assertEqual((await self.context().get_data())["at_actions"], ["refresh", "list"])
        attempts = await tasks.admin_attempts(8, 100, task_id)
        self.assertEqual(attempts[0]["observations"][0]["flight"]["message"], "AH-RETAINED")
        with self.assertRaises(tasks.Unauthorized):
            await tasks.attempts(100, 100, task_id)
        with patch.object(profiles, "admin_ids", return_value=(9,)):
            with self.assertRaises(tasks.Unauthorized):
                await tasks.admin_attempts(8, 100, task_id)

    async def test_create_both_duration_formats_owner_and_duplicate_confirmation(self):
        user = await users.get_user(100)
        await users.update_field(100, 8, "max_attempts", 2880, users.snapshot(user))
        for params in ("2880(60)-90000-[08:00-20:00]", "02:00:00:00(60)-90000-[08:00-20:00]"):
            await self.begin_creation()
            await self.reply(params)
            for expected in ("Utilisateur : 100", "ALG", "CDG", "P", "02:00:00:00", "90000 DZD"):
                self.assertIn(expected, self.texts()[-1])
            nonce = (await self.context().get_data())["at_nonce"]
            await asyncio.gather(self.press("yes", nonce=nonce), self.press("yes", nonce=nonce))
        rows = await tasks.list_tasks(100, 100)
        self.assertEqual(len(rows), 2)
        self.assertTrue(all((r["owner_id"], r["status"], r["duration_seconds"], r["completed_attempts"],
                             r["monitoring_deadline"]) == (100, "RUNNING", 172800, 0, None) for r in rows))
        self.assertEqual(self.executor.spawn.call_count, 2)
        audits = await self.audit("TASK_CREATED")
        self.assertEqual(len(audits), 2)
        self.assertTrue(all(r[:3] == (8, 100, "TASK_CREATED") and len(r[3]["task_id"]) == 32 for r in audits))
        self.assertIsNone(await users.get_user(8))

    async def test_creation_revalidates_permissions_profile_and_revocation(self):
        await self.begin_creation()
        await self.reply("02:00:00:00(60)-90000-[08:00-20:00]")
        await self.press("yes")
        self.assertIn("non autorisés", self.texts()[-1])
        self.assertEqual(await tasks.list_tasks(100, 100), [])
        await self.begin_creation()
        await self.reply("00:00:02:00(60)-90000-[08:00-20:00]")
        updated = self.payload()
        updated["adults"] = 2
        await profiles.modify(100, 100, "P", 0, updated, "AH")
        await self.press("yes")
        self.assertIn("changé entre-temps", self.texts()[-1])
        self.assertEqual(await tasks.list_tasks(100, 100), [])
        await self.begin_creation()
        await self.reply("00:00:02:00(60)-90000-[08:00-20:00]")
        await users.change_status(100, 8, "SUSPENDED")
        await self.press("yes")
        self.assertIn("plus autorisé", self.texts()[-1])
        self.assertEqual(await tasks.admin_catalog(8, owner=100), [])
        self.assertEqual(await self.audit("TASK_CREATED"), [])

    async def test_creation_bad_input_wrong_reply_and_stale_prompt(self):
        await self.begin_creation()
        prompt = (await self.context().get_data())["at_prompt"]
        await self.send(text="1(60)-100-[08:00-20:00]", reply_to=prompt + 1)
        self.assertEqual(await self.context().get_state(), ui.AdminTasks.input.state)
        await self.reply("00:99:00:00(60)-100-[08:00-20:00]", prompt=prompt)
        self.assertTrue(any("invalid" in text.lower() for text in self.texts()))
        await self.send(text="/annuler")
        await self.reply("1(60)-100-[08:00-20:00]", prompt=prompt)
        self.assertEqual(await tasks.list_tasks(100, 100), [])

    async def test_unavailable_executor_does_not_create_or_resume(self):
        task_id = await self.create("unavailable", status="PAUSED")
        with patch.object(user_bot, "monitor_executor", None):
            await self.open_detail(task_id)
            await self.press("resume")
            self.assertIn("service de surveillance est indisponible", self.texts()[-1])
            self.assertEqual((await tasks.get(100, 100, task_id))["status"], "PAUSED")
            await self.begin_creation()
            await self.reply("00:00:02:00(60)-100-[08:00-20:00]")
            await self.press("yes")
            self.assertIn("service de surveillance est indisponible", self.texts()[-1])
        self.assertEqual(len(await tasks.list_tasks(100, 100)), 1)

    async def test_pause_resume_deadline_audit_and_duplicate(self):
        task_id = await self.create("pause")
        deadline = await self.start_paused(task_id)
        await self.open_detail(task_id)
        nonce = (await self.context().get_data())["at_nonce"]
        await asyncio.gather(self.press("resume", nonce=nonce), self.press("resume", nonce=nonce))
        row = await tasks.get(100, 100, task_id)
        self.assertEqual((row["status"], row["monitoring_deadline"]), ("RUNNING", deadline))
        self.assertEqual(self.executor.spawn.call_count, 1)
        await self.press("pause")
        row = await tasks.get(100, 100, task_id)
        self.assertEqual((row["status"], row["monitoring_deadline"]), ("PAUSED", deadline))
        self.assertEqual([x[2] for x in await self.audit()], ["TASK_RUNNING", "TASK_PAUSED"])
        self.assertTrue(all(x[0:2] == (8, 100) and x[3]["task_id"] == task_id for x in await self.audit()))

    async def test_expired_paused_task_cannot_be_resumed(self):
        task_id = await self.create("expiry", duration=120)
        deadline = await self.start_paused(task_id)
        await self.open_detail(task_id)
        self.clock[0] = datetime.fromisoformat(deadline)
        await self.press("resume")
        self.assertEqual((await tasks.admin_get(8, 100, task_id))["status"], "EXPIRED")
        self.assertEqual(await self.audit("TASK_RUNNING"), [])

    async def test_edits_confirm_old_new_preserve_deadline_source_and_history(self):
        task_id = await self.create("edit")
        deadline = await self.start_paused(task_id)
        source = await profiles.get(100, 100, "P")
        await self.open_detail(task_id)
        for field, raw, expected in (("price", "42000.5", "50000 DZD"),
                                      ("interval", "120", "60 secondes"),
                                      ("time", "09:00-19:00", "08:00–20:00")):
            await self.begin_edit(field)
            await self.reply(raw)
            self.assertIn(expected, self.texts()[-1])
            await self.press("yes")
        row = await tasks.get(100, 100, task_id)
        self.assertEqual((row["max_price"], row["interval_seconds"], row["time_start"], row["time_end"]),
                         (42000.5, 120, "09:00", "19:00"))
        self.assertEqual((row["duration_seconds"], row["monitoring_deadline"]), (600, deadline))
        self.assertEqual(await profiles.get(100, 100, "P"), source)
        self.assertEqual(len(await self.audit("TASK_UPDATED")), 3)
        self.assertEqual([h["action"] for h in await tasks.history(100, 100, task_id)].count("UPDATED"), 3)

    async def test_edit_validation_and_target_user_permission(self):
        task_id = await self.create("permission", status="PAUSED", duration=600, interval=300)
        user = await users.get_user(100)
        await users.update_field(100, 8, "max_attempts", 3, users.snapshot(user))
        await self.open_detail(task_id)
        await self.begin_edit("interval")
        await self.reply("60")
        await self.press("yes")
        self.assertIn("non autorisés", self.texts()[-1])
        self.assertEqual((await tasks.get(100, 100, task_id))["interval_seconds"], 300)
        await self.open_detail(task_id)
        await self.begin_edit("time")
        await self.reply("25:00-23:00")
        await self.press("yes")
        self.assertIn("invalides", self.texts()[-1])
        self.assertEqual(await self.audit("TASK_UPDATED"), [])

    async def test_owner_update_conflicts_with_admin_confirmation(self):
        task_id = await self.create("conflict", status="PAUSED")
        await self.open_detail(task_id)
        await self.begin_edit("price")
        await self.reply("12345")
        row = await tasks.get(100, 100, task_id)
        await tasks.update_controls(100, 100, task_id, row["revision"], max_price=333)
        await self.press("yes")
        self.assertIn("changé entre-temps", self.texts()[-1])
        self.assertEqual((await tasks.get(100, 100, task_id))["max_price"], 333)
        self.assertEqual(await self.audit("TASK_UPDATED"), [])

    async def test_concurrent_owner_and_administrator_edits_have_one_winner(self):
        task_id = await self.create("simultaneous", status="PAUSED")
        await self.open_detail(task_id)
        await self.begin_edit("price")
        await self.reply("12345")
        revision = (await tasks.get(100, 100, task_id))["revision"]
        admin_result, owner_result = await asyncio.gather(
            self.press("yes"), tasks.update_controls(100, 100, task_id, revision, max_price=333),
            return_exceptions=True)
        self.assertIsNone(admin_result)
        row = await tasks.get(100, 100, task_id)
        self.assertEqual(row["revision"], revision + 1)
        self.assertIn(row["max_price"], (333, 12345))
        if row["max_price"] == 12345:
            self.assertIsInstance(owner_result, tasks.Conflict)
            self.assertEqual(len(await self.audit("TASK_UPDATED")), 1)
        else:
            self.assertIsNone(owner_result)
            self.assertEqual(await self.audit("TASK_UPDATED"), [])

    async def test_extension_preview_confirm_duplicate_and_permission(self):
        task_id = await self.create("extension", duration=120)
        deadline = await self.start_paused(task_id)
        await self.open_detail(task_id)
        await self.press("extend")
        await self.reply("00:00:01:00")
        for text in ("00:00:02:00", "00:00:01:00", "03/01/2026 11:02:00 CET", "03/01/2026 11:03:00 CET"):
            self.assertIn(text, self.texts()[-1])
        nonce = (await self.context().get_data())["at_nonce"]
        await asyncio.gather(self.press("yes", nonce=nonce), self.press("yes", nonce=nonce))
        row = await tasks.get(100, 100, task_id)
        self.assertEqual(row["duration_seconds"], 180)
        self.assertEqual(datetime.fromisoformat(row["monitoring_deadline"]),
                         datetime.fromisoformat(deadline) + timedelta(seconds=60))
        self.assertEqual(len(await self.audit("TASK_EXTENDED")), 1)
        await self.press("extend")
        await self.reply("00:00:01:00")
        user = await users.get_user(100)
        await users.update_field(100, 8, "max_attempts", 3, users.snapshot(user))
        await self.press("yes")
        self.assertIn("non autorisés", self.texts()[-1])
        self.assertEqual((await tasks.get(100, 100, task_id))["duration_seconds"], 180)

    async def test_extension_expiration_race_cannot_revive_task(self):
        task_id = await self.create("extend-race", duration=120)
        deadline = await self.start_paused(task_id)
        await self.open_detail(task_id)
        await self.press("extend")
        await self.reply("00:00:01:00")
        entered, release = asyncio.Event(), asyncio.Event()
        original = tasks._permissions
        async def hold(db, owner):
            limits = await original(db, owner)
            entered.set()
            await release.wait()
            return limits
        with patch.object(tasks, "_permissions", side_effect=hold):
            operation = asyncio.create_task(self.press("yes"))
            await asyncio.wait_for(entered.wait(), 5)
            self.clock[0] = datetime.fromisoformat(deadline)
            expiry = asyncio.create_task(tasks.expire_due(self.clock[0], task_id=task_id))
            release.set()
            await asyncio.gather(operation, expiry)
        row = await tasks.admin_get(8, 100, task_id)
        self.assertEqual((row["status"], row["duration_seconds"]), ("EXPIRED", 120))
        self.assertEqual(await self.audit("TASK_EXTENDED"), [])

    async def test_target_revoked_during_extension_cannot_mutate_paused_task(self):
        task_id = await self.create("revoked-paused", status="PAUSED")
        await self.open_detail(task_id)
        await self.press("extend")
        await self.reply("00:00:01:00")
        await users.change_status(100, 8, "SUSPENDED")
        await self.press("yes")
        self.assertIn("plus autorisé", self.texts()[-1])
        row = await tasks.admin_get(8, 100, task_id)
        self.assertEqual((row["status"], row["duration_seconds"]), ("PAUSED", 600))
        self.assertEqual(await self.audit("TASK_EXTENDED"), [])

    async def test_cancel_confirmation_back_stale_and_audit(self):
        task_id = await self.create("cancel")
        await self.open_detail(task_id)
        await self.press("cancel")
        self.assertIn(task_id, self.texts()[-1])
        self.assertIn("Utilisateur : 100", self.texts()[-1])
        old = (await self.context().get_data())["at_nonce"]
        await self.press("back")
        await self.press("yes", nonce=old)
        self.assertEqual((await tasks.get(100, 100, task_id))["status"], "RUNNING")
        await self.press("cancel")
        nonce = (await self.context().get_data())["at_nonce"]
        await asyncio.gather(self.press("yes", nonce=nonce), self.press("yes", nonce=nonce))
        row = await tasks.get(100, 100, task_id)
        self.assertEqual((row["status"], row["reason"]), ("CANCELLED", "Cancelled by administrator"))
        self.assertEqual(len(await self.audit("TASK_CANCELLED")), 1)
        self.assertEqual([h["action"] for h in await tasks.history(100, 100, task_id)], ["CREATED", "TRANSITION"])

    async def test_relaunch_linked_fresh_preserves_found_observations(self):
        task_id = await self.create("found")
        observation = {"departure_date": "2026-07-25", "cabin": "ECONOMY", "outcome": "SUCCESS",
                       "lowest_price": 499, "currency": "DZD", "flight": {"message": "AH123"}}
        await tasks.record_attempt(100, 100, task_id, 0, attempt_id="found", executed_at=self.clock[0],
                                   outcome="FOUND", observations=[observation], coverage={})
        history, attempts = await tasks.history(100, 100, task_id), await tasks.attempts(100, 100, task_id)
        await self.open_detail(task_id)
        self.assertIn("AH123", self.texts()[-1])
        await self.press("relaunch")
        nonce = (await self.context().get_data())["at_nonce"]
        await asyncio.gather(self.press("yes", nonce=nonce), self.press("yes", nonce=nonce))
        rows = await tasks.list_tasks(100, 100)
        linked = next(row for row in rows if row["parent_task_id"] == task_id)
        self.assertEqual((linked["owner_id"], linked["status"], linked["duration_seconds"],
                          linked["completed_attempts"], linked["monitoring_deadline"]),
                         (100, "RUNNING", 600, 0, None))
        self.assertEqual(await tasks.history(100, 100, task_id), history)
        self.assertEqual(await tasks.attempts(100, 100, task_id), attempts)
        self.assertEqual((await self.audit("TASK_RELAUNCHED"))[0][3],
                         {"task_id": linked["task_id"], "source_task_id": task_id})

    async def test_relaunch_rechecks_permissions_and_dates(self):
        task_id = await self.create("old", status="CANCELLED")
        await self.open_detail(task_id)
        await self.press("relaunch")
        user = await users.get_user(100)
        await users.update_field(100, 8, "max_attempts", 1, users.snapshot(user))
        await self.press("yes")
        self.assertIn("non autorisés", self.texts()[-1])
        self.assertEqual(len(await tasks.list_tasks(100, 100)), 1)
        user = await users.get_user(100)
        await users.update_field(100, 8, "max_attempts", 100, users.snapshot(user))
        await self.open_detail(task_id)
        await self.press("relaunch")
        with patch("backend.services.dates.today", return_value=date(2026, 8, 1)):
            await self.press("yes")
        self.assertIn("non autorisés", self.texts()[-1])
        self.assertEqual(len(await tasks.list_tasks(100, 100)), 1)

    async def test_tampering_unauthorized_actor_and_switch_target(self):
        task_id = await self.create("one", owner=100)
        other = await self.create("two", owner=101)
        await self.open_detail(task_id)
        await self.press("cancel")
        nonce = (await self.context().get_data())["at_nonce"]
        before = len(self.fake.calls)
        await self.send(10, callback=f"at:{nonce}:yes")
        await self.send(8, callback=f"at:{nonce}:yes:{other}")
        self.assertEqual((await tasks.get(100, 100, task_id))["status"], "RUNNING")
        self.assertGreaterEqual(len(self.fake.calls), before)
        await self.send(callback="user:101")
        await self.press("yes", nonce=nonce)
        self.assertEqual((await tasks.get(100, 100, task_id))["status"], "RUNNING")
        self.assertEqual((await tasks.get(101, 101, other))["status"], "RUNNING")
        with patch.object(profiles, "admin_ids", return_value=(9,)):
            with self.assertRaises(tasks.Unauthorized):
                await tasks.admin_catalog(8)

    async def test_unrendered_and_old_callbacks_are_rejected(self):
        task_id = await self.create("tamper")
        await self.open_detail(task_id)
        nonce = (await self.context().get_data())["at_nonce"]
        await self.press("price", nonce=nonce)
        self.assertEqual(self.fake.calls[-1].text, "Bouton expiré.")
        await self.press("edit")
        edit_nonce = (await self.context().get_data())["at_nonce"]
        await self.press("pause", nonce=edit_nonce)
        self.assertEqual(self.fake.calls[-1].text, "Bouton expiré.")
        self.assertEqual((await tasks.get(100, 100, task_id))["status"], "RUNNING")

    async def test_allowlisted_administrators_cannot_replay_each_others_confirmation(self):
        first = await self.create("admin-one", owner=100)
        second = await self.create("admin-two", owner=101)
        await self.open_detail(first, owner=100, actor=8)
        await self.press("cancel", actor=8)
        token = (await self.context(8).get_data())["at_nonce"]
        await self.open_detail(second, owner=101, actor=9)
        await self.send(9, callback=f"at:{token}:yes")
        self.assertEqual(self.fake.calls[-1].text, "Bouton expiré.")
        self.assertEqual((await tasks.get(100, 100, first))["status"], "RUNNING")
        self.assertEqual((await tasks.get(101, 101, second))["status"], "RUNNING")
        self.assertEqual((await self.context(9).get_data())["at_owner"], 101)
        await self.press("yes", actor=8, nonce=token)
        self.assertEqual((await tasks.get(100, 100, first))["status"], "CANCELLED")
        self.assertEqual((await tasks.get(101, 101, second))["status"], "RUNNING")

    async def test_admin_allowlist_revoked_during_confirmation(self):
        task_id = await self.create("admin-revoke")
        await self.open_detail(task_id)
        await self.press("cancel")
        nonce = (await self.context().get_data())["at_nonce"]
        with patch.object(admin, "admin_ids", return_value=(9,)), \
                patch.object(names, "admin_ids", return_value=(9,)), \
                patch.object(profiles, "admin_ids", return_value=(9,)):
            await self.press("yes", nonce=nonce)
        self.assertEqual((await tasks.get(100, 100, task_id))["status"], "RUNNING")
        self.assertEqual(await self.audit("TASK_CANCELLED"), [])

    async def test_audit_failure_rolls_back_task_mutation(self):
        task_id = await self.create("audit", status="PAUSED")
        row = await tasks.get(100, 100, task_id)
        with patch.object(tasks, "_admin_audit", new_callable=AsyncMock, side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                await tasks.update_controls(8, 100, task_id, row["revision"], max_price=1, as_admin=True)
        current = await tasks.get(100, 100, task_id)
        self.assertEqual((current["revision"], current["max_price"]), (row["revision"], row["max_price"]))
        self.assertEqual(await self.audit("TASK_UPDATED"), [])

    async def test_cancelled_admin_write_rolls_back_and_releases_sqlite_lock(self):
        task_id = await self.create("cancel-write", status="PAUSED")
        row = await tasks.get(100, 100, task_id)
        entered = asyncio.Event()
        async def hold(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()
        with patch.object(tasks, "_admin_audit", side_effect=hold):
            worker = asyncio.create_task(tasks.update_controls(
                8, 100, task_id, row["revision"], max_price=1, as_admin=True))
            await asyncio.wait_for(entered.wait(), 5)
            worker.cancel()
            result = await asyncio.gather(worker, return_exceptions=True)
            self.assertIsInstance(result[0], asyncio.CancelledError)
        current = await asyncio.wait_for(tasks.get(100, 100, task_id), 5)
        self.assertEqual((current["revision"], current["max_price"]), (row["revision"], row["max_price"]))
        await asyncio.wait_for(tasks.update_controls(
            8, 100, task_id, row["revision"], max_price=2, as_admin=True), 5)
        self.assertEqual((await tasks.get(100, 100, task_id))["max_price"], 2)

    async def test_connection_closes_even_if_select_cursor_is_retained(self):
        async with db_manager.connection() as db:
            cursor = await db.execute("SELECT * FROM users ORDER BY telegram_id")
            self.assertIsNotNone(await cursor.fetchone())
            async with db.execute("SELECT 1") as explicitly_closed:
                self.assertEqual((await explicitly_closed.fetchone())[0], 1)
        # Windows must permit an immediate rename even while this reference to
        # the partially-consumed cursor remains alive.
        moved = self.path.with_name("moved.db")
        self.path.rename(moved)
        moved.rename(self.path)

    async def test_queued_task_is_not_activated_by_admin_navigation_or_tampering(self):
        task_id = await self.create("reserved", status="CREATED")
        await tasks.transition(100, 100, task_id, 0, "QUEUED")
        await self.open_detail(task_id)
        data = await self.context().get_data()
        self.assertNotIn("resume", data["at_actions"])
        await self.press("resume", nonce=data["at_nonce"])
        self.assertEqual((await tasks.get(100, 100, task_id))["status"], "QUEUED")
        self.assertEqual(self.executor.spawn.call_count, 0)

    async def test_admin_cancel_fences_late_offer_preserves_prior_observation(self):
        task_id = await self.create("live-cancel")
        observation = {"departure_date": "2026-07-25", "cabin": "ECONOMY", "outcome": "SUCCESS",
                       "lowest_price": 60000, "currency": "DZD", "flight": {"message": "earlier"}}
        await tasks.record_attempt(100, 100, task_id, 0, attempt_id="prior", executed_at=self.clock[0],
                                   outcome="SUCCESS", observations=[observation], coverage={})
        entered = asyncio.Event()
        async def search(*args):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return [(volz_api.Price(1, "DZD"), "late")], "ok"
        executor = task_executor.TaskExecutor(AsyncMock(), now=lambda: self.clock[0], notification_delay=0)
        self.addAsyncCleanup(executor.shutdown)
        with patch.object(user_bot, "monitor_executor", executor), patch.object(volz_api, "search_flights", side_effect=search):
            await executor.start()
            await asyncio.wait_for(entered.wait(), 5)
            worker = executor.controllers[task_id]
            await self.open_detail(task_id)
            await self.press("cancel")
            await self.press("yes")
            await asyncio.gather(worker, return_exceptions=True)
            row = await tasks.get(100, 100, task_id)
            attempts = await tasks.attempts(100, 100, task_id)
            self.assertEqual((row["status"], row["completed_attempts"]), ("CANCELLED", 1))
            self.assertEqual([a["outcome"] for a in attempts], ["SUCCESS", "INTERRUPTED"])
            self.assertEqual(attempts[0]["observations"][0]["flight"]["message"], "earlier")

    async def test_admin_pause_and_resume_fence_inflight_and_deduplicate_controller(self):
        task_id = await self.create("live-pause")
        entered, waiting = asyncio.Event(), asyncio.Event()
        async def search(*args):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return [(volz_api.Price(1, "DZD"), "late")], "ok"
        async def wait(_):
            waiting.set()
            await asyncio.Event().wait()
        executor = task_executor.TaskExecutor(AsyncMock(), now=lambda: self.clock[0], wait=wait, notification_delay=0)
        self.addAsyncCleanup(executor.shutdown)
        with patch.object(user_bot, "monitor_executor", executor), patch.object(volz_api, "search_flights", side_effect=search) as api:
            await executor.start()
            await asyncio.wait_for(entered.wait(), 5)
            before = await tasks.get(100, 100, task_id)
            worker = executor.controllers[task_id]
            await self.open_detail(task_id)
            await self.press("pause")
            await asyncio.gather(worker, return_exceptions=True)
            row = await tasks.get(100, 100, task_id)
            self.assertEqual((row["status"], row["completed_attempts"], row["monitoring_deadline"]),
                             ("PAUSED", 0, before["monitoring_deadline"]))
            nonce = (await self.context().get_data())["at_nonce"]
            await asyncio.gather(self.press("resume", nonce=nonce), self.press("resume", nonce=nonce))
            await asyncio.wait_for(waiting.wait(), 5)
            self.assertIs(executor.spawn(task_id, 100), executor.controllers[task_id])
            self.assertEqual(api.await_count, 1)
            self.assertEqual((await tasks.get(100, 100, task_id))["monitoring_deadline"], before["monitoring_deadline"])

    async def test_admin_running_edit_fences_stale_offer(self):
        task_id = await self.create("live-edit")
        entered = asyncio.Event()
        async def search(*args):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return [(volz_api.Price(1, "DZD"), "late")], "ok"
        executor = task_executor.TaskExecutor(AsyncMock(), now=lambda: self.clock[0], notification_delay=0)
        self.addAsyncCleanup(executor.shutdown)
        with patch.object(user_bot, "monitor_executor", executor), patch.object(volz_api, "search_flights", side_effect=search):
            await executor.start()
            await asyncio.wait_for(entered.wait(), 5)
            before = await tasks.get(100, 100, task_id)
            worker = executor.controllers[task_id]
            await self.open_detail(task_id)
            await self.begin_edit("price")
            await self.reply("40000")
            await self.press("yes")
            await asyncio.gather(worker, return_exceptions=True)
            row = await tasks.get(100, 100, task_id)
            self.assertEqual((row["status"], row["max_price"], row["completed_attempts"], row["monitoring_deadline"]),
                             ("RUNNING", 40000, 0, before["monitoring_deadline"]))
            self.assertEqual([a["outcome"] for a in await tasks.attempts(100, 100, task_id)], ["INTERRUPTED"])
            audit = (await self.audit("TASK_UPDATED"))[0]
            self.assertEqual((audit[0], audit[1], audit[3]["task_id"], audit[4]),
                             (8, 100, task_id, tasks._stamp(self.clock[0])))

    async def test_admin_running_extension_fences_inflight_and_moves_deadline(self):
        task_id = await self.create("live-extension")
        entered = asyncio.Event()
        async def search(*args):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return [(volz_api.Price(1, "DZD"), "late")], "ok"
        executor = task_executor.TaskExecutor(AsyncMock(), now=lambda: self.clock[0], notification_delay=0)
        self.addAsyncCleanup(executor.shutdown)
        with patch.object(user_bot, "monitor_executor", executor), patch.object(volz_api, "search_flights", side_effect=search):
            await executor.start()
            await asyncio.wait_for(entered.wait(), 5)
            before = await tasks.get(100, 100, task_id)
            worker = executor.controllers[task_id]
            await self.open_detail(task_id)
            await self.press("extend")
            await self.reply("00:00:01:00")
            await self.press("yes")
            await asyncio.gather(worker, return_exceptions=True)
            row = await tasks.get(100, 100, task_id)
            self.assertEqual((row["status"], row["duration_seconds"], row["completed_attempts"]),
                             ("RUNNING", 660, 0))
            self.assertEqual(datetime.fromisoformat(row["monitoring_deadline"]),
                             datetime.fromisoformat(before["monitoring_deadline"]) + timedelta(seconds=60))
            self.assertEqual([a["outcome"] for a in await tasks.attempts(100, 100, task_id)], ["INTERRUPTED"])
            self.assertEqual(len(await self.audit("TASK_EXTENDED")), 1)

    async def test_admin_create_uses_real_executor_and_notifies_owner(self):
        sender = AsyncMock()
        executor = task_executor.TaskExecutor(sender, now=lambda: self.clock[0], notification_delay=0)
        self.addAsyncCleanup(executor.shutdown)
        with patch.object(user_bot, "monitor_executor", executor), \
                patch.object(volz_api, "search_flights", new_callable=AsyncMock,
                             return_value=([(volz_api.Price(40, "DZD"), "offer")], "ok")):
            await executor.start()
            await self.begin_creation()
            await self.reply("00:00:02:00(60)-100-[08:00-20:00]")
            await self.press("yes")
            row = (await tasks.list_tasks(100, 100))[0]
            worker = executor.controllers.get(row["task_id"])
            if worker:
                await asyncio.wait_for(asyncio.shield(worker), 5)
            notice = executor.notifications.get(row["task_id"])
            if notice:
                await asyncio.wait_for(asyncio.shield(notice), 5)
            row = await tasks.get(100, 100, row["task_id"])
            self.assertEqual((row["owner_id"], row["status"], row["completed_attempts"]), (100, "FOUND", 1))
            self.assertEqual(sender.await_args.args[0], 100)

    async def test_admin_created_intent_recovers_after_reinitialization(self):
        await self.begin_creation()
        await self.reply("00:00:02:00(60)-100-[08:00-20:00]")
        await self.press("yes")
        saved = (await tasks.list_tasks(100, 100))[0]
        self.assertEqual((saved["status"], saved["monitoring_deadline"]), ("RUNNING", None))
        await db_manager.init_db()
        sender = AsyncMock()
        executor = task_executor.TaskExecutor(sender, now=lambda: self.clock[0], notification_delay=0)
        self.addAsyncCleanup(executor.shutdown)
        with patch.object(volz_api, "search_flights", new_callable=AsyncMock,
                          return_value=([(volz_api.Price(40, "DZD"), "recovered")], "ok")):
            await executor.start()
            worker = executor.controllers[saved["task_id"]]
            await asyncio.wait_for(asyncio.shield(worker), 5)
            notice = executor.notifications.get(saved["task_id"])
            if notice:
                await asyncio.wait_for(asyncio.shield(notice), 5)
        row = await tasks.get(100, 100, saved["task_id"])
        self.assertEqual((row["status"], row["owner_id"], row["completed_attempts"]), ("FOUND", 100, 1))
        self.assertIsNotNone(row["first_execution_started_at"])
        self.assertEqual(sender.await_args.args[0], 100)
