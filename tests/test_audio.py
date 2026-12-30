"""Seam: navigable playback for a completed reading.

Covered behaviour (SPEC.md "API surface" + ticket 4, GLOSSARY "Navigable
playback"):

- ``GET /api/readings/{id}`` returns one reading with its ``status`` and an
  ``audio_available`` flag the page uses to decide whether the navigable
  player can be offered; ``cost`` is null until OpenRouter's usage lookup
  reports it.
- ``GET /api/readings/{id}/audio`` serves the exact stored MP3 bytes as
  ``audio/mpeg`` — the source for the waveform player.
- The same path with ``?download=true`` is the download button: identical
  bytes, but marked ``Content-Disposition: attachment`` so the browser saves
  it instead of playing it. A query flag was chosen over an
  ``/audio/download`` path because SPEC lists one audio path serving both
  callers.
- An unknown reading id is 404 on both endpoints.
- A reading whose row exists but whose file is gone is 410 Gone on the audio
  endpoint (the audio existed and is now unavailable, unlike an unknown id),
  while the details endpoint still answers 200 with
  ``audio_available: false`` so the page can degrade instead of erroring.

Each test seeds a ``readings`` row straight into the tmp database through the
app's own raw-SQL helpers (``aloud.config_store.connect`` / ``data_dir``) and
writes a real MP3-shaped file at the row's ``audio_path``. The expected bytes,
id, status and created_at below are literals from this file, not values
recomputed from the app.
"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from aloud.config_store import connect, data_dir

READING_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"
TEXT = "Hello from Aloud. This reading is finished and ready to scrub."
MODEL_SLUG = "speechify/simba-3.5"
VOICE = "george"
GENERATION_ID = "gen-01JNAVIGABLEPLAYER0000"
CREATED_AT = "2025-01-02T03:04:05+00:00"
STATUS = "complete"
AUDIO_PATH = f"audio/{READING_ID}.mp3"
MP3_BYTES = b"ID3\x04\x00\x00\x00\x00\x00\x00" + bytes(range(64)) + b"\xff\xfb\x90\x00tail"


class _App:
    """A started app against a throwaway data dir, able to seed a reading."""

    def __init__(self, client: TestClient, tmp_path: Path) -> None:
        self.client = client
        self.tmp_path = tmp_path

    def seed_reading(self, *, file_bytes: bytes | None = MP3_BYTES) -> str:
        """Insert a completed reading, plus its audio file unless omitted."""
        audio_path = Path(AUDIO_PATH)
        if file_bytes is not None:
            target = data_dir() / audio_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(file_bytes)

        # Same connection helper the app writes readings with.
        with connect() as db:
            db.execute(
                "INSERT INTO readings "
                "(id, text, model, voice, audio_path, generation_id, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    READING_ID,
                    TEXT,
                    MODEL_SLUG,
                    VOICE,
                    str(audio_path),
                    GENERATION_ID,
                    STATUS,
                    CREATED_AT,
                ),
            )
        return READING_ID


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("ALOUD_DATA_DIR", str(tmp_path))

    from aloud.app import app as fastapi_app

    with TestClient(fastapi_app) as client:
        yield _App(client, tmp_path)


def test_reading_details_report_status_and_audio_available(app):
    reading_id = app.seed_reading()

    response = app.client.get(f"/api/readings/{reading_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == reading_id
    assert body["status"] == STATUS
    assert body["text"] == TEXT
    assert body["model"] == MODEL_SLUG
    assert body["voice"] == VOICE
    assert body["created_at"] == CREATED_AT
    assert body["audio_available"] is True
    # SPEC: actual cost is null until OpenRouter's usage lookup reports it.
    assert body["cost"] is None


def test_audio_endpoint_serves_the_stored_mp3_bytes_inline(app):
    reading_id = app.seed_reading()
    stored = data_dir() / AUDIO_PATH
    assert stored.read_bytes() == MP3_BYTES

    response = app.client.get(f"/api/readings/{reading_id}/audio")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("audio/mpeg")
    assert response.content == MP3_BYTES
    # The player needs a playable response, not a save prompt.
    disposition = response.headers.get("content-disposition", "inline")
    assert not disposition.startswith("attachment")


def test_audio_download_flag_returns_the_same_bytes_as_an_attachment(app):
    reading_id = app.seed_reading()

    response = app.client.get(f"/api/readings/{reading_id}/audio", params={"download": "true"})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("audio/mpeg")
    assert response.content == MP3_BYTES

    disposition = response.headers["content-disposition"]
    assert disposition.startswith("attachment")
    assert READING_ID in disposition
    assert ".mp3" in disposition


def test_unknown_reading_id_is_not_found_on_details_and_audio(app):
    unknown_id = "11111111-2222-3333-4444-555555555555"

    details = app.client.get(f"/api/readings/{unknown_id}")
    assert details.status_code == 404

    audio = app.client.get(f"/api/readings/{unknown_id}/audio")
    assert audio.status_code == 404


def test_missing_audio_file_is_gone_on_audio_but_details_still_answer(app):
    reading_id = app.seed_reading(file_bytes=None)
    assert not (data_dir() / AUDIO_PATH).exists()

    audio = app.client.get(f"/api/readings/{reading_id}/audio")
    assert audio.status_code == 410

    download = app.client.get(f"/api/readings/{reading_id}/audio", params={"download": "true"})
    assert download.status_code == 410

    # The reading itself is intact; only its audio is unavailable.
    details = app.client.get(f"/api/readings/{reading_id}")
    assert details.status_code == 200
    assert details.json()["audio_available"] is False
