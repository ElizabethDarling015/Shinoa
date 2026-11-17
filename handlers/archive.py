"""
Личный архив: заметки, идеи, вложения.

«📝 Новая заметка» / /idea — создание в один экран:
    1. текст и/или файлы (длинный текст — несколькими сообщениями, файлы — можно альбомом),
    2. название,
    3. теги (или «Без тегов»).
  Каждое присланное сообщение Шиноа забирает в заметку и удаляет из чата,
  а экран создания редактирует на месте. Отмена — кнопкой.
Фото/видео/голосовое/аудио/документ, присланные вне шагов, сохраняются сразу
(теги — #хэштегами в подписи), альбом — одной заметкой.
«📂 Все заметки» — список по 8 штук на странице, кнопки по две в ряд.
Карточка: ✏️ Редактировать | 🗑 Удалить; файлы заметки — ниже, каждый
отдельным сообщением с «Закрыть». Файлов в заметке может быть несколько
(таблица archive_files).
Редактирование — раздельно: текст / название / теги / файлы (см. EditNote).
«🔍 Поиск» — запрос + фильтры (тип, теги, период), см. ArchiveSearch.
Просто число — открыть заметку с таким номером.

Текст хранится вместе с оформлением (entities) и отправляется обратно через
параметр entities, а не HTML — см. services/archive_format.py.
"""

import asyncio
import logging
import math
import re
from datetime import datetime, timedelta

import pytz
from aiogram import Router, F, Bot
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, MessageEntity,
)
from aiogram.utils.formatting import Text, Bold, Code, Italic

import database as db
from config import DEFAULT_TIMEZONE
from services import archive_format as af

logger = logging.getLogger(__name__)
router = Router()

PAGE_SIZE = 8
TITLE_MAX = 200           # длина названия при сохранении
LIST_TITLE_MAX = 60       # в тексте списка
BUTTON_TITLE_MAX = 24     # на кнопке списка (две кнопки в ряд)
SAVED_PREVIEW = 300       # превью текста на экране «Заметка сохранена»


class SaveIdea(StatesGroup):
    content = State()
    title = State()
    tags = State()


TYPE_EMOJI = {
    "idea": "💡",
    "note": "📝",
    "voice": "🎙",
    "photo": "🖼",
    "document": "📄",
    "video": "🎬",
    "audio": "🎵",
    "video_note": "📹",
    "animation": "🎞",
}

TYPE_NAME = {
    "idea": "Идея",
    "note": "Заметка",
    "voice": "Голосовое",
    "photo": "Фото",
    "document": "Документ",
    "video": "Видео",
    "audio": "Аудио",
    "video_note": "Кружок",
    "animation": "GIF",
}

MEDIA_TYPES = {"voice", "photo", "document", "video", "audio", "video_note", "animation"}

# Сообщения одного длинного текста приходят почти одновременно и
# обрабатываются параллельно — без блокировки куски затирали бы друг друга
# в FSM-данных.
_chat_locks: dict[int, asyncio.Lock] = {}


def _lock(chat_id: int) -> asyncio.Lock:
    lock = _chat_locks.get(chat_id)
    if lock is None:
        lock = _chat_locks[chat_id] = asyncio.Lock()
    return lock


def _not_command(message: Message) -> bool:
    """Команды (/start, /idea...) не должны становиться текстом заметки."""
    return not (message.text or "").startswith("/")


# ──────────────────────────────────────────────────────────
# Общие помощники
# ──────────────────────────────────────────────────────────

def _cut(value: str, limit: int) -> str:
    value = value or ""
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


def _title(item: dict) -> str:
    return item.get("title") or "Без названия"


def _tags_str(tags: list | None) -> str:
    return " ".join(f"#{t}" for t in (tags or []))


def _parse_tags(raw: str) -> list[str]:
    """«vps, #сервер,идеи» → ['vps', 'сервер', 'идеи']"""
    tags = []
    for part in raw.replace("\n", ",").split(","):
        tag = part.strip().lstrip("#").strip().lower()
        if tag and tag not in tags:
            tags.append(tag)
    return tags


def _extract_tags(text: str) -> list[str]:
    tags = []
    for word in text.split():
        if word.startswith("#") and len(word) > 1:
            tag = word.lstrip("#").lower()
            if tag not in tags:
                tags.append(tag)
    return tags


def _clean_caption(text: str) -> str:
    return " ".join(w for w in text.split() if not w.startswith("#")).strip()


def _extract_media(message: Message) -> dict | None:
    """Вложение сообщения: {'type', 'file_id', 'name'} или None."""
    # animation проверяется раньше document: у GIF заполнены оба поля
    if message.photo:
        return {"type": "photo", "file_id": message.photo[-1].file_id, "name": None}
    if message.animation:
        return {"type": "animation", "file_id": message.animation.file_id, "name": None}
    if message.video:
        return {"type": "video", "file_id": message.video.file_id,
                "name": message.video.file_name}
    if message.voice:
        return {"type": "voice", "file_id": message.voice.file_id, "name": None}
    if message.audio:
        a = message.audio
        name = " — ".join(x for x in (a.performer, a.title) if x) or a.file_name
        return {"type": "audio", "file_id": a.file_id, "name": name}
    if message.video_note:
        return {"type": "video_note", "file_id": message.video_note.file_id, "name": None}
    if message.document:
        return {"type": "document", "file_id": message.document.file_id,
                "name": message.document.file_name}
    return None


async def _user_tz(chat_id: int):
    user = await db.get_user(chat_id)
    name = (user or {}).get("timezone") or DEFAULT_TIMEZONE
    try:
        return pytz.timezone(name)
    except pytz.UnknownTimeZoneError:
        return pytz.timezone(DEFAULT_TIMEZONE)


def _fmt_date(created_at: str | None, tz) -> str:
    """created_at хранится в UTC (datetime('now')) — показываем в поясе из настроек."""
    if not created_at:
        return ""
    try:
        dt = datetime.strptime(created_at[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return created_at[:16]
    return pytz.utc.localize(dt).astimezone(tz).strftime("%d.%m.%Y %H:%M")


def _nav_row() -> list[InlineKeyboardButton]:
    return [
        InlineKeyboardButton(text="⬅️ Назад в архив", callback_data="start_idea"),
        InlineKeyboardButton(text="🏠 На главную", callback_data="start_main"),
    ]


def _grid(buttons: list[InlineKeyboardButton]) -> list[list[InlineKeyboardButton]]:
    """Кнопки по две в ряд; у нечётной последней — заглушка ➖ для ровной сетки."""
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    if rows and len(rows[-1]) == 1:
        rows[-1].append(InlineKeyboardButton(text="➖", callback_data="idea_noop"))
    return rows


LIST_SEPARATOR = "━" * 16
LIST_TAGS_MAX = 80


def _list_entry(item: dict, tz) -> list:
    """
    Одна заметка в тексте списка:
        💡 Название | #тег #тег
        📅 17.11.2026 11:39
        ━━━━━━━━━━━━━━━━
    """
    emoji = TYPE_EMOJI.get(item["type"], "📌")
    parts = [f"{emoji} ", Bold(_cut(_title(item), LIST_TITLE_MAX))]
    tags = _tags_str(item.get("tags"))
    if tags:
        parts.append(f" | {_cut(tags, LIST_TAGS_MAX)}")
    parts.append(f"\n📅 {_fmt_date(item.get('created_at'), tz)}\n{LIST_SEPARATOR}\n")
    return parts


def _item_button(item: dict, back: str) -> InlineKeyboardButton:
    emoji = TYPE_EMOJI.get(item["type"], "📌")
    return InlineKeyboardButton(
        text=f"{emoji} {_cut(_title(item), BUTTON_TITLE_MAX)}",
        callback_data=f"view_item:{item['id']}:{back}",
    )


# «Точка возврата» из карточки/редактирования: "3" — страница 3 списка всех
# заметок, "s3" — страница 3 результатов поиска.
_BACK_RE = re.compile(r"^s?\d+$")


def _back_token(raw: str | None) -> str:
    return raw if raw and _BACK_RE.match(raw) else "0"


def _back_cb(back: str) -> str:
    return f"srch_page:{back[1:]}" if back.startswith("s") else f"idea_page:{back}"


async def _render_back(chat_id: int, back: str):
    """→ (text, entities, keyboard) экрана, куда ведёт точка возврата."""
    if back.startswith("s"):
        return await _render_search_results(chat_id, int(back[1:]))
    text, entities, kb, _ = await _render_list(chat_id, int(back))
    return text, entities, kb


async def _show_back(message: Message, chat_id: int, back: str) -> None:
    text, entities, kb = await _render_back(chat_id, back)
    await _edit(message, text, entities, kb)


def _close_kb() -> InlineKeyboardMarkup:
    # close_message обрабатывается в handlers/list_tasks.py (delete_or_stub)
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Закрыть", callback_data="close_message")]
    ])


