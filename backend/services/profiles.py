"""Ownership-aware profile operations and independently captured executions.

``actor`` must be supplied by an authenticated transport, never by callback
data. Administrators may name another owner but cannot transfer ownership.
"""
import asyncio
import copy
import json
import logging
import re
from dataclasses import dataclass

from backend.config import admin_ids
from backend.database import db_manager
from backend.services import cabin_search, date_search, dates


class ProfileError(Exception):
    pass


class Unauthorized(ProfileError):
    pass


class Duplicate(ProfileError):
    pass


class Missing(ProfileError):
    pass


class Expired(ProfileError):
    pass


class Conflict(ProfileError):
    pass


class Invalid(ProfileError):
    pass


@dataclass(frozen=True)
class Snapshot:
    payload: dict
    airline: str | None
    execution: date_search.Execution


def _actor(actor, owner, *, as_admin=False):
    if (isinstance(actor, bool) or not isinstance(actor, int) or actor <= 0
            or isinstance(owner, bool) or not isinstance(owner, int) or owner <= 0):
        raise Unauthorized()
    if actor != owner or as_admin:
        try:
            if actor not in admin_ids():
                raise Unauthorized()
        except ValueError as exc:
            raise Unauthorized() from exc


async def _authorization(db, owner):
    row = await (await db.execute(
        "SELECT max_days FROM users WHERE telegram_id=? AND status='AUTHORIZED'", (owner,))).fetchone()
    if not row:
        raise Unauthorized()
    return row[0]


def _encoded(payload):
    try:
        raw = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        if json.loads(raw) != payload:
            raise ValueError("Non-JSON criteria")
        return raw
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise Invalid("Invalid search criteria") from exc


def _decode(raw):
    try:
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ValueError("Invalid profile object")
        return result
    except (TypeError, ValueError, RecursionError) as exc:
        raise Invalid("Malformed saved profile") from exc


def _revision(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise Invalid("Invalid revision")


async def _validate(payload, airline, limit, *, new=False):
    if airline is not None and not isinstance(airline, str):
        raise Invalid("Invalid airline")
    try:
        planned = dates.plan(payload, limit)
        if not dates.eligible(planned):
            raise Expired()
        if new and planned[0] < dates.today():
            raise Invalid("Departure date is in the past")
        adults = payload.get("adults")
        if isinstance(adults, bool) or not isinstance(adults, int) or adults < 1:
            raise Invalid("Invalid adult count")
        for field in ("children", "held_infants", "seated_infants", "max_connections"):
            if field in payload:
                value = payload[field]
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise Invalid(f"Invalid {field}")
        for field in ("refundable", "luggage_included"):
            if field in payload and (not isinstance(payload[field], (int, bool)) or payload[field] not in (0, 1)):
                raise Invalid(f"Invalid {field}")
        if "desc" in payload and not isinstance(payload["desc"], bool):
            raise Invalid("Invalid sort direction")
        if "sort" in payload and not isinstance(payload["sort"], str):
            raise Invalid("Invalid sort")
        if "itinerary_stops" in payload and not isinstance(payload["itinerary_stops"], dict):
            raise Invalid("Invalid itinerary stops")
        if "page" in payload and (isinstance(payload["page"], bool) or
                                  not isinstance(payload["page"], int) or payload["page"] < 1):
            raise Invalid("Invalid page")
        raw = _encoded(payload)
        await cabin_search.resolve(payload)
        # Cabin resolution performs I/O; check the clock again afterwards.
        if not dates.eligible(planned):
            raise Expired()
        if new and planned[0] < dates.today():
            raise Invalid("Departure date is in the past")
    except (dates.DateError, cabin_search.SelectionError, TypeError, ValueError) as exc:
        raise Invalid(str(exc)) from exc
    return raw


def _name(name):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Z0-9_]{1,40}", name):
        raise Invalid("Invalid profile name")


def _lookup_name(name):
    # Legacy names need not satisfy the stricter new-name rule.
    if not isinstance(name, str):
        raise Invalid("Invalid profile identifier")


async def create(actor, owner, name, payload, airline="", *, as_admin=False):
    _actor(actor, owner, as_admin=as_admin)
    _name(name)
    payload = copy.deepcopy(payload)
    async with db_manager.connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        _actor(actor, owner, as_admin=as_admin)
        limit = await _authorization(db, owner)
        if await (await db.execute("SELECT 1 FROM profiles WHERE user_id=? AND profile_code=?",
                                   (owner, name))).fetchone():
            raise Duplicate()
        raw = await _validate(payload, airline, limit, new=True)
        _actor(actor, owner, as_admin=as_admin)
        await db.execute("INSERT INTO profiles(profile_code,user_id,payload,airline_filter) VALUES(?,?,?,?)",
                         (name, owner, raw, airline))
        await db.commit()


