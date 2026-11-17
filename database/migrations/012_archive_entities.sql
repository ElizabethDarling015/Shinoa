-- Оформление текста заметок архива (жирный, код, ссылки...) — список
-- MessageEntity в JSON. NULL — у старых заметок и у текста без оформления.
ALTER TABLE archive_items ADD COLUMN entities TEXT;

-- Постраничный список заметок: WHERE chat_id = ? AND is_deleted = 0 ORDER BY id DESC
CREATE INDEX IF NOT EXISTS idx_archive_items_chat ON archive_items (chat_id, is_deleted, id);

INSERT OR IGNORE INTO schema_version (version) VALUES (12);
