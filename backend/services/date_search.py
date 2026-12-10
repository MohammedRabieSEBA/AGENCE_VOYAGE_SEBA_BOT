"""Permission-checked date and cabin execution planning and coverage."""
import copy
import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass

from backend.services import cabin_search, dates, users


@dataclass(frozen=True)
class Execution:
    owner: int
    dates: tuple
    cabins: tuple
    classification: str
    proof: str


_SIGNING_KEY = secrets.token_bytes(32)


def _proof(payload, owner, planned, selected, classification):
    try:
        body = json.dumps([payload, owner, [day.isoformat() for day in planned], list(selected), classification],
                          sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError, AttributeError):
        raise dates.DateError("Invalid execution criteria") from None
    return hmac.new(_SIGNING_KEY, body, hashlib.sha256).hexdigest()


async def permission(user_id):
    try:
        user = await users.get_user(user_id)
        if not user or user["status"] != "AUTHORIZED":
            raise dates.DateError("Authorization unavailable")
        limit = user["max_days"]
        dates.validate_duration(1, limit)
        return limit
    except dates.DateError:
        raise
    except Exception:
        raise dates.DateError("Authorization unavailable") from None


async def prepare(payload, user_id, *, allow_elapsed=False):
    limit = await permission(user_id)
    planned = dates.plan(payload, limit)
    if not allow_elapsed and planned[0] < dates.today():
        raise dates.DateError("Departure date is in the past")
    if not dates.eligible(planned):
        raise dates.DateError("All departure dates expired")
    selected, classification = await cabin_search.resolve(payload)
    return Execution(user_id, planned, selected, classification,
                     _proof(payload, user_id, planned, selected, classification))


async def restore(payload, user_id, planned_dates, cabins, classification):
    """Revalidate a durable plan and issue a fresh process-local execution proof.

    An ALL selection remains frozen to the originally captured cabins even
    when the administrator subsequently enables additional cabins.
    """
    current = await prepare(payload, user_id, allow_elapsed=True)
    if (list(planned_dates) != [day.isoformat() for day in current.dates]
            or classification != current.classification
            or not cabins or not set(cabins).issubset(current.cabins)):
        raise dates.DateError("Captured execution is no longer available")
    selected = tuple(cabins)
    return Execution(user_id, current.dates, selected, classification,
                     _proof(payload, user_id, current.dates, selected, classification))


async def search(payload, execution, airline="", time_range=None, authorized=None,
                 stop_at_price=None, progress=None, observe=None, before_request=None):
    if authorized is None or not isinstance(execution, Execution) or not isinstance(execution.proof, str) or not hmac.compare_digest(
            execution.proof, _proof(payload, execution.owner, execution.dates, execution.cabins, execution.classification)):
        raise dates.DateError("Invalid execution")
    clean = copy.deepcopy(payload)
    clean.pop("departure_flexibility", None)
    offers, outcomes, seen = [], [], set()
    total = len(execution.dates) * len(execution.cabins)
    done = 0
    for day in execution.dates:
        for cabin in execution.cabins:
            if authorized is not None and not await authorized():
                raise cabin_search.AccessRevoked
            if day < dates.today():
                outcomes.append((day, cabin, "SKIPPED", 0))
                if observe is not None:
                    await observe(day, cabin, "SKIPPED", [])
            else:
                one = copy.deepcopy(clean)
                one["destinations"][0]["departure_date"] = day.isoformat()
                try:
                    found, status = await cabin_search.search(one, (cabin,), airline, time_range,
                                                              authorized=authorized, stop_at_price=stop_at_price,
                                                              before_request=before_request)
                    count = status[0][1]
                except dates.DateError:
                    if day >= dates.today():
                        raise
                    found, count = [], 0
                if day < dates.today():
                    outcomes.append((day, cabin, "SKIPPED", 0))
                    found = []
                else:
                    outcomes.append((day, cabin, "FAILED" if count is None else "SUCCESS", count))
                if observe is not None:
                    await observe(day, cabin, outcomes[-1][2], found)
                for result in found:
                    if stop_at_price is not None and cabin_search.valid_dzd(result[0]) and result[0] <= stop_at_price:
                        return [result], outcomes
                    fingerprint = getattr(result, "fingerprint", None)
                    key = (day, fingerprint)
                    if fingerprint is not None and key in seen:
                        continue
                    if fingerprint is not None:
                        seen.add(key)
                    offers.append(result)
            done += 1
            if progress is not None:
                await progress(done, total)
    offers.sort(key=lambda result: (
        0 if cabin_search.valid_dzd(result[0]) else 1,
        float(result[0]) if cabin_search.valid_dzd(result[0]) else 0))
    return offers, outcomes


def summary(payload, execution, outcomes, results):
    failed = [(day, cabin) for day, cabin, state, _ in outcomes if state == "FAILED"]
    skipped = [(day, cabin) for day, cabin, state, _ in outcomes if state == "SKIPPED"]
    completed = sum(state == "SUCCESS" for _, _, state, _ in outcomes)
    total = len(execution.dates) * len(execution.cabins)
    title = ("✅ RECHERCHE TERMINÉE" if not failed and not skipped else
             "❌ ÉCHEC TECHNIQUE" if failed and not completed and not skipped else "⚠️ RECHERCHE PARTIELLE")
    route = payload["destinations"][0]
    lines = [title, "", f"Trajet : {route['origin']} → {route['destination']}",
             "Type : Vol national" if execution.classification == "DOMESTIC" else "Type : Vol international",
             f"Période : {dates.french(execution.dates[0])} au {dates.french(execution.dates[-1])}",
             f"Jours recherchés : {len({day for day, _, state, _ in outcomes if state != 'SKIPPED'})}",
             "", "Classes recherchées :"]
    lines.extend(f"• {cabin_search.LABELS[cabin]}" for cabin in execution.cabins)
    lines.append(f"\nCombinaisons terminées : {completed}/{total}\nCombinaisons en erreur : {len(failed)}\nCombinaisons expirées : {len(skipped)}")
    if failed:
        lines.append("\nÉchecs :")
        lines.extend(f"{dates.french(day)} — {cabin_search.LABELS[cabin]}" for day, cabin in failed)
    if skipped:
        lines.append("\nDes dates expirées ont été ignorées.")
    if failed or skipped:
        lines.append("\nLes résultats affichés sont incomplets.")
    elif not results:
        lines.append("\nAucun vol trouvé pour ces critères.")
    if results:
        lines.append(f"\nRésultats disponibles : {len(results)}\nTri : prix DZD croissant")
    return "\n".join(lines)
