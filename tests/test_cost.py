"""Seam: a completed generation is costed from OpenRouter's usage lookup.

Covered behaviour (SPEC.md "OpenRouter integration" and "API surface",
GLOSSARY "Cost event" and "Actual cost", ticket 5):

- Once the MP3 for a generation has finished streaming, the app looks up the
  generation's usage at ``GET /api/v1/generation?id=<X-Generation-Id>`` and
  writes one ``cost_events`` row carrying the model, the amount OpenRouter
  reports and the ``input_characters`` from that usage.
- ``GET /api/readings/{id}`` exposes that amount as ``cost`` — the actual cost,
  never an estimate. Before the lookup lands, ``cost`` is null.
- A lookup that fails (upstream 500 or a network error) never breaks the
  request whose audio already streamed, leaves that reading ``cost: null``,
  writes no cost event, and does not disturb other readings.

The lookup is exercised through the same httpx transport injection as
``tests/test_readings.py``, so the app's own client is redirected to the fake
OpenRouter however it builds it. Amount, characters and ids below are
literals from this file. ``chars`` is asserted against the database rather
than an endpoint because no cost-event API surface exists yet (SPEC only
exposes cost per reading and the monthly total); the ``cost_events`` table is
part of SPEC's data layout and so is a public artifact of this seam.

``INPUT_CHARACTERS`` deliberately differs from ``len(TEXT)``: characters must
be copied from OpenRouter's usage, not derived from the pasted text.
"""

import asyncio
import json
import logging
import sqlite3
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.conftest import AppHarness

API_KEY = "sk-or-v1-test-key-abcd"
MODEL_SLUG = "speechify/simba-3.5"
VOICE = "george"
GENERATION_ID = "gen-01JCOSTTRACKING00000000"
TEXT = "Hello from Aloud. Cost must come from OpenRouter, never from a guess."
SECOND_TEXT = "A second reading still gets costed after a failed lookup."
ACTUAL_COST = 0.000412
INPUT_CHARACTERS = 137
MP3_BYTES = b"ID3\x04\x00\x00\x00\x00\x00\x00" + bytes(range(64)) + b"\xff\xfb\x90\x00tail"

CATALOG = {
    "data": [
        {
            "id": MODEL_SLUG,
            "name": "Speechify Simba 3.5",
            "output_modalities": [
                {"type": "speech", "supported_parameters": {"voice": {"values": [VOICE, "oliver"]}}}
            ],
        }
    ]
}

USAGE = {
    "data": {
        "id": GENERATION_ID,
        "model": MODEL_SLUG,
        "cost": ACTUAL_COST,
        "input_characters": INPUT_CHARACTERS,
    }
}


class _Upstream:
    """The fake OpenRouter: speech, catalog, and the generation usage lookup."""

    def __init__(self) -> None:
        self.speech_requests: list[dict[str, object]] = []
        self.generation_requests: list[httpx.Request] = []
        self.generation_failure: int | Exception | None = None
        self.generation_usage_payload: dict[str, Any] = USAGE
        self.generation_404_count = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host != "openrouter.ai":
            return httpx.Response(404, json={"error": {"message": "unexpected host"}})
        if request.method == "GET" and request.url.path in (
            "/api/v1/models",
            "/api/v1/audio/speech/models",
        ):
            return httpx.Response(200, json=CATALOG)
        if request.method == "POST" and request.url.path == "/api/v1/audio/speech":
            self.speech_requests.append(json.loads(request.content))
            return httpx.Response(
                200,
                headers={"X-Generation-Id": GENERATION_ID, "Content-Type": "audio/mpeg"},
                content=MP3_BYTES,
            )
        if request.method == "GET" and request.url.path == "/api/v1/generation":
            self.generation_requests.append(request)
            if self.generation_404_count > 0:
                self.generation_404_count -= 1
                return httpx.Response(
                    404, json={"error": {"code": 404, "message": "Generation not found"}}
                )
            if isinstance(self.generation_failure, Exception):
                raise self.generation_failure
            if self.generation_failure is not None:
                return httpx.Response(
                    int(self.generation_failure),
                    json={"error": {"code": int(self.generation_failure), "message": "boom"}},
                )
            return httpx.Response(200, json=self.generation_usage_payload)
        return httpx.Response(404, json={"error": {"message": "not mocked"}})


