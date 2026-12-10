"""
Управление сервисами (Playerok-парсер и любые будущие: Avito, OSINT-тулы и
т.д.) прямо из Telegram. Каждый сервис умеет крутить НЕСКОЛЬКО параллельных
"потоков" одновременно — у каждого своя мини-карточка (ниша, дата запуска,
прогресс, пауза/удаление), открывается в том же сообщении.

Важный нюанс Telegram API: если в сообщение уже вложен документ (файл),
его нельзя превратить обратно в обычное текстовое через editMessageText —
можно редактировать только ПОДПИСЬ (editMessageCaption). Поэтому все
карточки умеют жить в двух режимах — как обычное текстовое сообщение (когда
открыты из меню) и как подпись к файлу (когда открыты из уведомления о
завершении сбора) — см. параметр as_caption, который тянется через всю
цепочку функций ниже.

Список самих сервисов и их запуск/пауза/остановка/статус — в services/,
этот файл не знает специфики ни одного конкретного сервиса.
"""

import asyncio
import logging
import html
import json
import os
import zipfile
import tempfile
import shutil
from pathlib import Path
from datetime import datetime, timezone, timedelta

from aiogram import Router, F
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.exceptions import TelegramBadRequest

from services.service_registry import get_service, list_services
from services import service_manager as mgr
from services import proxy_pairs
from services import service_updater
from services.proxy_tools import check_proxy
from services import auto_api_test
from services import docs_scan

logger = logging.getLogger(__name__)
router = Router()


class ServiceInput(StatesGroup):
    waiting_url = State()
    waiting_hours = State()
    waiting_start_time = State()  # только для отложенного старта, см. cb_svc_start_delayed


class ServiceSettingsInput(StatesGroup):
    waiting_value = State()


class AutoTestInput(StatesGroup):
    waiting_url = State()  # Настройки → ⏰ Автотест API → 🔗 Ниша


class PairInput(StatesGroup):
    waiting_proxy = State()
    waiting_cookies = State()


def _footer_description(cfg: dict) -> str:
    if cfg.get("settings") or cfg.get("use_proxy_pool"):
        settings_line = "⚙️ <b>Настройки</b> — Настройки для новых потоков."
    else:
        settings_line = "⚙️ <b>Настройки</b> — параметры этого сервиса (пока нет ни одной)"
    lines = ["🧪 <b>Тест</b> — Быстрый сбор за 2 минуты.", settings_line]
    if _has_docs_scan(cfg):
        lines.append("📜 <b>Скан документов</b> — что изменилось в правилах и соглашениях площадки.")
    return "\n".join(lines)


def _has_docs_scan(cfg: dict) -> bool:
    """Скан документов — только у Playerok Parser (команда docs-check есть только у него)."""
    own = get_service(docs_scan.SERVICE_ID)
    return bool(own) and cfg.get("title") == own.get("title")


# ──────────────────────────────────────────────────────────
# Трекер "куда сейчас смотрит пользователь" — какое (service_id, run_id)
# сейчас отрисовано в конкретном сообщении (chat_id, message_id).
#
# Зачем: у нас всего ОДНО живое сообщение, которое переиспользуется (редактируется
# in-place) для всех экранов бота. Автообновление прогресса потока (см. _launch/
# on_update) должно трогать это сообщение ТОЛЬКО пока пользователь реально смотрит
# на карточку именно этого потока — иначе два эффекта: (1) периодический апдейт
# перебивает совершенно другое меню, в которое пользователь тем временем перешёл;
# (2) при нескольких параллельных потоках они начинают затирать прогресс друг
# друга в одном и том же сообщении, потому что оба слепо редактируют один message_id.
# ──────────────────────────────────────────────────────────

_view_state: dict[tuple[int, int], tuple] = {}


def _set_view(chat_id: int, message_id: int, kind: str, service_id: str,
               run_id: int | None = None, as_caption: bool = False) -> None:
    _view_state[(chat_id, message_id)] = (kind, service_id, run_id, as_caption)


def _clear_view(chat_id: int, message_id: int) -> None:
    _view_state.pop((chat_id, message_id), None)


def _forget_docs_view(chat_id: int, message_id: int) -> None:
    """Снять пометку «тут открыт экран скана документов» (другие пометки не трогаем)."""
    if (_view_state.get((chat_id, message_id)) or ("",))[0] == "docs":
        _view_state.pop((chat_id, message_id), None)


def _forget_autotest_view(chat_id: int, message_id: int) -> None:
    """Снять пометку «тут открыт экран автотеста» (другие пометки не трогаем)."""
    if (_view_state.get((chat_id, message_id)) or ("",))[0] == "autotest":
        _view_state.pop((chat_id, message_id), None)


def _find_thread_viewer(service_id: str, run_id: int) -> tuple[int, int, bool] | None:
    """Есть ли сейчас сообщение, показывающее карточку именно этого потока —
    и если да, то какое (chat_id, message_id) и живёт ли оно как подпись к файлу.
    Не привязано к тому, кто и когда запустил поток: работает одинаково что для
    только что стартовавшего потока, что для восстановленного после перезапуска
    Shinoa (см. recover_services) — просто в последнем случае обычно вернёт None,
    пока пользователь сам не откроет карточку этого потока заново."""
    for (chat_id, message_id), (kind, sid, rid, as_caption) in _view_state.items():
        if kind == "thread" and sid == service_id and rid == run_id:
            return chat_id, message_id, as_caption
    return None


_background_tasks: set = set()
_hiding_runs: set = set()  # (service_id, run_id) — досрочно скрытые из списка на время остановки, см. _visible_runs

# ──────────────────────────────────────────────────────────
# Отложенный старт — "⏰ Отложенный старт" рядом с обычным запуском.
# В отличие от первой версии, механизм живёт НЕ в памяти Shinoa, а внутри
# самого запущенного процесса парсера (см. main.py, флаг --start-at): поток
# запускается по-настоящему СРАЗУ (реальный OS-процесс, сразу занимает слот
# в паре прокси — так же, как обычный поток, никакого отдельного лимита),
# просто сам СБОР откладывает до нужного момента. Упади Shinoa хоть на всё
# время ожидания — процессу всё равно, он ничего от неё не ждёт. Для Shinoa
# это самый обычный поток с самого начала — виден в списке, останавливается
# обычной кнопкой "Удалить поток", переживает recover() как любой другой.
# ──────────────────────────────────────────────────────────

_YEKAT_OFFSET = timedelta(hours=5)  # тот же дефолт часового пояса, что и везде в отчётах


def _parse_start_time_to_utc(raw: str) -> datetime | None:
    """'00:00' / '18:30' -> ближайший будущий момент в UTC (интерпретируя
    введённое время как Екатеринбург, UTC+5) — сегодня, если ещё не наступило,
    иначе завтра. None при некорректном формате."""
    parts = raw.split(":")
    if len(parts) != 2:
        return None
    try:
        hh, mm = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None

    now_utc = datetime.now(timezone.utc)
    now_local = now_utc + _YEKAT_OFFSET
    target_local = now_local.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if target_local <= now_local:
        target_local += timedelta(days=1)
    return target_local - _YEKAT_OFFSET  # обратно в UTC

def _fire_and_forget(coro) -> None:
    """
    Создаёт фоновую asyncio-задачу и, в отличие от голого asyncio.create_task(),
    держит на неё живую ссылку, пока она не завершится.

    Это не стилистика — без этого задачу может в любой момент подобрать
    сборщик мусора и молча уничтожить ПОСРЕДИ выполнения: у event loop'а
    ссылки на задачи только слабые (см. официальное предупреждение в доке
    asyncio.create_task). Ровно это и произошло с досрочной остановкой потока
    (см. cb_svc_delete_thread) — задача "остановить и прислать результат"
    создавалась без сохранённой ссылки, могла быть уничтожена на середине, и
    пользователь оставался без файла и без объяснения, что случилось.
    """
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


# ──────────────────────────────────────────────────────────
# Универсальное редактирование карточки: текст ИЛИ подпись к файлу
# ──────────────────────────────────────────────────────────

async def _edit_card(bot, chat_id: int, message_id: int, text: str,
                      reply_markup: InlineKeyboardMarkup, as_caption: bool):
    try:
        if as_caption:
            await bot.edit_message_caption(
                chat_id=chat_id, message_id=message_id,
                caption=text, parse_mode="HTML", reply_markup=reply_markup,
            )
        else:
            await bot.edit_message_text(
                text, chat_id=chat_id, message_id=message_id,
                parse_mode="HTML", reply_markup=reply_markup,
                disable_web_page_preview=True,  # ниша даётся ссылкой в <code> — превью сайта тут не нужно, это дублирует и раздувает карточку
            )
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e).lower():
            raise


def _has_real_progress(status: dict | None) -> bool:
    if not status:
        return False
    percent = status.get("progress_percent")
    ptext = status.get("progress_text")
    if ptext and ptext.startswith("ожидание старта"):
        # Отложенный старт ещё не наступил — это не прогресс, а его отсутствие,
        # несмотря на непустой progress_text (см. main.py, --start-at).
        return False
    return (percent not in (None, 0)) or bool(ptext)


def _status_dot(status: dict | None, paused: bool) -> str:
    """⏸ на паузе (вручную), 🔴 самопауза из-за обрыва сети (см. collector.py),
    🟡 пока нет ни одного реального замера, 🟢 как только пришли первые данные."""
    if paused:
        return "⏸"
    if (status or {}).get("status") == "network_paused":
        return "🔴"
    return "🟢" if _has_real_progress(status) else "🟡"


_NETWORK_STAGE_LABELS_SHORT = {
    "internet": "нет сети",
    "proxy": "не отвечает прокси",
    "playerok": "не отвечает Playerok",
}


def _progress_line(status: dict | None) -> str:
    dot = "🟡" if not status else ("🟢" if _has_real_progress(status) else "🟡")
    if not status:
        return "🟡 Запускается..."
    if status.get("status") == "network_paused":
        stage = status.get("network_issue_stage")
        label = _NETWORK_STAGE_LABELS_SHORT.get(stage, "проблема с соединением")
        return f"🔴 На паузе — {label} (продолжит сам, когда восстановится)"
    percent = status.get("progress_percent")
    ptext = status.get("progress_text")
    if ptext and ptext.startswith("ожидание старта"):
        # "ожидание старта в 13:00 04.09 (Екатеринбург)" -> вставляем ⏳ перед
        # скобкой с городом вместо пробела, дот жёлтый (это не прогресс).
        if " (" in ptext:
            before, paren = ptext.rsplit(" (", 1)
            formatted = f"{before}⏳({paren}"
        else:
            formatted = f"{ptext}⏳"
        return f"🟡 {html.escape(formatted)}"
    line = f"{dot} Собирается"
    if percent is not None:
        line += f": {percent}%"
    if ptext:
        line += f" ({html.escape(str(ptext))})"
    return line


def _fmt_duration(seconds) -> str | None:
    """Компактный формат длительности: '3ч20м', '3ч', '45м'. None, если данных нет.
    Намеренно без символа '<' — при parse_mode='HTML' Telegram пытается разобрать
    его как начало тега ('<1м' → незакрытый тег '1м') и роняет ЛЮБОЕ сообщение,
    где эта строка встретится, ошибкой 'Unsupported start tag'."""
    if seconds is None:
        return None
    try:
        seconds = max(0, int(seconds))
    except (TypeError, ValueError):
        return None
    hours, rem = divmod(seconds, 3600)
    minutes = rem // 60
    if hours >= 1:
        return f"{hours}ч{minutes:02d}м" if minutes else f"{hours}ч"
    return f"{minutes}м" if minutes else "≈0м"


def _fmt_start_at_short(start_at_iso: str) -> str:
    """'2026-09-04T04:00:00+00:00' -> 'ждёт 09:00' (Екатеринбург, компактно для списка/кнопки)."""
    try:
        target_utc = datetime.fromisoformat(start_at_iso)
    except ValueError:
        return "ждёт старта"
    local = target_utc + _YEKAT_OFFSET
    return f"ждёт {local.strftime('%H:%M')}"


def _thread_label(service_id: str, run_id: int) -> str:
    """
    Однострочная метка потока для кнопки в списке — вместо голого 'Поток N':
    'Roblox - Аккаунты 🟢 (3ч/12ч)' или 'Adobe - Подписки 🟡 (test)'.
    Название ниши берём из status.json (niche_title, резолвится парсером через
    GraphQL) — это реальное название игры/категории, а не то, что мы можем
    надёжно угадать по URL на стороне Shinoa. Пока парсер его ещё не прислал
    (самое начало сбора) — временно показываем саму ссылку.
    """
    params = mgr.get_params(service_id, run_id) or {}
    status = mgr.read_status(service_id, run_id)
    paused = mgr.is_paused(service_id, run_id)

    title = (status or {}).get("niche_title") or params.get("url") or f"поток {run_id}"
    dot = _status_dot(status, paused)

    if params.get("test"):
        suffix = "test 🔌" if params.get("api_test") else ("test 🔬" if params.get("diagnostic") else "test")
    elif params.get("start_at") and (status or {}).get("remaining_seconds") is None:
        suffix = _fmt_start_at_short(params["start_at"])
    else:
        remaining = _fmt_duration((status or {}).get("remaining_seconds"))
        total = _fmt_duration((status or {}).get("total_seconds"))
        suffix = f"{remaining}/{total}" if remaining and total else None

    # Кнопки в Telegram — plain text, HTML не парсится, поэтому без html.escape.
    label = f"{title} {dot}"
    return f"{label} ({suffix})" if suffix else label


_LEVEL_EMOJI = {"WARNING": "⚠️", "ERROR": "‼️", "CRITICAL": "🚫",
                # находки проверки API — только у тестового потока Playerok Parser:
                # 🟨 изменение, 🟥 поломка. ⚠️/‼️/🚫 остаются за самим сбором.
                "API_WARNING": "🟨", "API_ERROR": "🟥"}
_EVENTS_MAX_LINES = 30      # см. обсуждение: "последние 30, если влезут"
_EVENTS_CHAR_BUDGET = 3500  # с запасом от лимита Telegram в 4096 на всё сообщение
# Разделитель кусков лога (просьба 09.12.26): соседние куски ленты сливаются
# в сплошное полотно. Строка совпадает с LOG_CHUNK_DIVIDER в logging_setup.py
# парсера: свежий парсер (патч log_divider) сам дописывает её в конец message
# каждой записи events.jsonl. Здесь такой хвост срезается, а записи отбиваются
# разделителем при склейке (см. _events_text) — лента разделена и со старым
# парсером (без патча), и с новым (без задвоения разделителя).
_EVENTS_DIVIDER = "━━━━━━━━━━━━━━━━━━━"


