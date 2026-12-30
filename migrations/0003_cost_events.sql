CREATE TABLE cost_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reading_id TEXT,
    model TEXT NOT NULL,
    amount REAL NOT NULL,
    chars INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX cost_events_reading_id ON cost_events (reading_id);