async def _edit(message: Message, text: str, entities: list[MessageEntity],
                kb: InlineKeyboardMarkup) -> None:
    """Редактирует экран; если нельзя — присылает новый."""
    try:
        await message.edit_text(text=text, entities=entities, parse_mode=None,
                                reply_markup=kb)
    except TelegramBadRequest as e:
        if "message is not modified" in str(e).lower():
            return
        logger.warning("Архив: не удалось отредактировать экран: %s", e)
        await message.answer(text=text, entities=entities, parse_mode=None,
                             reply_markup=kb)


# Паузы перед повторными попытками удалить сообщение, если связь с
# api.telegram.org оборвалась (Connection reset, таймаут). Повторы идут в фоне —
# экран создания/редактирования не ждёт их.
DELETE_RETRY_DELAYS = (2, 5, 15, 60)
_delete_tasks: set[asyncio.Task] = set()


async def _delete_message(bot: Bot, chat_id: int, message_id: int) -> None:
    """
    Удаляет сообщение. При сетевой ошибке или флуд-лимите — повторяет в фоне.
    Если Telegram ответил отказом (сообщения уже нет, старше 48 часов) —
    не повторяем: это не исправится.
    """
    try:
        await bot.delete_message(chat_id, message_id)
    except (TelegramNetworkError, TelegramRetryAfter) as e:
        logger.info("Архив: сообщение %s не удалено (%s) — повторю в фоне", message_id, e)
        task = asyncio.create_task(_delete_retry(bot, chat_id, message_id))
        _delete_tasks.add(task)
        task.add_done_callback(_delete_tasks.discard)
    except Exception as e:
        logger.info("Архив: не удалось удалить сообщение %s: %s", message_id, e)


async def _delete_retry(bot: Bot, chat_id: int, message_id: int) -> None:
    for delay in DELETE_RETRY_DELAYS:
        await asyncio.sleep(delay)
        try:
            await bot.delete_message(chat_id, message_id)
            logger.info("Архив: сообщение %s удалено с повторной попытки", message_id)
            return
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
        except TelegramNetworkError:
            continue
        except Exception as e:
            logger.info("Архив: сообщение %s удалить не удалось: %s", message_id, e)
            return
    logger.warning("Архив: сообщение %s так и не удалено — нет связи с Telegram", message_id)


async def _drop(message: Message) -> None:
    await _delete_message(message.bot, message.chat.id, message.message_id)


# ──────────────────────────────────────────────────────────
# Список заметок (постранично)
# ──────────────────────────────────────────────────────────

async def _render_list(chat_id: int, page: int):
    """→ (text, entities, keyboard, page) — page уже приведён в допустимые рамки."""
    total = await db.count_items(chat_id)
    if total == 0:
        text, entities = Text(
            "📂 ", Bold("Архив пуст"), "\n\n",
            "У тебя пока нет сохранённых заметок или идей.🙄",
        ).render()
        return text, entities, InlineKeyboardMarkup(inline_keyboard=[_nav_row()]), 0

    pages = math.ceil(total / PAGE_SIZE)
    page = min(max(page, 0), pages - 1)
    items = await db.get_items_page(chat_id, page * PAGE_SIZE, PAGE_SIZE)

    tz = await _user_tz(chat_id)
    lines = ["📂 ", Bold("Твои заметки"), f" (всего {total})\n\n"]
    for item in items:
        lines += _list_entry(item, tz)
    rows = _grid([_item_button(item, str(page)) for item in items])

    if pages > 1:
        pager = []
        if page > 0:
            pager.append(InlineKeyboardButton(text="◀️", callback_data=f"idea_page:{page - 1}"))
        pager.append(InlineKeyboardButton(text=f"{page + 1} / {pages}", callback_data="idea_noop"))
        if page < pages - 1:
            pager.append(InlineKeyboardButton(text="▶️", callback_data=f"idea_page:{page + 1}"))
        rows.append(pager)
    rows.append(_nav_row())

    text, entities = Text(*lines).render()
    return text, entities, InlineKeyboardMarkup(inline_keyboard=rows), page


async def _show_list(message: Message, chat_id: int, page: int) -> None:
    text, entities, kb, _ = await _render_list(chat_id, page)
    await _edit(message, text, entities, kb)


@router.callback_query(F.data == "idea_all")
async def cb_idea_all(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.answer()
    await _show_list(call.message, call.message.chat.id, 0)


@router.callback_query(F.data.startswith("idea_page:"))
async def cb_idea_page(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.answer()
    try:
        page = int(call.data.split(":")[1])
    except (IndexError, ValueError):
        page = 0
    await _show_list(call.message, call.message.chat.id, page)


@router.callback_query(F.data == "idea_noop")
async def cb_idea_noop(call: CallbackQuery):
    await call.answer()


# ──────────────────────────────────────────────────────────
# Карточка заметки
# ──────────────────────────────────────────────────────────

def _files_label(files: list[dict]) -> str:
    """«🖼 Фото» для одного файла, «📎 Файлов: 3 (🖼×2 🎬×1)» для нескольких."""
    if not files:
        return ""
    if len(files) == 1:
        t = files[0]["type"]
        return f"{TYPE_EMOJI.get(t, '📎')} {TYPE_NAME.get(t, 'Файл')}"
    counts: dict[str, int] = {}
    for f in files:
        counts[f["type"]] = counts.get(f["type"], 0) + 1
    detail = " ".join(f"{TYPE_EMOJI.get(t, '📎')}×{n}" for t, n in counts.items())
    return f"📎 Файлов: {len(files)} ({detail})"


def _card_header(item: dict, date: str) -> Text:
    emoji = TYPE_EMOJI.get(item["type"], "📌")
    parts = [f"{emoji} ", Bold(_cut(_title(item), TITLE_MAX)), "  ", Code(f"[#{item['id']}]"), "\n",
             f"📅 {date}"]
    tags = _tags_str(item.get("tags"))
    if tags:
        parts.append(f"   🏷 {tags}")
    files_label = _files_label(item.get("files") or [])
    if files_label:
        parts += ["\n", files_label]
    parts.append("\n\n")
    if not item.get("text"):
        parts.append(Italic("Текста нет"))
    return Text(*parts)


async def _render_card(item: dict, chat_id: int, back: str, part: int):
    """→ (text, entities, keyboard). Длинный текст делится на части ◀️ 1/3 ▶️."""
    tz = await _user_tz(chat_id)
    head = _card_header(item, _fmt_date(item.get("created_at"), tz)).render()

    body_text = item.get("text") or ""
    body_entities = af.entities_from_json(item.get("entities"))
    budget = af.MESSAGE_LIMIT - af.utf16_len(head[0]) - af.SAFETY_MARGIN
    parts = af.split_text(body_text, body_entities, budget) if body_text else [("", [])]
    part = min(max(part, 0), len(parts) - 1)

    text, entities = af.concat(head, parts[part])

    item_id = item["id"]
    rows = []
    if len(parts) > 1:
        pager = []
        if part > 0:
            pager.append(InlineKeyboardButton(
                text="◀️", callback_data=f"view_item:{item_id}:{back}:{part - 1}"))
        pager.append(InlineKeyboardButton(text=f"{part + 1} / {len(parts)}", callback_data="idea_noop"))
        if part < len(parts) - 1:
            pager.append(InlineKeyboardButton(
                text="▶️", callback_data=f"view_item:{item_id}:{back}:{part + 1}"))
        rows.append(pager)
    rows.append([
        InlineKeyboardButton(text="✏️ Редактировать", callback_data=f"edit_item:{item_id}:{back}"),
        InlineKeyboardButton(text="🗑 Удалить", callback_data=f"delete_item:{item_id}:{back}"),
    ])
    rows.append([
        InlineKeyboardButton(text="⬅️ К списку заметок", callback_data=_back_cb(back)),
        InlineKeyboardButton(text="🏠 На главную", callback_data="start_main"),
    ])
    return text, entities, InlineKeyboardMarkup(inline_keyboard=rows)


async def _send_file(bot: Bot, chat_id: int, item: dict, f: dict, index: int, total: int,
                     kb: InlineKeyboardMarkup) -> int | None:
    """Один файл заметки отдельным сообщением. → message_id или None."""
    emoji = TYPE_EMOJI.get(f["type"], "📎")
    head = [f"{emoji} ", Bold(_cut(_title(item), 900)), "  ", Code(f"[#{item['id']}]")]
    if total > 1:
        head.append(f"  ·  файл {index}/{total}")
    kw = Text(*head).as_kwargs(text_key="caption", entities_key="caption_entities")
    senders = {
        "photo": (bot.send_photo, "photo"),
        "video": (bot.send_video, "video"),
        "animation": (bot.send_animation, "animation"),
        "voice": (bot.send_voice, "voice"),
        "audio": (bot.send_audio, "audio"),
        "document": (bot.send_document, "document"),
    }
    try:
        if f["type"] == "video_note":
            # у кружков подписи не бывает
            msg = await bot.send_video_note(chat_id, video_note=f["file_id"], reply_markup=kb)
        elif f["type"] in senders:
            method, key = senders[f["type"]]
            msg = await method(chat_id, **{key: f["file_id"]}, reply_markup=kb, **kw)
        else:
            return None
        return msg.message_id
    except TelegramBadRequest as e:
        logger.warning("Архив: не удалось отправить файл %s заметки #%s: %s", f.get("id"), item["id"], e)
        return None


async def _send_files(bot: Bot, chat_id: int, item: dict) -> None:
    """Все файлы заметки ниже карточки — каждый отдельным сообщением с «Закрыть»."""
    files = item.get("files") or []
    for i, f in enumerate(files, 1):
        await _send_file(bot, chat_id, item, f, i, len(files), _close_kb())


def _parse_view(data: str) -> tuple[int, str, int | None]:
    """view_item:<id>[:<точка возврата>[:<часть текста>]]"""
    parts = data.split(":")
    item_id = int(parts[1])
    back = _back_token(parts[2] if len(parts) > 2 else None)
    part = int(parts[3]) if len(parts) > 3 else None
    return item_id, back, part


def _parse_id_back(data: str) -> tuple[int, str]:
    """<префикс>:<id>[:<точка возврата>]"""
    parts = data.split(":")
    return int(parts[1]), _back_token(parts[2] if len(parts) > 2 else None)


@router.callback_query(F.data.startswith("view_item:"))
async def cb_view_item(call: CallbackQuery, state: FSMContext):
    await state.clear()
    try:
        item_id, back, part = _parse_view(call.data)
    except (IndexError, ValueError):
        await call.answer()
        return
    chat_id = call.message.chat.id
    item = await db.get_item_by_id(item_id, chat_id)
    if not item:
        await call.answer("⚠️ Заметка не найдена или была удалена🙄", show_alert=True)
        await _show_back(call.message, chat_id, back)
        return

    await call.answer()
    text, entities, kb = await _render_card(item, chat_id, back, part or 0)
    await _edit(call.message, text, entities, kb)

    # Открытие карточки (без номера части) — файлы сразу ниже отдельными
    # сообщениями. Листание частей текста их повторно не присылает.
    if part is None:
        await _send_files(call.bot, chat_id, item)


@router.callback_query(F.data.startswith("item_media:"))
async def cb_item_media(call: CallbackQuery):
    """Кнопка «📎 Показать вложение» со старых карточек (до патча 0002)."""
    try:
        item_id = int(call.data.split(":")[1])
    except (IndexError, ValueError):
        await call.answer()
        return
    item = await db.get_item_by_id(item_id, call.message.chat.id)
    if not item:
        await call.answer("⚠️ Заметка не найдена или была удалена🙄", show_alert=True)
        return
    await call.answer()
    await _send_files(call.bot, call.message.chat.id, item)


# ──────────────────────────────────────────────────────────
# Удаление (с подтверждением в том же сообщении)
# ──────────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("delete_item:"))
async def cb_delete_item(call: CallbackQuery):
    try:
        item_id, back = _parse_id_back(call.data)
    except (IndexError, ValueError):
        await call.answer()
        return
    item = await db.get_item_by_id(item_id, call.message.chat.id)
    if not item:
        await call.answer("⚠️ Заметка не найдена или уже удалена🙄", show_alert=True)
        await _show_back(call.message, call.message.chat.id, back)
        return

    await call.answer()
    emoji = TYPE_EMOJI.get(item["type"], "📌")
    text, entities = Text(
        "🗑 ", Bold("Удалить заметку?"), "\n\n",
        f"{emoji} ", Bold(_cut(_title(item), TITLE_MAX)), "  ", Code(f"[#{item_id}]"),
    ).render()
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Да, удалить", callback_data=f"delete_yes:{item_id}:{back}"),
        InlineKeyboardButton(text="↩️ Нет", callback_data=f"view_item:{item_id}:{back}:0"),
    ]])
    await _edit(call.message, text, entities, kb)