def _events_path(service_id: str, run_id: int) -> Path | None:
    """
    events.jsonl лежит РЯДОМ со status.json, с тем же именем и суффиксом
    .events.jsonl вместо .json — см. logging_setup.events_path_for() на
    стороне парсера (тот же принцип воспроизведён здесь, без общего
    контракта/поля в status.json ради одного пути).
    """
    status_file = mgr.get_status_file(service_id, run_id)
    if not status_file:
        return None
    return status_file.with_suffix(".events.jsonl")


def _counts_from_status(status: dict | None) -> tuple[int, int, int]:
    """(warn, error, critical) — None из status.json (счётчики ещё не
    настроены, см. main.py) трактуется как 0, не как "неизвестно"."""
    status = status or {}
    return (
        status.get("warn_count") or 0,
        status.get("error_count") or 0,
        status.get("critical_count") or 0,
    )


def _api_counts_part(status: dict | None, show: bool) -> str:
    """ " · API 🟨:N 🟥:M" для тестового потока (show=True) или если находки API есть
    (старые парсеры этих полей не пишут — тогда пусто)."""
    status = status or {}
    aw, ae = status.get("api_warn_count"), status.get("api_error_count")
    if aw is None and ae is None:
        return ""
    aw, ae = aw or 0, ae or 0
    if not show and aw == 0 and ae == 0:
        return ""
    return f" · API {_LEVEL_EMOJI['API_WARNING']}:{aw} {_LEVEL_EMOJI['API_ERROR']}:{ae}"


def _counts_line(status: dict | None, force: bool = False, is_test: bool = False) -> str | None:
    """
    Строка вида "⚠️:5 ‼️:1 🚫:0" (у тестового потока ещё " · API 🟨:N 🟥:M" —
    находки проверки API, отдельно от сбора). По умолчанию (force=False) — None (строка
    не рисуется вообще), пока хотя бы один счётчик не станет положительным —
    именно это "по умолчанию скрыты" из обсуждения. force=True — для
    итогового уведомления по завершении потока, где строка нужна ВСЕГДА,
    даже по нулям (чтобы можно было безусловно ожидать её в тексте).
    """
    warn, err, crit = _counts_from_status(status)
    api_part = _api_counts_part(status, show=force and is_test)
    if not force and warn == 0 and err == 0 and crit == 0 and not api_part:
        return None
    return (f"{_LEVEL_EMOJI['WARNING']}:{warn} {_LEVEL_EMOJI['ERROR']}:{err} "
            f"{_LEVEL_EMOJI['CRITICAL']}:{crit}{api_part}")


def _read_last_events(events_path: Path) -> tuple[list[str], int]:
    """
    Читает events.jsonl и возвращает (строки_для_показа, всего_записей).
    Строки — уже отформатированный HTML-текст с эмодзи уровня и локальным
    временем (Екатеринбург, как и везде в Shinoa) жирным, а не моноширинным.
    Берёт последние _EVENTS_MAX_LINES, но дополнительно подрезает по
    _EVENTS_CHAR_BUDGET, если даже 30 коротких строк почему-то не влезли
    (длинные message).
    """
    try:
        raw_lines = events_path.read_text(encoding="utf-8").splitlines()
    except (FileNotFoundError, OSError):
        return [], 0

    total = len(raw_lines)
    selected = raw_lines[-_EVENTS_MAX_LINES:]

    formatted = []
    for line in selected:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        level = entry.get("level", "")
        emoji = _LEVEL_EMOJI.get(level, "•")
        ts_raw = entry.get("ts", "")
        try:
            ts_local = datetime.fromisoformat(ts_raw) + _YEKAT_OFFSET
            ts_str = ts_local.strftime("%H:%M:%S")
        except ValueError:
            ts_str = "??:??:??"
        message = html.escape(str(entry.get("message", "")))
        # Свежий парсер дописывает разделитель в конец message
        # (logging_setup.LOG_CHUNK_DIVIDER) — срезаем хвост: разделителем
        # между записями отбиваемся ровно один раз (см. _EVENTS_DIVIDER)
        if message.endswith(_EVENTS_DIVIDER):
            message = message[: -len(_EVENTS_DIVIDER)].rstrip("\n")
        # время жирным, а не моноширинным (просьба 09.12.26)
        formatted.append(f"{emoji} <b>{ts_str}</b> {message}")

    # Если даже после отбора по числу строк не влезаем в бюджет символов —
    # отрезаем с начала (самые старые из уже отобранных), самые свежие важнее.
    # В длине учитываем и разделители между записями (переводы строк вокруг них).
    def _total_len(lines: list[str]) -> int:
        return sum(len(x) for x in lines) + max(0, len(lines) - 1) * (len(_EVENTS_DIVIDER) + 2)

    while formatted and _total_len(formatted) > _EVENTS_CHAR_BUDGET:
        formatted.pop(0)

    return formatted, total


def _events_text(service_id: str, run_id: int, cfg: dict) -> str:
    status = mgr.read_status(service_id, run_id)
    title = _run_title(service_id, run_id, status or {}, cfg)
    events_path = _events_path(service_id, run_id)
    if not events_path:
        return f"<b>{html.escape(cfg['title'])} — {html.escape(str(title))}</b>\n\nЛоги недоступны (поток не найден)."

    lines, total = _read_last_events(events_path)
    warn, err, crit = _counts_from_status(status)
    header = (f"<b>{html.escape(cfg['title'])} — {html.escape(str(title))}</b>\n"
              f"Всего: {_LEVEL_EMOJI['WARNING']}:{warn} {_LEVEL_EMOJI['ERROR']}:{err} "
              f"{_LEVEL_EMOJI['CRITICAL']}:{crit}"
              f"{_api_counts_part(status, show=bool((mgr.get_params(service_id, run_id) or {}).get('test')))}")

    if not lines:
        return f"{header}\n\nПока нет ни одного warning/error/critical — всё чисто."

    shown = len(lines)
    note = f"\n\n<i>Показаны последние {shown} из {total}</i>" if shown < total else ""
    # Куски лога отбиваются разделителем: соседние записи не сливаются в полотно
    return f"{header}\n\n" + f"\n{_EVENTS_DIVIDER}\n".join(lines) + note


# ──────────────────────────────────────────────────────────
# Клавиатуры и тексты — главная карточка сервиса (список потоков)
# ──────────────────────────────────────────────────────────

def get_service_rows() -> list[list[InlineKeyboardButton]]:
    """Ряды кнопок сервисов из реестра — вставляются в клавиатуру 'Работа с данными'."""
    rows = []
    for service_id, cfg in list_services():
        rows.append([InlineKeyboardButton(text=cfg["title"], callback_data=f"svc_open:{service_id}")])
    return rows


def _visible_runs(service_id: str) -> list:
    """
    Как mgr.list_runs(), но без потоков, которые прямо сейчас останавливаются
    (см. cb_svc_delete_thread/_hiding_runs). Фактическая остановка (SIGTERM →
    дозачистка → отчёт) занимает до минуты, но с точки зрения списка поток
    должен пропасть из него сразу по нажатию "Удалить поток" — ждать нечего,
    результат придёт отдельным сообщением, когда реально будет готов.
    """
    return [rid for rid in mgr.list_runs(service_id) if (service_id, rid) not in _hiding_runs]


