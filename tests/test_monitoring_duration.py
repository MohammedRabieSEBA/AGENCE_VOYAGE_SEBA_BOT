"""Duration-based lifecycle checks; run only through offline_runner.py."""
import asyncio
import copy
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from backend.bots.user_bot import bot
from backend.database import db_manager
from backend.services import dates, profiles, task_executor, tasks, users, volz_api
import test_foundation
import test_workflow


class DurationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await test_workflow.WorkflowTests.asyncSetUp(self)
        self.clock = [datetime(2026, 1, 3, 10, tzinfo=timezone.utc)]
        clock_patch = patch.object(tasks, "utc_now", side_effect=lambda: self.clock[0])
        clock_patch.start()
        self.addCleanup(clock_patch.stop)

    def payload(self):
        return {"trip_type": "OW", "adults": 1, "cabin": "ECONOMY",
                "destinations": [{"origin": "ALG", "destination": "CDG",
                                  "departure_date": "2026-07-25"}]}

    async def create(self, key="request", *, duration=180, interval=60, launch=True):
        if (await db_manager.get_profile("P", 20))[0] is None:
            await profiles.create(20, 20, "P", self.payload(), "AH")
        return await tasks.create_from_profile(20, 20, "P", request_key=key,
            duration_seconds=duration, interval_seconds=interval, max_price=50,
            time_range=("08:00", "22:00"), _launch=launch)

    async def executor(self, *, wait=None, sender=None):
        instance = task_executor.TaskExecutor(sender or AsyncMock(), now=lambda: self.clock[0],
                                               wait=wait, notification_delay=0)
        self.addAsyncCleanup(instance.shutdown)
        await instance.start()
        return instance

    async def downgrade_fixture_to_v8(self):
        fields = ("task_id", "owner_id", "profile_code", "parent_task_id", "request_key",
                  "payload", "airline_filter", "planned_dates", "resolved_cabins", "classification",
                  "max_attempts", "completed_attempts", "interval_seconds", "max_price", "time_start",
                  "time_end", "status", "created_at", "updated_at", "started_at", "paused_at",
                  "completed_at", "last_execution_at", "next_eligible_at", "revision", "reason")
        async with db_manager.connection() as db:
            await db.execute("PRAGMA foreign_keys=OFF")
            await db.execute("BEGIN IMMEDIATE")
            await db.execute("""CREATE TABLE monitoring_tasks_v8 (
                task_id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL REFERENCES users(telegram_id),
                profile_code TEXT NOT NULL, parent_task_id TEXT REFERENCES monitoring_tasks(task_id),
                request_key TEXT NOT NULL, payload TEXT NOT NULL CHECK(json_valid(payload)),
                airline_filter TEXT, planned_dates TEXT NOT NULL CHECK(json_valid(planned_dates)),
                resolved_cabins TEXT NOT NULL CHECK(json_valid(resolved_cabins)),
                classification TEXT NOT NULL CHECK(classification IN ('DOMESTIC','INTERNATIONAL')),
                max_attempts INTEGER NOT NULL CHECK(max_attempts > 0),
                completed_attempts INTEGER NOT NULL DEFAULT 0 CHECK(completed_attempts >= 0 AND completed_attempts <= max_attempts),
                interval_seconds INTEGER NOT NULL CHECK(interval_seconds > 0),
                max_price REAL NOT NULL CHECK(max_price >= 0), time_start TEXT NOT NULL, time_end TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('CREATED','QUEUED','RUNNING','PAUSED','FOUND','COMPLETED','CANCELLED','FAILED','EXPIRED')),
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL, started_at TEXT, paused_at TEXT,
                completed_at TEXT, last_execution_at TEXT, next_eligible_at TEXT,
                revision INTEGER NOT NULL DEFAULT 0 CHECK(revision >= 0), reason TEXT,
                UNIQUE(owner_id,request_key))""")
            names = ",".join(fields)
            await db.execute(f"INSERT INTO monitoring_tasks_v8({names}) SELECT {names} FROM monitoring_tasks")
            await db.execute("DROP TABLE monitoring_tasks")
            await db.execute("ALTER TABLE monitoring_tasks_v8 RENAME TO monitoring_tasks")
            await db.execute("CREATE INDEX monitoring_tasks_owner_status_idx ON monitoring_tasks(owner_id,status)")
            await db.execute("CREATE INDEX monitoring_tasks_recovery_idx ON monitoring_tasks(status,next_eligible_at)")
            await db.execute("""CREATE TRIGGER monitoring_tasks_identity_immutable
                BEFORE UPDATE OF task_id,owner_id,profile_code,parent_task_id,request_key ON monitoring_tasks
                WHEN NEW.task_id IS NOT OLD.task_id OR NEW.owner_id IS NOT OLD.owner_id
                  OR NEW.profile_code IS NOT OLD.profile_code OR NEW.parent_task_id IS NOT OLD.parent_task_id
                  OR NEW.request_key IS NOT OLD.request_key
                BEGIN SELECT RAISE(ABORT, 'Task identity is immutable'); END""")
            self.assertEqual(await (await db.execute("PRAGMA foreign_key_check")).fetchall(), [])
            await db.execute("PRAGMA user_version=8")
            await db.commit()
            await db.execute("PRAGMA foreign_keys=ON")

    async def test_parsing_legacy_explicit_and_invalid_inputs(self):
        self.assertEqual(tasks.parse_duration("25", 60), 1500)
        self.assertEqual(tasks.parse_duration("2880", 60), 172800)
        self.assertEqual(tasks.parse_duration("02:00:00:00", 60), 172800)
        for value in ("0", "00:00:00:00", "-1", "1:00:00:00", "02:24:00:00",
                      "02:00:60:00", "02:00:00:60", "02:0:00:00", "x", "9" * 100):
            with self.subTest(value=value), self.assertRaises(tasks.Invalid):
                tasks.parse_duration(value, 60)
        for interval in (0, -1, True, 2 ** 80):
            with self.subTest(interval=interval), self.assertRaises(tasks.Invalid):
                tasks.parse_duration("1", interval)
        self.assertIsNotNone(bot.MONITORING_REGEX.fullmatch("P-25(60)-50-[08:00-20:00]"))
        self.assertIsNotNone(bot.MONITORING_REGEX.fullmatch("P-02:00:00:00(60)-50-[08:00-20:00]"))
        self.assertIsNotNone(bot.MONITORING_PARAMS_REGEX.fullmatch("02:00:00:00(60)-50-[08:00-20:00]"))

    async def test_equivalent_formats_and_permission_ceiling(self):
        user = await users.get_user(20)
        await users.update_field(20, 1, "max_attempts", 2880, users.snapshot(user))
        first = await self.create("legacy-equivalent", duration=tasks.parse_duration("2880", 60))
        second = await self.create("explicit-equivalent", duration=tasks.parse_duration("02:00:00:00", 60))
        a, b = await tasks.get(20, 20, first), await tasks.get(20, 20, second)
        self.assertEqual((a["duration_seconds"], a["max_attempts"]), (172800, 2880))
        self.assertEqual((b["duration_seconds"], b["max_attempts"]), (172800, 2880))
        user = await users.get_user(20)
        await users.update_field(20, 1, "max_attempts", 2, users.snapshot(user))
        with self.assertRaises(tasks.Invalid):
            await self.create("ceiling", duration=121, interval=60)
        allowed = await self.create("allowed", duration=120, interval=60)
        self.assertEqual((await tasks.get(20, 20, allowed))["max_attempts"], 2)
        with self.assertRaises(tasks.Invalid):
            await self.create("too-fast", duration=120, interval=59)
        with self.assertRaises(tasks.Invalid):
            await self.create("calendar-overflow", duration=tasks.MAX_DURATION_SECONDS)

    async def test_first_deadline_starts_with_first_request_not_initial_wait(self):
        task_id = await self.create()
        due = self.clock[0] + timedelta(hours=1)
        async with db_manager.connection() as db:
            await db.execute("UPDATE monitoring_tasks SET next_eligible_at=? WHERE task_id=?",
                             (tasks._stamp(due), task_id))
            await db.commit()
        waiting, wake, entered = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def wait(_):
            waiting.set()
            await wake.wait()
        async def search(*args):
            row = await tasks.get(20, 20, task_id)
            self.assertEqual(datetime.fromisoformat(row["first_execution_started_at"]), self.clock[0])
            self.assertEqual(datetime.fromisoformat(row["monitoring_deadline"]), self.clock[0] + timedelta(seconds=180))
            entered.set()
            await asyncio.Event().wait()
        with patch.object(volz_api, "search_flights", side_effect=search) as service:
            executor = await self.executor(wait=wait)
            await asyncio.wait_for(waiting.wait(), 5)
            self.clock[0] += timedelta(minutes=30)
            row = await tasks.get(20, 20, task_id)
            self.assertIsNone(row["first_execution_started_at"])
            self.assertIsNone(row["monitoring_deadline"])
            service.assert_not_awaited()
            self.clock[0] = due
            wake.set()
            await asyncio.wait_for(entered.wait(), 5)
            row = await tasks.get(20, 20, task_id)
            self.assertEqual(row["revision"], 1)
            self.assertEqual([x["action"] for x in await tasks.history(20, 20, task_id)],
                             ["CREATED", "FIRST_EXECUTION_STARTED"])
            await executor.shutdown()

    async def test_actual_cycle_count_does_not_limit_execution(self):
        task_id = await self.create(duration=60)
        observation = [{"departure_date": "2026-07-25", "cabin": "ECONOMY", "outcome": "SUCCESS"}]
        for revision in range(2):
            await tasks.record_attempt(20, 20, task_id, revision, attempt_id=f"prior-{revision}",
                executed_at=self.clock[0], outcome="SUCCESS", observations=observation, coverage={})
        before = await tasks.get(20, 20, task_id)
        self.assertEqual((before["completed_attempts"], before["max_attempts"]), (2, 1))
        with patch.object(volz_api, "search_flights", new_callable=AsyncMock,
                          return_value=([(volz_api.Price(40, "DZD"), "offer")], "ok")) as service:
            executor = await self.executor()
            worker = executor.controllers[task_id]
            await asyncio.wait_for(worker, 5)
        after = await tasks.get(20, 20, task_id)
        self.assertEqual((after["status"], after["completed_attempts"], after["max_attempts"]), ("FOUND", 3, 1))
        self.assertEqual(service.await_count, 1)
        self.assertEqual(len(await tasks.attempts(20, 20, task_id)), 3)

    async def test_pause_expiry_fences_late_result_and_cannot_resume(self):
        task_id = await self.create(duration=180)
        entered = asyncio.Event()
        async def search(*args):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return [(volz_api.Price(1, "DZD"), "stale")], "ok"
        with patch.object(volz_api, "search_flights", side_effect=search) as service:
            executor = await self.executor()
            await asyncio.wait_for(entered.wait(), 5)
            running = await tasks.get(20, 20, task_id)
            await tasks.transition(20, 20, task_id, running["revision"], "PAUSED")
            paused = await tasks.get(20, 20, task_id)
            self.assertEqual(paused["monitoring_deadline"], running["monitoring_deadline"])
            self.clock[0] = datetime.fromisoformat(paused["monitoring_deadline"])
            await executor.recover()
            row = await tasks.get(20, 20, task_id)
            self.assertEqual((row["status"], row["completed_attempts"]), ("EXPIRED", 0))
            self.assertEqual(row["reason"], "Monitoring duration elapsed")
            with self.assertRaises(tasks.IllegalTransition):
                await tasks.transition(20, 20, task_id, row["revision"], "RUNNING")
            with self.assertRaises(tasks.IllegalTransition):
                await tasks.extend(20, 20, task_id, row["revision"], 60)
            self.assertEqual(service.await_count, 1)
            self.assertEqual([x["outcome"] for x in await tasks.attempts(20, 20, task_id)], ["INTERRUPTED"])

    async def test_extension_and_interval_changes_preserve_permissions_and_deadline(self):
        task_id = await self.create(duration=240)
        executor = task_executor.TaskExecutor(AsyncMock(), now=lambda: self.clock[0])
        self.addAsyncCleanup(executor.shutdown)
        self.assertEqual(await executor._claim(task_id, 20, "lease"), "claimed")
        attempt, _ = await executor._begin_attempt(task_id, 20, "lease", 0)
        revision, deadline = await executor._start_request(task_id, 20, "lease", 0, attempt)
        await tasks.transition(20, 20, task_id, revision, "PAUSED")
        row = await tasks.get(20, 20, task_id)
        await tasks.update(20, 20, task_id, row["revision"], payload=row["payload"], airline=row["airline_filter"],
                           interval_seconds=120, max_price=40, time_range=("08:00", "22:00"))
        changed = await tasks.get(20, 20, task_id)
        self.assertEqual((changed["duration_seconds"], changed["monitoring_deadline"]), (240, deadline))
        self.assertEqual(changed["max_attempts"], 2)
        await tasks.extend(20, 20, task_id, changed["revision"], 120)
        extended = await tasks.get(20, 20, task_id)
        self.assertEqual(extended["duration_seconds"], 360)
        self.assertEqual(datetime.fromisoformat(extended["monitoring_deadline"]),
                         datetime.fromisoformat(deadline) + timedelta(seconds=120))
        self.assertEqual(extended["max_attempts"], 3)
        with self.assertRaises(tasks.Conflict):
            await tasks.extend(20, 20, task_id, changed["revision"], 60)
        user = await users.get_user(20)
        await users.update_field(20, 1, "max_attempts", 3, users.snapshot(user))
        with self.assertRaises(tasks.Invalid):
            await tasks.update(20, 20, task_id, extended["revision"], payload=extended["payload"], airline="AH",
                               interval_seconds=60, max_price=40, time_range=("08:00", "22:00"))
        with self.assertRaises(tasks.Invalid):
            await tasks.extend(20, 20, task_id, extended["revision"], 1)
        self.assertEqual((await tasks.get(20, 20, task_id))["monitoring_deadline"], extended["monitoring_deadline"])

    async def test_interval_edit_with_recalculated_allowance_keeps_exact_duration(self):
        task_id = await self.create(duration=125)
        executor = task_executor.TaskExecutor(AsyncMock(), now=lambda: self.clock[0])
        self.addAsyncCleanup(executor.shutdown)
        await executor._claim(task_id, 20, "lease")
        attempt, _ = await executor._begin_attempt(task_id, 20, "lease", 0)
        revision, deadline = await executor._start_request(task_id, 20, "lease", 0, attempt)
        await tasks.transition(20, 20, task_id, revision, "PAUSED")
        paused = await tasks.get(20, 20, task_id)
        await tasks.update(20, 20, task_id, paused["revision"], payload=paused["payload"],
                           airline="AH", max_attempts=2, interval_seconds=120,
                           max_price=50, time_range=("08:00", "22:00"))
        row = await tasks.get(20, 20, task_id)
        self.assertEqual((row["duration_seconds"], row["max_attempts"], row["monitoring_deadline"]),
                         (125, 2, deadline))

    async def test_expired_paused_task_is_expired_atomically_on_resume(self):
        task_id = await self.create(duration=120)
        executor = task_executor.TaskExecutor(AsyncMock(), now=lambda: self.clock[0])
        self.addAsyncCleanup(executor.shutdown)
        await executor._claim(task_id, 20, "lease")
        attempt, _ = await executor._begin_attempt(task_id, 20, "lease", 0)
        revision, deadline = await executor._start_request(task_id, 20, "lease", 0, attempt)
        await tasks.transition(20, 20, task_id, revision, "PAUSED")
        paused = await tasks.get(20, 20, task_id)
        self.clock[0] = datetime.fromisoformat(deadline)
        with self.assertRaises(tasks.DeadlineElapsed):
            await tasks.transition(20, 20, task_id, paused["revision"], "RUNNING")
        row = await tasks.get(20, 20, task_id)
        self.assertEqual((row["status"], row["reason"]), ("EXPIRED", "Monitoring duration elapsed"))

    async def test_text_launch_accepts_equivalent_legacy_and_explicit_formats(self):
        user = await users.get_user(20)
        await users.update_field(20, 1, "max_attempts", 2880, users.snapshot(user))
        await profiles.create(20, 20, "P", self.payload(), "AH")
        executor = SimpleNamespace(closed=False, spawn=unittest.mock.Mock())
        with patch.object(bot, "monitor_executor", executor), \
                patch.object(volz_api, "search_flights", new_callable=AsyncMock) as search:
            self.message.message_id = 1001
            self.message.text = "P-2880(60)-50-[08:00-20:00]"
            await bot.handle_monitoring(self.message, self.state)
            self.message.message_id = 1002
            self.message.text = "P-02:00:00:00(60)-50-[08:00-20:00]"
            await bot.handle_monitoring(self.message, self.state)
        rows = await tasks.list_tasks(20, 20)
        self.assertEqual([r["duration_seconds"] for r in rows], [172800, 172800])
        self.assertTrue(all(r["first_execution_started_at"] is None and r["monitoring_deadline"] is None for r in rows))
        self.assertEqual(executor.spawn.call_count, 2)
        search.assert_not_awaited()

    async def test_profile_monitor_parameters_accept_explicit_duration(self):
        user = await users.get_user(20)
        await users.update_field(20, 1, "max_attempts", 2880, users.snapshot(user))
        await profiles.create(20, 20, "P", self.payload(), "AH")
        await self.state.set_data({"profile_owner": 20, "profile_selected": {"name": "P", "revision": 0}})
        self.message.message_id = 1003
        self.message.text = "02:00:00:00(60)-50-[08:00-20:00]"
        executor = SimpleNamespace(closed=False, spawn=unittest.mock.Mock())
        with patch.object(bot, "monitor_executor", executor), \
                patch.object(volz_api, "search_flights", new_callable=AsyncMock) as search:
            await bot.profile_monitor_parameters(self.message, self.state)
        row = (await tasks.list_tasks(20, 20))[0]
        self.assertEqual((row["duration_seconds"], row["max_attempts"]), (172800, 2880))
        search.assert_not_awaited()

    async def test_exact_deadline_ends_without_an_extra_request(self):
        task_id = await self.create(duration=60)
        waiting, wake = asyncio.Event(), asyncio.Event()
        async def wait(_):
            waiting.set()
            await wake.wait()
        with patch.object(volz_api, "search_flights", new_callable=AsyncMock, return_value=(None, "empty")) as service:
            executor = await self.executor(wait=wait)
            await asyncio.wait_for(waiting.wait(), 5)
            before = await tasks.get(20, 20, task_id)
            self.assertEqual(before["completed_attempts"], 1)
            self.clock[0] = datetime.fromisoformat(before["monitoring_deadline"])
            wake.set()
            await asyncio.wait_for(executor.controllers[task_id], 5)
        after = await tasks.get(20, 20, task_id)
        self.assertEqual((after["status"], after["completed_attempts"]), ("EXPIRED", 1))
        self.assertEqual(service.await_count, 1)

    async def test_departure_expires_before_first_request_without_starting_duration(self):
        task_id = await self.create(duration=120)
        day = [datetime(2026, 7, 25).date()]
        executor = task_executor.TaskExecutor(AsyncMock(), now=lambda: self.clock[0], notification_delay=0)
        self.addAsyncCleanup(executor.shutdown)
        original = executor._begin_attempt
        async def begin_then_expire(*args):
            attempt = await original(*args)
            day[0] = datetime(2026, 7, 26).date()
            return attempt
        with patch.object(dates, "today", side_effect=lambda: day[0]), \
                patch.object(executor, "_begin_attempt", side_effect=begin_then_expire), \
                patch.object(volz_api, "search_flights", new_callable=AsyncMock) as service:
            await executor.start()
            await asyncio.wait_for(executor.controllers[task_id], 5)
        service.assert_not_awaited()
        row = await tasks.get(20, 20, task_id)
        self.assertEqual((row["status"], row["completed_attempts"]), ("EXPIRED", 0))
        self.assertIsNone(row["first_execution_started_at"])
        self.assertIsNone(row["monitoring_deadline"])
    async def test_restart_before_deadline_retains_progress_and_wait(self):
        task_id = await self.create(duration=180)
        first_wait, wake = asyncio.Event(), asyncio.Event()
        async def wait(_):
            first_wait.set()
            await wake.wait()
        responses = AsyncMock(side_effect=[(None, "empty"),
            ([(volz_api.Price(40, "DZD"), "recovered")], "ok")])
        with patch.object(volz_api, "search_flights", responses):
            first = await self.executor(wait=wait)
            await asyncio.wait_for(first_wait.wait(), 5)
            before = await tasks.get(20, 20, task_id)
            self.assertEqual(before["completed_attempts"], 1)
            await first.shutdown()
            self.clock[0] += timedelta(seconds=30)
            first_wait.clear()
            second = await self.executor(wait=wait)
            await asyncio.wait_for(first_wait.wait(), 5)
            self.assertEqual(responses.await_count, 1)
            self.assertEqual((await tasks.get(20, 20, task_id))["monitoring_deadline"], before["monitoring_deadline"])
            self.clock[0] += timedelta(seconds=31)
            wake.set()
            worker = second.controllers[task_id]
            await asyncio.wait_for(worker, 5)
        after = await tasks.get(20, 20, task_id)
        self.assertEqual((after["status"], after["completed_attempts"]), ("FOUND", 2))
        self.assertEqual(after["monitoring_deadline"], before["monitoring_deadline"])
        self.assertEqual(responses.await_count, 2)

    async def test_expiration_during_http_rejects_late_qualifying_result(self):
        task_id = await self.create(duration=120)
        entered = asyncio.Event()
        async def search(*args):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return [(volz_api.Price(1, "DZD"), "late result")], "ok"
        with patch.object(volz_api, "search_flights", side_effect=search) as service:
            executor = await self.executor()
            await asyncio.wait_for(entered.wait(), 5)
            row = await tasks.get(20, 20, task_id)
            self.clock[0] = datetime.fromisoformat(row["monitoring_deadline"])
            await executor.recover()
            workers = list(executor.controllers.values())
            if workers:
                await asyncio.gather(*workers, return_exceptions=True)
        row = await tasks.get(20, 20, task_id)
        self.assertEqual((row["status"], row["completed_attempts"]), ("EXPIRED", 0))
        self.assertEqual(service.await_count, 1)
        self.assertEqual([c["outcome"] for c in await tasks.attempts(20, 20, task_id)], ["INTERRUPTED"])
        async with db_manager.connection() as db:
            notice = await (await db.execute(
                "SELECT message FROM monitoring_notifications WHERE task_id=?", (task_id,))).fetchone()
        self.assertIn("incomplète", notice[0])
        self.assertNotIn("Aucun vol trouvé", notice[0])

    async def test_deadline_watcher_interrupts_active_http(self):
        task_id = await self.create(duration=120)
        entered = asyncio.Event()
        async def search(*args):
            entered.set()
            await asyncio.Event().wait()
        with patch.object(volz_api, "search_flights", side_effect=search) as service:
            executor = await self.executor()
            await asyncio.wait_for(entered.wait(), 5)
            deadline = (await tasks.get(20, 20, task_id))["monitoring_deadline"]
            self.clock[0] = datetime.fromisoformat(deadline)
            await asyncio.wait_for(executor._watch_deadline(task_id, deadline), 5)
            workers = list(executor.controllers.values())
            if workers:
                await asyncio.gather(*workers, return_exceptions=True)
        self.assertEqual((await tasks.get(20, 20, task_id))["status"], "EXPIRED")
        self.assertEqual((await tasks.get(20, 20, task_id))["completed_attempts"], 0)
        self.assertEqual(service.await_count, 1)

    async def test_paused_deadline_is_reconciled_without_a_resume(self):
        task_id = await self.create(duration=120)
        entered = asyncio.Event()
        async def search(*args):
            entered.set()
            await asyncio.Event().wait()
        with patch.object(volz_api, "search_flights", side_effect=search) as service:
            executor = await self.executor()
            await asyncio.wait_for(entered.wait(), 5)
            running = await tasks.get(20, 20, task_id)
            await tasks.transition(20, 20, task_id, running["revision"], "PAUSED")
            self.clock[0] = datetime.fromisoformat(running["monitoring_deadline"])
            executor._reconcile_wake.set()
            for _ in range(200):
                row = await tasks.get(20, 20, task_id)
                if row["status"] == "EXPIRED":
                    break
                await asyncio.sleep(.01)
        self.assertEqual((row["status"], row["reason"]), ("EXPIRED", "Monitoring duration elapsed"))
        self.assertEqual(service.await_count, 1)

    async def test_deadline_is_checked_before_every_http_page(self):
        task_id = await self.create(duration=60)
        clock = self.clock
        class ExpiringResponse(test_foundation.Response):
            async def json(self):
                clock[0] += timedelta(seconds=61)
                return self.data
        session = test_foundation.Session([ExpiringResponse({"data": [test_foundation.flight("100")]})])
        with patch.object(volz_api.aiohttp, "ClientSession", return_value=session):
            executor = await self.executor()
            worker = executor.controllers[task_id]
            await asyncio.wait_for(worker, 5)
        self.assertEqual(len(session.payloads), 1)
        row = await tasks.get(20, 20, task_id)
        self.assertEqual((row["status"], row["completed_attempts"]), ("EXPIRED", 0))
        self.assertEqual((await tasks.attempts(20, 20, task_id))[0]["outcome"], "INTERRUPTED")

    async def test_deadline_crossed_during_result_transaction_rolls_back_found(self):
        task_id = await self.create(duration=60)
        history = tasks._history
        async def cross_deadline(db, current, actor, action, timestamp):
            await history(db, current, actor, action, timestamp)
            if action == "ATTEMPT":
                self.clock[0] += timedelta(seconds=61)
        with patch.object(tasks, "_history", side_effect=cross_deadline), \
                patch.object(volz_api, "search_flights", new_callable=AsyncMock,
                             return_value=([(volz_api.Price(40, "DZD"), "late")], "ok")):
            executor = await self.executor()
            await asyncio.wait_for(executor.controllers[task_id], 5)
        row = await tasks.get(20, 20, task_id)
        self.assertEqual((row["status"], row["completed_attempts"]), ("EXPIRED", 0))
        self.assertEqual([x["outcome"] for x in await tasks.attempts(20, 20, task_id)], ["INTERRUPTED"])
        async with db_manager.connection() as db:
            notification = await (await db.execute(
                "SELECT message FROM monitoring_notifications WHERE task_id=?", (task_id,))).fetchone()
        self.assertNotIn("ALERTE PRIX", notification[0])

    async def test_running_extension_fences_stale_revision(self):
        task_id = await self.create(duration=120)
        executor = task_executor.TaskExecutor(AsyncMock(), now=lambda: self.clock[0])
        self.addAsyncCleanup(executor.shutdown)
        await executor._claim(task_id, 20, "lease")
        attempt, started = await executor._begin_attempt(task_id, 20, "lease", 0)
        revision, deadline = await executor._start_request(task_id, 20, "lease", 0, attempt)
        await tasks.extend(20, 20, task_id, revision, 60)
        row = await tasks.get(20, 20, task_id)
        self.assertEqual(row["duration_seconds"], 180)
        self.assertEqual(datetime.fromisoformat(row["monitoring_deadline"]),
                         datetime.fromisoformat(deadline) + timedelta(seconds=60))
        with self.assertRaises(tasks.Conflict):
            await tasks.record_attempt(20, 20, task_id, revision, attempt_id=attempt, executed_at=started,
                outcome="SUCCESS", observations=[{"departure_date": "2026-07-25",
                "cabin": "ECONOMY", "outcome": "SUCCESS"}], coverage={}, _execution_token="lease")
        await executor._release(task_id, "lease")
        self.assertEqual((await tasks.get(20, 20, task_id))["completed_attempts"], 0)
        self.assertEqual((await tasks.attempts(20, 20, task_id))[0]["outcome"], "INTERRUPTED")

    async def test_live_extension_restarts_fenced_controller_with_new_deadline(self):
        task_id = await self.create(duration=120)
        entered, waiting, wake = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls = [0]
        async def wait(_):
            waiting.set()
            await wake.wait()
        async def search(*args):
            calls[0] += 1
            if calls[0] == 1:
                entered.set()
                await asyncio.Event().wait()
            return [(volz_api.Price(40, "DZD"), "extended")], "ok"
        with patch.object(volz_api, "search_flights", side_effect=search):
            executor = await self.executor(wait=wait)
            await asyncio.wait_for(entered.wait(), 5)
            original = await tasks.get(20, 20, task_id)
            await tasks.extend(20, 20, task_id, original["revision"], 120)
            await asyncio.wait_for(waiting.wait(), 5)
            extended = await tasks.get(20, 20, task_id)
            self.assertEqual(datetime.fromisoformat(extended["monitoring_deadline"]),
                             datetime.fromisoformat(original["monitoring_deadline"]) + timedelta(seconds=120))
            self.clock[0] += timedelta(seconds=61)
            wake.set()
            for _ in range(200):
                result = await tasks.get(20, 20, task_id)
                if result["status"] == "FOUND":
                    break
                await asyncio.sleep(.01)
        self.assertEqual((result["status"], result["completed_attempts"]), ("FOUND", 1))
        self.assertEqual([x["outcome"] for x in await tasks.attempts(20, 20, task_id)], ["INTERRUPTED", "FOUND"])
        self.assertEqual(calls[0], 2)

    async def test_concurrent_extensions_do_not_double_apply(self):
        task_id = await self.create(duration=120, launch=False)
        results = await asyncio.gather(tasks.extend(20, 20, task_id, 0, 60),
                                       tasks.extend(20, 20, task_id, 0, 60), return_exceptions=True)
        self.assertEqual(sum(result is None for result in results), 1)
        self.assertEqual(sum(isinstance(result, tasks.Conflict) for result in results), 1)
        row = await tasks.get(20, 20, task_id)
        self.assertEqual((row["duration_seconds"], row["revision"]), (180, 1))
        self.assertIsNone(row["monitoring_deadline"])

    async def test_cancelled_write_releases_lock_and_rolls_back(self):
        task_id = await self.create(duration=120, launch=False)
        entered = asyncio.Event()
        async def writer():
            async with db_manager.connection() as db:
                await db.execute("BEGIN IMMEDIATE")
                await db.execute("UPDATE monitoring_tasks SET max_price=1 WHERE task_id=?", (task_id,))
                entered.set()
                await asyncio.Event().wait()
        worker = asyncio.create_task(writer())
        await asyncio.wait_for(entered.wait(), 5)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        async def second_writer():
            async with db_manager.connection() as db:
                await db.execute("BEGIN IMMEDIATE")
                value = (await (await db.execute(
                    "SELECT max_price FROM monitoring_tasks WHERE task_id=?", (task_id,))).fetchone())[0]
                await db.commit()
                return value
        self.assertEqual(await asyncio.wait_for(second_writer(), 5), 50)

    async def test_v8_migration_preserves_data_and_uses_conservative_start_evidence(self):
        running = await self.create("running", duration=300)
        observation = [{"departure_date": "2026-07-25", "cabin": "ECONOMY", "outcome": "SUCCESS",
                        "lowest_price": 75, "currency": "DZD", "flight": {"message": "historic"}}]
        actual_start = self.clock[0] + timedelta(seconds=10)
        await tasks.record_attempt(20, 20, running, 0, attempt_id="historical", executed_at=actual_start,
                                   outcome="SUCCESS", observations=observation, coverage={"complete": True})
        fallback = await self.create("fallback", duration=120)
        missing = await self.create("missing", duration=120)
        never = await self.create("never", duration=120, launch=False)
        terminal = await self.create("terminal", duration=120, launch=False)
        await tasks.transition(20, 20, terminal, 0, "CANCELLED", reason="done")
        inflight = await self.create("inflight", duration=180)
        executor = task_executor.TaskExecutor(AsyncMock(), now=lambda: self.clock[0])
        self.addAsyncCleanup(executor.shutdown)
        await executor._claim(inflight, 20, "legacy-lease")
        await executor._begin_attempt(inflight, 20, "legacy-lease", 0)
        early = self.clock[0] - timedelta(hours=1)
        earlier = self.clock[0] - timedelta(hours=2)
        async with db_manager.connection() as db:
            await db.execute("UPDATE monitoring_tasks SET started_at=? WHERE task_id=?", (tasks._stamp(early), fallback))
            await db.execute("UPDATE monitoring_tasks SET started_at=NULL,created_at=? WHERE task_id=?",
                             (tasks._stamp(earlier), missing))
            await db.execute("UPDATE monitoring_execution SET attempt_started_at=? WHERE task_id=?",
                             (tasks._stamp(self.clock[0] - timedelta(seconds=5)), inflight))
            await db.commit()
        history_before = await tasks.history(20, 20, running)
        attempts_before = await tasks.attempts(20, 20, running)
        await self.downgrade_fixture_to_v8()
        async with db_manager.connection() as db:
            await db.execute("CREATE INDEX custom_monitor_created_idx ON monitoring_tasks(created_at)")
            await db.execute("""CREATE TRIGGER custom_monitor_update AFTER UPDATE ON monitoring_tasks
                BEGIN SELECT 1; END""")
            await db.commit()
        await db_manager.init_db()
        await db_manager.init_db()
        migrated = await tasks.get(20, 20, running)
        self.assertEqual((migrated["duration_seconds"], migrated["completed_attempts"]), (300, 1))
        self.assertEqual(datetime.fromisoformat(migrated["first_execution_started_at"]), actual_start)
        self.assertEqual(datetime.fromisoformat(migrated["monitoring_deadline"]), actual_start + timedelta(seconds=300))
        self.assertEqual(datetime.fromisoformat((await tasks.get(20, 20, fallback))["first_execution_started_at"]), early)
        self.assertEqual(datetime.fromisoformat((await tasks.get(20, 20, missing))["first_execution_started_at"]), earlier)
        self.assertEqual(datetime.fromisoformat((await tasks.get(20, 20, inflight))["first_execution_started_at"]),
                         self.clock[0] - timedelta(seconds=5))
        self.assertIsNone((await tasks.get(20, 20, never))["monitoring_deadline"])
        self.assertEqual((await tasks.get(20, 20, terminal))["status"], "CANCELLED")
        self.assertEqual(await tasks.history(20, 20, running), history_before)
        self.assertEqual(await tasks.attempts(20, 20, running), attempts_before)
        self.assertEqual(await tasks.expire_due(self.clock[0], task_id=fallback), 1)
        self.assertEqual((await tasks.get(20, 20, fallback))["status"], "EXPIRED")
        async with db_manager.connection() as db:
            self.assertEqual((await (await db.execute("PRAGMA user_version")).fetchone())[0], 9)
            self.assertEqual(await (await db.execute("PRAGMA foreign_key_check")).fetchall(), [])
            extras = await (await db.execute("""SELECT name FROM sqlite_master
                WHERE name IN ('custom_monitor_created_idx','custom_monitor_update')""")).fetchall()
            self.assertEqual({row[0] for row in extras}, {"custom_monitor_created_idx", "custom_monitor_update"})
            await db.execute("UPDATE monitoring_tasks SET completed_attempts=6 WHERE task_id=?", (running,))
            await db.commit()
        self.assertEqual((await tasks.get(20, 20, running))["completed_attempts"], 6)
        backups = list((self.root / "backend" / "backups").glob("volz-before-v9-*.db"))
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as backup:
            self.assertEqual(backup.execute("PRAGMA user_version").fetchone()[0], 8)
            self.assertEqual(backup.execute("SELECT count(*) FROM monitoring_observations").fetchone()[0], 1)

    async def test_v8_oversized_legacy_duration_is_conservatively_capped(self):
        task_id = await self.create("oversized", duration=60)
        async with db_manager.connection() as db:
            await db.execute("""UPDATE monitoring_tasks SET max_attempts=?,interval_seconds=?,started_at=?
                WHERE task_id=?""", (9223372036854775807, 9223372036854775807, tasks._stamp(self.clock[0]), task_id))
            await db.commit()
        await self.downgrade_fixture_to_v8()
        await db_manager.init_db()
        row = await tasks.get(20, 20, task_id)
        self.assertEqual(row["duration_seconds"], tasks.MAX_DURATION_SECONDS)
        self.assertEqual(datetime.fromisoformat(row["monitoring_deadline"]), datetime.max.replace(tzinfo=timezone.utc))
        self.assertEqual((await users.get_user(20))["max_attempts"], 100)

    async def test_v8_migration_rolls_back_on_invalid_foreign_keys(self):
        task_id = await self.create("preserved", duration=120, launch=False)
        await self.downgrade_fixture_to_v8()
        async with db_manager.connection() as db:
            await db.execute("PRAGMA foreign_keys=OFF")
            await db.execute("""INSERT INTO monitoring_task_history
                (task_id,revision,action,actor_id,recorded_at,snapshot) VALUES(?,0,'BAD',20,?,'{}')""",
                ("f" * 32, tasks._stamp(self.clock[0])))
            await db.commit()
        with self.assertRaises(RuntimeError):
            await db_manager.init_db()
        async with db_manager.connection() as db:
            self.assertEqual((await (await db.execute("PRAGMA user_version")).fetchone())[0], 8)
            self.assertEqual((await (await db.execute(
                "SELECT count(*) FROM monitoring_tasks WHERE task_id=?", (task_id,))).fetchone())[0], 1)
            self.assertIsNone(await (await db.execute(
                "SELECT name FROM sqlite_master WHERE name='monitoring_tasks_v9'")).fetchone())
            self.assertEqual((await (await db.execute(
                "SELECT count(*) FROM monitoring_task_history WHERE task_id=?", ("f" * 32,))).fetchone())[0], 1)
