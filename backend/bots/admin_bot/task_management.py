"""Administrator task dashboard and owner-bound, revision-fenced controls."""
import re
import secrets
from datetime import datetime, timedelta

from aiogram import F, Router, types
from aiogram.filters import Command, StateFilter
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import ForceReply

from backend.bots.admin_bot import bot as base, profile_name_sessions as names
from backend.bots.user_bot import bot as user_bot, task_management as view
from backend.services import dates, profiles, tasks, users

router = Router(name="administrator-tasks")
PAGE_SIZE = 5
PROMPT_PREFIX = "📝 Répondez à ce message pour la gestion administrateur des tâches."


class AdminTasks(StatesGroup):
    listing = State()
    filters = State()
    details = State()
    profiles = State()
    input = State()
    confirmation = State()
    notice = State()


def _executor():
    executor = user_bot.monitor_executor
    return executor if executor is not None and not executor.closed else None


async def _render(source, text, rows):
    if not names.authorized(source.from_user.id):
        return
    markup = base.keyboard(*rows)
    if isinstance(source, types.CallbackQuery):
        await source.message.edit_text(text[:4000], reply_markup=markup, parse_mode=None)
    else:
        await source.answer(text[:4000], reply_markup=markup, parse_mode=None)


async def _screen(state, name, actions, **data):
    nonce = secrets.token_hex(8)
    await state.update_data(at_nonce=nonce, at_actions=list(actions), **data)
    await state.set_state(name)
    return nonce


def _b(nonce, action):
    return f"at:{nonce}:{action}"


def _navigation(data):
    owner = data.get("at_scope")
    return [[("⬅️ Fiche utilisateur", f"user:{owner}")] if owner else
            [("📊 Tableau de bord", "dashboard")],
            [("🏠 Menu", "menu")]]


