"""Seam: ``POST /api/readings`` — the streaming TTS proxy (SPEC "API surface").

Covered behaviour (SPEC.md + ticket 3):

- A request carrying ``{text, model, voice}`` sends that text to OpenRouter
  ``POST /api/v1/audio/speech`` as ``mp3`` and streams the returned MP3 bytes
  back to the browser as ``audio/mpeg``.
- The same bytes are teed to ``$ALOUD_DATA_DIR/audio/<reading-uuid>.mp3``, and
  a ``readings`` row records text, model, voice, audio path and the generation
  id captured from the ``X-Generation-Id`` response header.
- The old 10,000-character hard cap is gone (ticket 7 supersedes it): a
  longer Text is split into ordered chunks and generated, never rejected.
- OpenRouter failures map through with friendly bodies: 400 → 400,
  402 (no credits) → 402, 429 (rate limit) → 429, and a failed generation
  leaves no reading behind.
- With no configured key the request is rejected before any OpenRouter call;
  with no voice the request succeeds and omits ``voice`` upstream (SPEC: "when
  unknown, allow omitting voice").

OpenRouter is faked at the httpx transport layer, using the same constructor
injection as ``tests/test_config.py`` so the app's own client is redirected to
the mock however it builds it. The transport returns real MP3-shaped bytes and
a fixed generation id; the expected values below are literals from this file,
not recomputed from the app.
"""

import json
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.conftest import AppHarness

MODEL_SLUG = "speechify/simba-3.5"
VOICE = "george"
GENERATION_ID = "gen-01JTESTGENERATIONID0000"
TEXT = "Hello from Aloud. This is a test of the reading proxy."
MP3_BYTES = b"ID3\x04\x00\x00\x00\x00\x00\x00" + bytes(range(64)) + b"\xff\xfb\x90\x00tail"
UPSTREAM_ERROR_MESSAGE = "Payment required"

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


class _Upstream:
    """The fake OpenRouter: records speech requests, controls their outcome."""

    def __init__(self) -> None:
        self.speech_requests: list[dict[str, object]] = []
        self.speech_status = 200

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
            if self.speech_status != 200:
                return httpx.Response(
                    self.speech_status,
                    json={"error": {"code": self.speech_status, "message": UPSTREAM_ERROR_MESSAGE}},
                )
            return httpx.Response(
                200,
                headers={"X-Generation-Id": GENERATION_ID, "Content-Type": "audio/mpeg"},
                content=MP3_BYTES,
            )
        if request.method == "GET" and request.url.path == "/api/v1/generation":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "id": GENERATION_ID,
                        "total_cost": 0.000123,
                        "usage": 0.000123,
                        "input_characters": len(TEXT),
                    }
                },
            )
        return httpx.Response(404, json={"error": {"message": "not mocked"}})


@pytest.fixture
def app(tmp_path, monkeypatch, transport_injector):
    monkeypatch.setenv("ALOUD_DATA_DIR", str(tmp_path))
    upstream = _Upstream()
    transport_injector.install(upstream.handle)

    from aloud.app import app as fastapi_app

    with TestClient(fastapi_app) as client:
        yield AppHarness(client, tmp_path, upstream)


def test_generates_streams_audio_and_records_the_generation(app):
    app.save_config(key="sk-or-v1-test-key-abcd", model=MODEL_SLUG, voice=VOICE)

    with app.client.stream(
        "POST", "/api/readings", json={"text": TEXT, "model": MODEL_SLUG, "voice": VOICE}
    ) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("audio/mpeg")
        streamed = b"".join(response.iter_bytes())

    assert streamed == MP3_BYTES

    # The outbound contract with OpenRouter, as SPEC states it.
    assert len(app.upstream.speech_requests) == 1
    sent = app.upstream.speech_requests[0]
    assert sent["model"] == MODEL_SLUG
    assert sent["input"] == TEXT
    assert sent["voice"] == VOICE
    assert sent["response_format"] == "mp3"

    # One reading row, carrying the generation id from the response header.
    rows = app.readings()
    assert len(rows) == 1
    row = rows[0]
    assert row["text"] == TEXT
    assert row["model"] == MODEL_SLUG
    assert row["voice"] == VOICE
    assert row["generation_id"] == GENERATION_ID
    assert isinstance(row["status"], str) and row["status"]


def test_tees_the_mp3_to_a_uuid_named_file_in_the_audio_dir(app):
    app.save_config(key="sk-or-v1-test-key-abcd", model=MODEL_SLUG, voice=VOICE)

    response = app.client.post(
        "/api/readings", json={"text": TEXT, "model": MODEL_SLUG, "voice": VOICE}
    )
    assert response.status_code == 200
    assert response.content == MP3_BYTES

    rows = app.readings()
    assert len(rows) == 1
    audio_path = str(rows[0]["audio_path"])

    stored = app.resolve(audio_path)
    assert stored.parent == app.data_dir / "audio"
    assert stored.suffix == ".mp3"
    assert uuid.UUID(stored.stem)  # the filename is the reading uuid
    assert stored.is_file()
    assert stored.read_bytes() == MP3_BYTES