@router.callback_query(F.data.startswith("delete_yes:"))
async def cb_delete_yes(call: CallbackQuery):
    try:
        item_id, back = _parse_id_back(call.data)
    except (IndexError, ValueError):
        await call.answer()
        return
    chat_id = call.message.chat.id
    if await db.delete_item(item_id, chat_id):
        await call.answer("🗑 Заметка удалена", show_alert=True)
    else:
        await call.answer("⚠️ Заметка не найдена или уже удалена🙄", show_alert=True)
    await _show_back(call.message, chat_id, back)


# ──────────────────────────────────────────────────────────
# Просто число — открыть заметку с таким номером
# ──────────────────────────────────────────────────────────

@router.message(StateFilter(None), F.text.regexp(r"^\d+$"))
async def handle_just_number(message: Message):
    """
    Только когда ни один раздел не ждёт ответа (StateFilter(None)), и если
    заметки с таким номером нет — сообщение уходит дальше другим разделам,
    а не проглатывается молча.
    """
    chat_id = message.chat.id
    item = await db.get_item_by_id(int(message.text), chat_id)
    if not item:
        raise SkipHandler()

    await _drop(message)
    text, entities, kb = await _render_card(item, chat_id, "0", 0)
    await message.answer(text=text, entities=entities, parse_mode=None, reply_markup=kb)
    await _send_files(message.bot, chat_id, item)


# ──────────────────────────────────────────────────────────
# Создание заметки: текст/вложение → название → теги
# ──────────────────────────────────────────────────────────

def _pieces_summary(data: dict) -> tuple[int, int]:
    pieces = data.get("pieces") or []
    return len(pieces), sum(af.utf16_len(p["text"]) for p in pieces)


def _content_screen(data: dict) -> tuple[Text, InlineKeyboardMarkup]:
    count, length = _pieces_summary(data)
    media = data.get("media") or []
    parts = [
        "📝 ", Bold("Новая заметка"), "\n\n",
        "1️⃣ Пришли ", Bold("текст"), " и/или ", Bold("файлы"),
        ": фото, видео, голосовое, аудио, документ (можно альбомом). "
        "Оформление и блоки кода сохранятся.\n",
        Italic("Длинный текст можно прислать несколькими сообщениями — я соберу их в одну заметку."),
    ]
    if count or media:
        parts += ["\n\n", "📥 ", Bold("Получено:")]
        if count:
            parts.append(f"\n• текст — {count} {_plural(count, 'часть', 'части', 'частей')}, {length} симв.")
        if media:
            parts.append(f"\n• {_files_label(media)}")
        parts += ["\n\n", "Когда всё отправлено — жми ", Bold("«➡️ Далее»"), "."]
    if data.get("warn"):
        parts += ["\n\n", data["warn"]]

    rows = []
    if count or media:
        rows.append([InlineKeyboardButton(text="➡️ Далее", callback_data="idea_next")])
    rows.append([InlineKeyboardButton(text="❌ Отмена", callback_data="start_idea")])
    return Text(*parts), InlineKeyboardMarkup(inline_keyboard=rows)


def _title_screen(data: dict) -> tuple[Text, InlineKeyboardMarkup]:
    parts = [
        "📝 ", Bold("Новая заметка"), "\n\n",
        "2️⃣ Теперь введи ", Bold("название"), " заметки:\n\n",
        Italic("Например: Идея для проекта, Конфиг nginx"),
    ]
    if data.get("warn"):
        parts += ["\n\n", data["warn"]]
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отмена", callback_data="start_idea")]
    ])
    return Text(*parts), kb


def _tags_screen(data: dict) -> tuple[Text, InlineKeyboardMarkup]:
    parts = [
        "📝 ", Bold("Новая заметка"), "  —  ", Bold(_cut(data.get("title") or "", 100)), "\n\n",
        "3️⃣ Добавь ", Bold("теги"), " через запятую:\n\n",
        Italic("Например: vps, сервер, код"),
    ]
    if data.get("warn"):
        parts += ["\n\n", data["warn"]]
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⏭ Без тегов", callback_data="idea_notags")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="start_idea")],
    ])
    return Text(*parts), kb


def _plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


