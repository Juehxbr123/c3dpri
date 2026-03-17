import asyncio
import contextlib
import logging
import mimetypes
from pathlib import Path
from typing import Any, Optional

from aiohttp import ClientSession, ClientTimeout, web
from aiogram import Bot, Dispatcher, F
from aiogram.enums import ContentType
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    BufferedInputFile,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import database
from config import settings

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("chel3d_bot")

UPLOADS_DIR = Path("uploads")
UPLOADS_DIR.mkdir(exist_ok=True)
MAX_IMAGE_SIZE_BYTES = 10 * 1024 * 1024
RETRY_BASE_SECONDS = settings.telegram_delivery_retry_base_seconds
RETRY_MAX_SECONDS = settings.telegram_delivery_retry_max_seconds
RETRY_WORKER_INTERVAL_SECONDS = settings.telegram_delivery_worker_interval_seconds
IN_FLIGHT_ORDER_DELIVERIES: set[int] = set()


def user_full_name(user: Any) -> str:
    first = getattr(user, "first_name", "") or ""
    last = getattr(user, "last_name", "") or ""
    name = (first + " " + last).strip()
    return name or getattr(user, "full_name", "") or "Без имени"


def user_username(user: Any) -> str | None:
    return getattr(user, "username", None)


def bot_cfg() -> dict[str, str]:
    try:
        return database.get_bot_config()
    except Exception:
        return {}


def get_cfg(key: str, default: str = "") -> str:
    val = bot_cfg().get(key, "")
    if val is None or val == "":
        return default
    return str(val)


def cfg_bool(key: str, default: bool = True) -> bool:
    raw = bot_cfg().get(key, "")
    if raw is None or raw == "":
        return default
    return str(raw).lower() in {"1", "true", "yes", "on"}


def photo_ref_for(step_key: str) -> str:
    cfg = bot_cfg()
    return (
        cfg.get(step_key, "")
        or cfg.get("placeholder_photo_path", "")
        or getattr(settings, "placeholder_photo_path", "")
    )


def print_photo_ref(payload: dict[str, Any]) -> str:
    technology = str(payload.get("technology", "")).strip()
    if technology == "FDM":
        return photo_ref_for("photo_print_fdm") or photo_ref_for("photo_print")
    if technology == "Фотополимер":
        return photo_ref_for("photo_print_resin") or photo_ref_for("photo_print")
    return photo_ref_for("photo_print")


def get_orders_chat_id() -> str:
    return get_cfg("orders_chat_id", getattr(settings, "orders_chat_id", ""))


def normalize_chat_id(value: str) -> int | str:
    cleaned = (value or "").strip().replace(" ", "")
    if cleaned.startswith("-") and cleaned[1:].isdigit():
        return int(cleaned)
    if cleaned.isdigit():
        return int(cleaned)
    return cleaned


class Form(StatesGroup):
    step = State()


