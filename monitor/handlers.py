"""
👁 Раздел «Наблюдение» (Работа с данными → 👁 Наблюдение).

Экраны (контейнерный подход как в totp.py):
  - Главное меню раздела: статус подключения + кнопки управления.
  - Авторизация через чат (FSM MonitorAuth):
      телефон → код из Telegram → (если 2FA) пароль.
  - Добавление наблюдаемого (@username или user_id) через FSM.
  - Список наблюдения с удалением.

callback_data-префиксы:
  mon:menu, mon:auth_start, mon:auth_cancel,
  mon:toggle (вкл/выкл мониторинг),
  mon:add, mon:add_cancel,
  mon:del:<user_id> (удалить из списка).
"""
import logging
from html import escape
import asyncio

from aiogram import Bot, Router, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery, Message, InlineKeyboardMarkup, InlineKeyboardButton,
)

import config
from . import storage
from .client import (
    is_configured, is_authorized, get_client,
    request_code, sign_in_with_code, sign_in_with_password, reset_auth,
)
from .tracker import start_tracker_if_enabled, stop_tracker

log = logging.getLogger(__name__)
router = Router()

HEADER = "👁 Наблюдение\n\n"


class MonitorAuth(StatesGroup):
    """FSM авторизации Telethon через чат."""
    waiting_phone = State()
    waiting_code = State()
    waiting_password = State()


class MonitorAdd(StatesGroup):
    """FSM добавления наблюдаемого пользователя."""
    waiting_target = State()


# ────────────────────────────────────────────────────────────────────
# Клавиатуры
# ────────────────────────────────────────────────────────────────────

def _kb_main() -> InlineKeyboardMarkup:
    """Главный экран раздела. Кнопки зависят от состояния авторизации."""
    rows: list[list[InlineKeyboardButton]] = []

    if not is_configured():
        # API_ID/API_HASH не заданы — модуль выключен.
        rows.append([InlineKeyboardButton(
            text="⚠️ TELETHON_API_ID/API_HASH не заданы в .env",
            callback_data="mon:noop",
        )])
    elif not is_authorized():
        # Не авторизован — предложить подключение.
        rows.append([InlineKeyboardButton(
            text="🔌 Подключить аккаунт Telethon",
            callback_data="mon:auth_start",
        )])
    else:
        # Авторизован — можно включать/выключать мониторинг и управлять списком.
        # Добавление — внутри «Списка наблюдения».
        rows.append([InlineKeyboardButton(
            text="📋 Список наблюдения",
            callback_data="mon:list",
        )])
        rows.append([InlineKeyboardButton(
            text="🔄 Переподключить аккаунт",
            callback_data="mon:auth_start",
        )])
        # Кнопка вкл/выкл покажется в cb_menu в зависимости от флага в БД.

    rows.append([
        InlineKeyboardButton(text="⬅️ Назад", callback_data="start_data"),
        InlineKeyboardButton(text="🏠 На главную", callback_data="start_main"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _kb_auth_phone() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отмена", callback_data="mon:auth_cancel")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="mon:menu"),
         InlineKeyboardButton(text="🏠 На главную", callback_data="start_main")],
    ])


def _kb_auth_code() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Запросить код заново", callback_data="mon:auth_start")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="mon:auth_cancel")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="mon:menu"),
         InlineKeyboardButton(text="🏠 На главную", callback_data="start_main")],
    ])


def _kb_add() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отмена", callback_data="mon:add_cancel")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="mon:list"),
         InlineKeyboardButton(text="🏠 На главную", callback_data="start_main")],
    ])


def _kb_back_to_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="mon:menu")],
    ])


# ────────────────────────────────────────────────────────────────────
# Хелперы
# ────────────────────────────────────────────────────────────────────

def _is_admin(user_id: int) -> bool:
    return user_id in config.ALLOWED_USERS


def _status_text() -> str:
    """Текст статуса для главного экрана раздела."""
    if not is_configured():
        return (
            HEADER
            + "❌ Модуль выключен.\n\n"
              "Для включения добавь в <code>.env</code>:\n"
              "<code>TELETHON_API_ID</code> и <code>TELETHON_API_HASH</code> "
              "(получаются на my.telegram.org → API development tools)."
        )
    if not is_authorized():
        return (
            HEADER
            + "🔌 Telethon не подключён.\n\n"
              "Нажми «Подключить аккаунт Telethon» и пройди авторизацию:\n"
              "1️⃣ номер телефона (формат <code>+7…</code>)\n"
              "2️⃣ код из Telegram\n"
              "3️⃣ пароль 2FA — если он включён\n\n"
              "После первого успешного входа файл сессии сохранится, и при "
              "перезапусках бота повторная авторизация не потребуется."
        )
    # Авторизован — показываем статус мониторинга и количество наблюдаемых.
    # Количество наблюдаемых берётся асинхронно в cb_menu, тут только каркас.
    return HEADER + "✅ Telethon подключён."


