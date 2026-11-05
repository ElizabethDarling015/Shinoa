"""Telethon-клиент и авторизация через чат бота (не через CLI).

Жизненный цикл:
  1. При старте бота под systemd вызывается check_saved_session().
     Если файл <session_name>.session существует и валиден — клиент
     подключается и возвращается. Если нет — возвращает None, бот
     продолжает работать, мониторинг ждёт авторизации.
  2. Авторизация выполняется через чат бота в handlers.py (FSM):
     телефон → код из Telegram → (если 2FA) пароль.
     После успешной sign_in() клиент сохраняется в модуле, сессия
     записывается в файл — при следующем перезапуске бота повторно
     авторизоваться не нужно.
"""
import os
import logging
import asyncio

from telethon import TelegramClient
from telethon.errors import (
    SessionPasswordNeededError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    FloodWaitError,
)

log = logging.getLogger(__name__)

API_ID = os.getenv("TELETHON_API_ID")
API_HASH = os.getenv("TELETHON_API_HASH")
SESSION_NAME = os.getenv("MONITOR_SESSION_NAME", "shinoa_monitor")

# Активный клиент (None, пока не подключён).
_client: TelegramClient | None = None

# Телефон и хэш кода, ожидающего ввода в FSM.
# Кладётся сюда в момент send_code_request, чтобы хендлер ввода кода
# мог достать phone_code_hash. Хранится в памяти (один активный вход
# за раз), поскольку бот однопользовательский.
_pending_auth: dict = {}


def is_configured() -> bool:
    """True, если в .env заданы TELETHON_API_ID и TELETHON_API_HASH."""
    return bool(API_ID and API_HASH)


async def check_saved_session() -> TelegramClient | None:
    """Проверяет, есть ли сохранённая валидная сессия Telethon.

    Возвращает подключённый клиент или None (если сессии нет /
    невалидна / API_ID не задан). Никакого интерактива — безопасно
    вызывать под systemd.
    """
    global _client

    if not is_configured():
        log.warning(
            "Мониторинг онлайна выключен: "
            "TELETHON_API_ID/API_HASH не заданы в .env"
        )
        return None

    session_file = f"{SESSION_NAME}.session"
    if not os.path.exists(session_file):
        log.info("Файл сессии Telethon не найден (%s). "
                 "Авторизация будет через чат бота.", session_file)
        return None

    try:
        client = TelegramClient(SESSION_NAME, int(API_ID), API_HASH)
        await client.connect()
        if not await client.is_user_authorized():
            log.warning("Сессия Telethon невалидна — нужна повторная "
                       "авторизация через чат бота.")
            await client.disconnect()
            return None
        _client = client
        me = await client.get_me()
        log.info("Telethon подключён из сохранённой сессии: %s (id=%s)",
                 me.first_name, me.id)
        return client
    except Exception:
        log.exception("Не удалось подключить сохранённую сессию Telethon")
        return None


async def request_code(phone: str) -> str:
    """Отправляет код подтверждения на указанный номер.

    Возвращает phone_code_hash (внутренний идентификатор Telegram,
    нужен для sign_in). Сохраняет телефон и хэш в _pending_auth.
    """
    client = await _ensure_client()
    result = await client.send_code_request(phone)
    _pending_auth["phone"] = phone
    _pending_auth["phone_code_hash"] = result.phone_code_hash
    return result.phone_code_hash


async def sign_in_with_code(code: str) -> dict:
    """Подставляет код в sign_in. Возвращает статус:
       {"ok": True}                     — авторизация успешна
       {"need_password": True}          — включён 2FA, нужен пароль
       {"error": "..."}                 — код неверен / истёк / FloodWait
    """
    client = await _ensure_client()
    phone = _pending_auth.get("phone")
    phone_code_hash = _pending_auth.get("phone_code_hash")
    if not phone or not phone_code_hash:
        return {"error": "Сессия авторизации устарела. Начни заново с кнопки «Переподключить»."}

    # Нормализуем код: убираем пробелы/дефисы (Telegram присылает «1 23 45»)
    code = "".join(c for c in code if c.isdigit() or c.isalpha())

    try:
        await client.sign_in(
            phone=phone,
            code=code,
            phone_code_hash=phone_code_hash,
        )
    except SessionPasswordNeededError:
        return {"need_password": True}
    except PhoneCodeInvalidError:
        return {"error": "Неверный код. Попробуй ещё раз или запроси новый."}
    except PhoneCodeExpiredError:
        _pending_auth.clear()
        return {"error": "Код устарел. Запроси новый через «Переподключить»."}
    except FloodWaitError as e:
        return {"error": f"Слишком много попыток. Подожди {e.seconds} сек."}
    except Exception as e:
        log.exception("sign_in_with_code: ошибка")
        return {"error": f"Ошибка авторизации: {e}"}

    # Успех
    _pending_auth.clear()
    me = await client.get_me()
    log.info("Telethon авторизован: %s (id=%s)", me.first_name, me.id)
    return {"ok": True}


async def sign_in_with_password(password: str) -> dict:
    """Финальный шаг при включённом 2FA."""
    client = await _ensure_client()
    try:
        await client.sign_in(password=password)
    except Exception as e:
        log.exception("sign_in_with_password: ошибка")
        return {"error": f"Ошибка авторизации: {e}"}

    _pending_auth.clear()
    me = await client.get_me()
    log.info("Telethon авторизован (2FA): %s (id=%s)", me.first_name, me.id)
    return {"ok": True}


async def _ensure_client() -> TelegramClient:
    """Создаёт и подключает клиент, если ещё не создан."""
    global _client
    if _client is not None and _client.is_connected():
        return _client
    _client = TelegramClient(SESSION_NAME, int(API_ID), API_HASH)
    await _client.connect()
    return _client


def get_client() -> TelegramClient | None:
    return _client


def is_authorized() -> bool:
    """True, если клиент подключён и авторизован (по сохранённой сессии)."""
    if _client is None:
        return False
    return _client.is_connected()


async def stop_telethon_client():
    """Отключает клиент. Используется при остановке бота."""
    global _client
    if _client is not None:
        try:
            await _client.disconnect()
        except Exception:
            pass
        _client = None
        log.info("Telethon-клиент отключён.")


async def reset_auth():
    """Сбрасывает незавершённую авторизацию (телефон/хэш) в памяти.
    Сам клиент при этом остаётся подключённым (для повторной попытки)."""
    _pending_auth.clear()