async def _show_screen(bot: Bot, chat_id: int, state: FSMContext,
                       content: Text, kb: InlineKeyboardMarkup) -> None:
    """Перерисовывает экран создания (одно сообщение); если его нет — присылает новый."""
    data = await state.get_data()
    screen_id = data.get("screen_id")
    kwargs = content.as_kwargs()
    if screen_id:
        try:
            await bot.edit_message_text(chat_id=chat_id, message_id=screen_id,
                                        reply_markup=kb, **kwargs)
            return
        except TelegramBadRequest as e:
            if "message is not modified" in str(e).lower():
                return
            logger.info("Архив: экран создания не отредактировать, шлю новый: %s", e)
    msg = await bot.send_message(chat_id, reply_markup=kb, **kwargs)
    await state.update_data(screen_id=msg.message_id)


async def _start_new(bot: Bot, chat_id: int, state: FSMContext, screen_id: int | None):
    await state.clear()
    await state.set_state(SaveIdea.content)
    await state.update_data(screen_id=screen_id, pieces=[], media=[], warn=None)
    content, kb = _content_screen(await state.get_data())
    await _show_screen(bot, chat_id, state, content, kb)


@router.callback_query(F.data == "idea_new")
async def cb_idea_new(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await _start_new(call.bot, call.message.chat.id, state, call.message.message_id)


@router.message(Command("idea"))
async def cmd_idea(message: Message, state: FSMContext):
    await _drop(message)
    await _start_new(message.bot, message.chat.id, state, None)


@router.message(SaveIdea.content, _not_command)
async def idea_content(message: Message, state: FSMContext):
    chat_id = message.chat.id
    async with _lock(chat_id):
        data = await state.get_data()
        pieces = list(data.get("pieces") or [])
        media = list(data.get("media") or [])
        warn = None

        found = _extract_media(message)
        if message.text is not None:
            text, entities = message.text, message.entities
        else:
            text, entities = message.caption, message.caption_entities

        if found:
            # message_id — чтобы файлы альбома, обработанные параллельно,
            # сохранились в том порядке, в котором их прислали
            media.append({"type": found["type"], "file_id": found["file_id"],
                          "message_id": message.message_id})
        if text:
            pieces.append({
                "message_id": message.message_id,
                "text": text,
                "entities": af.entities_to_dicts(entities),
            })
        if not found and not text:
            warn = "⚠️ Такое сообщение не сохранить — пришли текст или вложение."

        await state.update_data(pieces=pieces, media=media, warn=warn)
        await _drop(message)
        content, kb = _content_screen(await state.get_data())
        await _show_screen(message.bot, chat_id, state, content, kb)


@router.callback_query(SaveIdea.content, F.data == "idea_next")
async def cb_idea_next(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data.get("pieces") and not data.get("media"):
        await call.answer("Сначала пришли текст или вложение", show_alert=True)
        return
    await call.answer()
    await state.set_state(SaveIdea.title)
    await state.update_data(warn=None, screen_id=call.message.message_id)
    content, kb = _title_screen(await state.get_data())
    await _show_screen(call.bot, call.message.chat.id, state, content, kb)


@router.message(SaveIdea.title, _not_command)
async def idea_title(message: Message, state: FSMContext):
    await _drop(message)
    title = (message.text or "").strip()
    if not title:
        await state.update_data(warn="⚠️ Название — только текстом.")
        content, kb = _title_screen(await state.get_data())
        await _show_screen(message.bot, message.chat.id, state, content, kb)
        return
    await state.update_data(title=title[:TITLE_MAX], warn=None)
    await state.set_state(SaveIdea.tags)
    content, kb = _tags_screen(await state.get_data())
    await _show_screen(message.bot, message.chat.id, state, content, kb)


@router.message(SaveIdea.tags, _not_command)
async def idea_tags(message: Message, state: FSMContext):
    await _drop(message)
    raw = (message.text or "").strip()
    if not raw:
        await state.update_data(warn="⚠️ Теги — только текстом, или жми «⏭ Без тегов».")
        content, kb = _tags_screen(await state.get_data())
        await _show_screen(message.bot, message.chat.id, state, content, kb)
        return
    await _finish(message.bot, message.chat.id, state, [] if raw == "-" else _parse_tags(raw))


@router.callback_query(SaveIdea.tags, F.data == "idea_notags")
async def cb_idea_notags(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await state.update_data(screen_id=call.message.message_id)
    await _finish(call.bot, call.message.chat.id, state, [])


async def _finish(bot: Bot, chat_id: int, state: FSMContext, tags: list[str]) -> None:
    data = await state.get_data()
    pieces = sorted(data.get("pieces") or [], key=lambda p: p["message_id"])
    text, entities = af.join_pieces(
        [(p["text"], af.entities_from_dicts(p["entities"])) for p in pieces]
    )
    media = sorted(data.get("media") or [], key=lambda m: m["message_id"])
    title = data.get("title") or "Без названия"

    item_id = await db.save_item(
        chat_id=chat_id,
        item_type=media[0]["type"] if media else "idea",
        title=title,
        text=text or None,
        entities=af.entities_to_json(entities),
        tags=tags,
        files=media,
    )
    screen_id = data.get("screen_id")
    await state.clear()

    emoji = TYPE_EMOJI.get(media[0]["type"], "📎") if media else "💡"
    head = Text(
        f"{emoji} ", Bold("Заметка сохранена!"), "  ", Code(f"[#{item_id}]"), "\n\n",
        "📌 ", Bold(_cut(title, TITLE_MAX)), "\n",
    ).render()
    tail_parts = ["\n", f"🏷 {_tags_str(tags) or 'без тегов'}"]
    if media:
        tail_parts.append(f"\n{_files_label(media)}")
    body = af.preview(text, entities, SAVED_PREVIEW) if text else ("", [])
    message_text, message_entities = af.concat(af.concat(head, body), Text(*tail_parts).render())

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📖 Открыть заметку", callback_data=f"view_item:{item_id}:0")],
        _nav_row(),
    ])
    if screen_id:
        try:
            await bot.edit_message_text(chat_id=chat_id, message_id=screen_id, text=message_text,
                                        entities=message_entities, parse_mode=None, reply_markup=kb)
            return
        except TelegramBadRequest as e:
            logger.info("Архив: экран создания не отредактировать, шлю новый: %s", e)
    await bot.send_message(chat_id, text=message_text, entities=message_entities,
                           parse_mode=None, reply_markup=kb)


# ──────────────────────────────────────────────────────────
# Вложения вне шагов — сохраняются сразу
# ──────────────────────────────────────────────────────────

# Альбом приходит пачкой отдельных сообщений с общим media_group_id —
# собираем их и сохраняем одной заметкой, когда пачка закончилась.
ALBUM_WAIT = 1.5  # сек тишины после последнего файла альбома
_albums: dict[tuple[int, str], dict] = {}


@router.message(
    StateFilter(None),
    F.photo | F.video | F.animation | F.voice | F.audio | F.video_note | F.document,
)
async def handle_media(message: Message):
    media = _extract_media(message)
    if not media:
        raise SkipHandler()
    media["message_id"] = message.message_id

    if not message.media_group_id:
        await _autosave(message.bot, message.chat.id, [media], message.caption or "")
        return

    key = (message.chat.id, message.media_group_id)
    album = _albums.setdefault(key, {"media": [], "caption": "", "task": None})
    album["media"].append(media)
    if message.caption:
        album["caption"] = message.caption
    if album["task"]:
        album["task"].cancel()
    album["task"] = asyncio.create_task(_flush_album(message.bot, key))


async def _flush_album(bot: Bot, key: tuple[int, str]) -> None:
    try:
        await asyncio.sleep(ALBUM_WAIT)
    except asyncio.CancelledError:
        return
    album = _albums.pop(key, None)
    if album:
        await _autosave(bot, key[0], album["media"], album["caption"])


async def _autosave(bot: Bot, chat_id: int, media: list[dict], caption: str) -> None:
    media = sorted(media, key=lambda m: m["message_id"])
    first = media[0]
    tags = _extract_tags(caption)
    clean = _clean_caption(caption)

    if first["type"] in ("photo", "video", "animation", "video_note"):
        # у картинок/видео название — подпись (как было раньше)
        title, text = clean or TYPE_NAME[first["type"]], None
        if len(media) > 1 and not clean:
            title = "Альбом"
    else:
        # у файлов название — имя файла, подпись — текстом заметки
        title, text = first["name"] or TYPE_NAME[first["type"]], clean or None

    item_id = await db.save_item(
        chat_id=chat_id,
        item_type=first["type"],
        title=_cut(title, TITLE_MAX),
        text=text,
        tags=tags,
        files=media,
    )
    parts = [f"✅ Сохранено: {_files_label(media)}  ", Code(f"[#{item_id}]")]
    if tags:
        parts.append(f" {_tags_str(tags)}")
    await bot.send_message(chat_id, **Text(*parts).as_kwargs())


# ──────────────────────────────────────────────────────────
# Редактирование заметки (ID не меняется)
#
# Меню: 📝 Текст | 📌 Название / 🏷 Теги | 📎 Файлы / ⬅️ Назад в заметки | 🏠
# Каждый раздел сохраняется отдельно и возвращает в меню. В разделе «Файлы»
# каждый файл присылается отдельным сообщением с «Удалить | Закрыть», и выйти
# из раздела нельзя, пока на каждом из них не нажата одна из кнопок.
# ──────────────────────────────────────────────────────────

class EditNote(StatesGroup):
    menu = State()
    text = State()
    title = State()
    tags = State()
    files = State()


def _edit_menu_screen(item: dict, data: dict) -> tuple[Text, InlineKeyboardMarkup]:
    text_len = af.utf16_len(item.get("text") or "")
    parts = [
        "✏️ ", Bold("Редактирование"), "  ", Code(f"[#{item['id']}]"), "\n\n",
        "📌 ", Bold(_cut(_title(item), TITLE_MAX)), "\n",
        f"🏷 {_tags_str(item.get('tags')) or 'без тегов'}\n",
        f"📝 {f'текст — {text_len} симв.' if text_len else 'текста нет'}\n",
        _files_label(item.get("files") or []) or "📎 файлов нет",
        "\n\n", "Что меняем?",
    ]
    if data.get("info"):
        parts += ["\n\n", data["info"]]
    item_id = item["id"]
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📝 Текст", callback_data=f"edit_text:{item_id}"),
            InlineKeyboardButton(text="📌 Название", callback_data=f"edit_title:{item_id}"),
        ],
        [
            InlineKeyboardButton(text="🏷 Теги", callback_data=f"edit_tags:{item_id}"),
            InlineKeyboardButton(text="📎 Файлы", callback_data=f"edit_files:{item_id}"),
        ],
        [
            InlineKeyboardButton(text="⬅️ Назад в заметки", callback_data="edit_exit"),
            InlineKeyboardButton(text="🏠 В главное меню", callback_data="start_main"),
        ],
    ])
    return Text(*parts), kb