def kb(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def nav_row(include_back: bool = True) -> list[InlineKeyboardButton]:
    row: list[InlineKeyboardButton] = []
    if include_back:
        row.append(InlineKeyboardButton(text="🔙 Назад", callback_data="nav:back"))
    row.append(InlineKeyboardButton(text="🏠 Главное меню", callback_data="nav:menu"))
    return row


def menu_kb() -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if cfg_bool("enabled_menu_print", True):
        rows.append(
            [
                InlineKeyboardButton(
                    text=get_cfg("btn_menu_print", "📐 Рассчитать печать"),
                    callback_data="menu:print",
                )
            ]
        )
    if cfg_bool("enabled_menu_scan", True):
        rows.append(
            [
                InlineKeyboardButton(
                    text=get_cfg("btn_menu_scan", "📡 3D-сканирование"),
                    callback_data="menu:scan",
                )
            ]
        )
    if cfg_bool("enabled_menu_idea", True):
        rows.append(
            [
                InlineKeyboardButton(
                    text=get_cfg("btn_menu_idea", "❓ Нет модели / Хочу придумать"),
                    callback_data="menu:idea",
                )
            ]
        )
    if cfg_bool("enabled_menu_about", True):
        rows.append(
            [
                InlineKeyboardButton(
                    text=get_cfg("btn_menu_about", "ℹ️ О нас"),
                    callback_data="menu:about",
                )
            ]
        )
    if not rows:
        rows = [[InlineKeyboardButton(text="ℹ️ О нас", callback_data="menu:about")]]
    return kb(rows)


def step_keyboard_for_print(payload: dict[str, Any]) -> InlineKeyboardMarkup:
    tech = payload.get("technology")
    if tech == "FDM":
        items = [
            ("btn_mat_petg", "PET-G"),
            ("btn_mat_pla", "PLA"),
            ("btn_mat_petg_carbon", "PET-G Carbon"),
            ("btn_mat_tpu", "TPU"),
            ("btn_mat_nylon", "Нейлон"),
            ("btn_mat_other", "🤔 Другой материал"),
        ]
    elif tech == "Фотополимер":
        items = [
            ("btn_resin_standard", "Стандартная"),
            ("btn_resin_abs", "ABS-Like"),
            ("btn_resin_tpu", "TPU-Like"),
            ("btn_resin_nylon", "Нейлон-Like"),
            ("btn_resin_other", "🤔 Другая смола"),
        ]
    else:
        items = [("", "Пропустить")]

    rows: list[list[InlineKeyboardButton]] = []
    for key, label in items:
        txt = get_cfg(key, label) if key else label
        rows.append([InlineKeyboardButton(text=txt, callback_data=f"set:material:{label}")])
    rows.append(nav_row())
    return kb(rows)


async def send_step(
    message: Message,
    text: str,
    keyboard: Optional[InlineKeyboardMarkup] = None,
    photo_ref: Optional[str] = None,
) -> Message:
    ref = photo_ref or getattr(settings, "placeholder_photo_path", "")
    if ref:
        try:
            if ref.startswith("http://") or ref.startswith("https://"):
                photo_file = await fetch_image(ref)
                return await message.answer_photo(photo=photo_file, caption=text, reply_markup=keyboard)

            p = Path(ref)
            if p.exists() and p.is_file():
                return await message.answer_photo(
                    photo=FSInputFile(str(p)),
                    caption=text,
                    reply_markup=keyboard,
                )

            return await message.answer_photo(photo=ref, caption=text, reply_markup=keyboard)
        except Exception:
            logger.exception("Не удалось отправить фото — отправляю текстом")

    return await message.answer(text, reply_markup=keyboard)


async def fetch_image(url: str) -> BufferedInputFile:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/122.0.0.0 Safari/537.36"
        )
    }
    timeout = ClientTimeout(total=15)

    try:
        async with ClientSession(timeout=timeout, headers=headers) as session:
            async with session.get(url, allow_redirects=True) as response:
                response.raise_for_status()

                content_type = (response.headers.get("Content-Type") or "").lower()
                if "image/" not in content_type:
                    raise ValueError(f"URL does not point to image content: {content_type}")

                content_length_raw = response.headers.get("Content-Length")
                if content_length_raw and int(content_length_raw) > MAX_IMAGE_SIZE_BYTES:
                    raise ValueError("Image is too large")

                image_bytes = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    image_bytes.extend(chunk)
                    if len(image_bytes) > MAX_IMAGE_SIZE_BYTES:
                        raise ValueError("Image exceeds 10MB limit")

                extension = mimetypes.guess_extension(content_type.split(";")[0].strip()) or ".jpg"
                return BufferedInputFile(bytes(image_bytes), filename=f"step_image{extension}")
    except Exception:
        logger.exception("Не удалось скачать изображение по URL: %s", url)
        raise


async def send_step_cb(
    cb: CallbackQuery,
    text: str,
    keyboard: Optional[InlineKeyboardMarkup] = None,
    photo_ref: Optional[str] = None,
) -> None:
    """Send a step message and safely acknowledge callback.

    NOTE: We sometimes call render_step() from non-callback contexts by creating a fake CallbackQuery.
    Such objects are not 'mounted' to a Bot instance, so cb.answer() raises RuntimeError in aiogram v3.
    """
    if cb.message:
        await send_step(cb.message, text, keyboard, photo_ref)

    try:
        await cb.answer()
    except RuntimeError:
        try:
            if cb.message and getattr(cb.message, "bot", None) and getattr(cb, "id", None):
                await cb.message.bot.answer_callback_query(cb.id)
        except Exception:
            pass
    except Exception:
        pass


def payload_summary(payload: dict[str, Any]) -> str:
    branch_map = {
        "print": "Рассчитать печать",
        "scan": "3D-сканирование",
        "idea": "Нет модели / Хочу придумать",
        "dialog": "Диалог",
    }
    field_map = {
        "technology": "Технология",
        "material": "Материал",
        "scan_type": "Тип сканирования",
        "idea_type": "Категория",
        "description": "Описание",
        "file": "Файл",
    }
    branch = str(payload.get("branch", ""))
    parts: list[str] = [f"Тип заявки: {branch_map.get(branch, branch)}"]
    for k, v in payload.items():
        if k == "branch" or v in (None, ""):
            continue
        parts.append(f"• {field_map.get(k, k)}: {v}")
    return "\n".join(parts)