def _card_keyboard(service_id: str, minimal: bool = False) -> InlineKeyboardMarkup:
    """
    minimal=True — усечённый набор кнопок для карточки, живущей поверх файла
    в уведомлении (без Назад/На главную).
    """
    run_ids = _visible_runs(service_id)
    rows = []

    if run_ids:
        for rid in run_ids:
            rows.append([InlineKeyboardButton(text=_thread_label(service_id, rid), callback_data=f"svc_thread:{service_id}:{rid}")])
        rows.append([
            InlineKeyboardButton(text="➕ Добавить поток", callback_data=f"svc_start:{service_id}"),
            InlineKeyboardButton(text="⏰ Отложенный старт", callback_data=f"svc_start_delayed:{service_id}"),
        ])
    else:
        rows.append([
            InlineKeyboardButton(text="▶️ Запустить", callback_data=f"svc_start:{service_id}"),
            InlineKeyboardButton(text="⏰ Отложенный старт", callback_data=f"svc_start_delayed:{service_id}"),
        ])

    if _has_docs_scan(get_service(service_id) or {}):
        rows.append([
            InlineKeyboardButton(text="🧪 Тест", callback_data=f"svc_test:{service_id}"),
            InlineKeyboardButton(text="➖", callback_data="svc_noop"),
        ])
        rows.append([
            InlineKeyboardButton(text="📜 Скан документов", callback_data=f"svc_docs:{service_id}"),
            InlineKeyboardButton(text="⚙️ Настройки", callback_data=f"svc_settings:{service_id}"),
        ])
    else:
        rows.append([
            InlineKeyboardButton(text="🧪 Тест", callback_data=f"svc_test:{service_id}"),
            InlineKeyboardButton(text="⚙️ Настройки", callback_data=f"svc_settings:{service_id}"),
        ])

    if minimal:
        rows.append([InlineKeyboardButton(text="❌ Закрыть", callback_data="svc_close")])
    else:
        rows.append([
            InlineKeyboardButton(text="⬅️ Назад", callback_data="start_data"),
            InlineKeyboardButton(text="🏠 На главную", callback_data="start_main"),
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _run_settings_lines(service_id: str, run_id: int, cfg: dict) -> list:
    """
    Что реально применено К ЭТОМУ КОНКРЕТНОМУ потоку. Читаем не текущие
    настройки, а зафиксированные при старте (mgr.get_cmd/get_pair_id) —
    настройки могли поменять уже ПОСЛЕ старта, у разных потоков одного
    сервиса они вполне могут отличаться.
    """
    if cfg.get("use_proxy_pool"):
        pair_id = mgr.get_pair_id(service_id, run_id)
        if pair_id is None:
            return [
                "🌐 <b>Прокси</b>: по умолчанию (прямое соединение)",
                "🍪 <b>Куки</b>: по умолчанию",
            ]
        pair = proxy_pairs.get_pair(service_id, pair_id)
        if not pair:
            return [
                "🌐 <b>Прокси</b>: пара удалена из настроек",
                "🍪 <b>Куки</b>: пара удалена из настроек",
            ]
        geo_suffix = f" ({html.escape(pair['geo'])})" if pair.get("geo") else ""
        return [
            f"🌐 <b>Прокси</b>: {html.escape(pair['proxy'])}{geo_suffix}",
            f"🍪 <b>Куки</b>: пара #{pair_id}",
        ]

    fields = cfg.get("settings", [])
    if not fields:
        return []
    cmd = mgr.get_cmd(service_id, run_id) or []
    lines = []
    for field in fields:
        raw = None
        if field["cli_flag"] in cmd:
            idx = cmd.index(field["cli_flag"])
            if idx + 1 < len(cmd):
                raw = cmd[idx + 1]
        if raw is None:
            value_str = "по умолчанию"
        elif field.get("is_file_content"):
            value_str = f"свои ({html.escape(os.path.basename(raw))})"
        else:
            value_str = html.escape(raw)
        lines.append(f"<b>{field['label']}</b>: {value_str}")
    return lines


def _card_text(service_id: str, cfg: dict) -> str:
    run_ids = _visible_runs(service_id)
    if run_ids:
        blocks = []
        for i, rid in enumerate(run_ids, start=1):
            params = mgr.get_params(service_id, rid) or {}
            status = mgr.read_status(service_id, rid)
            paused = mgr.is_paused(service_id, rid)
            dot = _status_dot(status, paused)
            url = params.get("url", "—")
            title = (status or {}).get("niche_title") or url

            percent = (status or {}).get("progress_percent")
            percent_str = f"{percent}%" if percent is not None else "0%"

            elapsed = _fmt_duration((status or {}).get("elapsed_seconds"))
            remaining = _fmt_duration((status or {}).get("remaining_seconds"))
            if params.get("test"):
                time_str = ("тест API 🔌" if params.get("api_test")
                            else ("тест 🔬" if params.get("diagnostic") else "тест"))
            elif params.get("start_at") and (status or {}).get("remaining_seconds") is None:
                time_str = _fmt_start_at_short(params["start_at"])
            elif elapsed and remaining:
                time_str = f"{elapsed} прошло / {remaining} осталось"
            else:
                time_str = "старт"

            head = f"{dot} <b>{i}. {html.escape(str(title))}</b>. ({time_str}). {percent_str}"
            counts_line = _counts_line(status, is_test=bool(params.get("test")))
            block_lines = [head] + _run_settings_lines(service_id, rid, cfg)
            if counts_line:
                block_lines.append(counts_line)
            block_lines.append(f"<code>{html.escape(url)}</code>")
            blocks.append("\n".join(block_lines))
        # Разделитель между потоками — сейчас у каждого блока по 4 строки
        # (заголовок, прокси, куки, ссылка); без пустых строк вокруг черты,
        # только сама линия отделяет один блок от другого.
        divider = "─" * 20
        body = f"\n{divider}\n".join(blocks)
    else:
        body = "Сейчас не запущен."

    return f"<b>{html.escape(cfg['title'])}</b>\n\n{body}\n\n{_footer_description(cfg)}"


async def _show_card(message: Message, service_id: str, as_caption: bool = False, minimal: bool = False):
    cfg = get_service(service_id)
    if not cfg:
        await message.answer("❌ Сервис не найден в реестре.")
        return
    _set_view(message.chat.id, message.message_id, "card", service_id)
    await _edit_card(
        message.bot, message.chat.id, message.message_id,
        _card_text(service_id, cfg), _card_keyboard(service_id, minimal=minimal), as_caption,
    )


# ──────────────────────────────────────────────────────────
# Клавиатура и текст — карточка конкретного потока
# ──────────────────────────────────────────────────────────

def _thread_keyboard(service_id: str, run_id: int, minimal: bool = False) -> InlineKeyboardMarkup:
    paused = mgr.is_paused(service_id, run_id)
    pause_btn = (
        InlineKeyboardButton(text="▶️ Старт", callback_data=f"svc_resume:{service_id}:{run_id}")
        if paused else
        InlineKeyboardButton(text="⏸ Пауза", callback_data=f"svc_pause:{service_id}:{run_id}")
    )
    rows = [
        [pause_btn, InlineKeyboardButton(text="🗑 Удалить поток", callback_data=f"svc_delete_thread:{service_id}:{run_id}")],
        [InlineKeyboardButton(text="📋 Логи", callback_data=f"svc_logs:{service_id}:{run_id}")],
    ]
    if minimal:
        rows.append([InlineKeyboardButton(text="❌ Закрыть", callback_data="svc_close")])
    else:
        rows.append([
            InlineKeyboardButton(text="⬅️ Назад в категорию", callback_data=f"svc_open:{service_id}"),
            InlineKeyboardButton(text="🏠 В главное меню", callback_data="start_main"),
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _thread_text(service_id: str, cfg: dict, run_id: int) -> str:
    if not mgr.is_running(service_id, run_id):
        return f"{cfg['title']} — поток {run_id}\n\nЗавершён или не найден."

    params = mgr.get_params(service_id, run_id) or {}
    url = params.get("url", "—")
    started_at = (mgr.get_started_at(service_id, run_id) or "")[:16].replace("T", " ")
    status = mgr.read_status(service_id, run_id)
    paused_note = "\n⏸ <i>На паузе</i>" if mgr.is_paused(service_id, run_id) else ""

    title = (status or {}).get("niche_title") or url
    lines = [
        f"<b>{html.escape(cfg['title'])} — {html.escape(str(title))}</b>",
        "",
        f"<b>Ниша</b>: <code>{html.escape(url)}</code>",
        f"<b>Дата запуска</b>: {html.escape(started_at)} UTC",
        f"<b>Прогресс</b>: {_progress_line(status)}",
    ]
    if params.get("test"):
        # Длительность теста рандомная (0:40–2:59, см. main.py) — точный мм:сс
        # из status.json (пишется парсером ДО первого опроса), а не округлённый
        # _fmt_duration (он даёт только целые минуты — на диапазоне 40-179 сек
        # это всего 3 разных значения, теряя как раз ту точность, ради которой
        # длительность и рандомизировалась).
        # Тест API длительности не имеет — сбора нет, только проверки.
        total_seconds = (status or {}).get("total_seconds")
        if params.get("api_test"):
            lines.append("<b>Режим</b>: Тест API")
        else:
            kind = "Дополнительный тест" if params.get("diagnostic") else "Тест"
            if total_seconds is not None:
                mm, ss = divmod(round(total_seconds), 60)
                lines.append(f"<b>Режим</b>: {kind} (~{mm}:{ss:02d})")
            else:
                lines.append(f"<b>Режим</b>: {kind}")
    else:
        remaining = _fmt_duration((status or {}).get("remaining_seconds"))
        total = _fmt_duration((status or {}).get("total_seconds"))
        if remaining and total:
            lines.append(f"<b>Осталось</b>: {remaining} из {total}")

    settings_lines = _run_settings_lines(service_id, run_id, cfg)
    if settings_lines:
        lines.append("")
        lines.extend(settings_lines)

    counts_line = _counts_line(status, is_test=bool(params.get("test")))
    if counts_line:
        lines.append(counts_line)

    return "\n".join(lines) + paused_note


async def _show_thread(message: Message, service_id: str, run_id: int, as_caption: bool = False, minimal: bool = False):
    cfg = get_service(service_id)
    if not cfg:
        await message.answer("❌ Сервис не найден в реестре.")
        return
    _set_view(message.chat.id, message.message_id, "thread", service_id, run_id, as_caption)
    await _edit_card(
        message.bot, message.chat.id, message.message_id,
        _thread_text(service_id, cfg, run_id), _thread_keyboard(service_id, run_id, minimal=minimal), as_caption,
    )


def _notification_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Закрыть", callback_data="svc_close")],
    ])


def _cancel_keyboard(service_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отмена", callback_data=f"svc_cancel_input:{service_id}")],
    ])


# ──────────────────────────────────────────────────────────
# Открытие карточек / настройки (заглушка) / закрытие
# ──────────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("svc_open:"))
async def cb_svc_open(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await state.clear()
    service_id = call.data.split(":", 1)[1]
    await _show_card(call.message, service_id)


@router.callback_query(F.data.startswith("svc_thread:"))
async def cb_svc_thread(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await state.clear()
    _, service_id, run_id = call.data.split(":")
    await _show_thread(call.message, service_id, int(run_id), as_caption=bool(call.message.document))


@router.callback_query(F.data.startswith("svc_pause:"))
async def cb_svc_pause(call: CallbackQuery):
    _, service_id, run_id = call.data.split(":")
    ok = mgr.pause(service_id, int(run_id))
    await call.answer("На паузе" if ok else "Не удалось поставить на паузу")
    await _show_thread(call.message, service_id, int(run_id), as_caption=bool(call.message.document))


@router.callback_query(F.data.startswith("svc_resume:"))
async def cb_svc_resume(call: CallbackQuery):
    _, service_id, run_id = call.data.split(":")
    ok = mgr.resume(service_id, int(run_id))
    await call.answer("Продолжаю" if ok else "Не удалось возобновить")
    await _show_thread(call.message, service_id, int(run_id), as_caption=bool(call.message.document))


@router.callback_query(F.data.startswith("svc_delete_thread:"))
async def cb_svc_delete_thread(call: CallbackQuery):
    """
    Удаление потока — это не мгновенная операция (парсер ещё должен
    дозачистить данные и сформировать отчёт по уже собранному, до минуты),
    поэтому здесь два независимых сообщения, а не одно:

    1. Карточка, на которой нажали "Удалить поток" (call.message), СРАЗУ
       возвращается к списку потоков сервиса — минус этот поток. Она
       никогда не показывает "Останавливаю...": с точки зрения списка
       поток уже снят, ждать тут нечего.
    2. Отдельное НОВОЕ сообщение — "результат придёт сюда же" — и именно
       ОНО, то же самое сообщение, чуть позже редактируется в финальный
       результат (файл/сводка или ошибка), когда парсер реально закончит.
       Не блокируем этим обработчик нажатия — mgr.stop() может занять
       до ~минуты (см. её докстринг) — досчитываем в фоне.
    """
    _, service_id, run_id = call.data.split(":")
    run_id = int(run_id)
    cfg = get_service(service_id)
    as_caption = bool(call.message.document)
    await call.answer("Останавливаю поток…")

    # Прячем из списка СРАЗУ (см. _visible_runs) — фактическая остановка
    # (SIGTERM → дозачистка → отчёт) может занять до минуты, но ждать этого,
    # чтобы поток пропал из списка, не нужно — с точки зрения пользователя
    # он уже "удалён", результат придёт отдельным сообщением позже.
    _hiding_runs.add((service_id, run_id))

    # 1. Список потоков — сразу к обычному виду, без промежуточных состояний.
    await _show_card(call.message, service_id, as_caption=as_caption)

    # 2. Отдельный плейсхолдер, который позже сам превратится в результат.
    placeholder = await call.message.bot.send_message(
        call.message.chat.id,
        f"⏳ <b>{cfg['title'] if cfg else service_id}</b> — поток остановлен, "
        "парсер дозачищает данные и формирует отчёт по уже собранному — "
        "результат придёт сюда же, это может занять до минуты...",
        parse_mode="HTML",
    )

    async def _stop_and_deliver():
        try:
            final = await mgr.stop(service_id, run_id)
        finally:
            _hiding_runs.discard((service_id, run_id))
        if final is None:
            # Собственный watcher потока успел сам доставить результат
            # обычным путём (новым сообщением), пока мы ждали, — этот
            # плейсхолдер больше не нужен, не оставляем его висеть вечным "⏳".
            try:
                await placeholder.delete()
            except TelegramBadRequest:
                pass
            return
        if not cfg:
            return
        await _deliver_result_by_edit(call.message.bot, placeholder.chat.id, placeholder.message_id,
                                       service_id, run_id, cfg, final)

    _fire_and_forget(_stop_and_deliver())


@router.callback_query(F.data == "svc_close")
async def cb_svc_close(call: CallbackQuery):
    """Удаляет ТОЛЬКО сообщение в Telegram. Файл на диске сервера это никак не трогает —
    это два независимых места хранения, удаление сообщения никогда не трогает исходник."""
    await call.answer()
    _clear_view(call.message.chat.id, call.message.message_id)
    from handlers.common import delete_or_stub
    await delete_or_stub(call.message)


@router.callback_query(F.data.startswith("svc_logs:"))
async def cb_svc_logs(call: CallbackQuery):
    """
    Шлёт НОВЫМ сообщением последние warning/error/critical этого потока (см.
    _events_text) — не редактирует карточку потока, чтобы не терять её из
    виду и не тащить длинный список логов в основную навигацию. Кнопка
    "Закрыть" на этом сообщении переиспользует общий cb_svc_close выше —
    оно ничем не отличается от любого другого "одноразового" сообщения.
    """
    _, service_id, run_id = call.data.split(":")
    run_id = int(run_id)
    cfg = get_service(service_id)
    await call.answer()
    if not cfg:
        await call.message.answer("❌ Сервис не найден в реестре.")
        return
    text = _events_text(service_id, run_id, cfg)
    await call.message.bot.send_message(
        call.message.chat.id, text, parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Закрыть", callback_data="svc_close")],
        ]),
        disable_web_page_preview=True,
    )


def _settings_text(cfg: dict, service_id: str) -> str:
    settings = mgr.get_settings(service_id)
    lines = [PARAMS_HEADER, ""]
    for field in cfg.get("settings", []):
        value = settings.get(field["key"])
        state_str = "задано ✅" if value else "не задано"
        lines.append(f"{field['label']}: {state_str}")
    lines.append("")
    lines.append("Действуют на все НОВЫЕ потоки этого сервиса — уже запущенные не затрагивают.")
    return "\n".join(lines)


def _settings_keyboard(service_id: str, cfg: dict) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=field["label"], callback_data=f"svc_setting_field:{service_id}:{field['key']}")]
        for field in cfg.get("settings", [])
    ]
    rows.append([InlineKeyboardButton(text="⬅️ К настройкам", callback_data=f"svc_settings:{service_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("svc_settings:"))
async def cb_svc_settings(call: CallbackQuery):
    service_id = call.data.split(":", 1)[1]
    cfg = get_service(service_id)
    if not cfg or not (cfg.get("settings") or cfg.get("use_proxy_pool")):
        await call.answer("🚧 У этого сервиса пока нет настроек", show_alert=True)
        return
    await call.answer()
    as_caption = bool(call.message.document)
    # Не "thread" — просто чтобы автообновление прогресса какого-то потока
    # не перезатёрло этот экран, пока пользователь смотрит на настройки.
    _set_view(call.message.chat.id, call.message.message_id, "card", service_id)
    await _edit_card(call.message.bot, call.message.chat.id, call.message.message_id,
                      _settings_hub_text(cfg), _settings_hub_keyboard(service_id, cfg), as_caption)


# Заголовки экранов настроек — как в Fixer: эмодзи + название жирным.
SETTINGS_HEADER = "⚙️ <b>Настройки</b>"
POOL_HEADER = "🔗 <b>Прокси/Куки</b>"
TESTMODE_HEADER = "🧪 <b>Режим тестирования</b>"
UPDATE_HEADER = "🔄 <b>Обновить</b>"
PARAMS_HEADER = "🔧 <b>Параметры</b>"


def _has_auto_api_test(cfg: dict) -> bool:
    """Автотест API — пока только у Playerok Parser (у него есть режим «Тест API»)."""
    own = get_service(auto_api_test.SERVICE_ID)
    return bool(own) and cfg.get("title") == own.get("title")


def _settings_hub_text(cfg: dict) -> str:
    """Экран «Настройки»: что делает каждая кнопка (порядок — как на клавиатуре)."""
    lines = [SETTINGS_HEADER, ""]
    if cfg.get("use_proxy_pool"):
        lines.append("• 🔗 Прокси/Куки — пары «прокси + куки», через которые потоки ходят на сайт: "
                     "добавить, проверить, удалить")
    if cfg.get("settings"):
        lines.append("• 🔧 Параметры — настройки для новых потоков сервиса")
    lines += [
        "• 🧪 Режим тестирования — что запускает кнопка «Тест»: стандартный тест, "
        "дополнительный (с лабораторным кодом) или Тест API без сбора",
        "• 📤 Выгрузить репорты/логи — прислать отчёты и логи сервиса архивами",
        "• 🗑 Удалить репорты/логи — очистить отчёты и логи завершённых потоков "
        "(логи идущих потоков не трогаются)",
        "• 🔄 Обновить — скачать новую версию сервиса с GitHub, прогнать тесты и применить",
    ]
    if _has_auto_api_test(cfg):
        lines.append("• ⏰ Автотест API — каждый день проверять API и код сайта; "
                     "сообщение приходит, только если что-то изменилось")
    lines += [
        "• ⬅️ Назад — вернуться в меню сервиса",
        "• 🏠 В главное меню — главное меню бота",
    ]
    return "\n".join(lines)


def _settings_hub_keyboard(service_id: str, cfg: dict) -> InlineKeyboardMarkup:
    buttons = []
    if cfg.get("use_proxy_pool"):
        buttons.append(InlineKeyboardButton(text="🔗 Прокси/Куки", callback_data=f"svc_settings_pool:{service_id}"))
    if cfg.get("settings"):
        buttons.append(InlineKeyboardButton(text="🔧 Параметры", callback_data=f"svc_settings_generic:{service_id}"))
    buttons.append(InlineKeyboardButton(text="🧪 Режим тестирования", callback_data=f"svc_settings_testmode:{service_id}"))

    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    # Отдельная, явная строка — не через общий auto-chunking выше, чтобы
    # порядок "экспорт | удалить" не съехал, если у сервиса появится/пропадёт
    # кнопка "Параметры" и общее число кнопок в первом блоке станет нечётным.
    rows.append([
        InlineKeyboardButton(text="📤 Выгрузить репорты/логи", callback_data=f"svc_export_rl:{service_id}"),
        InlineKeyboardButton(text="🗑 Удалить репорты/логи", callback_data=f"svc_delete_rl_ask:{service_id}"),
    ])
    rows.append([
        InlineKeyboardButton(text="🔄 Обновить", callback_data=f"svc_update_check:{service_id}"),
        # Автотест API занял место заглушки «➖»; у сервисов без него заглушка остаётся.
        InlineKeyboardButton(text="⏰ Автотест API", callback_data=f"svc_autotest:{service_id}")
        if _has_auto_api_test(cfg) else InlineKeyboardButton(text="➖", callback_data="svc_noop"),
    ])
    rows.append([
        InlineKeyboardButton(text="⬅️ Назад", callback_data=f"svc_open:{service_id}"),
        InlineKeyboardButton(text="🏠 В главное меню", callback_data="start_main"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "svc_noop")
async def cb_svc_noop(call: CallbackQuery):
    await call.answer()  # просто гасим «часики» на кнопке, без всплывающего текста


def _active_threads(service_id: str) -> int:
    return sum(1 for rid in mgr.list_runs(service_id) if mgr.is_running(service_id, rid))


def _update_back_keyboard(service_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="⬅️ В настройки", callback_data=f"svc_settings:{service_id}"),
        InlineKeyboardButton(text="🏠 В главное меню", callback_data="start_main"),
    ]])


@router.callback_query(F.data.startswith("svc_update_check:"))
async def cb_svc_update_check(call: CallbackQuery):
    """Шаг 1: git fetch и показать, что придёт. Само обновление — только по второй кнопке."""
    service_id = call.data.split(":", 1)[1]
    cfg = get_service(service_id)
    if not cfg:
        await call.answer("Сервис не найден", show_alert=True)
        return
    await call.answer("Проверяю обновления…")
    as_caption = bool(call.message.document)
    _set_view(call.message.chat.id, call.message.message_id, "card", service_id)
    chk = await service_updater.check(cfg.get("cwd"))
    title = html.escape(cfg["title"])
    if not chk.ok:
        text = f"{UPDATE_HEADER}\n\n‼️ {html.escape(chk.error)}"
        await _edit_card(call.message.bot, call.message.chat.id, call.message.message_id,
                         text, _update_back_keyboard(service_id), as_caption)
        return

    lines = [f"{UPDATE_HEADER}", "",
             f"Сейчас: <code>{html.escape(chk.head)}</code> {html.escape(chk.head_subject or '')}",
             f"Источник: <code>{html.escape(chk.upstream)}</code>"]
    can_update = False
    if chk.dirty:
        lines += ["", "‼️ В папке сервиса есть несохранённые правки — обновление не запущу:",
                  *[f"• <code>{html.escape(f)}</code>" for f in chk.dirty[:10]]]
    elif chk.ahead:
        lines += ["", f"‼️ Локально {chk.ahead} коммит(ов), которых нет на сервере — сначала запушь их."]
    elif not chk.behind:
        lines += ["", "✅ Уже последняя версия."]
    else:
        can_update = True
        lines += ["", f"Доступно коммитов: {chk.behind}"]
        lines += [f"• <code>{html.escape(c[:7])}</code> {html.escape(c[8:][:90])}" for c in chk.incoming[:10]]
        if len(chk.incoming) > 10:
            lines.append(f"…и ещё {len(chk.incoming) - 10}")
        active = _active_threads(service_id)
        if active:
            lines += ["", f"ℹ️ Сейчас работает потоков: {active}. Они доработают на текущей версии, "
                          f"новая будет у потоков, запущенных после обновления."]
        lines += ["", "После обновления прогоню тесты; если упадут — сам откачу на текущую версию."]

    rows = []
    if can_update:
        rows.append([InlineKeyboardButton(text="✅ Обновить", callback_data=f"svc_update_apply:{service_id}"),
                     InlineKeyboardButton(text="Отмена", callback_data=f"svc_settings:{service_id}")])
    rows += _update_back_keyboard(service_id).inline_keyboard
    await _edit_card(call.message.bot, call.message.chat.id, call.message.message_id,
                     "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows), as_caption)


@router.callback_query(F.data.startswith("svc_update_apply:"))
async def cb_svc_update_apply(call: CallbackQuery):
    service_id = call.data.split(":", 1)[1]
    cfg = get_service(service_id)
    if not cfg:
        await call.answer("Сервис не найден", show_alert=True)
        return
    await call.answer("Обновляю…")
    as_caption = bool(call.message.document)
    title = html.escape(cfg["title"])
    await _edit_card(call.message.bot, call.message.chat.id, call.message.message_id,
                     f"{UPDATE_HEADER}\n\n⏳ Обновляю и прогоняю тесты…", None, as_caption)
    res = await service_updater.apply(cfg.get("cwd"), cfg.get("python"))
    if res.ok and res.old_head == res.new_head:
        text = f"{UPDATE_HEADER}\n\n✅ Уже последняя версия (<code>{html.escape(res.new_head or '?')}</code>)."
    elif res.ok:
        lines = [f"{UPDATE_HEADER}", "",
                 f"✅ Обновлено: <code>{html.escape(res.old_head)}</code> → <code>{html.escape(res.new_head)}</code>"]
        lines += [f"• {html.escape(c[8:][:90])}" for c in res.commits[:10]]
        if res.pip_ran:
            lines.append("📦 Зависимости обновлены (requirements.txt)")
        if res.tests:
            lines.append(f"🧪 Тесты: {html.escape(res.tests)}")
        text = "\n".join(lines)
    else:
        head = "↩️ Откатил на прежнюю версию" if res.rolled_back else "‼️ Не обновлено"
        text = f"{UPDATE_HEADER}\n\n{head}\n{html.escape(res.error or '')}"
    logger.info(f"[update] {service_id}: ok={res.ok} {res.old_head}->{res.new_head} "
                f"rolled_back={res.rolled_back} tests={res.tests} err={res.error}")
    await _edit_card(call.message.bot, call.message.chat.id, call.message.message_id,
                     text, _update_back_keyboard(service_id), as_caption)


REPORTS_DIR = Path.home() / "Desktop" / "reports"  # то же самое, что вычисляет
# сам парсер в report_html.py — Shinoa и парсер работают под одним и тем же
# пользователем на одной машине, поэтому Path.home() совпадает.


def _service_logs_dir(cfg: dict) -> Path | None:
    """logs/ конкретного сервиса — путь строится из его же cwd (.env), а не
    хардкодится, по тому же принципу, что и во всём остальном service_registry."""
    cwd = cfg.get("cwd")
    return Path(cwd) / "logs" if cwd else None


def _active_log_paths(service_id: str) -> set[str]:
    """Абсолютные пути к logs/*.log, которые прямо сейчас принадлежат
    активным (running ИЛИ network_paused ИЛИ поставленным на паузу
    пользователем — всё это по факту 'ещё не завершившиеся') потокам этого
    сервиса. Источник истины — поле status.json 'log_file' (см.
    logging_setup.py/main.py на стороне парсера), а не сопоставление по
    имени/времени файла — оно было бы ненадёжным при совпадении ниш."""
    paths = set()
    for run_id in mgr.list_runs(service_id):
        status = mgr.read_status(service_id, run_id)
        log_file = (status or {}).get("log_file")
        if log_file:
            try:
                paths.add(str(Path(log_file).resolve()))
            except OSError:
                paths.add(log_file)
    return paths


@router.callback_query(F.data.startswith("svc_export_rl:"))
async def cb_svc_export_rl(call: CallbackQuery):
    service_id = call.data.split(":", 1)[1]
    cfg = get_service(service_id)
    if not cfg:
        await call.answer("Сервис не найден", show_alert=True)
        return
    await call.answer("Собираю архивы…")

    logs_dir = _service_logs_dir(cfg)
    active_paths = _active_log_paths(service_id)
    from aiogram.types import FSInputFile

    tmp_dir = Path(tempfile.mkdtemp(prefix="shinoa_export_"))
    try:
        report_files = [f for f in REPORTS_DIR.iterdir() if f.is_file()] if REPORTS_DIR.exists() else []
        if report_files:
            reports_zip = tmp_dir / f"{service_id}_reports.zip"
            with zipfile.ZipFile(reports_zip, "w", zipfile.ZIP_DEFLATED) as zf:
                for f in report_files:
                    zf.write(f, arcname=f.name)
            await call.message.answer_document(
                FSInputFile(reports_zip), caption=f"📊 Отчёты — {cfg['title']} ({len(report_files)} шт.)",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="❌ Закрыть", callback_data="close_message")
                ]]))
        else:
            await call.message.answer("📊 Папка с отчётами пуста — выгружать нечего.")

        log_files_all = [f for f in logs_dir.iterdir() if f.is_file()] if logs_dir and logs_dir.exists() else []
        log_files = [f for f in log_files_all if str(f.resolve()) not in active_paths]
        skipped_active = len(log_files_all) - len(log_files)
        if log_files:
            logs_zip = tmp_dir / f"{service_id}_logs.zip"
            with zipfile.ZipFile(logs_zip, "w", zipfile.ZIP_DEFLATED) as zf:
                for f in log_files:
                    zf.write(f, arcname=f.name)
            caption = f"📄 Логи завершённых потоков — {cfg['title']} ({len(log_files)} шт.)"
            if skipped_active:
                caption += f"\nПропущено активных/на паузе — {skipped_active} (их логи ещё пишутся, не трогаю)"
            await call.message.answer_document(
                FSInputFile(logs_zip), caption=caption,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="❌ Закрыть", callback_data="close_message")
                ]]))
        elif skipped_active:
            await call.message.answer(
                f"📄 Все {skipped_active} лог(ов) сейчас принадлежат активным/приостановленным "
                f"потокам — выгружать пока нечего, завершённых потоков нет.")
        else:
            await call.message.answer("📄 Папка с логами пуста — выгружать нечего.")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@router.callback_query(F.data.startswith("svc_delete_rl_ask:"))
