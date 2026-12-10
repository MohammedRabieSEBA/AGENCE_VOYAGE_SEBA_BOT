"""Short-lived, per-user profile-name sessions.

The acceptance point is the deadline and authorization check under the session
lock immediately before starting the database write. A write accepted before
the deadline may finish afterwards; expiration and cancellation wait for it.
"""
import asyncio
import copy
import logging
import secrets
import time
import weakref
from dataclasses import dataclass
from datetime import datetime, timezone

from aiogram.types import ForceReply

from backend.bots.user_bot import access
from backend.services import profiles

DEADLINE_SECONDS = 180
PROMPT_PREFIX = "📝 Répondez à ce message avec le nom de votre profil."
PROMPT_TEXT = PROMPT_PREFIX + " Vous disposez de 3 minutes. /annuler pour abandonner."
logger = logging.getLogger(__name__)
sessions = {}
timers = set()
_locks = weakref.WeakValueDictionary()


@dataclass
class Session:
    user_id: int
    chat_id: int
    session_id: str
    state: object
    state_name: str
    prompt_id: int
    created_at: datetime
    started: float
    deadline: float
    payload: dict
    airline: str
    notify: object
    timer: asyncio.Task | None = None


def monotonic():
    return time.monotonic()


async def wait(seconds):
    await asyncio.sleep(seconds)


def lock_for(user_id, chat_id):
    # Locks are loop-local; test runners and restarts can create new loops.
    key = (asyncio.get_running_loop(), user_id, chat_id)
    lock = _locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _locks[key] = lock
    return lock


def current(user_id, chat_id):
    return sessions.get((user_id, chat_id))


async def obsolete_prompt_reply(message, user_id, chat_id, bot_id, state):
    """Reject replies to our retired naming prompts in any later workflow."""
    reply = getattr(message, "reply_to_message", None)
    sender = getattr(reply, "from_user", None)
    text = getattr(reply, "text", None)
    if (getattr(sender, "id", None) != bot_id or not isinstance(text, str)
            or not text.startswith(PROMPT_PREFIX)):
        return None
    async with lock_for(user_id, chat_id):
        session = current(user_id, chat_id)
        if not session or getattr(reply, "message_id", None) != session.prompt_id or state is None:
            return True
        data = await state.get_data()
        return (await state.get_state() != session.state_name
                or data.get("profile_name_session") != session.session_id)


async def _retire(session, *, clear=True):
    key = (session.user_id, session.chat_id)
    if sessions.get(key) is not session:
        return False
    sessions.pop(key, None)
    if session.timer and session.timer is not asyncio.current_task():
        session.timer.cancel()
        await asyncio.gather(session.timer, return_exceptions=True)
    if clear:
        data = await session.state.get_data()
        if data.get("profile_name_session") == session.session_id:
            if await session.state.get_state() == session.state_name:
                await session.state.clear()
            else:
                # Another workflow may have replaced the state without clearing
                # its data. Remove only our own marker in that case.
                data.pop("profile_name_session", None)
                await session.state.set_data(data)
        tracked = access.sessions.get(session.user_id)
        if (tracked is not None and tracked.key == session.state.key
                and await tracked.get_state() is None
                and access.sessions.get(session.user_id) is tracked):
            access.sessions.pop(session.user_id, None)
    return True


async def _notify_expired(session):
    if not await access.authorized(session.user_id):
        return
    try:
        await session.notify(session.chat_id, "⏳ Délai dépassé. La création du profil a été annulée.")
    except Exception:
        logger.warning("Profile-name expiration notification failed")


async def _finish_after_cancellation(task):
    """Resolve a shielded operation even if the caller is cancelled again."""
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except Exception:
            break
    try:
        task.result()
    except (Exception, asyncio.CancelledError):
        pass


async def _clear_guarded(state, guard):
    if guard(await state.get_state(), await state.get_data()):
        await state.clear()


async def _clear_guarded_after_cancellation(state, guard):
    cleanup = asyncio.create_task(_clear_guarded(state, guard))
    await _finish_after_cancellation(cleanup)


async def _expire(session):
    try:
        while True:
            remaining = session.deadline - monotonic()
            if remaining > 0:
                await wait(remaining)
            async with lock_for(session.user_id, session.chat_id):
                if current(session.user_id, session.chat_id) is not session:
                    return
                if monotonic() < session.deadline:
                    continue
                if await _retire(session):
                    await _notify_expired(session)
                return
    finally:
        timers.discard(asyncio.current_task())


