"""Private administrator request and approval interface."""
import asyncio
import logging
import re
import secrets

import aiosqlite
from aiogram import BaseMiddleware, Dispatcher, F, types
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from backend.bots.admin_bot.delivery import request_text
from backend.config import admin_ids, session_timeout
from backend.database.db_manager import connection
from backend.services import users

logger = logging.getLogger(__name__)
dp = Dispatcher(storage=MemoryStorage(), events_isolation=SimpleEventIsolation())
timers = {}
user_bot = None
STATUS_LABELS = {"PENDING": "En attente", "AUTHORIZED": "Autorisé", "REJECTED": "Refusé",
                 "SUSPENDED": "Suspendu", "BANNED": "Banni"}
PRIORITY_LABELS = {25: "Basse", 50: "Normale", 75: "Haute", 100: "VIP"}


class AdminAccess(BaseMiddleware):
    async def __call__(self, handler, event, data):
        sender = getattr(event, "from_user", None)
        message = event if isinstance(event, Message) else getattr(event, "message", None)
        chat = getattr(message, "chat", None)
        try:
            if not sender or not chat or chat.type != "private" or chat.id != sender.id or sender.id not in admin_ids():
                return
        except Exception:
            logger.error("Administrator access check failed")
            return
        if isinstance(event, Message) and not (event.text or "").startswith("/"):
            from backend.bots.admin_bot import profile_name_sessions
            stale = await profile_name_sessions.obsolete_reply(event, sender.id, data["bot"].id, data.get("state"))
            if stale:
                return
            if stale is False and data.get("state") is not None:
                data["raw_state"] = await data["state"].get_state()
            from backend.bots.admin_bot import task_management
            stale = await task_management.obsolete_reply(event, sender.id, data["bot"].id, data.get("state"))
            if stale:
                return
            if stale is False and data.get("state") is not None:
                data["raw_state"] = await data["state"].get_state()
        return await handler(event, data)


dp.message.outer_middleware(AdminAccess())
dp.callback_query.outer_middleware(AdminAccess())


class Approval(StatesGroup):
    editing = State()
    confirm = State()
    modify = State()
    reject = State()


def keyboard(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=value) for label, value in row]
        for row in rows
    ])


def cancel_timer(admin_id):
    task = timers.pop(admin_id, None)
    if task and task is not asyncio.current_task():
        task.cancel()


def reset_timer(admin_id, state, bot):
    cancel_timer(admin_id)

    async def expire():
        try:
            await asyncio.sleep(session_timeout())
            from backend.bots.admin_bot import profile_name_sessions
            async with profile_name_sessions.lock_for(admin_id):
                if timers.get(admin_id) is not asyncio.current_task() or profile_name_sessions.sessions.get(admin_id):
                    return
                await state.clear()
                try:
                    await bot.send_message(admin_id, "⏳ Délai écoulé. L'opération a été annulée.", parse_mode=None)
                except Exception:
                    logger.warning("Administrator timeout notification failed")
        finally:
            if timers.get(admin_id) is asyncio.current_task():
                timers.pop(admin_id, None)
    timers[admin_id] = asyncio.create_task(expire())


async def clear_session(admin_id, state):
    cancel_timer(admin_id)
    from backend.bots.admin_bot import profile_name_sessions
    await profile_name_sessions.cancel(admin_id)
    await state.clear()


async def approval_origin(callback, state, data):
    if data.get("return_user"):
        from backend.bots.admin_bot.management import show_user
        if data.get("nav"):
            await state.update_data(nav=data["nav"])
        await show_user(callback, state, data["target"])
    else:
        await show_request(callback, data["target"])


async def answer_callback(callback, text, markup=None):
    await callback.answer()
    try:
        await callback.message.edit_text(text, reply_markup=markup, parse_mode=None)
    except Exception:
        await callback.message.answer(text, reply_markup=markup, parse_mode=None)


MENU = keyboard([("📊 Tableau de bord", "dashboard")], [("🔔 Demandes en attente", "pending:0")],
                [("👥 Utilisateurs", "directory:ALL:0")], [("🔍 Rechercher un utilisateur", "search")],
                [("📋 Gestion des tâches", "admin_tasks")],
                [("✈️ Configuration des vols", "flight_config")])


