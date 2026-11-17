"""
CRUD для личного архива (заметки, идеи, фото, видео, голосовые, документы).
"""

import json
from database.connection import get_db

ARCHIVE_TYPES = [
    "idea", "note", "voice", "photo", "document",
    "video", "audio", "video_note", "animation",
]

_COLUMNS = "id, type, title, text, entities, file_id, tags, created_at"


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
) -> int:
    """
    Сохраняет новый элемент в архив.
    entities — JSON-строка оформления текста (services.archive_format.entities_to_json).
    """
    tags_json = json.dumps(tags or [], ensure_ascii=False)
    async with get_db() as db:
        cursor = await db.execute(
            """
            INSERT INTO archive_items (chat_id, type, title, text, entities, file_id, tags)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (chat_id, item_type, title, text, entities, file_id, tags_json),
        )
        await db.commit()
        return cursor.lastrowid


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
    """Одна конкретная заметка по ID"""
    sql = f"""
        SELECT {_COLUMNS}
        FROM archive_items
        WHERE id = ? AND chat_id = ? AND is_deleted = 0
    """
    async with get_db() as db:
        async with db.execute(sql, (item_id, chat_id)) as cur:
            row = await cur.fetchone()
    return _row_to_item(row) if row else None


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


async def delete_item(item_id: int, chat_id: int) -> bool:
    """Мягкое удаление элемента (помечает как is_deleted = 1)"""
    async with get_db() as db:
        cur = await db.execute(
            "UPDATE archive_items SET is_deleted = 1 WHERE id = ? AND chat_id = ? AND is_deleted = 0",
            (item_id, chat_id),
        )
        await db.commit()
        return cur.rowcount > 0
