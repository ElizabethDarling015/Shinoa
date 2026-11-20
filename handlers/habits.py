"""
/habits — управление привычками.
/habit_new — создать привычку (мастер в одном сообщении, inline-кнопки).
"""

import logging
from html import escape

from aiogram import Router, F
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton

import database as db
from handlers.common import parse_time, delete_or_stub, claim_final_step

logger = logging.getLogger(__name__)
router = Router()

_scheduler = None


def set_scheduler(scheduler):
    global _scheduler
    _scheduler = scheduler


class NewHabit(StatesGroup):
    name     = State()
    category = State()
    target   = State()
    time     = State()


# Все шаги мастера идут в одном сообщении-карточке: бот редактирует его,
# а ответы пользователя удаляет. ID карточки хранится в state (card_id).

CANCEL_ROW = [InlineKeyboardButton(text="❌ Отмена", callback_data="habit_cancel")]

TARGETS = [
    ("7 дней (каждый день)", 7),
    ("5 дней (рабочие)", 5),
    ("3 дня", 3),
    ("1 день", 1),
]


def habit_category_keyboard() -> InlineKeyboardMarkup:
    btns = [InlineKeyboardButton(text=c, callback_data=f"habit_cat:{i}")
            for i, c in enumerate(db.HABIT_CATEGORIES)]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows.append(CANCEL_ROW)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def target_keyboard() -> InlineKeyboardMarkup:
    btns = [InlineKeyboardButton(text=t, callback_data=f"habit_target:{n}") for t, n in TARGETS]
    return InlineKeyboardMarkup(inline_keyboard=[btns[0:2], btns[2:4], CANCEL_ROW])


def cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[CANCEL_ROW])


def close_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="❌ Закрыть", callback_data="close_message")
    ]])


def _card_text(data: dict, prompt: str, error: str | None = None) -> str:
    """Шапка карточки: уже выбранные значения + вопрос текущего шага."""
    lines = ["💪 <b>Новая привычка</b>", ""]
    if data.get("name"):
        lines.append(f"📌 {escape(data['name'])}")
    if data.get("category"):
        lines.append(f"🏷 {data['category']}")
    if data.get("target"):
        lines.append(f"🎯 {data['target']} раз в неделю")
    if len(lines) > 2:
        lines.append("")
    lines.append(prompt)
    if error:
        lines += ["", f"⚠️ {error}"]
    return "\n".join(lines)


PROMPT_NAME = "Как называется привычка?\n<i>Например: Вода 💧, Спорт 🏃, Чтение 📚</i>"
PROMPT_CATEGORY = "Выберите <b>категорию</b>:"
PROMPT_TARGET = "Сколько раз в неделю хотите выполнять?\n<i>Можно выбрать кнопкой или прислать число от 1 до 7.</i>"
PROMPT_TIME = "В какое время напоминать? Формат ЧЧ:ММ\nПример: <code>21:00</code>"


async def _edit_card(bot, chat_id: int, card_id: int | None, text: str, kb) -> int:
    """Редактирует карточку; если не вышло (удалена и т.п.) — шлёт новую."""
    if card_id:
        try:
            await bot.edit_message_text(text, chat_id=chat_id, message_id=card_id,
                                        parse_mode="HTML", reply_markup=kb)
            return card_id
        except Exception as e:
            if "message is not modified" in str(e).lower():
                return card_id
            logger.info("Карточка привычки %s недоступна, шлю новую: %s", card_id, e)
    msg = await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=kb)
    return msg.message_id


async def _delete_user_msg(message: Message):
    try:
        await message.delete()
    except Exception:
        pass


@router.message(StateFilter(NewHabit), F.text.startswith("/"))
async def habit_wizard_command(message: Message, state: FSMContext):
    """Команда во время мастера: мастер закрывается, команда идёт дальше."""
    data = await state.get_data()
    await state.clear()
    if data.get("card_id"):
        try:
            await message.bot.delete_message(message.chat.id, data["card_id"])
        except Exception:
            pass
    raise SkipHandler()


