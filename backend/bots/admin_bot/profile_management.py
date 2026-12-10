"""Administrator profile management through the shared profile service."""
import copy
import re
import secrets

from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.state import State, StatesGroup

from backend.bots.admin_bot import bot as base, profile_name_sessions as names
from backend.bots.user_bot.bot import profile_summary
from backend.services import airports, cabin_search, date_search, dates, profiles

router = Router()


class AdminProfiles(StatesGroup):
    listing = State()
    details = State()
    editor = State()
    input = State()
    deletion = State()
    naming = State()


FIELDS = {
    "origin": ("Départ", "Code IATA de départ"),
    "destination": ("Arrivée", "Code IATA d'arrivée"),
    "trip_type": ("Type de voyage", "OW (aller simple) ou RT (aller-retour)"),
    "departure_date": ("Date de départ", "Date de départ YYYY-MM-DD"),
    "return_date": ("Date de retour", "Date de retour YYYY-MM-DD"),
    "days": ("Flexibilité", "Nombre de jours consécutifs (1 à 7, aller simple)"),
    "adults": ("Adultes", "Nombre d'adultes"),
    "children": ("Enfants", "Nombre d'enfants"),
    "held_infants": ("Bébés sur genoux", "Nombre de bébés sur genoux"),
    "seated_infants": ("Bébés avec siège", "Nombre de bébés avec siège"),
    "luggage_included": ("Bagage inclus", "0 ou 1"),
    "max_connections": ("Escales maximales", "Nombre maximal d'escales"),
    "refundable": ("Remboursable", "0 ou 1"),
    "cabin": ("Classes", "TOUTES ou codes séparés par des virgules : ECONOMY, PREMIUM_ECONOMY, BUSINESS, FIRST"),
    "airline": ("Compagnie", "Code de compagnie, ou NON pour toutes"),
}
KEYS = tuple(FIELDS)


def new_payload():
    return {"trip_type": "OW", "adults": 1, "children": 0, "held_infants": 0,
            "seated_infants": 0, "luggage_included": 0, "max_connections": 0,
            "refundable": 0, "cabin_selection": {"mode": "ALL"},
            "destinations": [{"origin": "", "destination": "", "departure_date": ""}],
            "departure_flexibility": {"days": 1}, "sort": "price", "desc": False,
            "itinerary_stops": {}}


async def respond(source, text, markup):
    if hasattr(source, "data"):
        await base.answer_callback(source, text, markup)
    else:
        await source.answer(text, reply_markup=markup, parse_mode=None)