async def cb_svc_delete_rl_ask(call: CallbackQuery):
    service_id = call.data.split(":", 1)[1]
    cfg = get_service(service_id)
    if not cfg:
        await call.answer("Сервис не найден", show_alert=True)
        return
    active_paths = _active_log_paths(service_id)
    note = (
        f"\n\nЛоги {len(active_paths)} активных/приостановленных потоков не тронутся — "
        f"удалятся только логи уже завершённых потоков."
        if active_paths else ""
    )
    await call.answer()
    as_caption = bool(call.message.document)
    await _edit_card(
        call.message.bot, call.message.chat.id, call.message.message_id,
        f"Удалить отчёты и логи завершённых потоков сервиса «{cfg['title']}»? "
        f"Это необратимо.{note}",
        InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🗑 Да, удалить всё", callback_data=f"svc_delete_rl_confirm:{service_id}"),
            InlineKeyboardButton(text="Отмена", callback_data=f"svc_settings:{service_id}"),
        ]]),
        as_caption,
    )


@router.callback_query(F.data.startswith("svc_delete_rl_confirm:"))
async def cb_svc_delete_rl_confirm(call: CallbackQuery):
    service_id = call.data.split(":", 1)[1]
    cfg = get_service(service_id)
    if not cfg:
        await call.answer("Сервис не найден", show_alert=True)
        return
    await call.answer("Удаляю…")

    logs_dir = _service_logs_dir(cfg)
    active_paths = _active_log_paths(service_id)
    reports_deleted = 0
    logs_deleted = 0
    logs_skipped = 0
    if REPORTS_DIR.exists():
        for f in REPORTS_DIR.iterdir():
            if f.is_file():
                try:
                    f.unlink()
                    reports_deleted += 1
                except OSError:
                    pass
    if logs_dir and logs_dir.exists():
        for f in logs_dir.iterdir():
            if not f.is_file():
                continue
            if str(f.resolve()) in active_paths:
                logs_skipped += 1
                continue
            try:
                f.unlink()
                logs_deleted += 1
            except OSError:
                pass

    result_text = f"🗑 Готово — удалено отчётов: {reports_deleted}, файлов логов: {logs_deleted}."
    if logs_skipped:
        result_text += f"\nПропущено (активные/на паузе, не тронуты): {logs_skipped}."
    as_caption = bool(call.message.document)
    await _edit_card(
        call.message.bot, call.message.chat.id, call.message.message_id,
        result_text,
        InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="⬅️ К настройкам", callback_data=f"svc_settings:{service_id}"),
        ]]),
        as_caption,
    )


@router.callback_query(F.data.startswith("svc_settings_generic:"))
async def cb_svc_settings_generic(call: CallbackQuery):
    service_id = call.data.split(":", 1)[1]
    cfg = get_service(service_id)
    if not cfg:
        await call.answer("Сервис не найден", show_alert=True)
        return
    await call.answer()
    as_caption = bool(call.message.document)
    _set_view(call.message.chat.id, call.message.message_id, "card", service_id)
    await _edit_card(call.message.bot, call.message.chat.id, call.message.message_id,
                      _settings_text(cfg, service_id), _settings_keyboard(service_id, cfg), as_caption)


@router.callback_query(F.data.startswith("svc_settings_pool:"))
async def cb_svc_settings_pool(call: CallbackQuery):
    service_id = call.data.split(":", 1)[1]
    cfg = get_service(service_id)
    if not cfg:
        await call.answer("Сервис не найден", show_alert=True)
        return
    await call.answer()
    as_caption = bool(call.message.document)
    _set_view(call.message.chat.id, call.message.message_id, "card", service_id)
    await _edit_card(call.message.bot, call.message.chat.id, call.message.message_id,
                      _pool_text(service_id, cfg), _pool_keyboard(service_id, cfg), as_caption)


# ──────────────────────────────────────────────────────────
# Режим тестирования (Настройки → Режим тестирования) — переключатель
# "Стандартный" (обычный 2-минутный --test, как было всегда) / "Дополнительный"
# (та же длительность + флаг --diagnostic, включающий в парсере изолированный
# "лабораторный" код под текущую гипотезу — см. collector._run_diagnostics).
# Смысл сделать так: проверять гипотезы о работе сайта/ниши/парсинга через
# уже существующую кнопку "Тест", не трогая основной сбор и не заводя для
# каждой новой идеи отдельный UI — просто переписываем _run_diagnostics.
# Третий режим — "Тест API" (флаг --api-test): без сбора, проверка запросов
# парсера и кода сайта с рабочей сессией потока, отчёт отдельным сообщением.
# ──────────────────────────────────────────────────────────

TEST_MODES = {
    "standard": "Стандартный",
    "additional": "Дополнительный",
    "api": "Тест API",
}


