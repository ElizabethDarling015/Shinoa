"""
Автотест API для Playerok Parser (Настройки → ⏰ Автотест API).

Раз в день в заданное время запускает тот же «Тест API», что и режим
тестирования «Тест API» (main.py collect <ниша> --test --api-test), но не как
поток в меню, а тихо в фоне:
  • всё чисто (нет 🟨/🟥) — сообщения нет, только строка «Последняя проверка»
    на экране автотеста;
  • есть 🟨 или 🟥, тест упал или не уложился во время — сообщение в чат с
    файлом отчёта.
Кнопка «▶️ Проверить сейчас» запускает то же самое немедленно и присылает
результат всегда.

Расписание — без APScheduler: фоновый цикл раз в минуту проверяет, наступило
ли сегодня время проверки и была ли она уже сегодня. Поэтому если в момент
проверки Shinoa не работала (VM выключена), проверка пройдёт сразу после её
запуска. Ручной «Тест API» в режиме тестирования это никак не трогает.

Настройки — в общем <service>_settings.json (mgr.get_settings/set_setting):
auto_api_test_enabled ("1"/нет), auto_api_test_time ("10:00"),
auto_api_test_url, auto_api_test_chat_id, auto_api_test_last (JSON
последнего результата), auto_api_test_last_date (YYYY-MM-DD, местная дата).
"""

import asyncio
import json
import logging
import subprocess
import time
from datetime import datetime
from pathlib import Path

import pytz

from config import DEFAULT_TIMEZONE
from services import proxy_pairs
from services import service_manager as mgr
from services.paths import STATUS_DIR
from services.service_registry import get_service

logger = logging.getLogger(__name__)

SERVICE_ID = "playerok"
DEFAULT_TIME = "10:00"
DEFAULT_URL = "https://playerok.com/roblox/robux"
TIME_CHOICES = ("06:00", "08:00", "10:00", "12:00", "14:00", "18:00", "20:00", "22:00")
TIMEOUT_SECONDS = 5 * 60   # тест API идёт до минуты; 5 минут — значит что-то повисло
CHECK_EVERY_SECONDS = 60

_lock = asyncio.Lock()
_loop_task: asyncio.Task | None = None
# Колбэки «состояние автотеста изменилось» (начало и конец прогона) — UI
# перерисовывает экран автотеста там, где он сейчас открыт (и только там).
_listeners: list = []


def add_listener(fn) -> None:
    if fn not in _listeners:
        _listeners.append(fn)


async def _notify(bot) -> None:
    for fn in list(_listeners):
        try:
            await fn(bot)
        except Exception as e:  # noqa: BLE001
            logger.warning("Автотест API: не удалось обновить экран: %s", e)


def is_running() -> bool:
    return _lock.locked()


def _tz():
    return pytz.timezone(DEFAULT_TIMEZONE)


def get_config(service_id: str = SERVICE_ID) -> dict:
    s = mgr.get_settings(service_id)
    try:
        last = json.loads(s.get("auto_api_test_last") or "null")
    except json.JSONDecodeError:
        last = None
    return {
        "enabled": s.get("auto_api_test_enabled") == "1",
        "time": s.get("auto_api_test_time") or DEFAULT_TIME,
        "url": s.get("auto_api_test_url") or DEFAULT_URL,
        "chat_id": int(s["auto_api_test_chat_id"]) if s.get("auto_api_test_chat_id") else None,
        "last": last,
        "last_date": s.get("auto_api_test_last_date"),
    }


def set_enabled(enabled: bool, chat_id: int, service_id: str = SERVICE_ID) -> None:
    mgr.set_setting(service_id, "auto_api_test_enabled", "1" if enabled else None)
    mgr.set_setting(service_id, "auto_api_test_chat_id", str(chat_id))
    if enabled:
        _skip_today_if_time_passed(service_id)


def set_time(hhmm: str, service_id: str = SERVICE_ID) -> None:
    mgr.set_setting(service_id, "auto_api_test_time", hhmm)
    _skip_today_if_time_passed(service_id)


