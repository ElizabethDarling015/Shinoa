"""
Модуль мониторинга онлайна пользователей Telegram.

Экспортирует:
  - monitor_router  — aiogram-роутер с экраном «Наблюдение»
  - init_monitor()  — проверка сохранённой сессии при старте бота
  - stop_monitor()  — корректное отключение Telethon и трекера при остановке
"""
from .handlers import router as monitor_router


async def init_monitor(bot):
    """Вызывается в main() бота. НЕ запрашивает код авторизации —
    только проверяет, есть ли сохранённая валидная сессия Telethon.
    Если есть — запускает фоновый цикл мониторинга (если он был включён).
    Если нет — ничего не делает, ждёт авторизации через чат.
    """
    from .client import check_saved_session
    from .tracker import start_tracker_if_enabled

    client = await check_saved_session()
    if client is None:
        # Сессии нет — ждём, пока админ авторизуется через /mon → Подключить.
        return None
    await start_tracker_if_enabled(bot, client)
    return client


async def stop_monitor():
    """Вызывается при остановке бота. Отключает Telethon и цикл мониторинга."""
    from .tracker import stop_tracker
    from .client import stop_telethon_client
    await stop_tracker()
    await stop_telethon_client()


__all__ = ["monitor_router", "init_monitor", "stop_monitor"]