async def modify(actor, owner, name, revision, payload, airline="", *, as_admin=False,
                 require_eligible_original=False):
    _actor(actor, owner, as_admin=as_admin)
    _lookup_name(name)
    _revision(revision)
    payload = copy.deepcopy(payload)
    async with db_manager.connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        _actor(actor, owner, as_admin=as_admin)
        limit = await _authorization(db, owner)
        row = await (await db.execute("SELECT lifecycle,revision,payload FROM profiles WHERE user_id=? AND profile_code=?",
                                      (owner, name))).fetchone()
        if not row or row[0] == "DELETED":
            raise Missing()
        if row[0] == "ARCHIVED":
            raise Expired()
        if row[1] != revision:
            raise Conflict()
        raw = await _validate(payload, airline, limit)
        _actor(actor, owner, as_admin=as_admin)
        if require_eligible_original:
            try:
                previous_dates = dates.plan(json.loads(row[2]), 7)
            except (ValueError, TypeError, RecursionError):
                # Preserve the ability to repair malformed historical criteria.
                previous_dates = None
            if previous_dates is not None and not dates.eligible(previous_dates):
                await db.execute("""UPDATE profiles SET lifecycle='ARCHIVED'
                    WHERE user_id=? AND profile_code=? AND lifecycle='ACTIVE' AND revision=?""",
                    (owner, name, revision))
                await db.commit()
                raise Expired()
        await db.execute("UPDATE profiles SET payload=?,airline_filter=? WHERE user_id=? AND profile_code=? AND revision=?",
                         (raw, airline, owner, name, revision))
        await db.commit()


async def delete(actor, owner, name, revision, *, as_admin=False):
    _actor(actor, owner, as_admin=as_admin)
    _lookup_name(name)
    _revision(revision)
    async with db_manager.connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        _actor(actor, owner, as_admin=as_admin)
        await _authorization(db, owner)
        row = await (await db.execute("SELECT lifecycle,revision FROM profiles WHERE user_id=? AND profile_code=?",
                                      (owner, name))).fetchone()
        if not row or row[0] == "DELETED":
            raise Missing()
        if row[0] == "ARCHIVED":
            raise Expired()
        if row[1] != revision:
            raise Conflict()
        _actor(actor, owner, as_admin=as_admin)
        await db.execute("UPDATE profiles SET lifecycle='DELETED' WHERE user_id=? AND profile_code=? AND revision=?",
                         (owner, name, revision))
        await db.commit()


async def list_active(actor, owner, *, as_admin=False):
    _actor(actor, owner, as_admin=as_admin)
    async with db_manager.connection() as db:
        await _authorization(db, owner)
    await db_manager.archive_expired_profiles(owner)
    async with db_manager.connection() as db:
        await db.execute("BEGIN")
        await _authorization(db, owner)
        rows = await (await db.execute(
            "SELECT profile_code,payload,airline_filter,revision FROM profiles WHERE user_id=? AND lifecycle='ACTIVE'",
            (owner,))).fetchall()
    result = []
    for name, raw, airline, revision in rows:
        try:
            payload = _decode(raw)
            invalid = False
        except Invalid:
            payload, invalid = None, True
        result.append({"name": name, "payload": payload, "airline": airline,
                       "revision": revision, "invalid": invalid})
    _actor(actor, owner, as_admin=as_admin)
    return result


async def get(actor, owner, name, *, as_admin=False):
    _actor(actor, owner, as_admin=as_admin)
    _lookup_name(name)
    async with db_manager.connection() as db:
        await _authorization(db, owner)
    await db_manager.archive_expired_profiles(owner)
    async with db_manager.connection() as db:
        await db.execute("BEGIN")
        await _authorization(db, owner)
        row = await (await db.execute(
            "SELECT payload,airline_filter,revision,lifecycle FROM profiles WHERE user_id=? AND profile_code=?",
            (owner, name))).fetchone()
    _actor(actor, owner, as_admin=as_admin)
    if not row or row[3] == "DELETED":
        raise Missing()
    if row[3] == "ARCHIVED":
        raise Expired()
    return {"name": name, "payload": _decode(row[0]), "airline": row[1], "revision": row[2]}


async def prepare(actor, owner, name):
    # First perform lifecycle maintenance; then fetch the current record again
    # while holding the same write lock that protects account/config changes.
    await get(actor, owner, name)
    async with db_manager.connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        _actor(actor, owner)
        limit = await _authorization(db, owner)
        row = await (await db.execute(
            "SELECT payload,airline_filter,lifecycle FROM profiles WHERE user_id=? AND profile_code=?",
            (owner, name))).fetchone()
        if not row or row[2] == "DELETED":
            raise Missing()
        if row[2] == "ARCHIVED":
            raise Expired()
        payload = _decode(row[0])
        try:
            await _validate(payload, row[1], limit)
            execution = await date_search.prepare(payload, owner, allow_elapsed=True)
        except Expired:
            _actor(actor, owner)
            await db.execute("UPDATE profiles SET lifecycle='ARCHIVED' WHERE user_id=? AND profile_code=? AND lifecycle='ACTIVE'",
                             (owner, name))
            await db.commit()
            raise
        except (dates.DateError, cabin_search.SelectionError) as exc:
            # Midnight can arrive between validation and execution planning.
            if not dates.eligible(dates.plan(payload, limit)):
                _actor(actor, owner)
                await db.execute("UPDATE profiles SET lifecycle='ARCHIVED' WHERE user_id=? AND profile_code=? AND lifecycle='ACTIVE'",
                                 (owner, name))
                await db.commit()
                raise Expired() from exc
            raise Invalid(str(exc)) from exc
        _actor(actor, owner)
        await db.commit()
    return Snapshot(copy.deepcopy(payload), row[1], execution)


async def archive_all():
    """Recheck every owner, suitable for startup and periodic application maintenance."""
    async with db_manager.connection() as db:
        owners = await (await db.execute("SELECT DISTINCT user_id FROM profiles WHERE lifecycle='ACTIVE'")).fetchall()
    for (owner,) in owners:
        await db_manager.archive_expired_profiles(owner)


async def archive_worker():
    """Run only profile lifecycle maintenance; this is not a task scheduler."""
    while True:
        await asyncio.sleep(60)
        try:
            await archive_all()
        except Exception:
            logging.getLogger(__name__).exception("Profile archive sweep failed")
