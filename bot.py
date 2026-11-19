"""
Telegram Personal Organizer Bot
Запуск: python bot.py
"""

import asyncio
import json
import logging
import os
import subprocess
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
import argparse

from aiogram import Bot, Dispatcher, F, Router, types
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    BotCommandScopeDefault,
    BotCommandScopeChat,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonCommands
)

from config import BOT_TOKEN, DEFAULT_TIMEZONE, ALLOWED_USERS
from handlers import main_router, set_scheduler
from scheduler import ReminderScheduler
from middlewares.access import AccessMiddleware
from middlewares.view_state_cleanup import ViewStateCleanupMiddleware
from services.bot_session import ProxySwitchableSession
from monitor import init_monitor, stop_monitor

def parse_args():
    """Парсит аргументы командной строки."""
    parser = argparse.ArgumentParser(
        description="Telegram Personal Organizer Bot",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Примеры запуска:
  python3 bot.py                          # без прокси (прямое подключение)
  python3 bot.py --proxy1                 # использовать первый прокси из БД
  python3 bot.py --add-proxy=host:port    # занести прокси в БД и выйти (бот НЕ стартует)
  python3 bot.py --update                 # обновиться из GitHub и перезапуститься
  python3 bot.py --update --proxy1        # обновиться, затем стартовать уже через прокси

Сценарий "нет VPN, нет прокси, Telegram-меню Настройки -> Прокси без сети не
поднять": сначала `--add-proxy=...`, чтобы положить прокси в БД напрямую,
затем обычным `--proxy1` поднимаете бота уже через него.

Флаги можно сочетать: --update применяется первым (код обновляется и
процесс перезапускает сам себя), остальные флаги (--proxy1, --add-proxy)
разбираются уже после перезапуска, на свежем коде.
        """
    )
    
    parser.add_argument(
        '--proxy1',
        action='store_true',
        help='Использовать первый прокси из БД для подключения к Telegram API'
    )

    parser.add_argument(
        '--add-proxy',
        metavar='URL',
        default=None,
        help=(
            'Принудительно занести прокси в БД, минуя Telegram-меню, и сразу выйти '
            '(бот не запускается). Форматы: socks5://user:pass@host:port, '
            'http://host:port, host:port, host:port:user:pass (без схемы = HTTP).'
        ),
    )

    parser.add_argument(
        '--update',
        action='store_true',
        help=(
            'Обновить код из GitHub (git fetch + pull --ff-only в каталоге бота) и '
            'перезапустить процесс. Останавливается, если есть незакоммиченные '
            'локальные изменения или история разошлась (не fast-forward) — '
            'автоматических merge/rebase не делает. Можно сочетать с другими '
            'флагами: python3 bot.py --update --proxy1.'
        ),
    )
    
    return parser.parse_args()

# Парсим аргументы при импорте модуля
args = parse_args()


# ──────────────────────────────────────────────
# Логирование: консоль + файл (ротация 5 МБ, 3 архива)
# ──────────────────────────────────────────────
Path("logs").mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(),
        RotatingFileHandler(
            "logs/bot.log",
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        ),
    ],
)
logger = logging.getLogger(__name__)


def handle_update_flag() -> int:
    """
    --update — самостоятельное действие: подтягивает изменения из GitHub
    (git fetch + git pull --ff-only) в каталоге, где лежит bot.py.

    Намеренно НЕ делает автоматический merge/rebase при расхождении истории —
    это ровно тот сценарий, который у нас уже был с --proxy1 (тихий откат при
    ошибке маскирует проблему), поэтому при любой неоднозначности --update
    останавливается с понятной причиной, а не пытается сам всё разрулить.

    Комбинируется с другими флагами: __main__ вызывает эту функцию первой,
    а после успеха перезапускает процесс (os.execv) с теми же аргументами
    минус --update — так --update --proxy1 сначала обновит код, а затем
    стартует уже обновлённым процессом через прокси.

    Возвращает код возврата (0 — успех/нечего обновлять, 1 — остановлено).
    """
    repo_dir = Path(__file__).resolve().parent

    def run(cmd: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(cmd, cwd=repo_dir, capture_output=True, text=True)

    if run(["git", "rev-parse", "--is-inside-work-tree"]).returncode != 0:
        logger.error("❌ --update: %s — это не git-репозиторий.", repo_dir)
        return 1

    status = run(["git", "status", "--porcelain"])
    if status.stdout.strip():
        logger.error(
            "❌ --update: есть незакоммиченные изменения — обновление "
            "остановлено, чтобы их не затереть. Закоммитьте или спрячьте "
            "(git stash), затем повторите:\n%s",
            status.stdout.strip(),
        )
        return 1

    branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip() or "main"
    old_head = run(["git", "rev-parse", "--short", "HEAD"]).stdout.strip()
    req_path = repo_dir / "requirements.txt"
    old_req = req_path.read_text() if req_path.exists() else ""

    logger.info("🔄 --update: получаю изменения из origin/%s...", branch)
    fetch = run(["git", "fetch", "origin", branch])
    if fetch.returncode != 0:
        logger.error("❌ --update: git fetch не удался:\n%s", fetch.stderr.strip())
        return 1

    pull = run(["git", "pull", "--ff-only", "origin", branch])
    if pull.returncode != 0:
        logger.error(
            "❌ --update: fast-forward не получился — история разошлась "
            "(есть незапушенные локальные коммиты). Автоматически сливать "
            "не буду, разберитесь вручную (git pull --rebase и т.п.) и "
            "запустите ещё раз:\n%s",
            (pull.stderr or pull.stdout).strip(),
        )
        return 1

    new_head = run(["git", "rev-parse", "--short", "HEAD"]).stdout.strip()

    if old_head == new_head:
        logger.info("✅ --update: уже последняя версия (%s) — обновлять нечего.", new_head)
        return 0

    log = run(["git", "log", "--oneline", f"{old_head}..{new_head}"])
    logger.info("✅ --update: %s → %s:\n%s", old_head, new_head, log.stdout.strip())

    new_req = req_path.read_text() if req_path.exists() else ""
    if new_req != old_req:
        logger.warning(
            "⚠️ requirements.txt изменился — после перезапуска выполните "
            "'pip install -r requirements.txt', иначе новый код может "
            "падать с ImportError."
        )

    return 0


async def handle_add_proxy_flag(url: str) -> int:
    """
    --add-proxy=<url> — самостоятельная команда для сценария "нет VPN, нет
    прокси, а Telegram-меню Настройки -> Прокси без сети до Telegram не
    поднять": пишет прокси напрямую в ту же таблицу user_proxies, которую
    использует и меню, и флаг --proxy1, и завершает процесс — бот НЕ
    запускается, к Telegram не обращается, никаких сетевых проверок не делает
    (проверка связи и есть смысл --proxy1 при следующем запуске).

    Возвращает код возврата процесса (0 — успех, 1 — ошибка разбора/конфига).
    """
    from database.proxies import ensure_proxies_table, add_or_update_proxy
    from services.proxy_tools import parse_proxy_text, type_label

    if not ALLOWED_USERS:
        logger.error(
            "❌ --add-proxy: в .env пуст ALLOWED_USERS — непонятно, за каким "
            "пользователем закрепить прокси (эта же запись потом отображается "
            "и переключается в Telegram-меню Настройки -> Прокси)."
        )
        return 1

    # Без явной схемы (host:port или host:port:user:pass) считаем HTTP —
    # так же, как и остальной код проекта трактует «сырые» host:port.
    parsed = parse_proxy_text(url, fallback_type="http")
    if not parsed:
        logger.error(
            "❌ --add-proxy: не удалось разобрать %r. Поддерживаемые форматы:\n"
            "  socks5://user:pass@host:port\n"
            "  http://host:port\n"
            "  host:port            (без схемы считается HTTP)\n"
            "  host:port:user:pass",
            url,
        )
        return 1

    owner_id = ALLOWED_USERS[0]
    await ensure_proxies_table()
    proxy = await add_or_update_proxy(
        owner_id, parsed["type"], parsed["host"], parsed["port"],
        parsed["username"], parsed["password"],
    )

    logger.info(
        "✅ Прокси сохранён в БД: %s %s:%s (id=%s, владелец=%s).\n"
        "   Проверка связи и подключение бота — следующим запуском:\n"
        "   python3 bot.py --proxy1",
        type_label(proxy["proxy_type"]), proxy["host"], proxy["port"],
        proxy["id"], owner_id,
    )
    return 0

# ──────────────────────────────────────────────
# Роутер для обработки кнопки «До завтра» на прощальном сообщении
# ──────────────────────────────────────────────
goodbye_router = Router(name="goodbye_router")


@goodbye_router.callback_query(F.data == "goodbye_close")
async def cb_goodbye_close(call: CallbackQuery):
    """Кнопка 'До завтра 🌙' — удаляет прощальное сообщение."""
    from handlers.common import delete_or_stub
    await delete_or_stub(call.message)

    try:
        await call.answer()
    except TelegramBadRequest:
        pass  # Callback устарел — игнорируем


# ──────────────────────────────────────────────
# Рассылка приветствия при старте
# ──────────────────────────────────────────────
STARTUP_TEXT = "Я снова в строю!🎀 Когда начнём?😌"
STARTUP_KEYBOARD = InlineKeyboardMarkup(
    inline_keyboard=[
        [InlineKeyboardButton(text="✅Сейчас!", callback_data="start_main")]
    ]
)


# Паузы между повторами, если при старте нет связи с Telegram (сумма ≈ 10 минут).
STARTUP_RETRY_DELAYS = (5, 10, 20, 40, 60, 120, 300)

# Фоновые задачи рассылки: держим ссылки, чтобы их не собрал сборщик мусора
_startup_tasks: set[asyncio.Task] = set()


async def _send_startup_to(bot: Bot, chat_id: int):
    """Приветствие одному пользователю с повторами при сбоях связи."""
    delays = (0,) + STARTUP_RETRY_DELAYS
    for attempt, delay in enumerate(delays, start=1):
        if delay:
            await asyncio.sleep(delay)
        try:
            await bot.send_message(chat_id, STARTUP_TEXT, reply_markup=STARTUP_KEYBOARD)
            logger.info(
                "Стартовое приветствие отправлено пользователю %s%s",
                chat_id, f" (с {attempt}-й попытки)" if attempt > 1 else "",
            )
            return
        except TelegramForbiddenError:
            logger.warning(f"Пользователь {chat_id} заблокировал бота или ещё не нажал /start")
            return
        except TelegramBadRequest as e:
            if "chat not found" in str(e).lower():
                logger.warning(f"Chat not found для {chat_id}. Возможно, пользователь ещё не запускал бота или указан неверный ID.")
            else:
                logger.warning(f"TelegramBadRequest для {chat_id}: {e}")
            return
        except TelegramRetryAfter as e:
            # Telegram просит подождать — ждём сколько сказано и пробуем снова
            logger.warning("Стартовое приветствие %s: flood-лимит, жду %s с", chat_id, e.retry_after)
            await asyncio.sleep(e.retry_after)
        except (TelegramNetworkError, TelegramServerError) as e:
            if attempt < len(delays):
                logger.warning(
                    "Стартовое приветствие %s: нет связи с Telegram (%s), повтор через %s с",
                    chat_id, e, delays[attempt],
                )
            else:
                logger.error("Стартовое приветствие %s так и не отправлено: %s", chat_id, e)
        except Exception as e:
            logger.warning(f"Не удалось отправить стартовое приветствие пользователю {chat_id}: {e}")
            return


async def send_startup_message(bot: Bot):
    """
    Отправляет приветственное сообщение при обычном запуске бота.

    Рассылка идёт в фоне: если сразу после включения нет связи с Telegram,
    приветствие повторяется с паузами (STARTUP_RETRY_DELAYS) и не задерживает
    запуск polling'а.
    """
    for chat_id in ALLOWED_USERS:
        task = asyncio.create_task(_send_startup_to(bot, chat_id))
        _startup_tasks.add(task)
        task.add_done_callback(_startup_tasks.discard)


# ──────────────────────────────────────────────
# Рассылка прощания при остановке
# ──────────────────────────────────────────────
async def send_goodbye_message(bot: Bot):
    """
    Отправляет уведомление об остановке всем ALLOWED_USERS.
    Вызывается в finally при остановке polling'а.
    """
    text = "Я ушла. До завтра 🌙"

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="До завтра 🌙",
                    callback_data="goodbye_close"
                )
            ]
        ]
    )

    for chat_id in ALLOWED_USERS:
        try:
            await bot.send_message(
                chat_id,
                text,
                reply_markup=keyboard,
            )
            logger.info(f"Прощальное сообщение отправлено пользователю {chat_id}")
        except TelegramForbiddenError:
            logger.warning(
                f"Пользователь {chat_id} заблокировал бота или ещё не нажал /start"
            )
        except TelegramBadRequest as e:
            if "chat not found" in str(e).lower():
                logger.warning(
                    f"Chat not found для {chat_id}. "
                    f"Возможно, пользователь ещё не запускал бота или указан неверный ID."
                )
            else:
                logger.warning(f"TelegramBadRequest для {chat_id}: {e}")
        except Exception as e:
            logger.warning(
                f"Не удалось отправить прощальное сообщение пользователю {chat_id}: {e}"
            )


async def main():
    # ──────────────────────────────────────────
    # Создание бота с сессией, поддерживающей переключение прокси
    # ──────────────────────────────────────────
    bot = Bot(
        token=BOT_TOKEN,
        session=ProxySwitchableSession(),
        # Превью ссылок выключены во всех сообщениях бота по умолчанию
        default=DefaultBotProperties(link_preview_is_disabled=True),
    )
    dp = Dispatcher(storage=MemoryStorage())

    # ──────────────────────────────────────────
    # Восстановление прокси ДО любых сетевых запросов
    #
    # ВАЖНО: если --proxy1 задан явно, здесь НЕТ тихого отката на прямое
    # подключение ни при каких ошибках (сломанный импорт, пустая БД, мёртвый
    # прокси) — раньше именно такой откат маскировал ImportError и бот думал,
    # что работает через прокси, а на деле шёл напрямую. Раз человек явно
    # попросил прокси — либо он поднимается, либо бот падает с понятной
    # причиной, а не стартует в неожиданном для пользователя режиме.
    # ──────────────────────────────────────────
    try:
        from database.proxies import ensure_proxies_table
        await ensure_proxies_table()
    except Exception as e:
        logger.warning("Не удалось создать/проверить таблицу прокси: %s", e)

    if args.proxy1:
        try:
            from database.proxies import get_first_proxy
            from services.proxy_tools import build_proxy_url, check_proxy
        except ImportError as e:
            logger.critical(
                "❌ --proxy1: не удалось импортировать %s. Похоже, файл "
                "database/proxies.py на диске не соответствует ожидаемому "
                "(нет функции get_first_proxy) — бот НЕ будет молча запущен "
                "без прокси. Проверьте файл и запустите снова.", e,
            )
            sys.exit(1)

        logger.info("🔍 Флаг --proxy1: ищу первый прокси в БД...")
        first_proxy = await get_first_proxy()

        if not first_proxy:
            logger.critical(
                "❌ --proxy1: в БД нет ни одного прокси. Сначала добавьте: "
                "python3 bot.py --add-proxy=<url>"
            )
            sys.exit(1)

        logger.info("🔍 Проверяю первый прокси %s:%s...",
                   first_proxy["host"], first_proxy["port"])
        res = await check_proxy(build_proxy_url(first_proxy), timeout=8)

        if not res["ok"]:
            logger.critical(
                "❌ --proxy1: прокси %s:%s недоступен (%s). Бот НЕ будет "
                "запущен напрямую вместо него — исправьте прокси или "
                "запустите без --proxy1, если временно устраивает прямое "
                "подключение.", first_proxy["host"], first_proxy["port"],
                res.get("error"),
            )
            sys.exit(1)

        bot.session.proxy = build_proxy_url(first_proxy)
        logger.info("♻️ Бот поднят через первый прокси из БД %s:%s (%d мс)",
                   first_proxy["host"], first_proxy["port"], res.get("ms", 0))
    else:
        # Без флага - всегда прямое подключение (игнорируем БД)
        logger.info("🌐 Прокси не задан — старт через прямое подключение")

    # ──────────────────────────────────────────
    # Подключение middleware для ограничения доступа
    # ──────────────────────────────────────────
    dp.update.middleware(AccessMiddleware())
    # Чинит перезапись чужого меню живым обновлением карточки потока Playerok —
    # см. подробный разбор в самом файле middleware.
    dp.update.middleware(ViewStateCleanupMiddleware())

    dp.include_router(main_router)
    dp.include_router(goodbye_router)   # ← роутер для кнопки прощания

    await init_monitor(bot)
    # ──────────────────────────────────────────
    # Регистрация команд меню (выполняется при старте)
    # ──────────────────────────────────────────

    @dp.startup()
    async def set_commands(bot: Bot):
        commands = [
            BotCommand(command="start", description="Приветствие и меню"),
            BotCommand(command="help", description="Полная справка"),
            BotCommand(command="new", description="Еженедельное напоминание"),
            BotCommand(command="daily", description="Ежедневная задача"),
            BotCommand(command="morning", description="Задача на завтра"),
            BotCommand(command="monthly", description="Ежемесячное напоминание"),
            BotCommand(command="list", description="Список задач"),
            BotCommand(command="delete", description="Удалить задачу"),
            BotCommand(command="habits", description="Список привычек"),
            BotCommand(command="habit_new", description="Новая привычка"),
            BotCommand(command="idea", description="Сохранить идею"),
            BotCommand(command="find", description="Поиск по архиву"),
            BotCommand(command="stats", description="Статистика"),
            BotCommand(command="settings", description="Настройки"),
            BotCommand(command="setcity", description="Город для погоды"),
            BotCommand(command="settimezone", description="Часовой пояс"),
            BotCommand(command="digesttime", description="Время сводки"),
        ]

        # 1. Очищаем глобальные команды и глобальную кнопку меню
        try:
            await bot.delete_my_commands(scope=BotCommandScopeDefault())
            await bot.set_chat_menu_button(menu_button=MenuButtonCommands()) # Возвращаем глобальную кнопку как фоллбэк
            logger.info("Глобальные настройки очищены и сброшены 🧹")
        except Exception as e:
            logger.warning(f"⚠️ Не удалось очистить глобальные настройки: {e}")

        # 2. Устанавливаем команды и кнопку меню ТОЛЬКО для авторизованных пользователей
        for user_id in ALLOWED_USERS:
            try:
                await bot.set_my_commands(commands, scope=BotCommandScopeChat(chat_id=user_id))
                await bot.set_chat_menu_button(
                    chat_id=user_id,
                    menu_button=MenuButtonCommands()
                )
                logger.info(f"Команды и кнопка 'Меню' установлены для пользователя {user_id} ✅")
            except Exception as e:
                logger.warning(f"⚠️ Не удалось настроить пользователя {user_id}: {e}")

    # ──────────────────────────────────────────
    # Глобальный обработчик ошибок
    # ИСПРАВЛЕНО: теперь отвечает и на ошибки от inline-кнопок
    # (callback_query), где event.update.message == None.
    # ──────────────────────────────────────────
    @dp.errors
    async def on_error(event: types.ErrorEvent, bot: Bot):
        # Игнорируем сетевые ошибки при выключении бота (Ctrl+C)
        if "Connector is closed" in str(event.exception):
            return

        if "message is not modified" in str(event.exception).lower():
            return

        logger.exception("Unhandled error in update: %s", event.exception)

        target_message = None
        if event.update is not None:
            if event.update.message is not None:
                target_message = event.update.message
            elif event.update.callback_query is not None:
                target_message = event.update.callback_query.message

        if target_message is not None:
            try:
                # Без ReplyKeyboardRemove, чтобы случайно не сносить
                # основную reply-клавиатуру меню при ошибке.
                await target_message.answer(
                    "⚠️ Произошла ошибка. Попробуй позже или /start."
                )
            except Exception as e:
                logger.error("Не удалось отправить сообщение об ошибке: %s", e)

    scheduler = ReminderScheduler(bot, default_timezone=DEFAULT_TIMEZONE)
    set_scheduler(scheduler)
    await scheduler.start()

    from handlers.start import register_start
    register_start(dp)

    # ──────────────────────────────────────────
    # Восстановление сервисных потоков (парсер и т.п.), переживших этот
    # рестарт бота — см. services/service_manager.py (recover) и
    # handlers/services_control.py (recover_services) для подробностей.
    # ──────────────────────────────────────────
    try:
        from handlers.services_control import recover_services
        await recover_services(bot)
    except Exception as e:
        logger.warning("Не удалось восстановить сервисные потоки после рестарта: %s", e)

    # Автотест API парсера (Настройки → ⏰ Автотест API): фоновый цикл раз в минуту
    # проверяет, не пора ли — см. services/auto_api_test.py.
    try:
        from services import auto_api_test
        auto_api_test.start_loop(bot)
    except Exception as e:
        logger.warning("Не удалось запустить автотест API: %s", e)

    # Скан правовых документов (главное меню парсера → 📜 Скан документов) — так же,
    # фоновый цикл раз в минуту, см. services/docs_scan.py.
    try:
        from services import docs_scan
        docs_scan.start_loop(bot)
    except Exception as e:
        logger.warning("Не удалось запустить скан документов: %s", e)

    logger.info("Бот запущен ✅")

    try:
        # ──────────────────────────────────────────
        # Приветствие при старте ИЛИ продолжение сообщения после update-перезапуска
        # ──────────────────────────────────────────
        try:
            marker_path = Path(__file__).resolve().parent / "restart_marker.json"
            if marker_path.exists():
                try:
                    data = json.loads(marker_path.read_text(encoding="utf-8"))
                    await bot.edit_message_text(
                        STARTUP_TEXT,
                        chat_id=data["chat_id"],
                        message_id=data["message_id"],
                        reply_markup=STARTUP_KEYBOARD,
                    )
                    logger.info("Перезапуск после обновления: сообщение отредактировано на месте")
                except Exception as e:
                    logger.warning("Не удалось отредактировать сообщение после обновления: %s", e)
                    await send_startup_message(bot)
                finally:
                    marker_path.unlink(missing_ok=True)
            else:
                await send_startup_message(bot)
        except (asyncio.CancelledError, KeyboardInterrupt):
            raise  # Ctrl+C — уходим во внешний finally
        except Exception as e:
            logger.error(f"Ошибка стартовой рассылки: {e}")

        await dp.start_polling(bot)
    except (asyncio.CancelledError, KeyboardInterrupt):
        logger.info("Получен сигнал остановки — завершаюсь корректно")
    except Exception as e:
        logger.exception("Критическая ошибка в main(): %s", e)
    finally:
        # Прощание и очистка — ТЕПЕРЬ при любой остановке, в любой фазе
        for task in list(_startup_tasks):
            task.cancel()  # недоотправленное приветствие больше не нужно
        try:
            await send_goodbye_message(bot)
        except Exception as e:
            logger.error(f"Ошибка прощальной рассылки: %s", e)

        await scheduler.stop()
        await bot.session.close()
        logger.info("Бот остановлен")


if __name__ == "__main__":
    if args.update:
        # --update идёт первым при любой комбинации флагов: код должен
        # обновиться ДО того, как что-либо ещё (--proxy1, --add-proxy)
        # начнёт работать со свежими файлами.
        rc = handle_update_flag()
        if rc != 0:
            sys.exit(rc)

        # Перечитать файлы с диска в уже запущенном интерпретаторе нельзя
        # надёжно (модули импортируются один раз) — поэтому перезапускаем
        # процесс целиком тем же интерпретатором, передавая дальше все
        # остальные флаги, кроме --update (иначе зациклимся).
        remaining_argv = [a for a in sys.argv[1:] if a != "--update"]
        logger.info(
            "🔁 Перезапуск на обновлённом коде%s...",
            f" (флаги: {' '.join(remaining_argv)})" if remaining_argv else "",
        )
        os.execv(sys.executable, [sys.executable, os.path.abspath(__file__)] + remaining_argv)
        # os.execv не возвращается при успехе — код ниже уже не выполнится

    if args.add_proxy:
        # Самостоятельная команда: только запись в БД, бот не запускается.
        sys.exit(asyncio.run(handle_add_proxy_flag(args.add_proxy)))

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        # Ctrl+C уже обработан внутри main — здесь просто гасим traceback
        pass