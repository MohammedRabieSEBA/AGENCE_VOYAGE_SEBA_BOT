"""Administrator interface for airport and cabin configuration."""
import io
import secrets

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from backend.bots.admin_bot import bot as base
from backend.services import airports, cabins

router = Router()
LABELS = {"ECONOMY": "Economy", "PREMIUM_ECONOMY": "Premium Economy",
          "BUSINESS": "Business", "FIRST": "First"}


class FlightConfig(StatesGroup):
    airport_input = State()
    search = State()
    upload = State()
    confirm = State()
    cabin = State()


def new_nonce():
    return secrets.token_hex(5)


def back_buttons(nonce):
    return base.keyboard([("⬅️ Retour", f"flightop:{nonce}:back"),
                          ("❌ Annuler", f"flightop:{nonce}:cancel")])


@router.callback_query(F.data == "flight_config")
async def config_menu(callback: CallbackQuery, state: FSMContext):
    await base.clear_session(callback.from_user.id, state)
    await base.answer_callback(callback, "✈️ CONFIGURATION DES VOLS\n\nChoisissez une rubrique :", base.keyboard(
        [("🏠 Aéroports nationaux", "airports:0")], [("💺 Classes de réservation", "cabin_menu")],
        [("⬅️ Retour", "menu")]))


async def airport_page(source, state, page, query=None, key=None):
    try:
        rows, total, actual, pages = await airports.list_airports(page, query)
    except ValueError:
        await source.answer("Recherche invalide.")
        return
    if page != actual:
        await base.answer_callback(source, "⚠️ Cette page n'est plus disponible.",
                                   base.keyboard([("⬅️ Retour", "airports:0")]))
        return
    if query is not None:
        await state.update_data(airport_query=query, airport_key=key)
        base.reset_timer(source.from_user.id, state, source.bot)
    lines = ["🏠 AÉROPORTS NATIONAUX",
             f"\n{'Résultats' if query is not None else 'Nombre de codes enregistrés'} : {total}\n"]
    buttons = []
    for row in rows:
        description = f"{row['code']} — {row['display_name']}" if row["display_name"] else row["code"]
        lines.append(description)
        buttons.append([(description[:60], f"airport:{row['id']}")])
    if not rows:
        lines.append("Aucun code. Ajoutez ou importez des aéroports pour configurer les vols nationaux." if query is None
                     else "Aucun résultat.")
    lines.append(f"\nPage {actual+1}/{pages}")
    navigation = []
    def page_button(number):
        return f"airportsearch:{key}:{number}" if query is not None else f"airports:{number}"
    if actual:
        navigation.append(("⬅️ Préc.", page_button(actual - 1)))
    if actual + 1 < pages:
        navigation.append(("Suiv. ➡️", page_button(actual + 1)))
    if navigation:
        buttons.append(navigation)
    buttons += [[("➕ Ajouter", "airport_add"), ("🔍 Rechercher", "airport_search")],
                [("📥 Importer TXT", "airport_import"), ("📤 Exporter TXT", "airport_export")],
                [("⬅️ Retour", "flight_config")]]
    if isinstance(source, Message):
        await source.answer("\n".join(lines), reply_markup=base.keyboard(*buttons), parse_mode=None)
    else:
        await base.answer_callback(source, "\n".join(lines), base.keyboard(*buttons))


@router.callback_query(F.data.startswith("airports:"))
async def airport_list(callback: CallbackQuery, state: FSMContext):
    parts = callback.data.split(":")
    if len(parts) != 2 or not parts[1].isascii() or not parts[1].isdigit() or len(parts[1]) > 6:
        await callback.answer("Page invalide.")
        return
    await base.clear_session(callback.from_user.id, state)
    await airport_page(callback, state, int(parts[1]))


@router.callback_query(F.data == "airport_search")
async def search_start(callback: CallbackQuery, state: FSMContext):
    await base.clear_session(callback.from_user.id, state)
    nonce = new_nonce()
    await state.set_data({"nonce": nonce})
    await state.set_state(FlightConfig.search)
    base.reset_timer(callback.from_user.id, state, callback.bot)
    await base.answer_callback(callback, "🔍 RECHERCHER\n\nEnvoyez un code ou un nom.", back_buttons(nonce))


@router.message(FlightConfig.search)
async def search_input(message: Message, state: FSMContext):
    query = (message.text or "").strip()
    if not query or len(query) > 120:
        await message.answer("❌ Recherche invalide.", parse_mode=None)
        return
    key = new_nonce()
    await airport_page(message, state, 0, query, key)


@router.callback_query(F.data.startswith("airportsearch:"))
async def search_page(callback: CallbackQuery, state: FSMContext):
    parts = callback.data.split(":")
    data = await state.get_data()
    if (len(parts) != 3 or parts[1] != data.get("airport_key") or not parts[2].isascii()
            or not parts[2].isdigit() or len(parts[2]) > 6):
        await callback.answer("Recherche expirée.")
        return
    await airport_page(callback, state, int(parts[2]), data["airport_query"], parts[1])


