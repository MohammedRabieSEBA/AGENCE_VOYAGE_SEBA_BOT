import asyncio
import copy
import re
import secrets
import time
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command, StateFilter
from aiogram.enums import ParseMode
from aiogram.client.default import DefaultBotProperties
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery
from backend.database import db_manager
from backend.services import volz_api, airports, cabins, cabin_search, dates, date_search, profiles as profile_service
from backend.services import tasks as task_service, task_executor
from backend.config import user_token, session_timeout
from backend.bots.user_bot import access, profile_sessions, task_management
import logging

bot = None
monitor_executor = None
dp = Dispatcher()
dp.message.outer_middleware(access.UserAccessMiddleware())
dp.callback_query.outer_middleware(access.UserAccessMiddleware())

_MONITOR_DURATION = r"(?:[0-9]{1,19}|[0-9]{2,19}:[0-9]{2}:[0-9]{2}:[0-9]{2})"
MONITORING_REGEX = re.compile(
    rf"^([A-Z0-9_]+)-({_MONITOR_DURATION})\(([0-9]{{1,19}})\)-([0-9]+(\.[0-9]+)?)-\[([0-9]{{2}}:[0-9]{{2}})-([0-9]{{2}}:[0-9]{{2}})\]$")
MONITORING_PARAMS_REGEX = re.compile(
    rf"^({_MONITOR_DURATION})\(([0-9]{{1,19}})\)-([0-9]+(?:\.[0-9]+)?)-\[([0-9]{{2}}:[0-9]{{2}})-([0-9]{{2}}:[0-9]{{2}})\]$")

# ==========================================
# ⏱️ GESTION DU TIMEOUT (3 MINUTES)
# ==========================================
fsm_timeouts = {}

async def fsm_timeout_task(chat_id: int, state: FSMContext):
    try:
        await asyncio.sleep(session_timeout())
        async with profile_sessions.lock_for(state.key.user_id, chat_id):
            if profile_sessions.current(state.key.user_id, chat_id):
                return
            curr_state = await state.get_state()
            if curr_state is not None:
                await state.clear()
                if await access.authorized(chat_id):
                    try:
                        await bot.send_message(chat_id, "⏳ Temps écoulé. L'opération en cours a été annulée.")
                    except Exception:
                        logging.getLogger(__name__).warning("Could not send session timeout notification")
    finally:
        if fsm_timeouts.get(chat_id) is asyncio.current_task():
            fsm_timeouts.pop(chat_id, None)
            if access.sessions.get(chat_id) is state:
                access.sessions.pop(chat_id, None)

def reset_fsm_timeout(chat_id: int, state: FSMContext):
    if chat_id in fsm_timeouts:
        fsm_timeouts[chat_id].cancel()
    fsm_timeouts[chat_id] = asyncio.create_task(fsm_timeout_task(chat_id, state))

def clear_fsm_timeout(chat_id: int):
    if chat_id in fsm_timeouts:
        fsm_timeouts[chat_id].cancel()
        del fsm_timeouts[chat_id]


# ==========================================
# MACHINE À ÉTATS POUR /recherche
# ==========================================
class FormRecherche(StatesGroup):
    origine = State()
    destination = State()
    type_voyage = State()
    date_aller = State()
    date_flex = State()
    date_retour = State()
    passagers = State()
    bagages = State()
    escales = State()
    classe_vol = State() # <-- NOUVEL ETAT POUR LA CLASSE
    compagnie = State()
    resultats_affiches = State()
    nom_profil = State()


class FormProfil(StatesGroup):
    liste = State()
    details = State()
    suppression = State()
    surveillance = State()


async def search_choice_nonce(state):
    data = await state.get_data()
    if data.get("profile_mode") not in ("create", "edit"):
        return None
    nonce = secrets.token_hex(5)
    await state.update_data(choice_nonce=nonce)
    return nonce


def search_choice(base, nonce):
    return f"{base}:{nonce}" if nonce else base


async def valid_search_choice(callback, state, prefix, choices):
    data = await state.get_data()
    raw = callback.data or ""
    base = raw.split(":", 1)[0]
    nonce = data.get("choice_nonce")
    expected = search_choice(base, nonce if data.get("profile_mode") in ("create", "edit") else None)
    if base not in choices or raw != expected or (data.get("profile_mode") in ("create", "edit") and not nonce):
        await callback.answer("Bouton expiré.")
        return None
    return base[len(prefix):]


@dp.message(Command("start"), StateFilter("*"))
async def welcome(message: types.Message, state: FSMContext):
    clear_fsm_timeout(message.chat.id)
    await profile_sessions.replace(state)
    keyboard = task_management.main_menu()
    await message.answer("✈️ VOLZ BOT\n\nBienvenue !\n\nChoisissez une action :", reply_markup=keyboard)


@dp.callback_query(F.data == "menu_search")
async def menu_search(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await start_recherche(callback.message, state)


@dp.callback_query(F.data == "menu_profiles")
async def menu_profiles(callback: CallbackQuery, state: FSMContext):
    await open_profile_list(callback.message, state, callback.from_user.id)
    await callback.answer()


@dp.callback_query(F.data == "menu_tasks")
async def menu_tasks(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await task_management.open_tasks(callback.message, state, callback.from_user.id)


@dp.message(Command("taches"), StateFilter("*"))
async def cmd_taches(message: types.Message, state: FSMContext):
    await task_management.open_tasks(message, state, message.from_user.id)


@dp.message(Command("annuler"), StateFilter("*"))
async def cancel_operation(message: types.Message, state: FSMContext):
    clear_fsm_timeout(message.chat.id)
    await profile_sessions.replace(state)
    await message.answer("❌ Opération annulée.")

@dp.message(Command("recherche"), StateFilter('*'))
async def start_recherche(message: types.Message, state: FSMContext):
    await profile_sessions.replace(state, new_state=FormRecherche.origine)
    reset_fsm_timeout(message.chat.id, state)
    await message.answer("✈️ Quel est l'aéroport de **départ** (Code IATA, ex: ALG) ?\n/annuler pour abandonner.")

@dp.message(FormRecherche.origine)
async def process_origine(message: types.Message, state: FSMContext):
    reset_fsm_timeout(message.chat.id, state)
    try:
        origin = airports.normalize_code(message.text)
    except ValueError:
        await message.answer("❌ Code IATA invalide. Envoyez trois lettres (ex. ALG).")
        return
    await state.update_data(origin=origin)
    await message.answer("🛬 Quel est l'aéroport d'**arrivée** (Code IATA, ex: PAR) ?")
    await state.set_state(FormRecherche.destination)

@dp.message(FormRecherche.destination)
async def process_destination(message: types.Message, state: FSMContext):
    reset_fsm_timeout(message.chat.id, state)
    try:
        destination = airports.normalize_code(message.text)
    except ValueError:
        await message.answer("❌ Code IATA invalide. Envoyez trois lettres (ex. CDG).")
        return
    data = await state.get_data()
    try:
        classification, config = await cabin_search.route_options(data["origin"], destination)
    except cabin_search.SelectionError:
        await message.answer("❌ Configuration des classes indisponible. Veuillez réessayer plus tard.")
        return
    await state.update_data(destination=destination, route_classification=classification,
                            cabin_revision=config["revision"], cabin_options=config["enabled"])
    nonce = await search_choice_nonce(state)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Aller simple", callback_data=search_choice("type_OW", nonce))],
        [InlineKeyboardButton(text="Aller-Retour", callback_data=search_choice("type_RT", nonce))]
    ])
    await message.answer("🔄 Type de voyage :", reply_markup=kb)
    await state.set_state(FormRecherche.type_voyage)

