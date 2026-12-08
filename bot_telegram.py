import asyncio
import re
import json
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command, StateFilter
from aiogram.enums import ParseMode
from aiogram.client.default import DefaultBotProperties
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery
import db_manager
import volz_api

# ⚠️ Pense à changer ce token et à le garder secret une fois en production
TOKEN = "8318201543:AAFd2JHF4spJumZtqmO8WFG1QHGER_EN07s"
bot = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.MARKDOWN))
dp = Dispatcher()

MONITORING_REGEX = re.compile(r"^([A-Z0-9_]+)-(\d+)\((\d+)\)-(\d+(\.\d+)?)-\[([0-9]{2}:[0-9]{2})-([0-9]{2}:[0-9]{2})\]$")

# ==========================================
# ⏱️ GESTION DU TIMEOUT (3 MINUTES)
# ==========================================
fsm_timeouts = {}

async def fsm_timeout_task(chat_id: int, state: FSMContext):
    await asyncio.sleep(180)
    curr_state = await state.get_state()
    if curr_state is not None:
        await state.clear()
        try:
            await bot.send_message(chat_id, "⏳ Temps écoulé (3 minutes d'inactivité). L'opération en cours a été annulée.")
        except:
            pass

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
    date_retour = State()
    passagers = State()
    bagages = State()
    escales = State()
    classe_vol = State() # <-- NOUVEL ETAT POUR LA CLASSE
    compagnie = State()
    resultats_affiches = State()
    nom_profil = State()

@dp.message(Command("recherche"), StateFilter('*'))
async def start_recherche(message: types.Message, state: FSMContext):
    await state.clear()
    reset_fsm_timeout(message.chat.id, state)
    await message.answer("✈️ Quel est l'aéroport de **départ** (Code IATA, ex: ALG) ?")
    await state.set_state(FormRecherche.origine)

@dp.message(FormRecherche.origine)
async def process_origine(message: types.Message, state: FSMContext):
    reset_fsm_timeout(message.chat.id, state)
    await state.update_data(origin=message.text.upper().strip())
    await message.answer("🛬 Quel est l'aéroport d'**arrivée** (Code IATA, ex: PAR) ?")
    await state.set_state(FormRecherche.destination)

@dp.message(FormRecherche.destination)
async def process_destination(message: types.Message, state: FSMContext):
    reset_fsm_timeout(message.chat.id, state)
    await state.update_data(destination=message.text.upper().strip())
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Aller simple", callback_data="type_OW")],
        [InlineKeyboardButton(text="Aller-Retour", callback_data="type_RT")]
    ])
    await message.answer("🔄 Type de voyage :", reply_markup=kb)
    await state.set_state(FormRecherche.type_voyage)

@dp.callback_query(FormRecherche.type_voyage)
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
    await state.update_data(dep_date=message.text.strip())
    data = await state.get_data()
    if data['trip_type'] == "RT":
        await message.answer("📅 Date de **retour** (Format YYYY-MM-DD) :")
        await state.set_state(FormRecherche.date_retour)
    else:
        await ask_passengers(message, state)

@dp.message(FormRecherche.date_retour)
async def process_date_retour(message: types.Message, state: FSMContext):
    reset_fsm_timeout(message.chat.id, state)
    await state.update_data(ret_date=message.text.strip())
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

@dp.callback_query(FormRecherche.bagages)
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

@dp.callback_query(FormRecherche.escales)
async def process_escales(callback: CallbackQuery, state: FSMContext):
    reset_fsm_timeout(callback.message.chat.id, state)
    esc = int(callback.data.split("_")[1])
    await state.update_data(max_conn=esc)
    await callback.message.edit_text("Option d'escale sélectionnée.")
    
    # NOUVEAU MENU POUR LA CLASSE DE RÉSERVATION
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Économie", callback_data="cab_ECONOMY"),
         InlineKeyboardButton(text="Premium", callback_data="cab_PREMIUM_ECONOMY")],
        [InlineKeyboardButton(text="Business", callback_data="cab_BUSINESS"),
         InlineKeyboardButton(text="Première", callback_data="cab_FIRST")]
    ])
    await callback.message.answer("💺 Quelle classe de réservation souhaitez-vous ?", reply_markup=kb)
    await state.set_state(FormRecherche.classe_vol)

@dp.callback_query(FormRecherche.classe_vol)
async def process_classe_vol(callback: CallbackQuery, state: FSMContext):
    reset_fsm_timeout(callback.message.chat.id, state)
    
    # On récupère la classe (ex: "ECONOMY", "FIRST")
    cabin = callback.data.split("_", 1)[1]
    await state.update_data(cabin=cabin)
    
    cabin_names = {
        "ECONOMY": "Économie",
        "PREMIUM_ECONOMY": "Premium",
        "BUSINESS": "Business",
        "FIRST": "Première"
    }
    await callback.message.edit_text(f"Classe sélectionnée : {cabin_names.get(cabin, cabin)}")
    
    await callback.message.answer("✈️ Filtrer par **compagnie** (ex: AH). Envoyez 'NON' pour ignorer :")
    await state.set_state(FormRecherche.compagnie)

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
        "cabin": data['cabin'], # <-- UTILISATION DE LA CLASSE CHOISIE ICI
        "destinations": destinations, "sort": "price", "desc": False, "itinerary_stops": {}
    }
    
    await state.update_data(final_payload=payload) 
    
    await message.answer("⏳ Recherche en cours...")
    results, header = await volz_api.search_flights(payload, airline)
    
    await state.set_state(FormRecherche.resultats_affiches)
    
    if results is None:
        # 🟢 AJOUT DE parse_mode=None ICI
        await message.answer(header, parse_mode=None) 
        
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💾 Sauvegarder (Surveiller l'ouverture)", callback_data="save_search")]
        ])
        await message.answer("Même s'il n'y a pas de places, voulez-vous créer un profil pour surveiller si des sièges se libèrent ?", reply_markup=kb)
        reset_fsm_timeout(message.chat.id, state)
        return

    await state.update_data(flight_results=results)
    
    # 🟢 AJOUT DE parse_mode=None ICI AUSSI
    await message.answer(header, parse_mode=None) 
    
    await send_flight_page(message, state, 0)
    reset_fsm_timeout(message.chat.id, state)


