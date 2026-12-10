"""Persistent access requests and atomic account decisions."""
import json
import re

import aiosqlite

from backend.database.db_manager import connection

PRIORITIES = (25, 50, 75, 100)
STATUSES = ("PENDING", "AUTHORIZED", "REJECTED", "SUSPENDED", "BANNED")
PERMISSION_LIMITS = {
    "max_running": (1, None), "max_days": (1, 7), "max_queued": (0, None),
    "max_attempts": (1, None), "min_interval": (1, None),
}
IDENTITY_FIELDS = {"full_name", "phone", "description"}
EDITABLE_FIELDS = IDENTITY_FIELDS | set(PERMISSION_LIMITS) | {"priority"}
SNAPSHOT_FIELDS = ("status", "full_name", "phone", "description", "max_running", "max_days",
                   "max_queued", "max_attempts", "min_interval", "priority", "updated_at", "revision")


def validate_identity(field, value, *, required=False):
    if field not in IDENTITY_FIELDS or (value is not None and not isinstance(value, str)):
        raise ValueError("Invalid identity field")
    value = value.strip() if value is not None else ""
    if field == "full_name" and (len(value) > 100 or (required and not value)):
        raise ValueError("Invalid full name")
    if field == "phone" and ((required and not value) or (value and
            (len(value) > 32 or not re.fullmatch(r"\+?[0-9][0-9 ()-]{5,30}", value)))):
        raise ValueError("Invalid phone")
    if field == "description" and len(value) > 500:
        raise ValueError("Invalid description")
    return value or None


def snapshot(user):
    return {field: user[field] for field in SNAPSHOT_FIELDS}


def validate_permissions(values):
    allowed = set(PERMISSION_LIMITS) | {"priority"}
    if set(values) - allowed:
        raise ValueError("Unknown permission")
    for key, value in values.items():
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{key} must be an integer")
        if key == "priority":
            if value not in PRIORITIES:
                raise ValueError("Invalid priority")
        else:
            low, high = PERMISSION_LIMITS[key]
            if value < low or (high is not None and value > high):
                raise ValueError(f"Invalid {key}")


async def get_user(user_id):
    async with connection() as db:
        db.row_factory = aiosqlite.Row
        row = await (await db.execute("SELECT * FROM users WHERE telegram_id=?", (user_id,))).fetchone()
        return dict(row) if row else None


async def create_request(user_id, username, first_name, last_name, administrator_ids):
    """Create exactly one local event, regardless of concurrent /start messages."""
    async with connection() as db:
        try:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                "INSERT OR IGNORE INTO users (telegram_id,username,first_name,last_name) VALUES (?,?,?,?)",
                (user_id, username, first_name, last_name))
            if cursor.rowcount == 0:
                await db.commit()
                return False
            await db.execute("INSERT INTO access_requests (user_id) VALUES (?)", (user_id,))
            await db.executemany("INSERT INTO request_deliveries (user_id,admin_id) VALUES (?,?)",
                                 [(user_id, admin_id) for admin_id in set(administrator_ids)])
            await db.execute("INSERT INTO admin_audit (target_id,action,new_status) VALUES (?,?,?)",
                             (user_id, "ACCESS_REQUEST_CREATED", "PENDING"))
            await db.commit()
            return True
        except Exception:
            await db.rollback()
            raise


async def approve(user_id, actor_id, full_name, phone, description, permissions, expected_status="PENDING", expected_snapshot=None):
    if not isinstance(full_name, str) or not full_name.strip():
        raise ValueError("Full name is required")
    if not isinstance(phone, str) or not phone.strip():
        raise ValueError("Phone number is required")
    validate_permissions(permissions)
    if description is not None and not isinstance(description, str):
        raise ValueError("Invalid description")
    if expected_status not in ("PENDING", "REJECTED", "BANNED"):
        raise ValueError("Invalid approval status")
    async with connection() as db:
        try:
            await db.execute("BEGIN IMMEDIATE")
            if expected_snapshot is not None:
                db.row_factory = aiosqlite.Row
                row = await (await db.execute("SELECT * FROM users WHERE telegram_id=?", (user_id,))).fetchone()
                if not row or snapshot(row) != expected_snapshot:
                    await db.rollback()
                    return False
            assignments = ["full_name=?", "phone=?", "description=?", "status='AUTHORIZED'",
                           "approved_by=?", "approved_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')",
                           "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')"]
            values = [full_name.strip(), phone.strip(), description, actor_id]
            for key, value in permissions.items():
                assignments.append(f"{key}=?")
                values.append(value)
            cursor = await db.execute(
                f"UPDATE users SET {', '.join(assignments)} WHERE telegram_id=? AND status=?",
                (*values, user_id, expected_status))
            if cursor.rowcount != 1:
                await db.rollback()
                return False
            await db.execute("""INSERT INTO admin_audit
                (actor_id,target_id,action,fields,previous_status,new_status)
                VALUES (?,?,?,?,?,?)""",
                (actor_id, user_id, "USER_APPROVED", json.dumps(["full_name", "phone", "description", *permissions]),
                 expected_status, "AUTHORIZED"))
            await db.commit()
            return True
        except Exception:
            await db.rollback()
            raise


