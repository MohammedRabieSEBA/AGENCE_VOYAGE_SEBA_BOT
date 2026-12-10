"""Resolve saved cabin criteria and run sequential single-cabin searches."""
import copy
import math

from backend.services import airports, cabins, dates, volz_api

LABELS = {"ECONOMY": "Economy", "PREMIUM_ECONOMY": "Premium Economy",
          "BUSINESS": "Business", "FIRST": "First"}


class SelectionError(ValueError):
    """Saved selection cannot be executed under current configuration."""


class AccessRevoked(Exception):
    pass


def valid_dzd(price):
    return (not isinstance(price, bool) and isinstance(price, (int, float))
            and getattr(price, "currency", None) == "DZD"
            and math.isfinite(price) and price >= 0)


def selection_from_payload(payload):
    if not isinstance(payload, dict):
        raise SelectionError("Invalid profile")
    if "cabin_selection" not in payload:
        selection = {"mode": "SELECTED", "classes": [payload.get("cabin")]}
    else:
        selection = payload["cabin_selection"]
    if not isinstance(selection, dict):
        raise SelectionError("Invalid cabin selection")
    mode = selection.get("mode")
    if mode == "ALL" and set(selection) == {"mode"}:
        return {"mode": "ALL"}
    if mode != "SELECTED" or set(selection) != {"mode", "classes"}:
        raise SelectionError("Invalid cabin selection")
    classes = selection["classes"]
    if not isinstance(classes, list) or not classes or any(not isinstance(c, str) or c not in cabins.CABINS for c in classes):
        raise SelectionError("Invalid cabin selection")
    return {"mode": "SELECTED", "classes": [c for c in cabins.CABINS if c in classes]}


async def route_options(origin, destination):
    classification = await airports.classify(origin, destination)
    try:
        config = await cabins.get_configuration(classification)
    except RuntimeError:
        raise SelectionError("Cabin configuration unavailable") from None
    if not config["enabled"]:
        raise SelectionError("No cabin is enabled")
    return classification, config


async def resolve(payload):
    selection = selection_from_payload(payload)
    try:
        destination = payload["destinations"][0]
        classification, config = await route_options(destination["origin"], destination["destination"])
    except (KeyError, IndexError, TypeError, ValueError):
        raise SelectionError("Invalid route") from None
    available = config["enabled"]
    chosen = available if selection["mode"] == "ALL" else selection["classes"]
    if not set(chosen).issubset(available):
        raise SelectionError("Selected cabins are disabled")
    return tuple(chosen), classification


def api_payload(payload, cabin):
    if cabin not in cabins.CABINS:
        raise SelectionError("Invalid cabin")
    if "departure_flexibility" in payload:
        raise SelectionError("Flexible dates must be resolved before requesting VOLZ")
    if not dates.eligible(dates.plan(payload, 1)):
        raise dates.DateError("Departure date expired")
    result = copy.deepcopy(payload)
    result.pop("cabin_selection", None)
    result["cabin"] = cabin
    return result


async def search(payload, selected, airline="", time_range=None, authorized=None, stop_at_price=None,
                 before_request=None):
    """Return results and per-class outcomes; stop immediately on a monitoring match."""
    offers, outcomes, seen = [], [], set()
    for cabin in selected:
        if authorized is not None and not await authorized():
            raise AccessRevoked
        try:
            request = api_payload(payload, cabin)
            if before_request is not None:
                await before_request()
            token = volz_api.request_guard.set(before_request)
            try:
                results, _ = await volz_api.search_flights(request, airline, time_range)
            finally:
                volz_api.request_guard.reset(token)
        except volz_api.SearchError:
            outcomes.append((cabin, None))
            continue
        if authorized is not None and not await authorized():
            raise AccessRevoked
        outcomes.append((cabin, len(results or ())))
        for result in results or ():
            price, text = result
            if stop_at_price is not None and valid_dzd(price) and price <= stop_at_price:
                return [result], outcomes
            key = getattr(result, "fingerprint", None)
            if key is not None and key in seen:
                continue
            if key is not None:
                seen.add(key)
            offers.append(result)
    # Only DZD prices are comparable; leave other currencies and unknown prices
    # in their original relative order after the comparable group.
    offers.sort(key=lambda result: (
        0 if valid_dzd(result[0]) else 1,
        float(result[0]) if valid_dzd(result[0]) else 0))
    return offers, outcomes


def summary(payload, classification, selected, outcomes, results):
    failures = sum(count is None for _, count in outcomes)
    title = "⚠️ RECHERCHE PARTIELLE" if failures and failures < len(outcomes) else (
        "❌ ÉCHEC TECHNIQUE" if failures else "✅ RECHERCHE TERMINÉE")
    route = payload["destinations"][0]
    lines = [title, "", f"Trajet : {route['origin']} → {route['destination']}",
             "Type : Vol national" if classification == "DOMESTIC" else "Type : Vol international",
             "", "Classes recherchées :"]
    lines.extend(f"• {LABELS[c]}" for c in selected)
    lines.append("")
    for cabin, count in outcomes:
        lines.append(f"{'❌' if count is None else '✅'} {LABELS[cabin]} : " +
                     ("Erreur temporaire" if count is None else ("Aucune offre" if count == 0 else f"{count} offres")))
    if failures:
        lines.append("\nLes résultats sont incomplets." if failures < len(outcomes) else "\nLa disponibilité n'a pas pu être vérifiée.")
    elif not results:
        lines.append("\nAucun vol trouvé pour ces critères.")
    if results:
        lines.append(f"\nRésultats disponibles : {len(results)}\nTri : prix DZD croissant")
    return "\n".join(lines)
