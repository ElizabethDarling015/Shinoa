"""
Фабрика триггеров APScheduler для каждого типа задачи.
"""

import pytz
from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from datetime import datetime, timedelta, time as dtime


def make_trigger(schedule: dict, timezone: str = "Europe/Moscow"):
    """
    Создаёт нужный триггер в зависимости от типа задачи.

    schedule содержит: task_type, time, days_of_week, day_of_month,
                       month, interval_days, one_shot
    """
    tz = pytz.timezone(timezone)
    time_str = schedule["time"]  # "HH:MM"
    hour, minute = map(int, time_str.split(":"))
    task_type = schedule.get("task_type") or schedule.get("type", "weekly")

    if task_type == "weekly":
        # days_of_week: "0,2,4" (Пн=0, Вс=6) → APScheduler "mon,wed,fri"
        ap_days = _convert_days(schedule.get("days_of_week"))
        return CronTrigger(
            day_of_week=ap_days or "*",
            hour=hour, minute=minute,
            timezone=tz,
        )

    elif task_type == "daily":
        return CronTrigger(hour=hour, minute=minute, timezone=tz)

    elif task_type == "workdays":
        return CronTrigger(
            day_of_week="mon-fri",
            hour=hour, minute=minute,
            timezone=tz,
        )

    elif task_type == "monthly_day":
        # Каждый месяц в day_of_month-е число (в коротких месяцах — в последний день)
        day = int(schedule.get("day_of_month") or 1)
        return _day_of_month_trigger(day, range(1, 13), hour, minute, tz)

    elif task_type == "monthly_date":
        # Раз в год: конкретный день + месяц (29.02 в обычный год — 28.02)
        day = int(schedule.get("day_of_month") or 1)
        month = int(schedule.get("month") or 1)
        return _day_of_month_trigger(day, [month], hour, minute, tz)

    elif task_type == "morning":
        # Одноразовое: на следующий день ПОСЛЕ СОЗДАНИЯ задачи в заданное время.
        # Раньше дата считалась от «сейчас», и после перезапуска бота задача
        # «на завтра» молча уезжала ещё на день вперёд.
        # Новые задачи «на день» хранят конкретный день в due_date
        # (кнопки «Сегодня»/«Завтра»); у старых он = дата создания + 1.
        fire_date = None
        if schedule.get("task_due_date"):
            try:
                fire_date = datetime.strptime(str(schedule["task_due_date"])[:10], "%Y-%m-%d").date()
            except ValueError:
                fire_date = None
        if fire_date is None:
            base_date = _local_date_from_utc(schedule.get("task_created_at"), tz)
            if base_date is None:
                base_date = datetime.now(tz).date()  # только что созданная задача
            fire_date = base_date + timedelta(days=1)
        fire_at = tz.localize(datetime.combine(fire_date, dtime(hour, minute)))
        return DateTrigger(run_date=fire_at, timezone=tz)

    elif task_type == "interval":
        days = schedule.get("interval_days", 1)
        return IntervalTrigger(days=days, timezone=tz)

    # Fallback — каждый день
    return CronTrigger(hour=hour, minute=minute, timezone=tz)


# Минимальное число дней в месяце (февраль — 28: високосный год учитывает day="last")
MIN_DAYS_IN_MONTH = {1: 31, 2: 28, 3: 31, 4: 30, 5: 31, 6: 30,
                     7: 31, 8: 31, 9: 30, 10: 31, 11: 30, 12: 31}


def _day_of_month_trigger(day: int, months, hour: int, minute: int, tz):
    """
    Триггер «day-го числа указанных месяцев», а там, где такого числа нет, —
    в последний день месяца. Ровно одно срабатывание в каждый месяц из months.

    Пример: 31-е → 31.01, 28/29.02, 31.03, 30.04 …; 29.02 → 29.02 в високосный
    год и 28.02 в обычный.
    """
    months = list(months)
    full = [m for m in months if MIN_DAYS_IN_MONTH[m] >= day]
    short = [m for m in months if MIN_DAYS_IN_MONTH[m] < day]

    def cron(month_list, day_expr):
        return CronTrigger(
            month=",".join(str(m) for m in month_list),
            day=day_expr, hour=hour, minute=minute, timezone=tz,
        )

    triggers = []
    if full:
        triggers.append(cron(full, day))
    if short:
        triggers.append(cron(short, "last"))
    return triggers[0] if len(triggers) == 1 else OrTrigger(triggers)


def effective_day(year: int, month: int, day: int) -> int:
    """Число, на которое реально придётся напоминание в этом месяце (не больше последнего дня)."""
    import calendar
    return min(day, calendar.monthrange(year, month)[1])


def max_day_in_month(month: int) -> int:
    """Наибольшее допустимое число месяца при вводе даты (февраль — 29)."""
    return 29 if month == 2 else MIN_DAYS_IN_MONTH[month]


def _convert_days(days_str: str | None) -> str | None:
    """
    Конвертирует "0,2,4" (числа 0=Пн…6=Вс) в формат APScheduler "mon,wed,fri".
    """
    if not days_str:
        return None
    ap_map = {0: "mon", 1: "tue", 2: "wed", 3: "thu", 4: "fri", 5: "sat", 6: "sun"}
    try:
        nums = [int(x.strip()) for x in days_str.split(",")]
        return ",".join(ap_map[n] for n in nums if n in ap_map)
    except (ValueError, KeyError):
        return days_str


def _local_date_from_utc(created_at: str | None, tz):
    """'YYYY-MM-DD HH:MM:SS' в UTC (как пишет SQLite datetime('now')) → локальная дата."""
    if not created_at:
        return None
    try:
        dt = datetime.strptime(str(created_at)[:19], "%Y-%m-%d %H:%M:%S")
        return pytz.UTC.localize(dt).astimezone(tz).date()
    except ValueError:
        return None