def _back_kb(*extra_rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        *extra_rows,
        [InlineKeyboardButton(text="↩️ Назад к редактированию", callback_data="edit_back")],
    ])


def _edit_text_screen(item: dict, data: dict) -> tuple[Text, InlineKeyboardMarkup]:
    count, length = _pieces_summary(data)
    parts = ["📝 ", Bold("Новый текст"), "  ", Code(f"[#{item['id']}]"), "\n\n"]
    if item.get("text"):
        parts += ["Текущий текст — ниже отдельным сообщением: скопируй, поправь и пришли обратно. "]
    parts += ["Можно частями. ", Bold("Старый текст заменится целиком.")]
    if count:
        parts += ["\n\n", "📥 ", Bold("Получено:"),
                  f" {count} {_plural(count, 'часть', 'части', 'частей')}, {length} симв.",
                  "\n\n", "Когда всё отправлено — жми ", Bold("«✅ Сохранить»"), "."]
    if data.get("warn"):
        parts += ["\n\n", data["warn"]]
    rows = []
    if count:
        rows.append([InlineKeyboardButton(text="✅ Сохранить", callback_data="edit_text_save")])
    if item.get("text") and item.get("files"):
        # без файлов удалить текст нельзя: пустая заметка = нет заметки
        rows.append([InlineKeyboardButton(text="🗑 Удалить текст", callback_data="edit_text_clear")])
    return Text(*parts), _back_kb(*rows)


def _edit_title_screen(item: dict, data: dict) -> tuple[Text, InlineKeyboardMarkup]:
    parts = [
        "📌 ", Bold("Новое название"), "  ", Code(f"[#{item['id']}]"), "\n\n",
        "Сейчас: ", Code(_cut(_title(item), TITLE_MAX)), "\n",
        Italic("Нажми на название, чтобы скопировать."), "\n\n",
        "Пришли новое название:",
    ]
    if data.get("warn"):
        parts += ["\n\n", data["warn"]]
    return Text(*parts), _back_kb()


def _edit_tags_screen(item: dict, data: dict) -> tuple[Text, InlineKeyboardMarkup]:
    current = ", ".join(item.get("tags") or [])
    parts = ["🏷 ", Bold("Новые теги"), "  ", Code(f"[#{item['id']}]"), "\n\n", "Сейчас: "]
    parts += [Code(current)] if current else [Italic("без тегов")]
    parts += ["\n\n", "Пришли теги через запятую — они заменят текущие:\n",
              Italic("Например: vps, сервер, код")]
    if data.get("warn"):
        parts += ["\n\n", data["warn"]]
    return Text(*parts), _back_kb(
        [InlineKeyboardButton(text="🧹 Убрать все теги", callback_data="edit_tags_clear")]
    )


def _edit_files_screen(item: dict, data: dict) -> tuple[Text, InlineKeyboardMarkup]:
    pending = len(data.get("file_msgs") or {})
    files = item.get("files") or []
    parts = [
        "📎 ", Bold("Файлы заметки"), "  ", Code(f"[#{item['id']}]"), "\n\n",
        _files_label(files) or "Файлов нет", "\n\n",
    ]
    if files:
        parts += ["Каждый файл прислан ниже отдельным сообщением — нажми на нём ",
                  Bold("«🗑 Удалить»"), " или ", Bold("«❌ Закрыть»"), ".\n"]
    parts += ["Чтобы ", Bold("добавить"), " файлы — просто пришли их сюда (можно альбомом)."]
    if pending:
        parts += ["\n\n", f"⏳ Ждут ответа: {pending}"]
    for key in ("info", "warn"):
        if data.get(key):
            parts += ["\n\n", data[key]]
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Готово", callback_data="edit_files_done")]
    ])
    return Text(*parts), kb


async def _edit_item(state: FSMContext, chat_id: int) -> dict | None:
    data = await state.get_data()
    item_id = data.get("item_id")
    return await db.get_item_by_id(item_id, chat_id) if item_id else None


async def _edit_lost(call: CallbackQuery, state: FSMContext) -> None:
    """Заметки больше нет (или редактирование уже закрыто)."""
    data = await state.get_data()
    await state.clear()
    await call.answer("⚠️ Заметка не найдена или редактирование уже закрыто🙄", show_alert=True)
    await _show_back(call.message, call.message.chat.id, _back_token(data.get("back")))


async def _drop_messages(bot: Bot, chat_id: int, message_ids) -> None:
    for mid in message_ids or []:
        await _delete_message(bot, chat_id, int(mid))


async def _to_edit_menu(bot: Bot, chat_id: int, state: FSMContext, info: str | None = None):
    item = await _edit_item(state, chat_id)
    data = await state.get_data()
    await _drop_messages(bot, chat_id, data.get("text_msgs"))
    if not item:
        await state.clear()
        text, entities, kb = await _render_back(chat_id, _back_token(data.get("back")))
        await _show_screen_raw(bot, chat_id, data.get("screen_id"), text, entities, kb)
        return
    await state.set_state(EditNote.menu)
    await state.update_data(pieces=[], text_msgs=[], warn=None, info=info)
    content, kb = _edit_menu_screen(item, await state.get_data())
    await _show_screen(bot, chat_id, state, content, kb)


async def _show_screen_raw(bot: Bot, chat_id: int, screen_id: int | None,
                           text: str, entities: list, kb: InlineKeyboardMarkup) -> None:
    if screen_id:
        try:
            await bot.edit_message_text(chat_id=chat_id, message_id=screen_id, text=text,
                                        entities=entities, parse_mode=None, reply_markup=kb)
            return
        except TelegramBadRequest as e:
            if "message is not modified" in str(e).lower():
                return
    await bot.send_message(chat_id, text=text, entities=entities, parse_mode=None, reply_markup=kb)


async def _rerender(bot: Bot, chat_id: int, state: FSMContext, screen_fn) -> None:
    item = await _edit_item(state, chat_id)
    if item:
        content, kb = screen_fn(item, await state.get_data())
        await _show_screen(bot, chat_id, state, content, kb)


@router.callback_query(F.data.startswith("edit_item:"))
async def cb_edit_item(call: CallbackQuery, state: FSMContext):
    try:
        item_id, back = _parse_id_back(call.data)
    except (IndexError, ValueError):
        await call.answer()
        return
    await state.clear()
    if not await db.get_item_by_id(item_id, call.message.chat.id):
        await state.update_data(back=back)
        await _edit_lost(call, state)
        return
    await call.answer()
    await state.update_data(item_id=item_id, back=back,
                            screen_id=call.message.message_id, file_msgs={})
    await _to_edit_menu(call.bot, call.message.chat.id, state)


