"""User-bot access boundary and in-process revocation coordination."""
import asyncio
import logging
from collections import defaultdict

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message

from backend.config import admin_ids
from backend.services import users

logger = logging.getLogger(__name__)
active = defaultdict(set)
sessions = {}


async def authorized(user_id):
    try:
        user = await users.get_user(user_id)
        return bool(user and user["status"] == "AUTHORIZED")
    except Exception:
        logger.error("User authorization lookup failed")
        return False


def track(user_id, task):
    active[user_id].add(task)

    def finished(done):
        tasks = active.get(user_id)
        if tasks:
            tasks.discard(done)
            if not tasks:
                active.pop(user_id, None)
        if not done.cancelled():
            try:
                done.exception()
            except Exception:
                logger.error("A user task failed")

    task.add_done_callback(finished)


async def revoke(user_id):
    """Call after a status change, on the running bot's event loop."""
    tasks = tuple(active.pop(user_id, ()))
    current = asyncio.current_task()
    for task in tasks:
        if task is not current and not task.done():
            task.cancel()
    pending = [task for task in tasks if task is not current and not task.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    state = sessions.pop(user_id, None)
    if state:
        await state.clear()
    from backend.bots.user_bot import bot
    bot.clear_fsm_timeout(user_id)


class UserAccessMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        sender = getattr(event, "from_user", None)
        message = event if isinstance(event, Message) else getattr(event, "message", None)
        chat = getattr(message, "chat", None)
        if not sender or not chat or chat.type != "private" or chat.id != sender.id:
            if isinstance(event, CallbackQuery):
                try:
                    await event.answer()
                except Exception:
                    pass
            return
        try:
            user = await users.get_user(sender.id)
            if user is None:
                if isinstance(event, Message) and event.text and event.text.split()[0].split("@")[0] == "/start":
                    await users.create_request(sender.id, sender.username, sender.first_name,
                                               sender.last_name, admin_ids())
                return
            if user["status"] != "AUTHORIZED":
                if isinstance(event, CallbackQuery):
                    try:
                        await event.answer()
                    except Exception:
                        pass
                return
        except Exception:
            logger.error("User access check failed")
            return
        state = data.get("state")
        if state is not None:
            sessions[sender.id] = state
        task = asyncio.current_task()
        if task is not None:
            active[sender.id].add(task)
        try:
            return await handler(event, data)
        finally:
            if state is not None and sessions.get(sender.id) is state:
                try:
                    if await state.get_state() is None:
                        sessions.pop(sender.id, None)
                except Exception:
                    logger.error("User session cleanup failed")
            if task is not None:
                tasks = active.get(sender.id)
                if tasks is not None:
                    tasks.discard(task)
                    if not tasks:
                        active.pop(sender.id, None)
