"""Хранилище: список наблюдения + флаг включения мониторинга.

Использует ту же БД, что и остальной бот (DB_PATH из .env).
"""
import os
import time

import aiosqlite

DB_PATH = os.getenv("DB_PATH", "bot.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS watched_users (
    user_id          INTEGER PRIMARY KEY,
    username         TEXT,
    first_name       TEXT,
    last_name        TEXT,
    was_online       INTEGER DEFAULT 0,
    last_notified_ts INTEGER DEFAULT 0,
    added_at         INTEGER
);

CREATE TABLE IF NOT EXISTS monitor_state (
    id        INTEGER PRIMARY KEY CHECK (id = 1),
    enabled   INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER
);

INSERT OR IGNORE INTO monitor_state (id, enabled, updated_at) VALUES (1, 0, 0);
"""


async def ensure_schema():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(SCHEMA)
        await db.commit()


# ── Список наблюдения ──────────────────────────────────────────────────

async def add_watched(user_id, username=None, first_name=None, last_name=None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR IGNORE INTO watched_users "
            "(user_id, username, first_name, last_name, added_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (user_id, username, first_name, last_name, int(time.time())),
        )
        await db.commit()


async def remove_watched(user_id):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "DELETE FROM watched_users WHERE user_id = ?", (user_id,)
        )
        await db.commit()


async def get_all_watched():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM watched_users ORDER BY added_at"
        ) as cur:
            return [dict(r) async for r in cur]


async def update_status(
    user_id, was_online, first_name=None, last_name=None, username=None
):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE watched_users SET was_online = ?, "
            "first_name = COALESCE(?, first_name), "
            "last_name  = COALESCE(?, last_name), "
            "username   = COALESCE(?, username) "
            "WHERE user_id = ?",
            (int(was_online), first_name, last_name, username, user_id),
        )
        await db.commit()


async def mark_notified(user_id):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE watched_users SET last_notified_ts = ? WHERE user_id = ?",
            (int(time.time()), user_id),
        )
        await db.commit()


# ── Флаг включения мониторинга ─────────────────────────────────────────

async def is_monitoring_enabled() -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT enabled FROM monitor_state WHERE id = 1"
        ) as cur:
            row = await cur.fetchone()
            return bool(row and row[0])


async def set_monitoring_enabled(enabled: bool):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE monitor_state SET enabled = ?, updated_at = ? WHERE id = 1",
            (1 if enabled else 0, int(time.time())),
        )
        await db.commit()