def set_url(url: str, service_id: str = SERVICE_ID) -> None:
    mgr.set_setting(service_id, "auto_api_test_url", url)


def _skip_today_if_time_passed(service_id: str) -> None:
    """Включили (или сменили время) в 19:00 при времени 10:00 — первая проверка
    завтра, а не сию минуту: для «сейчас» есть отдельная кнопка."""
    cfg = get_config(service_id)
    now = datetime.now(_tz())
    if now.strftime("%H:%M") >= cfg["time"]:
        mgr.set_setting(service_id, "auto_api_test_last_date", now.strftime("%Y-%m-%d"))
    else:
        mgr.set_setting(service_id, "auto_api_test_last_date", None)


def is_due(cfg: dict, now: datetime) -> bool:
    """Включён, сегодняшнее время проверки наступило, а сегодня ещё не проверяли."""
    if not cfg["enabled"]:
        return False
    return now.strftime("%H:%M") >= cfg["time"] and cfg["last_date"] != now.strftime("%Y-%m-%d")


def _pick_pair(service_id: str) -> dict | None:
    """Наименее загруженная свободная пара, а если все заняты потоками — всё равно
    первая: тест API — минута лёгких запросов, лимит потоков на пару ему не нужен."""
    pair = mgr.pick_pair_for_new_thread(service_id)
    if pair is None:
        pairs = proxy_pairs.get_pairs(service_id)
        pair = pairs[0] if pairs else None
    return pair


def _cleanup_old_files(keep: Path) -> None:
    """Оставляем только файлы последнего автотеста — иначе за год накопится 365 штук."""
    for f in STATUS_DIR.glob("autotest_*"):
        if not f.name.startswith(keep.stem):
            try:
                f.unlink()
            except OSError:
                pass


