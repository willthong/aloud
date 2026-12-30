"""Shared test scaffolding: a fake OpenRouter transport and an app harness.

The app is faked at the httpx transport layer, so every client the app builds
(sync or async, however it constructs it) talks to the test's ``MockTransport``.
Tests provide only the handler that models OpenRouter for their seam.
"""

import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient


class TransportInjector:
    """Redirect every httpx client constructed after ``install`` to a mock."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._monkeypatch = monkeypatch

    def install(self, handler: Callable[[httpx.Request], httpx.Response]) -> httpx.MockTransport:
        transport = httpx.MockTransport(handler)
        real_client_init = httpx.Client.__init__
        real_async_client_init = httpx.AsyncClient.__init__

        def client_init(self, *args, **kwargs):
            kwargs.setdefault("transport", transport)
            real_client_init(self, *args, **kwargs)

        def async_client_init(self, *args, **kwargs):
            kwargs.setdefault("transport", transport)
            real_async_client_init(self, *args, **kwargs)

        self._monkeypatch.setattr(httpx.Client, "__init__", client_init)
        self._monkeypatch.setattr(httpx.AsyncClient, "__init__", async_client_init)
        return transport


@pytest.fixture
def transport_injector(monkeypatch: pytest.MonkeyPatch) -> TransportInjector:
    return TransportInjector(monkeypatch)


class AppHarness:
    """A started app against a throwaway data dir, plus the fake upstream."""

    def __init__(self, client: TestClient, data_dir: Path, upstream: Any) -> None:
        self.client = client
        self.data_dir = data_dir
        self.upstream = upstream

    def save_config(self, **values: Any) -> None:
        response = self.client.post("/api/config", json=values)
        assert response.status_code == 200

    def _query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        # A fresh connection reads what actually landed in the tmp database.
        with sqlite3.connect(self.data_dir / "aloud.db") as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def readings(self) -> list[dict[str, Any]]:
        return self._query(
            "SELECT id, text, model, voice, audio_path, generation_id, status, created_at "
            "FROM readings ORDER BY rowid"
        )

    def cost_events(self) -> list[dict[str, Any]]:
        return self._query(
            "SELECT id, reading_id, model, amount, chars, generation_id, created_at "
            "FROM cost_events ORDER BY rowid"
        )

    def resolve(self, recorded_path: str) -> Path:
        path = Path(recorded_path)
        return path if path.is_absolute() else self.data_dir / path