def review_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="➕ Добавить описание", callback_data="review:add_description")],
        [InlineKeyboardButton(text="✅ Отправить заявку", callback_data="review:send")],
        nav_row(),
    ]
    return kb(rows)


async def persist(state: FSMContext) -> None:
    data = await state.get_data()
    order_id = data.get("order_id")
    if not order_id:
        return
    payload = data.get("payload", {})
    database.update_order_payload(int(order_id), payload, payload_summary(payload))


def _push_history(state_data: dict[str, Any]) -> list[str]:
    history: list[str] = state_data.get("history", [])
    current = state_data.get("current_step")
    if current:
        history.append(current)
    return history


async def show_main(message: Message, state: FSMContext) -> None:
    await state.clear()
    await send_step(
        message,
        get_cfg(
            "welcome_menu_msg",
            "Привет! 👋 Я бот Chel3D.\nВыберите, что вам нужно — и я соберу заявку по шагам.",
        ),
        menu_kb(),
        photo_ref_for("photo_main_menu"),
    )


async def start_order(cb: CallbackQuery, state: FSMContext, branch: str) -> None:
    order_id = database.create_order(
        cb.from_user.id,
        user_username(cb.from_user),
        user_full_name(cb.from_user),
        branch,
    )
    await state.set_state(Form.step)
    await state.update_data(
        order_id=order_id,
        payload={"branch": branch},
        history=[],
        current_step=None,
        waiting_text=None,
        pending_files=[],
    )


