CREATE TABLE readings (
    id TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    model TEXT NOT NULL,
    voice TEXT,
    audio_path TEXT NOT NULL,
    generation_id TEXT,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);