async def change_status(user_id, actor_id, new_status, expected_status=None, expected_snapshot=None):
    """Change status and immediately revoke live user-bot access when necessary.

    Must be called on the user bot's event loop in this single-process deployment.
    """
    if new_status not in STATUSES:
        raise ValueError("Invalid status")
    async with connection() as db:
        try:
            await db.execute("BEGIN IMMEDIATE")
            db.row_factory = aiosqlite.Row
            row = await (await db.execute(
                "SELECT * FROM users WHERE telegram_id=?", (user_id,))).fetchone()
            if not row:
                await db.rollback()
                return False
            old_status, name, phone = row["status"], row["full_name"], row["phone"]
            if expected_snapshot is not None and snapshot(row) != expected_snapshot:
                await db.rollback()
                return False
            if expected_status is not None and old_status != expected_status:
                await db.rollback()
                return False
            if new_status == "AUTHORIZED":
                if not name or not name.strip() or not phone or not phone.strip():
                    raise ValueError("Approval information is required")
                validate_permissions({key: row[key] for key in (*PERMISSION_LIMITS, "priority")})
            if old_status == new_status:
                await db.commit()
                return False
            await db.execute("""UPDATE users SET status=?,
                updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE telegram_id=?""",
                (new_status, user_id))
            if new_status != "AUTHORIZED":
                from backend.services import tasks
                await tasks._revoke_running(db, user_id, actor_id)
            await db.execute("""INSERT INTO admin_audit
                (actor_id,target_id,action,previous_status,new_status) VALUES (?,?,?,?,?)""",
                (actor_id, user_id, "STATUS_CHANGED", old_status, new_status))
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    if new_status != "AUTHORIZED":
        from backend.bots.user_bot.access import revoke
        await revoke(user_id)
    return True


async def update_field(user_id, actor_id, field, value, expected_snapshot):
    if field not in EDITABLE_FIELDS:
        raise ValueError("Invalid editable field")
    if field in IDENTITY_FIELDS:
        value = validate_identity(field, value, required=expected_snapshot["status"] == "AUTHORIZED" and field != "description")
    else:
        validate_permissions({field: value})
    async with connection() as db:
        db.row_factory = aiosqlite.Row
        try:
            await db.execute("BEGIN IMMEDIATE")
            row = await (await db.execute("SELECT * FROM users WHERE telegram_id=?", (user_id,))).fetchone()
            if not row or snapshot(row) != expected_snapshot:
                await db.rollback()
                return False
            old_value = row[field]
            await db.execute(f"UPDATE users SET {field}=?, updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE telegram_id=?",
                             (value, user_id))
            action = "IDENTITY_MODIFIED" if field in IDENTITY_FIELDS else ("PRIORITY_MODIFIED" if field == "priority" else "PERMISSIONS_MODIFIED")
            details = {"field": field}
            if field not in IDENTITY_FIELDS:
                details.update(previous=old_value, new=value)
            await db.execute("INSERT INTO admin_audit(actor_id,target_id,action,fields) VALUES (?,?,?,?)",
                             (actor_id, user_id, action, json.dumps(details)))
            await db.commit()
            return True
        except Exception:
            await db.rollback()
            raise


async def list_users(status=None, page=0, query=None, page_size=5):
    if status is not None and status not in STATUSES:
        raise ValueError("Invalid status")
    if not isinstance(page, int) or page < 0 or page > 1_000_000:
        raise ValueError("Invalid page")
    if query is not None and (not isinstance(query, str) or not query.strip() or len(query) > 100):
        raise ValueError("Invalid query")
    clauses, params = [], []
    if status:
        clauses.append("status=?")
        params.append(status)
    if query is not None:
        term = query.strip().lstrip("@").casefold()
        if not term:
            raise ValueError("Invalid query")
        clauses.append("""(CAST(telegram_id AS TEXT)=? OR instr(casefold(coalesce(full_name,'')),?)>0
            OR instr(casefold(coalesce(phone,'')),?)>0 OR instr(casefold(coalesce(username,'')),?)>0)""")
        params.extend([term, term, term, term])
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    async with connection() as db:
        db.row_factory = aiosqlite.Row
        await db.create_function("casefold", 1, lambda value: str(value).casefold())
        total = (await (await db.execute("SELECT count(*) FROM users" + where, params)).fetchone())[0]
        pages = max(1, (total + page_size - 1) // page_size)
        if page >= pages:
            page = pages - 1
        rows = await (await db.execute("SELECT * FROM users" + where +
            " ORDER BY created_at, telegram_id LIMIT ? OFFSET ?", (*params, page_size, page * page_size))).fetchall()
        return [dict(row) for row in rows], total, page, pages
