"""
Общие вспомогательные функции и клавиатуры для всех хендлеров.
"""

from aiogram.types import (
    ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove, InlineKeyboardMarkup, InlineKeyboardButton
)
from database.tasks import CATEGORIES, PRIORITIES

import logging

_logger = logging.getLogger(__name__)

# Текст, на который заменяется сообщение бота, если его уже нельзя удалить
# (Telegram не даёт удалять сообщения старше 48 часов).
DELETED_STUB_TEXT = "🤷‍♀️ <i>Тут что-то было...</i>🙄"


async def delete_or_stub(message) -> None:
    """
    Удаляет сообщение бота. Если удалить нельзя (старше 48 часов),
    заменяет его текст на заглушку «Тут что-то было...» и убирает кнопки.
    У сообщений с файлом/фото/видео текста нет — заглушка ставится в подпись,
    сам файл остаётся (Telegram не даёт превратить медиа в текст).
    """
    try:
        await message.delete()
        return
    except Exception as e:
        _logger.info("Не удалось удалить сообщение %s, ставлю заглушку: %s",
                     getattr(message, "message_id", "?"), e)

    is_media = getattr(message, "text", None) is None
    try:
        if is_media:
            await message.edit_caption(caption=DELETED_STUB_TEXT, parse_mode="HTML", reply_markup=None)
        else:
            await message.edit_text(DELETED_STUB_TEXT, parse_mode="HTML", reply_markup=None)
        return
    except Exception as e:
        if "message is not modified" in str(e).lower():
            return
        _logger.info("Не удалось поставить заглушку в сообщение %s: %s",
                     getattr(message, "message_id", "?"), e)
    # Последний шанс (например, у стикера нет подписи) — хотя бы снимаем кнопки
    try:
        await message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

# ──────────────────────────────────────────────
# Inline клавиатуры (для нового /week и меню)
# ──────────────────────────────────────────────

def get_nav_buttons() -> list:
    """Стандартные кнопки навигации для возврата назад"""
    return [
        InlineKeyboardButton(text="⬅️ Назад к выбору типа", callback_data="task_type_menu"),
        InlineKeyboardButton(text="🏠 В главное меню", callback_data="start_main"),
    ]

def get_category_inline() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="👤 Личное", callback_data="cat:личное"),
            InlineKeyboardButton(text="💼 Работа", callback_data="cat:работа"),
        ],
        [
            InlineKeyboardButton(text="💰 Финансы", callback_data="cat:финансы"),
            InlineKeyboardButton(text="❤️ Здоровье", callback_data="cat:здоровье"),
        ],
        get_nav_buttons()
    ])

def get_week_category_inline() -> InlineKeyboardMarkup:
    """Категории для еженедельной задачи с уникальным префиксом week_cat:*"""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="👤 Личное", callback_data="week_cat:личное"),
            InlineKeyboardButton(text="💼 Работа", callback_data="week_cat:работа"),
        ],
        [
            InlineKeyboardButton(text="💰 Финансы", callback_data="week_cat:финансы"),
            InlineKeyboardButton(text="❤️ Здоровье", callback_data="week_cat:здоровье"),
        ],
        get_nav_buttons()
    ])

def get_priority_inline() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🔴 Тир-1", callback_data="week_pri:high"),
            InlineKeyboardButton(text="🟡 Тир-2", callback_data="week_pri:medium"),
            InlineKeyboardButton(text="🟢 Тир-3", callback_data="week_pri:low"),
        ],
        get_nav_buttons()
    ])


def get_daily_category_inline() -> InlineKeyboardMarkup:
    """Категории для ежедневной задачи с уникальным префиксом daily_cat:*"""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="👤 Личное", callback_data="daily_cat:личное"),
            InlineKeyboardButton(text="💼 Работа", callback_data="daily_cat:работа"),
        ],
        [
            InlineKeyboardButton(text="💰 Финансы", callback_data="daily_cat:финансы"),
            InlineKeyboardButton(text="❤️ Здоровье", callback_data="daily_cat:здоровье"),
        ],
        get_nav_buttons()
    ])


