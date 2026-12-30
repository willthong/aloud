"""Seam: the Config API — ``GET/POST /api/config`` and ``GET /api/models``.

Covered behaviour (SPEC.md "API surface" + ticket 2):

- ``GET /api/config`` returns ``{masked_key, model, voice, theme}``; the raw
  OpenRouter key is never in any response.
- ``POST /api/config`` accepts a fresh key, validates it with an OpenRouter
  catalog request carrying ``Authorization: Bearer <key>``, stores it, and a
  rejected key is not saved.
- Model, voice and theme survive saving and are read back.
- ``GET /api/models`` returns the documented bare array of model objects: the
  four curated slugs with their ``price_per_min_estimate`` (SPEC's per-char
  rate x 1,000 characters/min) and each model's voices from the catalog's
  ``supported_parameters.voice.values``. An unreachable catalog is not an
  error: the curated array is served with the ``X-Catalog-Error: true``
  response header (the body shape never changes).

OpenRouter is mocked at the httpx transport layer, so the app talks to a fake
network and no request leaves the process. The mock catalog deliberately omits
pricing: SPEC says curated rates come from the catalog "when available" and
fall back to its rate table, so the expected estimates below are the SPEC table
values (an independent source of truth), not numbers recomputed from the mock.
"""

import asyncio
import json
import time
from typing import Any, TypedDict

import httpx
import pytest
from fastapi.testclient import TestClient


class _CuratedModel(TypedDict):
    slug: str
    name: str
    voices: list[str]
    estimate: float


# SPEC "Curated TTS models": slug, name, catalog voices, and rate x 1,000.
# The estimate literals are written out so they come from SPEC, not from code.
MODELS: list[_CuratedModel] = [
    {
        "slug": "mistralai/voxtral-mini-tts-3-1",
        "name": "Voxtral Mini TTS 3.1",
        "voices": ["alloy", "echo"],
        "estimate": 0.013,  # 0.000013 per char x 1000
    },
    {
        "slug": "speechify/simba-3.5",
        "name": "Speechify Simba 3.5",
        "voices": ["george", "oliver"],
        "estimate": 0.015,  # 0.000015 per char x 1000
    },
    {
        "slug": "qwen/qwen-audio-3.1-tts-plus",
        "name": "Qwen Audio 3.1 TTS Plus",
        "voices": ["cherry", "ethan"],
        "estimate": 0.030,  # 0.00003 per char x 1000
    },
    {
        "slug": "elevenlabs/eleven-v4",
        "name": "ElevenLabs Eleven v4",
        "voices": ["rachel", "adam"],
        "estimate": 0.080,  # 0.00008 per char x 1000
    },
]

# The speech catalog as OpenRouter returns it: voice enums under each speech
# output modality, and no pricing (forcing the SPEC-table fallback).
CATALOG = {
    "data": [
        {
            "id": model["slug"],
            "name": model["name"],
            "output_modalities": [
                {
                    "type": "speech",
                    "supported_parameters": {"voice": {"values": model["voices"]}},
                }
            ],
        }
        for model in MODELS
    ]
    + [
        {
            "id": "acme/quick-tts",
            "name": "Acme Quick TTS",
            "pricing_unit": "per-char",
            "pricing": {"completion": 0.0002},
            "output_modalities": [
                {"type": "speech", "supported_parameters": {"voice": {"values": ["quick"]}}}
            ],
        },
        {
            "id": "acme/by-the-second",
            "name": "Acme By The Second",
            "pricing_unit": "per-sec",
            "pricing": {"completion": 0.00005},
            "output_modalities": [
                {"type": "speech", "supported_parameters": {"voice": {"values": ["second"]}}}
            ],
        },
        {
            "id": "acme/unpriced-tts",
            "name": "Acme Unpriced TTS",
            "output_modalities": [
                {"type": "speech", "supported_parameters": {"voice": {"values": ["plain"]}}}
            ],
        },
    ]
}


class _Upstream:
    """Requests the app made to the fake OpenRouter, and keys it rejects."""

    def __init__(self) -> None:
        self.bearer_tokens: list[str] = []
        self.rejected_keys: set[str] = set()
        self.catalog: Any = CATALOG
        self.catalog_status = 200


UPSTREAM = _Upstream()


