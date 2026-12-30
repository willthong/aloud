"""Seam: the three Jinja2 pages served by the app, and the static assets they load.

Covered behaviour (SPEC.md "Pages", tickets 2/3/4/6):

- ``GET /config`` serves the Config page: a key field, a model dropdown (whose
  per-minute figure is an "estimate", per GLOSSARY "Per-minute estimate"), and
  a theme toggle.
- ``GET /`` (and ``/generate``) serves the Generate page: a textarea, a container the live
  playback / wavesurfer player mounts into, and a download control.
- ``GET /history`` serves the History page: a readings table container, native
  ``<details>`` text expansion, and the monthly cost chart container.
- Every page uses the local Material 3 CSS design system and a left navigation
  rail; the Generate page also pins wavesurfer.js v7 and the History page pins
  Chart.js, as SPEC "Assets pinned" requires. Pages carry no build step, so the
  assets are plain ``/static`` files: the ones the pages reference are served
  with 200.
- Generate and History stay locked until an OpenRouter API key has been saved.

The pages are rendered HTML, so markers are deliberately few and stable: form
field names, element ids the vanilla JS mounts into, and CDN URL prefixes. The
OpenRouter catalog is mocked at the httpx transport layer (the same injection
point ``tests/test_config.py`` uses) so a page may call ``/api/models`` while
rendering without any request leaving the process.
"""

import re

import httpx
import pytest
from fastapi.testclient import TestClient

CATALOG = {
    "data": [
        {
            "id": "speechify/simba-3.5",
            "name": "Speechify Simba 3.5",
            "output_modalities": [
                {
                    "type": "speech",
                    "supported_parameters": {"voice": {"values": ["george", "oliver"]}},
                }
            ],
        },
        {
            "id": "elevenlabs/eleven-v4",
            "name": "ElevenLabs Eleven v4",
            "output_modalities": [
                {
                    "type": "speech",
                    "supported_parameters": {"voice": {"values": ["rachel", "adam"]}},
                }
            ],
        },
        {
            "id": "acme/quick-tts",
            "name": "Acme Quick TTS",
            "pricing": {"completion": 0.0002},
            "pricing_unit": "per-char",
            "output_modalities": [
                {"type": "speech", "supported_parameters": {"voice": {"values": ["quick"]}}}
            ],
        },
    ]
}


def _openrouter(request: httpx.Request) -> httpx.Response:
    if request.url.host != "openrouter.ai":
        return httpx.Response(404, json={"error": {"message": "unexpected host"}})
    if request.method == "GET" and request.url.path in (
        "/api/v1/models",
        "/api/v1/audio/speech/models",
    ):
        return httpx.Response(200, json=CATALOG)
    return httpx.Response(404, json={"error": {"message": "not mocked"}})


@pytest.fixture
def client(tmp_path, monkeypatch, transport_injector):
    monkeypatch.setenv("ALOUD_DATA_DIR", str(tmp_path))
    transport_injector.install(_openrouter)

    from aloud.app import app

    with TestClient(app) as test_client:
        yield test_client


def _field(html: str, name: str) -> bool:
    """True when the page has a form control identified ``name`` (id or name)."""
    return re.search(rf'\b(?:id|name)="{name}"', html) is not None


def test_config_page_serves_key_field_model_dropdown_and_estimate(client):
    response = client.get("/config")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    html = response.text

    assert _field(html, "key"), "Config page needs a key field"
    assert _field(html, "model"), "Config page needs a model dropdown"
    assert _field(html, "voice"), "Config page needs a voice picker"
    assert '<select id="voice"' in html, "catalog voices must stay a dropdown"
    assert _field(html, "voice-custom"), "Config needs an optional custom voice field"
    # Native controls styled as Material 3, not inert custom elements.
    assert "<input" in html and 'id="key"' in html
    assert "<select" in html and 'id="model"' in html
    assert "<md-" not in html
    # GLOSSARY: the per-minute figure is always labelled an estimate.
    assert "estimate" in html.lower()
    # Custom models are added by OpenRouter model id only; rate/unit are not
    # user-supplied, and Save Config sits below the whole page.
    assert _field(html, "custom-model-id"), "Config page needs a custom model id field"
    assert _field(html, "custom-model-rate") is False
    assert _field(html, "custom-model-unit") is False
    assert 'id="custom-models-list"' in html, "Config page needs a custom model list"
    assert html.index('id="custom-models-list"') < html.index('id="config-save"')
    assert "Rate unit" not in html
    assert "Voices come from the selected model" not in html


def test_live_playback_continues_instead_of_restarting_from_zero(client):
    # The live phase is continuous: incoming bytes append to one MediaSource
    # where mp3 is supported. The blob fallback resumes at the previous
    # position on loadedmetadata, never restarting playback from zero.
    script = client.get("/static/app.js").text
    assert "MediaSource" in script
    assert "audio/mpeg" in script
    assert "liveAudio.currentTime = 0" not in script
    assert "liveAudio.currentTime =" in script  # fallback continuity resume