@router.callback_query(F.data == "edit_exit")
async def cb_edit_exit(call: CallbackQuery, state: FSMContext):
    """«⬅️ Назад в заметки» — выход из редактирования в список заметок."""
    data = await state.get_data()
    await state.clear()
    await call.answer()
    await _show_back(call.message, call.message.chat.id, _back_token(data.get("back")))


@router.callback_query(StateFilter(EditNote.text, EditNote.title, EditNote.tags), F.data == "edit_back")
async def cb_edit_back(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await state.update_data(screen_id=call.message.message_id)
    await _to_edit_menu(call.bot, call.message.chat.id, state)


@router.message(EditNote.menu, _not_command)
async def edit_menu_stray(message: Message):
    """В меню ничего не ждём — случайные сообщения просто убираем."""
    await _drop(message)


# ── Текст ────────────────────────────────────────────────

@router.callback_query(EditNote.menu, F.data.startswith("edit_text:"))
async def cb_edit_text(call: CallbackQuery, state: FSMContext):
    chat_id = call.message.chat.id
    item = await _edit_item(state, chat_id)
    if not item:
        await _edit_lost(call, state)
        return
    await call.answer()
    await state.set_state(EditNote.text)
    await state.update_data(screen_id=call.message.message_id, pieces=[], warn=None, info=None)
    content, kb = _edit_text_screen(item, await state.get_data())
    await _show_screen(call.bot, chat_id, state, content, kb)

    # Текущий текст — отдельными сообщениями (с оформлением), чтобы его
    # можно было скопировать и прислать исправленным
    text_msgs = []
    if item.get("text"):
        budget = af.MESSAGE_LIMIT - af.SAFETY_MARGIN
        for chunk_text, chunk_entities in af.split_text(
                item["text"], af.entities_from_json(item.get("entities")), budget):
            msg = await call.bot.send_message(chat_id, text=chunk_text, entities=chunk_entities,
                                              parse_mode=None)
            text_msgs.append(msg.message_id)
    await state.update_data(text_msgs=text_msgs)


@router.message(EditNote.text, _not_command)
async def edit_text_piece(message: Message, state: FSMContext):
    chat_id = message.chat.id
    async with _lock(chat_id):
        data = await state.get_data()
        pieces = list(data.get("pieces") or [])
        warn = None
        if message.text is not None:
            text, entities = message.text, message.entities
        else:
            text, entities = message.caption, message.caption_entities
        if _extract_media(message):
            warn = "ℹ️ Файлы добавляются в разделе «📎 Файлы» — здесь взяла только подпись." if text \
                else "⚠️ Файлы добавляются в разделе «📎 Файлы»."
        if text:
            pieces.append({"message_id": message.message_id, "text": text,
                           "entities": af.entities_to_dicts(entities)})
        elif not warn:
            warn = "⚠️ Здесь нужен текст."
        await state.update_data(pieces=pieces, warn=warn)
        await _drop(message)
        await _rerender(message.bot, chat_id, state, _edit_text_screen)


@router.callback_query(EditNote.text, F.data == "edit_text_save")
async def cb_edit_text_save(call: CallbackQuery, state: FSMContext):
    chat_id = call.message.chat.id
    async with _lock(chat_id):
        data = await state.get_data()
        pieces = sorted(data.get("pieces") or [], key=lambda p: p["message_id"])
        if not pieces:
            await call.answer("Сначала пришли новый текст", show_alert=True)
            return
        text, entities = af.join_pieces(
            [(p["text"], af.entities_from_dicts(p["entities"])) for p in pieces])
        ok = await db.update_item(data["item_id"], chat_id, text=text,
                                  entities=af.entities_to_json(entities))
    if not ok:
        await _edit_lost(call, state)
        return
    await call.answer()
    await state.update_data(screen_id=call.message.message_id)
    await _to_edit_menu(call.bot, chat_id, state, info="✅ Текст сохранён")


@router.callback_query(EditNote.text, F.data == "edit_text_clear")
async def cb_edit_text_clear(call: CallbackQuery, state: FSMContext):
    chat_id = call.message.chat.id
    item = await _edit_item(state, chat_id)
    if not item:
        await _edit_lost(call, state)
        return
    if not item.get("files"):
        await call.answer("Без файлов текст удалить нельзя — заметка станет пустой", show_alert=True)
        return
    await db.update_item(item["id"], chat_id, text=None, entities=None)
    await call.answer()
    await state.update_data(screen_id=call.message.message_id)
    await _to_edit_menu(call.bot, chat_id, state, info="🗑 Текст удалён")


# ── Название ─────────────────────────────────────────────

@router.callback_query(EditNote.menu, F.data.startswith("edit_title:"))
async def cb_edit_title(call: CallbackQuery, state: FSMContext):
    item = await _edit_item(state, call.message.chat.id)
    if not item:
        await _edit_lost(call, state)
        return
    await call.answer()
    await state.set_state(EditNote.title)
    await state.update_data(screen_id=call.message.message_id, warn=None, info=None)
    content, kb = _edit_title_screen(item, await state.get_data())
    await _show_screen(call.bot, call.message.chat.id, state, content, kb)


@router.message(EditNote.title, _not_command)
async def edit_title_input(message: Message, state: FSMContext):
    chat_id = message.chat.id
    await _drop(message)
    title = (message.text or "").strip()
    if not title:
        await state.update_data(warn="⚠️ Название — только текстом.")
        await _rerender(message.bot, chat_id, state, _edit_title_screen)
        return
    data = await state.get_data()
    await db.update_item(data["item_id"], chat_id, title=title[:TITLE_MAX])
    await _to_edit_menu(message.bot, chat_id, state, info="✅ Название сохранено")


# ── Теги ─────────────────────────────────────────────────

@router.callback_query(EditNote.menu, F.data.startswith("edit_tags:"))
async def cb_edit_tags(call: CallbackQuery, state: FSMContext):
    item = await _edit_item(state, call.message.chat.id)
    if not item:
        await _edit_lost(call, state)
        return
    await call.answer()
    await state.set_state(EditNote.tags)
    await state.update_data(screen_id=call.message.message_id, warn=None, info=None)
    content, kb = _edit_tags_screen(item, await state.get_data())
    await _show_screen(call.bot, call.message.chat.id, state, content, kb)


@router.message(EditNote.tags, _not_command)
async def edit_tags_input(message: Message, state: FSMContext):
    chat_id = message.chat.id
    await _drop(message)
    raw = (message.text or "").strip()
    if not raw:
        await state.update_data(warn="⚠️ Теги — только текстом.")
        await _rerender(message.bot, chat_id, state, _edit_tags_screen)
        return
    data = await state.get_data()
    tags = [] if raw == "-" else _parse_tags(raw)
    await db.update_item(data["item_id"], chat_id, tags=tags)
    await _to_edit_menu(message.bot, chat_id, state, info="✅ Теги сохранены")


@router.callback_query(EditNote.tags, F.data == "edit_tags_clear")
async def cb_edit_tags_clear(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await db.update_item(data["item_id"], call.message.chat.id, tags=[])
    await call.answer()
    await state.update_data(screen_id=call.message.message_id)
    await _to_edit_menu(call.bot, call.message.chat.id, state, info="🧹 Теги убраны")


# ── Файлы ────────────────────────────────────────────────

def _file_kb(file_row_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🗑 Удалить", callback_data=f"afile_del:{file_row_id}"),
        InlineKeyboardButton(text="❌ Закрыть", callback_data=f"afile_close:{file_row_id}"),
    ]])


@router.callback_query(EditNote.menu, F.data.startswith("edit_files:"))
async def cb_edit_files(call: CallbackQuery, state: FSMContext):
    chat_id = call.message.chat.id
    item = await _edit_item(state, chat_id)
    if not item:
        await _edit_lost(call, state)
        return
    await call.answer()
    await state.set_state(EditNote.files)
    await state.update_data(screen_id=call.message.message_id, warn=None, info=None, file_msgs={})

    files = item.get("files") or []
    file_msgs = {}
    for i, f in enumerate(files, 1):
        mid = await _send_file(call.bot, chat_id, item, f, i, len(files), _file_kb(f["id"]))
        if mid:
            file_msgs[str(mid)] = f["id"]
    warn = None
    if len(file_msgs) < len(files):
        warn = f"⚠️ Не удалось прислать файлов: {len(files) - len(file_msgs)}"
    await state.update_data(file_msgs=file_msgs, warn=warn)
    await _rerender(call.bot, chat_id, state, _edit_files_screen)


@router.message(EditNote.files, _not_command)
async def edit_files_add(message: Message, state: FSMContext):
    chat_id = message.chat.id
    async with _lock(chat_id):
        data = await state.get_data()
        found = _extract_media(message)
        await _drop(message)
        if not found:
            await state.update_data(warn="⚠️ Здесь принимаю только файлы. Текст — в разделе «📝 Текст».",
                                    info=None)
        else:
            await db.add_files(data["item_id"], chat_id, [found])
            added = (data.get("added") or 0) + 1
            await state.update_data(added=added, info=f"➕ Добавлено файлов: {added}", warn=None)
        await _rerender(message.bot, chat_id, state, _edit_files_screen)