def _openrouter(request: httpx.Request) -> httpx.Response:
    if request.url.host != "openrouter.ai":
        return httpx.Response(404, json={"error": {"message": "unexpected host"}})
    if request.method != "GET" or request.url.path not in (
        "/api/v1/models",
        "/api/v1/audio/speech/models",
    ):
        return httpx.Response(404, json={"error": {"message": "not mocked"}})

    token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    UPSTREAM.bearer_tokens.append(token)
    if token in UPSTREAM.rejected_keys:
        return httpx.Response(401, json={"error": {"code": 401, "message": "invalid api key"}})
    if UPSTREAM.catalog_status != 200:
        return httpx.Response(
            UPSTREAM.catalog_status,
            json={"error": {"code": UPSTREAM.catalog_status, "message": "catalog unavailable"}},
        )
    return httpx.Response(200, json=UPSTREAM.catalog)


@pytest.fixture
def client(tmp_path, monkeypatch, transport_injector):
    monkeypatch.setenv("ALOUD_DATA_DIR", str(tmp_path))
    UPSTREAM.bearer_tokens.clear()
    UPSTREAM.rejected_keys.clear()
    UPSTREAM.catalog = CATALOG
    UPSTREAM.catalog_status = 200
    transport_injector.install(_openrouter)

    from aloud.app import app

    with TestClient(app) as test_client:
        yield test_client


def test_fresh_config_has_the_documented_shape_and_no_key(client):
    response = client.get("/api/config")

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"masked_key", "model", "voice", "theme"}
    assert body["masked_key"] in (None, "")


def test_saving_a_key_masks_it_and_persists_model_voice_and_theme(client):
    raw_key = "sk-or-v1-0123456789abcdefghijklmnopqrstuvwxyz"
    response = client.post(
        "/api/config",
        json={
            "key": raw_key,
            "model": "speechify/simba-3.5",
            "voice": "george",
            "theme": "dark",
        },
    )

    assert response.status_code == 200

    body = client.get("/api/config").json()
    assert body["model"] == "speechify/simba-3.5"
    assert body["voice"] == "george"
    assert body["theme"] == "dark"

    masked_key = body["masked_key"]
    assert masked_key != raw_key
    assert masked_key.endswith(raw_key[-4:])
    assert len(masked_key) < len(raw_key)

    # The raw key never round-trips, on save or on read.
    assert raw_key not in response.text
    assert raw_key not in client.get("/api/config").text


def test_saving_a_fresh_key_validates_it_against_the_catalog(client):
    raw_key = "sk-or-v1-valid-key-abcdef"
    response = client.post("/api/config", json={"key": raw_key})

    assert response.status_code == 200
    # Validation is a real catalog request authenticated with the new key.
    assert raw_key in UPSTREAM.bearer_tokens
    assert client.get("/api/config").json()["masked_key"].endswith(raw_key[-4:])


def test_rejected_key_is_not_saved(client):
    bad_key = "sk-or-v1-revoked-key-9999"
    UPSTREAM.rejected_keys.add(bad_key)

    response = client.post("/api/config", json={"key": bad_key})

    # A validation failure must be a rejection, not an unimplemented route.
    assert response.status_code in (400, 401, 422)
    body = client.get("/api/config").json()
    assert body["masked_key"] in (None, "")
    assert bad_key not in response.text
    assert bad_key not in client.get("/api/config").text


def test_key_validation_reports_a_transient_catalog_failure_as_temporary(client):
    UPSTREAM.catalog_status = 503

    response = client.post("/api/config", json={"key": "sk-or-v1-transient-1234"})

    # A 503 says nothing about the key: report the outage, not a rejection.
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert "temporarily unavailable" in detail.lower()
    assert "rejected" not in detail.lower()
    assert client.get("/api/config").json()["masked_key"] in (None, "")


def test_model_voice_and_theme_persist_across_separate_saves(client):
    assert client.post("/api/config", json={"key": "sk-or-v1-persist-1234"}).status_code == 200
    assert (
        client.post(
            "/api/config",
            json={"model": "elevenlabs/eleven-v4", "voice": "rachel"},
        ).status_code
        == 200
    )
    assert client.post("/api/config", json={"theme": "light"}).status_code == 200

    body = client.get("/api/config").json()
    assert body["model"] == "elevenlabs/eleven-v4"
    assert body["voice"] == "rachel"
    assert body["theme"] == "light"
    assert body["masked_key"].endswith("1234")


