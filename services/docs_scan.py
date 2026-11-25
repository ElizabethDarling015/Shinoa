"""
Скан правовых документов Playerok (главное меню парсера → 📜 Скан документов).

Раз в день в заданное время запускает в парсере `main.py docs-check`: он
скачивает пять документов площадки (Условия продажи, Договор об использовании
сервисов, Пользовательское соглашение с приложением, Политика
конфиденциальности), сравнивает с прошлым сканом и отдаёт текст отчёта и
HTML-файл с подсветкой правок. Результат приходит ВСЕГДА — и «✅ без
изменений» тоже (так решено: молчание не отличить от неработающего скана).
Кнопка «▶️ Сканировать сейчас» — то же немедленно.

Устроено так же, как автотест API (services/auto_api_test.py): без
APScheduler, фоновый цикл раз в минуту; если в момент скана Shinoa не
работала, скан пройдёт сразу после её запуска. Ходит через наименее
загруженную пару прокси/куки (страницы под ddos-guard).

Настройки — в общем <service>_settings.json (mgr.get_settings/set_setting):
docs_scan_enabled ("1"/нет), docs_scan_time ("12:00"), docs_scan_chat_id,
docs_scan_last (JSON последнего итога), docs_scan_last_date (YYYY-MM-DD).

Контракт с парсером (status.json): result_text — сообщение (HTML Telegram),
result_file — HTML-отчёт, api_warn_count — документов с изменениями,
api_error_count — документов, текст которых не получен.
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
from services import auto_api_test
from services import service_manager as mgr
from services.paths import STATUS_DIR
from services.service_registry import get_service

logger = logging.getLogger(__name__)

SERVICE_ID = "playerok"
COMMAND = "docs-check"
DEFAULT_TIME = "12:00"
TIME_CHOICES = auto_api_test.TIME_CHOICES
TIMEOUT_SECONDS = 5 * 60   # 10 запросов, обычно до минуты
CHECK_EVERY_SECONDS = 60

_lock = asyncio.Lock()
_loop_task: asyncio.Task | None = None
_listeners: list = []


def add_listener(fn) -> None:
    if fn not in _listeners:
        _listeners.append(fn)


async def _notify(bot) -> None:
    for fn in list(_listeners):
        try:
            await fn(bot)
        except Exception as e:  # noqa: BLE001
            logger.warning("Скан документов: не удалось обновить экран: %s", e)


def is_running() -> bool:
    return _lock.locked()


def _tz():
    return pytz.timezone(DEFAULT_TIMEZONE)


def get_config(service_id: str = SERVICE_ID) -> dict:
    s = mgr.get_settings(service_id)
    try:
        last = json.loads(s.get("docs_scan_last") or "null")
    except json.JSONDecodeError:
        last = None
    return {
        "enabled": s.get("docs_scan_enabled") == "1",
        "time": s.get("docs_scan_time") or DEFAULT_TIME,
        "chat_id": int(s["docs_scan_chat_id"]) if s.get("docs_scan_chat_id") else None,
        "last": last,
        "last_date": s.get("docs_scan_last_date"),
    }


def set_enabled(enabled: bool, chat_id: int, service_id: str = SERVICE_ID) -> None:
    mgr.set_setting(service_id, "docs_scan_enabled", "1" if enabled else None)
    mgr.set_setting(service_id, "docs_scan_chat_id", str(chat_id))
    if enabled:
        _skip_today_if_time_passed(service_id)


def set_time(hhmm: str, service_id: str = SERVICE_ID) -> None:
    mgr.set_setting(service_id, "docs_scan_time", hhmm)
    _skip_today_if_time_passed(service_id)


def _skip_today_if_time_passed(service_id: str) -> None:
    """Включили (или сменили время) после сегодняшнего времени скана — первый скан
    завтра; для «сейчас» есть отдельная кнопка."""
    cfg = get_config(service_id)
    now = datetime.now(_tz())
    if now.strftime("%H:%M") >= cfg["time"]:
        mgr.set_setting(service_id, "docs_scan_last_date", now.strftime("%Y-%m-%d"))
    else:
        mgr.set_setting(service_id, "docs_scan_last_date", None)


def is_due(cfg: dict, now: datetime) -> bool:
    if not cfg["enabled"]:
        return False
    return now.strftime("%H:%M") >= cfg["time"] and cfg["last_date"] != now.strftime("%Y-%m-%d")


def build_command(cfg_service: dict, status_file: Path, pair: dict | None) -> list[str]:
    cmd = [cfg_service["python"], "-u", cfg_service["entry"], COMMAND, "--status-file", str(status_file)]
    if pair:
        if pair.get("proxy"):
            cmd += ["--proxy", pair["proxy"]]
        if pair.get("cookies_file"):
            cmd += ["--cookies-file", pair["cookies_file"]]
        if pair.get("user_agent"):
            cmd += ["--user-agent", pair["user_agent"]]
    return cmd


def _cleanup_old_files(keep: Path) -> None:
    for f in STATUS_DIR.glob("docsscan_*"):
        if not f.name.startswith(keep.stem):
            try:
                f.unlink()
            except OSError:
                pass


def parse_status(status: dict, result: dict) -> dict:
    """Итог скана из status.json парсера (вынесено отдельно — проверяется тестом)."""
    result["status"] = status.get("status") or "error"
    result["changed"] = status.get("api_warn_count") or 0
    result["errors"] = status.get("api_error_count") or 0
    result["text"] = status.get("result_text")
    result["file"] = status.get("result_file")
    if result["status"] != "done" and not result["error"]:
        result["error"] = status.get("error") or "парсер завершился без результата"
    result["ok"] = result["status"] == "done" and not result["error"] and result["errors"] == 0
    return result


async def run_once(service_id: str = SERVICE_ID) -> dict:
    """Один скан. Итог: {"at", "ok", "changed", "errors", "status", "text", "file", "pair_id", "error"}.
    Никогда не бросает исключение наружу — ошибка запуска тоже результат."""
    async with _lock:
        cfg_service = get_service(service_id)
        at = datetime.now(_tz()).strftime("%d.%m %H:%M")
        result = {"at": at, "ok": False, "changed": 0, "errors": 0, "status": "error", "text": None,
                  "file": None, "pair_id": None, "error": None}
        if not cfg_service or not (cfg_service.get("python") and cfg_service.get("entry")):
            result["error"] = "сервис не настроен на этой машине (пути в .env)"
            return result

        stamp = int(time.time())
        status_file = STATUS_DIR / f"docsscan_{service_id}_{stamp}.json"
        log_file = STATUS_DIR / f"docsscan_{service_id}_{stamp}.log"
        pair = auto_api_test._pick_pair(service_id)
        result["pair_id"] = pair["id"] if pair else None
        cmd = build_command(cfg_service, status_file, pair)
        logger.info("Скан документов: %s", " ".join(cmd))
        try:
            with open(log_file, "wb") as log_fh:
                process = subprocess.Popen(cmd, cwd=cfg_service.get("cwd"), stdout=log_fh,
                                           stderr=subprocess.STDOUT, start_new_session=True)
                started = time.monotonic()
                while process.poll() is None:
                    if time.monotonic() - started > TIMEOUT_SECONDS:
                        process.kill()
                        result["error"] = f"скан не уложился в {TIMEOUT_SECONDS // 60} мин и остановлен"
                        break
                    await asyncio.sleep(2)
        except OSError as e:
            result["error"] = f"не запустился: {e}"
            return result

        try:
            status = json.loads(status_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            status = {}
            if not result["error"]:
                # старый парсер без docs-check печатает справку и выходит, не создав status.json
                result["error"] = ("парсер не ответил — если он старый, обнови его "
                                   f"(Настройки → 🔄 Обновить); лог: {log_file.name}")
        parse_status(status, result)
        _cleanup_old_files(status_file)
        return result


def save_last(result: dict, service_id: str = SERVICE_ID) -> None:
    keep = {k: result.get(k) for k in ("at", "ok", "changed", "errors", "error")}
    mgr.set_setting(service_id, "docs_scan_last", json.dumps(keep, ensure_ascii=False))


def verdict(result: dict | None) -> str:
    """Строка «Последний скан» на экране."""
    if not result:
        return "ещё не было"
    if result.get("error"):
        return f"{result['at']} — ‼️ {result['error']}"
    parts = []
    if result.get("errors"):
        parts.append(f"‼️ не получено документов: {result['errors']}")
    if result.get("changed"):
        parts.append(f"✏️ изменения в {result['changed']}")
    return f"{result['at']} — " + (", ".join(parts) if parts else "✅ без изменений")


def _format_for_telegram(text: str) -> str:
    """Финальная косметика сообщения скана документов для Telegram.

    Парсер (docs_check.telegram_text) собирает сообщение из шапки и блоков
    по документам, склеивая блоки через пустую строку. Для однострочных
    «✅ … — без изменений» это даёт «двойные» пропуски между записями — в
    Telegram они выглядят рыхло. Убираем пустые строки между записями, но
    оставляем одну пустую строку после шапки (визуальный отступ заголовка).

    «без изменений» — жирным: в документах с правками статус и так выделен
    («✏️ <b>…</b> — изменений: N»), а у «без изменений» статус был plain —
    теперь он читается так же чётко.

    На входе — HTML (parse_mode=HTML). «без изменений» встречается только в
    однострочных блоках «✅ <название> — без изменений», других вхождений
    формулировки в тексте скана нет, так что теги остаются сбалансированными.
    """
    parts = text.split("\n\n")
    if len(parts) > 2:
        text = parts[0] + "\n\n" + "\n".join(parts[1:])
    return text.replace("— без изменений", "— <b>без изменений</b>")


async def _send_result(bot, chat_id: int, result: dict, manual: bool) -> None:
    """Текст отчёта — отдельным сообщением, следом HTML-файл с полным текстом
    документов и подсветкой правок. Рабочее сообщение Shinoa не трогаем."""
    from aiogram.types import FSInputFile, InlineKeyboardMarkup, InlineKeyboardButton
    close = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="❌ Закрыть", callback_data="close_message")]])

    text = result.get("text") or "📜 <b>Скан документов</b>"
    if manual:
        text = text.replace("📜 <b>Скан документов</b>", "📜 <b>Скан документов</b> (вручную)", 1)
    text = _format_for_telegram(text)
    if result.get("error"):
        text = f"{text}\n\n‼️ {result['error']}"
    try:
        await bot.send_message(chat_id, text[:4096], parse_mode="HTML", reply_markup=close,
                               disable_web_page_preview=True)
        file = result.get("file")
        if file and Path(file).exists():
            await bot.send_document(chat_id, FSInputFile(file),
                                    caption="📄 Документы целиком, изменения подсвечены",
                                    reply_markup=close)
    except Exception as e:  # noqa: BLE001 — сообщение не должно ронять цикл
        logger.warning("Скан документов: не удалось отправить результат: %s", e)


async def run_and_report(bot, chat_id: int | None, manual: bool = False,
                         service_id: str = SERVICE_ID) -> dict:
    task = asyncio.create_task(run_once(service_id))
    await asyncio.sleep(0)   # run_once успел взять _lock — экран покажет «⏳ идёт скан»
    await _notify(bot)
    result = await task
    save_last(result, service_id)
    await _notify(bot)
    if chat_id:
        await _send_result(bot, chat_id, result, manual)
    return result


async def _loop(bot, service_id: str) -> None:
    while True:
        try:
            cfg = get_config(service_id)
            now = datetime.now(_tz())
            if is_due(cfg, now) and not _lock.locked():
                # дату пишем ДО скана: повис или Shinoa перезапустили — не крутим по кругу
                mgr.set_setting(service_id, "docs_scan_last_date", now.strftime("%Y-%m-%d"))
                await run_and_report(bot, cfg["chat_id"], manual=False, service_id=service_id)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.exception("Скан документов: ошибка цикла: %s", e)
        await asyncio.sleep(CHECK_EVERY_SECONDS)


def start_loop(bot, service_id: str = SERVICE_ID) -> asyncio.Task:
    """Вызывается один раз при старте бота (bot.py)."""
    global _loop_task
    if _loop_task is None or _loop_task.done():
        _loop_task = asyncio.create_task(_loop(bot, service_id))
    return _loop_task