@router.callback_query(F.data == "habit_cancel")
async def cb_habit_cancel(call: CallbackQuery, state: FSMContext):
    if await state.get_state() in NewHabit.__all_states_names__:
        await state.clear()
    await call.answer("Отменено.")
    await delete_or_stub(call.message)


@router.message(Command("habits"))
async def cmd_habits(message: Message):
    await _delete_user_msg(message)
    habits = await db.get_habits(message.chat.id)

    if not habits:
        await message.answer(
            "У вас пока нет привычек.🙄\n\n"
            "Создать первую: /habit_new\n\n"
            "<i>Примеры: вода 💧, спорт 🏃, чтение 📚, сон 😴</i>",
            parse_mode="HTML",
            reply_markup=close_keyboard(),
        )
        return

    parts = [f"<b>Привычки ({len(habits)})</b>\n"]
    for h in habits:
        streak = await db.get_streak(h["id"])
        week = await db.get_week_stats(h["id"])
        done_today = await db.is_done_today(h["id"])

        status = "✅" if done_today else "⬜"
        streak_text = f" 🔥{streak}" if streak > 1 else ""
        parts.append(
            f"{status} <b>{escape(h['name'])}</b>  <code>[#{h['id']}]</code>{streak_text}\n"
            f"   {h['category']} · {week['done']}/{h['target_per_week']} за неделю · ⏰{h['reminder_time']}"
        )

    parts.append("\n<i>Удалить: /delete_habit &lt;id&gt;</i>")
    await message.answer("\n\n".join(parts), parse_mode="HTML", reply_markup=close_keyboard())


@router.message(Command("habit_new"))
async def cmd_habit_new(message: Message, state: FSMContext):
    old = (await state.get_data()).get("card_id") if await state.get_state() in NewHabit.__all_states_names__ else None
    await state.clear()
    if old:
        try:
            await message.bot.delete_message(message.chat.id, old)
        except Exception:
            pass
    await _delete_user_msg(message)
    msg = await message.answer(_card_text({}, PROMPT_NAME), parse_mode="HTML",
                               reply_markup=cancel_keyboard())
    await state.set_state(NewHabit.name)
    await state.update_data(card_id=msg.message_id)


@router.message(NewHabit.name)
async def habit_name(message: Message, state: FSMContext):
    data = await state.get_data()
    name = (message.text or "").strip()
    await _delete_user_msg(message)
    if not name:
        card = await _edit_card(message.bot, message.chat.id, data.get("card_id"),
                                _card_text(data, PROMPT_NAME, "Пришлите название текстом."),
                                cancel_keyboard())
        await state.update_data(card_id=card)
        return
    if len(name) > 100:
        card = await _edit_card(message.bot, message.chat.id, data.get("card_id"),
                                _card_text(data, PROMPT_NAME, "Слишком длинное название (до 100 символов)."),
                                cancel_keyboard())
        await state.update_data(card_id=card)
        return
    data["name"] = name
    card = await _edit_card(message.bot, message.chat.id, data.get("card_id"),
                            _card_text(data, PROMPT_CATEGORY), habit_category_keyboard())
    await state.update_data(name=name, card_id=card)
    await state.set_state(NewHabit.category)


@router.message(NewHabit.category)
async def habit_category_text(message: Message, state: FSMContext):
    """На шаге категории текст не нужен — убираем и напоминаем про кнопки."""
    data = await state.get_data()
    await _delete_user_msg(message)
    card = await _edit_card(message.bot, message.chat.id, data.get("card_id"),
                            _card_text(data, PROMPT_CATEGORY, "Выберите категорию кнопкой."),
                            habit_category_keyboard())
    await state.update_data(card_id=card)


@router.callback_query(NewHabit.category, F.data.startswith("habit_cat:"))
async def cb_habit_category(call: CallbackQuery, state: FSMContext):
    try:
        category = db.HABIT_CATEGORIES[int(call.data.split(":")[1])]
    except (ValueError, IndexError):
        await call.answer("Категория не найдена.", show_alert=True)
        return
    data = await state.get_data()
    data["category"] = category
    card = await _edit_card(call.bot, call.message.chat.id, call.message.message_id,
                            _card_text(data, PROMPT_TARGET), target_keyboard())
    await state.update_data(category=category, card_id=card)
    await state.set_state(NewHabit.target)
    await call.answer()