def test_generate_page_serves_textarea_player_container_and_download(client):
    assert client.post("/api/config", json={"key": "sk-or-v1-pagekey-1234"}).status_code == 200
    response = client.get("/")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    html = response.text

    assert "<textarea" in html, "Generate page needs a textarea for the Text"
    assert 'id="player"' in html, "Generate page needs a container the player mounts into"
    assert _field(html, "download") or 'id="download"' in html, (
        "Generate page needs a download control"
    )
    # GLOSSARY: live playback is minimal (no seeking); the navigable player mounts later.
    live_audio = re.search(r"<audio[^>]*id=\"live-audio\"[^>]*>", html)
    assert live_audio is not None
    assert "controls" not in live_audio.group(0)
    # Minimal non-seeking controls exist for the live phase: pause/resume and
    # abort, wired in the shared script through an AbortController.
    assert 'id="live-toggle"' in html, "Live playback needs a Pause/Resume control"
    assert 'id="live-abort"' in html, "Live playback needs an Abort control"
    assert 'id="player-toggle"' in html, "Navigable playback needs Play/Pause"
    assert "dragToSeek" in client.get("/static/app.js").text
    script = client.get("/static/app.js").text
    assert "AbortController" in script
    assert 'byId("live-toggle")' in script
    assert 'byId("live-abort")' in script
    assert 'aria-label="Navigable playback"' in html
    assert "Generating" in html


def test_history_page_serves_table_details_and_cost_chart(client):
    assert client.post("/api/config", json={"key": "sk-or-v1-pagekey-1234"}).status_code == 200
    response = client.get("/history")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    html = response.text

    assert 'id="readings"' in html or "<table" in html, "History page needs a readings table"
    # With no readings yet the page renders the empty state; the native
    # <details> expansion lives in each server-rendered row.
    assert "No readings yet." in html
    assert 'id="cost-chart"' in html, "History page needs a monthly cost chart container"
    # Play reuses the navigable waveform player, not a bare hidden <audio controls>.
    assert 'id="history-waveform"' in html
    assert 'id="history-player"' not in html
    assert "Monthly cost" in html


def test_generate_and_history_are_locked_until_a_key_is_saved(client):
    generate = client.get("/").text
    history = client.get("/history").text

    assert "Generate is locked" in generate
    assert "Go to Config" in generate
    assert 'id="text"' not in generate
    assert "History is locked" in history
    assert "Go to Config" in history
    assert 'id="cost-chart"' not in history


@pytest.mark.parametrize("path", ["/", "/generate", "/config", "/history"])
def test_every_page_uses_local_material_3_css_and_offers_a_theme_toggle(client, path):
    html = client.get(path).text

    assert 'href="/static/app.css"' in html, f"{path} must load the local Material 3 stylesheet"
    assert "@material/web" not in html, "pages must not depend on the broken Material CDN module"
    assert 'id="theme-toggle"' in html, f"{path} needs a theme toggle control"
    assert 'class="rail"' in html, f"{path} needs the left navigation rail"
    # Nav order is Generate, History, Config (Config last).
    hrefs = re.findall(
        r'class="rail-item"[^>]*href="([^"]+)"|href="([^"]+)"[^>]*class="rail-item"', html
    )
    ordered = [a or b for a, b in hrefs]
    assert ordered == ["/", "/history", "/config"], f"{path} nav order was {ordered}"


def test_generate_page_pins_wavesurfer_7_and_history_pins_chartjs(client):
    generate = client.get("/").text
    assert re.search(r"cdn\.jsdelivr\.net/npm/wavesurfer\.js@7\.\d+\.\d+", generate), (
        "Generate page must load a pinned wavesurfer.js v7"
    )

    history = client.get("/history").text
    assert re.search(r"cdn\.jsdelivr\.net/npm/chart\.js@\d+\.\d+\.\d+", history), (
        "History page must load a pinned Chart.js"
    )


def test_static_assets_the_pages_reference_are_served(client):
    for path in ("/", "/config", "/history"):
        html = client.get(path).text
        assert 'src="/static/app.js"' in html, f"{path} must load the shared static script"

    response = client.get("/static/app.js")
    assert response.status_code == 200
    assert "javascript" in response.headers["content-type"]


def test_config_page_renders_saved_custom_models_in_the_dropdown_and_list(client):
    saved = client.post("/api/config", json={"custom_models": ["acme/quick-tts"]})
    assert saved.status_code == 200

    html = client.get("/config").text

    assert 'value="acme/quick-tts"' in html, "custom model must be in the server-rendered select"
    assert 'data-remove-custom-model="acme/quick-tts"' in html, (
        "custom model needs a remove control"
    )
    # Its estimate comes from OpenRouter's catalog pricing, not user input.
    assert "~$0.200/min (estimate)" in html
    assert "Rate unit" not in html


