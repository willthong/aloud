import sqlite3
from pathlib import Path


def _version(path: Path) -> int:
    return int(path.name.split("_", 1)[0])


def apply_migrations(db_path: Path, migrations_dir: Path) -> None:
    migrations = sorted(Path(migrations_dir).glob("*.sql"), key=_version)

    with sqlite3.connect(db_path) as db:
        row = db.execute("PRAGMA user_version").fetchone()
        current = int(row[0]) if row else 0

        for path in migrations:
            version = _version(path)
            if version <= current:
                continue
            db.executescript(path.read_text())
            db.execute(f"PRAGMA user_version = {version}")
            current = version
