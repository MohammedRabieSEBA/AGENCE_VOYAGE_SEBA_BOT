"""Administrator directory, search and confirmed account changes."""
import secrets

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from backend.bots.admin_bot import bot as base
from backend.services import users

router = Router()
FILTERS = ("ALL", *users.STATUSES)
FIELDS = {
    "full_name": "Nom complet", "phone": "Téléphone", "description": "Description",
    "max_running": "Tâches simultanées", "max_days": "Jours par recherche",
    "max_queued": "Tâches en attente", "max_attempts": "Tentatives maximales",
    "min_interval": "Intervalle minimal (secondes)", "priority": "Priorité",
}
CHOICES = {
    "max_running": (1, 2, 3, 5, 10), "max_days": tuple(range(1, 8)),
    "max_queued": (0, 5, 10, 20), "max_attempts": (10, 50, 100, 200),
    "min_interval": (30, 60, 120, 300), "priority": (25, 50, 75, 100),
}


class Manage(StatesGroup):
    search = State()
    browse = State()
    input = State()
    confirm = State()


def display(value):
    text = str(value) if value is not None and value != "" else "Non renseigné"
    return text if len(text) <= 500 else text[:497] + "..."


def nav_button(data):
    nav = data.get("nav") or {}
    if nav.get("kind") == "search" and nav.get("key"):
        return f"results:{nav['key']}:{nav.get('page', 0)}"
    if nav.get("kind") == "directory":
        return f"directory:{nav.get('filter', 'ALL')}:{nav.get('page', 0)}"
    return "directory:ALL:0"


async def directory_page(callback, state, status, page, query=None, search_key=None):
    requested_page = page
    try:
        rows, total, page, pages = await users.list_users(None if status == "ALL" else status, page, query)
    except ValueError:
        await callback.answer("Page indisponible.")
        return
    nav = {"kind": "search" if query is not None else "directory", "filter": status, "page": page}
    if query is not None:
        nav.update(query=query, key=search_key)
        await state.set_state(Manage.browse)
        base.reset_timer(callback.from_user.id, state, callback.bot)
    await state.update_data(nav=nav)
    if page != requested_page:
        target = f"results:{search_key}:{page}" if query is not None else f"directory:{status}:{page}"
        await base.answer_callback(callback, "⚠️ Cette page n'est plus disponible.",
                                   base.keyboard([("📄 Voir la dernière page", target)], [("⬅️ Menu", "menu")]))
        return
    title = "RÉSULTATS DE RECHERCHE" if query is not None else f"UTILISATEURS — {base.STATUS_LABELS.get(status, 'Tous')}"
    lines = [f"👥 {title}", ""]
    buttons = []
    for index, row in enumerate(rows, start=page * 5 + 1):
        admin_name = row["full_name"]
        telegram_name = " ".join(x for x in (row["first_name"], row["last_name"]) if x)
        name = (admin_name or ("Telegram : " + telegram_name if telegram_name else "Nom non renseigné"))[:100]
        lines.append(f"{index}. {name}\n🆔 {row['telegram_id']}\n"
                     f"{base.STATUS_LABELS.get(row['status'], 'Inconnu')} | Priorité {base.PRIORITY_LABELS.get(row['priority'], 'Inconnue')}\n")
        buttons.append([(f"👤 {index}. {name[:32]}", f"user:{row['telegram_id']}")])
    if not rows:
        lines.append("Aucun utilisateur trouvé.\n")
    lines.append(f"Page {page + 1}/{pages}\nTotal : {total} utilisateurs")
    def page_callback(n):
        return f"results:{search_key}:{n}" if query is not None else f"directory:{status}:{n}"
    navigation = []
    if page > 0:
        navigation.append(("⬅️ Préc.", page_callback(page - 1)))
    if page + 1 < pages:
        navigation.append(("Suiv. ➡️", page_callback(page + 1)))
    if navigation:
        buttons.append(navigation)
    if query is None:
        buttons.append([("🔎 Changer le filtre", "filters")])
    else:
        buttons.append([("🔍 Nouvelle recherche", "search")])
    buttons.append([("⬅️ Menu", "menu")])
    if isinstance(callback, Message):
        await callback.answer("\n".join(lines), reply_markup=base.keyboard(*buttons), parse_mode=None)
    else:
        await base.answer_callback(callback, "\n".join(lines), base.keyboard(*buttons))


@router.callback_query(F.data == "filters")
async def filters(callback: CallbackQuery, state: FSMContext):
    await base.clear_session(callback.from_user.id, state)
    rows = [[(base.STATUS_LABELS.get(status, "Tous"), f"directory:{status}:0")] for status in FILTERS]
    rows.append([("⬅️ Menu", "menu")])
    await base.answer_callback(callback, "👥 UTILISATEURS\n\nChoisissez un statut :", base.keyboard(*rows))


