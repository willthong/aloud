"""Seam: ``POST /api/readings`` for Text longer than one upstream request.

Covered behaviour (SPEC.md "Chunking (ticket 7)", ticket 7):

- Long Text is split into chunks of at most 2,000 characters, preferring
  paragraph breaks (blank-line separated blocks), then sentence ends, and only
  then a word boundary (a space before the limit); text with no word boundary
  at all is hard-split at the limit, never emitted whole. Concatenating the
  chunks reproduces the Text exactly, and each chunk is sent as its own
  ``POST /api/v1/audio/speech`` request, strictly in Text order and one after
  another.
- The chunks' MP3 bytes are streamed back as ONE continuous ``audio/mpeg``
  response and appended into ONE ``$ALOUD_DATA_DIR/audio/<reading-uuid>.mp3``
  file; exactly one Reading row is created for the whole Text.
- Each chunk response's ``X-Generation-Id`` is costed separately, so the
  Reading owns one Cost event per chunk and its displayed ``cost`` is the SUM
  of those events (the actual costs OpenRouter reports, never a re-derivation).
- Usage lookups run only after the final chunk's bytes have streamed, so no
  upstream generation lookup is interleaved with chunk playback. An aborted
  chunked generation deletes its Reading and audio, but keeps the Cost events
  of chunks that already completed: OpenRouter billed that spend, so it stays
  in the monthly total.
- A transient chunk failure (500, 502, 503, 429) is retried once for that same
  chunk; the stream then completes and the Reading completes. A non-transient
  failure (402, 400) is not retried. A failure that outlives the retry aborts
  with SPEC's friendly error mapping.
- Replacing tests/test_readings.py's retired hard-cap test: 10,001 characters
  no longer 400s.

The fake OpenRouter is injected at the httpx layer exactly as in
``tests/test_readings.py``, but returns a different body and generation id per
successful chunk, so chunk order and chunk identity are observable. Attempt
indexes, bytes, ids, amounts and character counts below are literals from this
file; the expected chunk count and boundaries follow from the 499-character
sentences defined here, not from the app's splitter.
"""

import json
import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.conftest import AppHarness

API_KEY = "sk-or-v1-test-key-abcd"
MODEL_SLUG = "speechify/simba-3.5"
VOICE = "george"
CHUNK_CHARS = 2_000

SENTENCES = tuple(f"S{index:02d} " + "x" * 494 + "." for index in range(12))
TEXT = " ".join(SENTENCES)  # 5,999 chars: four 1,999-char chunks fit, five don't

# Unpunctuated but worded: 600 six-character words, 4,199 chars. Hard-cutting
# at 2,000 would land inside a word; the splitter must cut at the last space.
WORD = "purple"
WORDS_TEXT = " ".join([WORD] * 600)
FIRST_WORD_BOUNDARY = 1_995  # 285 whole words + their spaces

# Two paragraphs separated by a blank line. Greedy sentence packing could pull
# a sentence across the break; paragraph preference must not.
PARAGRAPH_SENTENCE = "P" + "x" * 488 + "."
PARAGRAPHS = (
    " ".join([PARAGRAPH_SENTENCE] * 3),
    " ".join([PARAGRAPH_SENTENCE] * 3),
)
PARAGRAPH_TEXT = "\n\n".join(PARAGRAPHS)

GENERATION_IDS = (
    "gen-01JCHUNKONE0000000000001",
    "gen-01JCHUNKTWO0000000000002",
    "gen-01JCHUNKTHREE000000000003",
)
AUDIO = (
    b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"seq1" + bytes(range(16)) + b"\xff\xfb\x90\x00tail",
    b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"seq2" + bytes(range(16, 32)) + b"\xff\xfb\x90\x00tail",
    b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"seq3" + bytes(range(32, 48)) + b"\xff\xfb\x90\x00tail",
)
CHUNK_COSTS = (0.25, 0.25, 0.5)  # binary-exact, so their sum is exactly 1.0
CHUNK_CHARACTERS = (1_111, 2_222, 3_333)  # deliberately unlike the chunk lengths
TOTAL_COST = 1.0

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