@dp.message(Command("start"))
async def start(message: Message, state: FSMContext):
    await clear_session(message.from_user.id, state)
    await message.answer("⚙️ VOLZ BOT — ADMINISTRATION\n\nBienvenue dans votre espace administrateur.\n\nSélectionnez une action :", reply_markup=MENU, parse_mode=None)


@dp.callback_query(F.data == "menu")
async def menu(callback: CallbackQuery, state: FSMContext):
    await clear_session(callback.from_user.id, state)
    await answer_callback(callback, "⚙️ VOLZ BOT — ADMINISTRATION\n\nSélectionnez une action :", MENU)


@dp.callback_query(F.data == "dashboard")
async def dashboard(callback: CallbackQuery, state: FSMContext):
    await clear_session(callback.from_user.id, state)
    async with connection() as db:
        rows = await (await db.execute("SELECT status, COUNT(*) FROM users GROUP BY status")).fetchall()
    counts = dict(rows)
    text = (f"📊 TABLEAU DE BORD\n\nTotal : {sum(counts.values())}\n"
            f"🟡 En attente : {counts.get('PENDING', 0)}\n✅ Autorisés : {counts.get('AUTHORIZED', 0)}\n"
            f"❌ Refusés : {counts.get('REJECTED', 0)}\n⏸ Suspendus : {counts.get('SUSPENDED', 0)}\n"
            f"🚫 Bannis : {counts.get('BANNED', 0)}")
    await answer_callback(callback, text, keyboard([("🔄 Actualiser", "dashboard")], [("⬅️ Retour", "menu")]))


@dp.callback_query(F.data.startswith("pending:"))
async def pending(callback: CallbackQuery):
    try:
        page = max(0, int(callback.data.split(":")[1]))
    except (ValueError, IndexError):
        await callback.answer()
        return
    async with connection() as db:
        db.row_factory = aiosqlite.Row
        rows = await (await db.execute("""SELECT u.telegram_id,u.first_name,u.last_name FROM users u
            JOIN access_requests r ON r.user_id=u.telegram_id WHERE u.status='PENDING'
            ORDER BY r.created_at,u.telegram_id LIMIT 6 OFFSET ?""", (page * 5,))).fetchall()
    rows = list(rows)
    buttons = [[(f"👤 {(r['first_name'] or '')[:30]} · {r['telegram_id']}", f"request:{r['telegram_id']}")] for r in rows[:5]]
    nav = []
    if page:
        nav.append(("⬅️ Préc.", f"pending:{page-1}"))
    if len(rows) > 5:
        nav.append(("Suiv. ➡️", f"pending:{page+1}"))
    if nav:
        buttons.append(nav)
    buttons.append([("⬅️ Menu", "menu")])
    await answer_callback(callback, "🔔 DEMANDES EN ATTENTE\n\n" + ("Sélectionnez une demande." if rows else "Aucune demande sur cette page."), keyboard(*buttons))


async def show_request(callback, target):
    user = await users.get_user(target)
    if not user:
        await answer_callback(callback, "Demande introuvable.", keyboard([("⬅️ Retour", "pending:0")]))
        return
    if user["status"] == "PENDING":
        await answer_callback(callback, request_text(user), keyboard(
            [("✅ Autoriser", f"approve:{target}"), ("❌ Refuser", f"reject:{target}")],
            [("⬅️ Retour", "pending:0")]))
    else:
        await answer_callback(callback, f"Cette demande a déjà été traitée.\nStatut : {STATUS_LABELS.get(user['status'], 'Inconnu')}", keyboard([("⬅️ Retour", "pending:0")]))


@dp.callback_query(F.data.startswith("request:"))
async def request_details(callback: CallbackQuery):
    try:
        await show_request(callback, int(callback.data.split(":")[1]))
    except (ValueError, IndexError):
        await callback.answer()


FIELDS = ("full_name", "phone", "description", "max_running", "max_days", "priority")
LABELS = {"full_name": "Nom complet", "phone": "Téléphone", "description": "Description",
          "max_running": "Tâches simultanées", "max_days": "Jours par recherche", "priority": "Priorité"}


