# Telegram Personal Organizer Bot

Личный органайзер в Telegram: задачи, привычки, архив.

## Структура проекта

```
reminder_bot/
├── bot.py                     ← точка входа
├── config.py                  ← настройки (токен, часовой пояс)
├── requirements.txt
│
├── database/
│   ├── connection.py          ← подключение к БД, миграции, бэкапы
│   ├── migrations/            ← SQL-файлы миграций (001_, 002_, ...)
│   ├── tasks.py               ← CRUD для задач
│   ├── schedules.py           ← CRUD для расписаний
│   ├── habits.py              ← CRUD для привычек
│   └── archive.py             ← CRUD для архива
│
├── handlers/
│   ├── __init__.py            ← собирает все роутеры
│   ├── start.py               ← /start, /help
│   ├── weekly.py              ← /new (еженедельные)
│   ├── monthly.py             ← /monthly
│   ├── daily.py               ← /daily, /morning
│   ├── list_tasks.py          ← /list, /delete
│   ├── snooze.py              ← inline-кнопки (✅⏰❌)
│   ├── habits.py              ← /habits, /habit_new
│   ├── archive.py             ← /idea, /find, заметки и вложения
│   └── stats.py               ← /stats
│
├── scheduler/
│   ├── engine.py              ← планировщик APScheduler
│   ├── triggers.py            ← фабрика триггеров
│   └── sender.py              ← отправка с inline-кнопками
│
└── backups/                   ← автоматические резервные копии БД
```

## Установка и запуск

```bash
pip install -r requirements.txt
```

Укажи токен бота в `config.py` или через переменную окружения:

```bash
export BOT_TOKEN="твой_токен"
python bot.py
```

## Команды бота

| Команда | Описание |
|---|---|
| /new | Еженедельное напоминание |
| /daily | Ежедневная задача |
| /morning | Разовая задача на завтра утром |
| /monthly | Ежемесячное напоминание |
| /list | Список задач (с фильтрами) |
| /delete `<id>` | Удалить задачу |
| /habits | Список привычек |
| /habit_new | Создать привычку |
| /delete_habit `<id>` | Удалить привычку |
| /idea | Новая заметка: текст (с оформлением), вложение, название, теги |
| /find `<запрос>` | Поиск по архиву |
| /stats | Статистика и streak'и |

## Система миграций

Каждое изменение схемы БД — отдельный файл в `database/migrations/`.  
При старте бота миграции применяются автоматически.  
Перед каждой новой миграцией создаётся резервная копия в `backups/`.

Чтобы добавить новую колонку — создай файл `004_название.sql`:
```sql
ALTER TABLE tasks ADD COLUMN новая_колонка TEXT;
INSERT OR IGNORE INTO schema_version VALUES (4);
```

## Резервные копии

- `backups/pre_migration_*.db` — создаётся перед каждой миграцией
- `backups/daily_YYYY-MM-DD.db` — создаётся каждую ночь в 03:00
- Хранятся последние 30 ночных копий

## Обновление сервисов из git (кнопка «🔄 Обновить»)

Главное меню → Работа с данными → <сервис> → ⚙️ Настройки → 🔄 Обновить.

1. Шиноа делает `git fetch` в папке сервиса (`PLAYEROK_CWD` и т.п. из `.env`) и показывает
   текущую версию и входящие коммиты. Ничего не меняет, пока не нажата «✅ Обновить».
2. «✅ Обновить» — `git merge --ff-only` на upstream ветки; если изменился `requirements.txt` —
   `pip install -r` в venv сервиса (`PLAYEROK_PYTHON`); если в репозитории есть `tests/` —
   прогон тестов. Тесты или pip упали → автоматический откат на прежний коммит.
3. Не обновляет, если в папке сервиса есть несохранённые правки или локальные коммиты,
   которых нет на сервере (их сначала нужно запушить).

Уже запущенные потоки дорабатывают на прежней версии, новая — у потоков, запущенных после.
Логика — `services/service_updater.py`, общая для всех сервисов.

Что нужно один раз на каждой машине (VM, Mac):
- папка сервиса — `git clone` репозитория, ветка с upstream (`git branch -vv` показывает `[origin/main]`);
- доступ на чтение без пароля: для приватного репозитория на GitHub — deploy key только на чтение
  (Settings → Deploy keys) и `git remote set-url origin git@github.com:<owner>/<repo>.git`.
  Источник обновлений — это `origin` рабочей копии; сменить его (например, на Forgejo) —
  `git remote set-url origin …`, в Шиноа ничего менять не нужно.