def test_models_lists_curated_slugs_with_estimates_and_catalog_voices(client):
    response = client.get("/api/models")

    assert response.status_code == 200
    body = response.json()
    assert isinstance(body, list)
    assert response.headers.get("X-Catalog-Error") != "true"
    listed = {model["slug"]: model for model in body}
    assert set(listed) == {model["slug"] for model in MODELS}
    assert len(body) == len(MODELS)

    for expected in MODELS:
        model = listed[expected["slug"]]
        assert model["name"] == expected["name"]
        assert model["pricing_unit"] == "per-char"
        assert model["price_per_min_estimate"] == pytest.approx(expected["estimate"], abs=1e-9)
        assert sorted(model["voices"]) == sorted(expected["voices"])


def test_models_falls_back_to_curated_when_the_catalog_is_unreachable(client):
    UPSTREAM.catalog_status = 503

    response = client.get("/api/models")

    assert response.status_code == 200
    body = response.json()
    assert isinstance(body, list)
    assert response.headers.get("X-Catalog-Error") == "true"
    assert {model["slug"] for model in body} == {model["slug"] for model in MODELS}
    for expected in MODELS:
        found = next(model for model in body if model["slug"] == expected["slug"])
        assert found["price_per_min_estimate"] == pytest.approx(expected["estimate"], abs=1e-9)


def test_config_page_keeps_its_dropdown_when_the_catalog_is_unreachable(client):
    UPSTREAM.catalog_status = 503

    page = client.get("/config")
    assert page.status_code == 200
    assert 'id="model"' in page.text
    assert "speechify/simba-3.5" in page.text
    assert "catalog unavailable" in page.text.lower()


def test_custom_models_are_saved_by_id_with_catalog_estimates_and_removable(client):
    custom_models = ["acme/quick-tts", "acme/by-the-second"]
    saved = client.post("/api/config", json={"custom_models": custom_models})
    assert saved.status_code == 200

    # The Config response shape is unchanged: custom models are not the raw key
    # surface and are listed through /api/models.
    assert set(client.get("/api/config").json()) == {
        "masked_key",
        "model",
        "voice",
        "theme",
    }

    listed = {model["slug"]: model for model in client.get("/api/models").json()}
    assert set(listed) == {model["slug"] for model in MODELS} | {
        "acme/quick-tts",
        "acme/by-the-second",
    }

    quick = listed["acme/quick-tts"]
    assert quick["name"] == "Acme Quick TTS"
    assert quick["pricing_unit"] == "per-char"
    assert quick["price_per_min_estimate"] == pytest.approx(0.2, abs=1e-9)
    assert quick["voices"] == ["quick"]

    by_second = listed["acme/by-the-second"]
    assert by_second["name"] == "Acme By The Second"
    assert by_second["pricing_unit"] == "per-sec"
    assert by_second["price_per_min_estimate"] == pytest.approx(0.003, abs=1e-9)

    # Removing is saving the list without the model.
    removed = client.post("/api/config", json={"custom_models": [custom_models[0]]})
    assert removed.status_code == 200
    remaining = {model["slug"] for model in client.get("/api/models").json()}
    assert "acme/quick-tts" in remaining
    assert "acme/by-the-second" not in remaining


def test_unknown_custom_model_is_rejected_when_the_catalog_is_reachable(client):
    response = client.post("/api/config", json={"custom_models": ["acme/does-not-exist"]})

    assert response.status_code == 400
    assert "Unknown OpenRouter model" in response.json()["detail"]
    listed = {model["slug"] for model in client.get("/api/models").json()}
    assert "acme/does-not-exist" not in listed


def test_custom_model_without_catalog_pricing_has_no_estimate(client):
    assert (
        client.post("/api/config", json={"custom_models": ["acme/unpriced-tts"]}).status_code == 200
    )

    listed = {model["slug"]: model for model in client.get("/api/models").json()}
    unpriced = listed["acme/unpriced-tts"]
    assert unpriced["name"] == "Acme Unpriced TTS"
    assert unpriced["price_per_min_estimate"] is None
    assert unpriced["pricing_unit"] is None
    assert unpriced["voices"] == ["plain"]