def wizard_buttons(nonce, field):
    rows = []
    def button(label, value):
        return (label, f"w:{nonce}:{value}")
    if field == "description":
        rows.append([button("⏭ Passer", "skip")])
    if field == "max_running":
        rows.extend([[button(str(n), f"v{n}") for n in (1, 2, 3)], [button(str(n), f"v{n}") for n in (5, 10)], [button("✏️ Valeur personnalisée", "custom")]])
    if field == "max_days":
        rows.extend([[button(str(n), f"v{n}") for n in range(1, 5)], [button(str(n), f"v{n}") for n in range(5, 8)]])
    if field == "priority":
        rows.extend([[button("Basse", "v25"), button("Normale", "v50")], [button("Haute", "v75"), button("VIP", "v100")]])
    rows.append([button("⬅️ Retour", "back"), button("❌ Annuler", "cancel")])
    return keyboard(*rows)


PROMPTS = {
    "full_name": "👤 IDENTIFICATION\n\nVeuillez renseigner le nom complet de cet utilisateur.",
    "phone": "📱 NUMÉRO DE TÉLÉPHONE\n\nRenseignez le numéro de téléphone associé à cet utilisateur.\nExemple : +213...",
    "description": "📝 DESCRIPTION\n\nAjoutez une remarque interne concernant cet utilisateur.",
    "max_running": "⚙️ TÂCHES SIMULTANÉES\n\nChoisissez une valeur (défaut : 3).",
    "max_days": "📅 JOURS PAR RECHERCHE\n\nChoisissez une valeur de 1 à 7 (défaut : 1).",
    "priority": "🎯 PRIORITÉ\n\nChoisissez la priorité (défaut : Normale).",
}


async def prompt(target, state, field, edit=False):
    nonce = secrets.token_hex(5)
    await state.update_data(field=field, nonce=nonce)
    await state.set_state(Approval.editing)
    markup = wizard_buttons(nonce, field)
    if edit:
        await answer_callback(target, PROMPTS[field], markup)
    else:
        await target.answer(PROMPTS[field], reply_markup=markup, parse_mode=None)


@dp.callback_query(F.data.startswith("approve:"))
@dp.callback_query(F.data.startswith("reauthorize:"))
@dp.callback_query(F.data.startswith("approval_user:"))
async def begin_approval(callback: CallbackQuery, state: FSMContext):
    try:
        target = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        await callback.answer()
        return
    user = await users.get_user(target)
    allowed = ("REJECTED", "BANNED") if callback.data.startswith("reauthorize:") else ("PENDING",)
    if not user or user["status"] not in allowed:
        await show_request(callback, target)
        return
    nav = (await state.get_data()).get("nav")
    return_user = callback.data.startswith(("reauthorize:", "approval_user:"))
    await clear_session(callback.from_user.id, state)
    await state.set_data({"target": target, "nonce": secrets.token_hex(5),
                          "expected_status": user["status"], "expected_snapshot": users.snapshot(user),
                          "return_user": return_user, "nav": nav})
    reset_timer(callback.from_user.id, state, callback.bot)
    await prompt(callback, state, "full_name", edit=True)


def validate_field(field, value):
    if field in ("full_name", "phone", "description"):
        value = value.strip()
        if field == "full_name" and not 1 <= len(value) <= 100:
            raise ValueError
        if field == "phone" and (len(value) > 32 or not re.fullmatch(r"\+?[0-9][0-9 ()-]{5,30}", value)):
            raise ValueError
        if field == "description" and len(value) > 500:
            raise ValueError
        return value or None
    if not value.isascii() or not value.isdigit() or len(value) > 6:
        raise ValueError
    number = int(value)
    users.validate_permissions({field: number})
    return number


async def next_field(source, state, field, value, callback=False):
    await state.update_data(**{field: value})
    data = await state.get_data()
    if data.get("modifying"):
        await state.update_data(modifying=False)
        await summary(source, state, callback)
    else:
        index = FIELDS.index(field)
        if index + 1 == len(FIELDS):
            await summary(source, state, callback)
        else:
            await prompt(source, state, FIELDS[index + 1], edit=callback)


@dp.message(Approval.editing)
async def receive_field(message: Message, state: FSMContext):
    data = await state.get_data()
    field = data.get("field")
    if not field or not message.text:
        return
    try:
        if field in ("max_running", "max_days", "priority") and not data.get("custom"):
            raise ValueError
        value = validate_field(field, message.text)
    except ValueError:
        await message.answer("❌ Valeur invalide. Veuillez réessayer.", parse_mode=None)
        return
    await state.update_data(custom=False)
    reset_timer(message.from_user.id, state, message.bot)
    await next_field(message, state, field, value)