def airport_id(value):
    parts = value.split(":")
    if len(parts) != 2 or not parts[1].isascii() or not parts[1].isdigit() or len(parts[1]) > 18:
        raise ValueError
    return int(parts[1])


async def details(callback, state, record_id):
    record = await airports.get_airport(record_id)
    if not record:
        await base.answer_callback(callback, "❌ Code introuvable.", base.keyboard([("⬅️ Retour", "airports:0")]))
        return
    await base.answer_callback(callback,
        f"🏠 AÉROPORT NATIONAL\n\nCode : {record['code']}\nNom : {record['display_name'] or 'Non renseigné'}",
        base.keyboard([("✏️ Modifier", f"airport_edit:{record_id}"), ("🗑 Supprimer", f"airport_delete:{record_id}")],
                      [("⬅️ Retour", "airports:0")]))


@router.callback_query(F.data.startswith("airport:"))
async def airport_details(callback: CallbackQuery, state: FSMContext):
    try:
        record_id = airport_id(callback.data)
    except ValueError:
        await callback.answer()
        return
    await base.clear_session(callback.from_user.id, state)
    await details(callback, state, record_id)


@router.callback_query(F.data == "airport_add")
@router.callback_query(F.data.startswith("airport_edit:"))
async def airport_edit(callback: CallbackQuery, state: FSMContext):
    record = None
    if callback.data != "airport_add":
        try:
            record = await airports.get_airport(airport_id(callback.data))
        except ValueError:
            await callback.answer()
            return
        if not record:
            await base.answer_callback(callback, "❌ Code introuvable.", base.keyboard([("⬅️ Retour", "airports:0")]))
            return
    await base.clear_session(callback.from_user.id, state)
    nonce = new_nonce()
    await state.set_data({"nonce": nonce, "operation": "update" if record else "add",
                          "record_id": record["id"] if record else None,
                          "revision": record["revision"] if record else None})
    await state.set_state(FlightConfig.airport_input)
    base.reset_timer(callback.from_user.id, state, callback.bot)
    old = f"\nActuel : {record['code']} — {record['display_name'] or 'Sans nom'}\n" if record else ""
    await base.answer_callback(callback, "✏️ CODE NATIONAL\n" + old + "\nEnvoyez CODE ou CODE;Nom (ex. ALG;Alger).",
                               back_buttons(nonce))


@router.message(FlightConfig.airport_input)
async def airport_input(message: Message, state: FSMContext):
    try:
        parsed = airports.parse_txt((message.text or "").encode("utf-8"))
        if parsed["invalid"] or parsed["analyzed"] != 1 or len(parsed["entries"]) != 1:
            raise ValueError
        code, name = next(iter(parsed["entries"].items()))
    except ValueError:
        await message.answer("❌ Format invalide. Utilisez trois lettres, avec un nom facultatif après « ; ».", parse_mode=None)
        return
    data = await state.get_data()
    nonce = new_nonce()
    await state.update_data(code=code, name=name, nonce=nonce)
    await state.set_state(FlightConfig.confirm)
    base.reset_timer(message.from_user.id, state, message.bot)
    await message.answer(f"✅ CONFIRMATION\n\nCode : {code}\nNom : {name or 'Non renseigné'}\n\nEnregistrer ?",
                         reply_markup=base.keyboard([("✅ Confirmer", f"flightop:{nonce}:confirm")],
                                                    [("❌ Annuler", f"flightop:{nonce}:cancel")]), parse_mode=None)


@router.callback_query(F.data.startswith("airport_delete:"))
async def delete_start(callback: CallbackQuery, state: FSMContext):
    try:
        record = await airports.get_airport(airport_id(callback.data))
    except ValueError:
        await callback.answer()
        return
    if not record:
        await base.answer_callback(callback, "❌ Code introuvable.", base.keyboard([("⬅️ Retour", "airports:0")]))
        return
    await base.clear_session(callback.from_user.id, state)
    nonce = new_nonce()
    await state.set_data({"nonce": nonce, "operation": "delete", "record_id": record["id"], "revision": record["revision"]})
    await state.set_state(FlightConfig.confirm)
    base.reset_timer(callback.from_user.id, state, callback.bot)
    await base.answer_callback(callback,
        f"🗑 SUPPRIMER {record['code']} ?\n\nCe code ne sera plus considéré comme national. Les profils existants ne seront pas supprimés.",
        base.keyboard([("🗑 Confirmer", f"flightop:{nonce}:confirm")], [("❌ Annuler", f"flightop:{nonce}:cancel")]))