USAGES = {
    generation_id: {
        "id": generation_id,
        "model": MODEL_SLUG,
        "cost": cost,
        "input_characters": characters,
    }
    for generation_id, cost, characters in zip(
        GENERATION_IDS, CHUNK_COSTS, CHUNK_CHARACTERS, strict=True
    )
}


class _Upstream:
    """The fake OpenRouter: per-chunk speech responses and usage lookups."""

    def __init__(self) -> None:
        self.speech_requests: list[dict[str, object]] = []
        self.generation_requests: list[httpx.Request] = []
        self.request_log: list[str] = []
        self.catalog_requests = 0
        self.fail_attempts: dict[int, int] = {}
        self.succeeded = 0
        self.catalog = CATALOG

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host != "openrouter.ai":
            return httpx.Response(404, json={"error": {"message": "unexpected host"}})
        if request.method == "GET" and request.url.path in (
            "/api/v1/models",
            "/api/v1/audio/speech/models",
        ):
            if request.url.path == "/api/v1/audio/speech/models":
                self.catalog_requests += 1
            return httpx.Response(200, json=self.catalog)
        if request.method == "POST" and request.url.path == "/api/v1/audio/speech":
            body = json.loads(request.content)
            self.speech_requests.append(body)
            self.request_log.append("speech")
            attempt = len(self.speech_requests) - 1
            if attempt in self.fail_attempts:
                status = self.fail_attempts[attempt]
                return httpx.Response(
                    status, json={"error": {"code": status, "message": "upstream said no"}}
                )
            index = self.succeeded
            self.succeeded += 1
            return httpx.Response(
                200,
                headers={
                    "X-Generation-Id": GENERATION_IDS[index],
                    "Content-Type": "audio/mpeg",
                },
                content=AUDIO[index],
            )
        if request.method == "GET" and request.url.path == "/api/v1/generation":
            self.generation_requests.append(request)
            self.request_log.append("generation")
            usage = USAGES.get(request.url.params["id"])
            if usage is None:
                return httpx.Response(404, json={"error": {"message": "unknown generation"}})
            return httpx.Response(200, json={"data": usage})
        return httpx.Response(404, json={"error": {"message": "not mocked"}})


class _App(AppHarness):
    """The shared harness plus the chunk-specific generation helpers."""

    def generate(self, text: str) -> httpx.Response:
        return self.client.post(
            "/api/readings", json={"text": text, "model": MODEL_SLUG, "voice": VOICE}
        )

    def stream(self, text: str) -> httpx.Response:
        with self.client.stream(
            "POST", "/api/readings", json={"text": text, "model": MODEL_SLUG, "voice": VOICE}
        ) as response:
            response.read()
        return response

    def sent_inputs(self) -> list[str]:
        return [str(request["input"]) for request in self.upstream.speech_requests]

    def looked_up_generations(self) -> list[str]:
        return [request.url.params["id"] for request in self.upstream.generation_requests]


@pytest.fixture
def app(tmp_path, monkeypatch, transport_injector):
    monkeypatch.setenv("ALOUD_DATA_DIR", str(tmp_path))
    upstream = _Upstream()
    transport_injector.install(upstream.handle)

    from aloud.app import app as fastapi_app

    with TestClient(fastapi_app) as client:
        yield _App(client, tmp_path, upstream)


