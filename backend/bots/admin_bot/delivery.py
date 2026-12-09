"""Durable, leased delivery of access-request notifications."""
import asyncio
import logging
import time
import uuid

import aiosqlite
from aiogram.exceptions import (
    TelegramBadRequest, TelegramForbiddenError, TelegramNotFound,
    TelegramRetryAfter, TelegramUnauthorizedError,
)
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from backend.database.db_manager import connection
from backend.services import users

logger = logging.getLogger(__name__)
LEASE_SECONDS = 300


async def reconcile(admin_ids):
    async with connection() as db:
        await db.executemany("""INSERT OR IGNORE INTO request_deliveries(user_id,admin_id)
            SELECT r.user_id, ? FROM access_requests r JOIN users u ON u.telegram_id=r.user_id
            WHERE u.status='PENDING'""", [(admin_id,) for admin_id in admin_ids])
        await db.commit()


async def claim(admin_ids):
    if not admin_ids:
        return None
    now = time.time()
    token = uuid.uuid4().hex
    placeholders = ",".join("?" for _ in admin_ids)
    async with connection() as db:
        db.row_factory = aiosqlite.Row
        try:
            await db.execute("BEGIN IMMEDIATE")
            row = await (await db.execute(f"""SELECT d.user_id,d.admin_id,d.attempts
                FROM request_deliveries d JOIN users u ON u.telegram_id=d.user_id
                WHERE u.status='PENDING' AND d.admin_id IN ({placeholders})
                AND d.delivered_at IS NULL AND d.state != 'FAILED'
                AND d.next_attempt<=? AND (d.lease_until IS NULL OR d.lease_until<?)
                ORDER BY u.created_at,d.user_id,d.admin_id LIMIT 1""",
                (*admin_ids, now, now))).fetchone()
            if not row:
                await db.commit()
                return None
            await db.execute("""UPDATE request_deliveries SET lease_token=?,lease_until=?,
                attempts=attempts+1,last_attempt_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
                WHERE user_id=? AND admin_id=?""",
                (token, now + LEASE_SECONDS, row["user_id"], row["admin_id"]))
            await db.commit()
            return dict(row) | {"token": token}
        except Exception:
            await db.rollback()
            raise


async def finish(item, *, message_id=None, permanent=False, retry_after=0, error=None):
    async with connection() as db:
        if message_id is not None:
            await db.execute("""UPDATE request_deliveries SET state='DELIVERED',message_id=?,
                delivered_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),lease_token=NULL,lease_until=NULL,
                last_error=NULL WHERE user_id=? AND admin_id=? AND lease_token=?""",
                (message_id, item["user_id"], item["admin_id"], item["token"]))
        else:
            await db.execute("""UPDATE request_deliveries SET state=?,next_attempt=?,last_error=?,
                lease_token=NULL,lease_until=NULL WHERE user_id=? AND admin_id=? AND lease_token=?""",
                ("FAILED" if permanent else "WAITING", time.time() + retry_after, error,
                 item["user_id"], item["admin_id"], item["token"]))
        await db.commit()


def request_text(user):
    name = " ".join(x for x in (user["first_name"], user["last_name"]) if x) or "Non renseigné"
    username = "@" + user["username"] if user["username"] else "Non renseigné"
    return (f"🔔 NOUVELLE DEMANDE D'ACCÈS\n\n👤 Nom Telegram : {name}\n"
            f"🆔 ID Telegram : {user['telegram_id']}\n🔗 Username : {username}\n"
            f"📅 Date : {user['created_at']}\n\n🟡 Statut : En attente d'autorisation")


def request_keyboard(user_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Autoriser", callback_data=f"approve:{user_id}"),
         InlineKeyboardButton(text="❌ Refuser", callback_data=f"reject:{user_id}")],
        [InlineKeyboardButton(text="👤 Voir la demande", callback_data=f"request:{user_id}")],
    ])


async def deliver_one(bot, admin_ids):
    item = await claim(admin_ids)
    if not item:
        return False
    user = await users.get_user(item["user_id"])
    if not user or user["status"] != "PENDING":
        await finish(item, permanent=True, error="request_resolved")
        return True
    try:
        message = await bot.send_message(item["admin_id"], request_text(user),
                                         reply_markup=request_keyboard(item["user_id"]), parse_mode=None)
        await finish(item, message_id=message.message_id)
    except TelegramRetryAfter as exc:
        await finish(item, retry_after=max(1, exc.retry_after), error="rate_limited")
    except (TelegramForbiddenError, TelegramBadRequest, TelegramNotFound, TelegramUnauthorizedError):
        await finish(item, permanent=True, error="permanent_delivery_failure")
    except Exception:
        # A transport error may occur after Telegram accepted the message.
        delay = min(3600, 5 * (2 ** min(item["attempts"], 10)))
        await finish(item, retry_after=delay, error="temporary_or_ambiguous")
        logger.warning("Administrator request delivery failed; retry scheduled")
    return True


async def worker(bot, admin_ids):
    while True:
        try:
            await reconcile(admin_ids)
            if await deliver_one(bot, admin_ids):
                continue
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("Administrator notification worker failed; retrying")
        await asyncio.sleep(5)
