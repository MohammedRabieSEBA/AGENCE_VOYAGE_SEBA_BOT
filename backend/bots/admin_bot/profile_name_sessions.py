"""Administrator profile-name sessions, isolated from the user bot."""
import asyncio
import copy
import logging
import secrets
import time
import weakref
from dataclasses import dataclass

from aiogram.types import ForceReply

from backend.config import admin_ids
from backend.services import profiles
from backend.bots.user_bot.profile_sessions import _finish_after_cancellation

logger = logging.getLogger(__name__)
PREFIX = "📝 Répondez à ce message avec le nom du profil administrateur."
PROMPT = PREFIX + " Vous disposez de 3 minutes. /annuler pour abandonner."
sessions = {}
timers = set()
_locks = weakref.WeakValueDictionary()


@dataclass
class Session:
    actor: int
    owner: int
    state: object
    state_name: str
    sid: str
    prompt_id: int
    deadline: float
    payload: dict
    airline: str
    bot: object
    timer: asyncio.Task | None = None


def now():
    return time.monotonic()


async def wait(seconds):
    await asyncio.sleep(seconds)


def lock_for(actor):
    key = (asyncio.get_running_loop(), actor)
    lock = _locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _locks[key] = lock
    return lock


def authorized(actor):
    try:
        return actor in admin_ids()
    except Exception:
        return False


async def retire(session):
    if sessions.get(session.actor) is not session:
        return
    sessions.pop(session.actor, None)
    if session.timer and session.timer is not asyncio.current_task():
        session.timer.cancel()
        await asyncio.gather(session.timer, return_exceptions=True)
    data = await session.state.get_data()
    if data.get("ap_name_sid") == session.sid:
        if await session.state.get_state() == session.state_name:
            await session.state.clear()
        else:
            data.pop("ap_name_sid", None)
            await session.state.set_data(data)


async def notify_timeout(session):
    if authorized(session.actor):
        try:
            await session.bot.send_message(session.actor, "⏳ Délai dépassé. La création du profil a été annulée.", parse_mode=None)
        except Exception:
            logger.warning("Administrator profile timeout notification failed")


async def expire(session):
    try:
        while True:
            remaining = session.deadline - now()
            if remaining > 0:
                await wait(remaining)
            async with lock_for(session.actor):
                if sessions.get(session.actor) is not session:
                    return
                if now() < session.deadline:
                    continue
                await retire(session)
                await notify_timeout(session)
                return
    finally:
        timers.discard(asyncio.current_task())


async def begin(callback, state, owner, payload, airline, state_name, cancel_inactivity):
    actor = callback.from_user.id
    async with lock_for(actor):
        if not authorized(actor) or sessions.get(actor):
            return False
        data = await state.get_data()
        if data.get("ap_owner") != owner or data.get("ap_mode") != "create":
            return False
        captured = copy.deepcopy(payload)
        cancel_inactivity(actor)
        try:
            prompt = await callback.message.answer(PROMPT, reply_markup=ForceReply(input_field_placeholder="Nom du profil"), parse_mode=None)
        except asyncio.CancelledError:
            await state.clear()
            raise
        except Exception:
            logger.warning("Administrator profile name prompt failed")
            return False
        prompt_id = getattr(prompt, "message_id", None)
        if isinstance(prompt_id, bool) or not isinstance(prompt_id, int) or prompt_id <= 0 or not authorized(actor):
            return False
        session = Session(actor, owner, state, state_name, secrets.token_hex(16), prompt_id,
                          now() + 180, captured, airline, callback.bot)
        sessions[actor] = session
        try:
            await state.update_data(ap_name_sid=session.sid, ap_nonce=None)
            await state.set_state(state_name)
            session.timer = asyncio.create_task(expire(session))
            timers.add(session.timer)
            session.timer.add_done_callback(timers.discard)
        except asyncio.CancelledError:
            cleanup = asyncio.create_task(retire(session))
            await _finish_after_cancellation(cleanup)
            raise
        except BaseException:
            await retire(session)
            raise
        return True


async def submit(message, state):
    actor = message.from_user.id
    async with lock_for(actor):
        session = sessions.get(actor)
        if not session:
            return "stale"
        data = await state.get_data()
        if (data.get("ap_name_sid") != session.sid or data.get("ap_owner") != session.owner
                or await state.get_state() != session.state_name):
            return "stale"
        if now() >= session.deadline:
            await retire(session)
            await notify_timeout(session)
            return "timed_out"
        if getattr(getattr(message, "reply_to_message", None), "message_id", None) != session.prompt_id:
            return "reply"
        if not authorized(actor):
            await retire(session)
            return "unauthorized"
        name = (message.text or "").strip().upper().replace(" ", "_")
        # Acceptance is serialized with timeout/cancellation; the service checks
        # administrator identity, target authorization, permissions and duplicate names.
        write = asyncio.create_task(profiles.create(actor, session.owner, name, session.payload, session.airline, as_admin=True))
        try:
            try:
                await asyncio.shield(write)
            except asyncio.CancelledError:
                await _finish_after_cancellation(write)
                cleanup = asyncio.create_task(retire(session))
                await _finish_after_cancellation(cleanup)
                raise
        except profiles.Duplicate:
            outcome = "duplicate"
        except profiles.Invalid:
            outcome = "invalid"
        except profiles.Expired:
            await retire(session)
            return "expired"
        except profiles.Unauthorized:
            await retire(session)
            return "unauthorized"
        except Exception:
            await retire(session)
            raise
        else:
            await retire(session)
            return "saved"
        if now() >= session.deadline:
            await retire(session)
            await notify_timeout(session)
            return "timed_out"
        return outcome


async def cancel(actor):
    async with lock_for(actor):
        session = sessions.get(actor)
        if session:
            await retire(session)


async def obsolete_reply(message, actor, bot_id, state):
    reply = getattr(message, "reply_to_message", None)
    if (getattr(getattr(reply, "from_user", None), "id", None) != bot_id
            or not isinstance(getattr(reply, "text", None), str) or not reply.text.startswith(PREFIX)):
        return None
    async with lock_for(actor):
        session = sessions.get(actor)
        if not session or reply.message_id != session.prompt_id or state is None:
            return True
        return ((await state.get_data()).get("ap_name_sid") != session.sid
                or await state.get_state() != session.state_name)


async def shutdown():
    for actor in tuple(sessions):
        await cancel(actor)
    pending = tuple(timers)
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    timers.clear()
