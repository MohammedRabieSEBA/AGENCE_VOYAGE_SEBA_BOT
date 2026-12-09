"""Domestic airport registry, classification and safe TXT import/export."""
import json
import re
import sqlite3

import aiosqlite

from backend.database.db_manager import connection

MAX_IMPORT_BYTES = 256 * 1024
MAX_NAME = 120


class ConflictError(Exception):
    """Data changed since it was presented for confirmation."""


def normalize_code(code):
    if not isinstance(code, str):
        raise ValueError("Invalid airport code")
    code = code.strip()
    if not code.isascii() or not re.fullmatch(r"[A-Za-z]{3}", code):
        raise ValueError("Invalid airport code")
    return code.upper()


def normalize_name(name):
    if name is None:
        return None
    if not isinstance(name, str):
        raise ValueError("Invalid display name")
    name = name.strip()
    if len(name) > MAX_NAME or any(ord(char) < 32 or ord(char) == 127 or char in ";\u0085\u2028\u2029" for char in name):
        raise ValueError("Invalid display name")
    return name or None


async def audit(db, actor, action, target, details):
    await db.execute("INSERT INTO admin_audit(actor_id,target_id,action,fields) VALUES (?,?,?,?)",
                     (actor, target, action, json.dumps(details, ensure_ascii=False)))


async def get_airport(airport_id):
    async with connection() as db:
        db.row_factory = aiosqlite.Row
        row = await (await db.execute("SELECT * FROM domestic_airports WHERE id=?", (airport_id,))).fetchone()
        return dict(row) if row else None


async def add_airport(code, name, actor):
    code, name = normalize_code(code), normalize_name(name)
    async with connection() as db:
        try:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute("INSERT INTO domestic_airports(code,display_name,updated_by) VALUES (?,?,?)",
                                      (code, name, actor))
            await audit(db, actor, "AIRPORT_ADDED", cursor.lastrowid, {"code": code})
            await db.commit()
            return cursor.lastrowid
        except sqlite3.IntegrityError:
            await db.rollback()
            raise ValueError("Airport code already exists") from None
        except Exception:
            await db.rollback()
            raise


async def update_airport(airport_id, revision, code, name, actor):
    code, name = normalize_code(code), normalize_name(name)
    async with connection() as db:
        try:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute("""UPDATE domestic_airports SET code=?,display_name=?,updated_by=?,
                revision=revision+1,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
                WHERE id=? AND revision=?""", (code, name, actor, airport_id, revision))
            if cursor.rowcount != 1:
                raise ConflictError
            await audit(db, actor, "AIRPORT_UPDATED", airport_id, {"code": code})
            await db.commit()
        except sqlite3.IntegrityError:
            await db.rollback()
            raise ValueError("Airport code already exists") from None
        except Exception:
            await db.rollback()
            raise


async def remove_airport(airport_id, revision, actor):
    async with connection() as db:
        try:
            await db.execute("BEGIN IMMEDIATE")
            row = await (await db.execute("SELECT code FROM domestic_airports WHERE id=? AND revision=?",
                                          (airport_id, revision))).fetchone()
            if not row:
                raise ConflictError
            await db.execute("DELETE FROM domestic_airports WHERE id=? AND revision=?", (airport_id, revision))
            await audit(db, actor, "AIRPORT_REMOVED", airport_id, {"code": row[0]})
            await db.commit()
        except Exception:
            await db.rollback()
            raise


