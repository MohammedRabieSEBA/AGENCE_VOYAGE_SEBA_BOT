"""Offline execution and recovery checks against isolated SQLite databases."""
import asyncio
import sqlite3
import unittest
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from backend.database import db_manager
from backend.services import date_search, dates, profiles, task_executor, tasks, users, volz_api
import test_workflow


class ExecutorTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_workflow.WorkflowTests.asyncSetUp

    async def executor(self, sender=None, *, now=None, wait=None):
        if now is None and wait is None:
            offset = [timedelta()]
            now = lambda: tasks.utc_now() + offset[0]
            async def wait(seconds):
                offset[0] += timedelta(seconds=seconds)
                await asyncio.sleep(0)
        executor = task_executor.TaskExecutor(sender or AsyncMock(), notification_delay=0, now=now, wait=wait)
        self.addAsyncCleanup(executor.shutdown)
        await executor.start()
        return executor

    async def create(self, key="request", *, attempts=1, launch=True, payload=None):
        if payload is None:
            payload = {"trip_type": "OW", "adults": 1,
                       "cabin_selection": {"mode": "SELECTED", "classes": ["ECONOMY", "FIRST"]},
                       "destinations": [{"origin": "ALG", "destination": "CDG",
                                         "departure_date": "2026-07-25"}]}
        if (await db_manager.get_profile("P", 20))[0] is None:
            await profiles.create(20, 20, "P", payload, "AH")
        return await tasks.create_from_profile(20, 20, "P", request_key=key,
            max_attempts=attempts, interval_seconds=60, max_price=50,
            time_range=("08:00", "22:00"), _launch=launch)

    async def wait_controller(self, executor, task_id):
        worker = executor.controllers.get(task_id)
        if worker:
            await asyncio.wait_for(asyncio.shield(worker), 5)

    async def wait_notification(self, executor, task_id):
        worker = executor.notifications.get(task_id)
        if worker:
            await asyncio.wait_for(asyncio.shield(worker), 5)

    async def test_found_committed_before_notification_and_stops_combinations(self):
        task_id = await self.create()
        observed = []
        async def send(owner, text):
            row = await tasks.get(owner, owner, task_id)
            observed.append(row["status"])
        executor = await self.executor(send)
        service = AsyncMock(return_value=([(volz_api.Price(40, "DZD"), "Offer details")], "ok"))
        with patch.object(volz_api, "search_flights", service):
            await self.wait_controller(executor, task_id)
            await self.wait_notification(executor, task_id)
        self.assertEqual(service.await_count, 1)
        self.assertEqual(observed, ["FOUND"] * 6)
        task = await tasks.get(20, 20, task_id)
        self.assertEqual((task["status"], task["completed_attempts"]), ("FOUND", 1))
        cycle = (await tasks.attempts(20, 20, task_id))[0]
        self.assertEqual(cycle["outcome"], "FOUND")
        self.assertEqual(cycle["observations"][0]["flight"], {"message": "Offer details"})
        async with db_manager.connection() as db:
            row = await (await db.execute("SELECT state,next_part FROM monitoring_notifications")).fetchone()
            self.assertEqual(tuple(row), ("DELIVERED", 6))

    async def test_failed_combinations_are_not_treated_as_empty_results(self):
        task_id = await self.create()
        sender = AsyncMock()
        executor = await self.executor(sender)
        service = AsyncMock(side_effect=[volz_api.SearchError(), (None, "empty")])
        with patch.object(volz_api, "search_flights", service):
            await self.wait_controller(executor, task_id)
            await self.wait_notification(executor, task_id)
        self.assertEqual(service.await_count, 2)
        self.assertIn("incomplète", sender.await_args.args[1])
        cycle = (await tasks.attempts(20, 20, task_id))[0]
        self.assertEqual(cycle["outcome"], "PARTIAL")
        self.assertEqual([o["outcome"] for o in cycle["observations"]], ["FAILED", "SUCCESS"])
        self.assertEqual((await tasks.get(20, 20, task_id))["status"], "EXPIRED")

    async def test_observations_preserve_lowest_price_per_currency_and_coverage(self):
        task_id = await self.create()
        offers = [(volz_api.Price(100, "DZD"), "DZD higher"),
                  (volz_api.Price(90, "DZD"), "DZD lowest"),
                  (volz_api.Price(1, "EUR"), "EUR offer")]
        with patch.object(volz_api, "search_flights", new_callable=AsyncMock, return_value=(offers, "ok")):
            executor = await self.executor()
            await self.wait_controller(executor, task_id)
        cycle = (await tasks.attempts(20, 20, task_id))[0]
        self.assertEqual(cycle["outcome"], "SUCCESS")
        self.assertEqual(cycle["coverage"]["total"], 2)
        self.assertEqual(len(cycle["coverage"]["combinations"]), 2)
        self.assertEqual([(o["cabin"], o["currency"], o["lowest_price"]) for o in cycle["observations"]],
                         [("ECONOMY", "DZD", 90), ("ECONOMY", "EUR", 1),
                          ("FIRST", "DZD", 90), ("FIRST", "EUR", 1)])
        self.assertEqual(cycle["observations"][0]["flight"]["message"], "DZD lowest")
        self.assertEqual((await tasks.get(20, 20, task_id))["status"], "EXPIRED")

    async def test_recovery_ignores_created_paused_queued_and_terminal(self):
        created = await self.create("created", launch=False)
        paused = await self.create("paused", launch=False)
        queued = await self.create("queued", launch=False)
        cancelled = await self.create("cancelled", launch=False)
        running = await self.create("running")
        await tasks.transition(20, 20, paused, 0, "PAUSED")
        await tasks.transition(20, 20, queued, 0, "QUEUED")
        await tasks.transition(20, 20, cancelled, 0, "CANCELLED", reason="cancelled")
        service = AsyncMock(return_value=(None, "empty"))
        with patch.object(volz_api, "search_flights", service):
            executor = await self.executor()
            await self.wait_controller(executor, running)
        self.assertEqual(service.await_count, 2)
        for task_id, status in ((created, "CREATED"), (paused, "PAUSED"), (queued, "QUEUED"), (cancelled, "CANCELLED")):
            self.assertEqual((await tasks.get(20, 20, task_id))["status"], status)

    async def test_recovery_never_starts_any_terminal_state(self):
        terminal = {}
        for state in ("CANCELLED", "FAILED", "EXPIRED"):
            task_id = await self.create(state, launch=False)
            await tasks.transition(20, 20, task_id, 0, state, reason="test terminal")
            terminal[state] = task_id
        completed = await self.create("COMPLETED", launch=False)
        await tasks.transition(20, 20, completed, 0, "RUNNING")
        await tasks.transition(20, 20, completed, 1, "COMPLETED", reason="complete")
        terminal["COMPLETED"] = completed
        found = await self.create("FOUND")
        await tasks.record_attempt(20, 20, found, 0, attempt_id="found", executed_at=tasks.utc_now(),
            outcome="FOUND", coverage={}, observations=[{"departure_date": "2026-07-25",
            "cabin": "ECONOMY", "outcome": "SUCCESS", "lowest_price": 40,
            "currency": "DZD", "flight": {"message": "offer"}}])
        terminal["FOUND"] = found
        with patch.object(volz_api, "search_flights", new_callable=AsyncMock) as service:
            executor = await self.executor()
            self.assertEqual(executor.controllers, {})
        service.assert_not_awaited()
        for state, task_id in terminal.items():
            self.assertEqual((await tasks.get(20, 20, task_id))["status"], state)

    async def test_pause_fences_active_attempt_and_resume_uses_persisted_task(self):
        task_id = await self.create(attempts=3)
        entered = asyncio.Event()
        offset = [timedelta()]
        requests = []
        async def search(*args):
            requests.append(args)
            if len(requests) == 1:
                entered.set()
                await asyncio.Event().wait()
            return [(volz_api.Price(40, "DZD"), "resumed offer")], "ok"
        with patch.object(volz_api, "search_flights", side_effect=search):
            executor = await self.executor(now=lambda: tasks.utc_now() + offset[0])
            await asyncio.wait_for(entered.wait(), 5)
            current = await tasks.get(20, 20, task_id)
            deadline = current["monitoring_deadline"]
            await tasks.transition(20, 20, task_id, current["revision"], "PAUSED")
            await asyncio.sleep(0)
            self.assertEqual((await tasks.get(20, 20, task_id))["status"], "PAUSED")
            self.assertEqual([a["outcome"] for a in await tasks.attempts(20, 20, task_id)], ["INTERRUPTED"])
            self.assertIsNotNone((await tasks.get(20, 20, task_id))["next_eligible_at"])
            offset[0] += timedelta(seconds=61)
            paused = await tasks.get(20, 20, task_id)
            self.assertEqual(paused["monitoring_deadline"], deadline)
            await tasks.transition(20, 20, task_id, paused["revision"], "RUNNING")
            for _ in range(100):
                if (await tasks.get(20, 20, task_id))["status"] == "FOUND":
                    break
                await asyncio.sleep(0.01)
        self.assertEqual((await tasks.get(20, 20, task_id))["completed_attempts"], 1)
        self.assertEqual([a["outcome"] for a in await tasks.attempts(20, 20, task_id)], ["INTERRUPTED", "FOUND"])
        self.assertEqual(len(requests), 2)

    async def test_revocation_cancels_running_intent_and_prevents_notification(self):
        task_id = await self.create()
        entered = asyncio.Event()
        async def search(*args):
            entered.set()
            await asyncio.Event().wait()
        sender = AsyncMock()
        with patch.object(volz_api, "search_flights", side_effect=search):
            executor = await self.executor(sender)
            await asyncio.wait_for(entered.wait(), 5)
            await users.change_status(20, 1, "SUSPENDED")
            await asyncio.sleep(0)
            async with db_manager.connection() as db:
                row = await (await db.execute(
                    "SELECT status,reason,completed_attempts FROM monitoring_tasks WHERE task_id=?", (task_id,))).fetchone()
            self.assertEqual(tuple(row), ("CANCELLED", "Authorization revoked", 0))
            sender.assert_not_awaited()

    async def test_stale_lease_cannot_commit_and_interruption_is_recorded(self):
        task_id = await self.create()
        executor = task_executor.TaskExecutor(AsyncMock())
        self.addAsyncCleanup(executor.shutdown)
        self.assertEqual(await executor._claim(task_id, 20, "old"), "claimed")
        attempt, started = await executor._begin_attempt(task_id, 20, "old", 0)
        async with db_manager.connection() as db:
            await db.execute("UPDATE monitoring_execution SET lease_until=? WHERE task_id=?",
                             (tasks._stamp(tasks.utc_now() - timedelta(seconds=1)), task_id))
            await db.commit()
        self.assertEqual(await executor._claim(task_id, 20, "new"), "claimed")
        with self.assertRaises(tasks.Conflict):
            await tasks.record_attempt(20, 20, task_id, 0, attempt_id="stale-result", executed_at=started,
                outcome="SUCCESS", observations=[], coverage={}, _execution_token="old")
        with self.assertRaises(tasks.DuplicateAttempt):
            await tasks.record_attempt(20, 20, task_id, 0, attempt_id=attempt, executed_at=started,
                outcome="SUCCESS", observations=[], coverage={}, _execution_token="old")
        self.assertEqual([a["outcome"] for a in await tasks.attempts(20, 20, task_id)], ["INTERRUPTED"])
        self.assertEqual((await tasks.get(20, 20, task_id))["completed_attempts"], 0)

    async def test_shutdown_preserves_running_state_and_records_interruption(self):
        task_id = await self.create(attempts=3)
        entered = asyncio.Event()
        async def search(*args):
            entered.set()
            await asyncio.Event().wait()
        with patch.object(volz_api, "search_flights", side_effect=search):
            first = await self.executor()
            await asyncio.wait_for(entered.wait(), 5)
            await first.shutdown()
        row = await tasks.get(20, 20, task_id)
        self.assertEqual((row["status"], row["completed_attempts"]), ("RUNNING", 0))
        self.assertEqual((await tasks.attempts(20, 20, task_id))[0]["outcome"], "INTERRUPTED")
        with patch.object(volz_api, "search_flights", new_callable=AsyncMock,
                          return_value=([(volz_api.Price(40, "DZD"), "recovered")], "ok")) as service:
            second = await self.executor(now=lambda: tasks.utc_now() + timedelta(seconds=61))
            await self.wait_controller(second, task_id)
        self.assertEqual(service.await_count, 1)
        self.assertEqual((await tasks.get(20, 20, task_id))["status"], "FOUND")

    async def test_v7_migration_backup_preserves_task(self):
        task_id = await self.create(launch=False)
        async with db_manager.connection() as db:
            await db.execute("DROP TABLE monitoring_notifications")
            await db.execute("DROP TABLE monitoring_execution")
            await db.execute("PRAGMA user_version=7")
            await db.commit()
        await db_manager.init_db()
        await db_manager.init_db()
        self.assertEqual((await tasks.get(20, 20, task_id))["status"], "CREATED")
        backups = list((self.root / "backend" / "backups").glob("volz-before-v8-*.db"))
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 7)
            self.assertEqual(db.execute("SELECT count(*) FROM monitoring_tasks").fetchone()[0], 1)

    async def test_cancellation_during_database_open_closes_worker_connection(self):
        entered, release = asyncio.Event(), asyncio.Event()
        class DelayedConnection:
            def __init__(self):
                self.rollback = AsyncMock()
                self.close = AsyncMock()

            def __await__(self):
                async def open_connection():
                    entered.set()
                    await release.wait()
                    return self
                return open_connection().__await__()

        connection = DelayedConnection()
        async def open_and_use():
            async with db_manager.connection():
                self.fail("A cancelled opening should not yield a connection")

        with patch.object(db_manager.aiosqlite, "connect", return_value=connection):
            worker = asyncio.create_task(open_and_use())
            await asyncio.wait_for(entered.wait(), 5)
            worker.cancel()
            await asyncio.sleep(0)
            worker.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await worker
        connection.close.assert_awaited_once()
        connection.rollback.assert_awaited_once()

    async def test_recovery_reissues_process_local_execution_proof(self):
        task_id = await self.create()
        with patch.object(date_search, "_SIGNING_KEY", b"new-process-signing-key"), \
                patch.object(volz_api, "search_flights", new_callable=AsyncMock, return_value=(None, "empty")) as service:
            executor = await self.executor()
            await self.wait_controller(executor, task_id)
        self.assertEqual(service.await_count, 2)
        self.assertEqual((await tasks.get(20, 20, task_id))["status"], "EXPIRED")

    async def test_reconciliation_recovers_committed_intent_without_a_launch_callback(self):
        reached = asyncio.Event()
        async def search(*args):
            reached.set()
            return [(volz_api.Price(40, "DZD"), "reconciled")], "ok"
        executor = task_executor.TaskExecutor(AsyncMock(), scan_interval=.05, notification_delay=0)
        self.addAsyncCleanup(executor.shutdown)
        with patch.object(volz_api, "search_flights", side_effect=search) as service:
            await executor.start()
            task_id = await self.create()
            await asyncio.wait_for(reached.wait(), 5)
            await self.wait_controller(executor, task_id)
            await self.wait_notification(executor, task_id)
            await executor.shutdown()
        self.assertEqual(service.await_count, 1)
        self.assertEqual((await tasks.get(20, 20, task_id))["status"], "FOUND")
        self.assertIsNone(executor.reconciler)

    async def test_shared_startup_recovers_and_shutdown_leaves_running_intent(self):
        from backend import main
        from backend.bots.user_bot import bot

        task_id = await self.create()
        entered = asyncio.Event()
        async def search(*args):
            entered.set()
            await asyncio.Event().wait()
        async def polling(*args, **kwargs):
            await asyncio.wait_for(entered.wait(), 5)
        instance = SimpleNamespace(session=SimpleNamespace(close=AsyncMock()), send_message=AsyncMock())
        with patch("aiogram.Bot", return_value=instance), \
                patch.object(bot, "bot", None), patch.object(bot, "monitor_executor", None), \
                patch.object(bot.dp, "start_polling", side_effect=polling), \
                patch.object(bot.dp, "stop_polling", new_callable=AsyncMock), \
                patch.object(volz_api, "search_flights", side_effect=search) as service:
            await main.run_bots("offline-token", "", ())
        instance.session.close.assert_awaited_once()
        self.assertEqual(service.await_count, 1)
        row = await tasks.get(20, 20, task_id)
        self.assertEqual((row["status"], row["completed_attempts"]), ("RUNNING", 0))
        self.assertEqual((await tasks.attempts(20, 20, task_id))[0]["outcome"], "INTERRUPTED")

    async def test_expired_on_recovery_never_contacts_volz(self):
        task_id = await self.create()
        sender = AsyncMock()
        with patch.object(dates, "today", return_value=date(2026, 7, 26)), \
                patch.object(volz_api, "search_flights", new_callable=AsyncMock) as service:
            executor = await self.executor(sender)
            await self.wait_controller(executor, task_id)
            await self.wait_notification(executor, task_id)
        service.assert_not_awaited()
        row = await tasks.get(20, 20, task_id)
        self.assertEqual((row["status"], row["completed_attempts"]), ("EXPIRED", 0))
        self.assertIn("expirées", sender.await_args.args[1])

    async def test_expiration_during_request_stops_and_persists_coverage(self):
        task_id = await self.create()
        day = [date(2026, 7, 25)]
        async def search(*args):
            day[0] = date(2026, 7, 26)
            return None, "empty"
        with patch.object(dates, "today", side_effect=lambda: day[0]), \
                patch.object(volz_api, "search_flights", side_effect=search) as service:
            executor = await self.executor()
            await self.wait_controller(executor, task_id)
        self.assertEqual(service.await_count, 1)
        self.assertEqual((await tasks.get(20, 20, task_id))["status"], "EXPIRED")
        cycle = (await tasks.attempts(20, 20, task_id))[0]
        self.assertEqual(cycle["outcome"], "PARTIAL")
        self.assertEqual([o["outcome"] for o in cycle["observations"]], ["SKIPPED", "SKIPPED"])

    async def test_expiration_between_search_and_commit_is_terminal_and_notified(self):
        task_id = await self.create(attempts=2)
        day = [date(2026, 7, 25)]
        original = tasks.record_attempt
        async def commit_after_midnight(*args, **kwargs):
            day[0] = date(2026, 7, 26)
            return await original(*args, **kwargs)
        sender = AsyncMock()
        with patch.object(dates, "today", side_effect=lambda: day[0]), \
                patch.object(tasks, "record_attempt", side_effect=commit_after_midnight), \
                patch.object(volz_api, "search_flights", new_callable=AsyncMock, return_value=(None, "empty")) as service:
            executor = await self.executor(sender)
            await self.wait_controller(executor, task_id)
            await self.wait_notification(executor, task_id)
        self.assertEqual(service.await_count, 2)
        row = await tasks.get(20, 20, task_id)
        self.assertEqual((row["status"], row["completed_attempts"]), ("EXPIRED", 1))
        self.assertIn("expirées", sender.await_args.args[1])

    async def test_permission_reduction_during_request_rejects_result(self):
        task_id = await self.create(attempts=2)
        entered, release = asyncio.Event(), asyncio.Event()
        async def search(*args):
            entered.set()
            await release.wait()
            return [(volz_api.Price(40, "DZD"), "obsolete offer")], "ok"
        sender = AsyncMock()
        with patch.object(volz_api, "search_flights", side_effect=search):
            executor = await self.executor(sender)
            await asyncio.wait_for(entered.wait(), 5)
            user = await users.get_user(20)
            await users.update_field(20, 1, "max_attempts", 1, users.snapshot(user))
            release.set()
            for _ in range(200):
                row = await tasks.get(20, 20, task_id)
                if row["status"] != "RUNNING":
                    break
                await asyncio.sleep(.01)
        self.assertEqual((row["status"], row["completed_attempts"]), ("FAILED", 0))
        self.assertNotEqual(row["reason"], "Qualifying offer")
        self.assertEqual([a["outcome"] for a in await tasks.attempts(20, 20, task_id)], ["INTERRUPTED"])

    async def test_restart_respects_deadline_and_downtime_does_not_catch_up(self):
        clock = [datetime(2026, 1, 3, 10, tzinfo=timezone.utc)]
        waiting, wake = asyncio.Event(), asyncio.Event()
        async def wait(_):
            waiting.set()
            await wake.wait()
        with patch.object(tasks, "utc_now", side_effect=lambda: clock[0]):
            task_id = await self.create(attempts=2)
            service = AsyncMock(return_value=(None, "empty"))
            with patch.object(volz_api, "search_flights", service):
                first = await self.executor(now=lambda: clock[0], wait=wait)
                await asyncio.wait_for(waiting.wait(), 5)
                row = await tasks.get(20, 20, task_id)
                self.assertEqual(row["completed_attempts"], 1)
                self.assertEqual(datetime.fromisoformat(row["next_eligible_at"]), clock[0] + timedelta(seconds=60))
                await first.shutdown()
                waiting.clear()
                second = await self.executor(now=lambda: clock[0], wait=wait)
                await asyncio.wait_for(waiting.wait(), 5)
                self.assertEqual(service.await_count, 2)
                clock[0] += timedelta(days=5)
                wake.set()
                await self.wait_controller(second, task_id)
            row = await tasks.get(20, 20, task_id)
            self.assertEqual((row["status"], row["completed_attempts"]), ("EXPIRED", 1))
            self.assertEqual(service.await_count, 2)

    async def test_backward_clock_change_does_not_start_an_early_attempt(self):
        start = datetime(2026, 1, 3, 10, tzinfo=timezone.utc)
        clock = [start]
        waiting, wake = asyncio.Queue(), asyncio.Queue()
        async def wait(seconds):
            await waiting.put(seconds)
            await wake.get()
        with patch.object(tasks, "utc_now", side_effect=lambda: clock[0]):
            task_id = await self.create(attempts=2)
            with patch.object(volz_api, "search_flights", new_callable=AsyncMock, return_value=(None, "empty")) as service:
                executor = await self.executor(now=lambda: clock[0], wait=wait)
                await asyncio.wait_for(waiting.get(), 5)
                clock[0] = start - timedelta(hours=1)
                await wake.put(None)
                await asyncio.wait_for(waiting.get(), 5)
                self.assertEqual(service.await_count, 2)
                clock[0] = start + timedelta(seconds=61)
                await wake.put(None)
                await asyncio.wait_for(waiting.get(), 5)
                self.assertEqual(service.await_count, 4)
                clock[0] = start + timedelta(seconds=121)
                await wake.put(None)
                await self.wait_controller(executor, task_id)
                self.assertEqual(service.await_count, 4)
            self.assertEqual((await tasks.get(20, 20, task_id))["completed_attempts"], 2)

    async def test_heartbeat_expiry_restarts_a_running_controller(self):
        clock = [datetime(2026, 1, 3, 10, tzinfo=timezone.utc)]
        waiting = asyncio.Event()
        async def wait(_):
            waiting.set()
            await asyncio.Event().wait()
        with patch.object(tasks, "utc_now", side_effect=lambda: clock[0]), \
                patch.object(task_executor, "LEASE_SECONDS", 1.5):
            task_id = await self.create(attempts=5)
            with patch.object(volz_api, "search_flights", new_callable=AsyncMock, return_value=(None, "empty")) as service:
                executor = await self.executor(now=lambda: clock[0], wait=wait)
                await asyncio.wait_for(waiting.wait(), 5)
                clock[0] += timedelta(seconds=121)
                for _ in range(300):
                    row = await tasks.get(20, 20, task_id)
                    if row["completed_attempts"] == 2:
                        break
                    await asyncio.sleep(.01)
                self.assertEqual((row["status"], row["completed_attempts"]), ("RUNNING", 2))
                self.assertEqual(service.await_count, 4)

    async def test_notification_failure_recovers_without_repeating_search(self):
        task_id = await self.create()
        failed = asyncio.Event()
        async def broken(owner, text):
            failed.set()
            raise RuntimeError("simulated Telegram failure")
        service = AsyncMock(return_value=([(volz_api.Price(40, "DZD"), "committed offer")], "ok"))
        with patch.object(volz_api, "search_flights", service):
            first = await self.executor(broken)
            await self.wait_controller(first, task_id)
            await asyncio.wait_for(failed.wait(), 5)
            # Wait for the failed delivery to be durably acknowledged.
            for _ in range(100):
                async with db_manager.connection() as db:
                    row = await (await db.execute(
                        "SELECT state,attempts FROM monitoring_notifications WHERE task_id=?", (task_id,))).fetchone()
                if row[1]:
                    break
                await asyncio.sleep(.01)
            self.assertEqual(tuple(row), ("PENDING", 1))
            await first.shutdown()
            async with db_manager.connection() as db:
                await db.execute("UPDATE monitoring_notifications SET next_attempt_at=? WHERE task_id=?",
                                 (tasks._stamp(tasks.utc_now() - timedelta(seconds=1)), task_id))
                await db.commit()
            sender = AsyncMock()
            second = await self.executor(sender)
            await self.wait_notification(second, task_id)
        self.assertEqual(service.await_count, 1)
        self.assertEqual(sender.await_count, 6)
        self.assertIn("committed offer", sender.await_args_list[0].args[1])
        self.assertEqual((await tasks.get(20, 20, task_id))["status"], "FOUND")
        async with db_manager.connection() as db:
            row = await (await db.execute("SELECT state FROM monitoring_notifications WHERE task_id=?", (task_id,))).fetchone()
        self.assertEqual(row[0], "DELIVERED")

    async def test_two_controllers_cannot_own_same_running_task(self):
        task_id = await self.create()
        entered = asyncio.Event()
        async def search(*args):
            entered.set()
            await asyncio.Event().wait()
        with patch.object(volz_api, "search_flights", side_effect=search) as service:
            first = await self.executor()
            await asyncio.wait_for(entered.wait(), 5)
            second = await self.executor()
            self.assertEqual(await second._claim(task_id, 20, "another-controller"), "busy")
            self.assertEqual(service.await_count, 1)
            await second.shutdown()
            await first.shutdown()
        self.assertEqual((await tasks.get(20, 20, task_id))["completed_attempts"], 0)

    async def test_cancel_racing_with_result_fences_old_controller(self):
        task_id = await self.create()
        executor = task_executor.TaskExecutor(AsyncMock())
        self.addAsyncCleanup(executor.shutdown)
        self.assertEqual(await executor._claim(task_id, 20, "worker"), "claimed")
        attempt, started = await executor._begin_attempt(task_id, 20, "worker", 0)
        await tasks.transition(20, 20, task_id, 0, "CANCELLED", reason="User cancelled")
        with self.assertRaises((tasks.Conflict, tasks.DuplicateAttempt, tasks.IllegalTransition)):
            await tasks.record_attempt(20, 20, task_id, 0, attempt_id=attempt, executed_at=started,
                outcome="SUCCESS", observations=[], coverage={}, _execution_token="worker")
        row = await tasks.get(20, 20, task_id)
        self.assertEqual((row["status"], row["completed_attempts"]), ("CANCELLED", 0))
        self.assertEqual([a["outcome"] for a in await tasks.attempts(20, 20, task_id)], ["INTERRUPTED"])

    async def test_database_failure_does_not_commit_partial_attempt(self):
        task_id = await self.create()
        async with db_manager.connection() as db:
            await db.execute("""CREATE TRIGGER executor_observation_failure BEFORE INSERT ON monitoring_observations
                BEGIN SELECT RAISE(ABORT, 'injected'); END""")
            await db.commit()
        with patch.object(volz_api, "search_flights", new_callable=AsyncMock, return_value=(None, "empty")):
            executor = await self.executor()
            await self.wait_controller(executor, task_id)
        row = await tasks.get(20, 20, task_id)
        self.assertEqual((row["status"], row["completed_attempts"]), ("FAILED", 0))
        self.assertEqual(row["reason"], "Database integrity failure")
        self.assertEqual([a["outcome"] for a in await tasks.attempts(20, 20, task_id)], ["INTERRUPTED"])

    async def test_temporary_database_failure_retries_without_double_counting(self):
        task_id = await self.create(attempts=3)
        offset = [timedelta()]
        async def wait(seconds):
            offset[0] += timedelta(seconds=seconds)
            await asyncio.sleep(0)
        retry_wait = AsyncMock()
        executor = task_executor.TaskExecutor(AsyncMock(), now=lambda: tasks.utc_now() + offset[0],
                                              wait=wait, retry_wait=retry_wait, notification_delay=0)
        self.addAsyncCleanup(executor.shutdown)
        original = tasks.record_attempt
        failures = [0]
        async def fail_once(*args, **kwargs):
            if not failures[0]:
                failures[0] += 1
                raise sqlite3.OperationalError("simulated temporary failure")
            return await original(*args, **kwargs)
        searches = [0]
        async def service_result(*args):
            searches[0] += 1
            return ([(volz_api.Price(40, "DZD"), "recovered")], "ok") if searches[0] == 3 else (None, "empty")
        with patch.object(tasks, "record_attempt", side_effect=fail_once), \
                patch.object(volz_api, "search_flights", side_effect=service_result) as service:
            await executor.start()
            for _ in range(300):
                row = await tasks.get(20, 20, task_id)
                if row["status"] == "FOUND":
                    break
                await asyncio.sleep(.01)
            await self.wait_controller(executor, task_id)
            await self.wait_notification(executor, task_id)
            await executor.shutdown()
        self.assertEqual((row["status"], row["completed_attempts"]), ("FOUND", 1))
        self.assertEqual([a["outcome"] for a in await tasks.attempts(20, 20, task_id)],
                         ["INTERRUPTED", "FOUND"])
        self.assertEqual(service.await_count, 3)
        self.assertEqual(retry_wait.await_count, 1)

    async def test_database_retries_are_bounded(self):
        task_id = await self.create()
        retry_wait = AsyncMock()
        executor = task_executor.TaskExecutor(AsyncMock(), retry_wait=retry_wait)
        self.addAsyncCleanup(executor.shutdown)
        with patch.object(executor, "_claim", new_callable=AsyncMock,
                          side_effect=sqlite3.OperationalError("unavailable")) as claim, \
                patch.object(volz_api, "search_flights", new_callable=AsyncMock) as service:
            await executor.start()
            for _ in range(300):
                if executor.db_failures.get(task_id) == 4:
                    break
                await asyncio.sleep(.01)
            await asyncio.sleep(0)
        self.assertEqual(claim.await_count, 4)
        self.assertEqual(retry_wait.await_count, 3)
        service.assert_not_awaited()
        self.assertEqual((await tasks.get(20, 20, task_id))["status"], "RUNNING")

    async def test_ambiguous_commit_recovers_outbox_without_repeating_search(self):
        task_id = await self.create()
        delivered = asyncio.Event()
        sent = []
        async def sender(owner, text):
            sent.append(text)
            delivered.set()
        executor = task_executor.TaskExecutor(sender, retry_wait=AsyncMock(), notification_delay=0)
        self.addAsyncCleanup(executor.shutdown)
        original = tasks.record_attempt
        async def commit_then_error(*args, **kwargs):
            await original(*args, **kwargs)
            raise sqlite3.OperationalError("simulated lost acknowledgement")
        with patch.object(tasks, "record_attempt", side_effect=commit_then_error), \
                patch.object(volz_api, "search_flights", new_callable=AsyncMock,
                             return_value=([(volz_api.Price(40, "DZD"), "committed")], "ok")) as service:
            await executor.start()
            await asyncio.wait_for(delivered.wait(), 5)
            await self.wait_notification(executor, task_id)
        self.assertEqual(service.await_count, 1)
        self.assertEqual(len(sent), 6)
        self.assertEqual((await tasks.get(20, 20, task_id))["status"], "FOUND")
        self.assertEqual(len(await tasks.attempts(20, 20, task_id)), 1)

    async def test_edit_while_paused_is_used_only_by_subsequent_attempts(self):
        clock = [datetime(2026, 1, 3, 10, tzinfo=timezone.utc)]
        waiting, wake = asyncio.Event(), asyncio.Event()
        async def wait(_):
            waiting.set()
            await wake.wait()
        seen = []
        async def search(payload, airline, time_range):
            seen.append((payload["destinations"][0]["departure_date"], payload["cabin"], airline))
            return None, "empty"
        with patch.object(tasks, "utc_now", side_effect=lambda: clock[0]):
            task_id = await self.create(attempts=2)
            with patch.object(volz_api, "search_flights", side_effect=search):
                executor = await self.executor(now=lambda: clock[0], wait=wait)
                await asyncio.wait_for(waiting.wait(), 5)
                first = await tasks.get(20, 20, task_id)
                self.assertEqual(first["completed_attempts"], 1)
                await tasks.transition(20, 20, task_id, first["revision"], "PAUSED")
                paused = await tasks.get(20, 20, task_id)
                payload = paused["payload"]
                payload["destinations"][0]["departure_date"] = "2026-07-26"
                payload["cabin_selection"]["classes"] = ["ECONOMY"]
                await tasks.update(20, 20, task_id, paused["revision"], payload=payload, airline="XX",
                    max_attempts=2, interval_seconds=120, max_price=50, time_range=("08:00", "22:00"))
                edited = await tasks.get(20, 20, task_id)
                self.assertEqual(datetime.fromisoformat(edited["next_eligible_at"]),
                                 clock[0] + timedelta(seconds=120))
                self.assertEqual(edited["monitoring_deadline"], first["monitoring_deadline"])
                await tasks.extend(20, 20, task_id, edited["revision"], 120)
                extended = await tasks.get(20, 20, task_id)
                clock[0] += timedelta(seconds=121)
                waiting.clear()
                await tasks.transition(20, 20, task_id, extended["revision"], "RUNNING")
                await asyncio.wait_for(waiting.wait(), 5)
                self.assertEqual((await tasks.get(20, 20, task_id))["completed_attempts"], 2)
                clock[0] += timedelta(seconds=120)
                wake.set()
                await self.wait_controller(executor, task_id)
            self.assertEqual(seen, [("2026-07-25", "ECONOMY", "AH"), ("2026-07-25", "FIRST", "AH"),
                                    ("2026-07-26", "ECONOMY", "XX")])
            self.assertEqual((await tasks.get(20, 20, task_id))["completed_attempts"], 2)
            cycles = await tasks.attempts(20, 20, task_id)
            self.assertNotEqual(cycles[0]["task_revision"], cycles[1]["task_revision"])
