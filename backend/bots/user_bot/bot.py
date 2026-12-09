import asyncio
import re
import json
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
from backend.services import volz_api, airports, cabins, cabin_search, dates, date_search
from backend.config import user_token, session_timeout
from backend.bots.user_bot import access
import logging

bot = None
dp = Dispatcher()
dp.message.outer_middleware(access.UserAccessMiddleware())
dp.callback_query.outer_middleware(access.UserAccessMiddleware())

MONITORING_REGEX = re.compile(r"^([A-Z0-9_]+)-(\d+)\((\d+)\)-(\d+(\.\d+)?)-\[([0-9]{2}:[0-9]{2})-([0-9]{2}:[0-9]{2})\]$")

# ==========================================
# ⏱️ GESTION DU TIMEOUT (3 MINUTES)
# ==========================================
fsm_timeouts = {}

async def fsm_timeout_task(chat_id: int, state: FSMContext):
    try:
        await asyncio.sleep(session_timeout())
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


@dp.message(Command("start"), StateFilter("*"))
async def welcome(message: types.Message, state: FSMContext):
    clear_fsm_timeout(message.chat.id)
    await state.clear()
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔍 Rechercher un vol", callback_data="menu_search")],
        [InlineKeyboardButton(text="📂 Mes profils", callback_data="menu_profiles")],
    ])
    await message.answer("✈️ VOLZ BOT\n\nBienvenue !\n\nChoisissez une action :", reply_markup=keyboard)


@dp.callback_query(F.data == "menu_search")
async def menu_search(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await start_recherche(callback.message, state)


@dp.callback_query(F.data == "menu_profiles")
async def menu_profiles(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    clear_fsm_timeout(callback.message.chat.id)
    profiles = await db_manager.get_user_profiles(callback.from_user.id)
    if not await access.authorized(callback.from_user.id):
        return
    if profiles:
        await send_profile_page(callback.message.chat.id, profiles, 0)
    else:
        await callback.message.answer("📂 Vous n'avez aucun profil sauvegardé. Utilisez `/recherche` pour en créer un.")
    await callback.answer()

@dp.message(Command("recherche"), StateFilter('*'))
async def start_recherche(message: types.Message, state: FSMContext):
    await state.clear()
    reset_fsm_timeout(message.chat.id, state)
    await message.answer("✈️ Quel est l'aéroport de **départ** (Code IATA, ex: ALG) ?")
    await state.set_state(FormRecherche.origine)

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
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Aller simple", callback_data="type_OW")],
        [InlineKeyboardButton(text="Aller-Retour", callback_data="type_RT")]
    ])
    await message.answer("🔄 Type de voyage :", reply_markup=kb)
    await state.set_state(FormRecherche.type_voyage)

@dp.callback_query(FormRecherche.type_voyage, F.data.in_({"type_OW", "type_RT"}))
async def process_type_voyage(callback: CallbackQuery, state: FSMContext):
    reset_fsm_timeout(callback.message.chat.id, state)
    trip_type = callback.data.split("_")[1]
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
    await state.update_data(adults=int(message.text.strip()))
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Sans bagage exigé", callback_data="bag_0")],
        [InlineKeyboardButton(text="Bagage en soute inclus", callback_data="bag_1")]
    ])
    await message.answer("🧳 Option de bagages :", reply_markup=kb)
    await state.set_state(FormRecherche.bagages)

@dp.callback_query(FormRecherche.bagages, F.data.in_({"bag_0", "bag_1"}))
async def process_bagages(callback: CallbackQuery, state: FSMContext):
    reset_fsm_timeout(callback.message.chat.id, state)
    bag = int(callback.data.split("_")[1])
    await state.update_data(luggage=bag)
    await callback.message.edit_text("Bagage sélectionné.")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Vol Direct uniquement", callback_data="esc_0")],
        [InlineKeyboardButton(text="Jusqu'à 1 escale", callback_data="esc_1")]
    ])
    await callback.message.answer("🔄 Escales :", reply_markup=kb)
    await state.set_state(FormRecherche.escales)

