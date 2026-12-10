"""Offline task persistence, authorization, history and concurrency tests."""
import asyncio
import copy
import json
import sqlite3
import unittest
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

from backend.database import db_manager
from backend.services import cabins, profiles, tasks, users
import test_workflow


class TaskTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_workflow.WorkflowTests.asyncSetUp

    def payload(self):
        return {"trip_type": "OW", "adults": 1, "cabin": "ECONOMY",
                "destinations": [{"origin": "ALG", "destination": "CDG",
                                  "departure_date": "2026-07-25"}]}

    async def setup_profile(self):
        await profiles.create(20, 20, "P", self.payload(), "AH")

    async def create(self, key="request-1", **overrides):
        values = {"request_key": key, "max_attempts": 3, "interval_seconds": 60,
                  "max_price": 5000, "time_range": ("08:00", "20:00")}
        values.update(overrides)
        return await tasks.create_from_profile(20, 20, "P", **values)

    def observation(self, **overrides):
        value = {"departure_date": "2026-07-25", "cabin": "ECONOMY", "outcome": "SUCCESS"}
        value.update(overrides)
        return value

    def executed(self):
        return datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

    async def test_v6_migration_backup_preserves_profiles_and_history(self):
        await self.setup_profile()
        updated = self.payload()
        updated["adults"] = 2
        await profiles.modify(20, 20, "P", 0, updated, "AH")
        async with db_manager.connection() as db:
            await db.execute("DROP TABLE monitoring_notifications")
            await db.execute("DROP TABLE monitoring_execution")
            await db.execute("DROP TABLE monitoring_observations")
            await db.execute("DROP TABLE monitoring_attempts")
            await db.execute("DROP TABLE monitoring_task_history")
            await db.execute("DROP TABLE monitoring_tasks")
            await db.execute("PRAGMA user_version=6")
            await db.commit()
        await db_manager.init_db()
        await db_manager.init_db()
        self.assertEqual((await profiles.get(20, 20, "P"))["payload"], updated)
        async with db_manager.connection() as db:
            self.assertEqual((await (await db.execute("PRAGMA user_version")).fetchone())[0], 9)
            self.assertEqual((await (await db.execute("SELECT count(*) FROM profile_history")).fetchone())[0], 1)
            self.assertEqual((await (await db.execute("PRAGMA integrity_check")).fetchone())[0], "ok")
        backups = list((self.root / "backend" / "backups").glob("volz-before-v7-*.db"))
        self.assertEqual(len(backups), 1)
        with sqlite3.connect(backups[0]) as backup:
            self.assertEqual(backup.execute("PRAGMA user_version").fetchone()[0], 6)
            self.assertEqual(backup.execute("SELECT count(*) FROM profile_history").fetchone()[0], 1)
        backup.close()

    async def test_creation_persistence_idempotency_and_no_runtime_proof(self):
        await self.setup_profile()
        first = await self.create()
        second = await self.create("request-2")
        self.assertNotEqual(first, second)
        self.assertEqual(len(first), 32)
        with self.assertRaises(tasks.Duplicate):
            await self.create()
        await db_manager.init_db()
        stored = await tasks.get(20, 20, first)
        self.assertEqual((stored["owner_id"], stored["profile_code"], stored["status"]), (20, "P", "CREATED"))
        self.assertEqual(stored["payload"], self.payload())
        self.assertEqual(stored["planned_dates"], ["2026-07-25"])
        self.assertEqual(stored["resolved_cabins"], ["ECONOMY"])
        self.assertNotIn("proof", stored)
        self.assertEqual(len(await tasks.list_tasks(20, 20)), 2)

    async def test_task_identity_and_owner_are_database_immutable(self):
        await self.setup_profile()
        task_id = await self.create()
        async with db_manager.connection() as db:
            for field, value in (("task_id", "a" * 32), ("owner_id", 21), ("profile_code", "OTHER")):
                with self.subTest(field=field), self.assertRaises(sqlite3.IntegrityError):
                    await db.execute(f"UPDATE monitoring_tasks SET {field}=? WHERE task_id=?", (value, task_id))
                await db.rollback()
        self.assertEqual((await tasks.get(20, 20, task_id))["task_id"], task_id)

    async def test_profile_and_task_edits_are_independent_after_deletion(self):
        await self.setup_profile()
        task_id = await self.create()
        changed_profile = self.payload()
        changed_profile["adults"] = 2
        await profiles.modify(20, 20, "P", 0, changed_profile, "XX")
        self.assertEqual((await tasks.get(20, 20, task_id))["payload"], self.payload())
        task_payload = self.payload()
        task_payload["adults"] = 3
        await tasks.update(20, 20, task_id, 0, payload=task_payload, airline="AH",
                           max_attempts=3, interval_seconds=60, max_price=4000, time_range=("08:00", "20:00"))
        self.assertEqual((await profiles.get(20, 20, "P"))["payload"], changed_profile)
        await profiles.delete(20, 20, "P", 1)
        self.assertEqual((await tasks.get(20, 20, task_id))["payload"], task_payload)
        self.assertEqual([x["snapshot"]["payload"] for x in await tasks.history(20, 20, task_id)],
                         [self.payload(), task_payload])
        await tasks.transition(20, 20, task_id, 1, "RUNNING")
        await tasks.record_attempt(20, 20, task_id, 2, attempt_id="after-delete",
                                   executed_at=self.executed(), outcome="SUCCESS",
                                   observations=[self.observation()], coverage={})
        self.assertEqual(len(await tasks.attempts(20, 20, task_id)), 1)

    async def test_profile_archiving_does_not_remove_task_history(self):
        await self.setup_profile()
        task_id = await self.create()
        with patch("backend.services.dates.today", return_value=date(2026, 7, 26)):
            with self.assertRaises(profiles.Expired):
                await profiles.get(20, 20, "P")
            stored = await tasks.get(20, 20, task_id)
            self.assertEqual(stored["payload"], self.payload())
            self.assertEqual(len(await tasks.history(20, 20, task_id)), 1)
            with self.assertRaises(tasks.Invalid):
                await tasks.prepare_recovery(20, 20, task_id)

    async def test_ownership_admin_authorization_and_revocation(self):
        await self.setup_profile()
        task_id = await self.create()
        await users.create_request(21, None, "Other", None, ())
        await users.approve(21, 1, "Other", "123", None, {})
        with self.assertRaises(tasks.Unauthorized):
            await tasks.get(21, 20, task_id)
        with self.assertRaises(tasks.Missing):
            await tasks.get(21, 21, task_id)
        with patch.object(profiles, "admin_ids", return_value=(8,)):
            self.assertEqual((await tasks.get(8, 20, task_id, as_admin=True))["owner_id"], 20)
            self.assertEqual(len(await tasks.list_tasks(8, 20, as_admin=True)), 1)
            with self.assertRaises(tasks.Unauthorized):
                await tasks.get(9, 20, task_id, as_admin=True)
            with self.assertRaises(tasks.Unauthorized):
                await tasks.get(20, 20, task_id, as_admin=True)
        await users.change_status(20, 1, "SUSPENDED")
        for operation in (tasks.get(20, 20, task_id), tasks.transition(20, 20, task_id, 0, "RUNNING"),
                          tasks.prepare_recovery(20, 20, task_id)):
            with self.assertRaises(tasks.Unauthorized):
                await operation

    async def test_input_attempt_interval_price_and_time_validation(self):
        await self.setup_profile()
        for value in (0, -1, 101, True, 1.5):
            with self.subTest(attempts=value), self.assertRaises(tasks.Invalid):
                await self.create(max_attempts=value)
        for value in (0, 59, True, 1.5):
            with self.subTest(interval=value), self.assertRaises(tasks.Invalid):
                await self.create(interval_seconds=value)
        for value in (-1, float("nan"), float("inf"), True):
            with self.subTest(price=value), self.assertRaises(tasks.Invalid):
                await self.create(max_price=value)
        for value in (("25:00", "20:00"), ("20:00", "08:00"), ("8:00", "20:00")):
            with self.subTest(time=value), self.assertRaises(tasks.Invalid):
                await self.create(time_range=value)
        with self.assertRaises(tasks.Invalid):
            await self.create(interval_seconds=2 ** 80)
        self.assertEqual(await tasks.list_tasks(20, 20), [])

    async def test_reduced_attempt_and_interval_permissions_block_preparation(self):
        await self.setup_profile()
        task_id = await self.create()
        user = await users.get_user(20)
        await users.update_field(20, 1, "max_attempts", 2, users.snapshot(user))
        with self.assertRaises(tasks.Invalid):
            await tasks.prepare_recovery(20, 20, task_id)
        with self.assertRaises(tasks.Invalid):
            await tasks.transition(20, 20, task_id, 0, "RUNNING")
        user = await users.get_user(20)
        await users.update_field(20, 1, "max_attempts", 100, users.snapshot(user))
        user = await users.get_user(20)
        await users.update_field(20, 1, "min_interval", 120, users.snapshot(user))
        with self.assertRaises(tasks.Invalid):
            await tasks.prepare_recovery(20, 20, task_id)

    async def test_revocation_committed_before_creation_is_rechecked_atomically(self):
        await self.setup_profile()
        original_connection = db_manager.connection
        entered = asyncio.Event()
        class Proxy:
            def __init__(self, db):
                self.db = db

            def __getattr__(self, key):
                return getattr(self.db, key)

            async def execute(self, sql, *args):
                if sql == "BEGIN IMMEDIATE":
                    entered.set()
                return await self.db.execute(sql, *args)

        @asynccontextmanager
        async def controlled_connection():
            async with original_connection() as db:
                yield Proxy(db) if asyncio.current_task().get_name() == "task-create" else db

        async with original_connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute("UPDATE users SET status='SUSPENDED' WHERE telegram_id=20")
            with patch.object(db_manager, "connection", controlled_connection):
                pending = asyncio.create_task(self.create(), name="task-create")
                await entered.wait()
                await db.commit()
                with self.assertRaises(tasks.Unauthorized):
                    await pending
        async with original_connection() as db:
            self.assertEqual((await (await db.execute("SELECT count(*) FROM monitoring_tasks")).fetchone())[0], 0)

    async def test_flexible_dates_cabins_and_current_permissions(self):
        user = await users.get_user(20)
        await users.update_field(20, 1, "max_days", 2, users.snapshot(user))
        payload = self.payload()
        payload.pop("cabin")
        payload["cabin_selection"] = {"mode": "SELECTED", "classes": ["ECONOMY", "FIRST"]}
        payload["departure_flexibility"] = {"days": 2}
        await profiles.create(20, 20, "P", payload, "")
        task_id = await self.create()
        result = await tasks.get(20, 20, task_id)
        self.assertEqual(result["planned_dates"], ["2026-07-25", "2026-07-26"])
        self.assertEqual(result["resolved_cabins"], ["ECONOMY", "FIRST"])
        user = await users.get_user(20)
        await users.update_field(20, 1, "max_days", 1, users.snapshot(user))
        with self.assertRaises(tasks.Invalid):
            await tasks.prepare_recovery(20, 20, task_id)
        with self.assertRaises(tasks.Invalid):
            await self.create("exceeds")
        user = await users.get_user(20)
        await users.update_field(20, 1, "max_days", 2, users.snapshot(user))
        await cabins.set_enabled("INTERNATIONAL", "FIRST", False, 0, 1)
        with self.assertRaises(tasks.Invalid):
            await tasks.prepare_recovery(20, 20, task_id)

    async def test_state_transitions_timestamps_terminal_and_relaunch(self):
        await self.setup_profile()
        task_id = await self.create()
        now = datetime(2026, 1, 2, 12, tzinfo=timezone.utc)
        with patch.object(tasks, "utc_now", return_value=now):
            await tasks.transition(20, 20, task_id, 0, "QUEUED", next_eligible_at=now + timedelta(minutes=5))
            await tasks.transition(20, 20, task_id, 1, "RUNNING")
            await tasks.transition(20, 20, task_id, 2, "PAUSED")
            await tasks.transition(20, 20, task_id, 3, "RUNNING")
            await tasks.transition(20, 20, task_id, 4, "CANCELLED", reason="User cancelled")
        stored = await tasks.get(20, 20, task_id)
        self.assertEqual((stored["status"], stored["revision"], stored["reason"]), ("CANCELLED", 5, "User cancelled"))
        self.assertIsNotNone(stored["started_at"])
        self.assertIsNotNone(stored["paused_at"])
        self.assertIsNotNone(stored["completed_at"])
        with self.assertRaises(tasks.IllegalTransition):
            await tasks.transition(20, 20, task_id, 5, "RUNNING")
        linked = await tasks.relaunch(20, 20, task_id, request_key="relaunch")
        self.assertEqual((await tasks.get(20, 20, linked))["parent_task_id"], task_id)
        self.assertEqual((await tasks.get(20, 20, linked))["status"], "CREATED")
        self.assertEqual(len(await tasks.history(20, 20, task_id)), 6)

    async def test_illegal_transitions_conflicts_and_reasons(self):
        await self.setup_profile()
        task_id = await self.create()
        with self.assertRaises(tasks.IllegalTransition):
            await tasks.transition(20, 20, task_id, 0, "COMPLETED", reason="done")
        with self.assertRaises(tasks.Invalid):
            await tasks.transition(20, 20, task_id, 0, "CANCELLED")
        with self.assertRaises(tasks.Invalid):
            await tasks.transition(20, 20, task_id, 0, "UNKNOWN")
        await tasks.transition(20, 20, task_id, 0, "RUNNING")
        with self.assertRaises(tasks.IllegalTransition):
            await tasks.transition(20, 20, task_id, 1, "FOUND", reason="No evidence")
        with self.assertRaises(tasks.Conflict):
            await tasks.transition(20, 20, task_id, 0, "PAUSED")
        with self.assertRaises(tasks.IllegalTransition):
            await tasks.update(20, 20, task_id, 1, payload=self.payload(), airline="", max_attempts=2,
                               interval_seconds=60, max_price=1, time_range=("08:00", "20:00"))

    async def test_concurrent_updates_only_one_revision_wins(self):
        await self.setup_profile()
        task_id = await self.create()
        async def change(adults):
            payload = self.payload()
            payload["adults"] = adults
            return await tasks.update(20, 20, task_id, 0, payload=payload, airline="AH",
                                      max_attempts=3, interval_seconds=60, max_price=5000,
                                      time_range=("08:00", "20:00"))
        results = await asyncio.gather(change(2), change(3), return_exceptions=True)
        self.assertEqual(sum(r is None for r in results), 1)
        self.assertEqual(sum(isinstance(r, tasks.Conflict) for r in results), 1)
        self.assertEqual([x["revision"] for x in await tasks.history(20, 20, task_id)], [0, 1])

    async def test_attempt_cycles_failures_interruptions_and_price_currencies(self):
        await self.setup_profile()
        task_id = await self.create()
        await tasks.transition(20, 20, task_id, 0, "RUNNING")
        await tasks.record_attempt(20, 20, task_id, 1, attempt_id="cycle-1", executed_at=self.executed(),
                                   outcome="SUCCESS", observations=[self.observation()], coverage={"complete": True})
        await tasks.record_attempt(20, 20, task_id, 2, attempt_id="cycle-2", executed_at=self.executed(),
                                   outcome="FAILED", observations=[self.observation(outcome="FAILED")],
                                   coverage={"complete": False}, detail="Technical failure")
        await tasks.record_attempt(20, 20, task_id, 3, attempt_id="cycle-3", executed_at=self.executed(),
                                   outcome="INTERRUPTED", observations=[], coverage={"complete": False},
                                   detail="Interrupted")
        stored = await tasks.get(20, 20, task_id)
        self.assertEqual((stored["completed_attempts"], stored["revision"]), (2, 4))
        observations = [self.observation(lowest_price=4500, currency="DZD", flight={"id": "offer"}),
                        self.observation(lowest_price=30, currency="EUR")]
        await tasks.record_attempt(20, 20, task_id, 4, attempt_id="cycle-4", executed_at=self.executed(),
                                   outcome="FOUND", observations=observations, coverage={"complete": False})
        stored = await tasks.get(20, 20, task_id)
        self.assertEqual((stored["status"], stored["completed_attempts"], stored["reason"]),
                         ("FOUND", 3, "Qualifying offer"))
        cycles = await tasks.attempts(20, 20, task_id)
        self.assertEqual([c["outcome"] for c in cycles], ["SUCCESS", "FAILED", "INTERRUPTED", "FOUND"])
        self.assertEqual([(o["lowest_price"], o["currency"]) for o in cycles[-1]["observations"]],
                         [(4500, "DZD"), (30, "EUR")])
        self.assertEqual(cycles[-1]["observations"][0]["flight"], {"id": "offer"})

    async def test_duplicate_attempt_and_invalid_observations_are_atomic(self):
        await self.setup_profile()
        task_id = await self.create()
        await tasks.transition(20, 20, task_id, 0, "RUNNING")
        args = dict(attempt_id="cycle", executed_at=self.executed(), outcome="SUCCESS",
                    observations=[self.observation()], coverage={"complete": True})
        await tasks.record_attempt(20, 20, task_id, 1, **args)
        with self.assertRaises(tasks.DuplicateAttempt):
            await tasks.record_attempt(20, 20, task_id, 1, **args)
        for invalid in ([self.observation(lowest_price=10, currency="BAD!")],
                        [self.observation(outcome="FAILED")],
                        [self.observation(), self.observation()],
                        [self.observation(departure_date=[])]):
            with self.assertRaises(tasks.Invalid):
                await tasks.record_attempt(20, 20, task_id, 2, attempt_id="bad", executed_at=self.executed(),
                                           outcome="SUCCESS", observations=invalid, coverage={})
        self.assertEqual((await tasks.get(20, 20, task_id))["completed_attempts"], 1)
        self.assertEqual(len(await tasks.attempts(20, 20, task_id)), 1)

    async def test_qualifying_offer_requires_comparable_dzd_price(self):
        await self.setup_profile()
        task_id = await self.create()
        await tasks.transition(20, 20, task_id, 0, "RUNNING")
        for observation in (self.observation(lowest_price=1, currency="EUR", flight={"id": "x"}),
                            self.observation(lowest_price=5001, currency="DZD", flight={"id": "x"}),
                            self.observation(lowest_price=1, currency="DZD")):
            with self.assertRaises(tasks.Invalid):
                await tasks.record_attempt(20, 20, task_id, 1, attempt_id="invalid", executed_at=self.executed(),
                                           outcome="FOUND", observations=[observation], coverage={})
        self.assertEqual(await tasks.attempts(20, 20, task_id), [])

    async def test_database_failure_rolls_back_whole_attempt(self):
        await self.setup_profile()
        task_id = await self.create()
        await tasks.transition(20, 20, task_id, 0, "RUNNING")
        async with db_manager.connection() as db:
            await db.execute("""CREATE TRIGGER fail_task_observation BEFORE INSERT ON monitoring_observations
                BEGIN SELECT RAISE(ABORT, 'simulated failure'); END""")
            await db.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            await tasks.record_attempt(20, 20, task_id, 1, attempt_id="broken", executed_at=self.executed(),
                                       outcome="SUCCESS", observations=[self.observation()], coverage={})
        self.assertEqual(await tasks.attempts(20, 20, task_id), [])
        stored = await tasks.get(20, 20, task_id)
        self.assertEqual((stored["revision"], stored["completed_attempts"]), (1, 0))
        self.assertEqual(len(await tasks.history(20, 20, task_id)), 2)

    async def test_creation_history_failure_rolls_back_task(self):
        await self.setup_profile()
        async with db_manager.connection() as db:
            await db.execute("""CREATE TRIGGER fail_task_history BEFORE INSERT ON monitoring_task_history
                BEGIN SELECT RAISE(ABORT, 'simulated failure'); END""")
            await db.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            await self.create()
        self.assertEqual(await tasks.list_tasks(20, 20), [])

    async def test_concurrent_duplicate_creations_and_transitions(self):
        await self.setup_profile()
        created = await asyncio.gather(self.create(), self.create(), return_exceptions=True)
        self.assertEqual(sum(isinstance(x, tasks.Duplicate) for x in created), 1)
        task_id = next(x for x in created if isinstance(x, str))
        transitions = await asyncio.gather(tasks.transition(20, 20, task_id, 0, "RUNNING"),
                                           tasks.transition(20, 20, task_id, 0, "PAUSED"),
                                           return_exceptions=True)
        self.assertEqual(sum(x is None for x in transitions), 1)
        self.assertEqual(sum(isinstance(x, tasks.Conflict) for x in transitions), 1)
        self.assertEqual((await tasks.get(20, 20, task_id))["revision"], 1)

    async def test_concurrent_duplicate_attempt_cannot_double_count(self):
        await self.setup_profile()
        task_id = await self.create()
        await tasks.transition(20, 20, task_id, 0, "RUNNING")
        async def record():
            return await tasks.record_attempt(20, 20, task_id, 1, attempt_id="same",
                                              executed_at=self.executed(), outcome="SUCCESS",
                                              observations=[self.observation()], coverage={})
        results = await asyncio.gather(record(), record(), return_exceptions=True)
        self.assertEqual(sum(r == 1 for r in results), 1)
        self.assertEqual(sum(isinstance(r, tasks.DuplicateAttempt) for r in results), 1)
        self.assertEqual((await tasks.get(20, 20, task_id))["completed_attempts"], 1)

    async def test_attempt_identifiers_are_scoped_to_the_task(self):
        await self.setup_profile()
        first = await self.create("first")
        second = await self.create("second")
        for task_id in (first, second):
            await tasks.transition(20, 20, task_id, 0, "RUNNING")
            await tasks.record_attempt(20, 20, task_id, 1, attempt_id="cycle-1",
                                       executed_at=self.executed(), outcome="SUCCESS",
                                       observations=[self.observation()], coverage={})
        self.assertEqual(len(await tasks.attempts(20, 20, first)), 1)
        self.assertEqual(len(await tasks.attempts(20, 20, second)), 1)

    async def test_attempt_timestamps_cannot_move_backwards(self):
        await self.setup_profile()
        task_id = await self.create()
        await tasks.transition(20, 20, task_id, 0, "RUNNING")
        await tasks.record_attempt(20, 20, task_id, 1, attempt_id="first",
                                   executed_at=self.executed(), outcome="SUCCESS",
                                   observations=[self.observation()], coverage={})
        with self.assertRaises(tasks.Invalid):
            await tasks.record_attempt(20, 20, task_id, 2, attempt_id="older",
                                       executed_at=self.executed() - timedelta(seconds=1), outcome="SUCCESS",
                                       observations=[self.observation()], coverage={})
        self.assertEqual((await tasks.get(20, 20, task_id))["completed_attempts"], 1)

    async def test_attempt_keeps_reference_to_its_original_task_revision(self):
        await self.setup_profile()
        task_id = await self.create()
        await tasks.transition(20, 20, task_id, 0, "RUNNING")
        await tasks.record_attempt(20, 20, task_id, 1, attempt_id="cycle",
                                   executed_at=self.executed(), outcome="SUCCESS",
                                   observations=[self.observation()], coverage={})
        await tasks.transition(20, 20, task_id, 2, "PAUSED")
        changed = self.payload()
        changed["destinations"][0]["departure_date"] = "2026-08-01"
        await tasks.update(20, 20, task_id, 3, payload=changed, airline="XX", max_attempts=3,
                           interval_seconds=60, max_price=5000, time_range=("08:00", "20:00"))
        attempt = (await tasks.attempts(20, 20, task_id))[0]
        history = await tasks.history(20, 20, task_id)
        self.assertEqual(attempt["task_revision"], 1)
        self.assertEqual(history[1]["snapshot"]["payload"], self.payload())
        self.assertEqual((await tasks.get(20, 20, task_id))["payload"], changed)

    async def test_recovery_state_and_captured_all_classes(self):
        await self.setup_profile()
        payload = self.payload()
        payload.pop("cabin")
        payload["cabin_selection"] = {"mode": "ALL"}
        await profiles.modify(20, 20, "P", 0, payload)
        task_id = await self.create()
        await tasks.transition(20, 20, task_id, 0, "QUEUED",
                               next_eligible_at=datetime(2026, 1, 3, 10, tzinfo=timezone.utc))
        await db_manager.init_db()
        before = await tasks.prepare_recovery(20, 20, task_id)
        self.assertEqual(before["status"], "QUEUED")
        self.assertIsNotNone(before["next_eligible_at"])
        await cabins.set_enabled("INTERNATIONAL", "BUSINESS", True, 0, 1)
        after = await tasks.prepare_recovery(20, 20, task_id)
        self.assertEqual(after["resolved_cabins"], before["resolved_cabins"])
        await cabins.set_enabled("INTERNATIONAL", "ECONOMY", False, 1, 1)
        with self.assertRaises(tasks.Invalid):
            await tasks.prepare_recovery(20, 20, task_id)