@dp.callback_query(FormRecherche.type_voyage, F.data.startswith("type_"))
async def process_type_voyage(callback: CallbackQuery, state: FSMContext):
    trip_type = await valid_search_choice(callback, state, "type_", {"type_OW", "type_RT"})
    if trip_type is None:
        return
    await callback.answer()
    reset_fsm_timeout(callback.message.chat.id, state)
    await state.update_data(trip_type=trip_type)
    await callback.message.edit_text(f"Type choisi : {'Aller simple' if trip_type == 'OW' else 'Aller-Retour'}")
    await callback.message.answer("📅 Date de l'**aller** (Format YYYY-MM-DD, ex: 2026-06-08) :")
    await state.set_state(FormRecherche.date_aller)

@dp.message(FormRecherche.date_aller)
async def process_date_aller(message: types.Message, state: FSMContext):
    reset_fsm_timeout(message.chat.id, state)
    try:
        departure = dates.parse_iso(message.text)
        if departure < dates.today():
            raise dates.DateError("Past date")
    except dates.DateError:
        await message.answer("❌ Date invalide ou passée. Utilisez le format YYYY-MM-DD.")
        return
    await state.update_data(dep_date=departure.isoformat(), flex_days=1)
    data = await state.get_data()
    if data['trip_type'] == "RT":
        await message.answer("📅 Date de **retour** (Format YYYY-MM-DD) :")
        await state.set_state(FormRecherche.date_retour)
    else:
        try:
            limit = await date_search.permission(message.from_user.id)
        except dates.DateError:
            return
        if limit == 1:
            await ask_passengers(message, state)
        else:
            await state.set_state(FormRecherche.date_flex)
            await show_flex_options(message, state, limit, edit=False)


async def show_flex_options(message, state, limit, edit=True, changed=False):
    data = await state.get_data()
    nonce = secrets.token_hex(5)
    await state.update_data(flex_nonce=nonce, flex_limit=limit, flex_stage="options")
    choices = [InlineKeyboardButton(text=f"{day} jour{'s' if day > 1 else ''}",
                                    callback_data=f"df:{nonce}:v{day}") for day in range(1, limit + 1)]
    rows = [choices[i:i + 3] for i in range(0, len(choices), 3)]
    rows.append([InlineKeyboardButton(text="⬅️ Retour", callback_data=f"df:{nonce}:back"),
                 InlineKeyboardButton(text="❌ Annuler", callback_data=f"df:{nonce}:cancel")])
    text = (f"📅 FLEXIBILITÉ DE DÉPART\n\nDate initiale : {dates.french(dates.parse_iso(data['dep_date']))}\n\n"
            f"Sur combien de jours souhaitez-vous rechercher ?\n\nVotre limite autorisée : {limit} jours"
            + ("\n\n⚠️ Votre limite a changé. Choisissez à nouveau." if changed else ""))
    if edit:
        await message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode=None)
    else:
        await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode=None)


@dp.callback_query(FormRecherche.date_flex, F.data.startswith("df:"))
async def process_flex(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    parts = callback.data.split(":")
    if len(parts) != 3 or parts[1] != data.get("flex_nonce"):
        await callback.answer()
        return
    action = parts[2]
    if action == "cancel":
        clear_fsm_timeout(callback.message.chat.id)
        await state.clear()
        await callback.answer()
        await callback.message.edit_text("Recherche annulée.")
        return
    if action == "back":
        await state.set_state(FormRecherche.date_aller)
        reset_fsm_timeout(callback.message.chat.id, state)
        await callback.answer()
        await callback.message.edit_text("📅 Date de l'aller (format YYYY-MM-DD) :")
        return
    try:
        limit = await date_search.permission(callback.from_user.id)
    except dates.DateError:
        await callback.answer()
        return
    if limit != data.get("flex_limit"):
        await callback.answer()
        reset_fsm_timeout(callback.message.chat.id, state)
        await show_flex_options(callback.message, state, limit, changed=True)
        return
    if action == "modify" and data.get("flex_stage") == "confirm":
        await callback.answer()
        reset_fsm_timeout(callback.message.chat.id, state)
        await show_flex_options(callback.message, state, limit)
        return
    if data.get("flex_stage") == "options" and action.startswith("v") and action[1:] in tuple(str(i) for i in range(1, 8)):
        try:
            days = dates.validate_duration(int(action[1:]), limit)
            span = dates.date_range(data["dep_date"], days)
        except dates.DateError:
            await callback.answer("Durée non autorisée.", show_alert=True)
            return
        nonce = secrets.token_hex(5)
        await state.update_data(flex_days=days, flex_nonce=nonce, flex_stage="confirm")
        reset_fsm_timeout(callback.message.chat.id, state)
        await callback.answer()
        await callback.message.edit_text(
            f"✅ PÉRIODE SÉLECTIONNÉE\n\n📅 Du {dates.french(span[0])} au {dates.french(span[-1])}\n🔎 Nombre de jours : {days}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✅ Confirmer", callback_data=f"df:{nonce}:confirm")],
                [InlineKeyboardButton(text="✏️ Modifier", callback_data=f"df:{nonce}:modify"),
                 InlineKeyboardButton(text="❌ Annuler", callback_data=f"df:{nonce}:cancel")]]), parse_mode=None)
        return
    if action == "confirm" and data.get("flex_stage") == "confirm":
        try:
            dates.validate_duration(data["flex_days"], limit)
            if dates.parse_iso(data["dep_date"]) < dates.today():
                raise dates.DateError("Past date")
        except (dates.DateError, KeyError):
            await callback.answer("Période invalide ou expirée.", show_alert=True)
            return
        await callback.answer()
        reset_fsm_timeout(callback.message.chat.id, state)
        await callback.message.edit_text("✅ Période confirmée.")
        await ask_passengers(callback.message, state)
        return
    await callback.answer()