@router.callback_query(EditNote.files, F.data == "edit_files_done")
async def cb_edit_files_done(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    pending = len(data.get("file_msgs") or {})
    if pending:
        await call.answer(
            f"Сначала нажми «🗑 Удалить» или «❌ Закрыть» на каждом присланном файле (осталось {pending})",
            show_alert=True,
        )
        return
    await call.answer()
    await state.update_data(screen_id=call.message.message_id, added=0)
    await _to_edit_menu(call.bot, call.message.chat.id, state)


async def _file_resolved(call: CallbackQuery, state: FSMContext, info: str | None) -> None:
    """Файл обработан (удалён/закрыт): убрать из ожидающих и обновить экран «Файлы»."""
    if await state.get_state() != EditNote.files.state:
        return
    data = await state.get_data()
    file_msgs = dict(data.get("file_msgs") or {})
    file_msgs.pop(str(call.message.message_id), None)
    await state.update_data(file_msgs=file_msgs, info=info, warn=None)
    await _rerender(call.bot, call.message.chat.id, state, _edit_files_screen)


@router.callback_query(F.data.startswith("afile_close:"))
async def cb_afile_close(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await _drop(call.message)
    await _file_resolved(call, state, None)


@router.callback_query(F.data.startswith("afile_del:"))
async def cb_afile_del(call: CallbackQuery, state: FSMContext):
    chat_id = call.message.chat.id
    try:
        file_row_id = int(call.data.split(":")[1])
    except (IndexError, ValueError):
        await call.answer()
        return
    result = await db.delete_file(file_row_id, chat_id)
    await _drop(call.message)
    if result is None:
        await call.answer("⚠️ Файл уже удалён", show_alert=True)
        await _file_resolved(call, state, None)
        return

    if not result["item_deleted"]:
        await call.answer("🗑 Файл удалён из заметки", show_alert=True)
        await _file_resolved(call, state, "🗑 Файл удалён")
        return

    # Пустая заметка = нет заметки
    await call.answer("🗑 Файл удалён. В заметке ничего не осталось — заметка удалена.",
                      show_alert=True)
    data = await state.get_data()
    if data.get("item_id") == result["item_id"]:
        await _drop_messages(call.bot, chat_id,
                             [m for m in (data.get("file_msgs") or {}) if m != str(call.message.message_id)])
        await state.clear()
        text, entities, kb = await _render_back(chat_id, _back_token(data.get("back")))
        await _show_screen_raw(call.bot, chat_id, data.get("screen_id"), text, entities, kb)


# ──────────────────────────────────────────────────────────
# Поиск с фильтрами (кнопка «🔍 Поиск» в меню архива)
#
# Экран поиска: присланный текст — запрос (название и текст заметки).
# Фильтры: тип (несколько сразу), теги (заметке достаточно любого из
# отмеченных), период. «🔎 Показать» ищет и без запроса — только по фильтрам.
# Параметры поиска живут в памяти по chat_id: карточка из результатов
# сбрасывает FSM, а вернуться к результатам («К списку заметок») нужно.
# ──────────────────────────────────────────────────────────

class ArchiveSearch(StatesGroup):
    query = State()


SEARCH_TYPES = ["idea", "photo", "video", "voice", "audio", "document", "video_note", "animation"]
SEARCH_TYPE_NAME = {**TYPE_NAME, "idea": "Текст", "voice": "Голосовые", "document": "Документы",
                    "video_note": "Кружки"}
PERIODS = {
    "today": "сегодня",
    "week": "неделя",
    "month": "месяц",
    "year": "год",
    "all": "всё время",
}
TAGS_PAGE_SIZE = 10

_search_params: dict[int, dict] = {}


def _params(chat_id: int) -> dict:
    p = _search_params.get(chat_id)
    if p is None:
        p = _search_params[chat_id] = {"query": None, "types": [], "tags": [], "period": "all"}
    return p


def _reset_params(chat_id: int) -> None:
    _search_params.pop(chat_id, None)


async def _since(chat_id: int, period: str) -> str | None:
    """Начало периода в UTC в формате created_at."""
    if period not in ("today", "week", "month", "year"):
        return None
    tz = await _user_tz(chat_id)
    now = datetime.now(tz)
    if period == "today":
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        start = now - timedelta(days={"week": 7, "month": 30, "year": 365}[period])
    return start.astimezone(pytz.utc).strftime("%Y-%m-%d %H:%M:%S")


def _filters_lines(p: dict, only_set: bool) -> list:
    """Строки с текущими запросом и фильтрами (only_set — только заданные)."""
    lines = []
    if p["query"] or not only_set:
        lines += ["🔤 Запрос: ", Bold(f"«{_cut(p['query'], 100)}»") if p["query"] else "не задан", "\n"]
    if p["types"] or not only_set:
        types = ", ".join(f"{TYPE_EMOJI[t]} {SEARCH_TYPE_NAME[t]}" for t in p["types"]) or "все"
        lines.append(f"📄 Тип: {types}\n")
    if p["tags"] or not only_set:
        lines.append(f"🏷 Теги: {_cut(_tags_str(p['tags']), 200) or 'любые'}\n")
    if p["period"] != "all" or not only_set:
        lines.append(f"📅 Период: {PERIODS.get(p['period'], 'всё время')}\n")
    return lines


def _search_screen(chat_id: int, warn: str | None = None) -> tuple[Text, InlineKeyboardMarkup]:
    p = _params(chat_id)
    parts = [
        "🔍 ", Bold("Поиск по архиву"), "\n\n",
        "Пришли слово или фразу — ищу в названиях и тексте заметок.\n",
        Italic("Можно без запроса: отметь фильтры и жми «🔎 Показать»."), "\n\n",
        *_filters_lines(p, only_set=False),
    ]
    if warn:
        parts += ["\n", warn]
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📄 Тип", callback_data="srch_types"),
            InlineKeyboardButton(text="🏷 Теги", callback_data="srch_tags:0"),
        ],
        [
            InlineKeyboardButton(text="📅 Период", callback_data="srch_period"),
            InlineKeyboardButton(text="🧹 Сбросить", callback_data="srch_reset"),
        ],
        [
            InlineKeyboardButton(text="🔎 Показать", callback_data="srch_page:0"),
            InlineKeyboardButton(text="➖", callback_data="idea_noop"),
        ],
        _nav_row(),
    ])
    return Text(*parts), kb


async def _open_search(call: CallbackQuery, state: FSMContext, warn: str | None = None) -> None:
    """Экран поиска в этом сообщении + ждём текст запроса."""
    await state.clear()
    await state.set_state(ArchiveSearch.query)
    await state.update_data(screen_id=call.message.message_id)
    content, kb = _search_screen(call.message.chat.id, warn)
    await _edit(call.message, *content.render(), kb)


@router.callback_query(F.data == "idea_search")
async def cb_idea_search(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await _open_search(call, state)


@router.callback_query(F.data == "srch_new")
async def cb_search_new(call: CallbackQuery, state: FSMContext):
    _reset_params(call.message.chat.id)
    await call.answer()
    await _open_search(call, state)


@router.callback_query(F.data == "srch_reset")
async def cb_search_reset(call: CallbackQuery, state: FSMContext):
    _reset_params(call.message.chat.id)
    await call.answer("🧹 Запрос и фильтры сброшены")
    await _open_search(call, state)


@router.message(ArchiveSearch.query, _not_command)
async def search_query_input(message: Message, state: FSMContext):
    chat_id = message.chat.id
    await _drop(message)
    data = await state.get_data()
    query = (message.text or "").strip()
    if not query:
        content, kb = _search_screen(chat_id, "⚠️ Запрос — только текстом.")
        await _show_screen_raw(message.bot, chat_id, data.get("screen_id"), *content.render(), kb)
        return
    _params(chat_id)["query"] = query[:200]
    text, entities, kb = await _render_search_results(chat_id, 0)
    await _show_screen_raw(message.bot, chat_id, data.get("screen_id"), text, entities, kb)


# ── Тип ──────────────────────────────────────────────────

def _types_screen(chat_id: int) -> tuple[Text, InlineKeyboardMarkup]:
    selected = _params(chat_id)["types"]
    buttons = [
        InlineKeyboardButton(
            text=f"{'✅ ' if t in selected else ''}{TYPE_EMOJI[t]} {SEARCH_TYPE_NAME[t]}",
            callback_data=f"srch_type:{t}",
        )
        for t in SEARCH_TYPES
    ]
    rows = _grid(buttons)
    rows.append([
        InlineKeyboardButton(text="🧹 Все типы", callback_data="srch_types_clear"),
        InlineKeyboardButton(text="⬅️ Назад к поиску", callback_data="idea_search"),
    ])
    text = Text("📄 ", Bold("Тип заметок"), "\n\n",
                "Отметь один или несколько. Ничего не отмечено — ищу во всех.")
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "srch_types")
async def cb_search_types(call: CallbackQuery):
    await call.answer()
    content, kb = _types_screen(call.message.chat.id)
    await _edit(call.message, *content.render(), kb)