def _test_mode_text(service_id: str, cfg: dict) -> str:
    mode = mgr.get_test_mode(service_id)
    mode_label = TEST_MODES.get(mode, TEST_MODES["standard"])
    return (
        f"{TESTMODE_HEADER}\n\n"
        f"Сейчас выбран: <b>{mode_label}</b>\n\n"
        "🧪 <b>Стандартный</b> — обычный тестовый сбор (от 40 сек до 3 мин) с проверкой API в начале.\n\n"
        "🔬 <b>Дополнительный</b> — та же длительность, но дополнительно запускает "
        "изолированный «лабораторный» код под текущую проверяемую гипотезу — "
        "ошибка в нём не может сорвать ни этот тест, ни тем более настоящий сбор.\n\n"
        "🔌 <b>Тест API</b> — без сбора: проверяет запросы парсера и код сайта "
        "(запросы GraphQL и пути REST в JS) с куками/прокси потока и присылает "
        "подробный отчёт отдельным сообщением. Занимает до минуты."
    )


def _test_mode_keyboard(service_id: str, cfg: dict) -> InlineKeyboardMarkup:
    mode = mgr.get_test_mode(service_id)
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=("✅ " if mode == "standard" else "⚪ ") + "Стандартный",
            callback_data=f"svc_set_testmode:{service_id}:standard",
        )],
        [InlineKeyboardButton(
            text=("✅ " if mode == "additional" else "⚪ ") + "Дополнительный",
            callback_data=f"svc_set_testmode:{service_id}:additional",
        )],
        [InlineKeyboardButton(
            text=("✅ " if mode == "api" else "⚪ ") + "Тест API",
            callback_data=f"svc_set_testmode:{service_id}:api",
        )],
        [
            InlineKeyboardButton(text="⬅️ В настройки", callback_data=f"svc_settings:{service_id}"),
            InlineKeyboardButton(text="🏠 В главное меню", callback_data="start_main"),
        ],
    ])


@router.callback_query(F.data.startswith("svc_settings_testmode:"))
async def cb_svc_settings_testmode(call: CallbackQuery):
    service_id = call.data.split(":", 1)[1]
    cfg = get_service(service_id)
    if not cfg:
        await call.answer("Сервис не найден", show_alert=True)
        return
    await call.answer()
    as_caption = bool(call.message.document)
    _set_view(call.message.chat.id, call.message.message_id, "card", service_id)
    await _edit_card(call.message.bot, call.message.chat.id, call.message.message_id,
                      _test_mode_text(service_id, cfg), _test_mode_keyboard(service_id, cfg), as_caption)


@router.callback_query(F.data.startswith("svc_set_testmode:"))
async def cb_svc_set_testmode(call: CallbackQuery):
    _, service_id, mode = call.data.split(":", 2)
    cfg = get_service(service_id)
    if not cfg or mode not in TEST_MODES:
        await call.answer("Некорректный режим", show_alert=True)
        return
    mgr.set_test_mode(service_id, mode)
    await call.answer(f"Режим: {TEST_MODES[mode]}")
    as_caption = bool(call.message.document)
    await _edit_card(call.message.bot, call.message.chat.id, call.message.message_id,
                      _test_mode_text(service_id, cfg), _test_mode_keyboard(service_id, cfg), as_caption)


# ──────────────────────────────────────────────────────────
# Автотест API (Настройки → ⏰ Автотест API) — тот же «Тест API», что в
# режиме тестирования, но раз в день по расписанию (services/auto_api_test.py).
# Ручной «Тест API» через режим тестирования остаётся как был.
# ──────────────────────────────────────────────────────────

AUTOTEST_HEADER = "⏰ <b>Автотест API</b>"


def _autotest_text(service_id: str, note: str = None) -> str:
    c = auto_api_test.get_config(service_id)
    pair = auto_api_test._pick_pair(service_id)
    lines = [
        AUTOTEST_HEADER, "",
        f"<b>Состояние:</b> {'✅ включён' if c['enabled'] else '⚪ выключен'}",
        f"<b>Время:</b> {c['time']} (Екатеринбург)",
        f"<b>Ниша:</b> {html.escape(c['url'])}",
        f"<b>Прокси/куки:</b> {('пара #' + str(pair['id'])) if pair else 'без прокси (пар нет)'}",
        f"<b>Последняя проверка:</b> "
        f"{'⏳ идёт сейчас' if auto_api_test.is_running() else html.escape(auto_api_test.verdict(c['last']))}",
        "",
        "Раз в день запускает тот же «Тест API», что и режим тестирования: запросы парсера и код "
        "сайта. Всё чисто — сообщения нет; есть 🟨/🟥 или тест не прошёл — придёт сообщение с "
        "файлом отчёта. Если Shinoa в это время не работала, проверка пройдёт сразу после запуска.",
    ]
    if note:
        lines += ["", note]
    return "\n".join(lines)


def _autotest_keyboard(service_id: str) -> InlineKeyboardMarkup:
    c = auto_api_test.get_config(service_id)
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Включён" if c["enabled"] else "⚪ Выключен",
                                 callback_data=f"svc_autotest_toggle:{service_id}"),
            InlineKeyboardButton(text="🕐 Время", callback_data=f"svc_autotest_time:{service_id}"),
        ],
        [
            InlineKeyboardButton(text="🔗 Ниша", callback_data=f"svc_autotest_url:{service_id}"),
            InlineKeyboardButton(text="▶️ Проверить сейчас", callback_data=f"svc_autotest_run:{service_id}"),
        ],
        [
            InlineKeyboardButton(text="⬅️ К настройкам", callback_data=f"svc_settings:{service_id}"),
            InlineKeyboardButton(text="🏠 В главное меню", callback_data="start_main"),
        ],
    ])


def _autotest_time_keyboard(service_id: str) -> InlineKeyboardMarkup:
    current = auto_api_test.get_config(service_id)["time"]
    # в callback_data время без «:» — двоеточие там разделитель полей
    buttons = [InlineKeyboardButton(text=("✅ " if t == current else "") + t,
                                    callback_data=f"svc_autotest_settime:{service_id}:{t.replace(':', '')}")
               for t in auto_api_test.TIME_CHOICES]
    rows = [buttons[i:i + 4] for i in range(0, len(buttons), 4)]
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"svc_autotest:{service_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _show_autotest(call: CallbackQuery, service_id: str, note: str = None):
    as_caption = bool(call.message.document)
    # свой вид "autotest": по нему _refresh_autotest_views находит сообщения, где экран
    # автотеста открыт прямо сейчас, и не трогает те, где пользователь уже в другом меню
    _set_view(call.message.chat.id, call.message.message_id, "autotest", service_id, as_caption=as_caption)
    await _edit_card(call.message.bot, call.message.chat.id, call.message.message_id,
                     _autotest_text(service_id, note), _autotest_keyboard(service_id), as_caption)


async def _refresh_autotest_views(bot) -> None:
    """Начало/конец прогона автотеста (по кнопке или по расписанию): перерисовать
    экран автотеста там, где он сейчас открыт. Ушёл в другое меню — сообщение не трогаем."""
    for (chat_id, message_id), (kind, sid, _rid, as_caption) in list(_view_state.items()):
        if kind != "autotest":
            continue
        try:
            await _edit_card(bot, chat_id, message_id, _autotest_text(sid), _autotest_keyboard(sid), as_caption)
        except TelegramBadRequest:
            pass  # «message is not modified» и т.п.


auto_api_test.add_listener(_refresh_autotest_views)


@router.callback_query(F.data.startswith("svc_autotest:"))
async def cb_svc_autotest(call: CallbackQuery, state: FSMContext):
    await state.clear()
    service_id = call.data.split(":", 1)[1]
    await call.answer()
    await _show_autotest(call, service_id)


@router.callback_query(F.data.startswith("svc_autotest_toggle:"))
async def cb_svc_autotest_toggle(call: CallbackQuery):
    service_id = call.data.split(":", 1)[1]
    enabled = not auto_api_test.get_config(service_id)["enabled"]
    auto_api_test.set_enabled(enabled, call.message.chat.id, service_id)
    await call.answer("Автотест включён" if enabled else "Автотест выключен")
    await _show_autotest(call, service_id)


@router.callback_query(F.data.startswith("svc_autotest_time:"))
async def cb_svc_autotest_time(call: CallbackQuery):
    service_id = call.data.split(":", 1)[1]
    await call.answer()
    as_caption = bool(call.message.document)
    await _edit_card(call.message.bot, call.message.chat.id, call.message.message_id,
                     f"{AUTOTEST_HEADER}\n\nВо сколько проверять (время Екатеринбурга)?",
                     _autotest_time_keyboard(service_id), as_caption)


@router.callback_query(F.data.startswith("svc_autotest_settime:"))
async def cb_svc_autotest_settime(call: CallbackQuery):
    _, service_id, hhmm = call.data.split(":", 2)
    t = f"{hhmm[:2]}:{hhmm[2:]}"
    if t not in auto_api_test.TIME_CHOICES:
        await call.answer("Неизвестное время", show_alert=True)
        return
    auto_api_test.set_time(t, service_id)
    await call.answer(f"Время: {t}")
    await _show_autotest(call, service_id)


@router.callback_query(F.data.startswith("svc_autotest_url:"))
async def cb_svc_autotest_url(call: CallbackQuery, state: FSMContext):
    service_id = call.data.split(":", 1)[1]
    cfg = get_service(service_id)
    await call.answer()
    as_caption = bool(call.message.document)
    await state.set_state(AutoTestInput.waiting_url)
    await state.update_data(service_id=service_id, as_caption=as_caption,
                            card_chat_id=call.message.chat.id, card_msg_id=call.message.message_id)
    _set_view(call.message.chat.id, call.message.message_id, "input", service_id)
    await _edit_card(call.message.bot, call.message.chat.id, call.message.message_id,
                     f"{AUTOTEST_HEADER}\n\n{cfg['input_prompts']['url']}",
                     InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                         text="❌ Отмена", callback_data=f"svc_autotest:{service_id}")]]),
                     as_caption)


@router.message(AutoTestInput.waiting_url, lambda m: not _is_command(m))
async def step_autotest_url(message: Message, state: FSMContext):
    url = (message.text or "").strip()
    data = await state.get_data()
    service_id = data["service_id"]
    cfg = get_service(service_id)
    try:
        await message.delete()
    except TelegramBadRequest:
        pass
    back = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="❌ Отмена", callback_data=f"svc_autotest:{service_id}")]])
    if not url.startswith("http"):
        await _edit_card(message.bot, data["card_chat_id"], data["card_msg_id"],
                         f"{AUTOTEST_HEADER}\n\n{_invalid_input_text(cfg['input_prompts']['url'])}",
                         back, data.get("as_caption", False))
        return
    await state.clear()
    auto_api_test.set_url(url, service_id)
    _set_view(data["card_chat_id"], data["card_msg_id"], "autotest", service_id,
              as_caption=data.get("as_caption", False))
    await _edit_card(message.bot, data["card_chat_id"], data["card_msg_id"],
                     _autotest_text(service_id, "✅ Ниша сохранена."), _autotest_keyboard(service_id),
                     data.get("as_caption", False))


@router.callback_query(F.data.startswith("svc_autotest_run:"))
async def cb_svc_autotest_run(call: CallbackQuery):
    service_id = call.data.split(":", 1)[1]
    if auto_api_test.is_running():
        await call.answer("Проверка уже идёт", show_alert=True)
        return
    await call.answer("Запускаю Тест API — результат придёт отдельным сообщением")
    # Экран обновят колбэки автотеста (_refresh_autotest_views) — в начале «⏳ идёт сейчас»,
    # в конце новая «Последняя проверка», и только если экран автотеста ещё открыт.
    task = asyncio.create_task(auto_api_test.run_and_report(
        call.message.bot, call.message.chat.id, manual=True, service_id=service_id))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


# ──────────────────────────────────────────────────────────
# Скан документов (главное меню парсера → 📜 Скан документов): раз в день
# парсер сравнивает правовые документы площадки с прошлым сканом
# (services/docs_scan.py, в парсере — main.py docs-check).
# ──────────────────────────────────────────────────────────

DOCS_HEADER = "📜 <b>Скан документов</b>"


def _docs_text(service_id: str, note: str = None) -> str:
    c = docs_scan.get_config(service_id)
    pair = auto_api_test._pick_pair(service_id)
    lines = [
        DOCS_HEADER, "",
        f"<b>Состояние:</b> {'✅ включён' if c['enabled'] else '⚪ выключен'}",
        f"<b>Время:</b> {c['time']} (Екатеринбург)",
        f"<b>Прокси/куки:</b> {('пара #' + str(pair['id'])) if pair else 'без прокси (пар нет)'}",
        f"<b>Последний скан:</b> "
        f"{'⏳ идёт сейчас' if docs_scan.is_running() else html.escape(docs_scan.verdict(c['last']))}",
        "",
        "Раз в день скачивает правовые документы площадки и сравнивает с прошлым сканом построчно: "
        "Условия продажи (тарифы премиума, платежи 10/20%, способы передачи, запрещённые товары), "
        "Договор об использовании сервисов, Пользовательское соглашение с приложением о мерах за "
        "нарушения, Политику конфиденциальности.",
        "",
        "Результат приходит всегда: текст «где — было → стало» и файл с документами целиком, "
        "правки подсвечены. ✅ без изменений · ✏️ изменения · 📌 первый скан · 🟥 текст документа "
        "не найден (сайт переделан) · ‼️ не скачался (сеть).",
    ]
    if note:
        lines += ["", note]
    return "\n".join(lines)


def _docs_keyboard(service_id: str) -> InlineKeyboardMarkup:
    c = docs_scan.get_config(service_id)
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Включён" if c["enabled"] else "⚪ Выключен",
                                 callback_data=f"svc_docs_toggle:{service_id}"),
            InlineKeyboardButton(text="🕐 Время", callback_data=f"svc_docs_time:{service_id}"),
        ],
        [InlineKeyboardButton(text="▶️ Сканировать сейчас", callback_data=f"svc_docs_run:{service_id}")],
        [
            InlineKeyboardButton(text="⬅️ Назад", callback_data=f"svc_open:{service_id}"),
            InlineKeyboardButton(text="🏠 В главное меню", callback_data="start_main"),
        ],
    ])