# ==========================================
# AFFICHAGE PAR PAGE ET SAUVEGARDE
# ==========================================
async def send_flight_page(message: types.Message, state: FSMContext, page: int):
    data = await state.get_data()
    results = data.get('flight_results', [])
    
    start = page * 5
    end = start + 5
    chunk = results[start:end]
    
    for price, text_msg in chunk:
        await message.answer(text_msg, parse_mode=None)

    buttons = []
    if end < len(results):
        buttons.append([InlineKeyboardButton(text="Afficher la suite ➡️", callback_data=f"next_vols_{page+1}")])
        text_prompt = "👇 Voulez-vous voir la suite ou sauvegarder cette recherche ?"
    else:
        text_prompt = "🏁 Fin des résultats.\nVoulez-vous créer un profil pour relancer cette recherche facilement ?"

    buttons.append([InlineKeyboardButton(text="💾 Sauvegarder cette recherche", callback_data="save_search")])
    kb = InlineKeyboardMarkup(inline_keyboard=buttons)
    await message.answer(text_prompt, reply_markup=kb)

@dp.callback_query(F.data.startswith("next_vols_"))
async def paginate_flights(callback: CallbackQuery, state: FSMContext):
    reset_fsm_timeout(callback.message.chat.id, state)
    page = int(callback.data.split("_")[2])
    await callback.message.edit_reply_markup(reply_markup=None)
    await send_flight_page(callback.message, state, page)
    await callback.answer()

@dp.callback_query(F.data == "save_search")
async def ask_profile_name(callback: CallbackQuery, state: FSMContext):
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
    
    await db_manager.save_profile(nom_profil, message.from_user.id, data['final_payload'], data['airline'])
    await message.answer(f"✅ Profil `{nom_profil}` sauvegardé !\n\nPour le surveiller en tâche de fond, tapez :\n`{nom_profil}-25(60)-89000`")
    await state.clear()


# ==========================================
# GESTION DES COMMANDES GLOBALES
# ==========================================

@dp.message(Command("profils"), StateFilter('*'))
async def cmd_profils(message: types.Message, state: FSMContext):
    await state.clear()
    clear_fsm_timeout(message.chat.id)
    
    profiles = await db_manager.get_user_profiles(message.from_user.id)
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

    payload, airline = await db_manager.get_profile(profile_code)
    if not payload:
        await message.answer(f"❌ Le profil `{profile_code}` n'existe pas.")
        return

    await message.answer(f"⏳ Lancement du monitoring pour `{profile_code}`.\n"
                         f"Tentatives : {max_tries} (toutes les {delay}s)\n"
                         f"Plafond : {max_price} DZD\n"
                         f"🕒 Horaires : de {start_time} à {end_time}\n\n"
                         f"_Je vous préviens si je trouve quelque chose !_")

    asyncio.create_task(monitor_task(message.chat.id, profile_code, payload, airline, max_tries, delay, max_price, time_range))

async def monitor_task(chat_id, profile_code, payload, airline, max_tries, delay, max_price, time_range):
    for attempt in range(1, max_tries + 1):
        results, error = await volz_api.search_flights(payload, airline, time_range)
        if results:
            best_price, best_msg = results[0]
            if float(best_price) <= max_price:
                alert_msg = f"🚨 ALERTE PRIX ({profile_code}) 🚨\nUn vol trouvé sous {max_price} DZD dans vos horaires !\n\n{best_msg}"
                await bot.send_message(chat_id, alert_msg, parse_mode=None)
                
                for i in range(5):
                    await bot.send_message(chat_id, "🔔 Billet dispo, consulte vite le vol ci-dessus !!! 🔔")
                    await asyncio.sleep(2)
                return 
                
        if attempt == max_tries:
            await bot.send_message(chat_id, f"🏁 Fin du suivi pour `{profile_code}`. Aucun vol trouvé sous {max_price} DZD dans cette tranche horaire.")
            break
        await asyncio.sleep(delay)

async def send_profile_page(chat_id, profiles, index, message_id=None):
    prof = profiles[index]
    code = prof['code']
    p_load = prof['payload']
    origine = p_load['destinations'][0]['origin']
    dest = p_load['destinations'][0]['destination']
    
    text = (f"📂 **PROFIL : {code}**\n"
            f"✈️ Trajet : {origine} ➔ {dest}\n"
            f"🔄 Type : {p_load['trip_type']}\n"
            f"📅 Date Aller : {p_load['destinations'][0]['departure_date']}\n\n"
            f"👉 Pour lancer le suivi : `{code}-25(60)-90000`")
            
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
    await send_profile_page(callback.message.chat.id, profiles, index, callback.message.message_id)
    await callback.answer()

@dp.callback_query(F.data.startswith("del_"))
async def delete_profil(callback: CallbackQuery):
    code = callback.data.split("_")[1]
    await db_manager.delete_profile(code, callback.from_user.id)
    await callback.message.edit_text(f"🗑 Profil `{code}` supprimé avec succès.")
    await callback.answer()

async def main():
    await db_manager.init_db()
    print("Bot Telegram prêt !")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())