@router.callback_query(F.data.startswith("srch_type:"))
async def cb_search_type_toggle(call: CallbackQuery):
    t = call.data.split(":", 1)[1]
    if t in SEARCH_TYPES:
        types = _params(call.message.chat.id)["types"]
        if t in types:
            types.remove(t)
        else:
            types.append(t)
    await call.answer()
    content, kb = _types_screen(call.message.chat.id)
    await _edit(call.message, *content.render(), kb)


@router.callback_query(F.data == "srch_types_clear")
async def cb_search_types_clear(call: CallbackQuery):
    _params(call.message.chat.id)["types"] = []
    await call.answer()
    content, kb = _types_screen(call.message.chat.id)
    await _edit(call.message, *content.render(), kb)


# ── Теги ─────────────────────────────────────────────────

async def _tags_filter_screen(chat_id: int, page: int) -> tuple[Text, InlineKeyboardMarkup]:
    counts = await db.get_tag_counts(chat_id)
    selected = _params(chat_id)["tags"]
    if not counts:
        return (Text("🏷 ", Bold("Теги"), "\n\n", "У заметок пока нет тегов."),
                InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="⬅️ Назад к поиску", callback_data="idea_search")]]))

    pages = math.ceil(len(counts) / TAGS_PAGE_SIZE)
    page = min(max(page, 0), pages - 1)
    start = page * TAGS_PAGE_SIZE
    buttons = [
        InlineKeyboardButton(
            text=f"{'✅ ' if tag in selected else ''}#{_cut(tag, 20)} ({n})",
            # индекс в общем списке: сам тег может не влезть в 64 байта callback_data
            callback_data=f"srch_tag:{page}:{start + i}",
        )
        for i, (tag, n) in enumerate(counts[start:start + TAGS_PAGE_SIZE])
    ]
    rows = _grid(buttons)
    if pages > 1:
        pager = []
        if page > 0:
            pager.append(InlineKeyboardButton(text="◀️", callback_data=f"srch_tags:{page - 1}"))
        pager.append(InlineKeyboardButton(text=f"{page + 1} / {pages}", callback_data="idea_noop"))
        if page < pages - 1:
            pager.append(InlineKeyboardButton(text="▶️", callback_data=f"srch_tags:{page + 1}"))
        rows.append(pager)
    rows.append([
        InlineKeyboardButton(text="🧹 Любые теги", callback_data=f"srch_tags_clear:{page}"),
        InlineKeyboardButton(text="⬅️ Назад к поиску", callback_data="idea_search"),
    ])
    text = Text("🏷 ", Bold("Теги"), "\n\n",
                "Отметь один или несколько — найду заметки, где есть ", Bold("любой"),
                " из них. Ничего не отмечено — теги не важны.")
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def _page_arg(data: str, index: int = 1) -> int:
    try:
        return int(data.split(":")[index])
    except (IndexError, ValueError):
        return 0


@router.callback_query(F.data.startswith("srch_tags:"))
async def cb_search_tags(call: CallbackQuery):
    await call.answer()
    content, kb = await _tags_filter_screen(call.message.chat.id, _page_arg(call.data))
    await _edit(call.message, *content.render(), kb)


@router.callback_query(F.data.startswith("srch_tag:"))
async def cb_search_tag_toggle(call: CallbackQuery):
    chat_id = call.message.chat.id
    page, index = _page_arg(call.data, 1), _page_arg(call.data, 2)
    counts = await db.get_tag_counts(chat_id)
    if 0 <= index < len(counts):
        tag = counts[index][0]
        tags = _params(chat_id)["tags"]
        if tag in tags:
            tags.remove(tag)
        else:
            tags.append(tag)
    await call.answer()
    content, kb = await _tags_filter_screen(chat_id, page)
    await _edit(call.message, *content.render(), kb)


@router.callback_query(F.data.startswith("srch_tags_clear:"))
async def cb_search_tags_clear(call: CallbackQuery):
    _params(call.message.chat.id)["tags"] = []
    await call.answer()
    content, kb = await _tags_filter_screen(call.message.chat.id, _page_arg(call.data))
    await _edit(call.message, *content.render(), kb)


# ── Период ───────────────────────────────────────────────

@router.callback_query(F.data == "srch_period")
async def cb_search_period(call: CallbackQuery):
    await call.answer()
    current = _params(call.message.chat.id)["period"]
    buttons = [
        InlineKeyboardButton(text=f"{'✅ ' if key == current else ''}{name.capitalize()}",
                             callback_data=f"srch_per:{key}")
        for key, name in PERIODS.items()
    ]
    rows = _grid(buttons)
    rows.append([InlineKeyboardButton(text="⬅️ Назад к поиску", callback_data="idea_search")])
    text = Text("📅 ", Bold("Период"), "\n\n", "За какое время искать заметки?")
    await _edit(call.message, *text.render(), InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("srch_per:"))
async def cb_search_period_set(call: CallbackQuery, state: FSMContext):
    key = call.data.split(":", 1)[1]
    if key in PERIODS:
        _params(call.message.chat.id)["period"] = key
    await call.answer()
    await _open_search(call, state)


# ── Результаты ───────────────────────────────────────────

async def _render_search_results(chat_id: int, page: int):
    """→ (text, entities, keyboard) страницы результатов поиска."""
    p = _params(chat_id)
    since = await _since(chat_id, p["period"])
    page = max(page, 0)
    items, total = await db.search_page(chat_id, query=p["query"], types=p["types"] or None,
                                        tags=p["tags"] or None, since=since,
                                        offset=page * PAGE_SIZE, limit=PAGE_SIZE)
    pages = max(math.ceil(total / PAGE_SIZE), 1)
    if total and page > pages - 1:
        # страница опустела (например, после удаления) — показываем последнюю
        page = pages - 1
        items, total = await db.search_page(chat_id, query=p["query"], types=p["types"] or None,
                                            tags=p["tags"] or None, since=since,
                                            offset=page * PAGE_SIZE, limit=PAGE_SIZE)

    filters = _filters_lines(p, only_set=True)
    if total:
        lines = ["🔍 ", Bold("Результаты поиска"), f" (найдено {total})\n"]
    else:
        lines = ["🔍 ", Bold("Ничего не найдено"), "🙄\n"]
    if filters:
        lines += ["\n", *filters]
    lines.append("\n")
    tz = await _user_tz(chat_id)
    for item in items:
        lines += _list_entry(item, tz)

    rows = _grid([_item_button(item, f"s{page}") for item in items])
    if pages > 1:
        pager = []
        if page > 0:
            pager.append(InlineKeyboardButton(text="◀️", callback_data=f"srch_page:{page - 1}"))
        pager.append(InlineKeyboardButton(text=f"{page + 1} / {pages}", callback_data="idea_noop"))
        if page < pages - 1:
            pager.append(InlineKeyboardButton(text="▶️", callback_data=f"srch_page:{page + 1}"))
        rows.append(pager)
    rows.append([
        InlineKeyboardButton(text="⚙️ Фильтры", callback_data="idea_search"),
        InlineKeyboardButton(text="🔍 Новый поиск", callback_data="srch_new"),
    ])
    rows.append(_nav_row())
    text, entities = Text(*lines).render()
    return text, entities, InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("srch_page:"))
async def cb_search_page(call: CallbackQuery, state: FSMContext):
    await call.answer()
    # на экране результатов тоже можно прислать новый запрос
    await state.clear()
    await state.set_state(ArchiveSearch.query)
    await state.update_data(screen_id=call.message.message_id)
    await _show_back(call.message, call.message.chat.id, f"s{_page_arg(call.data)}")


# ──────────────────────────────────────────────────────────
# /save
# ──────────────────────────────────────────────────────────

@router.message(Command("save"))
async def cmd_save(message: Message):
    await message.answer(**Text(
        "📥 ", Bold("Что сохранить?"), "\n\n",
        "Отправь мне фото, видео, голосовое, аудио или документ — сохраню сразу.\n",
        "• /idea — заметка с текстом (можно с вложением), названием и тегами\n\n",
        Italic("Теги к вложению — в подписи: «отчёт Q3 #работа #финансы»"),
    ).as_kwargs())
