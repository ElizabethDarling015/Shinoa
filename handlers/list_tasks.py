"""
/list — список задач с фильтрами по категории и приоритету (старый).
/tasks — новое меню задач (Сегодня, Категории, Приоритет, Сводка).
/delete <id> — удаление задачи.
"""

import logging
from datetime import datetime, timedelta

import pytz
from aiogram import Router, F
from aiogram.filters import Command, CommandObject
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from html import escape

import database as db
from config import DEFAULT_TIMEZONE
from handlers.common import WEEKDAY_LABELS, delete_or_stub

logger = logging.getLogger(__name__)

router = Router()

_scheduler = None

def set_scheduler(scheduler):
    global _scheduler
    _scheduler = scheduler


TYPE_LABELS = {
    "weekly": "Еженедельно",
    "daily": "Каждый день",
    "monthly_day": "Ежемесячно",
    "monthly_date": "Раз в год",
    "morning": "Разовое (утром)",
    "interval": "С интервалом",
    "workdays": "Рабочие дни",
}

PRIORITY_EMOJI = {"high": "🔴", "medium": "🟡", "low": "🟢"}

# ──────────────────────────────────────────────────────────
# Хранение параметров последних сообщений со списками задач
# ──────────────────────────────────────────────────────────
last_list_messages = {}


def get_list_nav_keyboard(back_to_menu: bool = False) -> InlineKeyboardMarkup:
    """Клавиатура навигации для списка задач.
    back_to_menu=True — «Назад» ведёт в меню задач (для списка по приоритету),
    иначе — к выбору категорий (для списка конкретной категории)."""
    if back_to_menu:
        back = InlineKeyboardButton(text="⬅️ Назад в меню задач", callback_data="start_list")
    else:
        back = InlineKeyboardButton(text="⬅️ Назад к категориям", callback_data="tasks_menu:categories")
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                back,
                InlineKeyboardButton(text="🏠 На главную", callback_data="start_main"),
            ]
        ]
    )


