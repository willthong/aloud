"""Seams: GET /healthz, and the numbered-migration runner.

Covered behaviour (SPEC.md + ticket 1):

- The FastAPI app exposed by the ``aloud`` package answers ``GET /healthz``
  with 200 after startup (startup being where migrations run).
- ``aloud.migrations.apply_migrations(db_path, migrations_dir)`` applies every
  ``*.sql`` file in ``migrations_dir`` in numeric-prefix order against the
  SQLite database at ``db_path``, and records how far it got in
  ``PRAGMA user_version`` so a second run is a no-op.

The migration fixture is deliberately tiny and local: ``0002`` inserts into the
table ``0001`` creates, so the insert fails unless the files are applied in
order. Nothing here reads the real ``migrations/`` directory.
"""

import sqlite3

from fastapi.testclient import TestClient


def test_healthz_returns_200(tmp_path, monkeypatch):
    monkeypatch.setenv("ALOUD_DATA_DIR", str(tmp_path))

    from aloud.app import app

    with TestClient(app) as client:
        response = client.get("/healthz")

    assert response.status_code == 200


def test_apply_migrations_runs_numbered_migrations_in_order(tmp_path):
    from aloud.migrations import apply_migrations

    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    (migrations_dir / "0001_create_items.sql").write_text(
        "CREATE TABLE items (id INTEGER PRIMARY KEY);\n"
    )
    (migrations_dir / "0002_seed_items.sql").write_text("INSERT INTO items (id) VALUES (1);\n")

    db_path = tmp_path / "aloud.db"

    apply_migrations(db_path, migrations_dir)
    apply_migrations(db_path, migrations_dir)  # user_version already at 2: no-op

    with sqlite3.connect(db_path) as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        ids = [row[0] for row in db.execute("SELECT id FROM items")]

    assert version == 2
    assert ids == [1]