def _docs_time_keyboard(service_id: str) -> InlineKeyboardMarkup:
    current = docs_scan.get_config(service_id)["time"]
    buttons = [InlineKeyboardButton(text=("✅ " if t == current else "") + t,
                                    callback_data=f"svc_docs_settime:{service_id}:{t.replace(':', '')}")
               for t in docs_scan.TIME_CHOICES]
    rows = [buttons[i:i + 4] for i in range(0, len(buttons), 4)]
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"svc_docs:{service_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _show_docs(call: CallbackQuery, service_id: str, note: str = None):
    as_caption = bool(call.message.document)
    _set_view(call.message.chat.id, call.message.message_id, "docs", service_id, as_caption=as_caption)
    await _edit_card(call.message.bot, call.message.chat.id, call.message.message_id,
                     _docs_text(service_id, note), _docs_keyboard(service_id), as_caption)


async def _refresh_docs_views(bot) -> None:
    """Начало/конец скана: перерисовать экран скана там, где он сейчас открыт."""
    for (chat_id, message_id), (kind, sid, _rid, as_caption) in list(_view_state.items()):
        if kind != "docs":
            continue
        try:
            await _edit_card(bot, chat_id, message_id, _docs_text(sid), _docs_keyboard(sid), as_caption)
        except TelegramBadRequest:
            pass


docs_scan.add_listener(_refresh_docs_views)


@router.callback_query(F.data.startswith("svc_docs:"))
async def cb_svc_docs(call: CallbackQuery, state: FSMContext):
    await state.clear()
    service_id = call.data.split(":", 1)[1]
    await call.answer()
    await _show_docs(call, service_id)


@router.callback_query(F.data.startswith("svc_docs_toggle:"))
async def cb_svc_docs_toggle(call: CallbackQuery):
    service_id = call.data.split(":", 1)[1]
    enabled = not docs_scan.get_config(service_id)["enabled"]
    docs_scan.set_enabled(enabled, call.message.chat.id, service_id)
    await call.answer("Скан включён" if enabled else "Скан выключен")
    await _show_docs(call, service_id)


@router.callback_query(F.data.startswith("svc_docs_time:"))
async def cb_svc_docs_time(call: CallbackQuery):
    service_id = call.data.split(":", 1)[1]
    await call.answer()
    as_caption = bool(call.message.document)
    await _edit_card(call.message.bot, call.message.chat.id, call.message.message_id,
                     f"{DOCS_HEADER}\n\nВо сколько сканировать (время Екатеринбурга)?",
                     _docs_time_keyboard(service_id), as_caption)


@router.callback_query(F.data.startswith("svc_docs_settime:"))
async def cb_svc_docs_settime(call: CallbackQuery):
    _, service_id, hhmm = call.data.split(":", 2)
    t = f"{hhmm[:2]}:{hhmm[2:]}"
    if t not in docs_scan.TIME_CHOICES:
        await call.answer("Неизвестное время", show_alert=True)
        return
    docs_scan.set_time(t, service_id)
    await call.answer(f"Время: {t}")
    await _show_docs(call, service_id)


@router.callback_query(F.data.startswith("svc_docs_run:"))
async def cb_svc_docs_run(call: CallbackQuery):
    service_id = call.data.split(":", 1)[1]
    if docs_scan.is_running():
        await call.answer("Скан уже идёт", show_alert=True)
        return
    await call.answer("Сканирую — результат придёт отдельным сообщением")
    task = asyncio.create_task(docs_scan.run_and_report(
        call.message.bot, call.message.chat.id, manual=True, service_id=service_id))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


@router.callback_query(F.data.startswith("svc_setting_field:"))
async def cb_svc_setting_field(call: CallbackQuery, state: FSMContext):
    _, service_id, key = call.data.split(":", 2)
    cfg = get_service(service_id)
    field = next((f for f in (cfg or {}).get("settings", []) if f["key"] == key), None)
    if not cfg or not field:
        await call.answer("Настройка не найдена", show_alert=True)
        return

    await call.answer()
    as_caption = bool(call.message.document)
    await state.set_state(ServiceSettingsInput.waiting_value)
    await state.update_data(
        service_id=service_id, key=key, as_caption=as_caption,
        card_chat_id=call.message.chat.id, card_msg_id=call.message.message_id,
    )
    _set_view(call.message.chat.id, call.message.message_id, "input", service_id)
    await _edit_card(call.message.bot, call.message.chat.id, call.message.message_id,
                      field["prompt"], _cancel_keyboard(service_id), as_caption)


@router.message(ServiceSettingsInput.waiting_value, lambda m: not _is_command(m))
async def step_setting_value(message: Message, state: FSMContext):
    data = await state.get_data()
    service_id = data["service_id"]
    key = data["key"]
    as_caption = data.get("as_caption", False)
    cfg = get_service(service_id)
    field = next((f for f in (cfg or {}).get("settings", []) if f["key"] == key), None)

    text = (message.text or "").strip()
    try:
        # Куки — по сути секрет, да и прокси с логином/паролем тоже — не
        # оставляем это висеть в истории чата, сразу удаляем сообщение с вводом.
        await message.delete()
    except TelegramBadRequest:
        pass

    if not cfg or not field:
        await state.clear()
        return

    if text == "-":
        mgr.set_setting(service_id, key, None)
    elif field.get("is_file_content"):
        # Парсер ждёт ПУТЬ к файлу (--cookies-file), не сам текст — сохраняем
        # присланное отдельным файлом рядом со status.json/registry.json.
        override_path = mgr.STATUS_DIR / f"{service_id}_{key}_override.txt"
        override_path.write_text(text, encoding="utf-8")
        mgr.set_setting(service_id, key, str(override_path))
    else:
        mgr.set_setting(service_id, key, text)

    await state.clear()
    _set_view(data["card_chat_id"], data["card_msg_id"], "card", service_id)
    await _edit_card(message.bot, data["card_chat_id"], data["card_msg_id"],
                      _settings_text(cfg, service_id), _settings_keyboard(service_id, cfg), as_caption)


# ──────────────────────────────────────────────────────────
# Пул прокси+куки (use_proxy_pool в service_registry.py) — отдельный от
# генерик-настроек выше механизм: прокси и куки тут не независимые поля,
# а СВЯЗАННЫЕ пары (см. services/proxy_pairs.py и обсуждение — куки нужны
# для DataDome-отпечатка, а не логина, поэтому одну и ту же сессию нельзя
# гонять с разных гео независимо от прокси, только вместе, как единое целое).
# ──────────────────────────────────────────────────────────

def _pool_text(service_id: str, cfg: dict) -> str:
    pairs = proxy_pairs.get_pairs(service_id)
    lines = [POOL_HEADER, ""]
    if not pairs:
        lines.append("Пока не добавлено ни одной пары — новые потоки идут напрямую, без прокси.")
    else:
        for p in pairs:
            used = mgr.pair_active_count(service_id, p["id"])
            geo = p.get("geo") or "гео не определено"
            v = p.get("verified")
            v_emoji = "✅" if v is True else ("❌" if v is False else "🔸")
            ua_note = "" if p.get("user_agent") else " · ⚠️ без UA (свой из config.py парсера)"
            lines.append(f"{v_emoji} <b>Пара #{p['id']}</b> — {html.escape(geo)} · занято {used}/{mgr.MAX_THREADS_PER_PAIR}{ua_note}")
        lines.append("")
        lines.append(f"Новый поток берёт наименее занятую пару (до {mgr.MAX_THREADS_PER_PAIR} потоков на каждую). "
                      "Если все заняты — запуск нового потока будет отклонён, а не пойдёт в обход лимита.")
    return "\n".join(lines)


def _pool_keyboard(service_id: str, cfg: dict) -> InlineKeyboardMarkup:
    rows = []
    for p in proxy_pairs.get_pairs(service_id):
        pid = p["id"]
        rows.append([
            InlineKeyboardButton(text=f"🔍 Проверить #{pid}", callback_data=f"pair_check:{service_id}:{pid}"),
            InlineKeyboardButton(text=f"🗑 Удалить #{pid}", callback_data=f"pair_delete:{service_id}:{pid}"),
        ])
    rows.append([InlineKeyboardButton(text="➕ Добавить пару", callback_data=f"pair_add:{service_id}")])
    rows.append([InlineKeyboardButton(text="⬅️ К настройкам", callback_data=f"svc_settings:{service_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _lookup_proxy_geo(proxy: str) -> str | None:
    """
    Определяем гео через сам прокси — переиспользуем ту же проверку, что и
    для прокси самого бота (services/proxy_tools.check_proxy): она умеет и
    HTTP(S), и SOCKS4/5 через aiohttp_socks. РАНЬШЕ здесь был отдельный
    самописный запрос голым aiohttp — а голый aiohttp SOCKS5 не поддерживает
    вообще (нужен именно aiohttp_socks.ProxyConnector), поэтому для любой
    SOCKS5-пары гео молча не определялось, выглядя как "прокси не ответил",
    хотя дело было в самой проверке, а не в прокси.

    best-effort: если не получилось (прокси реально мёртв, гео-сервис
    недоступен) — просто не показываем гео, это не мешает использованию
    самой пары для сбора, только косметика в списке.
    """
    res = await check_proxy(proxy)
    if not res["ok"]:
        logger.warning("Не удалось определить гео/связность прокси %s: %s", proxy, res.get("error"))
        return None
    if res.get("country_name"):
        return f"{res['country_name']}, {res['city']}" if res.get("city") else res["country_name"]
    return None


async def _verify_pair(cfg: dict, pair: dict) -> tuple[bool, str]:
    """
    Реальная проверка: дёргаем 'python3 main.py debug --proxy ... --cookies-file ...'
    (публичный GraphQL-запрос без авторизации — куки тут нужны только чтобы
    не словить блокировку DataDome, см. обсуждение) и смотрим, ответил ли
    Playerok нормальным JSON'ом или отказом/403.

    Возвращает (ok, detail) — detail это хвост реального вывода парсера
    (или текст исключения), чтобы при неудаче было видно ПОЧЕМУ она
    произошла, а не только красный крестик без объяснений (тот самый
    урок про "тихий обрыв vs видимый 403 с телом ответа" из истории проекта).
    """
    cmd = [cfg["python"], "-u", cfg["entry"], "debug", "--proxy", pair["proxy"], "--cookies-file", pair["cookies_file"]]
    if pair.get("user_agent"):
        cmd += ["--user-agent", pair["user_agent"]]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=cfg.get("cwd"),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=25)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return False, "таймаут 25 сек — прокси не ответил вовреме (мёртв или блокирует соединение)"
        text = stdout.decode("utf-8", errors="replace")
        ok = "ОК:" in text and "Запрос не удался" not in text
        # Последние строки реального вывода — там и текст ошибки requests/
        # traceback, если сам процесс упал не через штатный PlayerokClientError
        # (например при отсутствии pip-пакета для SOCKS5 — см. requirements.txt).
        tail = "\n".join(text.strip().splitlines()[-6:]) if text.strip() else "(процесс ничего не вывел)"
        return ok, tail
    except Exception as e:
        logger.warning("Ошибка проверки пары прокси+куки: %s", e)
        return False, f"не удалось запустить процесс проверки: {e}"


def _strip_wrapping_quotes(s: str) -> str:
    """Срезает один слой обрамляющих ' или " — частая ошибка при копировании
    значения (например UA) из консоли DevTools, где REPL печатает строки в
    кавычках как часть визуального вывода, а не как часть самого значения."""
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        return s[1:-1]
    return s


async def _finish_pair_creation(bot, data: dict, service_id: str, proxy: str,
                                 cookies_text: str, user_agent: str | None) -> None:
    """Общий хвост создания пары — что для одношагового JSON-ввода, что для
    старого двухшагового (прокси отдельно, куки отдельно)."""
    as_caption = data.get("as_caption", False)
    cfg = get_service(service_id)

    pair = proxy_pairs.add_pair(service_id, proxy, cookies_file="", user_agent=user_agent)
    cookies_path = mgr.STATUS_DIR / f"{service_id}_pair_{pair['id']}_cookies.txt"
    cookies_path.write_text(cookies_text, encoding="utf-8")
    proxy_pairs.update_pair(service_id, pair["id"], cookies_file=str(cookies_path))

    _set_view(data["card_chat_id"], data["card_msg_id"], "card", service_id)
    await _edit_card(
        bot, data["card_chat_id"], data["card_msg_id"],
        f"⏳ Пара #{pair['id']} добавлена, определяю геолокацию прокси...",
        InlineKeyboardMarkup(inline_keyboard=[]), as_caption,
    )

    geo = await _lookup_proxy_geo(proxy)
    proxy_pairs.update_pair(service_id, pair["id"], geo=geo)

    await _edit_card(bot, data["card_chat_id"], data["card_msg_id"],
                      _pool_text(service_id, cfg), _pool_keyboard(service_id, cfg), as_caption)


@router.callback_query(F.data.startswith("pair_add:"))
async def cb_pair_add(call: CallbackQuery, state: FSMContext):
    service_id = call.data.split(":", 1)[1]
    cfg = get_service(service_id)
    if not cfg:
        await call.answer("Сервис не найден", show_alert=True)
        return
    await call.answer()
    as_caption = bool(call.message.document)
    await state.set_state(PairInput.waiting_proxy)
    await state.update_data(
        service_id=service_id, as_caption=as_caption,
        card_chat_id=call.message.chat.id, card_msg_id=call.message.message_id,
    )
    _set_view(call.message.chat.id, call.message.message_id, "input", service_id)
    prompt = (
        "Пришли данные для новой пары — либо всё <b>одним сообщением</b> как JSON "
        "(рекомендуется, кука/прокси/UA гарантированно не разъедутся):\n"
        '<code>{"cookie": "...", "proxy": "...", "user_agent": "..."}</code>\n\n'
        "Либо по старинке, отдельным сообщением просто адрес прокси, например:\n"
        "<code>http://user:pass@host:port</code> или <code>socks5://host:port</code>\n"
        "(тогда следующим шагом спрошу куки отдельно, а UA возьмётся из config.py парсера)."
    )
    await _edit_card(call.message.bot, call.message.chat.id, call.message.message_id,
                      prompt, _cancel_keyboard(service_id), as_caption)


@router.message(PairInput.waiting_proxy, lambda m: not _is_command(m))
async def step_pair_proxy(message: Message, state: FSMContext):
    raw = (message.text or "").strip()
    data = await state.get_data()
    service_id = data["service_id"]
    as_caption = data.get("as_caption", False)
    try:
        await message.delete()
    except TelegramBadRequest:
        pass

    if not raw:
        await _edit_card(
            message.bot, data["card_chat_id"], data["card_msg_id"],
            "❌ Некорректные данные!\n\nПришли адрес прокси, например:\n"
            "<code>http://user:pass@host:port</code> или <code>socks5://host:port</code>\n"
            "— либо весь JSON-блок одним сообщением (см. подсказку выше).",
            _cancel_keyboard(service_id), as_caption,
        )
        return

    # Одношаговый вариант — весь identity целиком одним сообщением.
    if raw.startswith("{"):
        try:
            payload = json.loads(raw)
            cookie = (payload.get("cookie") or "").strip()
            proxy = _strip_wrapping_quotes((payload.get("proxy") or "").strip())
            user_agent = _strip_wrapping_quotes((payload.get("user_agent") or "").strip()) or None
        except (json.JSONDecodeError, AttributeError):
            cookie = proxy = None

        if not cookie or not proxy:
            await _edit_card(
                message.bot, data["card_chat_id"], data["card_msg_id"],
                "❌ Некорректные данные!\n\nВ JSON обязательны непустые поля "
                '"cookie" и "proxy" (user_agent — опционален). Пришли ещё раз, '
                "либо просто адрес прокси отдельным сообщением, если хочешь по старинке.",
                _cancel_keyboard(service_id), as_caption,
            )
            return

        await state.clear()
        await _finish_pair_creation(message.bot, data, service_id, proxy, cookie, user_agent)
        return

    # Старый двухшаговый вариант — сначала просто прокси.
    await state.update_data(proxy=raw)
    await state.set_state(PairInput.waiting_cookies)
    prompt = (
        "Теперь пришли содержимое cookie-файла для ЭТОЙ ЖЕ пары — тот же формат, "
        "что в <code>session_cookies.txt</code> (открой playerok.com в браузере под "
        "нужным аккаунтом/сессией, DevTools → Network → любой запрос к graphql → "
        "заголовок Cookie → скопируй значение целиком). UA в этом режиме не "
        "запрашиваю — парсер возьмёт свой из config.py."
    )
    await _edit_card(message.bot, data["card_chat_id"], data["card_msg_id"],
                      prompt, _cancel_keyboard(service_id), as_caption)


@router.message(PairInput.waiting_cookies, lambda m: not _is_command(m))
async def step_pair_cookies(message: Message, state: FSMContext):
    data = await state.get_data()
    service_id = data["service_id"]
    proxy = data["proxy"]
    as_caption = data.get("as_caption", False)
    cookies_text = (message.text or "").strip()
    try:
        await message.delete()
    except TelegramBadRequest:
        pass

    if not cookies_text:
        await _edit_card(
            message.bot, data["card_chat_id"], data["card_msg_id"],
            "❌ Некорректные данные!\n\nПришли содержимое cookie-файла ещё раз.",
            _cancel_keyboard(service_id), as_caption,
        )
        return

    await state.clear()
    await _finish_pair_creation(message.bot, data, service_id, proxy, cookies_text, user_agent=None)


@router.callback_query(F.data.startswith("pair_check:"))
async def cb_pair_check(call: CallbackQuery):
    _, service_id, pair_id_str = call.data.split(":", 2)
    pair_id = int(pair_id_str)
    cfg = get_service(service_id)
    pair = proxy_pairs.get_pair(service_id, pair_id)
    if not cfg or not pair:
        await call.answer("Пара не найдена", show_alert=True)
        return
    await call.answer("Проверяю… (до ~25 сек)")
    as_caption = bool(call.message.document)

    async def _check_and_refresh():
        ok, detail = await _verify_pair(cfg, pair)
        proxy_pairs.update_pair(service_id, pair_id, verified=ok)
        await _edit_card(call.message.bot, call.message.chat.id, call.message.message_id,
                          _pool_text(service_id, cfg), _pool_keyboard(service_id, cfg), as_caption)
        # Отдельным сообщением — реальный хвост вывода парсера, а не только
        # смена эмодзи в карточке: иначе при неудаче совершенно не видно,
        # ПОЧЕМУ не сработало (мёртвый прокси? нет пакета для SOCKS5? 403?).
        verdict = "✅ Пара рабочая" if ok else "❌ Проверка не прошла"
        await call.message.bot.send_message(
            call.message.chat.id,
            f"{verdict} (пара #{pair_id}):\n<pre>{html.escape(detail)}</pre>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="❌ Закрыть", callback_data="close_message")]
            ]),
        )

    _fire_and_forget(_check_and_refresh())