@dp.message(FormRecherche.date_retour)
async def process_date_retour(message: types.Message, state: FSMContext):
    reset_fsm_timeout(message.chat.id, state)
    try:
        returned = dates.parse_iso(message.text)
        data = await state.get_data()
        if returned < dates.parse_iso(data["dep_date"]):
            raise dates.DateError("Invalid return")
    except dates.DateError:
        await message.answer("❌ La date de retour doit être valide et ne pas précéder l'aller.")
        return
    await state.update_data(ret_date=returned.isoformat())
    await ask_passengers(message, state)

async def ask_passengers(message: types.Message, state: FSMContext):
    await message.answer("👨‍👩‍👦 Nombre d'**adultes** :")
    await state.set_state(FormRecherche.passagers)

@dp.message(FormRecherche.passagers)
async def process_passengers(message: types.Message, state: FSMContext):
    reset_fsm_timeout(message.chat.id, state)
    try:
        adults = int(message.text.strip())
        if adults < 1:
            raise ValueError
    except (ValueError, AttributeError):
        await message.answer("❌ Indiquez un nombre entier positif d'adultes.")
        return
    await state.update_data(adults=adults)
    nonce = await search_choice_nonce(state)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Sans bagage exigé", callback_data=search_choice("bag_0", nonce))],
        [InlineKeyboardButton(text="Bagage en soute inclus", callback_data=search_choice("bag_1", nonce))]
    ])
    await message.answer("🧳 Option de bagages :", reply_markup=kb)
    await state.set_state(FormRecherche.bagages)

@dp.callback_query(FormRecherche.bagages, F.data.startswith("bag_"))
async def process_bagages(callback: CallbackQuery, state: FSMContext):
    choice = await valid_search_choice(callback, state, "bag_", {"bag_0", "bag_1"})
    if choice is None:
        return
    await callback.answer()
    reset_fsm_timeout(callback.message.chat.id, state)
    bag = int(choice)
    await state.update_data(luggage=bag)
    await callback.message.edit_text("Bagage sélectionné.")
    nonce = await search_choice_nonce(state)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Vol Direct uniquement", callback_data=search_choice("esc_0", nonce))],
        [InlineKeyboardButton(text="Jusqu'à 1 escale", callback_data=search_choice("esc_1", nonce))]
    ])
    await callback.message.answer("🔄 Escales :", reply_markup=kb)
    await state.set_state(FormRecherche.escales)

@dp.callback_query(FormRecherche.escales, F.data.startswith("esc_"))
async def process_escales(callback: CallbackQuery, state: FSMContext):
    choice = await valid_search_choice(callback, state, "esc_", {"esc_0", "esc_1"})
    if choice is None:
        return
    await callback.answer()
    reset_fsm_timeout(callback.message.chat.id, state)
    esc = int(choice)
    await state.update_data(max_conn=esc)
    await callback.message.edit_text("Option d'escale sélectionnée.")
    
    data = await state.get_data()
    classification, config = await cabin_search.route_options(data["origin"], data["destination"])
    available = config["enabled"]
    has_previous = "cabin_selected" in data and data.get("cabin_options") == available
    prior = data.get("cabin_selected", [])
    if "cabin_selected" in data and data.get("cabin_mode") == "ALL":
        selected = list(available)
        mode = "ALL"
    elif has_previous:
        selected = [c for c in available if c in prior]
        mode = "SELECTED"
    else:
        selected = ["ECONOMY" if "ECONOMY" in available else available[0]]
        mode = "SELECTED"
    await state.update_data(route_classification=classification, cabin_revision=config["revision"],
                            cabin_options=available, cabin_selected=selected, cabin_mode=mode)
    await state.set_state(FormRecherche.classe_vol)
    changed = has_previous and mode == "SELECTED" and set(selected) != set(prior)
    await show_cabin_selection(callback.message, state, edit=False, changed=changed)


async def show_cabin_selection(message, state, edit=True, changed=False):
    data = await state.get_data()
    nonce = secrets.token_hex(5)
    await state.update_data(cabin_nonce=nonce)
    selected = data["cabin_selected"]
    rows = [[InlineKeyboardButton(text=f"{'✅' if cabin in selected else '⬜'} {cabin_search.LABELS[cabin]}",
                                  callback_data=f"cs:{nonce}:t{cabins.CABINS.index(cabin)}")]
            for cabin in data["cabin_options"]]
    rows.extend([[InlineKeyboardButton(text="🌐 Toutes les classes", callback_data=f"cs:{nonce}:all")],
                 [InlineKeyboardButton(text=f"✅ Valider ({len(selected)})", callback_data=f"cs:{nonce}:confirm")],
                 [InlineKeyboardButton(text="⬅️ Retour", callback_data=f"cs:{nonce}:back"),
                  InlineKeyboardButton(text="❌ Annuler", callback_data=f"cs:{nonce}:cancel")]])
    text = (f"💺 CLASSES DE RÉSERVATION\n\nTrajet : {data['origin']} → {data['destination']}\n"
            f"Type : {'Vol national' if data['route_classification'] == 'DOMESTIC' else 'Vol international'}\n\n"
            + ("⚠️ Configuration modifiée. Vérifiez votre sélection.\n\n" if changed else "")
            + "Sélectionnez une ou plusieurs classes.")
    markup = InlineKeyboardMarkup(inline_keyboard=rows)
    if edit:
        await message.edit_text(text, reply_markup=markup, parse_mode=None)
    else:
        await message.answer(text, reply_markup=markup, parse_mode=None)


