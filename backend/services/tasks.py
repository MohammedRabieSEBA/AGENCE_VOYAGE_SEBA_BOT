"""Persistent monitoring criteria and lifecycle; no scheduling or network I/O.

The authenticated actor must be supplied by the calling transport. A request
key is required for creation so retries cannot silently create duplicate tasks.
"""
import copy
import json
import logging
import math
import re
import uuid
from datetime import datetime, timedelta, timezone

import aiosqlite

from backend.database import db_manager
from backend.services import cabin_search, date_search, dates, profiles

STATES = ("CREATED", "QUEUED", "RUNNING", "PAUSED", "FOUND", "COMPLETED", "CANCELLED", "FAILED", "EXPIRED")
TERMINAL = frozenset(("FOUND", "COMPLETED", "CANCELLED", "FAILED", "EXPIRED"))
TRANSITIONS = {
    "CREATED": frozenset(("QUEUED", "RUNNING", "PAUSED", "CANCELLED", "FAILED", "EXPIRED")),
    "QUEUED": frozenset(("RUNNING", "PAUSED", "CANCELLED", "FAILED", "EXPIRED")),
    # FOUND is recorded atomically with a qualifying attempt, not asserted
    # through a bare transition.
    "RUNNING": frozenset(("PAUSED", "COMPLETED", "CANCELLED", "FAILED", "EXPIRED")),
    "PAUSED": frozenset(("QUEUED", "RUNNING", "CANCELLED", "FAILED", "EXPIRED")),
    **{state: frozenset() for state in TERMINAL},
}
OUTCOMES = frozenset(("SUCCESS", "PARTIAL", "FAILED", "INTERRUPTED", "FOUND"))
MAX_DURATION_SECONDS = 315537897599
_transition_listeners = set()
logger = logging.getLogger(__name__)


def add_transition_listener(listener):
    _transition_listeners.add(listener)


def remove_transition_listener(listener):
    _transition_listeners.discard(listener)


def _publish_transition(task_id, owner, state):
    for listener in tuple(_transition_listeners):
        try:
            listener(task_id, owner, state)
        except Exception:
            logger.exception("Task transition listener failed")


class TaskError(Exception):
    pass


class Unauthorized(TaskError):
    pass


class Missing(TaskError):
    pass


class Invalid(TaskError):
    pass


class ExpiredOffer(Invalid):
    pass


class DeadlineElapsed(Invalid):
    pass


class Conflict(TaskError):
    pass


class Duplicate(TaskError):
    pass


class IllegalTransition(TaskError):
    pass


class DuplicateAttempt(TaskError):
    pass


def utc_now():
    return datetime.now(timezone.utc)


def _stamp(value):
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise Invalid("Timestamp must include a timezone")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _add_seconds(value, seconds):
    try:
        return value + timedelta(seconds=seconds)
    except OverflowError:
        return datetime.max.replace(tzinfo=timezone.utc)


def _actor(actor, owner, as_admin):
    if (isinstance(actor, int) and actor > 9223372036854775807
            or isinstance(owner, int) and owner > 9223372036854775807):
        raise Unauthorized()
    try:
        profiles._actor(actor, owner, as_admin=as_admin)
    except profiles.Unauthorized as exc:
        raise Unauthorized() from exc


async def _permissions(db, owner):
    row = await (await db.execute(
        "SELECT max_days,max_attempts,min_interval FROM users WHERE telegram_id=? AND status='AUTHORIZED'",
        (owner,))).fetchone()
    if not row:
        raise Unauthorized()
    return row


