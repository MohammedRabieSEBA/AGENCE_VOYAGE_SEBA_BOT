import os
import math
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env", override=False)


def positive_number(name, default, cast):
    try:
        value = cast(os.getenv(name, str(default)))
        if value <= 0 or not math.isfinite(value):
            raise ValueError
        return value
    except ValueError:
        raise ValueError(f"{name} must be a positive number") from None


def database_path():
    path = Path(os.getenv("DATABASE_PATH", "backend/database/volz_bot.db"))
    return path if path.is_absolute() else ROOT / path


def user_token():
    token = os.getenv("USER_BOT_TOKEN", "").strip()
    if not token:
        raise ValueError("USER_BOT_TOKEN is required to start the user bot")
    return token


def session_timeout():
    return positive_number("SESSION_TIMEOUT_SECONDS", 180, int)


def http_timeout():
    return positive_number("VOLZ_HTTP_TIMEOUT_SECONDS", 30, float)


def timezone():
    return os.getenv("TIMEZONE", "Africa/Algiers").strip()


def admin_ids():
    raw = os.getenv("ADMIN_TELEGRAM_IDS", "").strip()
    if not raw:
        return ()
    try:
        ids = tuple(int(item.strip()) for item in raw.split(","))
        if any(value <= 0 for value in ids):
            raise ValueError
        return tuple(dict.fromkeys(ids))
    except ValueError:
        raise ValueError("ADMIN_TELEGRAM_IDS must be comma-separated positive integers") from None