async def _edit(bot: Bot, chat_id: int, message_id: int,
                text: str, kb: InlineKeyboardMarkup):
    """Безопасная правка сообщения-контейнера."""
    try:
        await bot.edit_message_text(
            text, chat_id=chat_id, message_id=message_id,
            parse_mode="HTML", reply_markup=kb,
        )
    except Exception as e:
        if "message is not modified" not in str(e).lower():
            raise


def _toggle_button(enabled: bool) -> InlineKeyboardButton:
    """Кнопка-переключатель: показывает текущее состояние, нажатие меняет его."""
    if enabled:
        return InlineKeyboardButton(text="🟢 Мониторинг включён",
                                    callback_data="mon:toggle:off")
    return InlineKeyboardButton(text="🔴 Мониторинг выключен",
                                callback_data="mon:toggle:on")


# ────────────────────────────────────────────────────────────────────
# Экраны
# ────────────────────────────────────────────────────────────────────

@router.callback_query(F.data == "mon:menu")
async def cb_menu(call: CallbackQuery, state: FSMContext):
    if not _is_admin(call.from_user.id):
        await call.answer()
        return
    await state.clear()
    await call.answer()

    text = _status_text()
    kb = _kb_main()

    # Если авторизован — добавим кнопку вкл/выкл мониторинга и счётчик.
    if is_configured() and is_authorized():
        enabled = await storage.is_monitoring_enabled()
        watched = await storage.get_all_watched()
        text += f"\n📋 В списке: <b>{len(watched)}</b> пользователь(ей)."
        # Вставим кнопку вкл/выкл ПЕРЕД кнопками навигации
        kb.inline_keyboard.insert(0, [_toggle_button(enabled)])

    await _edit(call.bot, call.message.chat.id, call.message.message_id, text, kb)


@router.callback_query(F.data == "mon:noop")
async def cb_noop(call: CallbackQuery):
    await call.answer("Сначала задай TELETHON_API_ID/API_HASH в .env",
                      show_alert=True)


# ────────────────────────────────────────────────────────────────────
# Авторизация через чат
# ────────────────────────────────────────────────────────────────────

@router.callback_query(F.data == "mon:auth_start")
async def cb_auth_start(call: CallbackQuery, state: FSMContext):
    if not _is_admin(call.from_user.id):
        await call.answer()
        return
    await call.answer()

    if not is_configured():
        await call.message.answer(
            "⚠️ Сначала задай TELETHON_API_ID/API_HASH в .env и перезапусти бота."
        )
        return

    # Сбрасываем предыдущую незавершённую авторизацию.
    await reset_auth()
    await state.set_state(MonitorAuth.waiting_phone)
    await state.set_data({"container_id": call.message.message_id})

    await _edit(
        call.bot, call.message.chat.id, call.message.message_id,
        HEADER
        + "🔌 Подключение аккаунта Telethon\n\n"
          "1️⃣ Пришли номер телефона в формате <code>+7XXXXXXXXXX</code>.\n\n"
          "На него придёт код из Telegram.\n"
          "Номер нужен только один раз — затем сохранится файл сессии.",
        _kb_auth_phone(),
    )