@dp.callback_query(FormRecherche.classe_vol, F.data.startswith("cs:"))
async def process_classe_vol(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    parts = callback.data.split(":")
    if len(parts) != 3 or parts[1] != data.get("cabin_nonce"):
        await callback.answer()
        return
    action = parts[2]
    available = data["cabin_options"]
    selected = list(data["cabin_selected"])
    if action not in ("back", "cancel"):
        classification, config = await cabin_search.route_options(data["origin"], data["destination"])
        if (classification != data["route_classification"] or config["revision"] != data["cabin_revision"]
                or config["enabled"] != available):
            new_available = config["enabled"]
            if data["cabin_mode"] == "ALL":
                selected, mode = list(new_available), "ALL"
            else:
                selected = [c for c in new_available if c in selected]
                if not selected:
                    selected = ["ECONOMY" if "ECONOMY" in new_available else new_available[0]]
                mode = "SELECTED"
            await state.update_data(route_classification=classification, cabin_revision=config["revision"],
                                    cabin_options=new_available, cabin_selected=selected, cabin_mode=mode)
            reset_fsm_timeout(callback.message.chat.id, state)
            await callback.answer()
            await show_cabin_selection(callback.message, state, changed=True)
            return
    if action.startswith("t") and action[1:] in ("0", "1", "2", "3"):
        cabin = cabins.CABINS[int(action[1:])]
        if cabin not in available:
            await callback.answer("Classe non disponible.")
            return
        selected = [c for c in available if (c in selected) != (c == cabin)]
        await state.update_data(cabin_selected=selected, cabin_mode="SELECTED")
    elif action == "all":
        if data.get("cabin_mode") == "ALL":
            await state.update_data(cabin_selected=[], cabin_mode="SELECTED")
        else:
            await state.update_data(cabin_selected=list(available), cabin_mode="ALL")
    elif action == "cancel":
        clear_fsm_timeout(callback.message.chat.id)
        await state.clear()
        await callback.message.edit_text("Recherche annulée.")
        await callback.answer()
        return
    elif action == "back":
        await state.set_state(FormRecherche.escales)
        nonce = await search_choice_nonce(state)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Vol Direct uniquement", callback_data=search_choice("esc_0", nonce))],
            [InlineKeyboardButton(text="Jusqu'à 1 escale", callback_data=search_choice("esc_1", nonce))]])
        await callback.message.edit_text("🔄 Escales :", reply_markup=kb)
        reset_fsm_timeout(callback.message.chat.id, state)
        await callback.answer()
        return
    elif action == "confirm":
        if not selected:
            await callback.answer("Sélectionnez au moins une classe.", show_alert=True)
            return
        selection = {"mode": "ALL"} if data["cabin_mode"] == "ALL" else {"mode": "SELECTED", "classes": selected}
        await state.update_data(cabin_selection=selection)
        await state.set_state(FormRecherche.compagnie)
        reset_fsm_timeout(callback.message.chat.id, state)
        await callback.answer()
        await callback.message.edit_text("Classes sélectionnées.")
        await callback.message.answer("✈️ Filtrer par **compagnie** (ex: AH). Envoyez 'NON' pour ignorer :")
        return
    else:
        await callback.answer()
        return
    reset_fsm_timeout(callback.message.chat.id, state)
    await callback.answer()
    await show_cabin_selection(callback.message, state)

@dp.message(FormRecherche.compagnie)
async def process_compagnie(message: types.Message, state: FSMContext):
    clear_fsm_timeout(message.chat.id)

    airline = (message.text or "").strip().upper()
    if airline == "NON": airline = ""
    await state.update_data(airline=airline)
    
    data = await state.get_data()
    destinations = [{"origin": data['origin'], "destination": data['destination'], "departure_date": data['dep_date']}]
    if data['trip_type'] == "RT":
        destinations[0]["return_date"] = data['ret_date']

    payload = {
        "trip_type": data['trip_type'], "adults": data['adults'], "children": 0, "held_infants": 0, "seated_infants": 0,
        "max_connections": data['max_conn'], "refundable": 0, "luggage_included": data['luggage'], 
        "cabin_selection": data['cabin_selection'],
        "destinations": destinations, "sort": "price", "desc": False, "itinerary_stops": {}
    }
    if data["trip_type"] == "OW":
        payload["departure_flexibility"] = {"days": data.get("flex_days", 1)}

    if data.get("profile_mode") == "edit":
        # Preserve every saved field the search wizard does not explicitly edit.
        original = copy.deepcopy(data["edit_payload"])
        try:
            old_selection = cabin_search.selection_from_payload(original)
        except cabin_search.SelectionError:
            old_selection = None
        old_trip = original.get("trip_type")
        old_flex = original.get("departure_flexibility")
        for field in ("trip_type", "adults", "max_connections", "luggage_included", "destinations"):
            original[field] = payload[field]
        if old_selection != cabin_search.selection_from_payload(payload):
            original.pop("cabin", None)
            original["cabin_selection"] = payload["cabin_selection"]
        if payload["trip_type"] != "OW":
            original.pop("departure_flexibility", None)
        elif not (old_trip == "OW" and old_flex is None and payload["departure_flexibility"] == {"days": 1}):
            original["departure_flexibility"] = payload["departure_flexibility"]
        try:
            current = await profile_service.get(message.from_user.id, message.from_user.id, data["edit_name"])
            if current["revision"] != data["edit_revision"]:
                raise profile_service.Conflict()
            await profile_service.modify(message.from_user.id, message.from_user.id,
                                         data["edit_name"], data["edit_revision"], original, airline,
                                         require_eligible_original=True)
        except profile_service.Conflict:
            await message.answer("⚠️ Ce profil a changé entre-temps. Rouvrez-le avant de le modifier.")
        except (profile_service.Missing, profile_service.Expired):
            await message.answer("❌ Ce profil est supprimé ou expiré.")
        except profile_service.Unauthorized:
            pass
        except profile_service.Invalid:
            await message.answer("❌ Critères invalides ou non autorisés. Le profil n'a pas été modifié.")
        else:
            await message.answer("✅ Profil modifié. Les surveillances déjà lancées restent inchangées.")
        await state.clear()
        return

    if data.get("profile_mode") == "create":
        wizard_nonce = data.get("profile_wizard_nonce")
        await begin_profile_name(
            message, state, message.from_user.id, payload, airline,
            lambda current, saved: (current == FormRecherche.compagnie.state
                                    and saved.get("profile_mode") == "create"
                                    and saved.get("profile_wizard_nonce") == wizard_nonce))
        return

    await run_immediate_search(message, state, payload, airline)


async def run_immediate_search(message, state, payload, airline, execution=None, user_id=None):
    """Run the existing date/cabin engine for a new search or captured profile."""
    user_id = message.from_user.id if user_id is None else user_id
    operation_nonce = secrets.token_hex(8)
    await state.update_data(final_payload=payload, airline=airline, operation_nonce=operation_nonce)

    async def active_search():
        if not await access.authorized(user_id):
            return False
        return (await state.get_data()).get("operation_nonce") == operation_nonce
    
    progress_message = await message.answer("⏳ Recherche en cours...")
    if not await active_search():
        return
    try:
        if execution is None:
            execution = await date_search.prepare(payload, user_id)
        last_update = 0.0
        async def update_progress(done, total):
            nonlocal last_update
            now = time.monotonic()
            if total <= 1 or (done != total and now - last_update < 2):
                return
            if not await active_search():
                raise cabin_search.AccessRevoked
            if not hasattr(progress_message, "edit_text"):
                return
            last_update = now
            route = payload["destinations"][0]
            text = (f"⏳ RECHERCHE EN COURS\n\nTrajet : {route['origin']} → {route['destination']}\n"
                    f"Période : {dates.french(execution.dates[0])} — {dates.french(execution.dates[-1])}\n"
                    f"Classes : {', '.join(cabin_search.LABELS[c] for c in execution.cabins)}\n\nRecherche : {done}/{total}")
            try:
                await progress_message.edit_text(text, parse_mode=None)
            except Exception:
                logging.getLogger(__name__).warning("Search progress update failed")
        results, outcomes = await date_search.search(
            payload, execution, airline, authorized=active_search,
            progress=update_progress)
        header = date_search.summary(payload, execution, outcomes, results)
    except dates.DateError:
        if not await active_search():
            return
        await message.answer("❌ Dates expirées, invalides ou durée non autorisée. Relancez /recherche avec une période autorisée.")
        await state.clear()
        return
    except cabin_search.SelectionError:
        if not await active_search():
            return
        await message.answer("❌ Une classe sélectionnée n'est plus autorisée. Relancez /recherche et choisissez les classes disponibles.")
        await state.clear()
        return
    except cabin_search.AccessRevoked:
        if (await state.get_data()).get("operation_nonce") == operation_nonce:
            await state.clear()
        return
    
    if not await active_search():
        return
    nonce = secrets.token_hex(6)
    await state.update_data(search_nonce=nonce)
    await state.set_state(FormRecherche.resultats_affiches)
    
    if not results:
        # 🟢 AJOUT DE parse_mode=None ICI
        await message.answer(header, parse_mode=None) 
        
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💾 Sauvegarder (Surveiller l'ouverture)", callback_data=f"save_search_{nonce}")]
        ])
        await message.answer("Voulez-vous sauvegarder ces critères pour une recherche ultérieure ?", reply_markup=kb)
        reset_fsm_timeout(message.chat.id, state)
        return

    await state.update_data(flight_results=results)
    
    # 🟢 AJOUT DE parse_mode=None ICI AUSSI
    await message.answer(header, parse_mode=None) 
    
    await send_flight_page(message, state, 0, user_id)
    reset_fsm_timeout(message.chat.id, state)


