"""Private, revision-fenced Telegram controls for persistent monitoring tasks."""
import math
import re
import secrets
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import F, Router, types
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup

from backend.bots.user_bot import access, profile_sessions
from backend.config import timezone as configured_timezone
from backend.services import cabin_search, tasks

router = Router(name="user-task-management")
PAGE_SIZE = 5
PROMPT_PREFIX = "📝 Répondez à ce message pour modifier la surveillance."
ACTIVE = frozenset(("CREATED", "QUEUED", "RUNNING"))
EDITABLE = frozenset(("CREATED", "RUNNING", "PAUSED"))
LABELS = {
    "CREATED": "Créée", "QUEUED": "En attente", "RUNNING": "En cours",
    "PAUSED": "En pause", "FOUND": "Vol trouvé", "COMPLETED": "Terminée",
    "CANCELLED": "Annulée", "FAILED": "Échec", "EXPIRED": "Expirée",
}
REASONS = {
    "Monitoring duration elapsed": "Durée de surveillance écoulée",
    "All departure dates expired": "Toutes les dates de départ sont expirées",
    "Qualifying offer": "Vol correspondant trouvé",
    "User cancelled": "Annulée par l'utilisateur",
    "Cancelled by administrator": "Annulée par un administrateur",
    "Authorization revoked": "Autorisation révoquée",
    "Search criteria or permissions are no longer valid": "Critères ou autorisations devenus invalides",
    "Database integrity failure": "Erreur d'intégrité de la base de données",
    "Non-recoverable execution failure": "Erreur technique non récupérable",
}


class FormTasks(StatesGroup):
    listing = State()
    details = State()
    input = State()
    confirmation = State()


def main_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔍 Rechercher un vol", callback_data="menu_search")],
        [InlineKeyboardButton(text="📂 Mes profils", callback_data="menu_profiles")],
        [InlineKeyboardButton(text="📋 Mes tâches", callback_data="menu_tasks")],
    ])


def duration(seconds):
    seconds = max(0, int(seconds))
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    return f"{days:02}:{hours:02}:{minutes:02}:{seconds:02}"


def timestamp(value):
    if not value:
        return "Non défini"
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError
        zone = ZoneInfo(configured_timezone())
        return parsed.astimezone(zone).strftime("%d/%m/%Y %H:%M:%S %Z")
    except (ValueError, TypeError, OverflowError, ZoneInfoNotFoundError):
        return "Horodatage ou fuseau indisponible"


def remaining(row, now=None):
    if not row["monitoring_deadline"]:
        return None
    deadline = datetime.fromisoformat(row["monitoring_deadline"])
    now = now or tasks.utc_now()
    return max(0, math.ceil((deadline - now).total_seconds()))


