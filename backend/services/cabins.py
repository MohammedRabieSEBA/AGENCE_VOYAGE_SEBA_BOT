"""Persistent cabin settings for domestic and international searches."""
from backend.database.db_manager import connection
from backend.services import airports

CABINS = ("ECONOMY", "PREMIUM_ECONOMY", "BUSINESS", "FIRST")
CLASSIFICATIONS = ("DOMESTIC", "INTERNATIONAL")


def supported_cabins():
    return CABINS


async def get_configuration(classification):
    if classification not in CLASSIFICATIONS:
        raise ValueError("Invalid classification")
    async with connection() as db:
        row = await (await db.execute("SELECT revision FROM cabin_configuration WHERE classification=?",
                                      (classification,))).fetchone()
        settings = await (await db.execute("SELECT cabin,enabled FROM cabin_settings WHERE classification=?",
                                           (classification,))).fetchall()
    if not row or set(dict(settings)) != set(CABINS):
        raise RuntimeError("Cabin configuration is incomplete")
    values = dict(settings)
    return {"revision": row[0], "enabled": [cabin for cabin in CABINS if values[cabin]]}


async def enabled_cabins(classification):
    return (await get_configuration(classification))["enabled"]


async def enabled_for_route(origin, destination):
    return await enabled_cabins(await airports.classify(origin, destination))


async def apply_configuration(classification, enabled, expected_revision, actor):
    if classification not in CLASSIFICATIONS:
        raise ValueError("Invalid classification")
    if not isinstance(enabled, (list, tuple, set)) or not enabled or any(c not in CABINS for c in enabled):
        raise ValueError("Invalid or empty cabin selection")
    enabled = set(enabled)
    if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 0:
        raise ValueError("Invalid revision")
    async with connection() as db:
        try:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute("""UPDATE cabin_configuration SET revision=revision+1
                WHERE classification=? AND revision=?""", (classification, expected_revision))
            if cursor.rowcount != 1:
                raise airports.ConflictError
            for cabin in CABINS:
                changed = await db.execute("UPDATE cabin_settings SET enabled=? WHERE classification=? AND cabin=?",
                                           (int(cabin in enabled), classification, cabin))
                if changed.rowcount != 1:
                    raise RuntimeError("Cabin configuration is incomplete")
            await airports.audit(db, actor, "CABINS_UPDATED", 0,
                                 {"classification": classification, "enabled": [c for c in CABINS if c in enabled]})
            await db.commit()
        except Exception:
            await db.rollback()
            raise


async def set_enabled(classification, cabin, enabled, expected_revision, actor):
    if cabin not in CABINS or not isinstance(enabled, bool):
        raise ValueError("Invalid cabin selection")
    current = await get_configuration(classification)
    if current["revision"] != expected_revision:
        raise airports.ConflictError
    chosen = set(current["enabled"])
    if enabled:
        chosen.add(cabin)
    else:
        chosen.discard(cabin)
    await apply_configuration(classification, chosen, expected_revision, actor)