def test_long_text_streams_three_ordered_chunks_into_one_mp3(app):
    app.save_config(key=API_KEY, model=MODEL_SLUG, voice=VOICE)
    assert len(TEXT) > 2 * CHUNK_CHARS

    with app.client.stream(
        "POST", "/api/readings", json={"text": TEXT, "model": MODEL_SLUG, "voice": VOICE}
    ) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("audio/mpeg")
        streamed = b"".join(response.iter_bytes())

    # Three upstream calls, one per chunk, in exactly the same order. Chunk
    # boundaries fall on sentence ends and never exceed the chunk size.
    inputs = app.sent_inputs()
    assert len(inputs) == 3
    assert "".join(inputs) == TEXT

    # One continuous response: the chunks' audio in Text order, nothing else.
    assert streamed == b"".join(AUDIO)
    assert all(len(chunk) <= CHUNK_CHARS for chunk in inputs)
    assert all(chunk.rstrip().endswith(".") for chunk in inputs)

    # Every chunk carries the same outbound contract as a single request.
    for sent in app.upstream.speech_requests:
        assert sent["model"] == MODEL_SLUG
        assert sent["voice"] == VOICE
        assert sent["response_format"] == "mp3"

    # Exactly one Reading, backed by exactly one assembled MP3 on disk.
    rows = app.readings()
    assert len(rows) == 1
    reading = rows[0]
    assert reading["text"] == TEXT
    assert reading["status"] == "complete"
    stored = app.resolve(str(reading["audio_path"]))
    assert stored.is_file()
    assert stored.read_bytes() == streamed


def test_each_chunk_is_costed_and_the_reading_shows_the_summed_cost(app):
    app.save_config(key=API_KEY, model=MODEL_SLUG, voice=VOICE)

    response = app.generate(TEXT)
    assert response.status_code == 200
    assert len(app.upstream.speech_requests) == 3
    assert response.content == b"".join(AUDIO)

    # Each chunk's own generation id was looked up, in Text order.
    assert app.looked_up_generations() == list(GENERATION_IDS)

    [reading] = app.readings()
    events = app.cost_events()
    assert len(events) == 3
    assert [event["reading_id"] for event in events] == [reading["id"]] * 3
    assert [event["model"] for event in events] == [MODEL_SLUG] * 3
    assert [event["amount"] for event in events] == list(CHUNK_COSTS)
    assert [event["chars"] for event in events] == list(CHUNK_CHARACTERS)
    # Each chunk's own generation id is reconciled on its cost event, not just
    # chunk 1's id on the Reading row.
    assert [event["generation_id"] for event in events] == list(GENERATION_IDS)

    # The Reading's displayed cost is the sum of its chunk Cost events.
    detail = app.client.get(f"/api/readings/{reading['id']}")
    assert detail.status_code == 200
    assert detail.json()["cost"] == TOTAL_COST


@pytest.mark.parametrize("transient_status", [500, 502, 503, 429])
def test_a_transient_chunk_failure_is_retried_once_for_that_chunk(app, transient_status):
    app.save_config(key=API_KEY, model=MODEL_SLUG, voice=VOICE)
    app.upstream.fail_attempts = {1: transient_status}  # chunk 2 fails on its first try

    response = app.stream(TEXT)

    assert response.status_code == 200
    inputs = app.sent_inputs()
    assert len(inputs) == 4  # chunk 1, chunk 2 (failed), chunk 2 (retry), chunk 3
    assert inputs[1] == inputs[2]  # the same chunk retried verbatim
    assert "".join([inputs[0], inputs[2], inputs[3]]) == TEXT
    assert response.content == b"".join(AUDIO)

    # Only the three successful chunks were costed, in order.
    assert app.looked_up_generations() == list(GENERATION_IDS)

    [reading] = app.readings()
    assert reading["status"] == "complete"
    assert [event["amount"] for event in app.cost_events()] == list(CHUNK_COSTS)
    assert [event["generation_id"] for event in app.cost_events()] == list(GENERATION_IDS)
    assert app.client.get(f"/api/readings/{reading['id']}").json()["cost"] == TOTAL_COST


def test_a_chunk_failing_after_its_retry_aborts_with_the_friendly_error(app):
    app.save_config(key=API_KEY, model=MODEL_SLUG, voice=VOICE)
    app.upstream.fail_attempts = {0: 500, 1: 503}

    response = app.generate(TEXT)

    assert response.status_code == 502
    assert "could not generate" in response.text.lower()
    assert len(app.upstream.speech_requests) == 2  # one attempt plus exactly one retry
    assert app.looked_up_generations() == []  # no audio completed, so no costing
    assert app.readings() == []
    assert app.cost_events() == []
    assert app.client.get("/api/costs/monthly").json() == []


