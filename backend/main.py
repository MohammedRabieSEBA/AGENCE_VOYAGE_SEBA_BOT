import asyncio
import logging
import os
import sys
from logging.handlers import RotatingFileHandler

def configure_logging():
    from backend.config import ROOT
    level = os.getenv("LOG_LEVEL", "INFO").upper()
    if level not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        raise ValueError("LOG_LEVEL must be DEBUG, INFO, WARNING, ERROR or CRITICAL")
    directory = ROOT / "backend" / "logs"
    directory.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=getattr(logging, level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.StreamHandler(), RotatingFileHandler(
            directory / "volz.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")],
        force=True,
    )
    # Third-party libraries may include request URLs and bot tokens in diagnostics.
    logging.getLogger("aiogram").setLevel(logging.CRITICAL + 1)
    logging.getLogger("aiohttp").setLevel(logging.CRITICAL + 1)


async def run_bots(user_token_value, admin_token_value, administrators):
    from aiogram import Bot
    from aiogram.client.default import DefaultBotProperties
    from aiogram.enums import ParseMode
    from backend.database import db_manager
    from backend.services import profiles, task_executor
    from backend.bots.user_bot import bot as user_module, access
    from backend.bots.admin_bot import bot as admin_module
    from backend.bots.admin_bot.delivery import worker

    await db_manager.init_db()
    await profiles.archive_all()
    user_instance = None
    admin_instance = None
    executor = None
    tasks = []
    try:
        tasks.append(asyncio.create_task(profiles.archive_worker()))
        user_instance = Bot(token=user_token_value, default=DefaultBotProperties(parse_mode=ParseMode.MARKDOWN))
        user_module.bot = user_instance
        async def send_monitor_notification(owner, text):
            await user_instance.send_message(owner, text, parse_mode=None)
        executor = task_executor.TaskExecutor(send_monitor_notification, track=access.track)
        user_module.monitor_executor = executor
        await executor.start()
        if admin_token_value:
            admin_instance = Bot(token=admin_token_value)
            admin_module.user_bot = user_instance
        tasks.append(asyncio.create_task(user_module.dp.start_polling(
            user_instance, handle_signals=False, close_bot_session=False)))
        if admin_instance:
            tasks.append(asyncio.create_task(admin_module.dp.start_polling(
                admin_instance, handle_signals=False, close_bot_session=False)))
            tasks.append(asyncio.create_task(worker(admin_instance, administrators)))
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        # Ask dispatchers to stop before cancelling their runners: aiogram's
        # polling runners own their own child tasks.
        dispatchers = [user_module.dp] + ([admin_module.dp] if admin_instance else [])
        for dispatcher in dispatchers:
            try:
                await dispatcher.stop_polling()
            except RuntimeError:
                pass
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        updates = [task for dispatcher in dispatchers for task in dispatcher._handle_update_tasks]
        for task in updates:
            task.cancel()
        if updates:
            await asyncio.gather(*updates, return_exceptions=True)
        if executor:
            await executor.shutdown()
        if user_module.monitor_executor is executor:
            user_module.monitor_executor = None
        await user_module.profile_sessions.shutdown()
        from backend.bots.admin_bot import profile_name_sessions
        await profile_name_sessions.shutdown()
        timers = list(user_module.fsm_timeouts.values()) + list(admin_module.timers.values())
        for task in timers:
            task.cancel()
        if timers:
            await asyncio.gather(*timers, return_exceptions=True)
        user_module.fsm_timeouts.clear()
        admin_module.timers.clear()
        for owner in tuple(access.active):
            await access.revoke(owner)
        if admin_instance:
            await admin_instance.session.close()
        if user_instance:
            await user_instance.session.close()


def main():
    try:
        from backend.config import user_token, session_timeout, http_timeout, admin_ids
        configure_logging()
        user_value = user_token()
        session_timeout()
        http_timeout()
        administrators = admin_ids()
        admin_value = os.getenv("ADMIN_BOT_TOKEN", "").strip()
        if admin_value and admin_value == user_value:
            raise ValueError("USER_BOT_TOKEN and ADMIN_BOT_TOKEN must differ")
        if not administrators or not admin_value:
            logging.getLogger(__name__).warning("No administrators configured; requests cannot be delivered")
        asyncio.run(run_bots(user_value, admin_value, administrators))
    except ImportError:
        print("Startup error: missing Python dependencies; install requirements.txt in the project virtual environment.", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"Startup error: {exc}", file=sys.stderr)
        return 1
    except Exception:
        logging.getLogger(__name__).error("Startup failed; check configuration and database availability")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