@router.message(MonitorAuth.waiting_phone)
async def on_phone(message: Message, state: FSMContext):
    if not _is_admin(message.from_user.id):
        return

    phone = (message.text or "").strip()
    # Минимальная валидация: должен начинаться с + и содержать 7-15 цифр.
    digits = "".join(c for c in phone if c.isdigit())
    if not phone.startswith("+") or len(digits) < 7 or len(digits) > 15:
        await message.answer(
            "⚠️ Номер должен быть в формате <code>+7XXXXXXXXXX</code>. "
            "Попробуй ещё раз или нажми «Отмена».",
            parse_mode="HTML",
        )
        return

    # Номер из чата — это чувствительные данные, удаляем.
    try:
        await message.delete()
    except Exception:
        pass

    data = await state.get_data()
    container_id = data.get("container_id")
    await _edit(
        message.bot, message.chat.id, container_id,
        HEADER + "⏳ Отправляю код на номер…",
        _kb_auth_code(),
    )

    try:
        await request_code(phone)
    except Exception as e:
        log.exception("request_code failed")
        await _edit(
            message.bot, message.chat.id, container_id,
            HEADER + f"❌ Не удалось отправить код: {e}\n\n"
                     "Проверь номер и попробуй снова.",
            _kb_auth_code(),
        )
        return

    await state.set_state(MonitorAuth.waiting_code)
    await _edit(
        message.bot, message.chat.id, container_id,
        HEADER
        + "💬 Код отправлен!\n\n"
          "2️⃣ Пришли код из Telegram сюда (можно с пробелами — "
          "нормализую сам).",
        _kb_auth_code(),
    )


@router.message(MonitorAuth.waiting_code)
async def on_code(message: Message, state: FSMContext):
    if not _is_admin(message.from_user.id):
        return

    code = (message.text or "").strip()
    if not code or code.startswith("/"):
        await state.clear()
        return

    # Код — удаляем из чата (может быть перехвачен).
    try:
        await message.delete()
    except Exception:
        pass

    data = await state.get_data()
    container_id = data.get("container_id")

    await _edit(
        message.bot, message.chat.id, container_id,
        HEADER + "⏳ Проверяю код…",
        _kb_auth_code(),
    )

    result = await sign_in_with_code(code)

    if result.get("ok"):
        # Успех — запускаем мониторинг, если он был включён в настройках.
        bot_ref = message.bot
        # По умолчанию включаем мониторинг при первой авторизации.
        if not await storage.is_monitoring_enabled():
            await storage.set_monitoring_enabled(True)
        await start_tracker_if_enabled(bot_ref, get_client())

        await state.clear()
        await _edit(
            message.bot, message.chat.id, container_id,
            HEADER
            + "✅ Аккаунт Telethon подключён!\n\n"
              "Файл сессии сохранён — при следующих перезапусках бота "
              "повторная авторизация не потребуется.\n\n"
              "Мониторинг включён. Добавь наблюдаемых кнопкой ниже.",
            _kb_main(),
        )
        # Кнопку вкл/выкл добавим через повторный вызов cb_menu
        await _refresh_main(message.bot, message.chat.id, container_id)
        return

    if result.get("need_password"):
        await state.set_state(MonitorAuth.waiting_password)
        await _edit(
            message.bot, message.chat.id, container_id,
            HEADER
            + "🔑 На аккаунте включён 2FA.\n\n"
              "3️⃣ Пришли пароль 2FA (облачный пароль Telegram).",
            _kb_auth_code(),
        )
        return

    # Какая-то ошибка — остаёмся в состоянии ввода кода.
    await _edit(
        message.bot, message.chat.id, container_id,
        HEADER + f"❌ {result.get('error', 'Неизвестная ошибка')}\n\n"
                 "Пришли код ещё раз или нажми «Запросить код заново».",
        _kb_auth_code(),
    )


@router.message(MonitorAuth.waiting_password)
async def on_password(message: Message, state: FSMContext):
    if not _is_admin(message.from_user.id):
        return

    password = (message.text or "").strip()
    if not password or password.startswith("/"):
        await state.clear()
        return

    # Пароль — обязательно удаляем из чата.
    try:
        await message.delete()
    except Exception:
        pass

    data = await state.get_data()
    container_id = data.get("container_id")

    result = await sign_in_with_password(password)

    if not result.get("ok"):
        await _edit(
            message.bot, message.chat.id, container_id,
            HEADER + f"❌ {result.get('error', 'Неизвестная ошибка')}\n\n"
                     "Попробуй ещё раз.",
            _kb_auth_code(),
        )
        return

    # Успех
    if not await storage.is_monitoring_enabled():
        await storage.set_monitoring_enabled(True)
    await start_tracker_if_enabled(message.bot, get_client())

    await state.clear()
    await _edit(
        message.bot, message.chat.id, container_id,
        HEADER
        + "✅ Аккаунт Telethon подключён (с 2FA)!\n\n"
          "Мониторинг включён. Добавь наблюдаемых кнопкой ниже.",
        _kb_main(),
    )
    await _refresh_main(message.bot, message.chat.id, container_id)