# Six 1,666-character sentences: too long to pair up in a 2,000-character
# chunk, so the splitter must send one chunk per sentence. Joined with single
# spaces the Text is exactly 10,001 characters — one over the retired cap.
LONG_SENTENCE = "S" + "x" * 1_664 + "."
OVER_CAP_TEXT = " ".join([LONG_SENTENCE] * 6)


def test_text_over_the_old_hard_cap_is_chunked_not_rejected(app):
    app.save_config(key="sk-or-v1-test-key-abcd", model=MODEL_SLUG, voice=VOICE)
    assert len(OVER_CAP_TEXT) == 10_001

    response = app.client.post(
        "/api/readings", json={"text": OVER_CAP_TEXT, "model": MODEL_SLUG, "voice": VOICE}
    )

    # The old contract (10,001 chars -> 400 before any OpenRouter call) is gone.
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("audio/mpeg")

    inputs = [sent["input"] for sent in app.upstream.speech_requests]
    assert len(inputs) == 6
    assert "".join(inputs) == OVER_CAP_TEXT
    assert all(chunk.strip() == LONG_SENTENCE for chunk in inputs)

    rows = app.readings()
    assert len(rows) == 1
    assert rows[0]["text"] == OVER_CAP_TEXT


@pytest.mark.parametrize(
    ("upstream_status", "friendly_hint"),
    [
        (402, "credit"),  # no credits: SPEC's friendly-body case
        (429, "retry"),  # rate limited: retryable hint
        (400, None),  # bad request: mapped through, wording left to the app
    ],
)
def test_openrouter_errors_map_to_friendly_responses(app, upstream_status, friendly_hint):
    app.save_config(key="sk-or-v1-test-key-abcd", model=MODEL_SLUG, voice=VOICE)
    app.upstream.speech_status = upstream_status

    response = app.client.post(
        "/api/readings", json={"text": TEXT, "model": MODEL_SLUG, "voice": VOICE}
    )

    assert response.status_code == upstream_status
    if friendly_hint is not None:
        assert friendly_hint in response.text.lower()
        # Friendly means ours, not the upstream provider message passed through.
        assert UPSTREAM_ERROR_MESSAGE not in response.text
    assert app.readings() == []


@pytest.mark.parametrize(
    ("upstream_status", "expected_status", "friendly_hint"),
    [
        (429, 429, "retry"),  # rate limited
        (500, 502, "could not generate"),  # transient upstream failure
    ],
)
def test_a_transient_failure_on_short_text_is_not_retried(
    app, upstream_status, expected_status, friendly_hint
):
    app.save_config(key="sk-or-v1-test-key-abcd", model=MODEL_SLUG, voice=VOICE)
    app.upstream.speech_status = upstream_status
    assert len(TEXT) <= 2_000  # the single-request path, not chunking

    response = app.client.post(
        "/api/readings", json={"text": TEXT, "model": MODEL_SLUG, "voice": VOICE}
    )

    assert response.status_code == expected_status
    assert len(app.upstream.speech_requests) == 1  # no retry on the single request
    assert friendly_hint in response.text.lower()
    assert app.readings() == []


def test_without_a_configured_key_the_request_is_rejected_locally(app):
    app.save_config(model=MODEL_SLUG, voice=VOICE)

    response = app.client.post(
        "/api/readings", json={"text": TEXT, "model": MODEL_SLUG, "voice": VOICE}
    )

    assert response.status_code == 400
    assert "key" in response.text.lower()
    assert app.upstream.speech_requests == []
    assert app.readings() == []


def test_without_a_voice_the_generation_omits_voice_upstream(app):
    app.save_config(key="sk-or-v1-test-key-abcd")

    response = app.client.post("/api/readings", json={"text": TEXT, "model": MODEL_SLUG})

    assert response.status_code == 200
    assert response.content == MP3_BYTES
    assert len(app.upstream.speech_requests) == 1
    assert "voice" not in app.upstream.speech_requests[0]

    rows = app.readings()
    assert len(rows) == 1
    assert rows[0]["voice"] is None


def test_an_empty_voice_is_omitted_rather_than_sent_upstream(app):
    app.save_config(key="sk-or-v1-test-key-abcd", voice="")

    response = app.client.post(
        "/api/readings", json={"text": TEXT, "model": MODEL_SLUG, "voice": ""}
    )

    assert response.status_code == 200
    assert "voice" not in app.upstream.speech_requests[0]
    assert app.readings()[0]["voice"] is None
