"""Мониторинг онлайна: режим реального времени + fallback-поллинг.

Два механизма:
  1. Telethon-событие events.UserUpdate — присылается сервером Telegram
     почти мгновенно при изменении статуса пользователя. Это основной
     источник уведомлений: событие приходит в течение ~1-2 секунд.
  2. Fallback-поллинг каждые MONITOR_FALLBACK_INTERVAL секунд (по
     умолчанию 120) — подстраховка на случай, если сервер Telegram
     не прислал UserUpdate для конкретного пользователя (такое бывает
     для пользователей не из твоих контактов/диалогов).

Оба механизма:
  - обновляют was_online в БД (поэтому список /watchlist всегда актуален),
  - при переходе offline → online шлют уведомление админу.
"""
import os
import asyncio
import logging
import time

from telethon import events
from telethon.tl.types import UserStatusOnline

import config
from . import storage
from .client import get_client, is_authorized

log = logging.getLogger(__name__)

# Cooldown между уведомлениями для одного пользователя.
# Снижен с 300 → 60 сек: если пользователь реально перезашёл через минуту,
# это полезно знать. Если он часто дёргается online/offline — не заспамит.
NOTIFY_COOLDOWN = int(os.getenv("MONITOR_NOTIFY_COOLDOWN", "60"))

# Интервал fallback-поллинга. Не делай меньше 60 — Telegram ругается
# на частые get_entity на одних и тех же пользователях.
FALLBACK_INTERVAL = int(os.getenv("MONITOR_FALLBACK_INTERVAL", "120"))

# Ссылки: фоновая задача fallback-поллинга + признак того, что
# event-handler уже повешен на клиент (чтобы не дублировать при
# повторных start/stop).
_task: asyncio.Task | None = None
_handler_registered: bool = False


def _admin_id():
    """ID администратора = первый пользователь из ALLOWED_USERS."""
    if config.ALLOWED_USERS:
        return config.ALLOWED_USERS[0]
    return None


def _display_name(entity, row=None):
    """Формирует отображаемое имя: 'Имя Фамилия (@username)'.
    Берёт данные из entity (если есть) или из строки БД.
    """
    first = getattr(entity, "first_name", None) if entity else None
    last = getattr(entity, "last_name", None) if entity else None
    uname = getattr(entity, "username", None) if entity else None

    if not first and row:
        first = row.get("first_name")
        last = row.get("last_name")
        uname = row.get("username")

    parts = [p for p in (first, last) if p]
    name = " ".join(parts) or f"user_{(entity.id if entity else (row or {}).get('user_id'))}"
    if uname:
        name += f" (@{uname})"
    return name


async def _notify_online(bot, admin_id, user_id, entity, row):
    """Отправляет уведомление админу при переходе offline→online.
    Учитывает cooldown, чтобы не спамить.
    """
    now = int(time.time())
    last_notified = (row or {}).get("last_notified_ts", 0)
    if now - last_notified < NOTIFY_COOLDOWN:
        log.debug("Пропускаю уведомление для %s — cooldown %s/%s сек",
                  user_id, now - last_notified, NOTIFY_COOLDOWN)
        return

    name = _display_name(entity, row)
    try:
        # Локальный импорт, чтобы избежать циклической зависимости
        # (handlers.py импортирует из tracker.py).
        from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✖️ Закрыть",
                                 callback_data="mon:close_notify"),
        ]])
        await bot.send_message(
            admin_id,
            f"🟢 <b>{name}</b> зашёл в Telegram",
            parse_mode="HTML",
            reply_markup=kb,
        )
        await storage.mark_notified(user_id)
        log.info("Уведомление: %s (id=%s) онлайн", name, user_id)
    except Exception as e:
        log.error("Не удалось отправить уведомление: %s", e)


async def _process_user_status(bot, admin_id, user_id, entity, row):
    """Универсальная обработка: обновляет was_online в БД и при
    переходе offline→online шлёт уведомление. Используется и из
    event-handler, и из fallback-цикла.
    """
    status = getattr(entity, "status", None)
    is_online = isinstance(status, UserStatusOnline)
    was_online = bool(row.get("was_online"))

    # Всегда обновляем имя/username в БД — могло измениться.
    await storage.update_status(
        user_id, is_online,
        first_name=getattr(entity, "first_name", None),
        last_name=getattr(entity, "last_name", None),
        username=getattr(entity, "username", None),
    )

    if is_online and not was_online:
        await _notify_online(bot, admin_id, user_id, entity, row)


# ────────────────────────────────────────────────────────────────────
# 1. Real-time через events.UserUpdate
# ────────────────────────────────────────────────────────────────────