@router.callback_query(F.data == "mon:auth_cancel")
async def cb_auth_cancel(call: CallbackQuery, state: FSMContext):
    if not _is_admin(call.from_user.id):
        await call.answer()
        return
    await call.answer()
    await state.clear()
    await reset_auth()
    await cb_menu(call, state)


# ────────────────────────────────────────────────────────────────────
# Включение/выключение мониторинга
# ────────────────────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("mon:toggle:"))
async def cb_toggle(call: CallbackQuery, state: FSMContext):
    if not _is_admin(call.from_user.id):
        await call.answer()
        return
    await call.answer()

    if not is_authorized():
        await call.answer(
            "Сначала подключи аккаунт Telethon (кнопка «Подключить»).",
            show_alert=True,
        )
        return

    action = call.data.split(":")[-1]
    if action == "on":
        await storage.set_monitoring_enabled(True)
        await start_tracker_if_enabled(call.bot, get_client())
    else:
        await storage.set_monitoring_enabled(False)
        await stop_tracker()

    await cb_menu(call, state)


async def _refresh_main(bot: Bot, chat_id: int, message_id: int):
    """Перерисовывает главный экран раздела после изменения состояния.
    Используется после авторизации, чтобы показалась актуальная кнопка вкл/выкл.
    """
    enabled = await storage.is_monitoring_enabled()
    watched = await storage.get_all_watched()
    text = HEADER + "✅ Telethon подключён."
    text += f"\n📋 В списке: <b>{len(watched)}</b> пользователь(ей)."
    kb = _kb_main()
    kb.inline_keyboard.insert(0, [_toggle_button(enabled)])
    await _edit(bot, chat_id, message_id, text, kb)


# ────────────────────────────────────────────────────────────────────
# Добавление наблюдаемого
# ────────────────────────────────────────────────────────────────────

@router.callback_query(F.data == "mon:add")
async def cb_add(call: CallbackQuery, state: FSMContext):
    if not _is_admin(call.from_user.id):
        await call.answer()
        return
    await call.answer()

    if not is_authorized():
        await call.answer(
            "Сначала подключи аккаунт Telethon.", show_alert=True,
        )
        return

    await state.set_state(MonitorAdd.waiting_target)
    await state.set_data({"container_id": call.message.message_id})
    await _edit(
        call.bot, call.message.chat.id, call.message.message_id,
        HEADER
        + "➕ Добавление в наблюдение\n\n"
          "Пришли:\n"
          "• <code>@username</code> — добавить по юзернейму\n"
          "• <code>123456789</code> — добавить по числовому ID\n\n"
          "Пользователи со скрытым «последним посещением» не покажут "
          "«онлайн» — для них уведомление не сработает.",
        _kb_add(),
    )


@router.message(MonitorAdd.waiting_target)
async def on_target(message: Message, state: FSMContext):
    if not _is_admin(message.from_user.id):
        return

    raw = (message.text or "").strip()
    if not raw or raw.startswith("/"):
        await state.clear()
        return

    # Ввод (@username или user_id) — это чувствительная информация
    # о том, кого ты наблюдаешь. Удаляем сразу, чтобы не светился в чате.
    try:
        await message.delete()
    except Exception:
        pass

    data = await state.get_data()
    container_id = data.get("container_id")

    target = raw.lstrip("@")
    client = get_client()

    # Числовой ID — добавляем без резолва (Telethon опросит при первой проверке).
    if target.lstrip("-").isdigit():
        user_id = int(target)
        await storage.add_watched(user_id)
        await state.clear()
        await _render_list(
            message.bot, message.chat.id, container_id,
            notice=f"✅ Добавлен пользователь с ID <code>{user_id}</code>.",
        )
        return

    # Username — резолвим через Telethon, чтобы получить актуальное имя.
    if client is None:
        await _edit(
            message.bot, message.chat.id, container_id,
            HEADER + "❌ Telethon-клиент не запущен.",
            _kb_add(),
        )
        return

    try:
        entity = await client.get_entity(target)
    except Exception as e:
        await _edit(
            message.bot, message.chat.id, container_id,
            HEADER + f"❌ Не удалось найти @{escape(target)}: {escape(str(e))}",
            _kb_add(),
        )
        return

    await storage.add_watched(
        entity.id,
        username=target,
        first_name=getattr(entity, "first_name", None),
        last_name=getattr(entity, "last_name", None),
    )
    name = " ".join(filter(None, [
        getattr(entity, "first_name", None),
        getattr(entity, "last_name", None),
    ])) or target

    await state.clear()
    await _render_list(
        message.bot, message.chat.id, container_id,
        notice=f"✅ Добавлен <b>{escape(name)}</b> @{escape(target)} (id={entity.id})",
    )