def task_summary(row, attempts=(), now=None):
    payload = row["payload"]
    route = payload.get("destinations", [{}])[0]
    days = row["planned_dates"]
    date_text = ", ".join(days)
    if payload.get("trip_type") == "RT":
        date_text += f" ; retour : {route.get('return_date', '—')}"
    selected = ", ".join(cabin_search.LABELS.get(c, str(c)) for c in row["resolved_cabins"])
    count = remaining(row, now)
    countdown = (f"{duration(row['duration_seconds'])} (décompte non commencé)"
                 if count is None else duration(count))
    lines = [
        f"📋 TÂCHE : {row['task_id']}",
        f"📂 Profil d'origine : {str(row['profile_code'])[:100]}",
    ]
    if row["parent_task_id"]:
        lines.append(f"🔗 Tâche d'origine : {row['parent_task_id']}")
    lines.extend([
        f"✈️ Trajet : {route.get('origin', '—')} → {route.get('destination', '—')}",
        f"📅 Dates : {date_text}",
        f"🔄 Voyage : {'Aller-retour' if payload.get('trip_type') == 'RT' else 'Aller simple'}",
        f"💺 Classes capturées : {selected}",
        f"📌 Statut : {LABELS.get(row['status'], row['status'])}",
        f"⏳ Durée autorisée actuelle : {duration(row['duration_seconds'])}",
        f"⌛ Durée restante : {countdown}",
        f"🟢 Début réel : {timestamp(row['first_execution_started_at'])}",
        f"🏁 Échéance : {timestamp(row['monitoring_deadline'])}",
        f"🔁 Intervalle : {row['interval_seconds']} secondes",
        f"🕒 Prochaine exécution éligible : {timestamp(row['next_eligible_at']) if row['next_eligible_at'] else 'Dès que possible' if row['status'] in ACTIVE else 'Non définie'}",
        f"💰 Prix maximum : {row['max_price']:g} DZD",
        f"🕓 Départ : {row['time_start']}–{row['time_end']}",
        f"🔎 Cycles réellement terminés : {row['completed_attempts']} (information uniquement)",
    ])
    if row["reason"]:
        lines.append(f"📝 Motif : {REASONS.get(row['reason'], str(row['reason'])[:300])}")
    if row["status"] == "FOUND":
        for attempt in reversed(attempts):
            qualifying = [o for o in attempt["observations"]
                          if o["currency"] == "DZD" and o["lowest_price"] is not None
                          and o["lowest_price"] <= row["max_price"] and o["flight"]]
            if attempt["outcome"] == "FOUND" and qualifying:
                offer = qualifying[0]
                flight = offer["flight"]
                detail = flight.get("message", str(flight)) if isinstance(flight, dict) else str(flight)
                lines.append(f"✈️ Vol retenu : {offer['departure_date']} — {offer['cabin']} — "
                             f"{offer['lowest_price']:g} DZD\n{str(detail)[:1200]}")
                break
    return "\n".join(lines)[:4000]


def _button(text, nonce, action):
    return InlineKeyboardButton(text=text, callback_data=f"tm:{nonce}:{action}")


def _timeout(chat_id, state):
    from backend.bots.user_bot import bot
    bot.reset_fsm_timeout(chat_id, state)


def _clear_timeout(chat_id):
    from backend.bots.user_bot import bot
    bot.clear_fsm_timeout(chat_id)


def _executor():
    from backend.bots.user_bot import bot
    executor = bot.monitor_executor
    return executor if executor is not None and not executor.closed else None


async def _render(message, text, markup=None, *, edit=True):
    if edit:
        await message.edit_text(text, reply_markup=markup, parse_mode=None)
    else:
        await message.answer(text, reply_markup=markup, parse_mode=None)


async def _screen(state, name, **values):
    nonce = secrets.token_hex(8)
    await state.update_data(task_nonce=nonce, **values)
    await state.set_state(name)
    return nonce