async def render_step(cb: CallbackQuery, state: FSMContext, step: str, from_back: bool = False) -> None:
    if not from_back:
        data = await state.get_data()
        await state.update_data(history=_push_history(data))
    await state.update_data(current_step=step, waiting_text=None)

    data = await state.get_data()
    payload: dict[str, Any] = data.get("payload", {})

    if step == "print_tech":
        rows: list[list[InlineKeyboardButton]] = []
        if cfg_bool("enabled_print_fdm", True):
            rows.append(
                [
                    InlineKeyboardButton(
                        text=get_cfg("btn_print_fdm", "🧵 FDM (Пластик)"),
                        callback_data="set:technology:FDM",
                    )
                ]
            )
        if cfg_bool("enabled_print_resin", True):
            rows.append(
                [
                    InlineKeyboardButton(
                        text=get_cfg("btn_print_resin", "💧 Фотополимер"),
                        callback_data="set:technology:Фотополимер",
                    )
                ]
            )
        if cfg_bool("enabled_print_unknown", True):
            rows.append(
                [
                    InlineKeyboardButton(
                        text=get_cfg("btn_print_unknown", "🤷 Не знаю"),
                        callback_data="set:technology:Не знаю",
                    )
                ]
            )
        rows.append(nav_row(False))
        await send_step_cb(
            cb,
            get_cfg("text_print_tech", "🖨 Выберите технологию печати:"),
            kb(rows),
            print_photo_ref(payload),
        )
        return

    if step == "print_material":
        technology = str(payload.get("technology", ""))
        material_text_key = {
            "FDM": "text_select_material_fdm",
            "Фотополимер": "text_select_material_resin",
            "Не знаю": "text_select_material_unknown",
        }.get(technology, "text_select_material")
        await send_step_cb(
            cb,
            get_cfg(
                material_text_key,
                get_cfg("text_select_material", "Выберите материал:"),
            ),
            step_keyboard_for_print(payload),
            print_photo_ref(payload),
        )
        return

    if step == "attach_file":
        is_idea_branch = str(payload.get("branch", "")) == "idea"
        rows = [nav_row()]
        rows.insert(0, [InlineKeyboardButton(text="Пропустить", callback_data="set:file:нет")])

        default_text = "Прикрепите STL/3MF/OBJ или фото. Или нажмите кнопку ниже:"
        if is_idea_branch:
            default_text = "Прикрепите фото или эскиз для заявки. Если фото нет — нажмите «Пропустить»."
        await send_step_cb(
            cb,
            get_cfg("text_attach_file", default_text),
            kb(rows),
            photo_ref_for("photo_idea") if is_idea_branch else print_photo_ref(payload),
        )
        return

    if step == "description":
        await state.update_data(waiting_text="description")
        await send_step_cb(
            cb,
            get_cfg("text_describe_task", "Опишите задачу, размеры, сроки и важные детали:"),
            kb([nav_row()]),
        )
        return

    if step == "review":
        summary = payload_summary(payload)
        await send_step_cb(
            cb,
            f"Проверьте заявку и отправьте её менеджеру:\n\n{summary}",
            review_keyboard(),
        )
        return

    if step == "scan_type":
        rows: list[list[InlineKeyboardButton]] = []
        if cfg_bool("enabled_scan_human", True):
            rows.append(
                [
                    InlineKeyboardButton(
                        text=get_cfg("btn_scan_human", "🧑 Человек"),
                        callback_data="set:scan_type:Человек",
                    )
                ]
            )
        if cfg_bool("enabled_scan_object", True):
            rows.append(
                [
                    InlineKeyboardButton(
                        text=get_cfg("btn_scan_object", "📦 Предмет"),
                        callback_data="set:scan_type:Предмет",
                    )
                ]
            )
        if cfg_bool("enabled_scan_industrial", True):
            rows.append(
                [
                    InlineKeyboardButton(
                        text=get_cfg("btn_scan_industrial", "🏭 Промышленный объект"),
                        callback_data="set:scan_type:Промышленный объект",
                    )
                ]
            )
        if cfg_bool("enabled_scan_other", True):
            rows.append(
                [
                    InlineKeyboardButton(
                        text=get_cfg("btn_scan_other", "🤔 Другое"),
                        callback_data="set:scan_type:Другое",
                    )
                ]
            )
        rows.append(nav_row(False))
        await send_step_cb(
            cb,
            get_cfg("text_scan_type", "📡 Выберите тип объекта для 3D-сканирования:"),
            kb(rows),
            photo_ref_for("photo_scan"),
        )
        return

    if step == "idea_type":
        rows: list[list[InlineKeyboardButton]] = []
        if cfg_bool("enabled_idea_photo", True):
            rows.append(
                [
                    InlineKeyboardButton(
                        text=get_cfg("btn_idea_photo", "✏️ По фото/эскизу"),
                        callback_data="set:idea_type:По фото/эскизу",
                    )
                ]
            )
        if cfg_bool("enabled_idea_award", True):
            rows.append(
                [
                    InlineKeyboardButton(
                        text=get_cfg("btn_idea_award", "🏆 Сувенир/Кубок/Медаль"),
                        callback_data="set:idea_type:Сувенир/Кубок/Медаль",
                    )
                ]
            )
        if cfg_bool("enabled_idea_master", True):
            rows.append(
                [
                    InlineKeyboardButton(
                        text=get_cfg("btn_idea_master", "📏 Мастер-модель"),
                        callback_data="set:idea_type:Мастер-модель",
                    )
                ]
            )
        if cfg_bool("enabled_idea_sign", True):
            rows.append(
                [
                    InlineKeyboardButton(
                        text=get_cfg("btn_idea_sign", "🎨 Вывески"),
                        callback_data="set:idea_type:Вывески",
                    )
                ]
            )
        if cfg_bool("enabled_idea_other", True):
            rows.append(
                [
                    InlineKeyboardButton(
                        text=get_cfg("btn_idea_other", "🤔 Другое"),
                        callback_data="set:idea_type:Другое",
                    )
                ]
            )
        rows.append(nav_row(False))
        await send_step_cb(
            cb,
            get_cfg("text_idea_type", "✏️ Выберите направление:"),
            kb(rows),
            photo_ref_for("photo_idea"),
        )
        return

    if step == "about":
        rows: list[list[InlineKeyboardButton]] = []
        if cfg_bool("enabled_about_equipment", True):
            rows.append([InlineKeyboardButton(text=get_cfg("btn_about_equipment", "🏭 Оборудование"), callback_data="about:eq")])
        if cfg_bool("enabled_about_projects", True):
            rows.append([InlineKeyboardButton(text=get_cfg("btn_about_projects", "🖼 Наши проекты"), callback_data="about:projects")])
        if cfg_bool("enabled_about_contacts", True):
            rows.append([InlineKeyboardButton(text=get_cfg("btn_about_contacts", "📞 Контакты"), callback_data="about:contacts")])
        if cfg_bool("enabled_about_map", True):
            rows.append([InlineKeyboardButton(text=get_cfg("btn_about_map", "📍 На карте"), callback_data="about:map")])
        rows.append(nav_row(False))
        await send_step_cb(
            cb,
            get_cfg("about_text", "🏢 Chel3D — 3D-печать, моделирование и сканирование.\nВыберите раздел:"),
            kb(rows),
            photo_ref_for("photo_about"),
        )
        return

    if cb.message:
        await show_main(cb.message, state)
    try:
        await cb.answer()
    except Exception:
        pass