def get_close_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура с одной кнопкой 'Закрыть' для удаления сообщения"""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❌ Закрыть", callback_data="close_message")]
        ]
    )


# ──────────────────────────────────────────────────────────
# НОВОЕ МЕНЮ ЗАДАЧ
# ──────────────────────────────────────────────────────────

def get_task_categories_keyboard() -> InlineKeyboardMarkup:
    """Старое меню выбора категорий для списка задач"""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="👤 Личное", callback_data="list_cat:личное"),
                InlineKeyboardButton(text="💼 Работа", callback_data="list_cat:работа"),
            ],
            [
                InlineKeyboardButton(text="💰 Финансы", callback_data="list_cat:финансы"),
                InlineKeyboardButton(text="❤️ Здоровье", callback_data="list_cat:здоровье"),
            ],
            [InlineKeyboardButton(text="⬅️ Назад в меню задач", callback_data="start_list")],
        ]
    )


@router.callback_query(F.data == "tasks_menu:today")
async def cb_tasks_today(call: CallbackQuery):
    """Показывает утренние задачи НА СЕГОДНЯ отдельными сообщениями с кнопками.

    Исправлено: не показывает «завтрашние» morning-задачи (созданные сегодня).
    «Сегодня» определяется по локальному часовому поясу пользователя:
    в выборку попадают только morning-задачи, созданные СТРОГО РАНЬШЕ
    сегодняшней локальной полуночи.
    """
    await call.answer()
    kb_nav = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="⬅️ В категорию", callback_data="start_list"),
            InlineKeyboardButton(text="🏠 На главную", callback_data="start_main")
        ]
    ])

    try:
        await call.message.edit_text(
            "⏳ Отправляю сегодняшние задачи👇",
            parse_mode="HTML",
            reply_markup=kb_nav
        )
    except Exception as e:
        if "message is not modified" not in str(e).lower():
            pass

    # ── Определяем границу «полночь сегодня» по локальному таймзону ──
    user = await db.get_user(call.message.chat.id)
    tz_name = (user or {}).get("timezone") or DEFAULT_TIMEZONE
    try:
        tz = pytz.timezone(tz_name)
    except Exception:
        tz = pytz.timezone(DEFAULT_TIMEZONE)

    now_local = datetime.now(tz)
    midnight_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    midnight_utc = midnight_local.astimezone(pytz.UTC)
    created_before = midnight_utc.strftime("%Y-%m-%d %H:%M:%S")

    # Задачи на сегодня: новые — по due_date, старые — созданные до полуночи
    tasks = await db.get_todays_morning_tasks(
        call.message.chat.id,
        created_before=created_before,
        today=now_local.date().isoformat(),
    )

    if not tasks:
        await call.message.answer(
            "📅 На сегодня утренних задач нет. Отличный повод отдохнуть или добавить новую! ☕",
            reply_markup=get_close_keyboard()
        )
        return

    for task in tasks:
        text = await format_task(task)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Выполнено", callback_data=f"task_act:done:{task['id']}"),
                InlineKeyboardButton(text="➡️ На завтра", callback_data=f"task_act:tmrw:{task['id']}"),
                InlineKeyboardButton(text="❌ Закрыть", callback_data=f"task_act:hide:{task['id']}"),
                InlineKeyboardButton(text="🗑 Удалить", callback_data=f"task_act:del:{task['id']}"),
            ]
        ])
        await call.message.answer(text, parse_mode="HTML", reply_markup=kb)


async def _move_task_to_tomorrow(task: dict):
    """
    Переносит задачу «на день» на завтра: меняет due_date и пересоздаёт
    напоминание на время утренней сводки завтрашнего дня.
    Часовой пояс — тот же, что при создании задачи и в планировщике.
    """
    task_id, chat_id = task["id"], task["chat_id"]
    tz = pytz.timezone(DEFAULT_TIMEZONE)
    due = datetime.now(tz).date() + timedelta(days=1)

    await db.set_task_due_date(task_id, chat_id, due.isoformat())

    # Старое напоминание (если ещё не отправлено) больше не нужно
    old_schedule_ids = await db.delete_schedules_for_task(task_id)
    if _scheduler:
        _scheduler.remove_all_for_task(old_schedule_ids)

    user = await db.get_user(chat_id)
    time_str = (user or {}).get("digest_time") or "07:00"
    try:
        hour, minute = map(int, time_str.split(":"))
        datetime.min.time().replace(hour=hour, minute=minute)  # проверка диапазона
    except ValueError:
        time_str = "07:00"

    schedule_id = await db.add_schedule(task_id=task_id, time=time_str, one_shot=True)
    if _scheduler:
        _scheduler.add_task_schedule({
            "id": schedule_id,
            "task_id": task_id,
            "time": time_str,
            "task_type": "morning",
            "task_due_date": due.isoformat(),
            "chat_id": chat_id,
            "title": task["title"],
            "text": task.get("text") or task["title"],
            "priority": task.get("priority", "medium"),
            "one_shot": True,
        })

    logger.info("Задача на день #%s перенесена на %s (напоминание в %s)", task_id, due, time_str)
    return due


@router.callback_query(F.data.startswith("task_act:"))
async def cb_task_action(call: CallbackQuery):
    """Обработчик кнопок Выполнено / На завтра / Закрыть / Удалить для утренних задач"""
    parts = call.data.split(":")
    action = parts[1]
    task_id = int(parts[2])
    chat_id = call.message.chat.id

    if action == "hide":
        await call.answer()
        await delete_or_stub(call.message)

    elif action == "del":
        task = await db.get_task(task_id)
        if task and task["chat_id"] == chat_id:
            schedule_ids = await db.delete_schedules_for_task(task_id)
            await db.delete_task(task_id, chat_id)
            if _scheduler:
                _scheduler.remove_all_for_task(schedule_ids)

        await call.answer("🗑 Задача удалена навсегда!", show_alert=True)
        await delete_or_stub(call.message)

    elif action == "tmrw":
        task = await db.get_task(task_id)
        if not task or task["chat_id"] != chat_id or task.get("status") != "active":
            await call.answer("Задача не найдена — возможно, уже выполнена или удалена.", show_alert=True)
            await delete_or_stub(call.message)
            return

        due = await _move_task_to_tomorrow(task)
        await call.answer(f"➡️ Перенесено на завтра ({due.strftime('%d.%m')})", show_alert=True)
        await delete_or_stub(call.message)

    elif action == "done":
        task = await db.get_task(task_id)
        if task and task["chat_id"] == chat_id:
            from database.connection import get_db
            async with get_db() as conn:
                await conn.execute(
                    """
                    INSERT INTO completed_tasks (original_task_id, chat_id, title, text, category, priority)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (task_id, chat_id, task['title'], task.get('text'), task['category'], task['priority'])
                )
                await conn.commit()

            schedule_ids = await db.delete_schedules_for_task(task_id)
            await db.delete_task(task_id, chat_id)
            if _scheduler:
                _scheduler.remove_all_for_task(schedule_ids)

        await call.answer("✅ Задача выполнена и перенесена в архив!", show_alert=True)
        await delete_or_stub(call.message)