async def _list(message, state, owner, *, edit=True):
    data = await state.get_data()
    group = data.get("task_group", "active")
    all_rows = await tasks.list_tasks(owner, owner)
    if group == "paused":
        entries = [r for r in all_rows if r["status"] == "PAUSED"]
        title, empty = "EN PAUSE", "Aucune tâche en pause."
    elif group == "history":
        entries = [r for r in all_rows if r["status"] in tasks.TERMINAL]
        title, empty = "HISTORIQUE", "Aucune tâche historique."
    else:
        group = "active"
        entries = [r for r in all_rows if r["status"] in ACTIVE]
        title, empty = "ACTIVES", "Aucune tâche active."
    entries.reverse()
    page = min(max(data.get("task_page", 0), 0), max(0, (len(entries) - 1) // PAGE_SIZE))
    visible = entries[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    allowed = ["active", "paused", "history", "refresh", "home"]
    allowed.extend(f"o{i}" for i in range(len(visible)))
    if page:
        allowed.append("prev")
    if (page + 1) * PAGE_SIZE < len(entries):
        allowed.append("next")
    nonce = await _screen(state, FormTasks.listing, task_group=group, task_page=page,
                          task_refs=[r["task_id"] for r in visible], task_actions=allowed)
    _timeout(message.chat.id, state)
    text = f"📋 MES TÂCHES — {title}\nPage {page + 1}/{max(1, (len(entries) + PAGE_SIZE - 1) // PAGE_SIZE)}\n\n"
    text += ("\n".join(f"• {str(r['profile_code'])[:40]} — {LABELS[r['status']]} — {r['task_id'][:8]}"
                       for r in visible) if visible else empty)
    rows = [[_button(f"📄 {str(r['profile_code'])[:25]} · {r['task_id'][:8]}", nonce, f"o{i}")]
            for i, r in enumerate(visible)]
    nav = []
    if page:
        nav.append(_button("⬅️ Préc.", nonce, "prev"))
    if (page + 1) * PAGE_SIZE < len(entries):
        nav.append(_button("Suiv. ➡️", nonce, "next"))
    if nav:
        rows.append(nav)
    rows += [[_button("🟢 Actives", nonce, "active"), _button("⏸ En pause", nonce, "paused"),
              _button("📚 Historique", nonce, "history")],
             [_button("🔄 Actualiser", nonce, "refresh"), _button("⬅️ Menu", nonce, "home")]]
    await _render(message, text, InlineKeyboardMarkup(inline_keyboard=rows), edit=edit)


async def open_tasks(message, state, owner, *, edit=False):
    _clear_timeout(message.chat.id)
    marker = secrets.token_hex(12)
    await profile_sessions.replace(state, new_state=FormTasks.listing,
                                   data={"task_owner": owner, "task_load": marker,
                                         "task_group": "active", "task_page": 0})
    async with profile_sessions.lock_for(owner, message.chat.id):
        data = await state.get_data()
        if data.get("task_load") != marker or not await access.authorized(owner):
            return
        try:
            await _list(message, state, owner, edit=edit)
        except tasks.Unauthorized:
            await state.clear()


async def _details(message, state, owner, task_id, *, edit=True):
    row = await tasks.get(owner, owner, task_id)
    # Owner is checked before invoking the owner-independent expiry sweep.
    if row["status"] in ("RUNNING", "PAUSED", "QUEUED") and row["monitoring_deadline"]:
        if await tasks.expire_due(task_id=task_id):
            row = await tasks.get(owner, owner, task_id)
    attempts = await tasks.attempts(owner, owner, task_id) if row["status"] == "FOUND" else ()
    status = row["status"]
    allowed = ["refresh", "back"]
    if status in ("RUNNING", "QUEUED"):
        allowed.append("pause")
    elif status in ("PAUSED", "CREATED"):
        allowed.append("resume")
    if status in EDITABLE:
        allowed.extend(("edit", "extend"))
    allowed.append("relaunch" if status in tasks.TERMINAL else "cancel")
    nonce = await _screen(state, FormTasks.details, task_selected=task_id,
                          task_revision=row["revision"], task_actions=allowed)
    _timeout(message.chat.id, state)
    buttons = [[_button("🔄 Actualiser", nonce, "refresh")]]
    if status in ("RUNNING", "QUEUED"):
        buttons.append([_button("⏸ Mettre en pause", nonce, "pause")])
    elif status in ("PAUSED", "CREATED"):
        buttons.append([_button("▶️ Reprendre" if status == "PAUSED" else "▶️ Démarrer", nonce, "resume")])
    if status in EDITABLE:
        buttons.append([_button("✏️ Modifier", nonce, "edit"),
                        _button("⏳ Prolonger", nonce, "extend")])
    if status not in tasks.TERMINAL:
        buttons.append([_button("🗑 Annuler la tâche", nonce, "cancel")])
    else:
        buttons.append([_button("🔁 Relancer", nonce, "relaunch")])
    buttons.append([_button("⬅️ Retour à la liste", nonce, "back")])
    await _render(message, task_summary(row, attempts), InlineKeyboardMarkup(inline_keyboard=buttons), edit=edit)


async def _error(message, state, exc, *, edit=True):
    if isinstance(exc, tasks.Unauthorized):
        await state.clear()
        _clear_timeout(message.chat.id)
        return
    if isinstance(exc, tasks.Conflict):
        text = "⚠️ Cette tâche a changé entre-temps. Actualisez-la depuis /taches."
    elif isinstance(exc, (tasks.IllegalTransition, tasks.DeadlineElapsed, tasks.Missing)):
        text = "⚠️ Cette action n'est plus disponible ou la durée est écoulée. Rouvrez /taches."
    elif isinstance(exc, tasks.Duplicate):
        text = "ℹ️ Cette demande a déjà été enregistrée. Consultez /taches."
    else:
        text = "❌ Paramètres invalides ou non autorisés, ou dates/classes devenues indisponibles. Rouvrez /taches."
    await state.clear()
    _clear_timeout(message.chat.id)
    await _render(message, text, edit=edit)


async def _selected(state, owner):
    data = await state.get_data()
    row = await tasks.get(owner, owner, data["task_selected"])
    if row["revision"] != data["task_revision"]:
        raise tasks.Conflict()
    return row


async def _input_prompt(callback, state, field):
    prompts = {
        "price": "Envoyez le prix maximum en DZD (ex. 90000 ou 90000.50).",
        "interval": "Envoyez l'intervalle en secondes (ex. 60). L'échéance reste inchangée.",
        "time": "Envoyez la plage de départ au format HH:MM-HH:MM (ex. 08:00-20:00).",
        "extend": "Envoyez la durée supplémentaire au format DD:HH:MM:SS (ex. 01:00:00:00).",
    }
    nonce = await _screen(state, FormTasks.input, task_field=field, task_prompt=None, task_actions=["back"])
    _timeout(callback.message.chat.id, state)
    await callback.message.edit_text(prompts[field], parse_mode=None,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[_button("⬅️ Retour", nonce, "back")]]))
    prompt = await callback.message.answer(PROMPT_PREFIX + "\n" + prompts[field] + "\n/annuler pour abandonner.",
                                            reply_markup=ForceReply(), parse_mode=None)
    await state.update_data(task_prompt=prompt.message_id)


async def obsolete_prompt_reply(message, bot_id, state):
    """Do not reinterpret replies to old task-input prompts in other workflows."""
    reply = getattr(message, "reply_to_message", None)
    if (getattr(getattr(reply, "from_user", None), "id", None) != bot_id
            or not (getattr(reply, "text", None) or "").startswith(PROMPT_PREFIX)):
        return None
    if state is None:
        return True
    async with profile_sessions.lock_for(state.key.user_id, state.key.chat_id):
        data = await state.get_data()
        return (await state.get_state() != FormTasks.input.state
                or data.get("task_prompt") != getattr(reply, "message_id", None))


@router.callback_query(F.data.startswith("tm:"))
async def task_callback(callback: types.CallbackQuery, state):
    owner = callback.from_user.id
    async with profile_sessions.lock_for(owner, callback.message.chat.id):
        data = await state.get_data()
        current = await state.get_state()
        match = re.fullmatch(r"tm:([0-9a-f]{16}):([a-z0-9]{1,12})", callback.data or "")
        if (not match or data.get("task_owner") != owner or data.get("task_nonce") != match.group(1)
                or match.group(2) not in data.get("task_actions", [])):
            await callback.answer("Bouton expiré.")
            return
        await callback.answer()
        _timeout(callback.message.chat.id, state)
        action = match.group(2)
        try:
            if current == FormTasks.listing.state:
                if action == "home":
                    await state.clear()
                    _clear_timeout(callback.message.chat.id)
                    await callback.message.edit_text("✈️ VOLZ BOT\n\nChoisissez une action :",
                                                     reply_markup=main_menu(), parse_mode=None)
                elif action in ("active", "paused", "history"):
                    await state.update_data(task_group=action, task_page=0)
                    await _list(callback.message, state, owner)
                elif action in ("prev", "next"):
                    await state.update_data(task_page=data.get("task_page", 0) + (1 if action == "next" else -1))
                    await _list(callback.message, state, owner)
                elif action == "refresh":
                    await _list(callback.message, state, owner)
                elif action in (f"o{i}" for i in range(len(data.get("task_refs", [])))):
                    await _details(callback.message, state, owner, data["task_refs"][int(action[1:])])
                return
            if current not in (FormTasks.details.state, FormTasks.input.state, FormTasks.confirmation.state):
                return
            task_id = data.get("task_selected")
            if action == "back":
                if current == FormTasks.details.state:
                    await _list(callback.message, state, owner)
                else:
                    await _details(callback.message, state, owner, task_id)
                return
            if current == FormTasks.details.state and action == "refresh":
                await _details(callback.message, state, owner, task_id)
                return
            if current == FormTasks.details.state and action in ("pause", "resume"):
                row = await _selected(state, owner)
                target = "PAUSED" if action == "pause" else "RUNNING"
                executor = _executor() if target == "RUNNING" else None
                if target == "RUNNING" and executor is None:
                    await callback.message.edit_text("❌ Le service de surveillance est indisponible. Rouvrez /taches.",
                                                     parse_mode=None)
                    await state.clear()
                    return
                await tasks.transition(owner, owner, task_id, row["revision"], target)
                if target == "RUNNING":
                    executor.spawn(task_id, owner)
                await _details(callback.message, state, owner, task_id)
                return
            if current == FormTasks.details.state and action in ("edit", "extend", "cancel", "relaunch"):
                row = await _selected(state, owner)
                if action in ("edit", "extend") and row["status"] not in EDITABLE:
                    raise tasks.IllegalTransition()
                if action == "cancel" and row["status"] in tasks.TERMINAL:
                    raise tasks.IllegalTransition()
                if action == "relaunch" and row["status"] not in tasks.TERMINAL:
                    raise tasks.IllegalTransition()
                if action == "extend":
                    await _input_prompt(callback, state, "extend")
                elif action == "edit":
                    nonce = await _screen(state, FormTasks.details,
                                          task_actions=["price", "interval", "time", "backdetail"])
                    buttons = [[_button("💰 Prix maximum", nonce, "price")],
                               [_button("🔁 Intervalle", nonce, "interval")],
                               [_button("🕓 Horaires de départ", nonce, "time")],
                               [_button("⬅️ Retour", nonce, "backdetail")]]
                    await callback.message.edit_text("✏️ Quel paramètre modifier ?",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons), parse_mode=None)
                else:
                    nonce = await _screen(state, FormTasks.confirmation, task_operation=action,
                                          task_actions=["yes", "back"])
                    title = ("🗑 Confirmer l'annulation définitive ? L'historique sera conservé."
                             if action == "cancel" else
                             "🔁 Confirmer la relance ? Une nouvelle tâche liée démarrera avec une durée neuve.")
                    buttons = [[_button("✅ Confirmer", nonce, "yes")],
                               [_button("⬅️ Retour sans confirmer", nonce, "back")]]
                    await callback.message.edit_text(title,
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons), parse_mode=None)
                return
            if current == FormTasks.details.state and action == "backdetail":
                await _details(callback.message, state, owner, task_id)
                return
            if current == FormTasks.details.state and action in ("price", "interval", "time"):
                row = await _selected(state, owner)
                if row["status"] not in EDITABLE:
                    raise tasks.IllegalTransition()
                await _input_prompt(callback, state, action)
                return
            if current == FormTasks.confirmation.state and action == "yes":
                operation = data.get("task_operation")
                if operation == "cancel":
                    await tasks.transition(owner, owner, task_id, data["task_revision"],
                                           "CANCELLED", reason="User cancelled")
                    await _details(callback.message, state, owner, task_id)
                elif operation == "extend":
                    await tasks.extend(owner, owner, task_id, data["task_revision"], data["task_additional"])
                    await _details(callback.message, state, owner, task_id)
                elif operation == "relaunch":
                    executor = _executor()
                    if executor is None:
                        await callback.message.edit_text("❌ Le service de surveillance est indisponible. Rouvrez /taches.",
                                                         parse_mode=None)
                        await state.clear()
                        return
                    new_id = await tasks.relaunch(owner, owner, task_id,
                        request_key=f"telegram-relaunch:{match.group(1)}",
                        expected_revision=data["task_revision"], _launch=True)
                    executor.spawn(new_id, owner)
                    await _details(callback.message, state, owner, new_id)
        except tasks.TaskError as exc:
            await _error(callback.message, state, exc)