def get_month_category_inline() -> InlineKeyboardMarkup:
    """Категории для ежемесячной задачи с уникальным префиксом month_cat:*"""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="👤 Личное", callback_data="month_cat:личное"),
            InlineKeyboardButton(text="💼 Работа", callback_data="month_cat:работа"),
        ],
        [
            InlineKeyboardButton(text="💰 Финансы", callback_data="month_cat:финансы"),
            InlineKeyboardButton(text="❤️ Здоровье", callback_data="month_cat:здоровье"),
        ],
        get_nav_buttons()
    ])


def get_monthly_priority_inline() -> InlineKeyboardMarkup:
    """Inline-приоритеты для ежемесячной задачи (вместо reply-клавиатуры)."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🔴 Тир-1", callback_data="month_pri:high"),
            InlineKeyboardButton(text="🟡 Тир-2", callback_data="month_pri:medium"),
            InlineKeyboardButton(text="🟢 Тир-3", callback_data="month_pri:low"),
        ],
        get_nav_buttons()
    ])
    

def get_daily_priority_inline() -> InlineKeyboardMarkup:
    """Приоритеты для ежедневной задачи с уникальным префиксом daily_pri:*"""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🔴 Тир-1", callback_data="daily_pri:high"),
            InlineKeyboardButton(text="🟡 Тир-2", callback_data="daily_pri:medium"),
            InlineKeyboardButton(text="🟢 Тир-3", callback_data="daily_pri:low"),
        ],
        get_nav_buttons()
    ])

def get_days_inline(current_days: list) -> InlineKeyboardMarkup:
    """Генерирует клавиатуру дней недели с отметками выбранных.

    Изначально галочек нет — пользователь проставляет дни сам.
    Кнопки «Каждый день» больше нет (для этого есть /daily).
    """

    def fmt(day_name, day_num):
        selected = "✅ " if day_num in current_days else ""
        return f"{selected}{day_name}"

    keyboard = [
        [
            InlineKeyboardButton(text=fmt("Пн", 0), callback_data="week_day:0"),
            InlineKeyboardButton(text=fmt("Вт", 1), callback_data="week_day:1"),
            InlineKeyboardButton(text=fmt("Ср", 2), callback_data="week_day:2"),
            InlineKeyboardButton(text=fmt("Чт", 3), callback_data="week_day:3"),
        ],
        [
            InlineKeyboardButton(text=fmt("Пт", 4), callback_data="week_day:4"),
            InlineKeyboardButton(text=fmt("Сб", 5), callback_data="week_day:5"),
            InlineKeyboardButton(text=fmt("Вс", 6), callback_data="week_day:6"),
        ],
        [
            InlineKeyboardButton(text="➡️ Далее: Время", callback_data="week_days_next")
        ],
        get_nav_buttons()
    ]
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_monthly_mode_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура выбора режима ежемесячного напоминания"""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📅 По числу месяца", callback_data="monthly_mode_day"),
            InlineKeyboardButton(text="📆 По дате (число + месяц)", callback_data="monthly_mode_date"),
        ],
        get_nav_buttons()
    ])


# ──────────────────────────────────────────────
# Reply клавиатуры (для совместимости с daily.py и monthly.py)
# ──────────────────────────────────────────────

def category_keyboard() -> ReplyKeyboardMarkup:
    cats = CATEGORIES
    rows = [
        [KeyboardButton(text=c) for c in cats[:3]],
        [KeyboardButton(text=c) for c in cats[3:]],
        [KeyboardButton(text="❌ Отмена")],
    ]
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, one_time_keyboard=True)


def priority_keyboard() -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text="🔴 Срочно"), KeyboardButton(text="🟡 Средне"), KeyboardButton(text="🟢 Когда-нибудь")],
        [KeyboardButton(text="❌ Отмена")],
    ]
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, one_time_keyboard=True)


def weekday_keyboard() -> ReplyKeyboardMarkup:
    days = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    rows = [
        [KeyboardButton(text=d) for d in days[:4]],
        [KeyboardButton(text=d) for d in days[4:]],
        [KeyboardButton(text="Каждый день"), KeyboardButton(text="❌ Отмена")],
    ]
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, one_time_keyboard=False)


