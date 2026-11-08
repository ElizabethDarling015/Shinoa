-- Отметка о просрочке в архиве выполненных задач.
-- due_date — день, на который была запланирована задача (локальная дата 'YYYY-MM-DD').
-- overdue_days — на сколько дней позже этого дня задача отмечена выполненной (0 — вовремя).
ALTER TABLE completed_tasks ADD COLUMN due_date TEXT;
ALTER TABLE completed_tasks ADD COLUMN overdue_days INTEGER NOT NULL DEFAULT 0;

INSERT OR IGNORE INTO schema_version (version) VALUES (11);
