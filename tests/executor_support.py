"""Helpers for exercising the real persistent executor in offline regressions."""
import asyncio
import uuid
from datetime import timedelta
from unittest.mock import AsyncMock

from backend.bots.user_bot import access
from backend.database import db_manager
from backend.services import task_executor, tasks


async def start(test, payload, *, owner=20, profile="P", airline="", attempts=1,
                interval=60, price=50, times=("08:00", "22:00"), sender=None):
    sender = sender if sender is not None else AsyncMock()
    await db_manager.save_profile(profile, owner, payload, airline)
    task_id = await tasks.create_from_profile(owner, owner, profile, request_key=uuid.uuid4().hex,
        max_attempts=attempts, interval_seconds=interval, max_price=price, time_range=times, _launch=True)
    offset = [timedelta()]

    async def wait(seconds):
        offset[0] += timedelta(seconds=seconds)
        await asyncio.sleep(0)

    async def send(user, text):
        await sender.send_message(user, text, parse_mode=None)

    executor = task_executor.TaskExecutor(send, track=access.track, now=lambda: tasks.utc_now() + offset[0],
                                          wait=wait, notification_delay=0)
    test.addAsyncCleanup(executor.shutdown)
    await executor.start()
    return executor, task_id, executor.controllers[task_id]


async def finish(executor, task_id, controller):
    await asyncio.wait_for(asyncio.shield(controller), 10)
    notification = executor.notifications.get(task_id)
    if notification:
        await asyncio.wait_for(asyncio.shield(notification), 10)
