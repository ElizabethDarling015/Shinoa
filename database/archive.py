"""
CRUD для личного архива (заметки, идеи, фото, видео, голосовые, документы).
"""

import json
from database.connection import get_db

ARCHIVE_TYPES = [
    "idea", "note", "voice", "photo", "document",
    "video", "audio", "video_note", "animation",
]

_COLUMNS = "id, type, title, text, entities, tags, created_at"


def _row_to_item(row) -> dict:
    item = dict(row)
    # Теги хранятся JSON-строкой — превращаем обратно в список
    try:
        item["tags"] = json.loads(item["tags"]) if item.get("tags") else []
    except (json.JSONDecodeError, TypeError):
        item["tags"] = []
    return item


async def save_item(
    chat_id: int,
    item_type: str,
    title: str = None,
    text: str = None,
    file_id: str = None,
    tags: list = None,
    entities: str = None,
    files: list[dict] = None,
) -> int:
    """
    Сохраняет новый элемент в архив.
    entities — JSON-строка оформления текста (services.archive_format.entities_to_json).
    files — [{'type': 'photo', 'file_id': '...'}, ...] (по порядку).
    file_id — устаревший одиночный файл, добавляется в files.
    """
    files = list(files or [])
    if file_id:
        files.insert(0, {"type": item_type, "file_id": file_id})
    tags_json = json.dumps(tags or [], ensure_ascii=False)
    async with get_db() as db:
        cursor = await db.execute(
            """
            INSERT INTO archive_items (chat_id, type, title, text, entities, tags)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (chat_id, item_type, title, text, entities, tags_json),
        )
        item_id = cursor.lastrowid
        await db.executemany(
            "INSERT INTO archive_files (item_id, type, file_id) VALUES (?, ?, ?)",
            [(item_id, f["type"], f["file_id"]) for f in files],
        )
        await db.commit()
        return item_id


async def count_items(chat_id: int) -> int:
    async with get_db() as db:
        async with db.execute(
            "SELECT COUNT(*) FROM archive_items WHERE chat_id = ? AND is_deleted = 0",
            (chat_id,),
        ) as cur:
            row = await cur.fetchone()
    return row[0] if row else 0


async def get_items_page(chat_id: int, offset: int, limit: int) -> list[dict]:
    """Страница списка заметок (новые сверху)"""
    sql = f"""
        SELECT {_COLUMNS}
        FROM archive_items
        WHERE chat_id = ? AND is_deleted = 0
        ORDER BY id DESC
        LIMIT ? OFFSET ?
    """
    async with get_db() as db:
        async with db.execute(sql, (chat_id, limit, offset)) as cur:
            rows = await cur.fetchall()
    return [_row_to_item(r) for r in rows]


async def get_recent_items(chat_id: int, limit: int = 10) -> list[dict]:
    """Последние сохранённые элементы пользователя"""
    return await get_items_page(chat_id, 0, limit)


async def get_item_by_id(item_id: int, chat_id: int) -> dict | None:
    """Одна конкретная заметка по ID, вместе со списком файлов (item['files'])"""
    sql = f"""
        SELECT {_COLUMNS}
        FROM archive_items
        WHERE id = ? AND chat_id = ? AND is_deleted = 0
    """
    async with get_db() as db:
        async with db.execute(sql, (item_id, chat_id)) as cur:
            row = await cur.fetchone()
        if not row:
            return None
        item = _row_to_item(row)
        async with db.execute(
            "SELECT id, type, file_id FROM archive_files WHERE item_id = ? ORDER BY id",
            (item_id,),
        ) as cur:
            item["files"] = [dict(r) for r in await cur.fetchall()]
    return item


# ──────────────────────────────────────────────────────────
# Редактирование
# ──────────────────────────────────────────────────────────

_EDITABLE = {"title", "text", "entities", "tags"}


async def update_item(item_id: int, chat_id: int, **fields) -> bool:
    """Меняет title / text / entities / tags заметки (ID не меняется)."""
    fields = {k: v for k, v in fields.items() if k in _EDITABLE}
    if not fields:
        return False
    if "tags" in fields:
        fields["tags"] = json.dumps(fields["tags"] or [], ensure_ascii=False)
    sets = ", ".join(f"{k} = ?" for k in fields)
    async with get_db() as db:
        cur = await db.execute(
            f"UPDATE archive_items SET {sets} WHERE id = ? AND chat_id = ? AND is_deleted = 0",
            (*fields.values(), item_id, chat_id),
        )
        await db.commit()
        return cur.rowcount > 0


async def add_files(item_id: int, chat_id: int, files: list[dict]) -> int:
    """Добавляет файлы в заметку, возвращает сколько добавлено."""
    async with get_db() as db:
        async with db.execute(
            "SELECT 1 FROM archive_items WHERE id = ? AND chat_id = ? AND is_deleted = 0",
            (item_id, chat_id),
        ) as cur:
            if not await cur.fetchone():
                return 0
        await db.executemany(
            "INSERT INTO archive_files (item_id, type, file_id) VALUES (?, ?, ?)",
            [(item_id, f["type"], f["file_id"]) for f in files],
        )
        await _refresh_type(db, item_id)
        await db.commit()
    return len(files)


async def get_file(file_row_id: int, chat_id: int) -> dict | None:
    async with get_db() as db:
        async with db.execute(
            """
            SELECT f.id, f.item_id, f.type, f.file_id
            FROM archive_files f JOIN archive_items i ON i.id = f.item_id
            WHERE f.id = ? AND i.chat_id = ? AND i.is_deleted = 0
            """,
            (file_row_id, chat_id),
        ) as cur:
            row = await cur.fetchone()
    return dict(row) if row else None


async def delete_file(file_row_id: int, chat_id: int) -> dict | None:
    """
    Удаляет файл из заметки. Если в заметке после этого не осталось ни файлов,
    ни текста — удаляется и сама заметка (пустая заметка = нет заметки).
    → {'item_id': ..., 'item_deleted': bool} или None, если файла нет.
    """
    f = await get_file(file_row_id, chat_id)
    if not f:
        return None
    item_id = f["item_id"]
    async with get_db() as db:
        await db.execute("DELETE FROM archive_files WHERE id = ?", (file_row_id,))
        await _refresh_type(db, item_id)
        item_deleted = await _delete_if_empty(db, item_id)
        await db.commit()
    return {"item_id": item_id, "item_deleted": item_deleted}


async def _refresh_type(db, item_id: int) -> None:
    """Тип заметки = тип первого файла, без файлов — 'idea'."""
    async with db.execute(
        "SELECT type FROM archive_files WHERE item_id = ? ORDER BY id LIMIT 1", (item_id,)
    ) as cur:
        row = await cur.fetchone()
    await db.execute(
        "UPDATE archive_items SET type = ? WHERE id = ?",
        (row[0] if row else "idea", item_id),
    )


async def _delete_if_empty(db, item_id: int) -> bool:
    cur = await db.execute(
        """
        UPDATE archive_items SET is_deleted = 1
        WHERE id = ? AND is_deleted = 0
          AND (text IS NULL OR TRIM(text) = '')
          AND NOT EXISTS (SELECT 1 FROM archive_files WHERE item_id = ?)
        """,
        (item_id, item_id),
    )
    return cur.rowcount > 0


def _like_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def search_items(
    chat_id: int,
    query: str = None,
    tags: list = None,
    item_type: str = None,
    limit: int = 100,
) -> list[dict]:
    """
    Поиск по архиву. Текст ищется без учёта регистра (в т.ч. кириллица — через
    py_lower из database.connection), теги — прямо в SQL через json_each:
    подходит заметка, у которой есть хотя бы один из указанных тегов.
    """
    sql = f"SELECT {_COLUMNS} FROM archive_items WHERE chat_id = ? AND is_deleted = 0"
    params: list = [chat_id]

    if query:
        pattern = f"%{_like_escape(query.lower())}%"
        sql += (" AND (py_lower(title) LIKE ? ESCAPE '\\'"
                " OR py_lower(text) LIKE ? ESCAPE '\\')")
        params += [pattern, pattern]
    if tags:
        tags = [t.lower() for t in tags]
        placeholders = ", ".join("?" * len(tags))
        sql += (" AND EXISTS (SELECT 1 FROM json_each(archive_items.tags)"
                f" WHERE py_lower(json_each.value) IN ({placeholders}))")
        params += tags
    if item_type:
        sql += " AND type = ?"
        params.append(item_type)

    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)

    async with get_db() as db:
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
    return [_row_to_item(r) for r in rows]


def _search_where(chat_id: int, query: str | None, types: list | None,
                  tags: list | None, since: str | None) -> tuple[str, list]:
    where = "chat_id = ? AND is_deleted = 0"
    params: list = [chat_id]
    if query:
        pattern = f"%{_like_escape(query.lower())}%"
        where += (" AND (py_lower(title) LIKE ? ESCAPE '\\'"
                  " OR py_lower(text) LIKE ? ESCAPE '\\')")
        params += [pattern, pattern]
    if types:
        where += f" AND type IN ({', '.join('?' * len(types))})"
        params += list(types)
    if tags:
        tags = [t.lower() for t in tags]
        where += (" AND EXISTS (SELECT 1 FROM json_each(archive_items.tags)"
                  f" WHERE py_lower(json_each.value) IN ({', '.join('?' * len(tags))}))")
        params += tags
    if since:
        where += " AND created_at >= ?"
        params.append(since)
    return where, params


async def search_page(
    chat_id: int,
    query: str = None,
    types: list = None,
    tags: list = None,
    since: str = None,
    offset: int = 0,
    limit: int = 8,
) -> tuple[list[dict], int]:
    """
    Поиск с фильтрами, постранично. → (заметки страницы, всего найдено).
    query — в названии и тексте без учёта регистра; types — любой из типов;
    tags — любой из тегов; since — 'YYYY-MM-DD HH:MM:SS' в UTC (created_at >=).
    """
    where, params = _search_where(chat_id, query, types, tags, since)
    async with get_db() as db:
        async with db.execute(f"SELECT COUNT(*) FROM archive_items WHERE {where}", params) as cur:
            total = (await cur.fetchone())[0]
        async with db.execute(
            f"SELECT {_COLUMNS} FROM archive_items WHERE {where} ORDER BY id DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ) as cur:
            rows = await cur.fetchall()
    return [_row_to_item(r) for r in rows], total


async def get_tag_counts(chat_id: int) -> list[tuple[str, int]]:
    """Все теги пользователя со счётчиком заметок: [('vps', 5), ...], частые сверху."""
    sql = """
        SELECT json_each.value AS tag, COUNT(*) AS n
        FROM archive_items, json_each(archive_items.tags)
        WHERE archive_items.chat_id = ? AND archive_items.is_deleted = 0
        GROUP BY json_each.value
        ORDER BY n DESC, tag
    """
    async with get_db() as db:
        async with db.execute(sql, (chat_id,)) as cur:
            rows = await cur.fetchall()
    return [(r[0], r[1]) for r in rows]


async def delete_item(item_id: int, chat_id: int) -> bool:
    """Мягкое удаление элемента (помечает как is_deleted = 1)"""
    async with get_db() as db:
        cur = await db.execute(
            "UPDATE archive_items SET is_deleted = 1 WHERE id = ? AND chat_id = ? AND is_deleted = 0",
            (item_id, chat_id),
        )
        await db.commit()
        return cur.rowcount > 0