async def render_list(source, state, actor, owner, page=0):
    if not names.authorized(actor):
        return
    try:
        entries = await profiles.list_active(actor, owner, as_admin=True)
    except (profiles.Unauthorized, dates.DateError):
        await respond(source, "❌ Utilisateur non autorisé ou accès administrateur indisponible.",
                      base.keyboard([("⬅️ Retour", f"user:{owner}")]))
        return
    page = max(0, min(page, max(0, (len(entries) - 1) // 5)))
    nonce = secrets.token_hex(6)
    refs = [{"name": p["name"], "revision": p["revision"], "invalid": p["invalid"]} for p in entries]
    await state.update_data(ap_actor=actor, ap_owner=owner, ap_nonce=nonce, ap_refs=refs, ap_page=page)
    await state.set_state(AdminProfiles.listing)
    base.reset_timer(actor, state, source.bot)
    visible = refs[page * 5:page * 5 + 5]
    text = f"📂 PROFILS DE L'UTILISATEUR {owner}\n\n" + (
        "\n".join(f"• {str(r['name'])[:80]}{' ⚠️' if r['invalid'] else ''}" for r in visible)
        if visible else "Aucun profil actif.")
    rows = [[(f"📄 Consulter : {str(ref['name'])[:32]}", f"ap:{nonce}:o{page * 5 + i}")]
            for i, ref in enumerate(visible)]
    nav = []
    if page:
        nav.append(("⬅️ Préc.", f"ap:{nonce}:prev"))
    if (page + 1) * 5 < len(refs):
        nav.append(("Suiv. ➡️", f"ap:{nonce}:next"))
    if nav:
        rows.append(nav)
    rows.extend([[("➕ Nouveau profil", f"ap:{nonce}:new")],
                 [("⬅️ Retour", f"ap:{nonce}:back"), ("❌ Annuler", f"ap:{nonce}:cancel")]])
    await respond(source, text, base.keyboard(*rows))


@router.callback_query(F.data.startswith("apopen:"))
async def open_profiles(callback, state):
    data = await state.get_data()
    nonce = callback.data.removeprefix("apopen:")
    owner = data.get("ap_target")
    if not names.authorized(callback.from_user.id) or nonce != data.get("ap_open_nonce") or not isinstance(owner, int):
        await callback.answer("Bouton expiré.")
        return
    await render_list(callback, state, callback.from_user.id, owner)


async def render_details(source, state, data, ref):
    actor, owner = data["ap_actor"], data["ap_owner"]
    try:
        profile = await profiles.get(actor, owner, ref["name"], as_admin=True)
        if profile["revision"] != ref["revision"]:
            raise profiles.Conflict()
        invalid = False
    except profiles.Invalid:
        profile, invalid = {"name": ref["name"], "payload": None}, True
    except (profiles.Conflict, profiles.Missing, profiles.Expired, profiles.Unauthorized, dates.DateError):
        await respond(source, "⚠️ Profil modifié, expiré ou indisponible. Actualisez la liste.",
                      base.keyboard([("🔄 Actualiser", f"ap:{data['ap_nonce']}:list")]))
        return
    nonce = secrets.token_hex(6)
    await state.update_data(ap_nonce=nonce, ap_ref=ref)
    await state.set_state(AdminProfiles.details)
    base.reset_timer(actor, state, source.bot)
    text = f"👤 Utilisateur : {owner}\n\n" + profile_summary(profile)
    if not invalid:
        try:
            await cabin_search.resolve(profile["payload"])
        except cabin_search.SelectionError:
            text += "\n⚠️ Sélection de classes indisponible."
    rows = [] if invalid else [[("✏️ Modifier", f"ap:{nonce}:edit")]]
    rows.extend([[("🗑 Supprimer", f"ap:{nonce}:delete")],
                 [("⬅️ Retour", f"ap:{nonce}:list"), ("❌ Annuler", f"ap:{nonce}:cancel")]])
    await respond(source, text[:4000], base.keyboard(*rows))


async def render_editor(source, state, data, page=0):
    nonce = secrets.token_hex(6)
    await state.update_data(ap_nonce=nonce, ap_edit_page=page)
    await state.set_state(AdminProfiles.editor)
    base.reset_timer(data["ap_actor"], state, source.bot)
    profile = {"name": (data.get("ap_ref") or {}).get("name", "NOUVEAU"),
               "payload": data["ap_draft"], "airline": data.get("ap_airline", "")}
    text = (f"👤 Utilisateur : {data['ap_owner']}\n\n{profile_summary(profile)}\n\n"
            "✏️ Choisissez un champ à modifier. Les autres valeurs sont conservées.")
    start = page * 8
    rows = [[(FIELDS[field][0], f"ap:{nonce}:f{KEYS.index(field)}")] for field in KEYS[start:start + 8]]
    nav = []
    if page:
        nav.append(("⬅️ Préc.", f"ap:{nonce}:eprev"))
    if start + 8 < len(KEYS):
        nav.append(("Suiv. ➡️", f"ap:{nonce}:enext"))
    if nav:
        rows.append(nav)
    rows.extend([[("✅ Valider", f"ap:{nonce}:save")],
                 [("⬅️ Retour", f"ap:{nonce}:list"), ("❌ Annuler", f"ap:{nonce}:cancel")]])
    await respond(source, text[:4000], base.keyboard(*rows))


def change_field(data, field, value):
    payload = copy.deepcopy(data["ap_draft"])
    route = payload["destinations"][0]
    value = value.strip()
    airline = data.get("ap_airline", "")
    if field in ("origin", "destination"):
        route[field] = airports.normalize_code(value)
    elif field in ("departure_date", "return_date"):
        if field == "return_date" and payload["trip_type"] != "RT":
            raise ValueError
        route[field] = dates.parse_iso(value).isoformat()
    elif field == "trip_type":
        trip = value.upper()
        if trip not in ("OW", "RT"):
            raise ValueError
        payload["trip_type"] = trip
        if trip == "OW":
            route.pop("return_date", None)
            payload.setdefault("departure_flexibility", {"days": 1})
        else:
            payload.pop("departure_flexibility", None)
    elif field == "cabin":
        if value.upper() == "TOUTES":
            selection = {"mode": "ALL"}
        else:
            selection = {"mode": "SELECTED", "classes": [x.strip().upper() for x in value.split(",")]}
        cabin_search.selection_from_payload({"cabin_selection": selection})
        payload.pop("cabin", None)
        payload["cabin_selection"] = selection
    elif field == "airline":
        airline = "" if value.upper() == "NON" else value.upper()
    else:
        if not value.isascii() or not value.isdigit() or len(value) > 6:
            raise ValueError
        number = int(value)
        if field == "days":
            if payload["trip_type"] != "OW":
                raise ValueError
            dates.validate_duration(number, 7)
            payload["departure_flexibility"] = {"days": number}
        else:
            if field in ("luggage_included", "refundable") and number not in (0, 1):
                raise ValueError
            if field == "adults" and number < 1:
                raise ValueError
            payload[field] = number
    return payload, airline


@router.message(AdminProfiles.input, ~Command("annuler"))
async def field_input(message, state):
    data = await state.get_data()
    if not names.authorized(message.from_user.id) or data.get("ap_actor") != message.from_user.id:
        return
    try:
        draft, airline = change_field(data, data["ap_field"], message.text or "")
    except (ValueError, KeyError, TypeError, dates.DateError, cabin_search.SelectionError):
        await message.answer("❌ Valeur invalide. Réessayez ou utilisez /annuler.", parse_mode=None)
        return
    await state.update_data(ap_draft=draft, ap_airline=airline)
    data = await state.get_data()
    await render_editor(message, state, data, data.get("ap_edit_page", 0))


@router.message(AdminProfiles.naming, ~Command("annuler"))
async def name_input(message, state):
    session = names.sessions.get(message.from_user.id)
    owner = session.owner if session else None
    outcome = await names.submit(message, state)
    texts = {"saved": "✅ Profil créé.", "duplicate": "❌ Nom déjà utilisé. Répondez au message initial avec un autre nom.",
             "invalid": "❌ Nom ou critères invalides. Répondez au message initial ou /annuler.",
             "reply": "↩️ Répondez au message qui demande le nom du profil.",
             "expired": "❌ Profil ou période expiré.", "unauthorized": "❌ Autorisation indisponible."}
    if outcome in texts and names.authorized(message.from_user.id):
        markup = base.keyboard([("⬅️ Retour à la fiche", f"user:{owner}")]) if owner and outcome in ("saved", "expired") else None
        await message.answer(texts[outcome], reply_markup=markup, parse_mode=None)


@router.message(Command("annuler"), StateFilter("*"))
async def cancel_message(message, state):
    data = await state.get_data()
    owner = data.get("ap_owner")
    if not owner:
        return
    await base.clear_session(message.from_user.id, state)
    await message.answer("❌ Opération annulée.", reply_markup=base.keyboard([("⬅️ Retour à la fiche", f"user:{owner}")]), parse_mode=None)


@router.callback_query(F.data.startswith("ap:"))
async def action(callback, state):
    data = await state.get_data()
    current = await state.get_state()
    parts = (callback.data or "").split(":")
    actor = callback.from_user.id
    if (len(parts) != 3 or not re.fullmatch(r"[0-9a-f]{12}", parts[1]) or parts[1] != data.get("ap_nonce")
            or data.get("ap_actor") != actor or not names.authorized(actor) or not isinstance(data.get("ap_owner"), int)):
        await callback.answer("Opération expirée.")
        return
    owner, cmd = data["ap_owner"], parts[2]
    if cmd == "cancel" or cmd == "back":
        await base.clear_session(actor, state)
        from backend.bots.admin_bot.management import show_user
        await show_user(callback, state, owner)
        return
    if cmd == "list":
        await render_list(callback, state, actor, owner, data.get("ap_page", 0))
        return
    if current == AdminProfiles.listing.state:
        if cmd in ("prev", "next"):
            await render_list(callback, state, actor, owner, data.get("ap_page", 0) + (1 if cmd == "next" else -1))
        elif cmd == "new":
            await state.update_data(ap_mode="create", ap_draft=new_payload(), ap_airline="", ap_ref=None)
            await render_editor(callback, state, await state.get_data())
        elif cmd.startswith("o") and cmd[1:].isascii() and cmd[1:].isdigit():
            idx, refs, page = int(cmd[1:]), data.get("ap_refs", []), data.get("ap_page", 0)
            if page * 5 <= idx < min((page + 1) * 5, len(refs)):
                await render_details(callback, state, data, refs[idx])
            else:
                await callback.answer("Profil indisponible.")
        else:
            await callback.answer()
        return
    if current == AdminProfiles.details.state:
        ref = data.get("ap_ref") or {}
        if cmd == "delete":
            nonce = secrets.token_hex(6)
            await state.update_data(ap_nonce=nonce)
            await state.set_state(AdminProfiles.deletion)
            await respond(callback, f"🗑 Confirmer la suppression du profil {str(ref.get('name', ''))[:100]} ?\nUtilisateur : {owner}",
                          base.keyboard([("✅ Confirmer", f"ap:{nonce}:confirm")],
                                        [("⬅️ Retour", f"ap:{nonce}:list"), ("❌ Annuler", f"ap:{nonce}:cancel")]))
        elif cmd == "edit":
            try:
                profile = await profiles.get(actor, owner, ref["name"], as_admin=True)
                if profile["revision"] != ref["revision"]:
                    raise profiles.Conflict()
            except (profiles.ProfileError, dates.DateError):
                await respond(callback, "⚠️ Profil modifié ou indisponible. Actualisez la liste.",
                              base.keyboard([("🔄 Actualiser", f"ap:{data['ap_nonce']}:list")]))
                return
            await state.update_data(ap_mode="edit", ap_draft=copy.deepcopy(profile["payload"]), ap_airline=profile["airline"])
            await render_editor(callback, state, await state.get_data())
        else:
            await callback.answer()
        return
    if current == AdminProfiles.deletion.state and cmd == "confirm":
        ref = data.get("ap_ref") or {}
        try:
            try:
                current_profile = await profiles.get(actor, owner, ref["name"], as_admin=True)
                if current_profile["revision"] != ref["revision"]:
                    raise profiles.Conflict()
            except profiles.Invalid:
                pass
            await profiles.delete(actor, owner, ref["name"], ref["revision"], as_admin=True)
        except (profiles.ProfileError, dates.DateError, KeyError):
            await respond(callback, "⚠️ Profil modifié, expiré ou indisponible. Actualisez la liste.",
                          base.keyboard([("🔄 Actualiser", f"ap:{data['ap_nonce']}:list")]))
        else:
            await render_list(callback, state, actor, owner, data.get("ap_page", 0))
        return
    if current == AdminProfiles.editor.state:
        page = data.get("ap_edit_page", 0)
        if cmd == "editor":
            await render_editor(callback, state, data, page)
        elif cmd in ("eprev", "enext"):
            await render_editor(callback, state, data, max(0, min(1, page + (1 if cmd == "enext" else -1))))
        elif cmd.startswith("f") and cmd[1:].isdigit() and int(cmd[1:]) < len(KEYS):
            field = KEYS[int(cmd[1:])]
            await state.update_data(ap_field=field)
            await state.set_state(AdminProfiles.input)
            base.reset_timer(actor, state, callback.bot)
            await respond(callback, f"✏️ {FIELDS[field][0]}\n\n{FIELDS[field][1]}\n\n/annuler pour abandonner.",
                          base.keyboard([("⬅️ Retour", f"ap:{data['ap_nonce']}:editor"),
                                         ("❌ Annuler", f"ap:{data['ap_nonce']}:cancel")]))
        elif cmd == "save":
            try:
                if data["ap_mode"] == "create":
                    limit = await date_search.permission(owner)
                    await profiles._validate(data["ap_draft"], data.get("ap_airline", ""), limit, new=True)
                    await callback.answer()
                    if not await names.begin(callback, state, owner, data["ap_draft"], data.get("ap_airline", ""),
                                             AdminProfiles.naming.state, base.cancel_timer):
                        if names.authorized(actor):
                            base.reset_timer(actor, state, callback.bot)
                            await callback.message.answer("❌ Impossible de demander le nom. Réessayez.", parse_mode=None)
                        else:
                            await base.clear_session(actor, state)
                else:
                    ref = data["ap_ref"]
                    profile = await profiles.get(actor, owner, ref["name"], as_admin=True)
                    if profile["revision"] != ref["revision"]:
                        raise profiles.Conflict()
                    await profiles.modify(actor, owner, ref["name"], ref["revision"], data["ap_draft"],
                                          data.get("ap_airline", ""), as_admin=True,
                                          require_eligible_original=True)
                    await render_list(callback, state, actor, owner, data.get("ap_page", 0))
            except profiles.Conflict:
                await respond(callback, "⚠️ Profil modifié entre-temps. Actualisez avant de continuer.",
                              base.keyboard([("🔄 Actualiser", f"ap:{data['ap_nonce']}:list")]))
            except (profiles.ProfileError, dates.DateError, KeyError):
                await respond(callback, "❌ Critères invalides, expirés ou non autorisés. Vérifiez le trajet, les dates et les classes.",
                              base.keyboard([("⬅️ Modifier", f"ap:{data['ap_nonce']}:editor")]))
        else:
            await callback.answer()
        return
    if cmd == "editor" and current in (AdminProfiles.input.state, AdminProfiles.editor.state):
        await render_editor(callback, state, data, data.get("ap_edit_page", 0))
        return
    await callback.answer("Opération expirée.")