@router.message(FormTasks.input)
async def task_input(message: types.Message, state):
    owner = message.from_user.id
    async with profile_sessions.lock_for(owner, message.chat.id):
        data = await state.get_data()
        reply = getattr(message, "reply_to_message", None)
        if (await state.get_state() != FormTasks.input.state or data.get("task_owner") != owner
                or not data.get("task_prompt") or getattr(reply, "message_id", None) != data["task_prompt"]
                or getattr(getattr(reply, "from_user", None), "id", None) != message.bot.id):
            return
        _timeout(message.chat.id, state)
        raw = (message.text or "").strip()
        field = data.get("task_field")
        try:
            if field == "extend":
                if not re.fullmatch(r"[0-9]{2,19}:[0-9]{2}:[0-9]{2}:[0-9]{2}", raw):
                    raise ValueError
                value = tasks.parse_duration(raw, 1)
            elif field == "price":
                if not re.fullmatch(r"[0-9]{1,19}(?:\.[0-9]{1,6})?", raw):
                    raise ValueError
                value = float(raw)
            elif field == "interval":
                if not re.fullmatch(r"[0-9]{1,19}", raw):
                    raise ValueError
                value = int(raw)
            elif field == "time":
                found = re.fullmatch(r"\[?([0-9]{2}:[0-9]{2})-([0-9]{2}:[0-9]{2})\]?", raw)
                if not found or raw.startswith("[") != raw.endswith("]"):
                    raise ValueError
                value = (found[1], found[2])
            else:
                return
        except (ValueError, tasks.Invalid):
            await message.answer("❌ Format invalide. Répondez de nouveau au même message.", parse_mode=None)
            return
        try:
            row = await _selected(state, owner)
            if field == "extend":
                if row["status"] not in EDITABLE:
                    raise tasks.IllegalTransition()
                deadline = row["monitoring_deadline"]
                try:
                    proposed = (datetime.fromisoformat(deadline) + timedelta(seconds=value)).isoformat() if deadline else None
                except OverflowError:
                    raise tasks.Invalid("Deadline overflow") from None
                left = remaining(row)
                nonce = await _screen(state, FormTasks.confirmation, task_operation="extend",
                                      task_additional=value, task_prompt=None, task_actions=["yes", "back"])
                _timeout(message.chat.id, state)
                text = ("⏳ CONFIRMER LA PROLONGATION\n\n"
                        f"Durée restante : {duration(left) if left is not None else duration(row['duration_seconds']) + ' (non commencée)'}\n"
                        f"Durée supplémentaire : {duration(value)}\n"
                        f"Échéance actuelle : {timestamp(deadline)}\n"
                        f"Nouvelle échéance proposée : {timestamp(proposed) if proposed else 'Non fixée avant le premier cycle'}\n\n"
                        "Les autorisations seront vérifiées à la confirmation.")
                buttons = [[_button("✅ Confirmer", nonce, "yes")],
                           [_button("⬅️ Retour sans confirmer", nonce, "back")]]
                await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons), parse_mode=None)
            else:
                kwargs = {"max_price": value} if field == "price" else (
                         {"interval_seconds": value} if field == "interval" else {"time_range": value})
                await tasks.update_controls(owner, owner, row["task_id"], row["revision"], **kwargs)
                await _details(message, state, owner, row["task_id"], edit=False)
        except tasks.TaskError as exc:
            await _error(message, state, exc, edit=False)
