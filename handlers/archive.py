"""
Личный архив: заметки, идеи, вложения.

«📝 Новая заметка» / /idea — создание в один экран:
    1. текст и/или вложение (длинный текст — несколькими сообщениями),
    2. название,
    3. теги (или «Без тегов»).
  Каждое присланное сообщение Шиноа забирает в заметку и удаляет из чата,
  а экран создания редактирует на месте. Отмена — кнопкой.
Фото/видео/голосовое/аудио/документ, присланные вне шагов, сохраняются сразу
(теги — #хэштегами в подписи).
«📂 Все заметки» — список по 8 штук на странице.
/find — поиск по архиву, просто число — открыть заметку с таким номером.

Текст хранится вместе с оформлением (entities) и отправляется обратно через
параметр entities, а не HTML — см. services/archive_format.py.
"""

import asyncio
import logging
import math
from datetime import datetime

import pytz
from aiogram import Router, F, Bot
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.exceptions import TelegramBadRequest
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
BUTTON_TITLE_MAX = 40     # на кнопке списка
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
    """Команды (/start, /find...) не должны становиться текстом заметки."""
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


async def _drop(message: Message) -> None:
    try:
        await message.delete()
    except Exception as e:
        logger.info("Архив: не удалось удалить сообщение: %s", e)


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

    lines = ["📂 ", Bold("Твои заметки"), f" (всего {total})\n"]
    rows = []
    for item in items:
        emoji = TYPE_EMOJI.get(item["type"], "📌")
        tags = _tags_str(item.get("tags"))
        lines += ["\n", f"{emoji} ", Bold(_cut(_title(item), LIST_TITLE_MAX))]
        if tags:
            lines += ["  ", tags]
        rows.append([InlineKeyboardButton(
            text=f"{emoji} {_cut(_title(item), BUTTON_TITLE_MAX)}",
            callback_data=f"view_item:{item['id']}:{page}",
        )])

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

def _card_header(item: dict, date: str) -> Text:
    emoji = TYPE_EMOJI.get(item["type"], "📌")
    parts = [f"{emoji} ", Bold(_cut(_title(item), TITLE_MAX)), "  ", Code(f"[#{item['id']}]"), "\n",
             f"📅 {date}"]
    tags = _tags_str(item.get("tags"))
    if tags:
        parts.append(f"   🏷 {tags}")
    if item["type"] in MEDIA_TYPES:
        parts += ["\n", f"📎 {TYPE_NAME.get(item['type'], 'Вложение')}"]
    parts.append("\n\n")
    if not item.get("text"):
        parts.append(Italic("Текста нет"))
    return Text(*parts)


async def _render_card(item: dict, chat_id: int, list_page: int, part: int):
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
                text="◀️", callback_data=f"view_item:{item_id}:{list_page}:{part - 1}"))
        pager.append(InlineKeyboardButton(text=f"{part + 1} / {len(parts)}", callback_data="idea_noop"))
        if part < len(parts) - 1:
            pager.append(InlineKeyboardButton(
                text="▶️", callback_data=f"view_item:{item_id}:{list_page}:{part + 1}"))
        rows.append(pager)
    if item["type"] in MEDIA_TYPES and item.get("file_id"):
        rows.append([InlineKeyboardButton(text="📎 Показать вложение",
                                          callback_data=f"item_media:{item_id}")])
    rows.append([
        InlineKeyboardButton(text="⬅️ К списку заметок", callback_data=f"idea_page:{list_page}"),
        InlineKeyboardButton(text="🗑 Удалить", callback_data=f"delete_item:{item_id}:{list_page}"),
    ])
    rows.append([InlineKeyboardButton(text="🏠 На главную", callback_data="start_main")])
    return text, entities, InlineKeyboardMarkup(inline_keyboard=rows)


async def _send_media(bot: Bot, chat_id: int, item: dict) -> bool:
    """Отдельное сообщение с вложением заметки и кнопкой «Закрыть»."""
    file_id = item.get("file_id")
    if not file_id:
        return False
    emoji = TYPE_EMOJI.get(item["type"], "📌")
    caption = Text(f"{emoji} ", Bold(_cut(_title(item), 900)), "  ", Code(f"[#{item['id']}]"))
    kw = caption.as_kwargs(text_key="caption", entities_key="caption_entities")
    kb = _close_kb()
    senders = {
        "photo": (bot.send_photo, "photo"),
        "video": (bot.send_video, "video"),
        "animation": (bot.send_animation, "animation"),
        "voice": (bot.send_voice, "voice"),
        "audio": (bot.send_audio, "audio"),
        "document": (bot.send_document, "document"),
    }
    try:
        if item["type"] == "video_note":
            # у кружков подписи не бывает
            await bot.send_video_note(chat_id, video_note=file_id, reply_markup=kb)
        elif item["type"] in senders:
            method, key = senders[item["type"]]
            await method(chat_id, **{key: file_id}, reply_markup=kb, **kw)
        else:
            return False
        return True
    except TelegramBadRequest as e:
        logger.warning("Архив: не удалось отправить вложение #%s: %s", item["id"], e)
        return False