@router.callback_query(F.data.startswith("directory:"))
async def directory(callback: CallbackQuery, state: FSMContext):
    parts = callback.data.split(":")
    if len(parts) != 3 or parts[1] not in FILTERS or not parts[2].isascii() or not parts[2].isdigit() or len(parts[2]) > 6:
        await callback.answer("Page indisponible.")
        return
    await base.clear_session(callback.from_user.id, state)
    await directory_page(callback, state, parts[1], int(parts[2]))


@router.callback_query(F.data == "search")
async def begin_search(callback: CallbackQuery, state: FSMContext):
    await base.clear_session(callback.from_user.id, state)
    await state.set_state(Manage.search)
    base.reset_timer(callback.from_user.id, state, callback.bot)
    await base.answer_callback(callback, "🔍 RECHERCHER UN UTILISATEUR\n\nEnvoyez un ID Telegram, un nom, un téléphone ou un username.",
                               base.keyboard([("❌ Annuler", "menu")]))


@router.message(Manage.search)
async def search_input(message: Message, state: FSMContext):
    query = (message.text or "").strip()
    if not query or len(query) > 100 or not query.lstrip("@"):
        await message.answer("❌ Recherche invalide. Saisissez de 1 à 100 caractères.", parse_mode=None)
        return
    key = secrets.token_hex(5)
    await state.update_data(nav={"kind": "search", "query": query, "key": key, "page": 0, "filter": "ALL"})
    await state.set_state(Manage.browse)
    base.reset_timer(message.from_user.id, state, message.bot)
    await directory_page(message, state, "ALL", 0, query, key)


@router.callback_query(F.data.startswith("results:"))
async def results(callback: CallbackQuery, state: FSMContext):
    parts = callback.data.split(":")
    data = await state.get_data()
    nav = data.get("nav") or {}
    if (len(parts) != 3 or nav.get("kind") != "search" or parts[1] != nav.get("key")
            or not parts[2].isascii() or not parts[2].isdigit() or len(parts[2]) > 6):
        await callback.answer("Recherche expirée.")
        return
    await directory_page(callback, state, "ALL", int(parts[2]), nav["query"], nav["key"])


async def show_user(callback, state, target):
    user = await users.get_user(target)
    if not user:
        await base.answer_callback(callback, "❌ Utilisateur introuvable.", base.keyboard([("⬅️ Retour", nav_button(await state.get_data()))]))
        return
    data = await state.get_data()
    profile_nonce = secrets.token_hex(6)
    task_nonce = secrets.token_hex(8)
    await state.update_data(ap_target=target, ap_open_nonce=profile_nonce,
                            at_target=target, at_open_nonce=task_nonce)
    if (data.get("nav") or {}).get("kind") == "search":
        base.reset_timer(callback.from_user.id, state, callback.bot)
    telegram_name = " ".join(x for x in (user["first_name"], user["last_name"]) if x)
    text = (f"👤 FICHE UTILISATEUR\n\nIDENTITÉ\nNom : {display(user['full_name'])}\n"
            f"Téléphone : {display(user['phone'])}\nDescription : {display(user['description'])}\n\n"
            f"TELEGRAM\nID : {user['telegram_id']}\nUsername : {display('@' + user['username'] if user['username'] else None)}\n"
            f"Nom Telegram : {display(telegram_name)}\n\nCOMPTE\nStatut : {base.STATUS_LABELS[user['status']]}\n"
            f"Priorité : {base.PRIORITY_LABELS[user['priority']]}\n\nPERMISSIONS\n"
            f"Tâches simultanées : {user['max_running']}\nJours par recherche : {user['max_days']}\n"
            f"Tâches en attente : {user['max_queued']}\nTentatives maximales : {user['max_attempts']}\n"
            f"Intervalle minimal : {user['min_interval']} secondes\n\nHISTORIQUE\n"
            f"Inscription : {user['created_at']}\nAutorisation : {display(user['approved_at'])}")
    await base.answer_callback(callback, text, base.keyboard(
        [("✏️ Modifier l'identité", f"section:{target}:identity")],
        [("⚙️ Modifier les permissions", f"section:{target}:permissions")],
        [("⭐ Modifier la priorité", f"edit:{target}:priority")],
        [("🔐 Gérer l'accès", f"section:{target}:access")],
        [("📂 Gérer les profils", f"apopen:{profile_nonce}")],
        [("📋 Gérer les tâches", f"atopen:{task_nonce}")],
        [("🔄 Actualiser", f"user:{target}"), ("⬅️ Retour", nav_button(data))]))