class _App(AppHarness):
    """The shared harness plus the fixed generation call this seam uses."""

    def generate(self, text: str) -> httpx.Response:
        return self.client.post(
            "/api/readings", json={"text": text, "model": MODEL_SLUG, "voice": VOICE}
        )


@pytest.fixture
def app(tmp_path, monkeypatch, transport_injector):
    monkeypatch.setenv("ALOUD_DATA_DIR", str(tmp_path))
    upstream = _Upstream()
    transport_injector.install(upstream.handle)

    from aloud.app import app as fastapi_app

    with TestClient(fastapi_app) as client:
        yield _App(client, tmp_path, upstream)


def test_a_completed_generation_is_costed_from_openrouters_usage(app):
    app.save_config(key=API_KEY, model=MODEL_SLUG, voice=VOICE)

    with app.client.stream(
        "POST", "/api/readings", json={"text": TEXT, "model": MODEL_SLUG, "voice": VOICE}
    ) as response:
        assert response.status_code == 200
        assert b"".join(response.iter_bytes()) == MP3_BYTES

    # The usage lookup is the generation SPEC points at, for the id the speech
    # response handed back, authorised with the configured key.
    assert len(app.upstream.generation_requests) == 1
    lookup = app.upstream.generation_requests[0]
    assert lookup.url.path == "/api/v1/generation"
    assert lookup.url.params["id"] == GENERATION_ID
    assert lookup.headers["authorization"] == f"Bearer {API_KEY}"

    # One cost event, matching what OpenRouter reported for that generation.
    [reading] = app.readings()
    [event] = app.cost_events()
    assert event["reading_id"] == reading["id"]
    assert event["model"] == MODEL_SLUG
    assert event["amount"] == ACTUAL_COST
    assert event["chars"] == INPUT_CHARACTERS
    assert event["generation_id"] == GENERATION_ID
    assert isinstance(event["created_at"], str) and event["created_at"]
    assert event["id"] is not None

    # The reading detail is the seam that shows the actual cost.
    detail = app.client.get(f"/api/readings/{reading['id']}")
    assert detail.status_code == 200
    assert detail.json()["cost"] == ACTUAL_COST


@pytest.mark.parametrize("failure", [500, httpx.ConnectError("connection refused")])
def test_a_failed_lookup_leaves_the_streamed_reading_costless_and_isolated(app, failure):
    app.save_config(key=API_KEY, model=MODEL_SLUG, voice=VOICE)
    app.upstream.generation_failure = failure

    # The audio request already streamed; a failed cost lookup must not undo it.
    with app.client.stream(
        "POST", "/api/readings", json={"text": TEXT, "model": MODEL_SLUG, "voice": VOICE}
    ) as response:
        assert response.status_code == 200
        assert b"".join(response.iter_bytes()) == MP3_BYTES

    assert len(app.upstream.generation_requests) == 1
    assert app.cost_events() == []

    [first] = app.readings()
    assert first["status"] == "complete"
    detail = app.client.get(f"/api/readings/{first['id']}")
    assert detail.status_code == 200
    assert detail.json()["cost"] is None

    # A later reading still gets costed: the failure was contained.
    app.upstream.generation_failure = None
    second = app.generate(SECOND_TEXT)
    assert second.status_code == 200
    assert second.content == MP3_BYTES
    assert len(app.upstream.generation_requests) == 2

    first_id, second_id = (row["id"] for row in app.readings())
    assert app.client.get(f"/api/readings/{first_id}").json()["cost"] is None
    assert app.client.get(f"/api/readings/{second_id}").json()["cost"] == ACTUAL_COST

    [event] = app.cost_events()
    assert event["reading_id"] == second_id
    assert event["amount"] == ACTUAL_COST


