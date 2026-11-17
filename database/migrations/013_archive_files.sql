-- Несколько файлов в одной заметке архива (альбомы, добавление при
-- редактировании). archive_items.file_id больше не используется — существующие
-- вложения переносятся сюда.
CREATE TABLE IF NOT EXISTS archive_files (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id     INTEGER NOT NULL REFERENCES archive_items (id),
    type        TEXT    NOT NULL,
    file_id     TEXT    NOT NULL,
    created_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_archive_files_item ON archive_files (item_id, id);

INSERT INTO archive_files (item_id, type, file_id, created_at)
SELECT id, type, file_id, created_at
FROM archive_items
WHERE file_id IS NOT NULL AND file_id != '';

UPDATE archive_items SET file_id = NULL WHERE file_id IS NOT NULL;

INSERT OR IGNORE INTO schema_version (version) VALUES (13);