def test_legacy_custom_model_objects_migrate_to_ids():
    from aloud.models import dump_custom_models, parse_custom_models

    legacy = json.dumps(
        [
            {"id": "acme/quick-tts", "rate": 0.0002, "unit": "per-char"},
            "acme/by-the-second",
            {"id": "  "},
            {"rate": 0.1},
        ]
    )
    assert parse_custom_models(legacy) == ["acme/quick-tts", "acme/by-the-second"]
    assert json.loads(dump_custom_models(["acme/quick-tts", "acme/quick-tts", " acme/x "])) == [
        "acme/quick-tts",
        "acme/x",
    ]


def test_catalog_pricing_wins_over_the_curated_rate_and_unit(client):
    UPSTREAM.catalog = {
        "data": [
            {
                "id": "speechify/simba-3.5",
                "name": "Speechify Simba 3.5",
                "pricing_unit": "per-sec",
                # For TTS the catalog carries the rate under "completion".
                "pricing": {"completion": 0.001},
                "output_modalities": [
                    {
                        "type": "speech",
                        "supported_parameters": {"voice": {"values": ["george", "oliver"]}},
                    }
                ],
            }
        ]
    }

    listed = {model["slug"]: model for model in client.get("/api/models").json()}
    speechify = listed["speechify/simba-3.5"]
    assert speechify["pricing_unit"] == "per-sec"
    # 0.001 per second x 60 seconds per minute.
    assert speechify["price_per_min_estimate"] == pytest.approx(0.06, abs=1e-9)

    # The other curated models still fall back to the SPEC rate table.
    assert listed["elevenlabs/eleven-v4"]["price_per_min_estimate"] == pytest.approx(0.08, abs=1e-9)


@pytest.mark.parametrize(
    ("pricing", "expected_estimate"),
    [
        # TTS publishes the spoken rate under "completion"; the prompt rate is
        # a different (here 4x lower) figure and must not be guessed at.
        ({"prompt": 0.00002, "completion": 0.00008}, 0.08),
        # No completion rate: the prompt figure is the documented fallback.
        ({"prompt": 0.00003}, 0.03),
        # A zero completion rate is no rate at all.
        ({"prompt": 0.000015, "completion": 0}, 0.015),
    ],
)
def test_the_catalog_rate_is_decoded_from_completion_then_prompt(
    client, pricing, expected_estimate
):
    UPSTREAM.catalog = {
        "data": [
            {
                "id": "speechify/simba-3.5",
                "name": "Speechify Simba 3.5",
                "pricing": pricing,
                "output_modalities": [
                    {
                        "type": "speech",
                        "supported_parameters": {"voice": {"values": ["george", "oliver"]}},
                    }
                ],
            }
        ]
    }

    listed = {model["slug"]: model for model in client.get("/api/models").json()}
    assert listed["speechify/simba-3.5"]["price_per_min_estimate"] == pytest.approx(
        expected_estimate, abs=1e-9
    )


def test_post_config_rejects_a_theme_outside_light_and_dark(client):
    response = client.post("/api/config", json={"theme": "solarized"})

    assert response.status_code in (400, 422)
    assert client.get("/api/config").json()["theme"] == "light"


def test_catalog_reads_run_concurrently_instead_of_blocking_the_loop(
    tmp_path, monkeypatch, transport_injector
):
    # A blocking catalog fetch inside an async handler would freeze every other
    # request for up to the client timeout. Two overlapping catalog reads must
    # finish in roughly one upstream delay, not two.
    from aloud.app import MIGRATIONS_DIR
    from aloud.app import app as fastapi_app
    from aloud.migrations import apply_migrations

    monkeypatch.setenv("ALOUD_DATA_DIR", str(tmp_path))
    apply_migrations(tmp_path / "aloud.db", MIGRATIONS_DIR)

    async def slow_openrouter(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.1)
        return httpx.Response(200, json=CATALOG)

    transport_injector.install(slow_openrouter)

    async def scenario() -> tuple[httpx.Response, ...]:
        transport = httpx.ASGITransport(app=fastapi_app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://aloud.test"
        ) as async_client:
            return await asyncio.gather(
                async_client.get("/api/models"), async_client.get("/api/models")
            )

    started = time.perf_counter()
    responses = asyncio.run(scenario())
    elapsed = time.perf_counter() - started

    assert [response.status_code for response in responses] == [200, 200]
    assert elapsed < 0.19  # overlapping 0.1s fetches, not a 0.2s block