@pytest.mark.parametrize(
    ("upstream_status", "friendly_hint", "attempts"),
    [
        (400, "rejected", 1),  # bad request: mapped through, no retry
        (402, "credit", 1),  # no credits: mapped through, no retry
        (429, "retry", 2),  # rate limited: one retry, then the retryable hint
    ],
)
def test_a_chunked_upstream_error_maps_through_with_a_friendly_body(
    app, upstream_status, friendly_hint, attempts
):
    app.save_config(key=API_KEY, model=MODEL_SLUG, voice=VOICE)
    app.upstream.fail_attempts = {0: upstream_status, 1: upstream_status}

    response = app.generate(TEXT)

    assert response.status_code == upstream_status
    assert friendly_hint in response.text.lower()
    assert "upstream said no" not in response.text
    assert len(app.upstream.speech_requests) == attempts
    assert app.readings() == []


def test_a_non_transient_chunk_failure_is_not_retried(app):
    app.save_config(key=API_KEY, model=MODEL_SLUG, voice=VOICE)
    app.upstream.fail_attempts = {0: 402}  # no credits: retrying cannot help

    response = app.generate(TEXT)

    assert response.status_code == 402
    assert "credit" in response.text.lower()
    assert "upstream said no" not in response.text
    assert len(app.upstream.speech_requests) == 1
    assert app.readings() == []


def test_short_text_keeps_the_single_request_path(app):
    app.save_config(key=API_KEY, model=MODEL_SLUG, voice=VOICE)
    app.upstream.catalog_requests = 0
    short_text = "One sentence. Another sentence. And a third."
    assert len(short_text) <= CHUNK_CHARS

    response = app.stream(short_text)

    assert response.status_code == 200
    assert app.sent_inputs() == [short_text]  # one upstream call, not chunked
    assert app.upstream.catalog_requests == 0  # no chunk limit needed
    assert response.content == AUDIO[0]
    assert len(app.cost_events()) == 1


def test_chunked_text_fetches_the_catalog_once_for_the_chunk_limit(app):
    app.save_config(key=API_KEY, model=MODEL_SLUG, voice=VOICE)
    app.upstream.catalog_requests = 0

    response = app.stream(TEXT)

    assert response.status_code == 200
    assert len(app.sent_inputs()) == 3
    assert app.upstream.catalog_requests == 1


def test_usage_lookups_run_only_after_every_chunk_has_streamed(app):
    app.save_config(key=API_KEY, model=MODEL_SLUG, voice=VOICE)
    app.upstream.request_log.clear()

    response = app.generate(TEXT)

    assert response.status_code == 200
    # All speech requests finish before the first usage lookup: no upstream
    # generation lookup is interleaved between chunks.
    assert app.upstream.request_log == ["speech"] * 3 + ["generation"] * 3
    assert app.looked_up_generations() == list(GENERATION_IDS)


def test_an_over_long_sentence_with_no_word_boundary_is_hard_split(app):
    app.save_config(key=API_KEY, model=MODEL_SLUG, voice=VOICE)
    hard_text = "y" * 4_500 + "."
    assert len(hard_text) > CHUNK_CHARS

    response = app.stream(hard_text)

    assert response.status_code == 200
    inputs = app.sent_inputs()
    assert len(inputs) == 3
    assert "".join(inputs) == hard_text
    assert all(len(chunk) <= CHUNK_CHARS for chunk in inputs)
    assert response.content == b"".join(AUDIO)
    assert len(app.cost_events()) == 3


def test_an_over_long_unpunctuated_text_splits_at_word_boundaries(app):
    app.save_config(key=API_KEY, model=MODEL_SLUG, voice=VOICE)
    assert len(WORDS_TEXT) > 2 * CHUNK_CHARS
    assert "." not in WORDS_TEXT and "\n" not in WORDS_TEXT

    response = app.stream(WORDS_TEXT)

    assert response.status_code == 200
    inputs = app.sent_inputs()
    assert inputs == [
        WORDS_TEXT[:FIRST_WORD_BOUNDARY],
        WORDS_TEXT[FIRST_WORD_BOUNDARY : 2 * FIRST_WORD_BOUNDARY],
        WORDS_TEXT[2 * FIRST_WORD_BOUNDARY :],
    ]
    assert "".join(inputs) == WORDS_TEXT
    # Every non-final chunk ends after a word boundary, so no word is cut. A
    # hard cut at the limit (2,000) would split the sixth word mid-way.
    assert all(chunk.endswith(" ") for chunk in inputs[:-1])
    assert all(word == WORD for chunk in inputs for word in chunk.split())
    assert response.content == b"".join(AUDIO)