def test_characters_come_from_usage_not_from_the_pasted_text(app):
    assert len(TEXT) != INPUT_CHARACTERS  # the two can never be confused
    app.save_config(key=API_KEY, model=MODEL_SLUG, voice=VOICE)

    response = app.generate(TEXT)
    assert response.status_code == 200

    assert len(app.upstream.generation_requests) == 1
    [event] = app.cost_events()
    assert event["chars"] == INPUT_CHARACTERS
    assert event["chars"] != len(TEXT)

    [reading] = app.readings()
    assert app.client.get(f"/api/readings/{reading['id']}").json()["cost"] == ACTUAL_COST


class _CancelledDuringCostLookup:
    """Cancel the first usage lookup, as a client disconnect would."""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, *_args, **_kwargs) -> None:
        self.calls += 1
        if self.calls == 1:
            raise asyncio.CancelledError


def test_a_stream_cancelled_after_its_bytes_keeps_the_reading_and_audio(app, monkeypatch):
    app.save_config(key=API_KEY, model=MODEL_SLUG, voice=VOICE)
    cancelled_lookup = _CancelledDuringCostLookup()
    monkeypatch.setattr("aloud.app.cost_reading", cancelled_lookup)

    with app.client.stream(
        "POST", "/api/readings", json={"text": TEXT, "model": MODEL_SLUG, "voice": VOICE}
    ) as response:
        assert response.status_code == 200
        reading_id = response.headers["X-Reading-Id"]
        response.read()

    assert cancelled_lookup.calls == 1  # the lookup was cancelled, not retried

    # Every byte of the Reading had already streamed, so losing the client
    # during the deferred cost lookup must not delete the finished Reading.
    [reading] = app.readings()
    assert reading["id"] == reading_id
    stored = app.resolve(reading["audio_path"])
    assert stored.is_file()
    assert stored.read_bytes() == MP3_BYTES


def test_a_failed_cost_write_is_logged_but_keeps_the_complete_reading(app, caplog):
    # GLOSSARY: costings must never silently disappear, so a failed write is
    # logged loudly. But every audio byte has already streamed by this phase,
    # so the failure must not undo the delivered Reading: it stays complete
    # with a null cost and its audio file intact.
    app.save_config(key=API_KEY, model=MODEL_SLUG, voice=VOICE)
    with sqlite3.connect(app.data_dir / "aloud.db") as db:
        db.execute(
            "CREATE TRIGGER fail_cost_write BEFORE INSERT ON cost_events "
            "BEGIN SELECT RAISE(ABORT, 'cost storage unavailable'); END"
        )

    with caplog.at_level(logging.ERROR, logger="aloud.app"):
        with app.client.stream(
            "POST", "/api/readings", json={"text": TEXT, "model": MODEL_SLUG, "voice": VOICE}
        ) as response:
            assert response.status_code == 200
            assert b"".join(response.iter_bytes()) == MP3_BYTES
            reading_id = response.headers["X-Reading-Id"]

    [reading] = app.readings()
    assert reading["id"] == reading_id
    assert reading["status"] == "complete"
    stored = app.resolve(reading["audio_path"])
    assert stored.is_file()
    assert stored.read_bytes() == MP3_BYTES
    assert app.cost_events() == []
    assert app.client.get(f"/api/readings/{reading_id}").json()["cost"] is None

    # The write failure is error-level and identifies the costless Reading.
    assert "cost" in caplog.text.lower()
    assert reading_id in caplog.text


def test_tts_usage_payload_is_parsed_and_a_transient_404_is_retried(app, monkeypatch):
    import time

    app.save_config(key=API_KEY, model=MODEL_SLUG, voice=VOICE)
    app.upstream.generation_404_count = 1
    app.upstream.generation_usage_payload = {
        "data": {"id": GENERATION_ID, "total_cost": 0.000273, "usage": 0.000273}
    }
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr("aloud.app.asyncio.sleep", fake_sleep)

    response = app.generate(TEXT)
    assert response.status_code == 200

    deadline = time.monotonic() + 2
    while not app.cost_events() and time.monotonic() < deadline:
        time.sleep(0.01)

    assert sleeps == [1.0]
    assert len(app.upstream.generation_requests) == 2
    [event] = app.cost_events()
    assert event["amount"] == 0.000273
    assert event["chars"] == 0