# ==========================================
# AFFICHAGE PAR PAGE ET SAUVEGARDE
# ==========================================
async def send_flight_page(message: types.Message, state: FSMContext, page: int, user_id=None):
    data = await state.get_data()
    results = data.get('flight_results', [])
    nonce = data.get("search_nonce")
    if not nonce:
        return
    
    start = page * 5
    end = start + 5
    chunk = results[start:end]
    
    for price, text_msg in chunk:
        if not await access.authorized(user_id if user_id is not None else message.from_user.id):
            return
        await message.answer(text_msg, parse_mode=None)

    buttons = []
    if end < len(results):
        buttons.append([InlineKeyboardButton(text="Afficher la suite ➡️", callback_data=f"next_vols_{page+1}_{nonce}")])
        text_prompt = "👇 Voulez-vous voir la suite ou sauvegarder cette recherche ?"
    else:
        text_prompt = "🏁 Fin des résultats.\nVoulez-vous créer un profil pour relancer cette recherche facilement ?"

    buttons.append([InlineKeyboardButton(text="💾 Sauvegarder cette recherche", callback_data=f"save_search_{nonce}")])
    kb = InlineKeyboardMarkup(inline_keyboard=buttons)
    if await access.authorized(user_id if user_id is not None else message.from_user.id):
        await message.answer(text_prompt, reply_markup=kb)

@dp.callback_query(F.data.startswith("next_vols_"), FormRecherche.resultats_affiches)
async def paginate_flights(callback: CallbackQuery, state: FSMContext):
    parts = callback.data.split("_")
    data = await state.get_data()
    if len(parts) != 4 or parts[3] != data.get("search_nonce") or not parts[2].isdigit():
        await callback.answer()
        return
    reset_fsm_timeout(callback.message.chat.id, state)
    page = int(parts[2])
    await callback.message.edit_reply_markup(reply_markup=None)
    await send_flight_page(callback.message, state, page, callback.from_user.id)
    await callback.answer()