def test_history_page_server_renders_reading_rows_not_a_client_template(client):
    from aloud.config_store import connect

    assert client.post("/api/config", json={"key": "sk-or-v1-history-1234"}).status_code == 200
    empty = client.get("/history").text
    assert "No readings yet." in empty
    assert not re.search(r'id="history-empty"[^>]*hidden', empty)

    reading_id = "66666666-6666-4666-8666-666666666666"
    with connect() as db:
        db.execute(
            "INSERT INTO readings "
            "(id, text, model, voice, audio_path, generation_id, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                reading_id,
                "Server rendered reading text.",
                "speechify/simba-3.5",
                "george",
                f"audio/{reading_id}.mp3",
                "gen-server-rendered",
                "complete",
                "2025-04-01T09:00:00+00:00",
            ),
        )

    html = client.get("/history").text

    # The row, its Text, its actions and its download link are in the HTML.
    assert f'data-reading-id="{reading_id}"' in html
    assert "<details" in html
    assert "Server rendered reading text." in html
    assert f"/api/readings/{reading_id}/audio?download=true" in html
    assert 'data-action="delete"' in html
    assert 'data-action="play"' in html
    # The empty state is present but hidden once rows exist.
    assert re.search(r'id="history-empty"[^>]*hidden', html)
    assert 'id="reading-row-template"' not in html


def test_config_page_headlines_the_converted_per_minute_estimate(client, monkeypatch):
    monkeypatch.setattr(
        "tests.test_pages.CATALOG",
        {
            "data": [
                {
                    "id": "speechify/simba-3.5",
                    "name": "Speechify Simba 3.5",
                    "pricing_unit": "per-sec",
                    "pricing": {"completion": 0.001},
                    "output_modalities": [
                        {
                            "type": "speech",
                            "supported_parameters": {"voice": {"values": ["george"]}},
                        }
                    ],
                }
            ]
        },
    )
    assert client.post("/api/config", json={"model": "speechify/simba-3.5"}).status_code == 200

    html = client.get("/config").text

    # The model dropdown shows the converted per-minute estimate.
    assert "~$0.060/min (estimate)" in html
    model_select = re.search(r'<select[^>]*id="model".*?</select>', html, re.DOTALL)
    assert model_select is not None
    assert "per-sec" not in model_select.group(0)
    assert "(estimate)" in model_select.group(0)
    assert "Rate unit" not in html


def test_config_key_input_is_empty_and_saved_key_is_only_a_helper(client):
    raw_key = "sk-or-v1-secret-key-9876"
    assert client.post("/api/config", json={"key": raw_key}).status_code == 200

    html = client.get("/config").text

    key_input = re.search(r'<input[^>]*id="key"[^>]*>', html, re.DOTALL)
    assert key_input is not None
    assert "value=" not in key_input.group(0)
    assert raw_key not in html
    assert "sk-or-…9876" in html


def test_history_chart_formats_month_labels_as_nov_2026(client):
    assert client.post("/api/config", json={"key": "sk-or-v1-pagekey-1234"}).status_code == 200
    script = client.get("/static/app.js").text

    assert "function formatMonthLabel" in script
    assert "labels: monthly.map((bucket) => formatMonthLabel(bucket.month))" in script
    assert '"Nov"' in script


def test_navigable_player_reports_ready_only_after_the_ready_event(client):
    script = client.get("/static/app.js").text
    mount = script[
        script.index("function renderPlayerUnavailable") : script.index("/* Config page")
    ]
    ready_handler = mount.index('on("ready"')
    # "Ready" is set inside the ready handler, never straight after create.
    assert "setStatus(status, readyMessage)" not in mount[:ready_handler]
    assert "setStatus(status, readyMessage)" in mount[ready_handler : mount.index('on("error"')]
    # A failed load renders the non-seekable fallback, not a ready label over
    # an empty waveform. History Play shares this path.
    assert 'on("error"' in mount
    assert "Player unavailable" in mount


def test_theme_persist_failures_are_reported_on_every_page(client):
    for path in ("/", "/config", "/history"):
        assert 'id="app-status"' in client.get(path).text, (
            f"{path} needs the shared status container for theme failures"
        )

    script = client.get("/static/app.js").text
    init_theme = script[
        script.index("let themeStatusTimer") : script.index("/* Shared navigable playback")
    ]
    # No dependency on a Config-only element; failures are logged, shown in the
    # shared container, and the applied theme is reverted.
    assert 'byId("config-status")' not in init_theme
    assert "console.warn" in init_theme
    assert 'byId("app-status")' in init_theme
    assert "applyTheme(previous)" in init_theme