@router.callback_query(F.data == "airport_import")
async def import_start(callback: CallbackQuery, state: FSMContext):
    await base.clear_session(callback.from_user.id, state)
    nonce = new_nonce()
    await state.set_data({"nonce": nonce})
    await state.set_state(FlightConfig.upload)
    base.reset_timer(callback.from_user.id, state, callback.bot)
    await base.answer_callback(callback, "📥 IMPORTER TXT\n\nEnvoyez un fichier UTF-8 contenant CODE ou CODE;Nom par ligne.",
                               back_buttons(nonce))


class LimitedBuffer(io.BytesIO):
    def write(self, data):
        if self.tell() + len(data) > airports.MAX_IMPORT_BYTES:
            raise ValueError("File too large")
        return super().write(data)


def preview_view(preview, nonce, page=0):
    invalid = preview["invalid"]
    pages = max(1, (len(invalid) + 19) // 20)
    if not 0 <= page < pages:
        raise ValueError
    text = (f"📥 APERÇU DE L'IMPORTATION\n\nLignes analysées : {preview['analyzed']}\n"
            f"Nouveaux codes : {preview['new_count']}\nCodes déjà présents : {len(preview['existing'])}\n"
            f"Doublons dans le fichier : {preview['duplicates']}\nLignes invalides : {len(invalid)}\n\n"
            "Aucune modification effectuée.")
    if invalid:
        detail = "\n".join(f"Ligne {item['line']} : {item['reason']}" for item in invalid[page * 20:(page + 1) * 20])
        text += f"\n\n{detail}\n\nErreurs : page {page+1}/{pages}"
    rows = []
    navigation = []
    if page:
        navigation.append(("⬅️ Préc.", f"flightop:{nonce}:invalid{page-1}"))
    if page + 1 < pages:
        navigation.append(("Suiv. ➡️", f"flightop:{nonce}:invalid{page+1}"))
    if navigation:
        rows.append(navigation)
    if not invalid:
        rows.append([("✅ Confirmer", f"flightop:{nonce}:confirm")])
    rows.append([("❌ Annuler", f"flightop:{nonce}:cancel")])
    return text, base.keyboard(*rows)


@router.message(FlightConfig.upload)
async def import_upload(message: Message, state: FSMContext):
    initial = await state.get_data()
    document = message.document
    if (not document or not (document.file_name or "").lower().endswith(".txt")
            or (document.file_size is not None and document.file_size > airports.MAX_IMPORT_BYTES)):
        await message.answer("❌ Envoyez un fichier TXT UTF-8 de 256 Ko maximum.", parse_mode=None)
        return
    try:
        telegram_file = await message.bot.get_file(document.file_id)
        if telegram_file.file_size is not None and telegram_file.file_size > airports.MAX_IMPORT_BYTES:
            raise ValueError
        if not telegram_file.file_path:
            raise ValueError
        buffer = LimitedBuffer()
        await message.bot.download_file(telegram_file.file_path, destination=buffer)
        preview = await airports.preview_import(buffer.getvalue())
    except Exception:
        await message.answer("❌ Fichier invalide ou téléchargement impossible.", parse_mode=None)
        return
    current = await state.get_data()
    if await state.get_state() != FlightConfig.upload.state or current.get("nonce") != initial.get("nonce"):
        return
    nonce = new_nonce()
    await state.set_data({"nonce": nonce, "operation": "import", "preview": preview})
    await state.set_state(FlightConfig.confirm)
    base.reset_timer(message.from_user.id, state, message.bot)
    text, markup = preview_view(preview, nonce)
    await message.answer(text, reply_markup=markup, parse_mode=None)


@router.callback_query(F.data == "airport_export")
async def export(callback: CallbackQuery):
    content = await airports.export_txt()
    await callback.answer()
    await callback.message.answer_document(BufferedInputFile(content, filename="domestic_airports.txt"))


@router.callback_query(F.data == "cabin_menu")
async def cabin_menu(callback: CallbackQuery, state: FSMContext):
    await base.clear_session(callback.from_user.id, state)
    await base.answer_callback(callback, "💺 CLASSES DE RÉSERVATION\n\nChoisissez le type de vol :", base.keyboard(
        [("🏠 Vols nationaux", "cabins:DOMESTIC")], [("🌍 Vols internationaux", "cabins:INTERNATIONAL")],
        [("⬅️ Retour", "flight_config")]))


async def cabin_screen(callback, state, classification, enabled, revision, original=None):
    nonce = new_nonce()
    original = list(enabled) if original is None else list(original)
    await state.set_data({"nonce": nonce, "classification": classification,
                          "enabled": list(enabled), "original": original, "revision": revision})
    await state.set_state(FlightConfig.cabin)
    base.reset_timer(callback.from_user.id, state, callback.bot)
    title = "NATIONAUX" if classification == "DOMESTIC" else "INTERNATIONAUX"
    status = "⚠️ Modifications non enregistrées." if set(enabled) != set(original) else "✅ Configuration enregistrée."
    lines = [f"💺 CLASSES — VOLS {title}", "", status, ""]
    rows = []
    for index, cabin in enumerate(cabins.CABINS):
        mark = "✅" if cabin in enabled else "❌"
        lines.append(f"{mark} {LABELS[cabin]}")
        rows.append([(f"{mark} {LABELS[cabin]}", f"flightop:{nonce}:toggle{index}")])
    rows += [[("💾 Enregistrer", f"flightop:{nonce}:confirm")],
             [("⬅️ Retour", f"flightop:{nonce}:back"), ("❌ Annuler", f"flightop:{nonce}:cancel")]]
    await base.answer_callback(callback, "\n".join(lines), base.keyboard(*rows))


@router.callback_query(F.data.startswith("cabins:"))
async def cabin_start(callback: CallbackQuery, state: FSMContext):
    parts = callback.data.split(":")
    if len(parts) != 2 or parts[1] not in cabins.CLASSIFICATIONS:
        await callback.answer()
        return
    await base.clear_session(callback.from_user.id, state)
    config = await cabins.get_configuration(parts[1])
    await cabin_screen(callback, state, parts[1], config["enabled"], config["revision"])


@router.callback_query(F.data.startswith("flightop:"))
async def operation(callback: CallbackQuery, state: FSMContext):
    parts = callback.data.split(":")
    data = await state.get_data()
    current = await state.get_state()
    if len(parts) != 3 or parts[1] != data.get("nonce") or current not in {
        FlightConfig.airport_input.state, FlightConfig.search.state, FlightConfig.upload.state,
        FlightConfig.confirm.state, FlightConfig.cabin.state,
    }:
        await callback.answer("Opération expirée.")
        return
    action = parts[2]
    if current == FlightConfig.confirm.state and data.get("operation") == "import" and action.startswith("invalid"):
        page = action[len("invalid"):]
        if not page.isascii() or not page.isdigit() or len(page) > 5:
            await callback.answer()
            return
        try:
            text, markup = preview_view(data["preview"], data["nonce"], int(page))
        except ValueError:
            await callback.answer("Page indisponible.")
            return
        base.reset_timer(callback.from_user.id, state, callback.bot)
        await base.answer_callback(callback, text, markup)
        return
    if action in ("cancel", "back"):
        is_cabin = current == FlightConfig.cabin.state
        await base.clear_session(callback.from_user.id, state)
        if is_cabin:
            await cabin_menu(callback, state)
        else:
            await airport_page(callback, state, 0)
        return
    if current == FlightConfig.cabin.state and action.startswith("toggle"):
        suffix = action[len("toggle"):]
        if suffix not in ("0", "1", "2", "3"):
            await callback.answer()
            return
        selected = set(data["enabled"])
        cabin = cabins.CABINS[int(suffix)]
        if cabin in selected:
            selected.remove(cabin)
        else:
            selected.add(cabin)
        await cabin_screen(callback, state, data["classification"], selected, data["revision"], data["original"])
        return
    if action != "confirm" or current not in (FlightConfig.confirm.state, FlightConfig.cabin.state):
        await callback.answer()
        return
    if current == FlightConfig.cabin.state and not data.get("enabled"):
        await callback.answer("Sélectionnez au moins une classe.", show_alert=True)
        return
    base.reset_timer(callback.from_user.id, state, callback.bot)
    try:
        if current == FlightConfig.cabin.state:
            await cabins.apply_configuration(data["classification"], data["enabled"], data["revision"], callback.from_user.id)
            classification = data["classification"]
            config = await cabins.get_configuration(classification)
            await cabin_screen(callback, state, classification, config["enabled"], config["revision"])
            return
        op = data.get("operation")
        if op == "add":
            await airports.add_airport(data["code"], data["name"], callback.from_user.id)
        elif op == "update":
            await airports.update_airport(data["record_id"], data["revision"], data["code"], data["name"], callback.from_user.id)
        elif op == "delete":
            await airports.remove_airport(data["record_id"], data["revision"], callback.from_user.id)
        elif op == "import":
            await airports.confirm_import(data["preview"], callback.from_user.id)
        else:
            raise ValueError
    except airports.ConflictError:
        await base.clear_session(callback.from_user.id, state)
        await base.answer_callback(callback, "⚠️ Les données ont changé. Recommencez l'opération.",
                                   base.keyboard([("⬅️ Retour", "flight_config")]))
        return
    except (ValueError, KeyError):
        await callback.answer("Valeur invalide ou code déjà enregistré.", show_alert=True)
        return
    await base.clear_session(callback.from_user.id, state)
    await airport_page(callback, state, 0)