async def run_once(service_id: str = SERVICE_ID) -> dict:
    """
    Один прогон «Тест API». Возвращает итог:
    {"at", "ok", "warn", "err", "status", "text", "file", "pair_id", "error"}.
    Никогда не бросает исключение наружу — ошибка запуска тоже результат.
    """
    async with _lock:
        cfg_service = get_service(service_id)
        cfg = get_config(service_id)
        at = datetime.now(_tz()).strftime("%d.%m %H:%M")
        result = {"at": at, "ok": False, "warn": 0, "err": 0, "status": "error", "text": None,
                  "file": None, "pair_id": None, "error": None, "url": cfg["url"]}
        if not cfg_service or not (cfg_service.get("python") and cfg_service.get("entry")):
            result["error"] = "сервис не настроен на этой машине (пути в .env)"
            return result

        stamp = int(time.time())
        status_file = STATUS_DIR / f"autotest_{service_id}_{stamp}.json"
        log_file = STATUS_DIR / f"autotest_{service_id}_{stamp}.log"
        pair = _pick_pair(service_id)
        result["pair_id"] = pair["id"] if pair else None
        params = {"test": True, "url": cfg["url"], "api_test": True}  # как режим «Тест API»
        cmd = mgr._build_command(
            service_id, cfg_service, params, status_file,
            proxy=pair["proxy"] if pair else None,
            cookies_file=pair["cookies_file"] if pair else None,
            user_agent=pair.get("user_agent") if pair else None,
        )
        logger.info("Автотест API: %s", " ".join(cmd))
        try:
            with open(log_file, "wb") as log_fh:
                process = subprocess.Popen(cmd, cwd=cfg_service.get("cwd"), stdout=log_fh,
                                           stderr=subprocess.STDOUT, start_new_session=True)
                started = time.monotonic()
                while process.poll() is None:
                    if time.monotonic() - started > TIMEOUT_SECONDS:
                        process.kill()
                        result["error"] = f"тест не уложился в {TIMEOUT_SECONDS // 60} мин и остановлен"
                        break
                    await asyncio.sleep(2)
        except OSError as e:
            result["error"] = f"не запустился: {e}"
            return result

        try:
            status = json.loads(status_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            status = {}
        result["status"] = status.get("status") or "error"
        result["warn"] = status.get("api_warn_count") or 0
        result["err"] = status.get("api_error_count") or 0
        result["text"] = status.get("result_text")
        result["file"] = status.get("result_file")
        if result["status"] != "done" and not result["error"]:
            result["error"] = status.get("error") or f"парсер завершился без результата (лог: {log_file.name})"
        result["ok"] = result["status"] == "done" and not result["error"] and \
            result["warn"] == 0 and result["err"] == 0
        _cleanup_old_files(status_file)
        return result


def save_last(result: dict, service_id: str = SERVICE_ID) -> None:
    keep = {k: result.get(k) for k in ("at", "ok", "warn", "err", "error")}
    mgr.set_setting(service_id, "auto_api_test_last", json.dumps(keep, ensure_ascii=False))


def verdict(result: dict | None) -> str:
    """Строка «Последняя проверка» для экрана и заголовок сообщения."""
    if not result:
        return "ещё не было"
    if result.get("error"):
        return f"{result['at']} — ‼️ {result['error']}"
    if result.get("ok"):
        return f"{result['at']} — ✅ без изменений"
    parts = []
    if result.get("err"):
        parts.append(f"🟥 поломок {result['err']}")
    if result.get("warn"):
        parts.append(f"🟨 изменений {result['warn']}")
    return f"{result['at']} — " + ", ".join(parts)


async def _send_result(bot, chat_id: int, result: dict, manual: bool) -> None:
    """Результат — всегда ОТДЕЛЬНЫМ сообщением с кнопкой «Закрыть»; рабочее
    сообщение Shinoa (где пользователь ставит потоки) не трогаем."""
    from aiogram.types import FSInputFile, InlineKeyboardMarkup, InlineKeyboardButton
    close = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="❌ Закрыть", callback_data="close_message")]])

    head = "⏰ <b>Автотест API</b>" + (" (запуск вручную)" if manual else "")
    body = result.get("text") or ""
    if result.get("error"):
        body = f"‼️ {result['error']}" + (f"\n\n{body}" if body else "")
    text = f"{head}\n\n{body}".strip()
    file = result.get("file")
    try:
        if file and Path(file).exists():
            await bot.send_document(chat_id, FSInputFile(file), caption=text[:1024], parse_mode="HTML",
                                    reply_markup=close)
        else:
            await bot.send_message(chat_id, text[:4096], parse_mode="HTML", reply_markup=close)
    except Exception as e:  # noqa: BLE001 — сообщение не должно ронять цикл
        logger.warning("Автотест API: не удалось отправить результат: %s", e)


async def run_and_report(bot, chat_id: int | None, manual: bool = False,
                         service_id: str = SERVICE_ID) -> dict:
    """Прогон + запись итога + сообщение (по расписанию — только если не чисто)."""
    task = asyncio.create_task(run_once(service_id))
    await asyncio.sleep(0)   # run_once успел взять _lock — экран покажет «⏳ идёт проверка»
    await _notify(bot)
    result = await task
    save_last(result, service_id)
    await _notify(bot)
    if chat_id and (manual or not result["ok"]):
        await _send_result(bot, chat_id, result, manual)
    return result


async def _loop(bot, service_id: str) -> None:
    while True:
        try:
            cfg = get_config(service_id)
            now = datetime.now(_tz())
            if is_due(cfg, now) and not _lock.locked():
                # дату пишем ДО прогона: если тест повиснет или Shinoa перезапустят
                # посреди него, сегодня он не будет запускаться по кругу
                mgr.set_setting(service_id, "auto_api_test_last_date", now.strftime("%Y-%m-%d"))
                await run_and_report(bot, cfg["chat_id"], manual=False, service_id=service_id)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.exception("Автотест API: ошибка цикла: %s", e)
        await asyncio.sleep(CHECK_EVERY_SECONDS)


def start_loop(bot, service_id: str = SERVICE_ID) -> asyncio.Task:
    """Вызывается один раз при старте бота (bot.py)."""
    global _loop_task
    if _loop_task is None or _loop_task.done():
        _loop_task = asyncio.create_task(_loop(bot, service_id))
    return _loop_task