async def go_back(cb: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    history: list[str] = data.get("history", [])
    if not history:
        if cb.message:
            await show_main(cb.message, state)
        await cb.answer()
        return
    prev = history.pop()
    await state.update_data(history=history)
    await render_step(cb, state, prev, from_back=True)


def parse_orders_chat_id(raw_chat: str) -> tuple[bool, int | str | None, str | None]:
    cleaned = (raw_chat or "").strip().replace(" ", "")
    if not cleaned:
        return False, None, "orders_chat_id is empty"
    normalized = normalize_chat_id(cleaned)
    if isinstance(normalized, int):
        return True, normalized, cleaned
    if isinstance(normalized, str) and normalized.startswith("@") and len(normalized) > 1:
        return True, normalized, normalized
    return False, None, f"invalid orders_chat_id: {cleaned}"


def format_delivery_error(exc: Exception) -> tuple[str, bool]:
    txt = str(exc)
    lowered = txt.lower()
    if "forbidden" in lowered or "bot was kicked" in lowered or "not enough rights" in lowered:
        return f"forbidden: {txt}", False
    if "chat not found" in lowered or "invalid chat" in lowered:
        return f"invalid_chat_id: {txt}", False
    if "timed out" in lowered or "timeout" in lowered:
        return f"timeout: {txt}", True
    if "network" in lowered or "connection" in lowered or "temporarily unavailable" in lowered:
        return f"network: {txt}", True
    return txt, True


def calc_backoff_seconds(attempt: int) -> int:
    attempt = max(1, int(attempt or 1))
    return min(RETRY_MAX_SECONDS, RETRY_BASE_SECONDS * (2 ** (attempt - 1)))


async def send_order_to_orders_chat(bot: Bot, order_id: int, summary: str) -> dict[str, Any]:
    raw_chat = get_orders_chat_id()
    valid_chat, chat_id, chat_for_db = parse_orders_chat_id(raw_chat)
    logger.info("telegram_delivery chat config order_id=%s raw=%s parsed=%s", order_id, raw_chat, chat_id)

    result: dict[str, Any] = {
        "ok": False,
        "text_sent": False,
        "summary_message_id": None,
        "files_total": 0,
        "files_sent_now": 0,
        "files_sent_total": 0,
        "files_pending": 0,
        "error": None,
        "chat_id": chat_for_db,
    }

    if not valid_chat:
        result["error"] = chat_for_db
        database.set_order_delivery_error(
            order_id=order_id,
            status="failed_config",
            error=str(chat_for_db),
            next_attempt_seconds=None,
            chat_id_used=chat_for_db,
        )
        return result

    contact_block = ""
    order = database.get_order(order_id) if order_id else None
    if order:
        full_name = order.get("full_name") or "Без имени"
        username = order.get("username")
        username_line = f"@{username}" if username else "нет username"
        user_id = int(order.get("user_id") or 0)
        contact_block = (
            f"👤 Клиент: {full_name}\n"
            f"🔖 Username: {username_line}\n"
            f"🆔 Telegram ID: {user_id}\n"
            f"🔗 tg://user?id={user_id}\n\n"
        )

    if order and int(order.get("telegram_text_sent") or 0) == 1:
        result["ok"] = True
        result["text_sent"] = True
        result["summary_message_id"] = order.get("telegram_summary_message_id")
        return result

    try:
        msg = await bot.send_message(chat_id=chat_id, text=f"🆕 Заявка №{order_id}\n\n{contact_block}{summary}")
        result["ok"] = True
        result["text_sent"] = True
        result["summary_message_id"] = msg.message_id
        logger.info(
            "telegram_delivery order_id=%s chat_id=%s stage=summary status=sent message_id=%s",
            order_id,
            chat_for_db,
            msg.message_id,
        )
    except Exception as exc:
        err_text, retryable = format_delivery_error(exc)
        result["error"] = err_text
        result["ok"] = False
        logger.exception(
            "telegram_delivery order_id=%s chat_id=%s stage=summary status=error retryable=%s error=%s",
            order_id,
            chat_for_db,
            retryable,
            err_text,
        )

    return result


async def forward_order_files_to_orders_chat(bot: Bot, order_id: int) -> dict[str, Any]:
    raw_chat = get_orders_chat_id()
    valid_chat, chat_id, chat_for_db = parse_orders_chat_id(raw_chat)
    files = database.get_order_delivery_files(order_id)
    files_total = len(files)
    files_sent_now = 0
    files_sent_total = sum(1 for f in files if int(f.get("telegram_sent") or 0) == 1)

    result: dict[str, Any] = {
        "ok": True,
        "text_sent": True,
        "summary_message_id": None,
        "files_total": files_total,
        "files_sent_now": 0,
        "files_sent_total": files_sent_total,
        "files_pending": max(files_total - files_sent_total, 0),
        "error": None,
        "chat_id": chat_for_db,
    }

    if not valid_chat:
        result["ok"] = False
        result["error"] = chat_for_db
        return result

    for item in files:
        order_file_id = int(item.get("id") or 0)
        if not order_file_id or int(item.get("telegram_sent") or 0) == 1:
            continue

        tg_file_id = item.get("telegram_file_id")
        file_type = str(item.get("file_type") or "").lower()
        if not tg_file_id:
            err = "empty telegram_file_id"
            result["ok"] = False
            result["error"] = err
            logger.error(
                "telegram_delivery order_id=%s chat_id=%s stage=file file_id=%s status=error error=%s",
                order_id,
                chat_for_db,
                order_file_id,
                err,
            )
            continue

        try:
            if file_type == "photo" or file_type.startswith("image/"):
                msg = await bot.send_photo(chat_id=chat_id, photo=tg_file_id, caption=f"📎 Фото к заявке №{order_id}")
            else:
                msg = await bot.send_document(chat_id=chat_id, document=tg_file_id, caption=f"📎 Файл к заявке №{order_id}")
            files_sent_now += 1
            files_sent_total += 1
            database.mark_order_file_delivered(order_file_id, getattr(msg, "message_id", None))
            logger.info(
                "telegram_delivery order_id=%s chat_id=%s stage=file file_id=%s status=sent message_id=%s",
                order_id,
                chat_for_db,
                order_file_id,
                getattr(msg, "message_id", None),
            )
        except Exception as exc:
            err_text, _ = format_delivery_error(exc)
            result["ok"] = False
            result["error"] = err_text
            logger.exception(
                "telegram_delivery order_id=%s chat_id=%s stage=file file_id=%s status=error error=%s",
                order_id,
                chat_for_db,
                order_file_id,
                err_text,
            )

    result["files_sent_now"] = files_sent_now
    result["files_sent_total"] = files_sent_total
    result["files_pending"] = max(files_total - files_sent_total, 0)
    return result


async def deliver_order_to_orders_chat(bot: Bot, order_id: int, summary: str) -> dict[str, Any]:
    order = database.get_order(order_id)
    attempt = int((order or {}).get("telegram_delivery_attempts") or 0) + 1
    raw_chat = get_orders_chat_id()
    valid_chat, _, chat_for_db = parse_orders_chat_id(raw_chat)

    database.mark_order_delivery_attempt(order_id, chat_for_db)
    logger.info(
        "telegram_delivery order_id=%s chat_id=%s stage=finalize attempt=%s status=start",
        order_id,
        chat_for_db,
        attempt,
    )

    if not valid_chat:
        database.set_order_delivery_error(order_id, "failed_config", str(chat_for_db), None, chat_for_db)
        return {
            "ok": False,
            "text_sent": False,
            "summary_message_id": None,
            "files_total": 0,
            "files_sent_now": 0,
            "files_sent_total": 0,
            "files_pending": 0,
            "error": str(chat_for_db),
            "chat_id": chat_for_db,
        }

    summary_res = await send_order_to_orders_chat(bot, order_id, summary)
    if summary_res.get("text_sent"):
        database.mark_order_delivery_text_sent(order_id, summary_res.get("summary_message_id"), chat_for_db)

    if not summary_res.get("ok"):
        err = str(summary_res.get("error") or "summary_send_failed")
        _, retryable = format_delivery_error(Exception(err))
        status = "retry" if retryable else "failed"
        next_attempt = calc_backoff_seconds(attempt) if retryable else None
        database.set_order_delivery_error(order_id, status, err, next_attempt, chat_for_db)
        return summary_res

    files = database.get_order_delivery_files(order_id)
    for f in files:
        if int(f.get("telegram_sent") or 0) != 1:
            database.mark_order_file_delivery_attempt(int(f.get("id") or 0))

    files_res = await forward_order_files_to_orders_chat(bot, order_id)
    database.refresh_order_delivery_counters(order_id)

    if files_res.get("ok") and int(files_res.get("files_pending") or 0) == 0:
        database.mark_order_delivery_completed(order_id, chat_for_db)
        logger.info(
            "telegram_delivery order_id=%s chat_id=%s stage=finalize attempt=%s status=delivered",
            order_id,
            chat_for_db,
            attempt,
        )
        files_res["ok"] = True
        return files_res

    err = str(files_res.get("error") or "files_send_failed")
    _, retryable = format_delivery_error(Exception(err))
    status = "retry" if retryable else "failed"
    next_attempt = calc_backoff_seconds(attempt) if retryable else None
    database.set_order_delivery_error(order_id, status, err, next_attempt, chat_for_db)

    for f in database.get_order_delivery_files(order_id):
        if int(f.get("telegram_sent") or 0) == 0:
            delay = calc_backoff_seconds(int(f.get("delivery_attempts") or 1))
            database.set_order_file_delivery_error(int(f.get("id") or 0), err, delay)

    return files_res


async def try_deliver_order_once(bot: Bot, order_id: int, summary: str) -> dict[str, Any]:
    if order_id in IN_FLIGHT_ORDER_DELIVERIES:
        return {"ok": False, "error": "delivery_in_progress", "chat_id": None}
    IN_FLIGHT_ORDER_DELIVERIES.add(order_id)
    try:
        return await deliver_order_to_orders_chat(bot, order_id, summary)
    finally:
        IN_FLIGHT_ORDER_DELIVERIES.discard(order_id)


async def telegram_delivery_worker(bot: Bot) -> None:
    while True:
        try:
            pending = database.get_pending_telegram_orders(limit=20)
            for order in pending:
                order_id = int(order.get("id") or 0)
                if not order_id:
                    continue
                await try_deliver_order_once(bot, order_id, str(order.get("summary") or ""))
        except Exception:
            logger.exception("telegram_delivery worker tick failed")
        await asyncio.sleep(RETRY_WORKER_INTERVAL_SECONDS)


async def submit_order(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    order_id = int(data.get("order_id", 0) or 0)
    payload: dict[str, Any] = data.get("payload", {})
    summary = payload_summary(payload)

    if order_id:
        database.finalize_order(order_id, summary)
        database.enqueue_order_telegram_delivery(order_id, get_orders_chat_id())
        result = await try_deliver_order_once(message.bot, order_id, summary)
        if not result.get("ok"):
            logger.warning(
                "telegram_delivery order_id=%s stage=finalize status=queued_for_retry error=%s",
                order_id,
                result.get("error"),
            )

    ok_text = get_cfg("text_submit_ok", "✅ Заявка отправлена! Менеджер скоро напишет вам в этот чат.")
    await send_step(message, ok_text, kb([nav_row(include_back=False)]))
    await state.clear()


async def on_start(message: Message, state: FSMContext) -> None:
    await show_main(message, state)


async def on_menu(cb: CallbackQuery, state: FSMContext) -> None:
    branch = (cb.data or "").split(":", 1)[1] if cb.data else ""
    if branch == "about":
        await render_step(cb, state, "about")
        return
    if branch not in {"print", "scan", "idea"}:
        if cb.message:
            await show_main(cb.message, state)
        await cb.answer()
        return
    await start_order(cb, state, branch)
    await render_step(cb, state, {"print": "print_tech", "scan": "scan_type", "idea": "idea_type"}[branch])


async def on_nav(cb: CallbackQuery, state: FSMContext) -> None:
    action = (cb.data or "").split(":", 1)[1]
    if action == "menu":
        if cb.message:
            await show_main(cb.message, state)
        await cb.answer()
        return
    if action == "back":
        await go_back(cb, state)
        return
    await cb.answer()


async def on_about(cb: CallbackQuery, state: FSMContext) -> None:
    key = (cb.data or "").split(":", 1)[1]
    mapping = {
        "eq": ("about_equipment_text", "photo_about_equipment"),
        "projects": ("about_projects_text", "photo_about_projects"),
        "contacts": ("about_contacts_text", "photo_about_contacts"),
        "map": ("about_map_text", "photo_about_map"),
    }
    cfg_key, photo_key = mapping.get(key, ("about_text", "photo_about"))
    await send_step_cb(cb, get_cfg(cfg_key, "ℹ️ О нас"), kb([nav_row()]), photo_ref_for(photo_key))
    await persist(state)


async def on_set(cb: CallbackQuery, state: FSMContext) -> None:
    parts = (cb.data or "").split(":", 2)
    if len(parts) < 3:
        await cb.answer()
        return
    _, field, value = parts

    st = await state.get_data()
    payload: dict[str, Any] = st.get("payload", {})
    payload[field] = value
    await state.update_data(payload=payload)
    await persist(state)

    if field == "technology":
        if value == "Не знаю":
            await render_step(cb, state, "attach_file")
            return
        await render_step(cb, state, "print_material")
        return

    if field == "material":
        if "🤔" in value:
            payload[field] = "Другой"
            await state.update_data(payload=payload)
            await persist(state)
        await render_step(cb, state, "attach_file")
        return

    if field == "scan_type":
        await render_step(cb, state, "review")
        return

    if field == "idea_type":
        await render_step(cb, state, "attach_file")
        return

    if field == "file":
        await render_step(cb, state, "review")
        return

    await cb.answer()


async def on_text(message: Message, state: FSMContext) -> None:
    st = await state.get_data()
    waiting = st.get("waiting_text")
    if not waiting:
        return

    payload: dict[str, Any] = st.get("payload", {})

    if waiting == "description":
        user_text = (message.text or "").strip()
        payload["description"] = user_text
        await state.update_data(payload=payload, waiting_text=None)
        await persist(state)
        if st.get("order_id") and user_text:
            try:
                database.add_order_message(int(st["order_id"]), "in", user_text)
            except Exception:
                logger.exception("Не удалось сохранить входящее сообщение (description)")

        # ВАЖНО: не автосабмитим. Возвращаемся в review.
        await send_step(message, "Описание добавлено ✅", review_keyboard())
        return


async def on_file(message: Message, state: FSMContext) -> None:
    st = await state.get_data()
    order_id = int(st.get("order_id", 0) or 0)
    if not order_id:
        return

    tg_file_id = None
    file_unique_id = None
    file_name = None
    file_type = None

    if message.document:
        tg_file_id = message.document.file_id
        file_unique_id = message.document.file_unique_id
        file_name = message.document.file_name
        file_type = "document"
    elif message.photo:
        tg_file_id = message.photo[-1].file_id
        file_unique_id = message.photo[-1].file_unique_id
        file_name = f"photo_{tg_file_id}.jpg"
        file_type = "photo"
    else:
        return

    try:
        database.add_order_file(order_id, tg_file_id, file_unique_id, file_name, file_type)
    except Exception:
        logger.exception("Не удалось записать файл в БД")

    try:
        f = await message.bot.get_file(tg_file_id)
        dst = UPLOADS_DIR / f"{order_id}_{Path(file_name or tg_file_id).name}"
        await message.bot.download_file(f.file_path, destination=dst)
    except Exception:
        logger.exception("Не удалось скачать файл локально")

    payload: dict[str, Any] = st.get("payload", {})
    payload["file"] = file_name or "файл"
    pending_files: list[dict[str, str]] = st.get("pending_files", [])
    pending_files.append({"file_id": tg_file_id, "file_type": file_type or ""})
    await state.update_data(payload=payload, pending_files=pending_files)
    await persist(state)

    fake_cb = CallbackQuery(id="0", from_user=message.from_user, chat_instance="0", message=message, data="")
    await render_step(fake_cb, state, "review")


async def on_review(cb: CallbackQuery, state: FSMContext) -> None:
    action = (cb.data or "").split(":", 1)[1] if cb.data else ""
    if action == "add_description":
        await render_step(cb, state, "description")
        return
    if action == "send":
        if cb.message:
            await submit_order(cb.message, state)
        await cb.answer()
        return
    await cb.answer()


async def handle_internal_send_message(request: web.Request) -> web.Response:
    key = request.headers.get("X-Internal-Key", "")
    if not key or key != settings.internal_api_key:
        return web.json_response({"detail": "Unauthorized"}, status=401)

    try:
        data = await request.json()
    except Exception:
        return web.json_response({"detail": "Bad JSON"}, status=400)

    user_id = int(data.get("user_id", 0) or 0)
    text = str(data.get("text", "") or "").strip()
    order_id = int(data.get("order_id", 0) or 0)

    if not user_id or not text:
        return web.json_response({"detail": "user_id и text обязательны"}, status=400)

    bot: Bot = request.app["bot"]
    try:
        await bot.send_message(chat_id=user_id, text=text)
    except Exception:
        logger.exception("Не удалось отправить сообщение пользователю")
        return web.json_response({"detail": "Telegram send failed"}, status=400)

    if order_id:
        try:
            database.add_order_message(order_id, "out", text)
        except Exception:
            logger.exception("Не удалось сохранить сообщение в БД")

    return web.json_response({"ok": True})


async def start_internal_api(bot: Bot) -> web.AppRunner:
    app = web.Application()
    app["bot"] = bot
    app.router.add_post("/internal/sendMessage", handle_internal_send_message)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host=settings.internal_api_host, port=settings.internal_api_port)
    await site.start()
    return runner


async def main() -> None:
    database.init_db_if_needed()

    bot = Bot(token=settings.bot_token)
    dp = Dispatcher(storage=MemoryStorage())

    dp.message.register(on_start, CommandStart())
    dp.callback_query.register(on_menu, F.data.startswith("menu:"))
    dp.callback_query.register(on_nav, F.data.startswith("nav:"))
    dp.callback_query.register(on_about, F.data.startswith("about:"))
    dp.callback_query.register(on_set, F.data.startswith("set:"))
    dp.callback_query.register(on_review, F.data.startswith("review:"))

    dp.message.register(on_text, F.text)
    dp.message.register(
        on_file,
        F.content_type.in_({ContentType.DOCUMENT, ContentType.PHOTO}),
    )

    runner = await start_internal_api(bot)
    delivery_task = asyncio.create_task(telegram_delivery_worker(bot))

    try:
        await dp.start_polling(bot)
    finally:
        delivery_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await delivery_task
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
