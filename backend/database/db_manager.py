import asyncio
import json
import sqlite3
import weakref
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta, timezone

import aiosqlite

from backend.config import ROOT, database_path


class _TrackedSQLiteConnection(sqlite3.Connection):
    """Finalize even retained cursors before releasing the SQLite file handle."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._open_cursors = weakref.WeakSet()

    def _track(self, cursor):
        self._open_cursors.add(cursor)
        return cursor

    def cursor(self, *args, **kwargs):
        return self._track(super().cursor(*args, **kwargs))

    def execute(self, *args, **kwargs):
        return self._track(super().execute(*args, **kwargs))

    def executemany(self, *args, **kwargs):
        return self._track(super().executemany(*args, **kwargs))

    def executescript(self, *args, **kwargs):
        return self._track(super().executescript(*args, **kwargs))

    def close(self):
        try:
            for cursor in tuple(self._open_cursors):
                try:
                    cursor.close()
                except sqlite3.ProgrammingError:
                    # Explicitly closed cursors are harmless.
                    pass
        finally:
            self._open_cursors.clear()
            super().close()


async def _finish_cleanup(future):
    """Wait for a connection operation even if shutdown cancels us again."""
    while True:
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            if future.cancelled():
                raise


async def _close_connection(db):
    # Explicitly release any transaction before closing. A cancelled queued
    # statement may still hold a SQLite cursor briefly after close returns.
    try:
        await db.rollback()
    finally:
        await db.close()


@asynccontextmanager
async def connection():
    # aiosqlite opens on a worker thread. If cancellation arrives while that
    # thread is connecting, wait for the connection and close it instead of
    # abandoning an open SQLite handle.
    opening = asyncio.ensure_future(aiosqlite.connect(
        database_path(), timeout=10, factory=_TrackedSQLiteConnection))
    try:
        db = await asyncio.shield(opening)
    except asyncio.CancelledError:
        try:
            db = await _finish_cleanup(opening)
        except Exception:
            pass
        else:
            await _finish_cleanup(asyncio.ensure_future(_close_connection(db)))
        raise
    try:
        await db.execute("PRAGMA foreign_keys=ON")
        await db.execute("PRAGMA busy_timeout=10000")
        yield db
    finally:
        closing_connection = asyncio.ensure_future(_close_connection(db))
        try:
            await asyncio.shield(closing_connection)
        except asyncio.CancelledError:
            await _finish_cleanup(closing_connection)
            raise


async def init_db():
    path = database_path()
    legacy = ROOT / "volz_bot.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    # Never choose between two independent databases silently.
    if legacy.exists() and path.resolve() != legacy.resolve():
        if path.exists():
            raise RuntimeError("Both legacy and configured databases exist; resolve DATABASE_PATH manually")
        raise RuntimeError("Legacy database found at project root; set DATABASE_PATH=volz_bot.db before startup")
    existed = path.exists()
    async with connection() as db:
        version = (await (await db.execute("PRAGMA user_version")).fetchone())[0]
        if version > 9:
            raise RuntimeError("Database schema version is newer than this application")
        if version == 0:
            # Backup before schema changes, including committed WAL data.
            if existed:
                backup_dir = ROOT / "backend" / "backups"
                backup_dir.mkdir(parents=True, exist_ok=True)
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
                backup_path = backup_dir / f"volz-before-v1-{stamp}.db"
                with closing(sqlite3.connect(backup_path)) as target:
                    await db.backup(target)
            try:
                await db.execute("BEGIN IMMEDIATE")
                exists = await (await db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='profiles'")).fetchone()
                if exists:
                    await db.execute("ALTER TABLE profiles RENAME TO profiles_legacy_v0")
                await db.execute("""CREATE TABLE profiles (
                    profile_code TEXT NOT NULL, user_id INTEGER NOT NULL,
                    payload TEXT, airline_filter TEXT,
                    PRIMARY KEY (user_id, profile_code))""")
                if exists:
                    await db.execute("""INSERT INTO profiles
                        SELECT profile_code, user_id, payload, airline_filter FROM profiles_legacy_v0""")
                    await db.execute("DROP TABLE profiles_legacy_v0")
                await db.execute("PRAGMA user_version=1")
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        if version == 1 and existed:
            backup_dir = ROOT / "backend" / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            with closing(sqlite3.connect(backup_dir / f"volz-before-v2-{stamp}.db")) as target:
                await db.backup(target)
        if version < 2:
            try:
                await db.execute("BEGIN IMMEDIATE")
                await db.execute("""CREATE TABLE users (
                    telegram_id INTEGER PRIMARY KEY,
                    username TEXT, first_name TEXT, last_name TEXT,
                    full_name TEXT, phone TEXT, description TEXT,
                    status TEXT NOT NULL DEFAULT 'PENDING'
                      CHECK(status IN ('PENDING','AUTHORIZED','REJECTED','SUSPENDED','BANNED')),
                    max_running INTEGER NOT NULL DEFAULT 3 CHECK(max_running > 0),
                    max_days INTEGER NOT NULL DEFAULT 1 CHECK(max_days BETWEEN 1 AND 7),
                    max_queued INTEGER NOT NULL DEFAULT 5 CHECK(max_queued >= 0),
                    max_attempts INTEGER NOT NULL DEFAULT 100 CHECK(max_attempts > 0),
                    min_interval INTEGER NOT NULL DEFAULT 60 CHECK(min_interval > 0),
                    priority INTEGER NOT NULL DEFAULT 50 CHECK(priority IN (25,50,75,100)),
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    approved_at TEXT, approved_by INTEGER,
                    CHECK(status != 'AUTHORIZED' OR
                        (length(trim(coalesce(full_name,''))) > 0 AND
                         length(trim(coalesce(phone,''))) > 0))
                )""")
                await db.execute("""CREATE TABLE access_requests (
                    user_id INTEGER PRIMARY KEY REFERENCES users(telegram_id),
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                )""")
                await db.execute("""CREATE TABLE request_deliveries (
                    user_id INTEGER NOT NULL REFERENCES access_requests(user_id),
                    admin_id INTEGER NOT NULL, delivered_at TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0, last_attempt_at TEXT,
                    PRIMARY KEY(user_id, admin_id)
                )""")
                await db.execute("""CREATE TABLE admin_audit (
                    id INTEGER PRIMARY KEY, actor_id INTEGER, target_id INTEGER NOT NULL,
                    action TEXT NOT NULL, fields TEXT, previous_status TEXT, new_status TEXT,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                )""")
                for sql in (
                    "CREATE INDEX users_status_idx ON users(status)",
                    "CREATE INDEX users_name_idx ON users(full_name)",
                    "CREATE INDEX users_phone_idx ON users(phone)",
                    "CREATE INDEX users_username_idx ON users(username)",
                ):
                    await db.execute(sql)
                await db.execute("PRAGMA user_version=2")
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        if version == 2 and existed:
            backup_dir = ROOT / "backend" / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            with closing(sqlite3.connect(backup_dir / f"volz-before-v3-{stamp}.db")) as target:
                await db.backup(target)
        if version < 3:
            try:
                await db.execute("BEGIN IMMEDIATE")
                for sql in (
                    "ALTER TABLE request_deliveries ADD COLUMN message_id INTEGER",
                    "ALTER TABLE request_deliveries ADD COLUMN state TEXT NOT NULL DEFAULT 'WAITING'",
                    "ALTER TABLE request_deliveries ADD COLUMN next_attempt REAL NOT NULL DEFAULT 0",
                    "ALTER TABLE request_deliveries ADD COLUMN lease_token TEXT",
                    "ALTER TABLE request_deliveries ADD COLUMN lease_until REAL",
                    "ALTER TABLE request_deliveries ADD COLUMN last_error TEXT",
                ):
                    await db.execute(sql)
                await db.execute("UPDATE request_deliveries SET state='DELIVERED' WHERE delivered_at IS NOT NULL")
                await db.execute("PRAGMA user_version=3")
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        if version == 3 and existed:
            backup_dir = ROOT / "backend" / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            with closing(sqlite3.connect(backup_dir / f"volz-before-v4-{stamp}.db")) as target:
                await db.backup(target)
        if version < 4:
            try:
                await db.execute("BEGIN IMMEDIATE")
                await db.execute("ALTER TABLE users ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
                await db.execute("""CREATE TRIGGER users_revision_update AFTER UPDATE ON users
                    WHEN NEW.revision = OLD.revision
                    BEGIN UPDATE users SET revision=OLD.revision+1 WHERE telegram_id=OLD.telegram_id; END""")
                await db.execute("""CREATE TRIGGER users_id_immutable BEFORE UPDATE OF telegram_id ON users
                    WHEN NEW.telegram_id != OLD.telegram_id
                    BEGIN SELECT RAISE(ABORT, 'Telegram ID is immutable'); END""")
                await db.execute("PRAGMA user_version=4")
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        if version == 4 and existed:
            backup_dir = ROOT / "backend" / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            with closing(sqlite3.connect(backup_dir / f"volz-before-v5-{stamp}.db")) as target:
                await db.backup(target)
        if version < 5:
            try:
                await db.execute("BEGIN IMMEDIATE")
                await db.execute("""CREATE TABLE domestic_airports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL UNIQUE CHECK(length(code)=3 AND code GLOB '[A-Z][A-Z][A-Z]'),
                    display_name TEXT, revision INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    updated_by INTEGER
                )""")
                await db.execute("""CREATE TABLE cabin_configuration (
                    classification TEXT PRIMARY KEY CHECK(classification IN ('DOMESTIC','INTERNATIONAL')),
                    revision INTEGER NOT NULL DEFAULT 0
                )""")
                await db.execute("""CREATE TABLE cabin_settings (
                    classification TEXT NOT NULL REFERENCES cabin_configuration(classification),
                    cabin TEXT NOT NULL CHECK(cabin IN ('ECONOMY','PREMIUM_ECONOMY','BUSINESS','FIRST')),
                    enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
                    PRIMARY KEY(classification,cabin)
                )""")
                await db.executemany("INSERT INTO cabin_configuration(classification) VALUES (?)",
                                     [("DOMESTIC",), ("INTERNATIONAL",)])
                await db.executemany("INSERT INTO cabin_settings(classification,cabin,enabled) VALUES (?,?,?)", [
                    ("DOMESTIC", "ECONOMY", 1), ("DOMESTIC", "PREMIUM_ECONOMY", 0),
                    ("DOMESTIC", "BUSINESS", 0), ("DOMESTIC", "FIRST", 1),
                    ("INTERNATIONAL", "ECONOMY", 1), ("INTERNATIONAL", "PREMIUM_ECONOMY", 1),
                    ("INTERNATIONAL", "BUSINESS", 0), ("INTERNATIONAL", "FIRST", 1),
                ])
                await db.execute("PRAGMA user_version=5")
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        if version == 5 and existed:
            backup_dir = ROOT / "backend" / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            with closing(sqlite3.connect(backup_dir / f"volz-before-v6-{stamp}.db")) as target:
                await db.backup(target)
        if version < 6:
            try:
                await db.execute("BEGIN IMMEDIATE")
                await db.execute("""ALTER TABLE profiles ADD COLUMN lifecycle TEXT NOT NULL DEFAULT 'ACTIVE'
                    CHECK(lifecycle IN ('ACTIVE','ARCHIVED','DELETED'))""")
                await db.execute("ALTER TABLE profiles ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
                await db.execute("""CREATE TABLE profile_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                    profile_code TEXT NOT NULL, payload TEXT, airline_filter TEXT,
                    lifecycle TEXT NOT NULL, revision INTEGER NOT NULL, operation TEXT NOT NULL,
                    recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                )""")
                await db.execute("""CREATE TRIGGER profiles_history_update BEFORE UPDATE ON profiles
                    WHEN OLD.payload IS NOT NEW.payload OR OLD.airline_filter IS NOT NEW.airline_filter
                         OR OLD.lifecycle IS NOT NEW.lifecycle
                    BEGIN INSERT INTO profile_history(user_id,profile_code,payload,airline_filter,lifecycle,revision,operation)
                    VALUES(OLD.user_id,OLD.profile_code,OLD.payload,OLD.airline_filter,OLD.lifecycle,OLD.revision,'UPDATE'); END""")
                await db.execute("""CREATE TRIGGER profiles_history_delete BEFORE DELETE ON profiles
                    BEGIN INSERT INTO profile_history(user_id,profile_code,payload,airline_filter,lifecycle,revision,operation)
                    VALUES(OLD.user_id,OLD.profile_code,OLD.payload,OLD.airline_filter,OLD.lifecycle,OLD.revision,'DELETE'); END""")
                await db.execute("""CREATE TRIGGER profiles_revision_update AFTER UPDATE ON profiles
                    WHEN NEW.revision=OLD.revision AND
                         (OLD.payload IS NOT NEW.payload OR OLD.airline_filter IS NOT NEW.airline_filter
                          OR OLD.lifecycle IS NOT NEW.lifecycle)
                    BEGIN UPDATE profiles SET revision=OLD.revision+1
                    WHERE user_id=OLD.user_id AND profile_code=OLD.profile_code; END""")
                await db.execute("CREATE INDEX profiles_active_owner_idx ON profiles(user_id,lifecycle)")
                await db.execute("PRAGMA user_version=6")
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        # Earlier v6 installations incremented revisions on no-op writes, without
        # recording history. Repair that trigger without rewriting profile data.
        try:
            await db.execute("BEGIN IMMEDIATE")
            trigger = await (await db.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='profiles_revision_update'")).fetchone()
            if not trigger or "OLD.payload IS NOT NEW.payload" not in trigger[0]:
                await db.execute("DROP TRIGGER IF EXISTS profiles_revision_update")
                await db.execute("""CREATE TRIGGER profiles_revision_update AFTER UPDATE ON profiles
                    WHEN NEW.revision=OLD.revision AND
                         (OLD.payload IS NOT NEW.payload OR OLD.airline_filter IS NOT NEW.airline_filter
                          OR OLD.lifecycle IS NOT NEW.lifecycle)
                    BEGIN UPDATE profiles SET revision=OLD.revision+1
                    WHERE user_id=OLD.user_id AND profile_code=OLD.profile_code; END""")
            await db.execute("""CREATE TRIGGER IF NOT EXISTS profiles_identity_immutable
                BEFORE UPDATE OF user_id,profile_code ON profiles
                WHEN NEW.user_id IS NOT OLD.user_id OR NEW.profile_code IS NOT OLD.profile_code
                BEGIN SELECT RAISE(ABORT, 'Profile identity is immutable'); END""")
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        if version == 6 and existed:
            backup_dir = ROOT / "backend" / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            with closing(sqlite3.connect(backup_dir / f"volz-before-v7-{stamp}.db")) as target:
                await db.backup(target)
        if version < 7:
            try:
                await db.execute("BEGIN IMMEDIATE")
                await db.execute("""CREATE TABLE monitoring_tasks (
                    task_id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL REFERENCES users(telegram_id),
                    profile_code TEXT NOT NULL, parent_task_id TEXT REFERENCES monitoring_tasks(task_id),
                    request_key TEXT NOT NULL, payload TEXT NOT NULL CHECK(json_valid(payload)),
                    airline_filter TEXT, planned_dates TEXT NOT NULL CHECK(json_valid(planned_dates)),
                    resolved_cabins TEXT NOT NULL CHECK(json_valid(resolved_cabins)),
                    classification TEXT NOT NULL CHECK(classification IN ('DOMESTIC','INTERNATIONAL')),
                    max_attempts INTEGER NOT NULL CHECK(max_attempts > 0),
                    completed_attempts INTEGER NOT NULL DEFAULT 0 CHECK(completed_attempts >= 0 AND completed_attempts <= max_attempts),
                    interval_seconds INTEGER NOT NULL CHECK(interval_seconds > 0),
                    max_price REAL NOT NULL CHECK(max_price >= 0),
                    time_start TEXT NOT NULL, time_end TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('CREATED','QUEUED','RUNNING','PAUSED','FOUND','COMPLETED','CANCELLED','FAILED','EXPIRED')),
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, started_at TEXT, paused_at TEXT,
                    completed_at TEXT, last_execution_at TEXT, next_eligible_at TEXT,
                    revision INTEGER NOT NULL DEFAULT 0 CHECK(revision >= 0), reason TEXT,
                    UNIQUE(owner_id,request_key))""")
                await db.execute("""CREATE TABLE monitoring_task_history (
                    task_id TEXT NOT NULL REFERENCES monitoring_tasks(task_id),
                    revision INTEGER NOT NULL, action TEXT NOT NULL, actor_id INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL, snapshot TEXT NOT NULL CHECK(json_valid(snapshot)),
                    PRIMARY KEY(task_id,revision))""")
                await db.execute("""CREATE TABLE monitoring_attempts (
                    attempt_id TEXT NOT NULL, task_id TEXT NOT NULL REFERENCES monitoring_tasks(task_id),
                    sequence INTEGER NOT NULL CHECK(sequence > 0), executed_at TEXT NOT NULL,
                    task_revision INTEGER NOT NULL CHECK(task_revision >= 0),
                    outcome TEXT NOT NULL CHECK(outcome IN ('SUCCESS','PARTIAL','FAILED','INTERRUPTED','FOUND')),
                    coverage TEXT NOT NULL CHECK(json_valid(coverage)), detail TEXT,
                    PRIMARY KEY(task_id,attempt_id),
                    FOREIGN KEY(task_id,task_revision) REFERENCES monitoring_task_history(task_id,revision),
                    UNIQUE(task_id,sequence))""")
                await db.execute("""CREATE TABLE monitoring_observations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, attempt_id TEXT NOT NULL,
                    departure_date TEXT NOT NULL, cabin TEXT NOT NULL,
                    outcome TEXT NOT NULL CHECK(outcome IN ('SUCCESS','FAILED','SKIPPED')),
                    lowest_price REAL, currency TEXT, flight TEXT CHECK(flight IS NULL OR json_valid(flight)),
                    CHECK((lowest_price IS NULL AND currency IS NULL) OR
                          (lowest_price >= 0 AND length(currency)=3)),
                    FOREIGN KEY(task_id,attempt_id) REFERENCES monitoring_attempts(task_id,attempt_id),
                    UNIQUE(task_id,attempt_id,departure_date,cabin,currency))""")
                await db.execute("CREATE INDEX monitoring_tasks_owner_status_idx ON monitoring_tasks(owner_id,status)")
                await db.execute("CREATE INDEX monitoring_tasks_recovery_idx ON monitoring_tasks(status,next_eligible_at)")
                await db.execute("CREATE INDEX monitoring_attempts_task_idx ON monitoring_attempts(task_id,sequence)")
                await db.execute("""CREATE TRIGGER monitoring_tasks_identity_immutable
                    BEFORE UPDATE OF task_id,owner_id,profile_code,parent_task_id,request_key ON monitoring_tasks
                    WHEN NEW.task_id IS NOT OLD.task_id OR NEW.owner_id IS NOT OLD.owner_id
                      OR NEW.profile_code IS NOT OLD.profile_code OR NEW.parent_task_id IS NOT OLD.parent_task_id
                      OR NEW.request_key IS NOT OLD.request_key
                    BEGIN SELECT RAISE(ABORT, 'Task identity is immutable'); END""")
                await db.execute("PRAGMA user_version=7")
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        if version == 7 and existed:
            backup_dir = ROOT / "backend" / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            with closing(sqlite3.connect(backup_dir / f"volz-before-v8-{stamp}.db")) as target:
                await db.backup(target)
        if version < 8:
            try:
                await db.execute("BEGIN IMMEDIATE")
                await db.execute("""CREATE TABLE monitoring_execution (
                    task_id TEXT PRIMARY KEY REFERENCES monitoring_tasks(task_id),
                    lease_token TEXT, lease_until TEXT,
                    attempt_id TEXT, attempt_revision INTEGER, attempt_started_at TEXT,
                    CHECK((attempt_id IS NULL AND attempt_revision IS NULL AND attempt_started_at IS NULL)
                       OR (attempt_id IS NOT NULL AND attempt_revision IS NOT NULL AND attempt_started_at IS NOT NULL)),
                    FOREIGN KEY(task_id,attempt_revision) REFERENCES monitoring_task_history(task_id,revision)
                )""")
                await db.execute("""CREATE TABLE monitoring_notifications (
                    task_id TEXT PRIMARY KEY REFERENCES monitoring_tasks(task_id),
                    owner_id INTEGER NOT NULL REFERENCES users(telegram_id),
                    message TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'PENDING'
                      CHECK(state IN ('PENDING','DELIVERED')),
                    attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT NOT NULL,
                    next_part INTEGER NOT NULL DEFAULT 0, extra_parts INTEGER NOT NULL DEFAULT 0,
                    lease_token TEXT, lease_until TEXT, last_error TEXT
                )""")
                await db.execute("CREATE INDEX monitoring_notifications_pending_idx ON monitoring_notifications(state,next_attempt_at)")
                await db.execute("PRAGMA user_version=8")
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        if version == 8 and existed:
            backup_dir = ROOT / "backend" / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            with closing(sqlite3.connect(backup_dir / f"volz-before-v9-{stamp}.db")) as target:
                await db.backup(target)
        if version < 9:
            # SQLite cannot remove the v7 completed_attempts <= max_attempts
            # CHECK in place. Rebuild only this table, preserving every child
            # reference and checking all foreign keys before committing.
            await db.execute("PRAGMA foreign_keys=OFF")
            try:
                await db.execute("BEGIN IMMEDIATE")
                db.row_factory = aiosqlite.Row
                old = await (await db.execute("SELECT * FROM monitoring_tasks")).fetchall()
                extras = await (await db.execute("""SELECT sql FROM sqlite_master
                    WHERE tbl_name='monitoring_tasks' AND type IN ('index','trigger') AND sql IS NOT NULL
                    AND name NOT IN ('monitoring_tasks_owner_status_idx','monitoring_tasks_recovery_idx',
                                     'monitoring_tasks_identity_immutable')""")).fetchall()
                await db.execute("""CREATE TABLE monitoring_tasks_v9 (
                    task_id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL REFERENCES users(telegram_id),
                    profile_code TEXT NOT NULL, parent_task_id TEXT REFERENCES monitoring_tasks(task_id),
                    request_key TEXT NOT NULL, payload TEXT NOT NULL CHECK(json_valid(payload)),
                    airline_filter TEXT, planned_dates TEXT NOT NULL CHECK(json_valid(planned_dates)),
                    resolved_cabins TEXT NOT NULL CHECK(json_valid(resolved_cabins)),
                    classification TEXT NOT NULL CHECK(classification IN ('DOMESTIC','INTERNATIONAL')),
                    max_attempts INTEGER NOT NULL CHECK(max_attempts > 0),
                    completed_attempts INTEGER NOT NULL DEFAULT 0 CHECK(completed_attempts >= 0),
                    interval_seconds INTEGER NOT NULL CHECK(interval_seconds > 0),
                    max_price REAL NOT NULL CHECK(max_price >= 0),
                    time_start TEXT NOT NULL, time_end TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('CREATED','QUEUED','RUNNING','PAUSED','FOUND','COMPLETED','CANCELLED','FAILED','EXPIRED')),
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, started_at TEXT, paused_at TEXT,
                    completed_at TEXT, last_execution_at TEXT, next_eligible_at TEXT,
                    revision INTEGER NOT NULL DEFAULT 0 CHECK(revision >= 0), reason TEXT,
                    duration_seconds INTEGER NOT NULL CHECK(duration_seconds > 0),
                    first_execution_started_at TEXT, monitoring_deadline TEXT,
                    CHECK((first_execution_started_at IS NULL AND monitoring_deadline IS NULL)
                       OR (first_execution_started_at IS NOT NULL AND monitoring_deadline IS NOT NULL
                           AND monitoring_deadline>=first_execution_started_at)),
                    UNIQUE(owner_id,request_key))""")
                fields = ("task_id", "owner_id", "profile_code", "parent_task_id", "request_key",
                          "payload", "airline_filter", "planned_dates", "resolved_cabins", "classification",
                          "max_attempts", "completed_attempts", "interval_seconds", "max_price", "time_start",
                          "time_end", "status", "created_at", "updated_at", "started_at", "paused_at",
                          "completed_at", "last_execution_at", "next_eligible_at", "revision", "reason")
                for row in old:
                    first_attempt = await (await db.execute(
                        "SELECT executed_at FROM monitoring_attempts WHERE task_id=? ORDER BY sequence LIMIT 1",
                        (row["task_id"],))).fetchone()
                    in_flight = await (await db.execute(
                        "SELECT attempt_started_at FROM monitoring_execution WHERE task_id=?",
                        (row["task_id"],))).fetchone()

                    def parse(value):
                        try:
                            parsed = datetime.fromisoformat(value)
                            if parsed.tzinfo is None or parsed.utcoffset() is None:
                                return None
                            return parsed.astimezone(timezone.utc)
                        except (TypeError, ValueError, OverflowError):
                            return None

                    evidence = [parse(first_attempt[0]) if first_attempt else None,
                                parse(in_flight[0]) if in_flight else None]
                    evidence = [value for value in evidence if value is not None]
                    if evidence:
                        first = min(evidence)
                    elif row["status"] in ("RUNNING", "PAUSED") or row["started_at"] is not None:
                        # Old started_at recorded launch intent, not the actual
                        # HTTP start. It is the conservative fallback, never
                        # migration time; malformed timestamps use the epoch.
                        first = (parse(row["started_at"]) or parse(row["created_at"])
                                 or datetime(1970, 1, 1, tzinfo=timezone.utc))
                    else:
                        first = None
                    # Preserve oversized legacy values conservatively without
                    # overflowing SQLite or expanding their duration.
                    duration = min(row["max_attempts"] * row["interval_seconds"], 315537897599)
                    if first:
                        try:
                            deadline = first + timedelta(seconds=duration)
                        except OverflowError:
                            deadline = datetime.max.replace(tzinfo=timezone.utc)
                        first_text = first.isoformat(timespec="microseconds")
                        deadline_text = deadline.isoformat(timespec="microseconds")
                    else:
                        first_text = deadline_text = None
                    values = [row[name] for name in fields] + [duration, first_text, deadline_text]
                    await db.execute(
                        f"INSERT INTO monitoring_tasks_v9({','.join(fields)},duration_seconds,"
                        f"first_execution_started_at,monitoring_deadline) VALUES({','.join('?' for _ in values)})",
                        values)
                await db.execute("DROP TABLE monitoring_tasks")
                await db.execute("ALTER TABLE monitoring_tasks_v9 RENAME TO monitoring_tasks")
                await db.execute("CREATE INDEX monitoring_tasks_owner_status_idx ON monitoring_tasks(owner_id,status)")
                await db.execute("CREATE INDEX monitoring_tasks_recovery_idx ON monitoring_tasks(status,next_eligible_at)")
                await db.execute("""CREATE TRIGGER monitoring_tasks_identity_immutable
                    BEFORE UPDATE OF task_id,owner_id,profile_code,parent_task_id,request_key ON monitoring_tasks
                    WHEN NEW.task_id IS NOT OLD.task_id OR NEW.owner_id IS NOT OLD.owner_id
                      OR NEW.profile_code IS NOT OLD.profile_code OR NEW.parent_task_id IS NOT OLD.parent_task_id
                      OR NEW.request_key IS NOT OLD.request_key
                    BEGIN SELECT RAISE(ABORT, 'Task identity is immutable'); END""")
                for extra in extras:
                    await db.execute(extra["sql"])
                violations = await (await db.execute("PRAGMA foreign_key_check")).fetchall()
                if violations:
                    raise RuntimeError("Foreign key violation during duration migration")
                await db.execute("PRAGMA user_version=9")
                await db.commit()
            except BaseException:
                await db.rollback()
                raise
            finally:
                await db.execute("PRAGMA foreign_keys=ON")
        await db.execute("PRAGMA journal_mode=WAL")


async def save_profile(profile_code, user_id, payload_dict, airline_filter):
    async with connection() as db:
        await db.execute("""INSERT INTO profiles (profile_code, user_id, payload, airline_filter)
            VALUES (?, ?, ?, ?) ON CONFLICT(user_id, profile_code)
            DO UPDATE SET payload=excluded.payload, airline_filter=excluded.airline_filter
            WHERE profiles.lifecycle='ACTIVE'""",
            (profile_code, user_id, json.dumps(payload_dict), airline_filter))
        await db.commit()


async def save_profile_if_authorized(profile_code, user_id, payload_dict, airline_filter, required_days=1):
    if isinstance(required_days, bool) or not isinstance(required_days, int) or not 1 <= required_days <= 7:
        raise ValueError("Invalid duration")
    from backend.services import dates
    try:
        actual_days = len(dates.plan(payload_dict, 7))
    except dates.DateError:
        return False
    required_days = max(required_days, actual_days)
    async with connection() as db:
        cursor = await db.execute("""INSERT INTO profiles (profile_code, user_id, payload, airline_filter)
            SELECT ?, ?, ?, ? WHERE EXISTS (
                SELECT 1 FROM users WHERE telegram_id=? AND status='AUTHORIZED' AND max_days BETWEEN ? AND 7)
            ON CONFLICT(user_id, profile_code) DO UPDATE SET
                payload=excluded.payload, airline_filter=excluded.airline_filter
                WHERE profiles.lifecycle='ACTIVE'""",
            (profile_code, user_id, json.dumps(payload_dict), airline_filter, user_id, required_days))
        await db.commit()
        return cursor.rowcount == 1


async def archive_expired_profiles(user_id):
    """Archive expired windows without rewriting malformed or concurrently edited profiles."""
    from backend.services import dates
    async with connection() as db:
        rows = await (await db.execute(
            "SELECT profile_code, payload, revision FROM profiles WHERE user_id=? AND lifecycle='ACTIVE'",
            (user_id,))).fetchall()
        for code, raw, revision in rows:
            try:
                planned = dates.plan(json.loads(raw), 7)
            except (ValueError, TypeError, RecursionError):
                continue
            # A broken timezone must not be mistaken for an invalid historical
            # record: fail closed rather than silently skipping the sweep.
            expired = not dates.eligible(planned)
            if expired:
                await db.execute("""UPDATE profiles SET lifecycle='ARCHIVED'
                    WHERE user_id=? AND profile_code=? AND lifecycle='ACTIVE' AND revision=?""",
                    (user_id, code, revision))
        await db.commit()


async def get_profile(profile_code, user_id):
    await archive_expired_profiles(user_id)
    async with connection() as db:
        row = await (await db.execute("SELECT payload, airline_filter FROM profiles WHERE profile_code=? AND user_id=? AND lifecycle='ACTIVE'",
                                      (profile_code, user_id))).fetchone()
        return (json.loads(row[0]), row[1]) if row else (None, None)


async def get_user_profiles(user_id):
    await archive_expired_profiles(user_id)
    async with connection() as db:
        rows = await (await db.execute("SELECT profile_code, payload, airline_filter FROM profiles WHERE user_id=? AND lifecycle='ACTIVE'",
                                       (user_id,))).fetchall()
        return [{"code": row[0], "payload": json.loads(row[1]), "airline": row[2]} for row in rows]


async def delete_profile(profile_code, user_id):
    async with connection() as db:
        cursor = await db.execute("UPDATE profiles SET lifecycle='DELETED' WHERE profile_code=? AND user_id=? AND lifecycle='ACTIVE'", (profile_code, user_id))
        await db.commit()
        return cursor.rowcount > 0


async def delete_profile_if_authorized(profile_code, user_id):
    async with connection() as db:
        cursor = await db.execute("""UPDATE profiles SET lifecycle='DELETED' WHERE profile_code=? AND user_id=? AND lifecycle='ACTIVE'
            AND EXISTS (SELECT 1 FROM users WHERE telegram_id=? AND status='AUTHORIZED')""",
            (profile_code, user_id, user_id))
        await db.commit()
        return cursor.rowcount > 0