@dp.callback_query(F.data.startswith("save_search_"), FormRecherche.resultats_affiches)
async def ask_profile_name(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if callback.data[len("save_search_"):] != data.get("search_nonce"):
        await callback.answer()
        return
    await callback.message.edit_reply_markup(reply_markup=None)
    await begin_profile_name(
        callback.message, state, callback.from_user.id, data.get("final_payload"), data.get("airline", ""),
        lambda current, saved: (current == FormRecherche.resultats_affiches.state
                                and saved.get("search_nonce") == data.get("search_nonce")))
    await callback.answer()


async def begin_profile_name(message, state, user_id, payload, airline, guard):
    async def notify(chat_id, text):
        await bot.send_message(chat_id, text, parse_mode=None)
    return await profile_sessions.begin(message, state, user_id, payload, airline,
                                        FormRecherche.nom_profil.state, guard, notify, clear_fsm_timeout)


@dp.message(FormRecherche.nom_profil)
async def save_profile_final(message: types.Message, state: FSMContext):
    outcome, nom_profil = await profile_sessions.submit(message, state)
    if outcome == "duplicate":
        await message.answer("❌ Ce nom existe déjà. Répondez au message initial avec un autre nom, ou /annuler.")
    elif outcome == "invalid":
        await message.answer("❌ Nom ou critères invalides, ou limites non autorisées. Répondez au message initial ou /annuler.")
    elif outcome == "reply":
        await message.answer("↩️ Répondez au message qui demande le nom du profil, ou /annuler.")
    elif outcome == "dates_expired":
        await message.answer("❌ Les dates de cette recherche sont expirées.")
    elif outcome == "saved" and await access.authorized(message.from_user.id):
        await message.answer(f"✅ Profil `{nom_profil}` sauvegardé !\n\nPour le surveiller en tâche de fond, tapez :\n`{nom_profil}-25(60)-89000-[08:00-20:00]`")


# ==========================================
# GESTION DES COMMANDES GLOBALES
# ==========================================

@dp.message(Command("profils"), StateFilter('*'))
async def cmd_profils(message: types.Message, state: FSMContext):
    await open_profile_list(message, state, message.from_user.id)

@dp.message(F.text.regexp(MONITORING_REGEX), StateFilter('*'))
async def handle_monitoring(message: types.Message, state: FSMContext):
    clear_fsm_timeout(message.chat.id)
    await profile_sessions.replace(state)
    
    match = MONITORING_REGEX.match(message.text.strip())
    profile_code = match.group(1)
    max_tries = match.group(2)
    delay = int(match.group(3))
    max_price = float(match.group(4))
    
    start_time = match.group(6)
    end_time = match.group(7)
    time_range = (start_time, end_time)
    await launch_profile_monitor(message, profile_code, max_tries, delay, max_price, time_range)


async def prepare_profile(user_id, name, revision=None):
    if revision is not None:
        current = await profile_service.get(user_id, user_id, name)
        if current["revision"] != revision:
            raise profile_service.Conflict()
    snapshot = await profile_service.prepare(user_id, user_id, name)
    if revision is not None:
        current = await profile_service.get(user_id, user_id, name)
        if current["revision"] != revision:
            raise profile_service.Conflict()
    return snapshot


async def launch_profile_monitor(message, profile_code, max_tries, delay, max_price, time_range, revision=None):
    try:
        duration_seconds = task_service.parse_duration(str(max_tries), delay)
    except task_service.Invalid:
        await message.answer("❌ Durée ou intervalle de surveillance invalide.", parse_mode=None)
        return
    try:
        snapshot = await prepare_profile(message.from_user.id, profile_code, revision)
    except profile_service.Missing:
        await message.answer(f"❌ Le profil {str(profile_code)[:100]} n'existe pas.", parse_mode=None)
        return
    except profile_service.Conflict:
        await message.answer("⚠️ Ce profil a changé entre-temps. Rouvrez-le.")
        return
    except profile_service.Expired:
        await message.answer("❌ Ce profil est expiré.")
        return
    except profile_service.Invalid:
        await message.answer("❌ Les dates ou les classes de ce profil ne sont plus autorisées ou sont invalides. Relancez /recherche.")
        return
    except (profile_service.Unauthorized, dates.DateError):
        return
    if not await access.authorized(message.from_user.id):
        return
    if monitor_executor is None or monitor_executor.closed:
        await message.answer("❌ Le service de surveillance est indisponible.", parse_mode=None)
        return
    message_id = getattr(message, "message_id", None)
    request_key = (f"telegram:{message_id}" if isinstance(message_id, int) and not isinstance(message_id, bool)
                   else f"local:{secrets.token_hex(16)}")
    try:
        task_id = await task_service.create_from_profile(
            message.from_user.id, message.from_user.id, profile_code, request_key=request_key,
            duration_seconds=duration_seconds, interval_seconds=delay, max_price=max_price,
            time_range=time_range, expected_profile_revision=revision, _launch=True)
    except task_service.Duplicate:
        previous = await task_service.by_request(message.from_user.id, message.from_user.id, request_key)
        if previous["status"] == "RUNNING":
            monitor_executor.spawn(previous["task_id"], message.from_user.id)
        await message.answer("ℹ️ Cette demande de surveillance a déjà été enregistrée.", parse_mode=None)
        return
    except task_service.Conflict:
        await message.answer("⚠️ Ce profil a changé entre-temps. Rouvrez-le.", parse_mode=None)
        return
    except task_service.Missing:
        await message.answer(f"❌ Le profil {str(profile_code)[:100]} n'existe pas.", parse_mode=None)
        return
    except task_service.Invalid:
        await message.answer("❌ Paramètres de surveillance invalides ou non autorisés.", parse_mode=None)
        return
    except task_service.Unauthorized:
        return
    monitor_executor.spawn(task_id, message.from_user.id)
    await message.answer(f"⏳ Lancement du monitoring pour {str(profile_code)[:100]}.\n"
                         f"Durée : {duration_seconds}s (vérification toutes les {delay}s)\n"
                         f"Plafond : {max_price} DZD\n"
                         f"🕒 Horaires : de {time_range[0]} à {time_range[1]}\n\n"
                         f"Le nombre théorique sert à convertir la durée, pas à limiter les cycles réels.\n"
                         f"Je vous préviens si je trouve quelque chose !", parse_mode=None)
def profile_summary(profile):
    """Render saved values without interpreting them as Telegram markup."""
    name = str(profile.get("name", profile.get("code", "")))[:100]
    payload = profile.get("payload")
    if not isinstance(payload, dict):
        return f"📂 PROFIL : {name}\n⚠️ Profil invalide ou illisible."
    try:
        route = payload["destinations"][0]
        planned = dates.plan(payload, 7)
        remaining = dates.eligible(planned)
        lines = [f"📂 PROFIL : {name}",
                 f"✈️ Trajet : {route['origin']} ➔ {route['destination']}",
                 f"🔄 Type : {'Aller-retour' if payload['trip_type'] == 'RT' else 'Aller simple'}"]
        if payload["trip_type"] == "RT":
            lines.extend([f"📅 Aller : {dates.french(planned[0])}",
                          f"📅 Retour : {dates.french(dates.parse_iso(route['return_date']))}"])
        elif len(planned) == 1:
            lines.append(f"📅 Départ : {dates.french(planned[0])}")
        else:
            lines.extend([f"📅 Période enregistrée : {dates.french(planned[0])} au {dates.french(planned[-1])}",
                          f"🔎 Flexibilité : {len(planned)} jours"])
        if not remaining:
            lines.append("⚠️ Toutes les dates sont expirées.")
        elif len(remaining) < len(planned):
            lines.append(f"📅 Dates encore éligibles : {dates.french(remaining[0])} au {dates.french(remaining[-1])}")
    except (dates.DateError, KeyError, TypeError, IndexError):
        lines = [f"📂 PROFIL : {name}", "⚠️ Trajet ou dates invalides."]
    try:
        selection = cabin_search.selection_from_payload(payload)
        if selection["mode"] == "ALL":
            lines.append("💺 Classes : Toutes les classes autorisées")
        else:
            names = ", ".join(cabin_search.LABELS[c] for c in selection["classes"])
            lines.append(f"💺 {'Classe' if len(selection['classes']) == 1 else 'Classes'} : {names}")
    except cabin_search.SelectionError:
        lines.append("⚠️ Classes invalides.")
    lines.append("👥 Passagers : " + ", ".join(
        f"{label} {payload.get(key, 0)}" for key, label in
        (("adults", "adultes"), ("children", "enfants"),
         ("held_infants", "bébés sur genoux"), ("seated_infants", "bébés avec siège"))))
    lines.append(f"🧳 Bagage inclus : {payload.get('luggage_included', 'non précisé')}")
    lines.append(f"🔀 Escales maximales : {payload.get('max_connections', 'non précisé')}")
    lines.append(f"↩️ Remboursable : {payload.get('refundable', 'non précisé')}")
    lines.append(f"✈️ Compagnie : {str(profile.get('airline') or 'Toutes')[:100]}")
    for key, label in (("sort", "Tri"), ("desc", "Ordre décroissant"),
                       ("itinerary_stops", "Escales par itinéraire"), ("page", "Page")):
        if key in payload:
            lines.append(f"{label} : {str(payload[key])[:200]}")
    return "\n".join(lines)[:3800]


async def open_profile_list(message, state, user_id, *, edit=False):
    clear_fsm_timeout(message.chat.id)
    load_nonce = secrets.token_hex(6)
    await profile_sessions.replace(state, data={"profile_load_nonce": load_nonce})
    try:
        entries = await profile_service.list_active(user_id, user_id)
    except (profile_service.Unauthorized, dates.DateError):
        return
    if (await state.get_data()).get("profile_load_nonce") != load_nonce:
        return
    await state.update_data(profile_owner=user_id, profile_refs=[
        {"name": p["name"], "revision": p["revision"], "invalid": p["invalid"]} for p in entries],
        profile_page=0)
    await show_profile_list(message, state, edit=edit)


async def show_profile_list(message, state, *, edit=True):
    data = await state.get_data()
    entries = data.get("profile_refs", [])
    page = data.get("profile_page", 0)
    start = page * 5
    nonce = secrets.token_hex(6)
    await state.update_data(profile_nonce=nonce)
    await state.set_state(FormProfil.liste)
    reset_fsm_timeout(message.chat.id, state)
    visible = entries[start:start + 5]
    text = "📂 MES PROFILS\n\n" + (
        "\n".join(f"• {str(item['name'])[:100]}{' ⚠️' if item['invalid'] else ''}" for item in visible)
        if visible else "Vous n'avez aucun profil sauvegardé.")
    rows = [[InlineKeyboardButton(text=f"📄 Consulter : {str(item['name'])[:40]}",
                                  callback_data=f"pf:{nonce}:o{start + index}")]
            for index, item in enumerate(visible)]
    nav = []
    if page:
        nav.append(InlineKeyboardButton(text="⬅️ Préc.", callback_data=f"pf:{nonce}:prev"))
    if start + 5 < len(entries):
        nav.append(InlineKeyboardButton(text="Suiv. ➡️", callback_data=f"pf:{nonce}:next"))
    if nav:
        rows.append(nav)
    rows.extend([[InlineKeyboardButton(text="➕ Créer un profil", callback_data=f"pf:{nonce}:new")],
                 [InlineKeyboardButton(text="⬅️ Retour", callback_data=f"pf:{nonce}:home"),
                  InlineKeyboardButton(text="❌ Annuler", callback_data=f"pf:{nonce}:cancel")]])
    markup = InlineKeyboardMarkup(inline_keyboard=rows)
    if edit:
        await message.edit_text(text, reply_markup=markup, parse_mode=None)
    else:
        await message.answer(text, reply_markup=markup, parse_mode=None)


async def show_profile_details(message, state, user_id, ref, expected_nonce):
    try:
        profile = await profile_service.get(user_id, user_id, ref["name"])
        if profile["revision"] != ref["revision"]:
            raise profile_service.Conflict()
        invalid = False
    except profile_service.Invalid:
        # A corrupt saved row remains deletable; its revision came from the
        # owner-scoped list and is checked atomically by the service.
        profile = {"name": ref["name"], "payload": None}
        invalid = True
    except (profile_service.Missing, profile_service.Expired, profile_service.Conflict):
        if (await state.get_data()).get("profile_nonce") == expected_nonce:
            await message.edit_text("⚠️ Profil modifié, supprimé ou expiré. Rouvrez /profils.", parse_mode=None)
            await state.clear()
        return
    except (profile_service.Unauthorized, dates.DateError):
        if (await state.get_data()).get("profile_nonce") == expected_nonce:
            await state.clear()
        return
    summary = profile_summary(profile)
    if not invalid:
        try:
            await cabin_search.resolve(profile["payload"])
        except cabin_search.SelectionError:
            summary += "\n⚠️ Sélection de classes indisponible."
    if (await state.get_data()).get("profile_nonce") != expected_nonce:
        return
    nonce = secrets.token_hex(6)
    await state.update_data(profile_nonce=nonce, profile_selected=ref)
    await state.set_state(FormProfil.details)
    reset_fsm_timeout(message.chat.id, state)
    rows = []
    if not invalid:
        rows.extend([
            [InlineKeyboardButton(text="🔍 Rechercher", callback_data=f"pf:{nonce}:search"),
             InlineKeyboardButton(text="🔔 Lancer une surveillance", callback_data=f"pf:{nonce}:monitor")],
            [InlineKeyboardButton(text="✏️ Modifier", callback_data=f"pf:{nonce}:edit")]])
    rows.extend([[InlineKeyboardButton(text="🗑 Supprimer", callback_data=f"pf:{nonce}:delete")],
                 [InlineKeyboardButton(text="⬅️ Retour", callback_data=f"pf:{nonce}:back"),
                  InlineKeyboardButton(text="❌ Annuler", callback_data=f"pf:{nonce}:cancel")]])
    await message.edit_text(summary[:4000], reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                            parse_mode=None)


async def begin_profile_wizard(message, state, mode, profile=None):
    clear_fsm_timeout(message.chat.id)
    values = {"profile_mode": mode, "profile_wizard_nonce": secrets.token_hex(12)}
    if profile is not None:
        values.update(edit_name=profile["name"], edit_revision=profile["revision"],
                      edit_payload=copy.deepcopy(profile["payload"]))
        try:
            selection = cabin_search.selection_from_payload(profile["payload"])
            values["cabin_mode"] = selection["mode"]
            values["cabin_selected"] = selection.get("classes", [])
        except cabin_search.SelectionError:
            pass
    await profile_sessions.replace(state, new_state=FormRecherche.origine, data=values)
    reset_fsm_timeout(message.chat.id, state)
    await message.answer("✈️ Quel est l'aéroport de départ (Code IATA, ex: ALG) ?\n/annuler pour abandonner.",
                         parse_mode=None)


@dp.callback_query(F.data.startswith("pf:"))
async def profile_callback(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    current = await state.get_state()
    match = re.fullmatch(r"pf:([0-9a-f]{12}):([a-z0-9]{1,12})", callback.data or "")
    if (not match or match.group(1) != data.get("profile_nonce")
            or data.get("profile_owner") != callback.from_user.id):
        await callback.answer("Bouton expiré.")
        return
    action = match.group(2)
    async def still_current():
        latest = await state.get_data()
        return (await state.get_state() == current and latest.get("profile_nonce") == match.group(1)
                and latest.get("profile_owner") == callback.from_user.id)

    await callback.answer()
    if not await still_current():
        return
    if action == "cancel":
        clear_fsm_timeout(callback.message.chat.id)
        await state.clear()
        await callback.message.edit_text("❌ Opération annulée.", parse_mode=None)
        return
    if current == FormProfil.liste.state:
        if action == "new":
            await begin_profile_wizard(callback.message, state, "create")
            return
        if action == "home":
            clear_fsm_timeout(callback.message.chat.id)
            await state.clear()
            markup = task_management.main_menu()
            await callback.message.edit_text("✈️ VOLZ BOT\n\nChoisissez une action :", reply_markup=markup,
                                             parse_mode=None)
            return
        if action in ("prev", "next"):
            page = data.get("profile_page", 0) + (1 if action == "next" else -1)
            if 0 <= page and page * 5 < len(data.get("profile_refs", [])):
                await state.update_data(profile_page=page)
                await show_profile_list(callback.message, state)
            return
        if action.startswith("o") and action[1:].isdigit():
            index = int(action[1:])
            refs = data.get("profile_refs", [])
            page = data.get("profile_page", 0)
            if page * 5 <= index < min(page * 5 + 5, len(refs)):
                await show_profile_details(callback.message, state, callback.from_user.id, refs[index], match.group(1))
            return
    ref = data.get("profile_selected")
    if current in (FormProfil.details.state, FormProfil.suppression.state) and isinstance(ref, dict):
        if action == "back" or (action == "no" and current == FormProfil.suppression.state):
            await open_profile_list(callback.message, state, callback.from_user.id, edit=True)
            return
        if action == "delete" and current == FormProfil.details.state:
            nonce = secrets.token_hex(6)
            await state.update_data(profile_nonce=nonce)
            await state.set_state(FormProfil.suppression)
            markup = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✅ Confirmer la suppression", callback_data=f"pf:{nonce}:yes")],
                [InlineKeyboardButton(text="⬅️ Retour", callback_data=f"pf:{nonce}:no"),
                 InlineKeyboardButton(text="❌ Annuler", callback_data=f"pf:{nonce}:cancel")]])
            await callback.message.edit_text(f"🗑 Supprimer le profil {str(ref['name'])[:100]} ?",
                                             reply_markup=markup, parse_mode=None)
            return
        if action == "yes" and current == FormProfil.suppression.state:
            try:
                try:
                    selected = await profile_service.get(callback.from_user.id, callback.from_user.id, ref["name"])
                except profile_service.Invalid:
                    selected = None  # Corrupt records remain removable by revision.
                if selected is not None and selected["revision"] != ref["revision"]:
                    raise profile_service.Conflict()
                if not await still_current():
                    return
                await profile_service.delete(callback.from_user.id, callback.from_user.id,
                                             ref["name"], ref["revision"])
            except profile_service.Conflict:
                text = "⚠️ Ce profil a changé. Rouvrez /profils avant de le supprimer."
            except (profile_service.Missing, profile_service.Expired):
                text = "❌ Ce profil est supprimé ou expiré."
            except (profile_service.Unauthorized, dates.DateError):
                if await still_current():
                    await state.clear()
                return
            else:
                text = "🗑 Profil supprimé. Son historique est conservé."
            if not await still_current():
                return
            await state.clear()
            clear_fsm_timeout(callback.message.chat.id)
            await callback.message.edit_text(text, parse_mode=None)
            return
        if current == FormProfil.details.state and action in ("edit", "search", "monitor"):
            try:
                if action == "edit":
                    profile = await profile_service.get(callback.from_user.id, callback.from_user.id, ref["name"])
                    if profile["revision"] != ref["revision"]:
                        raise profile_service.Conflict()
                else:
                    snapshot = await prepare_profile(callback.from_user.id, ref["name"], ref["revision"])
            except profile_service.Conflict:
                if await still_current():
                    await callback.message.edit_text("⚠️ Ce profil a changé. Rouvrez /profils.", parse_mode=None)
                    await state.clear()
                return
            except (profile_service.Missing, profile_service.Expired):
                if await still_current():
                    await callback.message.edit_text("❌ Ce profil est supprimé ou expiré.", parse_mode=None)
                    await state.clear()
                return
            except profile_service.Invalid:
                if await still_current():
                    await callback.message.edit_text("❌ Profil invalide ou critères non autorisés.", parse_mode=None)
                    await state.clear()
                return
            except (profile_service.Unauthorized, dates.DateError):
                if await still_current():
                    await state.clear()
                return
            if not await still_current() or not await access.authorized(callback.from_user.id):
                return
            if action == "edit":
                await callback.message.edit_text(profile_summary(profile) +
                    "\n\n✏️ Reprenez les critères ci-dessus. Les autres paramètres enregistrés seront conservés.",
                    parse_mode=None)
                latest = await state.get_data()
                if latest.get("profile_nonce") != match.group(1):
                    return
                await begin_profile_wizard(callback.message, state, "edit", profile)
            elif action == "search":
                await callback.message.edit_text("🔍 Recherche du profil en cours.", parse_mode=None)
                latest = await state.get_data()
                if latest.get("profile_nonce") != match.group(1):
                    return
                await state.update_data(profile_nonce=None)
                await run_immediate_search(callback.message, state, snapshot.payload, snapshot.airline,
                                           snapshot.execution, callback.from_user.id)
            else:
                await state.set_state(FormProfil.surveillance)
                await state.update_data(profile_nonce=None)
                reset_fsm_timeout(callback.message.chat.id, state)
                await callback.message.edit_text(
                    "🔔 Envoyez les paramètres : durée(intervalle)-prix-[début-fin]\n"
                    "Exemples : 25(60)-90000-[08:00-20:00] ou 02:00:00:00(60)-90000-[08:00-20:00]\n\n"
                    "2880(60) et 02:00:00:00(60) représentent 48 heures ; le nombre théorique "
                    "ne limite pas les cycles réellement effectués.\n\n"
                    "/annuler pour abandonner.", parse_mode=None)