@dp.callback_query(FormRecherche.escales, F.data.in_({"esc_0", "esc_1"}))
async def process_escales(callback: CallbackQuery, state: FSMContext):
    reset_fsm_timeout(callback.message.chat.id, state)
    esc = int(callback.data.split("_")[1])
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
    await show_cabin_selection(callback.message, state, edit=False)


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
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Vol Direct uniquement", callback_data="esc_0")],
            [InlineKeyboardButton(text="Jusqu'à 1 escale", callback_data="esc_1")]])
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
    
    airline = message.text.strip().upper()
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
    
    operation_nonce = secrets.token_hex(8)
    await state.update_data(final_payload=payload, operation_nonce=operation_nonce)

    async def active_search():
        if not await access.authorized(message.from_user.id):
            return False
        return (await state.get_data()).get("operation_nonce") == operation_nonce
    
    progress_message = await message.answer("⏳ Recherche en cours...")
    if not await active_search():
        return
    try:
        execution = await date_search.prepare(payload, message.from_user.id)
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
            text = (f"⏳ RECHERCHE EN COURS\n\nTrajet : {data['origin']} → {data['destination']}\n"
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
    
    await send_flight_page(message, state, 0, message.from_user.id)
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
    reset_fsm_timeout(callback.message.chat.id, state)
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer("📝 Super ! Quel **nom court** voulez-vous donner à ce profil ? (ex: ETE26)")
    await state.set_state(FormRecherche.nom_profil)
    await callback.answer()

@dp.message(FormRecherche.nom_profil)
async def save_profile_final(message: types.Message, state: FSMContext):
    clear_fsm_timeout(message.chat.id)
    nom_profil = message.text.strip().upper().replace(" ", "_")
    data = await state.get_data()
    if not await access.authorized(message.from_user.id):
        await state.clear()
        return
    try:
        limit = await date_search.permission(message.from_user.id)
        plan = dates.plan(data["final_payload"], limit)
    except (dates.DateError, KeyError):
        await state.clear()
        if await access.authorized(message.from_user.id):
            await message.answer("❌ Période invalide ou supérieure à votre limite. Relancez /recherche.")
        return
    saved = await db_manager.save_profile_if_authorized(nom_profil, message.from_user.id, data['final_payload'], data['airline'], len(plan))
    if not saved or not await access.authorized(message.from_user.id):
        await state.clear()
        if await access.authorized(message.from_user.id):
            await message.answer("❌ Votre limite a changé. Relancez /recherche.")
        return
    await message.answer(f"✅ Profil `{nom_profil}` sauvegardé !\n\nPour le surveiller en tâche de fond, tapez :\n`{nom_profil}-25(60)-89000-[08:00-20:00]`")
    await state.clear()


# ==========================================
# GESTION DES COMMANDES GLOBALES
# ==========================================

@dp.message(Command("profils"), StateFilter('*'))
async def cmd_profils(message: types.Message, state: FSMContext):
    await state.clear()
    clear_fsm_timeout(message.chat.id)
    
    profiles = await db_manager.get_user_profiles(message.from_user.id)
    if not await access.authorized(message.from_user.id):
        return
    if not profiles:
        await message.answer("📂 Vous n'avez aucun profil sauvegardé. Utilisez `/recherche` pour en créer un.")
        return
    await send_profile_page(message.chat.id, profiles, 0)

@dp.message(F.text.regexp(MONITORING_REGEX), StateFilter('*'))
async def handle_monitoring(message: types.Message, state: FSMContext):
    await state.clear() 
    clear_fsm_timeout(message.chat.id)
    
    match = MONITORING_REGEX.match(message.text.strip())
    profile_code = match.group(1)
    max_tries = int(match.group(2))
    delay = int(match.group(3))
    max_price = float(match.group(4))
    
    start_time = match.group(6)
    end_time = match.group(7)
    time_range = (start_time, end_time)

    payload, airline = await db_manager.get_profile(profile_code, message.from_user.id)
    if not await access.authorized(message.from_user.id):
        return
    if not payload:
        await message.answer(f"❌ Le profil `{profile_code}` n'existe pas.")
        return
    try:
        execution = await date_search.prepare(payload, message.from_user.id, allow_elapsed=True)
    except dates.DateError:
        await message.answer("❌ Les dates de ce profil sont expirées, invalides ou dépassent votre limite. Relancez /recherche.")
        return
    except cabin_search.SelectionError:
        await message.answer("❌ Les classes de ce profil ne sont plus autorisées ou sont invalides. Relancez /recherche et sauvegardez le profil avec des classes disponibles.")
        return
    if not await access.authorized(message.from_user.id):
        return

    await message.answer(f"⏳ Lancement du monitoring pour `{profile_code}`.\n"
                         f"Tentatives : {max_tries} (toutes les {delay}s)\n"
                         f"Plafond : {max_price} DZD\n"
                         f"🕒 Horaires : de {start_time} à {end_time}\n\n"
                         f"_Je vous préviens si je trouve quelque chose !_")

    task = asyncio.create_task(monitor_task(message.chat.id, profile_code, payload, airline, max_tries, delay, max_price, time_range, message.from_user.id, execution.cabins, execution))
    access.track(message.from_user.id, task)

async def monitor_task(chat_id, profile_code, payload, airline, max_tries, delay, max_price, time_range, user_id=None, resolved=None, execution=None):
    user_id = chat_id if user_id is None else user_id
    if execution is None:
        try:
            execution = await date_search.prepare(payload, user_id, allow_elapsed=True)
        except (cabin_search.SelectionError, dates.DateError):
            return
    incomplete = False
    for attempt in range(1, max_tries + 1):
        if not await access.authorized(user_id):
            return
        try:
            has_eligible = bool(dates.eligible(execution.dates))
        except dates.DateError:
            await bot.send_message(chat_id, "❌ Suivi interrompu : fuseau horaire indisponible.", parse_mode=None)
            return
        if not has_eligible:
            await bot.send_message(chat_id, "⏳ Fin du suivi : toutes les dates de départ sont expirées.", parse_mode=None)
            return
        try:
            results, outcomes = await date_search.search(
                payload, execution, airline, time_range,
                authorized=lambda: access.authorized(user_id), stop_at_price=max_price)
        except cabin_search.AccessRevoked:
            return
        except dates.DateError:
            if await access.authorized(user_id):
                await bot.send_message(chat_id, "❌ Suivi interrompu : dates ou fuseau horaire indisponibles.", parse_mode=None)
            return
        incomplete = incomplete or any(status != "SUCCESS" for _, _, status, _ in outcomes)
        if not await access.authorized(user_id):
            return
        if not results:
            try:
                has_eligible = bool(dates.eligible(execution.dates))
            except dates.DateError:
                await bot.send_message(chat_id, "❌ Suivi interrompu : fuseau horaire indisponible.", parse_mode=None)
                return
            if not has_eligible:
                await bot.send_message(chat_id, "⏳ Fin du suivi : toutes les dates de départ sont expirées.", parse_mode=None)
                return
        if results:
            comparable = [(price, msg) for price, msg in results if cabin_search.valid_dzd(price)]
            if comparable and comparable[0][0] <= max_price:
                best_price, best_msg = comparable[0]
                alert_msg = f"🚨 ALERTE PRIX ({profile_code}) 🚨\nUn vol trouvé sous {max_price} DZD dans vos horaires !\n\n{best_msg}"
                await bot.send_message(chat_id, alert_msg, parse_mode=None)
                
                for i in range(5):
                    if not await access.authorized(user_id):
                        return
                    await bot.send_message(chat_id, "🔔 Billet dispo, consulte vite le vol ci-dessus !!! 🔔")
                    await asyncio.sleep(2)
                return 
                
        if attempt == max_tries:
            if incomplete:
                await bot.send_message(chat_id, f"⚠️ Fin du suivi pour `{profile_code}`. Des erreurs ont rendu la surveillance incomplète ; la disponibilité n'a pas pu être entièrement vérifiée.")
            else:
                await bot.send_message(chat_id, f"🏁 Fin du suivi pour `{profile_code}`. Aucun vol trouvé sous {max_price} DZD dans cette tranche horaire.")
            break
        await asyncio.sleep(delay)

async def send_profile_page(chat_id, profiles, index, message_id=None):
    prof = profiles[index]
    code = prof['code']
    p_load = prof['payload']
    origine = p_load['destinations'][0]['origin']
    dest = p_load['destinations'][0]['destination']
    try:
        saved_dates = dates.plan(p_load, 7)
        current_dates = dates.eligible(saved_dates)
        if p_load["trip_type"] == "RT":
            date_text = (f"📅 Aller : {dates.french(saved_dates[0])}\n"
                         f"📅 Retour : {dates.french(dates.parse_iso(p_load['destinations'][0]['return_date']))}")
        elif len(saved_dates) == 1:
            date_text = f"📅 Départ : {dates.french(saved_dates[0])}"
        else:
            date_text = (f"📅 Période enregistrée : {dates.french(saved_dates[0])} au {dates.french(saved_dates[-1])}\n"
                         f"🔎 Flexibilité : {len(saved_dates)} jours")
        if not current_dates:
            date_text += "\n⚠️ Toutes les dates sont expirées."
        elif len(current_dates) < len(saved_dates):
            date_text += f"\n📅 Dates encore éligibles : {dates.french(current_dates[0])} au {dates.french(current_dates[-1])}"
    except (dates.DateError, KeyError, TypeError):
        date_text = "⚠️ Dates invalides : relancez /recherche."
    try:
        selection = cabin_search.selection_from_payload(p_load)
        if selection["mode"] == "ALL":
            class_text = "💺 Classes : Toutes les classes autorisées"
        else:
            names = ", ".join(cabin_search.LABELS[c] for c in selection["classes"])
            class_text = f"💺 {'Classe' if len(selection['classes']) == 1 else 'Classes'} : {names}"
        try:
            await cabin_search.resolve(p_load)
        except cabin_search.SelectionError:
            class_text += "\n⚠️ Sélection indisponible : relancez /recherche pour choisir des classes autorisées."
    except cabin_search.SelectionError:
        class_text = "⚠️ Classes invalides : relancez /recherche."
    
    text = (f"📂 **PROFIL : {code}**\n"
            f"✈️ Trajet : {origine} ➔ {dest}\n"
            f"🔄 Type : {p_load['trip_type']}\n"
            f"{date_text}\n"
            f"{class_text}\n\n"
            f"👉 Pour lancer le suivi : `{code}-25(60)-90000-[08:00-20:00]`")
            
    buttons = []
    nav_row = []
    if index > 0:
        nav_row.append(InlineKeyboardButton(text="⬅️ Préc.", callback_data=f"page_{index-1}"))
    nav_row.append(InlineKeyboardButton(text="❌ Supprimer", callback_data=f"del_{code}"))
    if index < len(profiles) - 1:
        nav_row.append(InlineKeyboardButton(text="Suiv. ➡️", callback_data=f"page_{index+1}"))
        
    buttons.append(nav_row)
    kb = InlineKeyboardMarkup(inline_keyboard=buttons)

    if message_id:
        await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, reply_markup=kb)
    else:
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=kb)

@dp.callback_query(F.data.startswith("page_"))
async def paginate_profiles(callback: CallbackQuery):
    index = int(callback.data.split("_")[1])
    profiles = await db_manager.get_user_profiles(callback.from_user.id)
    if not await access.authorized(callback.from_user.id) or index < 0 or index >= len(profiles):
        await callback.answer()
        return
    await send_profile_page(callback.message.chat.id, profiles, index, callback.message.message_id)
    await callback.answer()

@dp.callback_query(F.data.startswith("del_"))
async def delete_profil(callback: CallbackQuery):
    code = callback.data[len("del_"):]
    if not await access.authorized(callback.from_user.id):
        return
    deleted = await db_manager.delete_profile_if_authorized(code, callback.from_user.id)
    if not await access.authorized(callback.from_user.id):
        return
    await callback.message.edit_text(f"🗑 Profil `{code}` supprimé avec succès." if deleted else "❌ Profil introuvable.")
    await callback.answer()

async def main():
    global bot
    bot = Bot(token=user_token(), default=DefaultBotProperties(parse_mode=ParseMode.MARKDOWN))
    try:
        await db_manager.init_db()
        logging.getLogger(__name__).info("User bot starting")
        await dp.start_polling(bot)
    finally:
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
