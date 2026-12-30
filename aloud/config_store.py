import os
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path


def data_dir() -> Path:
    return Path(os.environ.get("ALOUD_DATA_DIR", "./data"))


@contextmanager
def connect() -> Generator[sqlite3.Connection, None, None]:
    with sqlite3.connect(data_dir() / "aloud.db") as db:
        db.row_factory = sqlite3.Row
        yield db


def get_config() -> dict[str, str]:
    with connect() as db:
        return {str(key): str(value) for key, value in db.execute("SELECT key, value FROM config")}


def update_config(values: dict[str, str]) -> None:
    with connect() as db:
        db.executemany(
            "INSERT INTO config (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            values.items(),
        )