@router.callback_query(F.data == "tasks_menu:categories")
async def cb_tasks_categories(call: CallbackQuery):
    """Открывает меню категорий (РЕДАКТИРУЕТ сообщение)"""
    await call.answer()

    try:
        await call.message.edit_text(
            "📋 <b>Вот наши списки задач🎁:</b>\n\nКакую категорию рассмотрим?😌",
            parse_mode="HTML",
            reply_markup=get_task_categories_keyboard()
        )
    except Exception as e:
        if "message is not modified" not in str(e).lower():
            raise


@router.callback_query(F.data == "tasks_menu:priority")
async def cb_tasks_priority(call: CallbackQuery):
    """Показывает все задачи по приоритетам, редактируя текущее сообщение"""
    await call.answer()
    await send_task_list(call.message, exclude_type="morning", edit=True, back_to_menu=True)


# ──────────────────────────────────────────────────────────
# СТАРАЯ ЛОГИКА И ГЕНЕРАЦИЯ ТЕКСТА
# ──────────────────────────────────────────────────────────

async def format_task(task: dict) -> str:
    schedules = await db.get_schedules(task["id"])
    p = PRIORITY_EMOJI.get(task["priority"], "🟡")
    t_label = TYPE_LABELS.get(task["type"], task["type"])

    sched_lines = []
    for s in schedules:
        if task["type"] == "weekly":
            if s["days_of_week"]:
                days = [WEEKDAY_LABELS[int(d)] for d in s["days_of_week"].split(",")]
                sched_lines.append(f" {', '.join(days)} в {s['time']}")
            else:
                sched_lines.append(f" каждый день в {s['time']}")
        elif task["type"] == "monthly_day":
            sched_lines.append(f" <b>{s['day_of_month']}</b>-е число в {s['time']}")
        elif task["type"] == "monthly_date":
            sched_lines.append(f" <b>{s['day_of_month']}.{s['month']:02d}</b> в {s['time']}")
        elif task["type"] in ("daily", "morning", "workdays"):
            sched_lines.append(f" {s['time']}")

    sched_text = "\n".join(sched_lines) if sched_lines else " (нет расписания)"

    # Полное описание: не обрезаем; не дублируем, если текст совпадает с заголовком
    text = (task.get("text") or "").strip()
    text_block = ""
    if text and text != (task.get("title") or "").strip():
        text_block = f"\n📋 {escape(text)}"

    # У задач «на день» нет своего расписания: они привязаны ко времени
    # утренней сводки, поэтому строку 🕐 для них не показываем
    sched_part = "" if task["type"] == "morning" else f"\n🕐{sched_text}"

    return (
        f"{p} <b>{escape(task['title'])}</b> <code>[#{task['id']}]</code>\n"
        f"🏷 {task['category'].capitalize()} 📌 {t_label}"
        f"{sched_part}{text_block}"
    )


# --- ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ДЛЯ ПЕРЕСБОРКИ ТЕКСТА ---

async def _build_category_text(chat_id: int, category: str) -> str:
    """Генерирует текст списка задач для конкретной категории."""
    tasks = await db.get_tasks(chat_id, category=category)
    if not tasks:
        return f"📂 В категории «<b>{category.capitalize()}</b>» пока нет активных задач.🙄"

    tasks_by_priority = {"high": [], "medium": [], "low": []}
    for task in tasks:
        p = task.get("priority", "medium")
        if p in tasks_by_priority:
            tasks_by_priority[p].append(task)

    tier_headers = {
        "high": "🔴 Тир-1 (Срочно)",
        "medium": "🟡 Тир-2 (Средне)",
        "low": "🟢 Тир-3 (Когда-нибудь)",
    }

    parts = []
    for tier_key, tier_tasks in tasks_by_priority.items():
        if not tier_tasks:
            continue
        parts.append(f"<b>{tier_headers[tier_key]}</b>")
        for task in tier_tasks:
            parts.append(await format_task(task))

    text = f"📋 <b>Задачи: {category.capitalize()}</b>\n\n" + "\n\n".join(parts)
    text += "\n\n<i>Удалить:</i> <code>/delete</code> <i>&lt;id&gt;</i>"
    return text