def test_paragraph_breaks_are_preferred_over_sentence_packing(app):
    app.save_config(key=API_KEY, model=MODEL_SLUG, voice=VOICE)
    assert len(PARAGRAPHS[0]) <= CHUNK_CHARS
    assert len(PARAGRAPHS[0]) + len(PARAGRAPHS[1]) > CHUNK_CHARS

    response = app.stream(PARAGRAPH_TEXT)

    assert response.status_code == 200
    inputs = app.sent_inputs()
    # Each chunk is one whole paragraph, including the blank-line separator
    # that followed it; no sentence is pulled across the paragraph boundary.
    assert inputs == [PARAGRAPHS[0] + "\n\n", PARAGRAPHS[1]]
    assert "".join(inputs) == PARAGRAPH_TEXT
    assert response.content == b"".join(AUDIO[:2])


def test_the_models_catalog_text_input_limit_sets_the_chunk_budget(app):
    app.save_config(key=API_KEY, model=MODEL_SLUG, voice=VOICE)
    app.upstream.catalog = {
        "data": [
            {
                "id": MODEL_SLUG,
                "name": "Speechify Simba 3.5",
                "input_modalities": [{"type": "text", "max_characters": 1_000}],
                "output_modalities": [
                    {
                        "type": "speech",
                        "supported_parameters": {"voice": {"values": [VOICE, "oliver"]}},
                    }
                ],
            }
        ]
    }
    text = " ".join(SENTENCES[:5])  # 2,499 chars: three chunks at 1,000

    response = app.stream(text)

    assert response.status_code == 200
    inputs = app.sent_inputs()
    assert len(inputs) == 3
    assert "".join(inputs) == text
    assert all(len(chunk) <= 1_000 for chunk in inputs)
    assert response.content == b"".join(AUDIO)


def test_only_the_text_entry_of_input_modalities_sets_the_limit(app):
    app.save_config(key=API_KEY, model=MODEL_SLUG, voice=VOICE)
    app.upstream.catalog = {
        "data": [
            {
                "id": MODEL_SLUG,
                "name": "Speechify Simba 3.5",
                # Neither a model-level limit nor an audio entry is a text limit.
                "max_characters": 1_000,
                "input_modalities": [{"type": "audio", "max_characters": 1_000}],
                "output_modalities": [
                    {
                        "type": "speech",
                        "supported_parameters": {"voice": {"values": [VOICE, "oliver"]}},
                    }
                ],
            }
        ]
    }
    text = " ".join(SENTENCES[:5])  # 2,499 chars: two default chunks

    response = app.stream(text)

    assert response.status_code == 200
    inputs = app.sent_inputs()
    assert len(inputs) == 2
    assert all(len(chunk) <= CHUNK_CHARS for chunk in inputs)
    assert "".join(inputs) == text
    assert response.content == b"".join(AUDIO[:2])


def test_a_later_chunk_failure_aborts_and_deletes_the_reading(app):
    app.save_config(key=API_KEY, model=MODEL_SLUG, voice=VOICE)
    # Chunk 1 succeeds. Chunk 2 fails on its first try and again on its retry,
    # after the response has already started, so the backend aborts by deleting
    # the Reading row; the frontend notices via GET /api/readings/{id} -> 404.
    app.upstream.fail_attempts = {1: 500, 2: 503}

    with app.client.stream(
        "POST", "/api/readings", json={"text": TEXT, "model": MODEL_SLUG, "voice": VOICE}
    ) as response:
        assert response.status_code == 200
        with pytest.raises(RuntimeError):
            response.read()

    # The Reading and its audio are gone...
    assert app.readings() == []
    assert list((app.data_dir / "audio").glob("*.mp3")) == []
    # ...but chunk 1 completed upstream, so its immutable spend survives and
    # still belongs to the month it was incurred in.
    events = app.cost_events()
    assert [event["amount"] for event in events] == [CHUNK_COSTS[0]]
    assert [event["generation_id"] for event in events] == [GENERATION_IDS[0]]
    assert app.client.get("/api/costs/monthly").json() == [
        {"month": events[0]["created_at"][:7], "total": CHUNK_COSTS[0]}
    ]