def _key(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", value):
        raise Invalid("Invalid request identifier")
    return value


def _revision(value):
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 9223372036854775807:
        raise Invalid("Invalid revision")


def _task_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise Invalid("Invalid task identifier")


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise Invalid("Invalid price")
    try:
        result = float(value)
    except (ValueError, OverflowError):
        raise Invalid("Invalid price") from None
    if not math.isfinite(result) or result < 0:
        raise Invalid("Invalid price")
    return result


def _duration(value):
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_DURATION_SECONDS:
        raise Invalid("Invalid monitoring duration")
    return value


def _exact_deadline(start, duration):
    try:
        return start + timedelta(seconds=_duration(duration))
    except OverflowError:
        raise Invalid("Monitoring deadline exceeds the supported calendar") from None


def parse_duration(value, interval_seconds):
    """Parse legacy theoretical cycles or DD:HH:MM:SS into seconds."""
    if (isinstance(interval_seconds, bool) or not isinstance(interval_seconds, int)
            or not 1 <= interval_seconds <= 9223372036854775807):
        raise Invalid("Invalid interval")
    if not isinstance(value, str) or len(value) > 40:
        raise Invalid("Invalid monitoring duration")
    if re.fullmatch(r"[0-9]{1,19}", value):
        seconds = int(value) * interval_seconds
    elif re.fullmatch(r"[0-9]{2,19}:[0-9]{2}:[0-9]{2}:[0-9]{2}", value):
        days, hours, minutes, seconds_part = map(int, value.split(":"))
        if hours > 23 or minutes > 59 or seconds_part > 59:
            raise Invalid("Invalid monitoring duration")
        seconds = days * 86400 + hours * 3600 + minutes * 60 + seconds_part
    else:
        raise Invalid("Invalid monitoring duration")
    return _duration(seconds)


def _allowance(duration_seconds, interval_seconds):
    return (duration_seconds + interval_seconds - 1) // interval_seconds


def _settings(duration_seconds, interval_seconds, max_price, time_range, limits):
    _duration(duration_seconds)
    if (isinstance(interval_seconds, bool) or not isinstance(interval_seconds, int)
            or interval_seconds < limits[2] or interval_seconds > 9223372036854775807):
        raise Invalid("Interval is below permission")
    if _allowance(duration_seconds, interval_seconds) > limits[1]:
        raise Invalid("Theoretical attempt allowance exceeds permission")
    price = _number(max_price)
    if not isinstance(time_range, (tuple, list)) or len(time_range) != 2:
        raise Invalid("Invalid time range")
    for value in time_range:
        if not isinstance(value, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
            raise Invalid("Invalid time range")
    if time_range[0] > time_range[1]:
        raise Invalid("Invalid time range")
    return price, tuple(time_range)


def _json(value):
    try:
        raw = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if json.loads(raw) != value:
            raise ValueError
        return raw
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise Invalid("Invalid JSON data") from None


def _task(row):
    result = dict(row)
    for field in ("payload", "planned_dates", "resolved_cabins"):
        result[field] = json.loads(result[field])
    return result


async def _row(db, owner, task_id):
    _task_id(task_id)
    db.row_factory = aiosqlite.Row
    row = await (await db.execute("SELECT * FROM monitoring_tasks WHERE task_id=? AND owner_id=?",
                                  (task_id, owner))).fetchone()
    if not row:
        raise Missing()
    return row


async def _history(db, task_id, actor, action, timestamp):
    row = await (await db.execute("SELECT * FROM monitoring_tasks WHERE task_id=?", (task_id,))).fetchone()
    snapshot = _task(row)
    await db.execute("""INSERT INTO monitoring_task_history(task_id,revision,action,actor_id,recorded_at,snapshot)
                        VALUES(?,?,?,?,?,?)""",
                     (task_id, row["revision"], action, actor, timestamp, _json(snapshot)))


async def _admin_audit(db, actor, owner, task_id, action, timestamp, *, source_task_id=None):
    """Commit a minimal administrator audit record with the task mutation."""
    fields = {"task_id": task_id}
    if source_task_id is not None:
        fields["source_task_id"] = source_task_id
    await db.execute("""INSERT INTO admin_audit(actor_id,target_id,action,fields,created_at)
                        VALUES(?,?,?,?,?)""",
                     (actor, owner, action, _json(fields), timestamp))


async def _execution(payload, airline, owner, limit):
    try:
        await profiles._validate(payload, airline, limit)
        execution = await date_search.prepare(payload, owner, allow_elapsed=True)
    except (profiles.ProfileError, dates.DateError, cabin_search.SelectionError) as exc:
        raise Invalid("Invalid or unauthorized search criteria") from exc
    # The execution proof is process-local and is deliberately never stored.
    return ([day.isoformat() for day in execution.dates], list(execution.cabins), execution.classification)


async def create_from_profile(actor, owner, profile_code, *, request_key, max_attempts=None,
                              duration_seconds=None, interval_seconds, max_price, time_range, as_admin=False,
                              expected_profile_revision=None, _launch=False):
    _actor(actor, owner, as_admin)
    _key(request_key)
    if not isinstance(profile_code, str):
        raise Invalid("Invalid profile")
    if (max_attempts is None) == (duration_seconds is None):
        raise Invalid("Specify a duration or legacy theoretical attempts")
    if max_attempts is not None:
        if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1:
            raise Invalid("Invalid theoretical attempts")
        duration_seconds = parse_duration(str(max_attempts), interval_seconds)
    _duration(duration_seconds)
    _exact_deadline(utc_now(), duration_seconds)
    task_id = uuid.uuid4().hex
    async with db_manager.connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        _actor(actor, owner, as_admin)
        limits = await _permissions(db, owner)
        price, times = _settings(duration_seconds, interval_seconds, max_price, time_range, limits)
        allowance = _allowance(duration_seconds, interval_seconds)
        if await (await db.execute("SELECT 1 FROM monitoring_tasks WHERE owner_id=? AND request_key=?",
                                   (owner, request_key))).fetchone():
            raise Duplicate()
        row = await (await db.execute(
            "SELECT payload,airline_filter,revision FROM profiles WHERE user_id=? AND profile_code=? AND lifecycle='ACTIVE'",
            (owner, profile_code))).fetchone()
        if not row:
            raise Missing()
        if expected_profile_revision is not None and row[2] != expected_profile_revision:
            raise Conflict("Profile changed")
        try:
            payload = profiles._decode(row[0])
        except profiles.Invalid as exc:
            raise Invalid("Invalid profile") from exc
        planned, cabins, classification = await _execution(payload, row[1], owner, limits[0])
        _actor(actor, owner, as_admin)
        timestamp = _stamp(utc_now())
        await db.execute("""INSERT INTO monitoring_tasks(
            task_id,owner_id,profile_code,request_key,payload,airline_filter,planned_dates,resolved_cabins,
            classification,max_attempts,interval_seconds,max_price,time_start,time_end,status,created_at,updated_at,started_at,
            duration_seconds)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (task_id, owner, profile_code, request_key, _json(payload), row[1], _json(planned),
             _json(cabins), classification, allowance, interval_seconds, price, *times,
             "RUNNING" if _launch else "CREATED", timestamp, timestamp, timestamp if _launch else None,
             duration_seconds))
        db.row_factory = aiosqlite.Row
        await _history(db, task_id, actor, "CREATED", timestamp)
        if as_admin:
            await _admin_audit(db, actor, owner, task_id, "TASK_CREATED", timestamp)
        await db.commit()
    return task_id


async def by_request(actor, owner, request_key, *, as_admin=False):
    _actor(actor, owner, as_admin)
    _key(request_key)
    async with db_manager.connection() as db:
        await _permissions(db, owner)
        db.row_factory = aiosqlite.Row
        row = await (await db.execute(
            "SELECT * FROM monitoring_tasks WHERE owner_id=? AND request_key=?", (owner, request_key))).fetchone()
        if not row:
            raise Missing()
        _actor(actor, owner, as_admin)
        return _task(row)


async def get(actor, owner, task_id, *, as_admin=False):
    _actor(actor, owner, as_admin)
    async with db_manager.connection() as db:
        await db.execute("BEGIN")
        await _permissions(db, owner)
        row = await _row(db, owner, task_id)
        result = _task(row)
        _actor(actor, owner, as_admin)
        return result


async def list_tasks(actor, owner, *, as_admin=False):
    _actor(actor, owner, as_admin)
    async with db_manager.connection() as db:
        await db.execute("BEGIN")
        await _permissions(db, owner)
        db.row_factory = aiosqlite.Row
        rows = await (await db.execute(
            "SELECT * FROM monitoring_tasks WHERE owner_id=? ORDER BY created_at,task_id", (owner,))).fetchall()
        _actor(actor, owner, as_admin)
        return [_task(row) for row in rows]


async def admin_catalog(actor, *, owner=None, status=None, task_id=None):
    """Allowlisted historical reads, including tasks of revoked users."""
    _actor(actor, actor, True)
    if owner is not None:
        _actor(actor, owner, True)
    if status is not None and status not in STATES:
        raise Invalid("Invalid task status")
    if task_id is not None:
        _task_id(task_id)
    clauses, values = [], []
    for column, value in (("t.owner_id", owner), ("t.status", status), ("t.task_id", task_id)):
        if value is not None:
            clauses.append(column + "=?")
            values.append(value)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    async with db_manager.connection() as db:
        await db.execute("BEGIN")
        db.row_factory = aiosqlite.Row
        rows = await (await db.execute("""SELECT t.*,u.full_name AS owner_name,
            u.first_name AS owner_first_name,u.status AS owner_status
            FROM monitoring_tasks t JOIN users u ON u.telegram_id=t.owner_id""" + where +
            " ORDER BY t.created_at DESC,t.task_id DESC", values)).fetchall()
        _actor(actor, actor, True)
        return [_task(row) for row in rows]


async def admin_get(actor, owner, task_id):
    """Read one owner-bound task without requiring its owner to remain active."""
    _actor(actor, owner, True)
    async with db_manager.connection() as db:
        await db.execute("BEGIN")
        row = await _row(db, owner, task_id)
        result = _task(row)
        _actor(actor, owner, True)
        return result


async def update(actor, owner, task_id, revision, *, payload, airline, max_attempts=None,
                 duration_seconds=None, interval_seconds, max_price, time_range, as_admin=False,
                 _controls_only=False):
    _actor(actor, owner, as_admin)
    _revision(revision)
    payload = copy.deepcopy(payload)
    async with db_manager.connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        _actor(actor, owner, as_admin)
        limits = await _permissions(db, owner)
        row = await _row(db, owner, task_id)
        if row["revision"] != revision:
            raise Conflict()
        if row["status"] not in (("CREATED", "PAUSED", "RUNNING") if _controls_only else ("CREATED", "PAUSED")):
            raise IllegalTransition("Task cannot be edited in this state")
        if _controls_only and (payload != json.loads(row["payload"]) or airline != row["airline_filter"]
                               or max_attempts is not None or duration_seconds is not None):
            raise Invalid("Only monitoring controls can be changed")
        if max_attempts is not None and duration_seconds is not None:
            raise Invalid("Specify only one duration")
        if max_attempts is not None and (isinstance(max_attempts, bool) or not isinstance(max_attempts, int)
                                         or max_attempts < 1):
            raise Invalid("Invalid theoretical attempts")
        now = utc_now()
        if row["monitoring_deadline"] and row["monitoring_deadline"] <= _stamp(now):
            await _expire_row(db, row, _stamp(now))
            await db.commit()
            _publish_transition(task_id, owner, "EXPIRED")
            raise DeadlineElapsed("Monitoring duration expired")
        if duration_seconds is None:
            if interval_seconds != row["interval_seconds"]:
                # The caller may pass either the old allowance or the
                # recalculated allowance while editing the interval. Neither
                # form is an implicit request to extend the duration.
                if (max_attempts is not None and
                        max_attempts not in (row["max_attempts"],
                                             _allowance(row["duration_seconds"], interval_seconds)
                                             if isinstance(interval_seconds, int) and not isinstance(interval_seconds, bool)
                                             and interval_seconds > 0 else None)):
                    raise Invalid("Specify duration explicitly when changing the interval")
                duration_seconds = row["duration_seconds"]
            elif max_attempts is None or max_attempts == row["max_attempts"]:
                duration_seconds = row["duration_seconds"]
            else:
                duration_seconds = parse_duration(str(max_attempts), interval_seconds)
        price, times = _settings(duration_seconds, interval_seconds, max_price, time_range, limits)
        allowance = _allowance(duration_seconds, interval_seconds)
        deadline = row["monitoring_deadline"]
        if row["first_execution_started_at"] and duration_seconds != row["duration_seconds"]:
            deadline = _stamp(_exact_deadline(datetime.fromisoformat(row["first_execution_started_at"]),
                                              duration_seconds))
            if deadline <= _stamp(now):
                raise Invalid("Updated duration has already elapsed")
        elif not row["first_execution_started_at"]:
            _exact_deadline(now, duration_seconds)
        planned, cabins, classification = await _execution(payload, airline, owner, limits[0])
        if _controls_only:
            captured_dates = json.loads(row["planned_dates"])
            captured_cabins = json.loads(row["resolved_cabins"])
            if (planned != captured_dates or classification != row["classification"]
                    or not set(captured_cabins).issubset(cabins)):
                raise Invalid("Captured execution is no longer available")
            cabins = captured_cabins
        _actor(actor, owner, as_admin)
        timestamp = _stamp(now)
        next_eligible = row["next_eligible_at"]
        if interval_seconds != row["interval_seconds"] and (next_eligible or row["last_execution_at"]):
            try:
                if next_eligible:
                    base = datetime.fromisoformat(next_eligible) - timedelta(seconds=row["interval_seconds"])
                else:
                    last = await (await db.execute("""SELECT recorded_at FROM monitoring_task_history
                        WHERE task_id=? AND action='ATTEMPT' ORDER BY revision DESC LIMIT 1""", (task_id,))).fetchone()
                    base = datetime.fromisoformat(max(row["last_execution_at"], last[0])
                                                  if last else row["last_execution_at"])
                next_eligible = _stamp(_add_seconds(base, interval_seconds))
            except OverflowError:
                raise Invalid("Interval exceeds supported calendar") from None
        await db.execute("""UPDATE monitoring_tasks SET payload=?,airline_filter=?,planned_dates=?,resolved_cabins=?,
            classification=?,max_attempts=?,interval_seconds=?,max_price=?,time_start=?,time_end=?,
            next_eligible_at=?,duration_seconds=?,monitoring_deadline=?,updated_at=?,revision=revision+1
            WHERE task_id=? AND owner_id=? AND revision=?""",
            (_json(payload), airline, _json(planned), _json(cabins), classification, allowance,
             interval_seconds, price, *times, next_eligible, duration_seconds, deadline, timestamp, task_id, owner, revision))
        await _history(db, task_id, actor, "UPDATED", timestamp)
        if as_admin:
            await _admin_audit(db, actor, owner, task_id, "TASK_UPDATED", timestamp)
        await db.commit()
        running = row["status"] == "RUNNING"
    if running:
        _publish_transition(task_id, owner, "REVISED")


async def update_controls(actor, owner, task_id, revision, *, max_price=None,
                          interval_seconds=None, time_range=None, as_admin=False):
    """Revision-fenced control edits preserve the captured search and duration."""
    row = await get(actor, owner, task_id, as_admin=as_admin)
    if row["revision"] != revision:
        raise Conflict()
    await update(actor, owner, task_id, revision, payload=row["payload"], airline=row["airline_filter"],
                 interval_seconds=row["interval_seconds"] if interval_seconds is None else interval_seconds,
                 max_price=row["max_price"] if max_price is None else max_price,
                 time_range=(row["time_start"], row["time_end"]) if time_range is None else time_range,
                 as_admin=as_admin, _controls_only=True)


async def extend(actor, owner, task_id, revision, additional_seconds, *, as_admin=False):
    """Increase a task's authorized duration without reactivating expired work."""
    _actor(actor, owner, as_admin)
    _revision(revision)
    _duration(additional_seconds)
    async with db_manager.connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        limits = await _permissions(db, owner)
        row = await _row(db, owner, task_id)
        if row["revision"] != revision:
            raise Conflict()
        if row["status"] not in ("CREATED", "PAUSED", "RUNNING"):
            raise IllegalTransition("Task cannot be extended in this state")
        now = utc_now()
        if row["monitoring_deadline"] and row["monitoring_deadline"] <= _stamp(now):
            await _expire_row(db, row, _stamp(now))
            await db.commit()
            _publish_transition(task_id, owner, "EXPIRED")
            raise DeadlineElapsed("Monitoring duration expired")
        duration = _duration(row["duration_seconds"] + additional_seconds)
        _settings(duration, row["interval_seconds"], row["max_price"],
                  (row["time_start"], row["time_end"]), limits)
        if row["first_execution_started_at"]:
            deadline = _stamp(_exact_deadline(datetime.fromisoformat(row["first_execution_started_at"]), duration))
        else:
            _exact_deadline(now, duration)
            deadline = None
        _actor(actor, owner, as_admin)
        timestamp = _stamp(now)
        await db.execute("""UPDATE monitoring_tasks SET duration_seconds=?,max_attempts=?,monitoring_deadline=?,
            updated_at=?,revision=revision+1 WHERE task_id=? AND owner_id=? AND revision=?""",
            (duration, _allowance(duration, row["interval_seconds"]), deadline,
             timestamp, task_id, owner, revision))
        await _history(db, task_id, actor, "EXTENDED", timestamp)
        if as_admin:
            await _admin_audit(db, actor, owner, task_id, "TASK_EXTENDED", timestamp)
        await db.commit()
        running = row["status"] == "RUNNING"
    if running:
        _publish_transition(task_id, owner, "REVISED")


async def transition(actor, owner, task_id, revision, target, *, reason=None, next_eligible_at=None, as_admin=False):
    _actor(actor, owner, as_admin)
    _revision(revision)
    if target not in STATES:
        raise Invalid("Invalid lifecycle state")
    if reason is not None and (not isinstance(reason, str) or not reason.strip() or len(reason) > 1000):
        raise Invalid("Invalid reason")
    if target in TERMINAL and not reason:
        raise Invalid("A terminal reason is required")
    if next_eligible_at is not None and target != "QUEUED":
        raise Invalid("Next execution applies only to queued tasks")
    next_stamp = _stamp(next_eligible_at) if next_eligible_at is not None else None
    async with db_manager.connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        _actor(actor, owner, as_admin)
        limits = await _permissions(db, owner)
        row = await _row(db, owner, task_id)
        if row["revision"] != revision:
            raise Conflict()
        if target not in TRANSITIONS[row["status"]]:
            raise IllegalTransition()
        expired_at = _stamp(utc_now())
        if row["monitoring_deadline"] and row["monitoring_deadline"] <= expired_at:
            await _expire_row(db, row, expired_at)
            await db.commit()
            _publish_transition(task_id, owner, "EXPIRED")
            raise DeadlineElapsed("Monitoring duration expired")
        if target in ("RUNNING", "QUEUED"):
            _settings(row["duration_seconds"], row["interval_seconds"], row["max_price"],
                      (row["time_start"], row["time_end"]), limits)
            planned, selected, classification = await _execution(
                json.loads(row["payload"]), row["airline_filter"], owner, limits[0])
            if (planned != json.loads(row["planned_dates"]) or classification != row["classification"]
                    or not set(json.loads(row["resolved_cabins"])).issubset(selected)):
                raise Invalid("Captured execution is no longer available")
        _actor(actor, owner, as_admin)
        now = utc_now()
        timestamp = _stamp(now)
        if target != "RUNNING":
            interrupted = await _interrupt_execution(db, task_id, "Task state changed")
            if target == "PAUSED" and interrupted:
                deadline = _stamp(_add_seconds(now, row["interval_seconds"]))
                next_stamp = max(row["next_eligible_at"] or deadline, deadline)
        # A pause or resume does not erase the durable interval deadline.
        if next_stamp is None and target in ("PAUSED", "RUNNING"):
            next_stamp = row["next_eligible_at"]
        await db.execute("""UPDATE monitoring_tasks SET status=?,reason=?,next_eligible_at=?,
            started_at=CASE WHEN ?='RUNNING' THEN coalesce(started_at,?) ELSE started_at END,
            paused_at=CASE WHEN ?='PAUSED' THEN ? ELSE paused_at END,
            completed_at=CASE WHEN ? IN ('FOUND','COMPLETED','CANCELLED','FAILED','EXPIRED') THEN ? ELSE completed_at END,
            updated_at=?,revision=revision+1 WHERE task_id=? AND owner_id=? AND revision=?""",
            (target, reason, next_stamp, target, timestamp, target, timestamp, target, timestamp,
             timestamp, task_id, owner, revision))
        await _history(db, task_id, actor, "TRANSITION", timestamp)
        if as_admin:
            await _admin_audit(db, actor, owner, task_id, "TASK_" + target, timestamp)
        await db.commit()
    _publish_transition(task_id, owner, target)


async def _interrupt_execution(db, task_id, detail):
    """Finalize a durable in-flight marker without counting it as completed."""
    row = await (await db.execute("""SELECT attempt_id,attempt_revision,attempt_started_at
        FROM monitoring_execution WHERE task_id=?""", (task_id,))).fetchone()
    if not row:
        return False
    interrupted = row[0] is not None
    if row[0] is not None:
        sequence = (await (await db.execute(
            "SELECT coalesce(max(sequence),0)+1 FROM monitoring_attempts WHERE task_id=?",
            (task_id,))).fetchone())[0]
        await db.execute("""INSERT OR IGNORE INTO monitoring_attempts
            (attempt_id,task_id,sequence,executed_at,task_revision,outcome,coverage,detail)
            VALUES(?,?,?,?,?,'INTERRUPTED','{}',?)""",
            (row[0], task_id, sequence, row[2], row[1], detail))
    await db.execute("""UPDATE monitoring_execution SET lease_token=NULL,lease_until=NULL,
        attempt_id=NULL,attempt_revision=NULL,attempt_started_at=NULL WHERE task_id=?""", (task_id,))
    return interrupted


async def _expire_row(db, row, timestamp):
    await _interrupt_execution(db, row["task_id"], "Monitoring duration elapsed")
    await db.execute("""UPDATE monitoring_tasks SET status='EXPIRED',reason='Monitoring duration elapsed',
        completed_at=?,updated_at=?,next_eligible_at=NULL,revision=revision+1 WHERE task_id=?""",
        (timestamp, timestamp, row["task_id"]))
    await _history(db, row["task_id"], row["owner_id"], "DURATION_EXPIRED", timestamp)
    coverage = await (await db.execute("""SELECT count(*),
        sum(CASE WHEN outcome IN ('PARTIAL','FAILED','INTERRUPTED') THEN 1 ELSE 0 END)
        FROM monitoring_attempts WHERE task_id=?""", (row["task_id"],))).fetchone()
    incomplete = not coverage[0] or bool(coverage[1])
    message = (f"⚠️ Fin du suivi pour {str(row['profile_code'])[:100]} : durée écoulée. "
               "Des erreurs ou interruptions ont rendu la surveillance incomplète." if incomplete else
               f"🏁 Fin du suivi pour {str(row['profile_code'])[:100]} : durée écoulée. Aucun vol trouvé.")
    await db.execute("""INSERT OR IGNORE INTO monitoring_notifications
        (task_id,owner_id,message,next_attempt_at) VALUES(?,?,?,?)""",
        (row["task_id"], row["owner_id"], message, timestamp))


async def expire_due(now=None, *, task_id=None):
    """Atomically expire due running, paused or previously started queued tasks."""
    timestamp = _stamp(now or utc_now())
    if task_id is not None:
        _task_id(task_id)
    expired = []
    async with db_manager.connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        db.row_factory = aiosqlite.Row
        sql = """SELECT * FROM monitoring_tasks WHERE status IN ('RUNNING','PAUSED','QUEUED')
                 AND monitoring_deadline IS NOT NULL AND monitoring_deadline<=?"""
        args = [timestamp]
        if task_id is not None:
            sql += " AND task_id=?"
            args.append(task_id)
        rows = await (await db.execute(sql, args)).fetchall()
        for row in rows:
            await _expire_row(db, row, timestamp)
            expired.append((row["task_id"], row["owner_id"]))
        await db.commit()
    for current, owner in expired:
        _publish_transition(current, owner, "EXPIRED")
    return len(expired)


async def _revoke_running(db, owner, actor):
    """Cancel running intent in the same transaction as authorization revocation."""
    db.row_factory = aiosqlite.Row
    rows = await (await db.execute(
        "SELECT task_id FROM monitoring_tasks WHERE owner_id=? AND status='RUNNING'", (owner,))).fetchall()
    timestamp = _stamp(utc_now())
    for row in rows:
        task_id = row["task_id"]
        await _interrupt_execution(db, task_id, "Authorization revoked")
        await db.execute("""UPDATE monitoring_tasks SET status='CANCELLED',reason='Authorization revoked',
            completed_at=?,updated_at=?,next_eligible_at=NULL,revision=revision+1 WHERE task_id=?""",
            (timestamp, timestamp, task_id))
        await _history(db, task_id, actor, "AUTHORIZATION_REVOKED", timestamp)
        await _admin_audit(db, actor, owner, task_id, "TASK_AUTHORIZATION_REVOKED", timestamp)


async def prepare_recovery(actor, owner, task_id, *, as_admin=False):
    """Revalidate a durable snapshot without storing a process-local proof."""
    _actor(actor, owner, as_admin)
    async with db_manager.connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        _actor(actor, owner, as_admin)
        limits = await _permissions(db, owner)
        row = await _row(db, owner, task_id)
        if row["status"] in TERMINAL:
            raise IllegalTransition("Terminal task")
        timestamp = _stamp(utc_now())
        if row["monitoring_deadline"] and row["monitoring_deadline"] <= timestamp:
            await _expire_row(db, row, timestamp)
            await db.commit()
            _publish_transition(task_id, owner, "EXPIRED")
            raise DeadlineElapsed("Monitoring duration expired")
        _settings(row["duration_seconds"], row["interval_seconds"], row["max_price"],
                  (row["time_start"], row["time_end"]), limits)
        planned, selected, classification = await _execution(
            json.loads(row["payload"]), row["airline_filter"], owner, limits[0])
        if (planned != json.loads(row["planned_dates"]) or classification != row["classification"]
                or not set(json.loads(row["resolved_cabins"])).issubset(selected)):
            raise Invalid("Captured execution is no longer available")
        _actor(actor, owner, as_admin)
        result = _task(row)
        await db.commit()
        return result


def _observations(values, row, outcome):
    if not isinstance(values, list):
        raise Invalid("Invalid observations")
    expected = {(day, cabin) for day in json.loads(row["planned_dates"])
                for cabin in json.loads(row["resolved_cabins"])}
    by_pair, seen, records = {}, set(), []
    qualifying = False
    for item in values:
        if not isinstance(item, dict) or set(item) - {"departure_date", "cabin", "outcome", "lowest_price", "currency", "flight"}:
            raise Invalid("Invalid observation")
        pair = (item.get("departure_date"), item.get("cabin"))
        status = item.get("outcome")
        if (not all(isinstance(value, str) for value in pair) or not isinstance(status, str)
                or pair not in expected or status not in ("SUCCESS", "FAILED", "SKIPPED")):
            raise Invalid("Invalid combination outcome")
        if pair in by_pair and by_pair[pair] != status:
            raise Invalid("Conflicting combination outcomes")
        by_pair[pair] = status
        price, currency, flight = item.get("lowest_price"), item.get("currency"), item.get("flight")
        if price is None:
            if currency is not None or flight is not None:
                raise Invalid("Price and currency must be paired")
        else:
            price = _number(price)
            if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
                raise Invalid("Invalid currency")
            if status != "SUCCESS":
                raise Invalid("Failed combinations cannot report a price")
            if flight is not None and not isinstance(flight, dict):
                raise Invalid("Invalid flight")
            if currency == "DZD" and price <= row["max_price"] and flight is not None:
                qualifying = True
        key = (*pair, currency)
        if key in seen:
            raise Invalid("Duplicate observation")
        seen.add(key)
        records.append((*pair, status, price, currency, _json(flight) if flight is not None else None))
    if outcome == "SUCCESS" and (set(by_pair) != expected or any(v != "SUCCESS" for v in by_pair.values())):
        raise Invalid("Successful cycle requires complete successful coverage")
    if outcome == "PARTIAL" and set(by_pair) == expected and all(v == "SUCCESS" for v in by_pair.values()):
        raise Invalid("Partial cycle must have incomplete coverage")
    if outcome == "FAILED" and any(v == "SUCCESS" for v in by_pair.values()):
        raise Invalid("Failed cycle cannot include successful combinations")
    if outcome == "FOUND" and not qualifying:
        raise Invalid("A comparable qualifying flight is required")
    return records


async def record_attempt(actor, owner, task_id, revision, *, attempt_id, executed_at,
                         outcome, observations, coverage, detail=None, as_admin=False,
                         _execution_token=None, _next_eligible_at=None, _notification=None,
                         _terminal_state=None, _expired_notification=None):
    _actor(actor, owner, as_admin)
    _revision(revision)
    _key(attempt_id)
    if not isinstance(outcome, str) or outcome not in OUTCOMES or not isinstance(coverage, dict):
        raise Invalid("Invalid cycle outcome")
    if detail is not None and (not isinstance(detail, str) or not detail.strip() or len(detail) > 2000):
        raise Invalid("Invalid cycle detail")
    if outcome in ("FAILED", "PARTIAL", "INTERRUPTED") and not detail:
        raise Invalid("Incomplete cycles require a detail")
    executed = _stamp(executed_at)
    coverage_json = _json(copy.deepcopy(coverage))
    observations = copy.deepcopy(observations)
    async with db_manager.connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        _actor(actor, owner, as_admin)
        limits = await _permissions(db, owner)
        row = await _row(db, owner, task_id)
        if await (await db.execute("SELECT 1 FROM monitoring_attempts WHERE task_id=? AND attempt_id=?",
                                   (task_id, attempt_id))).fetchone():
            raise DuplicateAttempt()
        if row["revision"] != revision:
            raise Conflict()
        if row["status"] != "RUNNING":
            raise IllegalTransition("Attempts require a running task")
        runtime = await (await db.execute("""SELECT lease_token,lease_until,attempt_id,attempt_revision
            FROM monitoring_execution WHERE task_id=?""", (task_id,))).fetchone()
        if _execution_token is None:
            if runtime and (runtime[0] is not None or runtime[2] is not None):
                raise Conflict("Task is owned by an execution controller")
        elif (not runtime or runtime[0] != _execution_token or not runtime[1]
              or runtime[1] <= _stamp(utc_now()) or runtime[2] != attempt_id or runtime[3] != revision):
            raise Conflict("Execution ownership was lost")
        if _execution_token is not None:
            if not row["monitoring_deadline"] or row["monitoring_deadline"] <= _stamp(utc_now()):
                raise DeadlineElapsed("Monitoring duration expired")
            _settings(row["duration_seconds"], row["interval_seconds"], row["max_price"],
                      (row["time_start"], row["time_end"]), limits)
            payload = json.loads(row["payload"])
            try:
                planned = dates.plan(payload, limits[0])
                selected, classification = await cabin_search.resolve(payload)
            except (dates.DateError, cabin_search.SelectionError) as exc:
                raise Invalid("Search permissions or configuration changed") from exc
            if ([day.isoformat() for day in planned] != json.loads(row["planned_dates"])
                    or classification != row["classification"]
                    or not set(json.loads(row["resolved_cabins"])).issubset(selected)):
                raise Invalid("Captured execution is no longer available")
            if outcome != "FOUND" and not dates.eligible(planned):
                _terminal_state = "EXPIRED"
                if _expired_notification is not None:
                    _notification = _expired_notification
        if row["last_execution_at"] is not None and executed < row["last_execution_at"]:
            raise Invalid("Attempt timestamp precedes the previous attempt")
        if _execution_token is not None and row["monitoring_deadline"] <= _stamp(utc_now()):
            raise DeadlineElapsed("Monitoring duration expired")
        records = _observations(observations, row, outcome)
        if _execution_token is not None and outcome == "FOUND":
            today = dates.today().isoformat()
            if not any(record[0] >= today and record[3] is not None and record[3] <= row["max_price"]
                       and record[4] == "DZD" and record[5] is not None for record in records):
                raise ExpiredOffer("Qualifying departure expired before commit")
        sequence = (await (await db.execute(
            "SELECT coalesce(max(sequence),0)+1 FROM monitoring_attempts WHERE task_id=?", (task_id,))).fetchone())[0]
        timestamp = _stamp(utc_now())
        await db.execute("""INSERT INTO monitoring_attempts(attempt_id,task_id,sequence,executed_at,task_revision,outcome,coverage,detail)
                            VALUES(?,?,?,?,?,?,?,?)""",
                         (attempt_id, task_id, sequence, executed, revision, outcome, coverage_json, detail))
        await db.executemany("""INSERT INTO monitoring_observations
            (task_id,attempt_id,departure_date,cabin,outcome,lowest_price,currency,flight) VALUES(?,?,?,?,?,?,?,?)""",
            [(task_id, attempt_id, *record) for record in records])
        completed = 0 if outcome == "INTERRUPTED" else 1
        terminal = outcome == "FOUND"
        next_stamp = _stamp(_next_eligible_at) if _next_eligible_at is not None else None
        if _terminal_state not in (None, "EXPIRED") or (_terminal_state and not _execution_token):
            raise Invalid("Invalid execution terminal state")
        state = "FOUND" if terminal else _terminal_state if _terminal_state else "RUNNING"
        reason = ("Qualifying offer" if terminal else "All departure dates expired" if state == "EXPIRED"
                  else row["reason"])
        if _notification is not None and (not isinstance(_notification, str) or not _notification.strip()
                                           or len(_notification) > 16000 or state == "RUNNING"):
            raise Invalid("Invalid notification")
        _actor(actor, owner, as_admin)
        await db.execute("""UPDATE monitoring_tasks SET completed_attempts=completed_attempts+?,
            last_execution_at=?,status=?,reason=?,
            completed_at=CASE WHEN ? != 'RUNNING' THEN ? ELSE completed_at END,
            next_eligible_at=?,updated_at=?,revision=revision+1
            WHERE task_id=? AND owner_id=? AND revision=?""",
            (completed, executed, state, reason, state, timestamp,
             next_stamp if state == "RUNNING" else None, timestamp, task_id, owner, revision))
        await _history(db, task_id, actor, "ATTEMPT", timestamp)
        if _execution_token is not None:
            await db.execute("""UPDATE monitoring_execution SET attempt_id=NULL,attempt_revision=NULL,
                attempt_started_at=NULL WHERE task_id=? AND lease_token=?""", (task_id, _execution_token))
        if _notification is not None:
            await db.execute("""INSERT INTO monitoring_notifications(task_id,owner_id,message,next_attempt_at,extra_parts)
                VALUES(?,?,?,?,?)""", (task_id, owner, _notification, timestamp, 5 if state == "FOUND" else 0))
        if _execution_token is not None and row["monitoring_deadline"] <= _stamp(utc_now()):
            raise DeadlineElapsed("Monitoring duration expired")
        await db.commit()
        return sequence


async def history(actor, owner, task_id, *, as_admin=False):
    _actor(actor, owner, as_admin)
    async with db_manager.connection() as db:
        await db.execute("BEGIN")
        await _permissions(db, owner)
        await _row(db, owner, task_id)
        rows = await (await db.execute("""SELECT revision,action,actor_id,recorded_at,snapshot
            FROM monitoring_task_history WHERE task_id=? ORDER BY revision""", (task_id,))).fetchall()
        _actor(actor, owner, as_admin)
        return [{"revision": r[0], "action": r[1], "actor_id": r[2], "recorded_at": r[3],
                 "snapshot": json.loads(r[4])} for r in rows]


async def _attempt_rows(db, task_id):
    rows = await (await db.execute("""SELECT attempt_id,sequence,executed_at,outcome,coverage,detail,task_revision
            FROM monitoring_attempts WHERE task_id=? ORDER BY sequence""", (task_id,))).fetchall()
    result = []
    for row in rows:
        entries = await (await db.execute("""SELECT departure_date,cabin,outcome,lowest_price,currency,flight
                FROM monitoring_observations WHERE task_id=? AND attempt_id=? ORDER BY id""", (task_id, row[0]))).fetchall()
        result.append({"attempt_id": row[0], "sequence": row[1], "executed_at": row[2],
                       "outcome": row[3], "coverage": json.loads(row[4]), "detail": row[5], "task_revision": row[6],
                       "observations": [{"departure_date": e[0], "cabin": e[1], "outcome": e[2],
                                          "lowest_price": e[3], "currency": e[4],
                                          "flight": json.loads(e[5]) if e[5] else None} for e in entries]})
    return result


async def attempts(actor, owner, task_id, *, as_admin=False):
    _actor(actor, owner, as_admin)
    async with db_manager.connection() as db:
        await db.execute("BEGIN")
        await _permissions(db, owner)
        await _row(db, owner, task_id)
        result = await _attempt_rows(db, task_id)
        _actor(actor, owner, as_admin)
        return result


async def admin_attempts(actor, owner, task_id):
    _actor(actor, owner, True)
    async with db_manager.connection() as db:
        await db.execute("BEGIN")
        await _row(db, owner, task_id)
        result = await _attempt_rows(db, task_id)
        _actor(actor, owner, True)
        return result


async def relaunch(actor, owner, task_id, *, request_key, as_admin=False,
                   expected_revision=None, _launch=False):
    """Create a linked task, optionally starting it in the same transaction."""
    _actor(actor, owner, as_admin)
    _key(request_key)
    if expected_revision is not None:
        _revision(expected_revision)
    new_id = uuid.uuid4().hex
    async with db_manager.connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        _actor(actor, owner, as_admin)
        limits = await _permissions(db, owner)
        row = await _row(db, owner, task_id)
        if expected_revision is not None and row["revision"] != expected_revision:
            raise Conflict()
        if row["status"] not in TERMINAL:
            raise IllegalTransition("Only a terminal task can be relaunched")
        if await (await db.execute("SELECT 1 FROM monitoring_tasks WHERE owner_id=? AND request_key=?",
                                   (owner, request_key))).fetchone():
            raise Duplicate()
        _settings(row["duration_seconds"], row["interval_seconds"], row["max_price"],
                  (row["time_start"], row["time_end"]), limits)
        _exact_deadline(utc_now(), row["duration_seconds"])
        payload = json.loads(row["payload"])
        planned, cabins, classification = await _execution(payload, row["airline_filter"], owner, limits[0])
        _actor(actor, owner, as_admin)
        timestamp = _stamp(utc_now())
        await db.execute("""INSERT INTO monitoring_tasks(
            task_id,owner_id,profile_code,parent_task_id,request_key,payload,airline_filter,planned_dates,
            resolved_cabins,classification,max_attempts,interval_seconds,max_price,time_start,time_end,
            status,created_at,updated_at,started_at,duration_seconds) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (new_id, owner, row["profile_code"], task_id, request_key, _json(payload), row["airline_filter"],
             _json(planned), _json(cabins), classification, row["max_attempts"], row["interval_seconds"],
             row["max_price"], row["time_start"], row["time_end"], "RUNNING" if _launch else "CREATED",
             timestamp, timestamp, timestamp if _launch else None, row["duration_seconds"]))
        await _history(db, new_id, actor, "RELAUNCHED", timestamp)
        if as_admin:
            await _admin_audit(db, actor, owner, new_id, "TASK_RELAUNCHED", timestamp,
                               source_task_id=task_id)
        await db.commit()
    if _launch:
        _publish_transition(new_id, owner, "RUNNING")
    return new_id