async def list_airports(page=0, query=None, page_size=5):
    if not isinstance(page, int) or isinstance(page, bool) or not 0 <= page <= 1_000_000:
        raise ValueError("Invalid page")
    if not isinstance(page_size, int) or not 1 <= page_size <= 100:
        raise ValueError("Invalid page size")
    if query is not None and (not isinstance(query, str) or not query.strip() or len(query) > 120):
        raise ValueError("Invalid search")
    async with connection() as db:
        db.row_factory = aiosqlite.Row
        await db.create_function("casefold", 1, lambda value: str(value).casefold())
        where = " WHERE instr(casefold(code),?)>0 OR instr(casefold(coalesce(display_name,'')),?)>0" if query else ""
        term = query.strip().casefold() if query else None
        params = (term, term) if query else ()
        total = (await (await db.execute("SELECT count(*) FROM domestic_airports" + where, params)).fetchone())[0]
        pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, pages - 1)
        rows = await (await db.execute("SELECT * FROM domestic_airports" + where +
                                       " ORDER BY code LIMIT ? OFFSET ?", (*params, page_size, page * page_size))).fetchall()
        return [dict(row) for row in rows], total, page, pages


async def classify(origin, destination):
    origin, destination = normalize_code(origin), normalize_code(destination)
    async with connection() as db:
        count = (await (await db.execute(
            "SELECT count(*) FROM domestic_airports WHERE code IN (?,?)", (origin, destination))).fetchone())[0]
    return "DOMESTIC" if count == len({origin, destination}) else "INTERNATIONAL"


def parse_txt(content):
    if not isinstance(content, bytes) or len(content) > MAX_IMPORT_BYTES:
        raise ValueError("Invalid or oversized TXT file")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("TXT file must be UTF-8") from None
    if any(ord(c) < 32 and c not in "\r\n\t" or ord(c) == 127 for c in text):
        raise ValueError("Binary or unsupported TXT file")
    entries, invalid = {}, []
    analyzed = duplicates = 0
    for line_no, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        analyzed += 1
        try:
            parts = line.split(";")
            if len(parts) > 2:
                raise ValueError
            code = normalize_code(parts[0])
            name = normalize_name(parts[1] if len(parts) == 2 else None)
            if code in entries:
                duplicates += 1
                if entries[code] != name:
                    invalid.append({"line": line_no, "reason": "Définition en conflit"})
                continue
            entries[code] = name
        except ValueError:
            invalid.append({"line": line_no, "reason": "Code ou nom invalide"})
    return {"entries": entries, "analyzed": analyzed, "duplicates": duplicates, "invalid": invalid}


async def preview_import(content):
    parsed = parse_txt(content)
    async with connection() as db:
        rows = await (await db.execute("SELECT id,code,display_name,revision FROM domestic_airports")).fetchall()
    all_existing = {code: [record_id, name, revision] for record_id, code, name, revision in rows}
    existing = {code: all_existing[code] for code in parsed["entries"] if code in all_existing}
    parsed.update(existing=existing, new_count=len(parsed["entries"]) - len(existing))
    return parsed


async def confirm_import(preview, actor):
    if not isinstance(preview, dict) or preview.get("invalid"):
        raise ValueError("Import contains invalid lines")
    entries, existing = preview.get("entries"), preview.get("existing")
    if not isinstance(entries, dict) or not isinstance(existing, dict):
        raise ValueError("Invalid import preview")
    clean = {normalize_code(code): normalize_name(name) for code, name in entries.items()}
    if clean != entries or not set(existing).issubset(clean):
        raise ValueError("Invalid import preview")
    async with connection() as db:
        try:
            await db.execute("BEGIN IMMEDIATE")
            rows = await (await db.execute("SELECT id,code,display_name,revision FROM domestic_airports")).fetchall()
            now = {code: [record_id, name, revision] for record_id, code, name, revision in rows if code in clean}
            if now != existing:
                raise ConflictError
            added = [(code, name, actor) for code, name in clean.items() if code not in now]
            await db.executemany("INSERT INTO domestic_airports(code,display_name,updated_by) VALUES (?,?,?)", added)
            await audit(db, actor, "AIRPORTS_IMPORTED", 0, {"added": len(added), "existing": len(now)})
            await db.commit()
            return len(added)
        except Exception:
            await db.rollback()
            raise


async def export_txt():
    async with connection() as db:
        rows = await (await db.execute("SELECT code,display_name FROM domestic_airports ORDER BY code")).fetchall()
    return "".join(code + (";" + name if name else "") + "\n" for code, name in rows).encode("utf-8")
