"""Calendar validation and application-timezone departure eligibility."""
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from backend.config import timezone


class DateError(ValueError):
    pass


def today():
    try:
        return datetime.now(ZoneInfo(timezone())).date()
    except (ZoneInfoNotFoundError, ValueError):
        raise DateError("Application timezone is unavailable") from None


def parse_iso(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise DateError("Invalid date")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise DateError("Invalid date") from None


def validate_duration(value, limit):
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 7:
        raise DateError("Invalid duration")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 7 or value > limit:
        raise DateError("Duration exceeds permission")
    return value


def date_range(start, days):
    start = parse_iso(start)
    validate_duration(days, 7)
    try:
        return tuple(start + timedelta(days=index) for index in range(days))
    except OverflowError:
        raise DateError("Date range exceeds calendar") from None


def plan(payload, limit):
    if not isinstance(payload, dict) or not isinstance(payload.get("destinations"), list) or len(payload["destinations"]) != 1:
        raise DateError("Invalid destinations")
    allowed = {"trip_type", "adults", "children", "held_infants", "seated_infants",
               "max_connections", "refundable", "luggage_included", "cabin", "cabin_selection",
               "destinations", "sort", "desc", "itinerary_stops", "page", "departure_flexibility"}
    if set(payload) - allowed:
        raise DateError("Unsupported search fields")
    destination = payload["destinations"][0]
    if not isinstance(destination, dict) or set(destination) - {"origin", "destination", "departure_date", "return_date"}:
        raise DateError("Invalid destination")
    departure = parse_iso(destination.get("departure_date"))
    trip = payload.get("trip_type")
    if trip == "RT":
        if "departure_flexibility" in payload:
            raise DateError("Round-trip flexibility is not permitted")
        if parse_iso(destination.get("return_date")) < departure:
            raise DateError("Return date precedes departure")
        days = 1
    elif trip == "OW":
        if "return_date" in destination:
            raise DateError("Unexpected return date")
        flexibility = payload.get("departure_flexibility", {"days": 1})
        if not isinstance(flexibility, dict) or set(flexibility) != {"days"}:
            raise DateError("Invalid flexibility")
        days = validate_duration(flexibility["days"], limit)
    else:
        raise DateError("Invalid trip type")
    validate_duration(days, limit)
    return date_range(departure.isoformat(), days)


def eligible(dates):
    current = today()
    return tuple(value for value in dates if value >= current)


def french(value):
    return value.strftime("%d/%m/%Y")