async def summary(source, state, callback):
    data = await state.get_data()
    nonce = secrets.token_hex(5)
    await state.update_data(nonce=nonce)
    await state.set_state(Approval.confirm)
    text = (f"✅ CONFIRMATION D'AUTORISATION\nStatut : {STATUS_LABELS.get(data.get('expected_status', 'PENDING'))} ➔ Autorisé\n\nIDENTITÉ\nNom : {data.get('full_name', '')}\n"
            f"Téléphone : {data.get('phone', '')}\nTelegram ID : {data['target']}\n"
            f"Description : {data.get('description') or 'Non renseignée'}\n\nPERMISSIONS\n"
            f"Tâches simultanées : {data.get('max_running')}\nJours par recherche : {data.get('max_days')}\n"
            f"Tâches en attente : {data.get('expected_snapshot', {}).get('max_queued', 5)}\n"
            f"Tentatives maximales : {data.get('expected_snapshot', {}).get('max_attempts', 100)}\n"
            f"Intervalle minimal : {data.get('expected_snapshot', {}).get('min_interval', 60)} secondes\n"
            f"Priorité : {PRIORITY_LABELS.get(data.get('priority'), 'Non renseignée')} ({data.get('priority')})")
    n = nonce
    markup = keyboard([("✅ Confirmer", f"w:{n}:confirm")], [("✏️ Modifier", f"w:{n}:modify"), ("❌ Annuler", f"w:{n}:cancel")])
    if callback:
        await answer_callback(source, text, markup)
    else:
        await source.answer(text, reply_markup=markup, parse_mode=None)


@dp.callback_query(F.data.startswith("w:"))
async def wizard(callback: CallbackQuery, state: FSMContext):
    parts = callback.data.split(":")
    data = await state.get_data()
    current = await state.get_state()
    if len(parts) != 3 or parts[1] != data.get("nonce") or current not in (Approval.editing.state, Approval.confirm.state, Approval.modify.state):
        await callback.answer()
        return
    action = parts[2]
    admin = callback.from_user.id
    field = data.get("field")
    if action == "cancel":
        await clear_session(admin, state)
        if data.get("return_user"):
            await approval_origin(callback, state, data)
        else:
            await answer_callback(callback, "Opération annulée.", MENU)
        return
    valid = (
        (current == Approval.confirm.state and action in ("modify", "confirm")) or
        (current == Approval.modify.state and (action == "summary" or
         (action.startswith("edit_") and action[5:] in FIELDS))) or
        (current == Approval.editing.state and (
            action == "back" or (action == "custom" and field == "max_running") or
            (action == "skip" and field == "description") or
            (action.startswith("v") and field in ("max_running", "max_days", "priority"))))
    )
    if not valid:
        await callback.answer()
        return
    if action.startswith("v"):
        try:
            validate_field(field, action[1:])
        except ValueError:
            await callback.answer("Valeur invalide.")
            return
    reset_timer(admin, state, callback.bot)
    if action == "modify" and current == Approval.confirm.state:
        await state.set_state(Approval.modify)
        rows = [[(LABELS[f], f"w:{parts[1]}:edit_{f}")] for f in FIELDS]
        rows.append([("⬅️ Retour", f"w:{parts[1]}:summary"), ("❌ Annuler", f"w:{parts[1]}:cancel")])
        await answer_callback(callback, "✏️ Choisissez le champ à modifier :", keyboard(*rows))
    elif action.startswith("edit_") and current == Approval.modify.state and action[5:] in FIELDS:
        await state.update_data(modifying=True, custom=False)
        await prompt(callback, state, action[5:], edit=True)
    elif action == "summary" and current == Approval.modify.state:
        await summary(callback, state, True)
    elif action == "back" and current == Approval.editing.state:
        if data.get("modifying"):
            await state.update_data(modifying=False)
            await summary(callback, state, True)
        elif field in FIELDS and FIELDS.index(field):
            await prompt(callback, state, FIELDS[FIELDS.index(field) - 1], edit=True)
        else:
            await clear_session(admin, state)
            await approval_origin(callback, state, data)
    elif action == "custom" and current == Approval.editing.state and field == "max_running":
        await state.update_data(custom=True)
        await answer_callback(callback, "✏️ Envoyez le nombre de tâches simultanées.", wizard_buttons(parts[1], field))
    elif action == "skip" and current == Approval.editing.state and field == "description":
        await next_field(callback, state, field, None, True)
    elif action.startswith("v") and current == Approval.editing.state and field in ("max_running", "max_days", "priority"):
        try:
            value = validate_field(field, action[1:])
        except ValueError:
            await callback.answer("Valeur invalide.")
            return
        await state.update_data(custom=False)
        await next_field(callback, state, field, value, True)
    elif action == "confirm" and current == Approval.confirm.state:
        try:
            validated = {f: validate_field(f, str(data[f])) for f in ("full_name", "phone", "max_running", "max_days", "priority")}
            if data.get("description") is not None:
                validate_field("description", data["description"])
            success = await users.approve(data["target"], admin, validated["full_name"], validated["phone"],
                                          data.get("description"), {k: validated[k] for k in ("max_running", "max_days", "priority")},
                                          expected_status=data.get("expected_status", "PENDING"),
                                          expected_snapshot=data.get("expected_snapshot"))
        except (ValueError, KeyError):
            await callback.answer("Informations incomplètes ou invalides.")
            return
        await clear_session(admin, state)
        if not success:
            await approval_origin(callback, state, data)
            return
        try:
            if data.get("return_user"):
                from backend.bots.admin_bot.management import show_user
                if data.get("nav"):
                    await state.update_data(nav=data["nav"])
                await show_user(callback, state, data["target"])
            else:
                await answer_callback(callback, "✅ Accès autorisé.", MENU)
        except Exception:
            logger.warning("Administrator approval confirmation delivery failed")
        try:
            await user_bot.send_message(data["target"], "✅ Votre accès a été autorisé.\n\nEnvoyez /start pour accéder à VOLZ BOT.", parse_mode=None)
        except Exception:
            logger.warning("Approved-user notification delivery failed")
            async with connection() as db:
                await db.execute("INSERT INTO admin_audit(actor_id,target_id,action) VALUES (?,?,?)",
                                 (admin, data["target"], "APPROVAL_NOTIFICATION_FAILED"))
                await db.commit()
    else:
        await callback.answer()