async def _set_target(bot, chat_id: int, state: FSMContext, target: int):
    data = await state.get_data()
    data["target"] = target
    card = await _edit_card(bot, chat_id, data.get("card_id"),
                            _card_text(data, PROMPT_TIME), cancel_keyboard())
    await state.update_data(target=target, card_id=card)
    await state.set_state(NewHabit.time)


@router.callback_query(NewHabit.target, F.data.startswith("habit_target:"))
async def cb_habit_target(call: CallbackQuery, state: FSMContext):
    try:
        target = int(call.data.split(":")[1])
    except ValueError:
        await call.answer()
        return
    await state.update_data(card_id=call.message.message_id)
    await _set_target(call.bot, call.message.chat.id, state, target)
    await call.answer()


@router.message(NewHabit.target)
async def habit_target(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    await _delete_user_msg(message)
    try:
        target = int(text.split()[0])
    except (ValueError, IndexError):
        target = 0
    if not 1 <= target <= 7:
        data = await state.get_data()
        card = await _edit_card(message.bot, message.chat.id, data.get("card_id"),
                                _card_text(data, PROMPT_TARGET, "Выберите кнопкой или пришлите число от 1 до 7."),
                                target_keyboard())
        await state.update_data(card_id=card)
        return
    await _set_target(message.bot, message.chat.id, state, target)


@router.message(NewHabit.time)
async def habit_time(message: Message, state: FSMContext):
    t = parse_time(message.text or "")
    await _delete_user_msg(message)
    if not t:
        data = await state.get_data()
        card = await _edit_card(message.bot, message.chat.id, data.get("card_id"),
                                _card_text(data, PROMPT_TIME, "Не поняла время.🙄 Формат: <code>21:00</code>"),
                                cancel_keyboard())
        await state.update_data(card_id=card)
        return

    data = await claim_final_step(state, NewHabit.time)
    if data is None:
        return
    hour, minute = t
    time_str = f"{hour:02d}:{minute:02d}"

    habit_id = await db.create_habit(
        chat_id=message.chat.id,
        name=data["name"],
        category=data["category"],
        reminder_time=time_str,
        target_per_week=data["target"],
    )

    if _scheduler:
        habit = {
            "id": habit_id,
            "chat_id": message.chat.id,
            "name": data["name"],
            "reminder_time": time_str,
        }
        _scheduler.add_habit_schedule(habit)

    await _edit_card(
        message.bot, message.chat.id, data.get("card_id"),
        f"✅ <b>Привычка создана!</b>\n\n"
        f"💪 {escape(data['name'])}\n"
        f"🏷 {data['category']}\n"
        f"🎯 Цель: {data['target']} раз в неделю\n"
        f"⏰ Напоминание в {time_str}\n\n"
        f"Смотреть все привычки: /habits",
        close_keyboard(),
    )


@router.message(Command("delete_habit"))
async def cmd_delete_habit(message: Message):
    await _delete_user_msg(message)
    parts = message.text.split()
    if len(parts) < 2:
        await message.answer("Укажите id привычки: /delete_habit 1", reply_markup=close_keyboard())
        return
    try:
        habit_id = int(parts[1])
    except ValueError:
        await message.answer("id должен быть числом.", reply_markup=close_keyboard())
        return

    habit = await db.get_habit(habit_id)
    if not habit or habit["chat_id"] != message.chat.id:
        await message.answer("Привычка не найдена.🙄", reply_markup=close_keyboard())
        return

    await db.delete_habit(habit_id, message.chat.id)
    if _scheduler:
        _scheduler.remove_habit_schedule(habit_id)

    await message.answer(f"🗑 Привычка <b>{escape(habit['name'])}</b> удалена.", parse_mode="HTML",
                         reply_markup=close_keyboard())