async def _build_list_text(chat_id: int, category: str = None, priority: str = None, exclude_type: str = None) -> str:
    """Генерирует текст общего списка задач с учетом фильтров."""
    tasks = await db.get_tasks(chat_id, category=category, priority=priority, exclude_type=exclude_type)
    if not tasks:
        filter_note = f" по фильтру «{category or priority}»" if (category or priority) else ""
        return (
            f"<b>У вас нет активных задач{filter_note}.🙄</b>\n\n"
            "🤔 Нужно срочно придумать чем заняться!🍧"
        )

    tasks_by_priority = {"high": [], "medium": [], "low": []}
    for task in tasks:
        p = task.get("priority", "medium")
        if p in tasks_by_priority:
            tasks_by_priority[p].append(task)

    tier_headers = {
        "high": "🔴 Тир-1 (Срочно)",
        "medium": "🟡 Тир-2 (Средне)",
        "low": "🟢 Тир-3 (Когда-нибудь)",
    }

    parts = []
    for tier_key, tier_tasks in tasks_by_priority.items():
        if not tier_tasks:
            continue
        task_texts = [await format_task(task) for task in tier_tasks]
        header = f"<b>{tier_headers[tier_key]}</b>"
        if category:
            header += f" · {category.capitalize()}"
        header += f"\n\n<i>Всего: {len(tier_tasks)}</i>"
        parts.append(header + "\n\n" + "\n\n".join(task_texts))

    text = "\n\n".join(parts)
    text += "\n\n<i>Удалить:</i> <code>/delete</code> <i>&lt;id&gt;</i>"
    return text


@router.callback_query(F.data.startswith("list_cat:"))
async def cb_list_category(call: CallbackQuery):
    """Показывает задачи конкретной категории, РЕДАКТИРУЯ текущее сообщение"""
    category = call.data.split(":")[1]
    await call.answer()

    text = await _build_category_text(call.message.chat.id, category)
    keyboard = get_list_nav_keyboard()

    try:
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=keyboard)
        # Сохраняем параметры, чтобы /delete мог пересобрать этот же список
        last_list_messages[call.message.chat.id] = {
            "message_id": call.message.message_id,
            "type": "category",
            "category": category,
            "keyboard": keyboard
        }
    except Exception as e:
        if "message is not modified" not in str(e).lower():
            raise


async def send_task_list(
    message: Message,
    category: str = None,
    priority: str = None,
    exclude_type: str = None,
    use_close_keyboard: bool = False,
    edit: bool = False,
    back_to_menu: bool = False,
):
    """Основная логика показа списка задач.
    edit=True — редактирует текущее сообщение (для inline-кнопок),
    иначе отправляет новое (для команд типа /list)."""
    text = await _build_list_text(message.chat.id, category, priority, exclude_type)
    keyboard = get_close_keyboard() if use_close_keyboard else get_list_nav_keyboard(back_to_menu)

    if edit:
        try:
            await message.edit_text(text, parse_mode="HTML", reply_markup=keyboard)
        except Exception as e:
            if "message is not modified" not in str(e).lower():
                await message.answer(text, parse_mode="HTML", reply_markup=keyboard)
        msg_id = message.message_id
    else:
        msg = await message.answer(text, parse_mode="HTML", reply_markup=keyboard)
        msg_id = msg.message_id

    # Сохраняем параметры, чтобы /delete мог пересобрать этот же список
    last_list_messages[message.chat.id] = {
        "message_id": msg_id,
        "type": "list",
        "category": category,
        "priority": priority,
        "exclude_type": exclude_type,
        "use_close_keyboard": use_close_keyboard,
        "keyboard": keyboard
    }


@router.message(Command("list"))
async def cmd_list(message: Message):
    args = message.text.split()[1:] if len(message.text.split()) > 1 else []
    category = None
    priority = None

    for arg in args:
        if arg.lower() in db.CATEGORIES:
            category = arg.lower()
        if arg.lower() in ("high", "medium", "low"):
            priority = arg.lower()

    await send_task_list(message, category=category, priority=priority)


# ──────────────────────────────────────────────────────────
# ОБНОВЛЕННЫЙ ОБРАБОТЧИК /delete (с пересборкой списка)
# ──────────────────────────────────────────────────────────