def _parse_view(data: str) -> tuple[int, int, int | None]:
    """view_item:<id>[:<страница списка>[:<часть текста>]]"""
    parts = data.split(":")
    item_id = int(parts[1])
    list_page = int(parts[2]) if len(parts) > 2 else 0
    part = int(parts[3]) if len(parts) > 3 else None
    return item_id, list_page, part


@router.callback_query(F.data.startswith("view_item:"))
async def cb_view_item(call: CallbackQuery, state: FSMContext):
    await state.clear()
    try:
        item_id, list_page, part = _parse_view(call.data)
    except (IndexError, ValueError):
        await call.answer()
        return
    chat_id = call.message.chat.id
    item = await db.get_item_by_id(item_id, chat_id)
    if not item:
        await call.answer("⚠️ Заметка не найдена или была удалена🙄", show_alert=True)
        await _show_list(call.message, chat_id, list_page)
        return

    await call.answer()
    text, entities, kb = await _render_card(item, chat_id, list_page, part or 0)
    await _edit(call.message, text, entities, kb)

    # Открытие из списка (без номера части) — вложение сразу ниже отдельным
    # сообщением. Листание частей текста его повторно не присылает.
    if part is None and item["type"] in MEDIA_TYPES:
        await _send_media(call.bot, chat_id, item)


@router.callback_query(F.data.startswith("item_media:"))
async def cb_item_media(call: CallbackQuery):
    try:
        item_id = int(call.data.split(":")[1])
    except (IndexError, ValueError):
        await call.answer()
        return
    item = await db.get_item_by_id(item_id, call.message.chat.id)
    if not item:
        await call.answer("⚠️ Заметка не найдена или была удалена🙄", show_alert=True)
        return
    if await _send_media(call.bot, call.message.chat.id, item):
        await call.answer()
    else:
        await call.answer("⚠️ Не удалось отправить вложение", show_alert=True)


# ──────────────────────────────────────────────────────────
# Удаление (с подтверждением в том же сообщении)
# ──────────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("delete_item:"))
async def cb_delete_item(call: CallbackQuery):
    parts = call.data.split(":")
    try:
        item_id = int(parts[1])
        list_page = int(parts[2]) if len(parts) > 2 else 0
    except (IndexError, ValueError):
        await call.answer()
        return
    item = await db.get_item_by_id(item_id, call.message.chat.id)
    if not item:
        await call.answer("⚠️ Заметка не найдена или уже удалена🙄", show_alert=True)
        await _show_list(call.message, call.message.chat.id, list_page)
        return

    await call.answer()
    emoji = TYPE_EMOJI.get(item["type"], "📌")
    text, entities = Text(
        "🗑 ", Bold("Удалить заметку?"), "\n\n",
        f"{emoji} ", Bold(_cut(_title(item), TITLE_MAX)), "  ", Code(f"[#{item_id}]"),
    ).render()
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Да, удалить", callback_data=f"delete_yes:{item_id}:{list_page}"),
        InlineKeyboardButton(text="↩️ Нет", callback_data=f"view_item:{item_id}:{list_page}:0"),
    ]])
    await _edit(call.message, text, entities, kb)


@router.callback_query(F.data.startswith("delete_yes:"))
async def cb_delete_yes(call: CallbackQuery):
    parts = call.data.split(":")
    try:
        item_id = int(parts[1])
        list_page = int(parts[2]) if len(parts) > 2 else 0
    except (IndexError, ValueError):
        await call.answer()
        return
    chat_id = call.message.chat.id
    if await db.delete_item(item_id, chat_id):
        await call.answer("🗑 Заметка удалена", show_alert=True)
    else:
        await call.answer("⚠️ Заметка не найдена или уже удалена🙄", show_alert=True)
    await _show_list(call.message, chat_id, list_page)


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
    text, entities, kb = await _render_card(item, chat_id, 0, 0)
    await message.answer(text=text, entities=entities, parse_mode=None, reply_markup=kb)
    if item["type"] in MEDIA_TYPES:
        await _send_media(message.bot, chat_id, item)


# ──────────────────────────────────────────────────────────
# Создание заметки: текст/вложение → название → теги
# ──────────────────────────────────────────────────────────

def _pieces_summary(data: dict) -> tuple[int, int]:
    pieces = data.get("pieces") or []
    return len(pieces), sum(af.utf16_len(p["text"]) for p in pieces)