@router.callback_query(F.data == "mon:add_cancel")
async def cb_add_cancel(call: CallbackQuery, state: FSMContext):
    if not _is_admin(call.from_user.id):
        await call.answer()
        return
    await call.answer()
    await state.clear()
    await _render_list(call.bot, call.message.chat.id, call.message.message_id)


# ────────────────────────────────────────────────────────────────────
# Список наблюдения
# ────────────────────────────────────────────────────────────────────

async def _render_list(bot: Bot, chat_id: int, message_id: int, notice: str = ""):
    """
    Экран «Список наблюдения»:
      ➕ Добавить в наблюдение
      🗑 <человек>            — по кнопке на каждого, нажатие удаляет
      ⬅️ Назад | 🏠 На главную
    """
    watched = await storage.get_all_watched()

    lines = [HEADER + "📋 <b>Список наблюдения</b>"]
    if notice:
        lines.append(notice)
    lines.append("")

    kb_rows: list[list[InlineKeyboardButton]] = [[InlineKeyboardButton(
        text="➕ Добавить в наблюдение", callback_data="mon:add",
    )]]

    if not watched:
        lines.append("Пока никого. Нажми «➕ Добавить в наблюдение».")
    else:
        for r in watched:
            name = " ".join(filter(None, [
                r.get("first_name"), r.get("last_name")
            ])) or f"user_{r['user_id']}"
            uname = f" @{escape(r['username'])}" if r.get("username") else ""
            state_emoji = "🟢" if r["was_online"] else "⚫"
            lines.append(f"{state_emoji} <code>{r['user_id']}</code>{uname} — {escape(name)}")
            kb_rows.append([InlineKeyboardButton(
                text=f"🗑 {name[:30]} (id={r['user_id']})",
                callback_data=f"mon:del:{r['user_id']}",
            )])
        lines.append("\n<i>Нажми на человека, чтобы убрать его из наблюдения.</i>")

    kb_rows.append([
        InlineKeyboardButton(text="⬅️ Назад", callback_data="mon:menu"),
        InlineKeyboardButton(text="🏠 На главную", callback_data="start_main"),
    ])

    await _edit(bot, chat_id, message_id, "\n".join(lines),
                InlineKeyboardMarkup(inline_keyboard=kb_rows))


@router.callback_query(F.data == "mon:list")
async def cb_list(call: CallbackQuery, state: FSMContext):
    if not _is_admin(call.from_user.id):
        await call.answer()
        return
    await call.answer()
    await state.clear()
    await _render_list(call.bot, call.message.chat.id, call.message.message_id)


@router.callback_query(F.data.startswith("mon:del:"))
async def cb_del(call: CallbackQuery, state: FSMContext):
    if not _is_admin(call.from_user.id):
        await call.answer()
        return

    user_id = int(call.data.split(":")[-1])
    await storage.remove_watched(user_id)
    await call.answer("Убрано из наблюдения")
    await _render_list(call.bot, call.message.chat.id, call.message.message_id)


@router.callback_query(F.data == "mon:close_notify")
async def cb_close_notify(call: CallbackQuery):
    """Закрывает уведомление о входе пользователя — удаляет сообщение.
    Никаких проверок: кнопка доступна только админу, а уведомления
    приходят только админу.
    """
    await call.answer()
    try:
        await call.message.delete()
    except Exception:
        pass


# ────────────────────────────────────────────────────────────────────
# Текстовые команды (опционально, для быстрого доступа)
# ────────────────────────────────────────────────────────────────────

@router.message(Command("mon"))
async def cmd_mon(message: Message):
    if not _is_admin(message.from_user.id):
        return
    text = _status_text()
    if is_configured() and is_authorized():
        enabled = await storage.is_monitoring_enabled()
        watched = await storage.get_all_watched()
        text += f"\n📋 В списке: <b>{len(watched)}</b> пользователь(ей)."
        text += "\nСтатус: " + ("🟢 включён" if enabled else "⚫ выключен")
    await message.answer(text, parse_mode="HTML", reply_markup=_kb_main())
