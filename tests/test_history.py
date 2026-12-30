"""Seam: the History page's data — list, delete, and monthly totals.

Covered behaviour (SPEC.md "API surface", GLOSSARY "Reading", "Cost event",
"Actual cost"; ticket 6):

- ``GET /api/readings`` is the history list: every reading, newest first by
  ``created_at``, with only what the table needs — id, created_at, model and
  the actual ``cost`` (null until a cost event exists). The raw text is
  deliberately not in the list; the table expands a reading through its
  detail endpoint instead.
- ``DELETE /api/readings/{id}`` answers 204, removes the reading row and its
  audio file from disk, but keeps the reading's cost events. Costing must
  survive deletion: the monthly totals are unchanged and still count the
  deleted reading's spend.
- ``DELETE`` on an unknown id is 404.
- ``GET /api/costs/monthly`` returns ``[{month: "YYYY-MM", total}]`` bucketed
  by UTC calendar month (an event at 23:59:59 on the last day of a month
  belongs to that month), including cost events whose reading is gone
  (``reading_id`` NULL, or pointing at a deleted reading). Totals keep the
  stored REALs' precision (a sub-cent month is not rounded away to $0.00).

Each test seeds rows straight into a fresh tmp database through the app's own
helpers (``aloud.config_store.connect`` / ``data_dir``), and writes real
MP3-shaped files for readings that must be deletable. The ids, timestamps and
amounts below are literals from this file, not recomputed from the app.
"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from aloud.config_store import connect, data_dir

MISTRAL = "mistralai/voxtral-mini-tts-3-1"
SPEECHIFY = "speechify/simba-3.5"
ELEVENLABS = "elevenlabs/eleven-v4"
VOICE = "george"

OLDEST_ID = "11111111-1111-4111-8111-111111111111"
MIDDLE_ID = "22222222-2222-4222-8222-222222222222"
NEWEST_ID = "33333333-3333-4333-8333-333333333333"
DELETED_ID = "44444444-4444-4444-8444-444444444444"
DOOMED_ID = "55555555-5555-4555-8555-555555555555"
UNKNOWN_ID = "99999999-9999-4999-8999-999999999999"

OLDEST_CREATED_AT = "2024-01-05T08:00:00+00:00"
MIDDLE_CREATED_AT = "2024-06-15T12:30:00+00:00"
NEWEST_CREATED_AT = "2024-09-20T18:45:00+00:00"

MIDDLE_COST = 0.0123
DELETED_SPEND = 0.04
MP3_BYTES = b"ID3\x04\x00\x00\x00\x00\x00\x00" + bytes(range(64)) + b"\xff\xfb\x90\x00tail"


class _App:
    """A started app against a throwaway data dir, able to seed history rows."""

    def __init__(self, client: TestClient, tmp_path: Path) -> None:
        self.client = client
        self.tmp_path = tmp_path

    def seed_reading(
        self,
        *,
        reading_id: str,
        created_at: str,
        model: str,
        text: str,
        model_voice: str | None = VOICE,
        file_bytes: bytes | None = MP3_BYTES,
    ) -> str:
        """Insert a completed reading, plus its audio file unless omitted."""
        audio_path = Path("audio") / f"{reading_id}.mp3"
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
                    reading_id,
                    text,
                    model,
                    model_voice,
                    str(audio_path),
                    f"gen-{reading_id[:8]}",
                    "complete",
                    created_at,
                ),
            )
        return reading_id

    def seed_cost_event(
        self,
        *,
        reading_id: str | None,
        model: str,
        amount: float,
        chars: int,
        created_at: str,
    ) -> None:
        """Insert a cost event; a NULL/absent reading models a deleted reading."""
        with connect() as db:
            db.execute(
                "INSERT INTO cost_events (reading_id, model, amount, chars, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (reading_id, model, amount, chars, created_at),
            )


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("ALOUD_DATA_DIR", str(tmp_path))

    from aloud.app import app as fastapi_app

    with TestClient(fastapi_app) as client:
        yield _App(client, tmp_path)


def test_history_lists_readings_newest_first_with_their_actual_cost(app):
    # Insert deliberately out of chronological order: the endpoint must sort
    # by created_at, not by rowid.
    app.seed_reading(
        reading_id=MIDDLE_ID,
        created_at=MIDDLE_CREATED_AT,
        model=SPEECHIFY,
        text="The middle reading, costed once its usage lookup landed.",
    )
    app.seed_reading(
        reading_id=OLDEST_ID,
        created_at=OLDEST_CREATED_AT,
        model=MISTRAL,
        text="The oldest reading, never costed.",
    )
    app.seed_reading(
        reading_id=NEWEST_ID,
        created_at=NEWEST_CREATED_AT,
        model=ELEVENLABS,
        text="The newest reading, never costed.",
    )
    app.seed_cost_event(
        reading_id=MIDDLE_ID,
        model=SPEECHIFY,
        amount=MIDDLE_COST,
        chars=137,
        created_at="2024-06-15T12:31:00+00:00",
    )

    response = app.client.get("/api/readings")

    assert response.status_code == 200
    assert response.json() == [
        {
            "id": NEWEST_ID,
            "created_at": NEWEST_CREATED_AT,
            "model": ELEVENLABS,
            "cost": None,
        },
        {
            "id": MIDDLE_ID,
            "created_at": MIDDLE_CREATED_AT,
            "model": SPEECHIFY,
            "cost": MIDDLE_COST,
        },
        {
            "id": OLDEST_ID,
            "created_at": OLDEST_CREATED_AT,
            "model": MISTRAL,
            "cost": None,
        },
    ]


def test_delete_removes_reading_and_audio_but_keeps_cost_events(app):
    app.seed_reading(
        reading_id=DOOMED_ID,
        created_at="2025-02-10T09:00:00+00:00",
        model=SPEECHIFY,
        text="Delete me, but keep what I cost.",
    )
    app.seed_cost_event(
        reading_id=DOOMED_ID,
        model=SPEECHIFY,
        amount=DELETED_SPEND,
        chars=42,
        created_at="2025-02-10T09:01:00+00:00",
    )
    audio_file = data_dir() / "audio" / f"{DOOMED_ID}.mp3"
    assert audio_file.is_file()

    response = app.client.delete(f"/api/readings/{DOOMED_ID}")

    assert response.status_code == 204
    assert response.content == b""

    # The reading and its audio are gone together...
    assert app.client.get(f"/api/readings/{DOOMED_ID}").status_code == 404
    assert app.client.get(f"/api/readings/{DOOMED_ID}/audio").status_code == 404
    assert not audio_file.exists()
    assert app.client.get("/api/readings").json() == []

    # ...but its spend survives, read straight from the tmp database.
    with connect() as db:
        rows = [
            tuple(row)
            for row in db.execute(
                "SELECT reading_id, model, amount FROM cost_events ORDER BY id"
            ).fetchall()
        ]
    assert rows == [(DOOMED_ID, SPEECHIFY, DELETED_SPEND)]

    # And the monthly graph still counts it (ticket 6 acceptance).
    monthly = app.client.get("/api/costs/monthly").json()
    assert [bucket["month"] for bucket in monthly] == ["2025-02"]
    assert monthly[0]["total"] == pytest.approx(DELETED_SPEND)


def test_delete_on_an_unknown_reading_is_not_found(app):
    response = app.client.delete(f"/api/readings/{UNKNOWN_ID}")

    assert response.status_code == 404
    assert app.client.get("/api/readings").json() == []
    assert app.client.get("/api/costs/monthly").json() == []


def test_monthly_costs_bucket_by_utc_calendar_month(app):
    # July 2024: 0.01 + 0.02. The last event sits one second before the UTC
    # month boundary and must stay in July, not drift into August.
    app.seed_cost_event(
        reading_id=DELETED_ID,
        model=MISTRAL,
        amount=0.01,
        chars=10,
        created_at="2024-07-01T00:00:00+00:00",
    )
    app.seed_cost_event(
        reading_id=None,
        model=SPEECHIFY,
        amount=0.02,
        chars=20,
        created_at="2024-07-31T23:59:59+00:00",
    )
    # August 2024: 0.25 belongs to a reading that no longer exists; 0.50 was
    # never tied to a reading at all (cost_events.reading_id is nullable).
    app.seed_cost_event(
        reading_id=DELETED_ID,
        model=MISTRAL,
        amount=0.25,
        chars=30,
        created_at="2024-08-01T00:00:00+00:00",
    )
    app.seed_cost_event(
        reading_id=None,
        model=SPEECHIFY,
        amount=0.50,
        chars=40,
        created_at="2024-08-31T12:00:00+00:00",
    )

    response = app.client.get("/api/costs/monthly")

    assert response.status_code == 200
    monthly = response.json()
    assert [bucket["month"] for bucket in monthly] == ["2024-07", "2024-08"]
    assert monthly[0]["total"] == pytest.approx(0.03)
    assert monthly[1]["total"] == pytest.approx(0.75)


def test_monthly_totals_keep_sub_cent_precision(app):
    # Typical TTS spend is fractions of a cent: rounding to cents would render
    # a real month's usage as $0.00.
    app.seed_cost_event(
        reading_id=DELETED_ID,
        model=SPEECHIFY,
        amount=0.000412,
        chars=137,
        created_at="2025-03-02T10:00:00+00:00",
    )
    app.seed_cost_event(
        reading_id=None,
        model=MISTRAL,
        amount=0.000003,
        chars=9,
        created_at="2025-03-02T10:01:00+00:00",
    )

    [bucket] = app.client.get("/api/costs/monthly").json()

    assert bucket["month"] == "2025-03"
    assert bucket["total"] == pytest.approx(0.000415, abs=1e-9)
    assert bucket["total"] != 0