def _content_screen(data: dict) -> tuple[Text, InlineKeyboardMarkup]:
    count, length = _pieces_summary(data)
    media = data.get("media")
    parts = [
        "📝 ", Bold("Новая заметка"), "\n\n",
        "1️⃣ Пришли ", Bold("текст"), " и/или ", Bold("вложение"),
        ": фото, видео, голосовое, аудио, документ. Оформление и блоки кода сохранятся.\n",
        Italic("Длинный текст можно прислать несколькими сообщениями — я соберу их в одну заметку."),
    ]
    if count or media:
        parts += ["\n\n", "📥 ", Bold("Получено:")]
        if count:
            parts.append(f"\n• текст — {count} {_plural(count, 'часть', 'части', 'частей')}, {length} симв.")
        if media:
            parts.append(f"\n• вложение — {TYPE_EMOJI.get(media['type'], '📎')} "
                         f"{TYPE_NAME.get(media['type'], 'Вложение')}")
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
    await state.update_data(screen_id=screen_id, pieces=[], media=None, warn=None)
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
        media = data.get("media")
        warn = None

        found = _extract_media(message)
        if message.text is not None:
            text, entities = message.text, message.entities
        else:
            text, entities = message.caption, message.caption_entities

        if found:
            if media:
                warn = "ℹ️ В заметке может быть одно вложение — заменила на новое."
            media = found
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
    media = data.get("media")
    title = data.get("title") or "Без названия"

    item_id = await db.save_item(
        chat_id=chat_id,
        item_type=media["type"] if media else "idea",
        title=title,
        text=text or None,
        entities=af.entities_to_json(entities),
        file_id=media["file_id"] if media else None,
        tags=tags,
    )
    screen_id = data.get("screen_id")
    await state.clear()

    emoji = TYPE_EMOJI.get(media["type"], "📎") if media else "💡"
    head = Text(
        f"{emoji} ", Bold("Заметка сохранена!"), "  ", Code(f"[#{item_id}]"), "\n\n",
        "📌 ", Bold(_cut(title, TITLE_MAX)), "\n",
    ).render()
    tail_parts = ["\n", f"🏷 {_tags_str(tags) or 'без тегов'}"]
    if media:
        tail_parts.append(f"\n📎 {TYPE_NAME.get(media['type'], 'Вложение')}")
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

@router.message(
    StateFilter(None),
    F.photo | F.video | F.animation | F.voice | F.audio | F.video_note | F.document,
)
async def handle_media(message: Message):
    media = _extract_media(message)
    if not media:
        raise SkipHandler()
    caption = message.caption or ""
    tags = _extract_tags(caption)
    clean = _clean_caption(caption)

    if media["type"] in ("photo", "video", "animation", "video_note"):
        # у картинок/видео название — подпись (как было раньше)
        title, text = clean or TYPE_NAME[media["type"]], None
    else:
        # у файлов название — имя файла, подпись — текстом заметки
        title, text = media["name"] or TYPE_NAME[media["type"]], clean or None

    item_id = await db.save_item(
        chat_id=message.chat.id,
        item_type=media["type"],
        title=_cut(title, TITLE_MAX),
        text=text,
        file_id=media["file_id"],
        tags=tags,
    )
    parts = [f"✅ Сохранено: {TYPE_EMOJI[media['type']]} {TYPE_NAME[media['type']]}  ",
             Code(f"[#{item_id}]")]
    if tags:
        parts.append(f" {_tags_str(tags)}")
    await message.answer(**Text(*parts).as_kwargs())


# ──────────────────────────────────────────────────────────
# /save, /find
# ──────────────────────────────────────────────────────────

@router.message(Command("save"))
async def cmd_save(message: Message):
    await message.answer(**Text(
        "📥 ", Bold("Что сохранить?"), "\n\n",
        "Отправь мне фото, видео, голосовое, аудио или документ — сохраню сразу.\n",
        "• /idea — заметка с текстом (можно с вложением), названием и тегами\n\n",
        Italic("Теги к вложению — в подписи: «отчёт Q3 #работа #финансы»"),
    ).as_kwargs())


@router.message(Command("find"))
async def cmd_find(message: Message):
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer(**Text(
            "🔍 ", Bold("Поиск по архиву"), "\n\n",
            "Использование: /find <запрос>\n",
            "Пример: ", Code("/find vps"), " или ", Code("/find #работа"),
        ).as_kwargs())
        return

    query = parts[1].strip()
    tags = [t.lstrip("#").lower() for t in query.split() if t.startswith("#") and len(t) > 1]
    text_query = " ".join(w for w in query.split() if not w.startswith("#")) or None

    items = await db.search_items(chat_id=message.chat.id, query=text_query, tags=tags or None)
    if not items:
        await message.answer(**Text(f"🔍 По запросу «{query}» ничего не найдено.🙄").as_kwargs())
        return

    lines = ["🔍 ", Bold(f"Найдено: {len(items)}"), "\n"]
    rows = []
    for item in items[:10]:
        emoji = TYPE_EMOJI.get(item["type"], "📌")
        lines += ["\n", f"{emoji} ", Bold(_cut(_title(item), LIST_TITLE_MAX))]
        tags_str = _tags_str(item.get("tags"))
        if tags_str:
            lines += ["  ", tags_str]
        rows.append([InlineKeyboardButton(
            text=f"{emoji} {_cut(_title(item), BUTTON_TITLE_MAX)}",
            callback_data=f"view_item:{item['id']}:0",
        )])
    if len(items) > 10:
        lines += ["\n\n", Italic(f"Показаны первые 10 из {len(items)}.")]
    rows.append(_nav_row())

    await message.answer(reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                         **Text(*lines).as_kwargs())