@dp.message(FormProfil.surveillance)
async def profile_monitor_parameters(message: types.Message, state: FSMContext):
    data = await state.get_data()
    ref = data.get("profile_selected")
    if data.get("profile_owner") != message.from_user.id or not isinstance(ref, dict):
        await state.clear()
        return
    match = MONITORING_PARAMS_REGEX.fullmatch((message.text or "").strip())
    if not match:
        await message.answer("❌ Format invalide. Exemple : 25(60)-90000-[08:00-20:00]")
        return
    clear_fsm_timeout(message.chat.id)
    await state.clear()
    await launch_profile_monitor(message, ref["name"], match[1], int(match[2]),
                                 float(match[3]), (match[4], match[5]), ref["revision"])

async def send_profile_page(chat_id, profiles, index, message_id=None):
    prof = profiles[index]
    text = profile_summary(prof)
    try:
        await cabin_search.resolve(prof["payload"])
    except cabin_search.SelectionError:
        text += "\n⚠️ Sélection indisponible : relancez /recherche pour choisir des classes autorisées."
    # Compatibility display helper; all management actions require a
    # session-bound token from the current profile menu.
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📂 Mes profils", callback_data="menu_profiles")]])

    if message_id:
        await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, reply_markup=kb, parse_mode=None)
    else:
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=kb, parse_mode=None)