async def _on_user_update(event, bot, admin_id):
    """Вызывается Telethon-ом почти мгновенно при изменении статуса.

    Срабатывает для пользователей, которых Telethon-аккаунт «знает» —
    то есть добавленных через /watch (мы их резолвили через get_entity).
    """
    user_id = event.user_id

    # Пользователь не в списке наблюдения — игнорируем.
    watched = await storage.get_all_watched()
    row = next((w for w in watched if w["user_id"] == user_id), None)
    if row is None:
        return

    # Пользователь мог скрыть last_seen — тогда event.online будет None.
    # Для наших целей это эквивалентно «не онлайн».
    is_online = bool(getattr(event, "online", False))
    was_online = bool(row.get("was_online"))

    client = get_client()
    entity = None
    try:
        entity = await client.get_entity(user_id)
    except Exception as e:
        log.debug("get_entity(%s) в event не удалось: %s", user_id, e)
        # Даже без entity можем обновить was_online в БД по event.online.
        await storage.update_status(user_id, is_online)

    if entity is not None:
        await storage.update_status(
            user_id, is_online,
            first_name=getattr(entity, "first_name", None),
            last_name=getattr(entity, "last_name", None),
            username=getattr(entity, "username", None),
        )

    if is_online and not was_online:
        await _notify_online(bot, admin_id, user_id, entity, row)
        log.debug("UserUpdate → уведомление: %s", user_id)


# ────────────────────────────────────────────────────────────────────
# 2. Fallback-поллинг
# ────────────────────────────────────────────────────────────────────

async def _fallback_loop(bot, admin_id):
    """Подстраховка: периодически опрашивает всех наблюдаемых,
    чтобы поймать статус-изменения, для которых не пришёл UserUpdate.
    """
    log.info("Fallback-поллинг запущен (интервал %s сек)", FALLBACK_INTERVAL)
    while True:
        try:
            client = get_client()
            if client is None or not is_authorized():
                await asyncio.sleep(60)
                continue

            watched = await storage.get_all_watched()
            for row in watched:
                user_id = row["user_id"]
                try:
                    entity = await client.get_entity(user_id)
                except Exception as e:
                    log.debug("fallback get_entity(%s) не удалось: %s",
                              user_id, e)
                    continue
                await _process_user_status(bot, admin_id, user_id, entity, row)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Ошибка в fallback-цикле")
        await asyncio.sleep(FALLBACK_INTERVAL)


# ────────────────────────────────────────────────────────────────────
# Управление
# ────────────────────────────────────────────────────────────────────

async def start_tracker_if_enabled(bot, client=None):
    """Регистрирует event-handler и запускает fallback-цикл, если:
       - флаг enabled=True в monitor_state,
       - клиент Telethon авторизован,
       - задача ещё не запущена.
    """
    global _task, _handler_registered

    admin_id = _admin_id()
    if admin_id is None:
        log.error("ALLOWED_USERS пуст в .env — мониторинг не запущен.")
        return

    if _task is not None and not _task.done():
        return  # уже работает

    await storage.ensure_schema()

    if not await storage.is_monitoring_enabled():
        log.info("Мониторинг выключен в настройках (кнопкой «Отключить»).")
        return

    if not is_authorized():
        log.info("Telethon не авторизован — мониторинг ждёт авторизации.")
        return

    # Регистрируем event-handler один раз — он остаётся на клиенте
    # до отключения сессии. Проверка enabled делается внутри handler.
    if not _handler_registered:
        @client.on(events.UserUpdate)
        async def _user_update_handler(event):
            # Внутренняя проверка: если мониторинг выключили кнопкой —
            # не шлём уведомления (но DB обновлять можно — данные не теряются).
            if not await storage.is_monitoring_enabled():
                return
            await _on_user_update(event, bot, admin_id)

        _handler_registered = True
        log.info("✅ Telethon events.UserUpdate handler зарегистрирован — "
                 "уведомления приходят в реальном времени")

    _task = asyncio.create_task(_fallback_loop(bot, admin_id))
    log.info("Мониторинг онлайна запущен (cooldown=%s сек, fallback=%s сек)",
             NOTIFY_COOLDOWN, FALLBACK_INTERVAL)


async def stop_tracker():
    """Останавливает fallback-цикл. Event-handler остаётся на клиенте,
    но из-за внутренней проверки enabled он просто ничего не делает.
    """
    global _task
    if _task is not None and not _task.done():
        _task.cancel()
        try:
            await _task
        except asyncio.CancelledError:
            pass
    _task = None
    log.info("Цикл мониторинга остановлен.")