async def begin(message, state, user_id, payload, airline, state_name, guard, notify, clear_inactivity):
    """Issue a correlated prompt, then start its fixed monotonic deadline."""
    chat_id = message.chat.id
    async with lock_for(user_id, chat_id):
        current_state = await state.get_state()
        data = await state.get_data()
        if not guard(current_state, data) or not await access.authorized(user_id):
            return False
        previous = current(user_id, chat_id)
        if previous:
            await _retire(previous)
            return False
        captured_payload = copy.deepcopy(payload)
        clear_inactivity(chat_id)
        try:
            prompt = await message.answer(
                PROMPT_TEXT,
                reply_markup=ForceReply(input_field_placeholder="Nom du profil"),
                parse_mode=None)
        except asyncio.CancelledError:
            await _clear_guarded_after_cancellation(state, guard)
            raise
        except Exception:
            await _clear_guarded(state, guard)
            logger.warning("Could not send profile-name prompt")
            return False
        prompt_id = getattr(prompt, "message_id", None)
        if isinstance(prompt_id, bool) or not isinstance(prompt_id, int) or prompt_id <= 0:
            await _clear_guarded(state, guard)
            logger.warning("Profile-name prompt did not return a message identifier")
            return False
        started = monotonic()
        created_at = datetime.now(timezone.utc)
        # Revocation can happen while Telegram is sending the prompt.
        try:
            authorized = await access.authorized(user_id)
            still_expected = guard(await state.get_state(), await state.get_data())
        except asyncio.CancelledError:
            await _clear_guarded_after_cancellation(state, guard)
            raise
        if not authorized:
            if still_expected:
                await state.clear()
            return False
        if not still_expected:
            return False
        session = Session(user_id, chat_id, secrets.token_hex(16), state, state_name, prompt_id,
                          created_at, started, started + DEADLINE_SECONDS, captured_payload, airline, notify)
        sessions[(user_id, chat_id)] = session
        try:
            await state.update_data(profile_name_session=session.session_id)
            await state.set_state(state_name)
            session.timer = asyncio.create_task(_expire(session))
            timers.add(session.timer)
            session.timer.add_done_callback(timers.discard)
        except asyncio.CancelledError:
            cleanup = asyncio.create_task(_retire(session))
            await _finish_after_cancellation(cleanup)
            raise
        except BaseException:
            await _retire(session)
            raise
        return True


async def submit(message, state):
    """Return a terminal or retry outcome, never trusting uncorrelated text."""
    user_id, chat_id = message.from_user.id, message.chat.id
    async with lock_for(user_id, chat_id):
        session = current(user_id, chat_id)
        if session is None:
            return "stale", None
        data = await state.get_data()
        if (data.get("profile_name_session") != session.session_id
                or await state.get_state() != session.state_name):
            return "stale", None
        if monotonic() >= session.deadline:
            await _retire(session)
            await _notify_expired(session)
            return "expired", None
        reply = getattr(message, "reply_to_message", None)
        if getattr(reply, "message_id", None) != session.prompt_id:
            return "reply", None
        if not await access.authorized(user_id):
            await _retire(session)
            return "unauthorized", None
        if monotonic() >= session.deadline:
            await _retire(session)
            await _notify_expired(session)
            return "expired", None
        name = (message.text or "").strip().upper().replace(" ", "_")
        # This is the acceptance point. The database service independently
        # checks authorization and permissions inside its write transaction.
        write = asyncio.create_task(profiles.create(user_id, user_id, name, session.payload, session.airline))
        try:
            try:
                await asyncio.shield(write)
            except asyncio.CancelledError:
                # SQLite may already have queued COMMIT. Resolve its outcome
                # before releasing the lock or allowing a replacement session.
                await _finish_after_cancellation(write)
                cleanup = asyncio.create_task(_retire(session))
                await _finish_after_cancellation(cleanup)
                raise
        except profiles.Duplicate:
            outcome = "duplicate"
        except profiles.Invalid:
            outcome = "invalid"
        except profiles.Expired:
            await _retire(session)
            return "dates_expired", None
        except profiles.Unauthorized:
            await _retire(session)
            return "unauthorized", None
        except Exception:
            await _retire(session)
            raise
        else:
            await _retire(session)
            return "saved", name
        if monotonic() >= session.deadline:
            await _retire(session)
            await _notify_expired(session)
            return "expired", None
        return outcome, None


async def replace(state, *, new_state=None, data=None):
    """Invalidate a naming session and atomically replace its FSM state."""
    key = (state.key.user_id, state.key.chat_id)
    async with lock_for(*key):
        session = current(*key)
        if session:
            await _retire(session)
        await state.clear()
        if data:
            await state.update_data(**data)
        if new_state is not None:
            await state.set_state(new_state)


async def revoke(user_id):
    for key in tuple(sessions):
        if key[0] == user_id:
            async with lock_for(*key):
                session = current(*key)
                if session:
                    await _retire(session)


async def shutdown():
    for key in tuple(sessions):
        async with lock_for(*key):
            session = current(*key)
            if session:
                await _retire(session)
    pending = tuple(timers)
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    timers.clear()
