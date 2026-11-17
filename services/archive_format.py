"""
Форматирование текста заметок архива: хранение, склейка и нарезка.

Telegram присылает текст отдельно от оформления: `text` + список `entities`
(«символы 10..50 — блок кода python», «5..8 — жирный»). Мы храним оба
(entities — JSON в archive_items.entities) и отдаём обратно через параметр
`entities` при отправке — без HTML, поэтому ни экранировать, ни бояться
символов `<`, `>`, `&` в коде не нужно.

Все смещения и длины в entities — в единицах UTF-16 (так считает Telegram):
обычная буква = 1, большинство эмодзи = 2. Лимит сообщения (4096) и подписи
(1024) считается так же — по видимому тексту после разбора оформления.
"""

import bisect
import json

from aiogram.types import MessageEntity

# Лимиты Telegram на видимый текст (в UTF-16)
MESSAGE_LIMIT = 4096
CAPTION_LIMIT = 1024
# Запас под погрешности (переносы, обрезка пробелов на стороне Telegram)
SAFETY_MARGIN = 32

# Только «оформление». Автоматические сущности (url, mention, hashtag, ...)
# клиент Telegram и так распознаёт сам, а custom_emoji бот без
# купленного имени отправлять не может — отправка упала бы с ошибкой.
KEPT_ENTITY_TYPES = {
    "bold", "italic", "underline", "strikethrough", "spoiler",
    "code", "pre", "text_link", "blockquote", "expandable_blockquote",
}


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _prefix_utf16(text: str) -> list[int]:
    """prefix[i] — смещение в UTF-16 перед i-м символом строки."""
    prefix = [0]
    for ch in text:
        prefix.append(prefix[-1] + (2 if ord(ch) > 0xFFFF else 1))
    return prefix


# ──────────────────────────────────────────────────────────
# Сериализация
# ──────────────────────────────────────────────────────────

def entities_to_json(entities: list | None) -> str | None:
    """MessageEntity / dict → JSON-строка для БД (только оформление)."""
    cleaned = []
    for e in entities or []:
        d = e.model_dump(exclude_none=True) if isinstance(e, MessageEntity) else dict(e)
        if d.get("type") not in KEPT_ENTITY_TYPES or d.get("length", 0) <= 0:
            continue
        d.pop("user", None)
        cleaned.append(d)
    return json.dumps(cleaned, ensure_ascii=False) if cleaned else None


def entities_from_json(raw: str | None) -> list[MessageEntity]:
    if not raw:
        return []
    try:
        return [MessageEntity(**d) for d in json.loads(raw)]
    except (ValueError, TypeError):
        return []


def entities_from_dicts(items: list[dict] | None) -> list[MessageEntity]:
    return [MessageEntity(**d) for d in items or []]


def entities_to_dicts(entities: list | None) -> list[dict]:
    raw = entities_to_json(entities)
    return json.loads(raw) if raw else []


# ──────────────────────────────────────────────────────────
# Склейка и сдвиг
# ──────────────────────────────────────────────────────────

def shift_entities(entities: list[MessageEntity], shift: int) -> list[MessageEntity]:
    return [e.model_copy(update={"offset": e.offset + shift}) for e in entities]


def join_pieces(pieces: list[tuple[str, list[MessageEntity]]],
                sep: str = "\n") -> tuple[str, list[MessageEntity]]:
    """Склеивает несколько кусков текста (с их оформлением) в один."""
    text = ""
    entities: list[MessageEntity] = []
    for piece_text, piece_entities in pieces:
        if not piece_text:
            continue
        if text:
            text += sep
        entities += shift_entities(piece_entities, utf16_len(text))
        text += piece_text
    return text, entities


def concat(head: tuple[str, list[MessageEntity]],
           tail: tuple[str, list[MessageEntity]]) -> tuple[str, list[MessageEntity]]:
    """Шапка + тело: тело дописывается вплотную, его оформление сдвигается."""
    head_text, head_entities = head
    tail_text, tail_entities = tail
    return (head_text + tail_text,
            list(head_entities) + shift_entities(tail_entities, utf16_len(head_text)))


# ──────────────────────────────────────────────────────────
# Нарезка на части
# ──────────────────────────────────────────────────────────

def _slice(text: str, entities: list[MessageEntity], prefix: list[int],
           start: int, end: int) -> tuple[str, list[MessageEntity]]:
    """Кусок text[start:end] (индексы символов) с обрезанным под него оформлением."""
    a, b = prefix[start], prefix[end]
    out = []
    for e in entities:
        s = max(e.offset, a)
        f = min(e.offset + e.length, b)
        if f > s:
            out.append(e.model_copy(update={"offset": s - a, "length": f - s}))
    return text[start:end], out


def split_text(text: str, entities: list[MessageEntity] | None,
               budget: int) -> list[tuple[str, list[MessageEntity]]]:
    """
    Делит текст на части не длиннее budget (UTF-16). Режет по переносу строки,
    если его нет — по пробелу, в крайнем случае — посреди слова. Символ, по
    которому резали, выбрасывается. Оформление (в т.ч. блок кода) обрезается
    по границе части: блок кода закрывается в одной части и продолжается в
    следующей.
    """
    entities = list(entities or [])
    budget = max(budget, 1)
    if not text:
        return [("", [])]

    prefix = _prefix_utf16(text)
    n = len(text)
    parts = []
    start = 0
    while start < n:
        limit_u16 = prefix[start] + budget
        if prefix[n] <= limit_u16:
            end, next_start = n, n
        else:
            # последний индекс символа, до которого влезаем в бюджет
            j = bisect.bisect_right(prefix, limit_u16) - 1
            j = max(j, start + 1)
            # Приоритет: перенос во второй половине → пробел во второй
            # половине → перенос где угодно → пробел где угодно → по живому
            half = start + (j - start) // 2
            nl = text.rfind("\n", start, j + 1)
            sp = text.rfind(" ", start, j + 1)
            if nl > half:
                k = nl
            elif sp > half:
                k = sp
            else:
                k = max(nl, sp)
            if k > start:
                end, next_start = k, k + 1
            else:
                end, next_start = j, j
        # хвостовые пробелы/переносы Telegram всё равно обрежет — убираем сами,
        # чтобы оформление не указывало за конец текста
        trimmed_end = end
        while trimmed_end > start and text[trimmed_end - 1].isspace():
            trimmed_end -= 1
        if trimmed_end > start:
            parts.append(_slice(text, entities, prefix, start, trimmed_end))
        start = next_start
    return parts or [("", [])]


def preview(text: str, entities: list[MessageEntity] | None,
            budget: int) -> tuple[str, list[MessageEntity]]:
    """Первая часть текста в пределах budget, с «…» если что-то отрезано."""
    parts = split_text(text, entities, budget)
    first_text, first_entities = parts[0]
    if len(parts) > 1:
        first_text += " …"
    return first_text, first_entities