def parse_target(value, count):
    parts = value.split(":")
    if len(parts) != count or not parts[1].isascii() or not parts[1].isdigit() or len(parts[1]) > 19:
        raise ValueError
    target = int(parts[1])
    if target < 1 or target > 9223372036854775807:
        raise ValueError
    return target, parts


@router.callback_query(F.data.startswith("user:"))
async def user_details(callback: CallbackQuery, state: FSMContext):
    try:
        target, _ = parse_target(callback.data, 2)
    except ValueError:
        await callback.answer()
        return
    data = await state.get_data()
    nav = data.get("nav")
    await base.clear_session(callback.from_user.id, state)
    if nav:
        await state.update_data(nav=nav)
    await show_user(callback, state, target)


@router.callback_query(F.data.startswith("section:"))
async def section(callback: CallbackQuery, state: FSMContext):
    try:
        target, parts = parse_target(callback.data, 3)
    except ValueError:
        await callback.answer()
        return
    user = await users.get_user(target)
    if not user:
        await show_user(callback, state, target)
        return
    data = await state.get_data()
    nav = data.get("nav")
    await base.clear_session(callback.from_user.id, state)
    if nav:
        await state.update_data(nav=nav)
        if nav.get("kind") == "search":
            await state.set_state(Manage.browse)
            base.reset_timer(callback.from_user.id, state, callback.bot)
    kind = parts[2]
    if kind == "identity":
        fields = ("full_name", "phone", "description")
        text = "✏️ IDENTITÉ\n\nChoisissez un champ :"
        rows = [[(FIELDS[field], f"edit:{target}:{field}")] for field in fields]
    elif kind == "permissions":
        fields = ("max_running", "max_days", "max_queued", "max_attempts", "min_interval")
        text = "⚙️ PERMISSIONS\n\n" + "\n".join(f"{FIELDS[field]} : {user[field]}" for field in fields)
        rows = [[(FIELDS[field], f"edit:{target}:{field}")] for field in fields]
    elif kind == "access":
        status = user["status"]
        text = f"🔐 GESTION DE L'ACCÈS\n\nStatut actuel : {base.STATUS_LABELS[status]}"
        if status == "PENDING":
            rows = [[("✅ Autoriser", f"approval_user:{target}"), ("❌ Refuser", f"reject_user:{target}")]]
        elif status == "AUTHORIZED":
            rows = [[("⏸ Suspendre", f"status:{target}:SUSPENDED")], [("🚫 Révoquer", f"status:{target}:BANNED")]]
        elif status == "SUSPENDED":
            rows = [[("✅ Réactiver", f"status:{target}:AUTHORIZED")], [("🚫 Révoquer", f"status:{target}:BANNED")]]
        else:
            rows = [[("✅ Autoriser", f"reauthorize:{target}")]]
    else:
        await callback.answer()
        return
    rows.append([("⬅️ Retour", f"user:{target}")])
    await base.answer_callback(callback, text, base.keyboard(*rows))


async def begin_change(callback, state, target, field, proposed_status=None):
    user = await users.get_user(target)
    if not user:
        await show_user(callback, state, target)
        return
    data = await state.get_data()
    nav = data.get("nav")
    await base.clear_session(callback.from_user.id, state)
    nonce = secrets.token_hex(5)
    await state.set_data({"nav": nav, "target": target, "field": field, "nonce": nonce,
                          "snapshot": users.snapshot(user), "old": user[field] if field != "status" else user["status"]})
    base.reset_timer(callback.from_user.id, state, callback.bot)
    if field == "status":
        allowed = {"AUTHORIZED": ("SUSPENDED", "BANNED"), "SUSPENDED": ("AUTHORIZED", "BANNED")}
        if proposed_status not in allowed.get(user["status"], ()):
            await base.clear_session(callback.from_user.id, state)
            await show_user(callback, state, target)
            return
        await confirm_value(callback, state, proposed_status, True)
        return
    await state.set_state(Manage.input)
    rows = []
    if field in CHOICES:
        options = [(base.PRIORITY_LABELS[n] if field == "priority" else str(n), f"manage:{nonce}:v{n}") for n in CHOICES[field]]
        rows.extend([options[i:i + 3] for i in range(0, len(options), 3)])
        if field not in ("priority", "max_days"):
            rows.append([("✏️ Valeur personnalisée", f"manage:{nonce}:custom")])
    if field == "description":
        rows.append([("🗑 Effacer", f"manage:{nonce}:clear")])
    rows.append([("⬅️ Retour", f"user:{target}"), ("❌ Annuler", "menu")])
    await base.answer_callback(callback, f"✏️ {FIELDS[field].upper()}\n\nValeur actuelle : {display(user[field])}\n\nChoisissez ou envoyez la nouvelle valeur.",
                               base.keyboard(*rows))