def remove_keyboard() -> ReplyKeyboardRemove:
    return ReplyKeyboardRemove()


# ──────────────────────────────────────────────
# Парсеры ввода
# ─────────────────────────────────────────────

WEEKDAY_MAP = {
    "пн": 0, "вт": 1, "ср": 2, "чт": 3, "пт": 4, "сб": 5, "вс": 6,
    "mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6,
}
WEEKDAY_LABELS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

def parse_weekdays(text: str) -> list[int] | None:
    t = text.strip().lower().rstrip(".")
    if t in ("каждый день", "every day", "*", "все", "all"):
        return []
    parts = [p.strip() for p in t.replace(";", ",").split(",")]
    result = []
    for p in parts:
        if p in WEEKDAY_MAP:
            result.append(WEEKDAY_MAP[p])
        else:
            return None
    return list(set(result)) or None

def parse_time(text: str) -> tuple[int, int] | None:
    text = text.strip().replace(".", ":").replace(" ", ":")
    parts = text.split(":")
    try:
        h = int(parts[0])
        m = int(parts[1]) if len(parts) > 1 else 0
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h, m
    except (ValueError, IndexError):
        pass
    return None

def days_to_str(days: list[int]) -> str:
    if not days:
        return "каждый день"
    return ", ".join(WEEKDAY_LABELS[d] for d in sorted(days))

def priority_from_text(text: str) -> str | None:
    mapping = {
        "🔴 Тир-1": "high", "🔴 срочно": "high", "срочно": "high", "high": "high",
        "🟡 Тир-2": "medium", "🟡 средне": "medium", "средне": "medium", "medium": "medium",
        "🟢 Тир-3": "low", "🟢 когда-нибудь": "low", "когда-нибудь": "low", "low": "low",
    }
    return mapping.get(text.strip().lower())


# ──────────────────────────────────────────────────────────
# Мастера создания задач: защита последнего шага
# ──────────────────────────────────────────────────────────

async def claim_final_step(state, expected_state) -> dict | None:
    """
    «Забирает» данные мастера и сразу сбрасывает его состояние — до записи в БД.

    Если на последнем шаге нажать кнопку дважды (или Telegram доставит
    нажатие повторно), второй обработчик увидит, что мастер уже не на этом
    шаге, получит None и ничего не создаст. Работает атомарно для
    MemoryStorage: между проверкой и очисткой нет переключений event loop.
    """
    if await state.get_state() != expected_state.state:
        return None
    data = await state.get_data()
    await state.clear()
    return data


def container_id_from(data: dict) -> int | None:
    """ID сообщения-контейнера мастера из данных состояния."""
    return data.get("base_msg_id") or data.get("bot_msg_id")


# ──────────────────────────────────────────────────────────
# Ограничение длины задачи
# ──────────────────────────────────────────────────────────

# Название + текст задачи вместе. Напоминание — одно сообщение Telegram
# (лимит 4096 символов), запас оставлен под эмодзи, время и пометки.
MAX_TASK_CHARS = 3000


async def reject_too_long(message, user_text: str, used: int = 0) -> bool:
    """
    Если вместе с уже введённым (used — длина названия) текст длиннее
    MAX_TASK_CHARS — отвечает с подсказкой и возвращает True.
    Сообщение пользователя не удаляется, чтобы текст можно было скопировать
    и сократить.
    """
    total = used + len(user_text)
    if total <= MAX_TASK_CHARS:
        return False
    left = MAX_TASK_CHARS - used
    if used:
        hint = (f"Название и текст вместе — не больше {MAX_TASK_CHARS} символов. "
                f"Название уже занимает {used}, на текст осталось {left}, а в сообщении {len(user_text)}.")
    else:
        hint = f"Не больше {MAX_TASK_CHARS} символов, а в сообщении {len(user_text)}."
    await message.reply(f"✂️ Слишком длинно. {hint}\nСократи и пришли ещё раз.")
    return True
