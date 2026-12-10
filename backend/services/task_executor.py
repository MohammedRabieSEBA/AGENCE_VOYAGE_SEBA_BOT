"""Lease-fenced execution of persisted monitoring tasks.

The database, not this object's task registry, owns execution intent. A lease
only fences commits: an HTTP request interrupted by a crash may be repeated.
"""
import asyncio
import json
import logging
import math
import re
import sqlite3
import uuid
from datetime import datetime

import aiosqlite

from backend.database import db_manager
from backend.services import cabin_search, date_search, dates, tasks

logger = logging.getLogger(__name__)
LEASE_SECONDS = 120
POLL_SECONDS = 30
DB_RETRY_DELAYS = (5, 30, 120)
RECOVERY_SCAN_SECONDS = 60


class TaskExecutor:
    def __init__(self, send_message, *, track=None, now=None, notification_delay=2, wait=None,
                 retry_wait=None, scan_interval=RECOVERY_SCAN_SECONDS):
        self.send_message = send_message
        self.track = track
        self.now = now or tasks.utc_now
        self.notification_delay = notification_delay
        self.wait = wait or asyncio.sleep
        self.retry_wait = retry_wait or asyncio.sleep
        self.scan_interval = scan_interval
        self.controllers = {}
        self.notifications = {}
        self.retry_workers = {}
        self.db_failures = {}
        self.reconciler = None
        self._reconcile_wake = asyncio.Event()
        self._restart = set()
        self.closed = False
        self.started = False

    async def start(self):
        if self.started:
            return
        self.started = True
        tasks.add_transition_listener(self._transition)
        await self.recover()
        self.reconciler = asyncio.create_task(self._reconcile_loop())

    async def recover(self):
        """Discover only explicitly RUNNING tasks and pending notifications."""
        await tasks.expire_due(self.now())
        async with db_manager.connection() as db:
            rows = await (await db.execute(
                "SELECT task_id,owner_id FROM monitoring_tasks WHERE status='RUNNING'")).fetchall()
            notices = await (await db.execute(
                "SELECT task_id FROM monitoring_notifications WHERE state='PENDING'")).fetchall()
        for task_id, owner in rows:
            retry = self.retry_workers.get(task_id)
            if (self.db_failures.get(task_id, 0) <= len(DB_RETRY_DELAYS)
                    and not (retry and not retry.done())):
                self.spawn(task_id, owner)
        for (task_id,) in notices:
            self._spawn_notification(task_id)

    async def _reconcile_loop(self):
        while not self.closed:
            try:
                delay = self.scan_interval
                async with db_manager.connection() as db:
                    row = await (await db.execute("""SELECT min(monitoring_deadline) FROM monitoring_tasks
                        WHERE status IN ('RUNNING','PAUSED','QUEUED') AND monitoring_deadline IS NOT NULL""")).fetchone()
                if row and row[0]:
                    remaining = (datetime.fromisoformat(row[0]) - self.now()).total_seconds()
                    delay = max(0, min(delay, remaining))
                try:
                    await asyncio.wait_for(self._reconcile_wake.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
                self._reconcile_wake.clear()
                await self.recover()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error("Task recovery reconciliation failed")
                await asyncio.sleep(self.scan_interval)

    def _transition(self, task_id, owner, state):
        if self.closed:
            return
        self._reconcile_wake.set()
        if state == "REVISED":
            self.db_failures.pop(task_id, None)
            current = self.controllers.get(task_id)
            if current and not current.done():
                self._restart.add((task_id, owner))
                if current is not asyncio.current_task():
                    current.cancel()
            else:
                self.spawn(task_id, owner)
        elif state == "RUNNING":
            self.db_failures.pop(task_id, None)
            current = self.controllers.get(task_id)
            if current and not current.done() and current.cancelling():
                self._restart.add((task_id, owner))
            else:
                self.spawn(task_id, owner)
        else:
            self._restart.discard((task_id, owner))
            if state in tasks.TERMINAL:
                self.db_failures.pop(task_id, None)
            if state == "EXPIRED":
                self._spawn_notification(task_id)
            retry = self.retry_workers.get(task_id)
            if retry and not retry.done():
                retry.cancel()
            current = self.controllers.get(task_id)
            if current and current is not asyncio.current_task() and not current.done():
                current.cancel()

    def spawn(self, task_id, owner):
        if self.closed:
            return None
        current = self.controllers.get(task_id)
        if current and not current.done():
            return current
        controller = asyncio.create_task(self._run(task_id, owner))
        self.controllers[task_id] = controller
        if self.track is not None:
            self.track(owner, controller)

        def finished(done):
            if self.controllers.get(task_id) is done:
                self.controllers.pop(task_id, None)
            if (task_id, owner) in self._restart and not self.closed:
                self._restart.discard((task_id, owner))
                self.spawn(task_id, owner)
        controller.add_done_callback(finished)
        return controller

    def _spawn_notification(self, task_id):
        if self.closed:
            return
        current = self.notifications.get(task_id)
        if current and not current.done():
            return
        worker = asyncio.create_task(self._notification_loop(task_id))
        self.notifications[task_id] = worker
        def finished(done):
            if self.notifications.get(task_id) is done:
                self.notifications.pop(task_id, None)
        worker.add_done_callback(finished)

    def _retry_database(self, task_id, owner):
        failures = self.db_failures.get(task_id, 0) + 1
        self.db_failures[task_id] = failures
        if self.closed or failures > len(DB_RETRY_DELAYS):
            logger.error("Task storage retries exhausted; startup recovery remains available")
            return
        current = self.retry_workers.get(task_id)
        if current and not current.done():
            return

        async def retry():
            await self.retry_wait(DB_RETRY_DELAYS[failures - 1])
            if self.closed:
                return
            # A commit may have succeeded even if its acknowledgement failed.
            # Reconcile a possible terminal outbox without repeating a search.
            self._spawn_notification(task_id)
            controller = self.controllers.get(task_id)
            if controller and not controller.done():
                self._restart.add((task_id, owner))
            else:
                self.spawn(task_id, owner)

        worker = asyncio.create_task(retry())
        self.retry_workers[task_id] = worker
        if self.track is not None:
            self.track(owner, worker)
        def finished(done):
            if self.retry_workers.get(task_id) is done:
                self.retry_workers.pop(task_id, None)
        worker.add_done_callback(finished)

    async def shutdown(self):
        self.closed = True
        tasks.remove_transition_listener(self._transition)
        active = list(self.controllers.values()) + list(self.notifications.values()) + list(self.retry_workers.values())
        if self.reconciler:
            active.append(self.reconciler)
        for worker in active:
            if not worker.done():
                worker.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)
        self.controllers.clear()
        self.notifications.clear()
        self.retry_workers.clear()
        self.db_failures.clear()
        self.reconciler = None
        self._restart.clear()

    def _stamp(self):
        return tasks._stamp(self.now())

    def _deadline(self, seconds):
        return tasks._stamp(tasks._add_seconds(self.now(), seconds))

    async def _claim(self, task_id, owner, token):
        async with db_manager.connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            db.row_factory = aiosqlite.Row
            row = await (await db.execute("""SELECT t.*,u.status AS user_status,
                    e.lease_token,e.lease_until,e.attempt_id
                FROM monitoring_tasks t JOIN users u ON u.telegram_id=t.owner_id
                LEFT JOIN monitoring_execution e ON e.task_id=t.task_id
                WHERE t.task_id=? AND t.owner_id=?""", (task_id, owner))).fetchone()
            if not row or row["status"] != "RUNNING" or row["user_status"] != "AUTHORIZED":
                return "stopped"
            now = self._stamp()
            if row["lease_token"] and row["lease_until"] and row["lease_until"] > now:
                return "busy"
            if row["attempt_id"]:
                await tasks._interrupt_execution(db, task_id, "Interrupted by controller loss")
                # Do not retry an uncertain external request in a tight loop.
                deadline = self._deadline(row["interval_seconds"])
                if not row["next_eligible_at"] or row["next_eligible_at"] < deadline:
                    await db.execute("""UPDATE monitoring_tasks SET next_eligible_at=?,updated_at=?,
                        revision=revision+1 WHERE task_id=?""", (deadline, now, task_id))
                    await tasks._history(db, task_id, owner, "INTERRUPTED", now)
            await db.execute("""INSERT INTO monitoring_execution(task_id,lease_token,lease_until)
                VALUES(?,?,?) ON CONFLICT(task_id) DO UPDATE SET lease_token=excluded.lease_token,
                lease_until=excluded.lease_until""", (task_id, token, self._deadline(LEASE_SECONDS)))
            await db.commit()
            return "claimed"

    async def _valid(self, task_id, owner, token, revision, *, check_limits=True):
        async with db_manager.connection() as db:
            row = await (await db.execute("""SELECT t.duration_seconds,t.interval_seconds,u.max_attempts,u.min_interval,
                    json_array_length(t.planned_dates),u.max_days,t.monitoring_deadline
                FROM monitoring_tasks t JOIN users u ON u.telegram_id=t.owner_id
                JOIN monitoring_execution e ON e.task_id=t.task_id
                WHERE t.task_id=? AND t.owner_id=? AND t.status='RUNNING' AND t.revision=?
                  AND u.status='AUTHORIZED' AND e.lease_token=? AND e.lease_until>?""",
                (task_id, owner, revision, token, self._stamp()))).fetchone()
            return bool(row and (row[6] is None or row[6] > self._stamp()) and
                        (not check_limits or
                         (tasks._allowance(row[0], row[1]) <= row[2]
                          and row[1] >= row[3] and row[4] <= row[5])))

    async def _heartbeat(self, task_id, owner, token, controller):
        try:
            while True:
                await asyncio.sleep(LEASE_SECONDS / 3)
                async with db_manager.connection() as db:
                    await db.execute("BEGIN IMMEDIATE")
                    cursor = await db.execute("""UPDATE monitoring_execution SET lease_until=?
                        WHERE task_id=? AND lease_token=? AND lease_until>?
                        AND EXISTS(SELECT 1 FROM monitoring_tasks t JOIN users u ON u.telegram_id=t.owner_id
                            WHERE t.task_id=monitoring_execution.task_id AND t.status='RUNNING'
                              AND u.status='AUTHORIZED')""",
                        (self._deadline(LEASE_SECONDS), task_id, token, self._stamp()))
                    await db.commit()
                    if cursor.rowcount != 1:
                        if not self.closed:
                            self._restart.add((task_id, owner))
                        controller.cancel()
                        return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("Task lease renewal failed")
            if not self.closed:
                self._restart.add((task_id, owner))
            controller.cancel()

    async def _begin_attempt(self, task_id, owner, token, revision):
        attempt = uuid.uuid4().hex
        started = self.now()
        async with db_manager.connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            limits = await tasks._permissions(db, owner)
            row = await tasks._row(db, owner, task_id)
            if row["revision"] != revision or row["status"] != "RUNNING":
                raise tasks.Conflict()
            if row["monitoring_deadline"] and row["monitoring_deadline"] <= self._stamp():
                raise tasks.DeadlineElapsed("Monitoring duration expired")
            tasks._settings(row["duration_seconds"], row["interval_seconds"], row["max_price"],
                            (row["time_start"], row["time_end"]), limits)
            planned, selected, classification = await tasks._execution(
                json.loads(row["payload"]), row["airline_filter"], owner, limits[0])
            if (planned != json.loads(row["planned_dates"]) or classification != row["classification"]
                    or not set(json.loads(row["resolved_cabins"])).issubset(selected)):
                raise tasks.Invalid("Captured execution is no longer available")
            cursor = await db.execute("""UPDATE monitoring_execution
                SET attempt_id=?,attempt_revision=?,attempt_started_at=?
                WHERE task_id=? AND lease_token=? AND lease_until>? AND attempt_id IS NULL""",
                (attempt, revision, tasks._stamp(started), task_id, token, self._stamp()))
            if cursor.rowcount != 1:
                raise tasks.Conflict("Execution ownership was lost")
            await db.commit()
        return attempt, started

    async def _start_request(self, task_id, owner, token, revision, attempt_id):
        """Fence each HTTP request and start duration at the first request."""
        async with db_manager.connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            limits = await tasks._permissions(db, owner)
            row = await tasks._row(db, owner, task_id)
            now = self.now()
            timestamp = tasks._stamp(now)
            if row["status"] != "RUNNING" or row["revision"] != revision:
                raise tasks.Conflict()
            lease = await (await db.execute("""SELECT 1 FROM monitoring_execution
                WHERE task_id=? AND lease_token=? AND lease_until>? AND attempt_id=? AND attempt_revision=?""",
                (task_id, token, timestamp, attempt_id, revision))).fetchone()
            if not lease:
                raise tasks.Conflict("Execution ownership was lost")
            tasks._settings(row["duration_seconds"], row["interval_seconds"], row["max_price"],
                            (row["time_start"], row["time_end"]), limits)
            if len(json.loads(row["planned_dates"])) > limits[0]:
                raise tasks.Invalid("Date allowance changed")
            deadline = row["monitoring_deadline"]
            if deadline is not None and deadline <= timestamp:
                raise tasks.DeadlineElapsed("Monitoring duration expired")
            if deadline is None:
                deadline = tasks._stamp(tasks._exact_deadline(now, row["duration_seconds"]))
                await db.execute("""UPDATE monitoring_tasks SET first_execution_started_at=?,
                    monitoring_deadline=?,updated_at=?,revision=revision+1 WHERE task_id=? AND revision=?""",
                    (timestamp, deadline, timestamp, task_id, revision))
                await tasks._history(db, task_id, owner, "FIRST_EXECUTION_STARTED", timestamp)
                revision += 1
                await db.execute("""UPDATE monitoring_execution SET attempt_revision=?
                    WHERE task_id=? AND lease_token=? AND attempt_id=?""",
                    (revision, task_id, token, attempt_id))
            await db.commit()
        if deadline <= self._stamp():
            raise tasks.DeadlineElapsed("Monitoring duration expired")
        return revision, deadline

    async def _watch_deadline(self, task_id, deadline):
        try:
            while not self.closed:
                remaining = (datetime.fromisoformat(deadline) - self.now()).total_seconds()
                if remaining <= 0:
                    await tasks.expire_due(self.now(), task_id=task_id)
                    self._spawn_notification(task_id)
                    return
                await asyncio.sleep(min(remaining, POLL_SECONDS))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("Monitoring deadline watcher failed")

    async def _finish(self, task_id, owner, token, revision, status, reason, message):
        async with db_manager.connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            await tasks._permissions(db, owner)
            row = await tasks._row(db, owner, task_id)
            if row["status"] != "RUNNING" or row["revision"] != revision:
                raise tasks.Conflict()
            lease = await (await db.execute("""SELECT 1 FROM monitoring_execution
                WHERE task_id=? AND lease_token=? AND lease_until>?""",
                (task_id, token, self._stamp()))).fetchone()
            if not lease:
                raise tasks.Conflict()
            await tasks._interrupt_execution(db, task_id, reason)
            now = self._stamp()
            await db.execute("""UPDATE monitoring_tasks SET status=?,reason=?,completed_at=?,
                next_eligible_at=NULL,updated_at=?,revision=revision+1 WHERE task_id=?""",
                (status, reason, now, now, task_id))
            await tasks._history(db, task_id, owner, "EXECUTOR_TERMINATED", now)
            if message:
                await db.execute("""INSERT INTO monitoring_notifications(task_id,owner_id,message,next_attempt_at)
                    VALUES(?,?,?,?)""", (task_id, owner, message, now))
            await db.commit()
        if message:
            self._spawn_notification(task_id)

    async def _release(self, task_id, token):
        async with db_manager.connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            db.row_factory = aiosqlite.Row
            row = await (await db.execute("""SELECT e.lease_token,e.attempt_id,t.status,
                    t.owner_id,t.interval_seconds,t.next_eligible_at
                FROM monitoring_execution e JOIN monitoring_tasks t ON t.task_id=e.task_id
                WHERE e.task_id=?""", (task_id,))).fetchone()
            if row and row[0] == token:
                await tasks._interrupt_execution(db, task_id, "Controller stopped before attempt completion")
                if row["attempt_id"] and row["status"] == "RUNNING":
                    deadline = self._deadline(row["interval_seconds"])
                    if not row["next_eligible_at"] or row["next_eligible_at"] < deadline:
                        now = self._stamp()
                        await db.execute("""UPDATE monitoring_tasks SET next_eligible_at=?,updated_at=?,
                            revision=revision+1 WHERE task_id=?""", (deadline, now, task_id))
                        await tasks._history(db, task_id, row["owner_id"], "INTERRUPTED", now)
            await db.commit()

    async def _incomplete_before(self, task_id):
        async with db_manager.connection() as db:
            row = await (await db.execute("""SELECT 1 FROM monitoring_attempts
                WHERE task_id=? AND outcome IN ('PARTIAL','FAILED') LIMIT 1""", (task_id,))).fetchone()
            return bool(row)

    async def _run(self, task_id, owner):
        token = uuid.uuid4().hex
        heartbeat = None
        deadline_watch = None
        try:
            while not self.closed:
                claim = await self._claim(task_id, owner, token)
                if claim == "stopped":
                    return
                if claim == "claimed":
                    break
                await self.wait(POLL_SECONDS)
            else:
                return
            heartbeat = asyncio.create_task(self._heartbeat(task_id, owner, token, asyncio.current_task()))
            while not self.closed:
                snapshot = await tasks.get(owner, owner, task_id)
                if snapshot["status"] != "RUNNING":
                    return
                revision = snapshot["revision"]
                if snapshot["monitoring_deadline"]:
                    if snapshot["monitoring_deadline"] <= self._stamp():
                        await tasks.expire_due(self.now(), task_id=task_id)
                        self._spawn_notification(task_id)
                        return
                    if deadline_watch is None:
                        deadline_watch = asyncio.create_task(
                            self._watch_deadline(task_id, snapshot["monitoring_deadline"]))
                if not await self._valid(task_id, owner, token, revision, check_limits=False):
                    # A forward wall-clock jump can expire our lease while
                    # waiting. Reclaim only if no other controller owns it.
                    claim = await self._claim(task_id, owner, token)
                    if claim == "claimed":
                        continue
                    if claim == "busy":
                        self._restart.add((task_id, owner))
                    return
                planned = tuple(dates.parse_iso(day) for day in snapshot["planned_dates"])
                if not dates.eligible(planned):
                    await self._finish(task_id, owner, token, revision, "EXPIRED",
                        "All departure dates expired",
                        "⏳ Fin du suivi : toutes les dates de départ sont expirées.")
                    return
                try:
                    await tasks.prepare_recovery(owner, owner, task_id)
                    execution = await date_search.restore(snapshot["payload"], owner,
                        snapshot["planned_dates"], snapshot["resolved_cabins"], snapshot["classification"])
                except (tasks.Invalid, dates.DateError, cabin_search.SelectionError):
                    if not dates.eligible(planned):
                        await self._finish(task_id, owner, token, revision, "EXPIRED",
                            "All departure dates expired",
                            "⏳ Fin du suivi : toutes les dates de départ sont expirées.")
                    else:
                        await self._finish(task_id, owner, token, revision, "FAILED",
                            "Search criteria or permissions are no longer valid",
                            "❌ Suivi interrompu : critères ou autorisations devenus invalides.")
                    return
                next_at = snapshot["next_eligible_at"]
                if next_at:
                    remaining = (datetime.fromisoformat(next_at) - self.now()).total_seconds()
                    if remaining > 0:
                        if snapshot["monitoring_deadline"]:
                            remaining = min(remaining, (datetime.fromisoformat(
                                snapshot["monitoring_deadline"]) - self.now()).total_seconds())
                        await self.wait(min(remaining, POLL_SECONDS))
                        continue
                attempt_id, executed = await self._begin_attempt(task_id, owner, token, revision)
                observations = []
                active_revision = revision

                async def before_request():
                    nonlocal active_revision, deadline_watch
                    active_revision, deadline = await self._start_request(
                        task_id, owner, token, active_revision, attempt_id)
                    if deadline_watch is None:
                        deadline_watch = asyncio.create_task(self._watch_deadline(task_id, deadline))

                async def observe(day, cabin, status, offers):
                    prices = {}
                    for price, text in offers:
                        currency = getattr(price, "currency", None)
                        if (isinstance(price, bool) or not isinstance(price, (int, float))
                                or not math.isfinite(price) or price < 0
                                or not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency)):
                            continue
                        if currency not in prices or price < prices[currency][0]:
                            prices[currency] = (float(price), str(text))
                    base = {"departure_date": day.isoformat(), "cabin": cabin, "outcome": status}
                    if not prices:
                        observations.append(base)
                    else:
                        for currency, (price, text) in prices.items():
                            observations.append({**base, "lowest_price": price, "currency": currency,
                                                 "flight": {"message": text}})

                results, outcomes = await date_search.search(
                    snapshot["payload"], execution, snapshot["airline_filter"],
                    (snapshot["time_start"], snapshot["time_end"]),
                    authorized=lambda: self._valid(task_id, owner, token, active_revision),
                    stop_at_price=snapshot["max_price"], observe=observe, before_request=before_request)
                matched = bool(results and cabin_search.valid_dzd(results[0][0])
                               and results[0][0] <= snapshot["max_price"])
                failed = sum(status == "FAILED" for _, _, status, _ in outcomes)
                skipped = sum(status == "SKIPPED" for _, _, status, _ in outcomes)
                success = sum(status == "SUCCESS" for _, _, status, _ in outcomes)
                outcome = ("FOUND" if matched else "FAILED" if failed and not success and not skipped
                           else "PARTIAL" if failed or skipped else "SUCCESS")
                detail = "Some combinations failed or expired" if outcome in ("FAILED", "PARTIAL") else None
                coverage = {"combinations": [{"date": day.isoformat(), "cabin": cabin,
                              "outcome": status, "count": count} for day, cabin, status, count in outcomes],
                            "total": len(execution.dates) * len(execution.cabins)}
                expired = not matched and not dates.eligible(execution.dates)
                message = None
                if matched:
                    message = (f"🚨 ALERTE PRIX ({str(snapshot['profile_code'])[:100]}) 🚨\n"
                               f"Un vol trouvé sous {snapshot['max_price']} DZD dans vos horaires !\n\n"
                               f"{str(results[0][1])[:3500]}")
                elif expired:
                    message = "⏳ Fin du suivi : toutes les dates de départ sont expirées."
                if expired and snapshot["monitoring_deadline"] is None and active_revision == revision:
                    # Every departure elapsed before the first actual request;
                    # there is no monitoring deadline or completed cycle yet.
                    await self._finish(task_id, owner, token, revision, "EXPIRED",
                        "All departure dates expired", message)
                    return
                await tasks.record_attempt(owner, owner, task_id, active_revision, attempt_id=attempt_id,
                    executed_at=executed, outcome=outcome, observations=observations,
                    coverage=coverage, detail=detail, _execution_token=token,
                    _next_eligible_at=tasks._add_seconds(max(self.now(), executed), snapshot["interval_seconds"]),
                    _notification=message, _terminal_state="EXPIRED" if expired else None,
                    _expired_notification="⏳ Fin du suivi : toutes les dates de départ sont expirées.")
                self.db_failures.pop(task_id, None)
                committed = await tasks.get(owner, owner, task_id)
                if committed["status"] in tasks.TERMINAL:
                    self._spawn_notification(task_id)
                    return
        except asyncio.CancelledError:
            raise
        except tasks.DeadlineElapsed:
            await tasks.expire_due(self.now(), task_id=task_id)
            self._spawn_notification(task_id)
        except (tasks.Conflict, cabin_search.AccessRevoked):
            expired = await tasks.expire_due(self.now(), task_id=task_id)
            if expired:
                self._spawn_notification(task_id)
            elif not self.closed:
                self._restart.add((task_id, owner))
            return
        except (tasks.IllegalTransition, tasks.Unauthorized):
            return
        except tasks.Invalid as exc:
            try:
                snapshot = await tasks.get(owner, owner, task_id)
                eligible = dates.eligible(tuple(dates.parse_iso(day) for day in snapshot["planned_dates"]))
                if not eligible:
                    await self._finish(task_id, owner, token, snapshot["revision"], "EXPIRED",
                        "All departure dates expired",
                        "⏳ Fin du suivi : toutes les dates de départ sont expirées.")
                elif isinstance(exc, tasks.ExpiredOffer):
                    self._restart.add((task_id, owner))
                else:
                    await self._finish(task_id, owner, token, snapshot["revision"], "FAILED",
                        "Search criteria or permissions are no longer valid",
                        "❌ Suivi interrompu : critères ou autorisations devenus invalides.")
            except (tasks.TaskError, dates.DateError, sqlite3.Error):
                logger.error("Could not persist invalid task criteria")
        except sqlite3.IntegrityError:
            logger.error("Task execution persistence failed")
            try:
                snapshot = await tasks.get(owner, owner, task_id)
                if snapshot["status"] == "RUNNING":
                    await self._finish(task_id, owner, token, snapshot["revision"], "FAILED",
                        "Database integrity failure", "❌ Suivi interrompu : erreur de stockage.")
                elif snapshot["status"] in tasks.TERMINAL:
                    self._spawn_notification(task_id)
            except (tasks.TaskError, sqlite3.Error, OSError):
                logger.error("Could not persist task storage failure")
        except (sqlite3.Error, OSError):
            # The in-flight marker remains recoverable if persistence is unavailable.
            logger.error("Task execution persistence failed")
            self._retry_database(task_id, owner)
        except Exception as exc:
            logger.error("Task execution stopped unexpectedly (%s)", type(exc).__name__)
            try:
                snapshot = await tasks.get(owner, owner, task_id)
                await self._finish(task_id, owner, token, snapshot["revision"], "FAILED",
                    "Non-recoverable execution failure", "❌ Suivi interrompu : erreur technique.")
            except Exception:
                logger.error("Could not persist task execution failure")
        finally:
            if deadline_watch:
                deadline_watch.cancel()
                await asyncio.gather(deadline_watch, return_exceptions=True)
            if heartbeat:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
            try:
                await self._release(task_id, token)
            except Exception as exc:
                logger.error("Could not release task execution lease (%s, %s)",
                             type(exc).__name__, getattr(exc, "sqlite_errorname", "unknown"))

    async def _notification_loop(self, task_id):
        token = uuid.uuid4().hex
        try:
            while not self.closed:
                async with db_manager.connection() as db:
                    await db.execute("BEGIN IMMEDIATE")
                    db.row_factory = aiosqlite.Row
                    row = await (await db.execute("""SELECT n.*,u.status AS user_status
                        FROM monitoring_notifications n JOIN users u ON u.telegram_id=n.owner_id
                        WHERE n.task_id=?""", (task_id,))).fetchone()
                    if not row or row["state"] != "PENDING" or row["user_status"] != "AUTHORIZED":
                        return
                    now = self._stamp()
                    due = row["next_attempt_at"]
                    busy = row["lease_token"] and row["lease_until"] and row["lease_until"] > now
                    if due <= now and not busy:
                        await db.execute("""UPDATE monitoring_notifications SET lease_token=?,lease_until=?
                            WHERE task_id=?""", (token, self._deadline(LEASE_SECONDS), task_id))
                        await db.commit()
                        owner, part, extras, message = row["owner_id"], row["next_part"], row["extra_parts"], row["message"]
                    else:
                        await db.commit()
                        delay = POLL_SECONDS if busy else max(0, min(POLL_SECONDS,
                            (datetime.fromisoformat(due) - self.now()).total_seconds()))
                        owner = None
                if owner is None:
                    await asyncio.sleep(delay)
                    continue
                text = message if part == 0 else "🔔 Billet dispo, consulte vite le vol ci-dessus !!! 🔔"
                try:
                    # Check authorization immediately before every Telegram call.
                    async with db_manager.connection() as db:
                        allowed = await (await db.execute("""SELECT 1 FROM users u JOIN monitoring_notifications n
                            ON n.owner_id=u.telegram_id WHERE n.task_id=? AND n.lease_token=?
                            AND u.status='AUTHORIZED' AND n.state='PENDING' AND n.lease_until>?""",
                            (task_id, token, self._stamp()))).fetchone()
                    if not allowed:
                        return
                    await self.send_message(owner, text)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    async with db_manager.connection() as db:
                        await db.execute("""UPDATE monitoring_notifications SET attempts=attempts+1,
                            next_attempt_at=?,lease_token=NULL,lease_until=NULL,last_error='Delivery failed'
                            WHERE task_id=? AND lease_token=?""", (self._deadline(60), task_id, token))
                        await db.commit()
                    continue
                async with db_manager.connection() as db:
                    await db.execute("""UPDATE monitoring_notifications SET next_part=next_part+1,
                        state=CASE WHEN next_part>=extra_parts THEN 'DELIVERED' ELSE 'PENDING' END,
                        lease_token=NULL,lease_until=NULL,last_error=NULL WHERE task_id=? AND lease_token=?""",
                        (task_id, token))
                    await db.commit()
                if part >= extras:
                    return
                await asyncio.sleep(self.notification_delay)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("Monitoring notification worker failed")
        finally:
            try:
                async with db_manager.connection() as db:
                    await db.execute("""UPDATE monitoring_notifications SET lease_token=NULL,lease_until=NULL
                        WHERE task_id=? AND lease_token=?""", (task_id, token))
                    await db.commit()
            except Exception as exc:
                logger.error("Could not release notification lease (%s, %s)",
                             type(exc).__name__, getattr(exc, "sqlite_errorname", "unknown"))