def test_a_cost_write_failure_on_the_last_chunk_keeps_the_delivered_reading(
    app, monkeypatch, caplog
):
    app.save_config(key=API_KEY, model=MODEL_SLUG, voice=VOICE)

    from aloud import app as app_module

    real_record_cost_event = app_module.record_cost_event

    def record_cost_event(reading_id, model, generation_id, usage):
        if generation_id == GENERATION_IDS[-1]:
            raise RuntimeError("cost storage unavailable")
        real_record_cost_event(reading_id, model, generation_id, usage)

    monkeypatch.setattr(app_module, "record_cost_event", record_cost_event)

    with caplog.at_level(logging.ERROR, logger="aloud.app"):
        response = app.generate(TEXT)

    # Every byte of every chunk was delivered before the cost phase failed.
    assert response.status_code == 200
    assert response.content == b"".join(AUDIO)

    # The delivered Reading and its audio survive; only its cost is missing.
    [reading] = app.readings()
    assert reading["status"] == "complete"
    stored = app.resolve(reading["audio_path"])
    assert stored.is_file()
    assert stored.read_bytes() == b"".join(AUDIO)

    # Chunks costed before the failed write keep their immutable spend.
    assert [event["generation_id"] for event in app.cost_events()] == list(GENERATION_IDS[:2])
    detail = app.client.get(f"/api/readings/{reading['id']}")
    assert detail.json()["cost"] == sum(CHUNK_COSTS[:2])

    # The failed cost write is loud, and names the Reading left costless.
    assert "cost" in caplog.text.lower()
    assert reading["id"] in caplog.text


def test_an_aborted_chunked_stream_keeps_its_completed_chunk_cost(app):
    app.save_config(key=API_KEY, model=MODEL_SLUG, voice=VOICE)
    # A completed reading first, so the assertions can distinguish its spend
    # from the aborted attempt's spend.
    assert app.stream("A short completed reading.").status_code == 200
    [completed] = app.readings()
    baseline_events = app.cost_events()
    baseline_monthly = app.client.get("/api/costs/monthly").json()
    assert len(baseline_events) == 1
    assert baseline_monthly[0]["total"] == CHUNK_COSTS[0]

    # Chunk 1 succeeds and is streamed; chunk 2 fails on its try and its retry.
    app.upstream.fail_attempts = {2: 500, 3: 503}
    with app.client.stream(
        "POST", "/api/readings", json={"text": TEXT, "model": MODEL_SLUG, "voice": VOICE}
    ) as response:
        assert response.status_code == 200
        with pytest.raises(RuntimeError):
            response.read()

    # The aborted attempt left no Reading and no audio...
    assert [reading["id"] for reading in app.readings()] == [completed["id"]]
    assert len(list((app.data_dir / "audio").glob("*.mp3"))) == 1
    # ...but chunk 1 was billed upstream: its Cost event survives and the
    # monthly total now includes both the completed and aborted reads.
    events = app.cost_events()
    assert [event["amount"] for event in events] == [CHUNK_COSTS[0], CHUNK_COSTS[1]]
    assert [event["generation_id"] for event in events] == [
        GENERATION_IDS[0],
        GENERATION_IDS[1],
    ]
    monthly = app.client.get("/api/costs/monthly").json()
    assert monthly == [
        {"month": baseline_monthly[0]["month"], "total": CHUNK_COSTS[0] + CHUNK_COSTS[1]}
    ]