@router.message(Command("delete"))
async def cmd_delete(message: Message, command: CommandObject):
    # 1. Удаляем сообщение пользователя с командой
    try:
        await message.delete()
    except Exception as e:
        logger.warning(f"Не удалось удалить сообщение пользователя: {e}")

    if not command.args:
        await message.answer("Укажите id задачи: <code>/delete 1</code>", parse_mode="HTML")
        return

    try:
        task_id = int(command.args.strip())
    except ValueError:
        await message.answer("id должен быть числом.")
        return

    task = await db.get_task(task_id)
    if not task or task["chat_id"] != message.chat.id:
        await message.answer("Задача не найдена.🙄")
        return

    # 2. Удаляем задачу из БД
    schedule_ids = await db.delete_schedules_for_task(task_id)
    await db.delete_task(task_id, message.chat.id)
    if _scheduler:
        _scheduler.remove_all_for_task(schedule_ids)

    # 3. Пересобираем список и обновляем сообщение
    if message.chat.id in last_list_messages:
        msg_data = last_list_messages[message.chat.id]

        # Генерируем новый текст списка (задача уже удалена из БД, её не будет в тексте)
        if msg_data.get("type") == "category":
            new_text = await _build_category_text(message.chat.id, msg_data.get("category"))
        else:
            new_text = await _build_list_text(
                message.chat.id,
                category=msg_data.get("category"),
                priority=msg_data.get("priority"),
                exclude_type=msg_data.get("exclude_type")
            )

        # Добавляем уведомление об успешном удалении
        new_text += "\n\n✅ <b>Удалила указанную задачу😌</b>"

        try:
            await message.bot.edit_message_text(
                chat_id=message.chat.id,
                message_id=msg_data["message_id"],
                text=new_text,
                parse_mode="HTML",
                reply_markup=msg_data.get("keyboard")
            )
            return
        except Exception as e:
            logger.warning(f"Не удалось отредактировать сообщение (возможно, оно удалено): {e}")

    # Fallback, если редактирование не удалось
    await message.answer(f"🗑 Задача <b>{task['title']}</b> удалена.", parse_mode="HTML")


@router.callback_query(F.data == "list_all")
async def cb_list_all(call: CallbackQuery):
    """Показывает ВСЕ задачи, КРОМЕ утренних (morning), редактируя текущее сообщение"""
    await call.answer()
    await send_task_list(call.message, exclude_type="morning", edit=True)


@router.callback_query(F.data == "close_message")
async def cb_close_message(call: CallbackQuery):
    """Удаляет сообщение при нажатии кнопки 'Закрыть'"""
    await call.answer()
    await delete_or_stub(call.message)


# Команды для проверки (Тест-план)

@router.message(Command("test_backup"))
async def cmd_test_backup(message: Message):
    """Принудительно отправляет отчет по выполненным задачам за прошлый месяц"""
    from database.connection import get_db
    import datetime

    today = datetime.date.today()
    first_day_this_month = today.replace(day=1)
    last_day_last_month = first_day_this_month - datetime.timedelta(days=1)
    first_day_last_month = last_day_last_month.replace(day=1)

    sql = """
        SELECT title, category, priority, completed_at
        FROM completed_tasks
        WHERE chat_id = ? AND date(completed_at) BETWEEN ? AND ?
        ORDER BY completed_at ASC
    """
    async with get_db() as conn:
        async with conn.execute(sql, (message.chat.id, first_day_last_month.isoformat(), last_day_last_month.isoformat())) as cur:
            rows = await cur.fetchall()

    if not rows:
        await message.answer(f"📊 <b>Тест бэкапа:</b>\n\nВ прошлом месяце не было выполненных утренних задач.🙄", parse_mode="HTML")
        return

    text = f"📊 <b>Тест отчета за {first_day_last_month.strftime('%B %Y')}:</b>\n\n"
    text += f"✅ Выполнено задач: <b>{len(rows)}</b>\n\n"
    for r in rows:
        text += f"• {r['title']} <i>({r['category']})</i>\n"

    await message.answer(text, parse_mode="HTML")


@router.message(Command("test_expired"))
async def cmd_test_expired(message: Message):
    """Принудительно запускает проверку и удаление просроченных morning задач"""
    from scheduler.digest import process_expired_morning_tasks
    await process_expired_morning_tasks(message.bot, message.chat.id)
    await message.answer("✅ Проверка просроченных задач запущена! Проверьте чат на наличие уведомлений.")