async def _list(source, state, actor):
    data = await state.get_data()
    owner = data.get("at_scope")
    entries = await tasks.admin_catalog(actor, owner=owner)
    target = await users.get_user(owner) if owner is not None else None
    can_create = bool(target and target["status"] == "AUTHORIZED")
    counts = {status: sum(row["status"] == status for row in entries) for status in tasks.STATES}
    status = data.get("at_filter")
    query = data.get("at_query")
    visible_entries = [row for row in entries if (not status or row["status"] == status)
                       and (not query or row["task_id"] == query)]
    page = min(max(data.get("at_page", 0), 0), max(0, (len(visible_entries) - 1) // PAGE_SIZE))
    visible = visible_entries[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    actions = ["filter", "search", "refresh"]
    actions.extend(f"o{i}" for i in range(len(visible)))
    if page:
        actions.append("prev")
    if (page + 1) * PAGE_SIZE < len(visible_entries):
        actions.append("next")
    if can_create:
        actions.append("new")
    nonce = await _screen(state, AdminTasks.listing, actions, at_page=page,
                          at_refs=[{"owner": row["owner_id"], "task": row["task_id"]} for row in visible])
    base.reset_timer(actor, state, source.bot)
    title = f"TÂCHES DE L'UTILISATEUR {owner}" if owner is not None else "GESTION GLOBALE DES TÂCHES"
    text = f"📋 {title}\n\nTotal : {len(entries)}\n"
    text += "\n".join(f"{view.LABELS[s]} : {counts[s]}" for s in tasks.STATES)
    text += f"\n\nFiltre : {view.LABELS.get(status, 'Tous')}"
    if query:
        text += f"\nIdentifiant recherché : {query}"
    text += f"\nPage {page + 1}/{max(1, (len(visible_entries) + PAGE_SIZE - 1) // PAGE_SIZE)}\n\n"
    text += ("\n".join(f"• {row['task_id'][:8]} · {str(row['profile_code'])[:35]} · "
                       f"{view.LABELS[row['status']]} · {row['owner_id']}" for row in visible)
             if visible else "Aucune tâche sur cette page.")
    rows = [[(f"📄 {row['task_id'][:8]} · {str(row['profile_code'])[:20]} · {row['owner_id']}",
              _b(nonce, f"o{i}"))] for i, row in enumerate(visible)]
    nav = []
    if page:
        nav.append(("⬅️ Préc.", _b(nonce, "prev")))
    if (page + 1) * PAGE_SIZE < len(visible_entries):
        nav.append(("Suiv. ➡️", _b(nonce, "next")))
    if nav:
        rows.append(nav)
    rows.extend([[("🔎 Filtrer", _b(nonce, "filter")), ("🔍 Identifiant", _b(nonce, "search"))],
                 [("🔄 Actualiser", _b(nonce, "refresh"))]])
    if can_create:
        rows.append([("➕ Créer une surveillance", _b(nonce, "new"))])
    rows.extend(_navigation(data))
    await _render(source, text, rows)


async def _filters(source, state, actor):
    actions = ["all", "list"] + [f"s{i}" for i in range(len(tasks.STATES))]
    nonce = await _screen(state, AdminTasks.filters, actions)
    base.reset_timer(actor, state, source.bot)
    rows = [[("Tous les statuts", _b(nonce, "all"))]]
    for i in range(0, len(tasks.STATES), 2):
        rows.append([(view.LABELS[status], _b(nonce, f"s{index}"))
                     for index, status in enumerate(tasks.STATES) if i <= index < i + 2])
    rows.append([("⬅️ Retour", _b(nonce, "list"))])
    await _render(source, "🔎 Filtrer les tâches par statut :", rows)


async def _profiles(source, state, actor, owner, page=0):
    entries = await profiles.list_active(actor, owner, as_admin=True)
    entries = [item for item in entries if not item["invalid"]]
    page = min(max(0, page), max(0, (len(entries) - 1) // PAGE_SIZE))
    visible = entries[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    actions = ["list"] + [f"p{i}" for i in range(len(visible))]
    if page:
        actions.append("prev")
    if (page + 1) * PAGE_SIZE < len(entries):
        actions.append("next")
    nonce = await _screen(state, AdminTasks.profiles, actions, at_profile_page=page,
        at_profile_refs=[{"name": p["name"], "revision": p["revision"]} for p in visible])
    base.reset_timer(actor, state, source.bot)
    text = (f"📂 PROFILS ACTIFS DE L'UTILISATEUR {owner}\n"
            f"Page {page + 1}/{max(1, (len(entries) + PAGE_SIZE - 1) // PAGE_SIZE)}\n\n"
            + ("\n".join(f"• {str(p['name'])[:80]}" for p in visible) if visible else "Aucun profil éligible."))
    rows = [[(f"📄 {str(p['name'])[:40]}", _b(nonce, f"p{i}"))] for i, p in enumerate(visible)]
    nav = []
    if page:
        nav.append(("⬅️ Préc.", _b(nonce, "prev")))
    if (page + 1) * PAGE_SIZE < len(entries):
        nav.append(("Suiv. ➡️", _b(nonce, "next")))
    if nav:
        rows.append(nav)
    rows.append([("⬅️ Retour aux tâches", _b(nonce, "list"))])
    await _render(source, text, rows)


async def _details(source, state, actor, owner, task_id):
    row = await tasks.admin_get(actor, owner, task_id)
    if (row["status"] in ("RUNNING", "PAUSED", "QUEUED") and row["monitoring_deadline"]
            and row["monitoring_deadline"] <= tasks._stamp(tasks.utc_now())):
        await tasks.expire_due(task_id=task_id)
        row = await tasks.admin_get(actor, owner, task_id)
    user = await users.get_user(owner)
    if not user:
        raise tasks.Missing()
    attempts = await tasks.admin_attempts(actor, owner, task_id) if row["status"] == "FOUND" else ()
    actions = ["refresh", "list"]
    buttons = []
    if user["status"] == "AUTHORIZED":
        if row["status"] in ("RUNNING", "QUEUED"):
            actions.append("pause")
            buttons.append([("⏸ Mettre en pause", "pause")])
        elif row["status"] in ("PAUSED", "CREATED"):
            actions.append("resume")
            buttons.append([("▶️ Reprendre" if row["status"] == "PAUSED" else "▶️ Démarrer", "resume")])
        if row["status"] in view.EDITABLE:
            actions.extend(("edit", "extend"))
            buttons.append([("✏️ Modifier", "edit"), ("⏳ Prolonger", "extend")])
        if row["status"] in tasks.TERMINAL:
            actions.append("relaunch")
            buttons.append([("🔁 Relancer", "relaunch")])
        else:
            actions.append("cancel")
            buttons.append([("🗑 Annuler la tâche", "cancel")])
    nonce = await _screen(state, AdminTasks.details, actions, at_owner=owner,
                          at_task=task_id, at_revision=row["revision"])
    base.reset_timer(actor, state, source.bot)
    identity = str(user.get("full_name") or user.get("first_name") or "Non renseigné")[:100]
    text = (f"👤 Propriétaire : {identity} — {owner}\n"
            f"🔐 Compte : {base.STATUS_LABELS.get(user['status'], user['status'])}\n\n"
            + view.task_summary(row, attempts))
    rows = [[(label, _b(nonce, action)) for label, action in group] for group in buttons]
    rows.extend([[("🔄 Actualiser", _b(nonce, "refresh"))],
                 [("⬅️ Retour à la liste", _b(nonce, "list"))]])
    await _render(source, text, rows)


async def _selected(state, actor):
    data = await state.get_data()
    row = await tasks.admin_get(actor, data["at_owner"], data["at_task"])
    if row["revision"] != data["at_revision"]:
        raise tasks.Conflict()
    return row


async def _prompt(callback, state, actor, field):
    labels = {
        "search": "Identifiant complet de la tâche (32 caractères hexadécimaux).",
        "create": "Durée(intervalle)-prix-[début-fin], par exemple 2880(60)-90000-[08:00-20:00] "
                  "ou 02:00:00:00(60)-90000-[08:00-20:00]. Le nombre théorique ne limite pas les cycles réels.",
        "price": "Nouveau prix maximum en DZD (ex. 90000.50).",
        "interval": "Nouvel intervalle en secondes (ex. 60). L'échéance reste inchangée.",
        "time": "Nouvelle plage de départ HH:MM-HH:MM (ex. 08:00-20:00).",
        "extend": "Durée supplémentaire DD:HH:MM:SS (ex. 00:01:00:00).",
    }
    nonce = await _screen(state, AdminTasks.input, ["back"], at_field=field, at_prompt=None)
    base.reset_timer(actor, state, callback.bot)
    if not names.authorized(actor):
        await state.clear()
        base.cancel_timer(actor)
        return
    await callback.message.edit_text(labels[field],
        reply_markup=base.keyboard([("⬅️ Retour", _b(nonce, "back"))]), parse_mode=None)
    prompt = await callback.message.answer(PROMPT_PREFIX + "\n" + labels[field] + "\n/annuler pour abandonner.",
                                            reply_markup=ForceReply(), parse_mode=None)
    await state.update_data(at_prompt=prompt.message_id)


async def obsolete_reply(message, actor, bot_id, state):
    reply = getattr(message, "reply_to_message", None)
    if (getattr(getattr(reply, "from_user", None), "id", None) != bot_id
            or not (getattr(reply, "text", None) or "").startswith(PROMPT_PREFIX)):
        return None
    if state is None:
        return True
    async with names.lock_for(actor):
        data = await state.get_data()
        return (await state.get_state() != AdminTasks.input.state or data.get("at_actor") != actor
                or data.get("at_prompt") != getattr(reply, "message_id", None))


async def _error(source, state, actor, exc):
    if not names.authorized(actor):
        await state.clear()
        base.cancel_timer(actor)
        return
    if isinstance(exc, (tasks.Conflict, profiles.Conflict)):
        text = "⚠️ La tâche ou le profil a changé entre-temps. Actualisez avant de continuer."
    elif isinstance(exc, (tasks.Unauthorized, profiles.Unauthorized)):
        text = "❌ L'utilisateur cible n'est plus autorisé, ou l'accès administrateur a été révoqué."
    elif isinstance(exc, (tasks.IllegalTransition, tasks.DeadlineElapsed, tasks.Missing,
                          profiles.Missing, profiles.Expired)):
        text = "⚠️ La tâche ou le profil est expiré, modifié ou indisponible."
    elif isinstance(exc, tasks.Duplicate):
        text = "ℹ️ Cette demande a déjà été enregistrée."
    elif isinstance(exc, tasks.Invalid) and str(exc) == "Monitoring executor unavailable":
        text = "❌ Le service de surveillance est indisponible. Réessayez plus tard."
    else:
        text = "❌ Paramètres invalides ou non autorisés, ou dates/classes indisponibles."
    nonce = await _screen(state, AdminTasks.notice, ["list"])
    base.reset_timer(actor, state, source.bot)
    await _render(source, text, [[("⬅️ Retour aux tâches", _b(nonce, "list"))]])


async def _open(callback, state, owner):
    actor = callback.from_user.id
    nav = (await state.get_data()).get("nav")
    await base.clear_session(actor, state)
    await state.set_data({"at_actor": actor, "at_scope": owner, "at_filter": None,
                          "at_query": None, "at_page": 0, "nav": nav})
    try:
        await _list(callback, state, actor)
    except tasks.TaskError as exc:
        await _error(callback, state, actor, exc)


@router.callback_query(F.data == "admin_tasks")
async def open_global(callback: types.CallbackQuery, state):
    await callback.answer()
    await _open(callback, state, None)


@router.callback_query(F.data.startswith("atopen:"))
async def open_owner(callback: types.CallbackQuery, state):
    actor = callback.from_user.id
    data = await state.get_data()
    nonce = callback.data.removeprefix("atopen:")
    owner = data.get("at_target")
    if (not names.authorized(actor) or not re.fullmatch(r"[0-9a-f]{16}", nonce)
            or nonce != data.get("at_open_nonce") or not isinstance(owner, int)):
        await callback.answer("Bouton expiré.")
        return
    await callback.answer()
    await _open(callback, state, owner)


@router.message(Command("annuler"), StateFilter(*[state for state in AdminTasks]))
async def cancel_message(message: types.Message, state):
    actor = message.from_user.id
    async with names.lock_for(actor):
        if (await state.get_data()).get("at_actor") != actor:
            return
        base.cancel_timer(actor)
        await state.clear()
        await message.answer("❌ Opération annulée.", reply_markup=base.MENU, parse_mode=None)


@router.callback_query(F.data.startswith("at:"))
async def action(callback: types.CallbackQuery, state):
    actor = callback.from_user.id
    async with names.lock_for(actor):
        data = await state.get_data()
        current = await state.get_state()
        match = re.fullmatch(r"at:([0-9a-f]{16}):([a-z0-9]{1,12})", callback.data or "")
        if (not match or not names.authorized(actor) or data.get("at_actor") != actor
                or match.group(1) != data.get("at_nonce") or match.group(2) not in data.get("at_actions", [])):
            await callback.answer("Bouton expiré.")
            return
        await callback.answer()
        base.reset_timer(actor, state, callback.bot)
        cmd = match.group(2)
        try:
            if cmd == "list":
                await _list(callback, state, actor)
                return
            if current == AdminTasks.listing.state:
                if cmd in ("prev", "next"):
                    await state.update_data(at_page=data.get("at_page", 0) + (1 if cmd == "next" else -1))
                    await _list(callback, state, actor)
                elif cmd == "refresh":
                    await _list(callback, state, actor)
                elif cmd == "filter":
                    await _filters(callback, state, actor)
                elif cmd == "search":
                    await _prompt(callback, state, actor, "search")
                elif cmd == "new" and data.get("at_scope") is not None:
                    await _profiles(callback, state, actor, data["at_scope"])
                elif cmd.startswith("o") and cmd[1:].isdigit():
                    ref = data["at_refs"][int(cmd[1:])]
                    await _details(callback, state, actor, ref["owner"], ref["task"])
                return
            if current == AdminTasks.filters.state:
                selected = None if cmd == "all" else tasks.STATES[int(cmd[1:])]
                await state.update_data(at_filter=selected, at_query=None, at_page=0)
                await _list(callback, state, actor)
                return
            if current == AdminTasks.profiles.state:
                if cmd in ("prev", "next"):
                    await _profiles(callback, state, actor, data["at_scope"],
                                    data.get("at_profile_page", 0) + (1 if cmd == "next" else -1))
                elif cmd.startswith("p") and cmd[1:].isdigit():
                    ref = data["at_profile_refs"][int(cmd[1:])]
                    profile = await profiles.get(actor, data["at_scope"], ref["name"], as_admin=True)
                    if profile["revision"] != ref["revision"]:
                        raise profiles.Conflict()
                    await state.update_data(at_profile=ref)
                    await _prompt(callback, state, actor, "create")
                return
            if current == AdminTasks.input.state and cmd == "back":
                if data.get("at_field") == "search":
                    await _list(callback, state, actor)
                elif data.get("at_field") == "create":
                    await _profiles(callback, state, actor, data["at_scope"], data.get("at_profile_page", 0))
                else:
                    await _details(callback, state, actor, data["at_owner"], data["at_task"])
                return
            if current == AdminTasks.details.state:
                owner, task_id = data["at_owner"], data["at_task"]
                if cmd == "refresh" or cmd == "backdetail":
                    await _details(callback, state, actor, owner, task_id)
                elif cmd in ("pause", "resume"):
                    row = await _selected(state, actor)
                    executor = _executor() if cmd == "resume" else None
                    if cmd == "resume" and executor is None:
                        raise tasks.Invalid("Monitoring executor unavailable")
                    await tasks.transition(actor, owner, task_id, row["revision"],
                                           "PAUSED" if cmd == "pause" else "RUNNING", as_admin=True)
                    if executor:
                        executor.spawn(task_id, owner)
                    await _details(callback, state, actor, owner, task_id)
                elif cmd in ("edit", "extend", "cancel", "relaunch"):
                    row = await _selected(state, actor)
                    if cmd == "edit":
                        nonce = await _screen(state, AdminTasks.details, ["price", "interval", "time", "backdetail"])
                        await _render(callback, f"✏️ Modifier la tâche {task_id}\nUtilisateur : {owner}",
                            [[("💰 Prix maximum", _b(nonce, "price"))],
                             [("🔁 Intervalle", _b(nonce, "interval"))],
                             [("🕓 Horaires", _b(nonce, "time"))],
                             [("⬅️ Retour", _b(nonce, "backdetail"))]])
                    elif cmd == "extend":
                        await _prompt(callback, state, actor, "extend")
                    else:
                        nonce = await _screen(state, AdminTasks.confirmation, ["yes", "back"],
                                              at_operation=cmd)
                        title = ("🗑 Confirmer l'annulation définitive ? L'historique sera conservé."
                                 if cmd == "cancel" else
                                 "🔁 Confirmer la relance ? Une nouvelle tâche liée aura une durée neuve.")
                        await _render(callback, f"{title}\n\nTâche : {task_id}\nUtilisateur : {owner}",
                            [[("✅ Confirmer", _b(nonce, "yes"))], [("⬅️ Retour sans confirmer", _b(nonce, "back"))]])
                elif cmd in ("price", "interval", "time"):
                    await _selected(state, actor)
                    await _prompt(callback, state, actor, cmd)
                return
            if current == AdminTasks.confirmation.state:
                if cmd == "back":
                    if data.get("at_operation") == "create":
                        await _profiles(callback, state, actor, data["at_scope"], data.get("at_profile_page", 0))
                    else:
                        await _details(callback, state, actor, data["at_owner"], data["at_task"])
                    return
                if cmd == "yes":
                    operation = data["at_operation"]
                    if operation == "create":
                        executor = _executor()
                        if executor is None:
                            raise tasks.Invalid("Monitoring executor unavailable")
                        params = data["at_params"]
                        owner = data["at_scope"]
                        task_id = await tasks.create_from_profile(actor, owner, data["at_profile"]["name"],
                            request_key=f"admin-create:{match.group(1)}", duration_seconds=params["duration"],
                            interval_seconds=params["interval"], max_price=params["price"],
                            time_range=params["time"], expected_profile_revision=data["at_profile"]["revision"],
                            as_admin=True, _launch=True)
                        executor.spawn(task_id, owner)
                    else:
                        owner, task_id, revision = data["at_owner"], data["at_task"], data["at_revision"]
                        if operation == "cancel":
                            await tasks.transition(actor, owner, task_id, revision, "CANCELLED",
                                                   reason="Cancelled by administrator", as_admin=True)
                        elif operation == "relaunch":
                            executor = _executor()
                            if executor is None:
                                raise tasks.Invalid("Monitoring executor unavailable")
                            task_id = await tasks.relaunch(actor, owner, task_id,
                                request_key=f"admin-relaunch:{match.group(1)}", as_admin=True,
                                expected_revision=revision, _launch=True)
                            executor.spawn(task_id, owner)
                        elif operation == "extend":
                            await tasks.extend(actor, owner, task_id, revision, data["at_value"], as_admin=True)
                        elif operation in ("price", "interval", "time"):
                            key = {"price": "max_price", "interval": "interval_seconds", "time": "time_range"}[operation]
                            await tasks.update_controls(actor, owner, task_id, revision,
                                                        as_admin=True, **{key: data["at_value"]})
                    await _details(callback, state, actor, owner, task_id)
        except (tasks.TaskError, profiles.ProfileError, dates.DateError) as exc:
            await _error(callback, state, actor, exc)


@router.message(AdminTasks.input, ~Command("annuler"))
async def input_value(message: types.Message, state):
    actor = message.from_user.id
    async with names.lock_for(actor):
        data = await state.get_data()
        reply = getattr(message, "reply_to_message", None)
        if (not names.authorized(actor) or data.get("at_actor") != actor
                or await state.get_state() != AdminTasks.input.state or not data.get("at_prompt")
                or getattr(reply, "message_id", None) != data["at_prompt"]
                or getattr(getattr(reply, "from_user", None), "id", None) != message.bot.id):
            return
        base.reset_timer(actor, state, message.bot)
        field, raw = data.get("at_field"), (message.text or "").strip()
        try:
            if field == "search":
                if not re.fullmatch(r"[0-9a-f]{32}", raw):
                    raise ValueError
                await state.update_data(at_query=raw, at_filter=None, at_page=0)
                await _list(message, state, actor)
                return
            if field == "create":
                match = user_bot.MONITORING_PARAMS_REGEX.fullmatch(raw)
                if not match:
                    raise ValueError
                interval = int(match[2])
                value = {"duration": tasks.parse_duration(match[1], interval), "interval": interval,
                         "price": float(match[3]), "time": (match[4], match[5])}
                ref, owner = data["at_profile"], data["at_scope"]
                profile = await profiles.get(actor, owner, ref["name"], as_admin=True)
                if profile["revision"] != ref["revision"]:
                    raise profiles.Conflict()
                text = (f"➕ CONFIRMER LA SURVEILLANCE\n👤 Utilisateur : {owner}\n\n"
                        f"Durée : {view.duration(value['duration'])}\nIntervalle : {interval} secondes\n"
                        f"Prix maximum : {value['price']:g} DZD\n"
                        f"Départ : {value['time'][0]}–{value['time'][1]}\n"
                        "Le décompte commencera au premier appel ; les cycles sont informatifs.\n\n"
                        f"{user_bot.profile_summary(profile)}")
                await state.update_data(at_params=value)
            else:
                row = await _selected(state, actor)
                if field == "extend":
                    if not re.fullmatch(r"[0-9]{2,19}:[0-9]{2}:[0-9]{2}:[0-9]{2}", raw):
                        raise ValueError
                    value = tasks.parse_duration(raw, 1)
                    deadline = row["monitoring_deadline"]
                    try:
                        proposed = (datetime.fromisoformat(deadline) + timedelta(seconds=value)).isoformat() if deadline else None
                    except OverflowError:
                        raise tasks.Invalid("Deadline overflow") from None
                    left = view.remaining(row)
                    text = (f"⏳ CONFIRMER LA PROLONGATION\nTâche : {row['task_id']}\nUtilisateur : {row['owner_id']}\n"
                            f"Durée restante : {view.duration(left) if left is not None else view.duration(row['duration_seconds']) + ' (non commencée)'}\n"
                            f"Durée supplémentaire : {view.duration(value)}\n"
                            f"Échéance actuelle : {view.timestamp(deadline)}\n"
                            f"Échéance proposée : {view.timestamp(proposed) if proposed else 'Non fixée avant le premier cycle'}")
                else:
                    if field == "price" and re.fullmatch(r"[0-9]{1,19}(?:\.[0-9]{1,6})?", raw):
                        value, old, label = float(raw), f"{row['max_price']:g} DZD", "Prix maximum"
                        new = f"{value:g} DZD"
                    elif field == "interval" and re.fullmatch(r"[0-9]{1,19}", raw):
                        value, old, label = int(raw), f"{row['interval_seconds']} secondes", "Intervalle"
                        new = f"{value} secondes"
                    elif field == "time":
                        match = re.fullmatch(r"\[?([0-9]{2}:[0-9]{2})-([0-9]{2}:[0-9]{2})\]?", raw)
                        if not match or raw.startswith("[") != raw.endswith("]"):
                            raise ValueError
                        value, old, label = (match[1], match[2]), f"{row['time_start']}–{row['time_end']}", "Départ"
                        new = f"{value[0]}–{value[1]}"
                    else:
                        raise ValueError
                    text = (f"✏️ CONFIRMER LA MODIFICATION\nTâche : {row['task_id']}\nUtilisateur : {row['owner_id']}\n"
                            f"{label} actuel : {old}\nValeur proposée : {new}\n"
                            "L'échéance et les autres paramètres sont conservés.")
                await state.update_data(at_value=value)
            nonce = await _screen(state, AdminTasks.confirmation, ["yes", "back"],
                                  at_operation=field, at_prompt=None)
            base.reset_timer(actor, state, message.bot)
            await _render(message, text + "\n\nLes autorisations seront vérifiées à la confirmation.",
                [[("✅ Confirmer", _b(nonce, "yes"))], [("⬅️ Retour sans confirmer", _b(nonce, "back"))]])
        except ValueError:
            await message.answer("❌ Format invalide. Répondez de nouveau au même message.", parse_mode=None)
        except (tasks.TaskError, profiles.ProfileError, dates.DateError) as exc:
            await _error(message, state, actor, exc)