@dp.callback_query(F.data.startswith("reject:"))
@dp.callback_query(F.data.startswith("reject_user:"))
async def reject_start(callback: CallbackQuery, state: FSMContext):
    try:
        target = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        await callback.answer()
        return
    user = await users.get_user(target)
    if not user or user["status"] != "PENDING":
        await show_request(callback, target)
        return
    nav = (await state.get_data()).get("nav")
    return_user = callback.data.startswith("reject_user:")
    await clear_session(callback.from_user.id, state)
    nonce = secrets.token_hex(5)
    await state.set_data({"target": target, "nonce": nonce, "nav": nav, "return_user": return_user,
                          "snapshot": users.snapshot(user)})
    await state.set_state(Approval.reject)
    reset_timer(callback.from_user.id, state, callback.bot)
    await answer_callback(callback, "❌ REFUSER LA DEMANDE\n\nVoulez-vous vraiment refuser l'accès à cet utilisateur ?",
                          keyboard([("Confirmer le refus", f"r:{nonce}:yes")], [("Annuler", f"r:{nonce}:no")]))


@dp.callback_query(F.data.startswith("r:"))
async def reject_confirm(callback: CallbackQuery, state: FSMContext):
    parts = callback.data.split(":")
    data = await state.get_data()
    if len(parts) != 3 or parts[1] != data.get("nonce") or await state.get_state() != Approval.reject.state:
        await callback.answer()
        return
    if parts[2] == "yes":
        changed = await users.change_status(data["target"], callback.from_user.id, "REJECTED", expected_status="PENDING",
                                            expected_snapshot=data.get("snapshot"))
        await clear_session(callback.from_user.id, state)
        if changed and data.get("return_user"):
            from backend.bots.admin_bot.management import show_user
            if data.get("nav"):
                await state.update_data(nav=data["nav"])
            await show_user(callback, state, data["target"])
        elif changed:
            await answer_callback(callback, "❌ Demande refusée.", MENU)
        else:
            await approval_origin(callback, state, data)
    elif parts[2] == "no":
        await clear_session(callback.from_user.id, state)
        await approval_origin(callback, state, data)
    else:
        await callback.answer()


from backend.bots.admin_bot.management import router as management_router
dp.include_router(management_router)
from backend.bots.admin_bot.flight_config import router as flight_config_router
dp.include_router(flight_config_router)
from backend.bots.admin_bot.task_management import router as task_router
dp.include_router(task_router)
from backend.bots.admin_bot.profile_management import router as profile_router
dp.include_router(profile_router)