@router.callback_query(F.data.startswith("edit:"))
async def edit_start(callback: CallbackQuery, state: FSMContext):
    try:
        target, parts = parse_target(callback.data, 3)
        if parts[2] not in FIELDS:
            raise ValueError
    except ValueError:
        await callback.answer()
        return
    await begin_change(callback, state, target, parts[2])


@router.callback_query(F.data.startswith("status:"))
async def status_start(callback: CallbackQuery, state: FSMContext):
    try:
        target, parts = parse_target(callback.data, 3)
    except ValueError:
        await callback.answer()
        return
    await begin_change(callback, state, target, "status", parts[2])


def validate_value(field, value, old_status):
    if field in users.IDENTITY_FIELDS:
        return users.validate_identity(field, value, required=old_status == "AUTHORIZED" and field != "description")
    if not isinstance(value, str) or not value.isascii() or not value.isdigit() or len(value) > 6:
        raise ValueError
    number = int(value)
    users.validate_permissions({field: number})
    return number


async def confirm_value(source, state, value, callback):
    data = await state.get_data()
    nonce = secrets.token_hex(5)
    await state.update_data(proposed=value, nonce=nonce)
    await state.set_state(Manage.confirm)
    field = data["field"]
    old = base.STATUS_LABELS.get(data["old"], data["old"]) if field == "status" else data["old"]
    new = base.STATUS_LABELS.get(value, value) if field == "status" else value
    if field == "priority":
        old, new = base.PRIORITY_LABELS.get(old, old), base.PRIORITY_LABELS.get(new, new)
    label = "Statut" if field == "status" else FIELDS[field]
    text = f"✅ CONFIRMATION\n\n{label}\nAvant : {display(old)}\nAprès : {display(new)}\n\nConfirmer cette modification ?"
    markup = base.keyboard([("✅ Confirmer", f"manage:{nonce}:confirm")],
                           [("⬅️ Retour", f"user:{data['target']}"), ("❌ Annuler", "menu")])
    if callback:
        await base.answer_callback(source, text, markup)
    else:
        await source.answer(text, reply_markup=markup, parse_mode=None)


@router.message(Manage.input)
async def input_value(message: Message, state: FSMContext):
    data = await state.get_data()
    try:
        if message.text is None:
            raise ValueError
        value = validate_value(data["field"], message.text, data["snapshot"]["status"])
    except (ValueError, KeyError, TypeError):
        await message.answer("❌ Valeur invalide. Veuillez réessayer.", parse_mode=None)
        return
    base.reset_timer(message.from_user.id, state, message.bot)
    await confirm_value(message, state, value, False)


@router.callback_query(F.data.startswith("manage:"))
async def manage_action(callback: CallbackQuery, state: FSMContext):
    parts = callback.data.split(":")
    data = await state.get_data()
    current = await state.get_state()
    if len(parts) != 3 or parts[1] != data.get("nonce") or current not in (Manage.input.state, Manage.confirm.state):
        await callback.answer("Opération expirée.")
        return
    action, field = parts[2], data.get("field")
    if current == Manage.input.state and action == "custom" and field in CHOICES and field not in ("priority", "max_days"):
        base.reset_timer(callback.from_user.id, state, callback.bot)
        await base.answer_callback(callback, "✏️ Envoyez la nouvelle valeur.",
                                   base.keyboard([("⬅️ Retour", f"user:{data['target']}"), ("❌ Annuler", "menu")]))
    elif current == Manage.input.state and (action == "clear" and field == "description" or action.startswith("v") and field in CHOICES):
        try:
            value = validate_value(field, None if action == "clear" else action[1:], data["snapshot"]["status"])
        except ValueError:
            await callback.answer("Valeur invalide.")
            return
        base.reset_timer(callback.from_user.id, state, callback.bot)
        await confirm_value(callback, state, value, True)
    elif current == Manage.confirm.state and action == "confirm":
        try:
            if field == "status":
                changed = await users.change_status(data["target"], callback.from_user.id, data["proposed"],
                                                    expected_status=data["old"], expected_snapshot=data["snapshot"])
            else:
                changed = await users.update_field(data["target"], callback.from_user.id, field, data["proposed"], data["snapshot"])
        except (ValueError, KeyError):
            await callback.answer("Valeur invalide.")
            return
        nav = data.get("nav")
        await base.clear_session(callback.from_user.id, state)
        if nav:
            await state.update_data(nav=nav)
        if not changed:
            await base.answer_callback(callback, "⚠️ Les données ont changé. Actualisez la fiche avant de réessayer.",
                                       base.keyboard([("🔄 Actualiser", f"user:{data['target']}")]))
        else:
            await show_user(callback, state, data["target"])
    else:
        await callback.answer()