@router.callback_query(F.data.startswith("pair_delete:"))
async def cb_pair_delete(call: CallbackQuery):
    _, service_id, pair_id_str = call.data.split(":", 2)
    pair_id = int(pair_id_str)
    cfg = get_service(service_id)
    if not cfg:
        await call.answer("Сервис не найден", show_alert=True)
        return

    used = mgr.pair_active_count(service_id, pair_id)
    if used > 0:
        await call.answer(f"Нельзя удалить — на ней {used} активных потоков", show_alert=True)
        return

    pair = proxy_pairs.get_pair(service_id, pair_id)
    proxy_pairs.remove_pair(service_id, pair_id)
    if pair and pair.get("cookies_file"):
        try:
            Path(pair["cookies_file"]).unlink(missing_ok=True)
        except OSError:
            pass

    await call.answer("Пара удалена")
    as_caption = bool(call.message.document)
    await _edit_card(call.message.bot, call.message.chat.id, call.message.message_id,
                      _pool_text(service_id, cfg), _pool_keyboard(service_id, cfg), as_caption)


@router.callback_query(F.data.startswith("svc_cancel_input:"))
async def cb_svc_cancel_input(call: CallbackQuery, state: FSMContext):
    """
    Кнопка 'Отмена' восстанавливает ИМЕННО карточку сервиса (не конкретного
    потока — на этапе ввода параметров поток ещё не создан) по service_id,
    зашитому прямо в callback_data — не полагается на общее FSM-состояние.
    """
    service_id = call.data.split(":", 1)[1]
    await state.clear()
    await call.answer("Отменено")
    as_caption = bool(call.message.document)
    await _show_card(call.message, service_id, as_caption=as_caption, minimal=as_caption)


# ──────────────────────────────────────────────────────────
# Запуск потока — FSM-ввод параметров (пока поддержан input_kind=url_hours)
# ──────────────────────────────────────────────────────────

def _invalid_input_text(original_prompt: str) -> str:
    """Единый формат ошибки ввода — заголовок + повтор исходного вопроса, чтобы
    сразу было видно, что именно ожидалось, не листая историю сообщений."""
    return f"❌ <b>Некорректные данные!</b>\n\n{original_prompt}"


def _is_command(message: Message) -> bool:
    """Команды (/start, /help и т.п.) не должны 'застревать' в наших FSM-хендлерах —
    пропускаем их дальше, к настоящим обработчикам этих команд."""
    return bool(message.text and message.text.startswith("/"))


def _test_launch_params(service_id: str, url: str = None) -> dict:
    """{"test": True} плюс "diagnostic": True для режима "Дополнительный"
    или "api_test": True для режима "Тест API" (см. mgr.get_test_mode)."""
    params = {"test": True}
    if url is not None:
        params["url"] = url
    mode = mgr.get_test_mode(service_id)
    if mode == "additional":
        params["diagnostic"] = True
    elif mode == "api":
        params["api_test"] = True
    return params


async def _begin_input_flow(call: CallbackQuery, state: FSMContext, service_id: str, test_mode: bool,
                             delayed: bool = False):
    await state.clear()
    cfg = get_service(service_id)
    if not cfg:
        await call.answer("Сервис не найден", show_alert=True)
        return

    await call.answer()
    input_kind = cfg.get("input_kind", "none")
    as_caption = bool(call.message.document)

    if input_kind == "none":
        params = _test_launch_params(service_id) if test_mode else {}
        await _launch(call.message.bot, call.message.chat.id, call.message.message_id, service_id, params, as_caption)
        return

    if input_kind != "url_hours":
        await call.answer("Этот тип ввода пока не поддержан в интерфейсе", show_alert=True)
        return

    await state.set_state(ServiceInput.waiting_url)
    await state.update_data(
        service_id=service_id, test_mode=test_mode, delayed=delayed, as_caption=as_caption,
        card_chat_id=call.message.chat.id, card_msg_id=call.message.message_id,
    )

    # Экран ввода параметров — не карточка и не поток, чтобы автообновление
    # прогресса ДРУГОГО, уже бегущего потока не затёрло этот промпт.
    _set_view(call.message.chat.id, call.message.message_id, "input", service_id)

    prompt = cfg["input_prompts"]["url"]
    await _edit_card(call.message.bot, call.message.chat.id, call.message.message_id,
                      prompt, _cancel_keyboard(service_id), as_caption)


@router.callback_query(F.data.startswith("svc_start:"))
async def cb_svc_start(call: CallbackQuery, state: FSMContext):
    service_id = call.data.split(":", 1)[1]
    await _begin_input_flow(call, state, service_id, test_mode=False)


@router.callback_query(F.data.startswith("svc_start_delayed:"))
async def cb_svc_start_delayed(call: CallbackQuery, state: FSMContext):
    service_id = call.data.split(":", 1)[1]
    await _begin_input_flow(call, state, service_id, test_mode=False, delayed=True)


@router.callback_query(F.data.startswith("svc_test:"))
async def cb_svc_test(call: CallbackQuery, state: FSMContext):
    service_id = call.data.split(":", 1)[1]
    await _begin_input_flow(call, state, service_id, test_mode=True)


@router.message(ServiceInput.waiting_url, lambda m: not _is_command(m))
async def step_waiting_url(message: Message, state: FSMContext):
    url = message.text.strip() if message.text else ""
    data = await state.get_data()
    service_id = data["service_id"]
    test_mode = data.get("test_mode", False)
    as_caption = data.get("as_caption", False)
    cfg = get_service(service_id)

    try:
        await message.delete()
    except TelegramBadRequest:
        pass

    if not url.startswith("http"):
        await _edit_card(
            message.bot, data["card_chat_id"], data["card_msg_id"],
            _invalid_input_text(cfg["input_prompts"]["url"]),
            _cancel_keyboard(service_id), as_caption,
        )
        return

    if test_mode:
        await state.clear()
        await _launch(message.bot, data["card_chat_id"], data["card_msg_id"], service_id,
                      _test_launch_params(service_id, url=url), as_caption)
        return

    await state.update_data(url=url)
    await state.set_state(ServiceInput.waiting_hours)
    _set_view(data["card_chat_id"], data["card_msg_id"], "input", service_id)

    prompt = cfg["input_prompts"]["hours"]
    await _edit_card(message.bot, data["card_chat_id"], data["card_msg_id"], prompt, _cancel_keyboard(service_id), as_caption)


@router.message(ServiceInput.waiting_hours, lambda m: not _is_command(m))
async def step_waiting_hours(message: Message, state: FSMContext):
    data = await state.get_data()
    service_id = data["service_id"]
    as_caption = data.get("as_caption", False)
    cfg = get_service(service_id)
    raw = message.text.strip() if message.text else ""

    try:
        await message.delete()
    except TelegramBadRequest:
        pass

    try:
        hours = float(raw.replace(",", "."))
        if hours <= 0:
            raise ValueError
    except ValueError:
        await _edit_card(
            message.bot, data["card_chat_id"], data["card_msg_id"],
            _invalid_input_text(cfg["input_prompts"]["hours"]),
            _cancel_keyboard(service_id), as_caption,
        )
        return

    params = {"url": data["url"], "hours": hours}

    if data.get("delayed"):
        await state.update_data(pending_params=params)
        await state.set_state(ServiceInput.waiting_start_time)
        prompt = (
            "⏰ Во сколько запустить? Пришли время в формате <code>ЧЧ:ММ</code> "
            "(по Екатеринбургу, UTC+5) — например <code>00:00</code>.\n\n"
            "Если это время сегодня уже прошло — запущу в это же время завтра."
        )
        await _edit_card(message.bot, data["card_chat_id"], data["card_msg_id"],
                          prompt, _cancel_keyboard(service_id), as_caption)
        return

    await state.clear()
    await _launch(message.bot, data["card_chat_id"], data["card_msg_id"], service_id, params, as_caption)


@router.message(ServiceInput.waiting_start_time, lambda m: not _is_command(m))
async def step_waiting_start_time(message: Message, state: FSMContext):
    data = await state.get_data()
    service_id = data["service_id"]
    as_caption = data.get("as_caption", False)
    cfg = get_service(service_id)
    raw = (message.text or "").strip()

    try:
        await message.delete()
    except TelegramBadRequest:
        pass

    target_dt_utc = _parse_start_time_to_utc(raw)
    if target_dt_utc is None:
        await _edit_card(
            message.bot, data["card_chat_id"], data["card_msg_id"],
            "❌ Некорректные данные!\n\nПришли время в формате <code>ЧЧ:ММ</code>, например <code>00:00</code> "
            "или <code>18:30</code>.",
            _cancel_keyboard(service_id), as_caption,
        )
        return

    params = data["pending_params"]
    params["start_at"] = target_dt_utc.isoformat()
    await state.clear()
    # Никакого отдельного планировщика — это самый обычный _launch(), просто
    # у процесса будет флаг --start-at (см. main.py): он запустится прямо
    # сейчас (займёт слот/пару прокси как обычный поток), но сам сбор
    # отложит до нужного момента сам, внутри себя. Упади Shinoa хоть на всё
    # время ожидания — процессу всё равно, ему Shinoa для этого не нужна.
    await _launch(message.bot, data["card_chat_id"], data["card_msg_id"], service_id, params, as_caption)


# ──────────────────────────────────────────────────────────
# Запуск + подписка на live-обновления карточки потока
# ──────────────────────────────────────────────────────────

def _run_title(service_id: str, run_id: int, status: dict, cfg: dict) -> str:
    """Название для уведомлений (done/error) — из status.json, иначе ссылка, иначе заголовок сервиса."""
    params = mgr.get_params(service_id, run_id) or {}
    return status.get("niche_title") or params.get("url") or cfg["title"]