@dp.callback_query(F.data.startswith("page_"))
async def paginate_profiles(callback: CallbackQuery):
    await callback.answer("Bouton expiré. Rouvrez /profils.")

@dp.callback_query(F.data.startswith("del_"))
async def delete_profil(callback: CallbackQuery):
    await callback.answer("Bouton expiré. Rouvrez /profils.")

dp.include_router(task_management.router)

async def main():
    global bot, monitor_executor
    bot = Bot(token=user_token(), default=DefaultBotProperties(parse_mode=ParseMode.MARKDOWN))
    try:
        await db_manager.init_db()
        async def send(owner, text):
            await bot.send_message(owner, text, parse_mode=None)
        monitor_executor = task_executor.TaskExecutor(send, track=access.track)
        await monitor_executor.start()
        logging.getLogger(__name__).info("User bot starting")
        await dp.start_polling(bot)
    finally:
        if monitor_executor:
            await monitor_executor.shutdown()
            monitor_executor = None
        await profile_sessions.shutdown()
        timeout_tasks = tuple(fsm_timeouts.values())
        for task in timeout_tasks:
            task.cancel()
        fsm_timeouts.clear()
        if timeout_tasks:
            await asyncio.gather(*timeout_tasks, return_exceptions=True)
        for user_id in tuple(access.active):
            await access.revoke(user_id)
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