def _final_result_caption(cfg: dict, title: str, status: dict, is_test: bool = False) -> tuple[str, str | None]:
    """
    Строит готовый HTML-текст итогового уведомления из финального status-словаря
    (done/error) — общий для ОБОИХ способов доставки: обычного (новое
    сообщение, см. _build_on_update) и через редактирование заранее отправленного
    "результат придёт сюда же" плейсхолдера (см. _deliver_result_by_edit,
    используется при досрочной остановке потока). Возвращает (текст, путь_к_файлу
    или None — файл есть только у "done", да и то не всегда).

    Строка со счётчиками warning/error/critical добавляется В ЛЮБОМ случае,
    даже по нулям (force=True) — в отличие от _counts_line в главном списке
    (там строка по умолчанию скрыта), здесь она нужна безусловно, чтобы её
    можно было ожидать в конце любого итогового уведомления.
    """
    counts_line = _counts_line(status, force=True, is_test=is_test)
    if status.get("status") == "done":
        summary = status.get("result_text") or "Готово, без сводки."
        text = f"✅ <b>{cfg['title']}</b> — {html.escape(str(title))} готово\n\n{summary}\n\n{counts_line}"
        return text, status.get("result_file")
    err = status.get("error") or "неизвестная ошибка"
    text = (f"❌ <b>{cfg['title']}</b> — {html.escape(str(title))} — ошибка\n\n"
            f"<code>{html.escape(err)}</code>\n\n{counts_line}")
    return text, None


async def _deliver_result_by_edit(bot, chat_id: int, message_id: int, service_id: str, run_id: int,
                                   cfg: dict, status: dict) -> None:
    """
    Доставляет финальный результат (done/error) РЕДАКТИРУЯ уже существующее
    сообщение (плейсхолдер "результат придёт сюда же", отправленный при
    досрочной остановке потока — см. cb_svc_delete_thread) вместо отправки
    нового. Если есть файл — переводим сообщение из текстового в
    документ-с-подписью через edit_message_media (Telegram это разрешает:
    единственное направление редактирования, которое НЕЛЬЗЯ — обратное,
    убрать уже прикреплённый файл через edit_message_text, см. комментарий
    в шапке файла про as_caption).
    """
    title = _run_title(service_id, run_id, status, cfg)
    text, result_file = _final_result_caption(
        cfg, title, status, is_test=bool((mgr.get_params(service_id, run_id) or {}).get("test")))

    if result_file:
        try:
            from aiogram.types import FSInputFile, InputMediaDocument
            await bot.edit_message_media(
                chat_id=chat_id, message_id=message_id,
                media=InputMediaDocument(media=FSInputFile(result_file), caption=text, parse_mode="HTML"),
                reply_markup=_notification_keyboard(),
            )
            return
        except Exception as e:
            logger.warning("Не удалось прикрепить файл через edit_message_media (%s): %s", result_file, e)
            text = (f"{text}\n\n⚠️ Файл не отправился в чат.\n"
                    f"Путь на сервере: <code>{html.escape(str(result_file))}</code>\n"
                    f"Причина: <code>{html.escape(str(e))}</code>")

    try:
        await bot.edit_message_text(text, chat_id=chat_id, message_id=message_id, parse_mode="HTML",
                                     reply_markup=_notification_keyboard(), disable_web_page_preview=True)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e).lower():
            logger.warning("Не удалось отредактировать плейсхолдер результата: %s", e)


def _build_on_update(bot, service_id: str, cfg: dict, chat_id: int):
    """
    Строит колбэк on_update(run_id, status), который менеджер сервисов дёргает
    на каждый опрос. Специально НЕ привязан к конкретному (chat_id, message_id)
    "домашней" карточки — вместо этого на каждый вызов заново ищет через
    _find_thread_viewer, смотрит ли кто-то ПРЯМО СЕЙЧАС на карточку именно
    этого потока, и редактирует только её (см. рассуждение в шапке файла про
    _view_state). Это же делает колбэк одинаково пригодным и для свежего
    запуска (_launch), и для потока, восстановленного после перезапуска Shinoa
    (recover_services) — во втором случае просто сразу после перезапуска
    "смотрящего" ещё ни у кого нет, пока пользователь сам не откроет карточку
    потока — и живые обновления процента сами включатся с этого момента.

    chat_id — единственное, что обязательно привязано заранее: он не может
    поменяться в течение жизни потока и нужен, чтобы было куда слать
    уведомление о завершении, даже если никакой карточки этого потока сейчас
    не открыто нигде (например, сразу после restart).
    """
    _NETWORK_STAGE_LABELS = {
        "internet": "нет сети (похоже на выключенный VPN/интернет на устройстве)",
        "proxy": "не отвечает прокси",
        "playerok": "сеть и прокси в порядке — не отвечает сам Playerok",
    }

    async def on_update(run_id: int, status: dict):
        st = status.get("status")
        viewer = _find_thread_viewer(service_id, run_id)
        try:
            if st == "network_paused":
                # Разовое push-уведомление на КАЖДЫЙ отдельный случай обрыва —
                # не на каждый цикл _watch() (тот дёргает on_update раз в
                # ~30 сек, пока status.json не поменяется). Флаг персистентный
                # (registry.json), как и delayed_notified — переживает рестарт
                # Shinoa, чтобы уже отправленное уведомление не задвоилось.
                if not mgr.is_network_issue_notified(service_id, run_id):
                    mgr.mark_network_issue_notified(service_id, run_id)
                    stage = status.get("network_issue_stage")
                    title = status.get("niche_title") or "—"
                    label = _NETWORK_STAGE_LABELS.get(stage, "проблема с соединением")
                    await bot.send_message(
                        chat_id,
                        f"⚠️ Поток встал на паузу: <b>{html.escape(str(title))}</b>\n"
                        f"Похоже, {label}.\n"
                        f"Поток сам продолжит сбор, как только связь восстановится — "
                        f"чинить руками (пауза/старт) не нужно.",
                        parse_mode="HTML",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                            [InlineKeyboardButton(text="❌ Закрыть", callback_data="close_message")]
                        ]),
                    )
                if viewer:
                    v_chat, v_msg, v_caption = viewer
                    await _edit_card(bot, v_chat, v_msg, _thread_text(service_id, cfg, run_id),
                                      _thread_keyboard(service_id, run_id, minimal=v_caption), v_caption)
                return

            if st == "running":
                # Если до этого был отправлен алерт "поток встал из-за сети" —
                # раз status снова "running", значит связь восстановилась
                # (см. collector.py: self-pause выходит из running только
                # когда diagnose_connection перестаёт находить проблему).
                # Сбрасываем флаг и один раз сообщаем о восстановлении —
                # иначе следующий отдельный обрыв молча не даст уведомления.
                if mgr.is_network_issue_notified(service_id, run_id):
                    mgr.clear_network_issue_notified(service_id, run_id)
                    title = status.get("niche_title") or "—"
                    await bot.send_message(
                        chat_id,
                        f"✅ Связь восстановлена, сбор продолжается: <b>{html.escape(str(title))}</b>",
                        parse_mode="HTML",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                            [InlineKeyboardButton(text="❌ Закрыть", callback_data="close_message")]
                        ]),
                    )
                # Отложенный старт: пока парсер ждёт своего времени, он пишет
                # progress_text="ожидание старта в ЧЧ:ММ (...)" (main.py). Как
                # только это поле сменилось на что-то другое ("старт"/"опрос N")
                # — значит ожидание закончилось и реальный запрос УЖЕ ушёл (в
                # main.py resolve_niche() выполняется ДО первой записи "старт" в
                # status.json, так что это не "вот-вот", а "уже фактически").
                # Шлём один раз, не на каждый опрос — трекаем ПЕРСИСТЕНТНО через
                # registry.json (mgr.is/mark_delayed_notified), а не в памяти
                # процесса: иначе рестарт Shinoa сбрасывает флаг, и уже давно
                # идущий поток получает это уведомление заново на каждый рестарт.
                progress_text = status.get("progress_text") or ""
                params_for_thread = mgr.get_params(service_id, run_id) or {}
                if (params_for_thread.get("start_at")
                        and not progress_text.startswith("ожидание старта")
                        and not mgr.is_delayed_notified(service_id, run_id)):
                    mgr.mark_delayed_notified(service_id, run_id)
                    title = status.get("niche_title") or params_for_thread.get("url") or "—"
                    await bot.send_message(
                        chat_id,
                        f"▶️ Отложенный поток начал сбор: <b>{html.escape(str(title))}</b>",
                        parse_mode="HTML",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                            [InlineKeyboardButton(text="❌ Закрыть", callback_data="close_message")]
                        ]),
                    )

                # Живое обновление % прогресса — только если это самое
                # сообщение прямо сейчас показывает карточку именно этого
                # потока. Иначе молчим: экран увидит актуальные данные сам,
                # как только пользователь откроет эту карточку (_show_thread
                # всегда читает status.json заново, не из кэша).
                if viewer:
                    v_chat, v_msg, v_caption = viewer
                    await _edit_card(bot, v_chat, v_msg, _thread_text(service_id, cfg, run_id),
                                      _thread_keyboard(service_id, run_id, minimal=v_caption), v_caption)
                return

            title = _run_title(service_id, run_id, status, cfg)
            text, result_file = _final_result_caption(
                cfg, title, status, is_test=bool((mgr.get_params(service_id, run_id) or {}).get("test")))

            if result_file:
                try:
                    from aiogram.types import FSInputFile
                    await bot.send_document(
                        chat_id, FSInputFile(result_file), caption=text, parse_mode="HTML",
                        reply_markup=_notification_keyboard(),
                    )
                except Exception as e:
                    logger.warning("Не удалось отправить файл результата (%s): %s", result_file, e)
                    await bot.send_message(
                        chat_id,
                        f"{text}\n\n⚠️ Файл не отправился в чат.\n"
                        f"Путь на сервере: <code>{html.escape(str(result_file))}</code>\n"
                        f"Причина: <code>{html.escape(str(e))}</code>",
                        parse_mode="HTML", reply_markup=_notification_keyboard(),
                        disable_web_page_preview=True,
                    )
            else:
                await bot.send_message(chat_id, text, parse_mode="HTML",
                                        reply_markup=_notification_keyboard(),
                                        disable_web_page_preview=True)

            # Поток завершился (done/error). Карточку, которая его показывала,
            # возвращаем к главной карточке сервиса — если, конечно, кто-то её
            # прямо сейчас показывал (см. viewer выше). Если никто не смотрел —
            # это сообщение вообще не трогаем, уведомление выше уже отправлено.
            if viewer:
                v_chat, v_msg, v_caption = viewer
                _set_view(v_chat, v_msg, "card", service_id)
                await _edit_card(bot, v_chat, v_msg, _card_text(service_id, cfg),
                                  _card_keyboard(service_id, minimal=v_caption), v_caption)
        except TelegramBadRequest as e:
            if "message is not modified" not in str(e).lower():
                logger.warning("Ошибка обновления карточки сервиса %s (поток %s): %s", service_id, run_id, e)
        except Exception:
            # ЛЮБОЕ другое исключение здесь раньше тихо убивало ВСЮ фоновую
            # задачу _watch() целиком (см. service_manager.py) — WATCHER
            # НИКОГДА не доходил до своей cleanup-ветки (registry/список
            # потоков), и пользователь не получал ни файла, ни уведомления,
            # ни объяснения, просто зависшую запись в списке навечно (баг,
            # пойманный на практике: 24-часовой сбор долистал до конца,
            # status.json был "done", а Shinoa молча ничего не доставила).
            # Теперь: логируем ПОЛНЫЙ traceback (чтобы было что чинить) и
            # ВСЁ РАВНО пытаемся довести до пользователя хоть что-то —
            # голым текстом, без красивого форматирования — вместо полной
            # тишины. cleanup дальше по коду (_watch/recover) в любом случае
            # доберётся до своей ветки, раз исключение поймано именно здесь.
            logger.exception(
                "on_update упал на статусе %r для %s (поток %s) — доставляю аварийный fallback",
                st, service_id, run_id,
            )
            if st in ("done", "error"):
                try:
                    result_file = status.get("result_file")
                    fallback_text = (
                        f"⚠️ {cfg['title']} — поток {run_id}: сбор завершён (статус: {st}), "
                        f"но не удалось красиво оформить уведомление (см. логи Shinoa). "
                        f"Файл на сервере: {result_file or 'нет'}"
                    )
                    await bot.send_message(chat_id, fallback_text)
                except Exception:
                    logger.exception("Аварийный fallback тоже не смог отправиться для %s (поток %s)",
                                      service_id, run_id)

    return on_update


async def _launch(bot, chat_id: int, message_id: int, service_id: str, params: dict, as_caption: bool = False):
    cfg = get_service(service_id)
    on_update = _build_on_update(bot, service_id, cfg, chat_id)

    try:
        run_id = await mgr.start(service_id, params, chat_id, on_update=on_update)
    except mgr.ServiceError as e:
        await _edit_card(bot, chat_id, message_id, f"❌ {e}", _card_keyboard(service_id, minimal=as_caption), as_caption)
        return

    # Сразу после запуска это сообщение показывает карточку нового потока —
    # регистрируем это в трекере, иначе первое же периодическое обновление
    # прогресса будет молча проигнорировано как "никто не смотрит".
    _set_view(chat_id, message_id, "thread", service_id, run_id, as_caption)
    await _edit_card(bot, chat_id, message_id, _thread_text(service_id, cfg, run_id),
                      _thread_keyboard(service_id, run_id, minimal=as_caption), as_caption)


async def recover_services(bot) -> None:
    """
    Дёргается ОДИН РАЗ при старте бота (см. bot.py, перед start_polling) —
    восстанавливает слежение за потоками, которые остались физически
    запущены (или успели сами дойти до done/error), пока Shinoa была
    выключена. Подробности механизма — в service_manager.recover() и в
    большом комментарии в шапке service_manager.py.
    """
    def factory(service_id: str, run_id: int, chat_id: int):
        cfg = get_service(service_id)
        if not cfg:
            # Сервис исчез из реестра (например, убрали .env-блок) —
            # не с кем и незачем разговаривать про этот поток.
            async def _noop(_run_id, _status):
                pass
            return _noop
        return _build_on_update(bot, service_id, cfg, chat_id)

    recovered = await mgr.recover(factory)
    if recovered:
        logger.info("После перезапуска Shinoa восстановлено/донесено: %s", recovered)
