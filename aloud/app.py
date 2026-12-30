import asyncio
import logging
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from aloud.config_store import connect, data_dir, get_config, update_config
from aloud.migrations import apply_migrations
from aloud.models import (
    CURATED_MODELS,
    dump_custom_models,
    model_options,
    parse_custom_models,
)
from aloud.openrouter import (
    GenerationUsage,
    OpenRouterAPIError,
    OpenRouterClient,
    OpenRouterError,
    SpeechStream,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = PROJECT_ROOT / "migrations"
STATIC_DIR = PROJECT_ROOT / "static"
TEMPLATES_DIR = PROJECT_ROOT / "templates"
CHUNK_CHARS = 2_000
RETRYABLE_STATUSES = frozenset({429, 500, 502, 503})
_SENTENCE_END = re.compile(r"[.!?](?:\s+|$)")
# A blank line (two newlines, optionally with horizontal whitespace between).
_PARAGRAPH_BREAK = re.compile(r"(?:\r?\n[^\S\r\n]*){2,}")
_WORD_BOUNDARY = re.compile(r"\s+")

logger = logging.getLogger(__name__)

_READING_COST = "(SELECT SUM(amount) FROM cost_events WHERE reading_id = r.id)"

_FRIENDLY_OPENROUTER_ERRORS: dict[int, str] = {
    400: "OpenRouter rejected the request.",
    402: "OpenRouter has no credits left for this request.",
    429: "OpenRouter is rate limiting requests — retry in a moment.",
}

_TEMPORARY_UPSTREAM = "OpenRouter temporarily unavailable — try again"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    directory = data_dir()
    directory.mkdir(parents=True, exist_ok=True)
    apply_migrations(directory / "aloud.db", MIGRATIONS_DIR)
    _backfill_missing_costs()
    yield


app = FastAPI(lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
templates = Jinja2Templates(directory=TEMPLATES_DIR)


class ConfigUpdate(BaseModel):
    key: str | None = None
    model: str | None = None
    voice: str | None = None
    theme: Literal["light", "dark"] | None = None
    custom_models: list[str] | None = None


class ReadingRequest(BaseModel):
    text: str
    model: str
    voice: str | None = None


def mask_key(key: str) -> str:
    return f"sk-or-…{key[-4:]}"


def _segments(text: str, boundary: re.Pattern[str]) -> list[str]:
    """Split ``text`` after each ``boundary`` match, keeping every separator."""
    segments: list[str] = []
    start = 0
    for match in boundary.finditer(text):
        segments.append(text[start : match.end()])
        start = match.end()
    if start < len(text):
        segments.append(text[start:])
    return segments


def _split_at_word_boundaries(text: str, limit: int) -> list[str]:
    """Cut an over-long segment at the last whitespace before ``limit``.

    The whitespace stays at the end of the preceding part, so concatenating the
    parts reproduces ``text``. With no whitespace to cut at (a single unbroken
    run), the segment is hard-cut at ``limit`` as the only possible fallback.
    """
    parts: list[str] = []
    remaining = text
    while len(remaining) > limit:
        boundary = None
        for match in _WORD_BOUNDARY.finditer(remaining[:limit]):
            if match.start() > 0:
                boundary = match.end()
        if boundary is None:
            boundary = limit
        parts.append(remaining[:boundary])
        remaining = remaining[boundary:]
    if remaining:
        parts.append(remaining)
    return parts


def split_text(text: str, limit: int = CHUNK_CHARS) -> list[str]:
    """Split Text into ordered chunks of at most ``limit`` characters.

    Boundaries are preferred in this order: a paragraph break (a blank-line
    separated block), then a sentence end, then the last word boundary before
    the limit. A segment with no boundary at all is hard-split at the limit so
    no emitted chunk can exceed it. Separators stay attached to the preceding
    chunk, so concatenating the result reproduces the Text exactly.
    """
    if limit <= 0:
        limit = CHUNK_CHARS

    units: list[str] = []
    for paragraph in _segments(text, _PARAGRAPH_BREAK):
        if len(paragraph) <= limit:
            units.append(paragraph)
            continue
        for sentence in _segments(paragraph, _SENTENCE_END):
            if len(sentence) <= limit:
                units.append(sentence)
            else:
                units.extend(_split_at_word_boundaries(sentence, limit))

    chunks: list[str] = []
    current = ""
    for unit in units:
        if current and len(current) + len(unit) > limit:
            chunks.append(current)
            current = ""
        current += unit
    if current:
        chunks.append(current)
    return chunks or [text]


def _input_max_characters(catalog_model: dict[str, Any]) -> int | None:
    """A catalog model's declared text-input ``max_characters``, if it publishes one.

    OpenRouter carries ``input_modalities`` as a list of modality entries; only
    the ``type == "text"`` entry describes the limit for the Text we send.
    """
    modalities = catalog_model.get("input_modalities")
    if not isinstance(modalities, list):
        return None
    for modality in modalities:
        if not isinstance(modality, dict) or modality.get("type") != "text":
            continue
        value = modality.get("max_characters")
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return None


def _chunk_limit(model: str, catalog: list[dict[str, Any]]) -> int:
    for catalog_model in catalog:
        if catalog_model.get("id") != model:
            continue
        limit = _input_max_characters(catalog_model)
        if limit is not None:
            return limit
    return CHUNK_CHARS


def get_custom_models() -> list[str]:
    return parse_custom_models(get_config().get("custom_models"))


def _get_reading(reading_id: str) -> dict[str, Any] | None:
    with connect() as db:
        row = db.execute(
            "SELECT r.id, r.text, r.model, r.voice, r.audio_path, r.generation_id, r.status, "
            f"r.created_at, {_READING_COST} AS cost "
            "FROM readings r WHERE r.id = ?",
            (reading_id,),
        ).fetchone()
    return dict(row) if row is not None else None


def record_cost_event(
    reading_id: str, model: str, generation_id: str | None, usage: GenerationUsage
) -> None:
    with connect() as db:
        db.execute(
            "INSERT INTO cost_events "
            "(reading_id, model, amount, chars, generation_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                reading_id,
                model,
                usage.cost,
                usage.input_characters,
                generation_id,
                datetime.now(UTC).isoformat(),
            ),
        )


COST_LOOKUP_RETRY_DELAYS = (1.0, 2.0, 4.0, 4.0, 8.0, 8.0)
_background_tasks: set[asyncio.Task[None]] = set()


def _track_background(coro: Any) -> None:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _lookup_usage_with_retries(api_key: str, generation_id: str) -> GenerationUsage | None:
    for delay in COST_LOOKUP_RETRY_DELAYS:
        await asyncio.sleep(delay)
        try:
            return await OpenRouterClient(api_key).generation_usage(generation_id)
        except OpenRouterAPIError as exc:
            if exc.status_code != 404:
                return None
        except Exception:
            return None
    return None


async def _cost_reading_with_retries(
    reading_id: str, model: str, generation_id: str, api_key: str
) -> None:
    usage = await _lookup_usage_with_retries(api_key, generation_id)
    if usage is None:
        return
    try:
        record_cost_event(reading_id, model, generation_id, usage)
    except Exception:
        logger.exception(
            "Could not record cost event for Reading %s generation %s.",
            reading_id,
            generation_id,
        )


async def cost_reading(
    reading_id: str, model: str, generation_id: str | None, api_key: str
) -> None:
    """Record the actual cost of a finished generation.

    OpenRouter's generation usage can take several seconds to become visible
    (404 meanwhile). A 404 is retried in the background so it never delays the
    completed audio, and the response eventually carries the Actual cost.
    Other lookup failures leave the reading costless; a cost event that cannot
    be written must surface.
    """
    if not generation_id:
        return
    try:
        usage = await OpenRouterClient(api_key).generation_usage(generation_id)
    except OpenRouterAPIError as exc:
        if exc.status_code == 404:
            _track_background(_cost_reading_with_retries(reading_id, model, generation_id, api_key))
        return
    except Exception:  # a failed lookup only leaves the reading costless
        return
    record_cost_event(reading_id, model, generation_id, usage)


def _backfill_missing_costs() -> None:
    """Retry costs for finished Readings whose first lookup arrived too early."""
    api_key = get_config().get("key")
    if not api_key:
        return
    with connect() as db:
        rows = db.execute(
            "SELECT r.id, r.model, r.generation_id FROM readings r "
            "WHERE r.generation_id IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM cost_events c "
            "WHERE c.reading_id = r.id AND c.generation_id = r.generation_id)"
        ).fetchall()
    for row in rows:
        _track_background(
            _cost_reading_with_retries(
                str(row["id"]), str(row["model"]), str(row["generation_id"]), api_key
            )
        )


def format_cost(value: float | None) -> str:
    """Render an actual cost without rounding a sub-cent amount away."""
    if value is None:
        return "—"
    text = f"{value:.6f}".rstrip("0")
    if text.endswith("."):
        text += "00"
    elif len(text.split(".")[1]) == 1:
        text += "0"
    return f"${text}"


def format_datetime(value: str) -> str:
    try:
        return datetime.fromisoformat(value).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return value


templates.env.filters["format_cost"] = format_cost
templates.env.filters["format_datetime"] = format_datetime


def config_response() -> dict[str, Any]:
    config = get_config()
    raw_key = config.get("key")
    return {
        "masked_key": mask_key(raw_key) if raw_key else None,
        "model": config.get("model"),
        "voice": config.get("voice"),
        "theme": config.get("theme", "light"),
    }


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/config")
def read_config() -> dict[str, Any]:
    return config_response()


@app.post("/api/config")
async def save_config(update: ConfigUpdate) -> dict[str, Any]:
    config = get_config()
    existing_key = config.get("key")
    existing_masked = mask_key(existing_key) if existing_key else None

    changes: dict[str, str] = {}
    if update.key is not None and update.key not in (existing_key, existing_masked):
        try:
            await OpenRouterClient(update.key).speech_catalog()
        except OpenRouterAPIError as exc:
            # Only an auth-ish answer means the key is bad; anything else is the
            # upstream having a bad day, and must not be reported as a bad key.
            if exc.status_code not in (400, 401, 403):
                raise HTTPException(status_code=503, detail=_TEMPORARY_UPSTREAM) from exc
            raise HTTPException(status_code=400, detail="OpenRouter rejected the API key") from exc
        except OpenRouterError as exc:
            raise HTTPException(status_code=503, detail=_TEMPORARY_UPSTREAM) from exc
        changes["key"] = update.key
    if update.model is not None:
        changes["model"] = update.model
    if update.voice is not None:
        changes["voice"] = update.voice
    if update.theme is not None:
        changes["theme"] = update.theme
    if update.custom_models is not None:
        custom_models: list[str] = []
        for model_id in update.custom_models:
            slug = model_id.strip()
            if not slug:
                raise HTTPException(status_code=400, detail="A custom model needs an id")
            if slug not in custom_models:
                custom_models.append(slug)
        # Validate ids against the catalog when it is reachable. A catalog
        # outage must not block saving; unknown models then just carry no
        # estimate until the catalog is available again.
        if custom_models:
            try:
                catalog = await OpenRouterClient(update.key or existing_key).speech_catalog()
            except OpenRouterError:
                catalog = None
            if catalog is not None:
                known = {
                    entry.get("id")
                    for entry in catalog
                    if isinstance(entry, dict) and isinstance(entry.get("id"), str)
                }
                unknown = [slug for slug in custom_models if slug not in known]
                if unknown:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Unknown OpenRouter model: {unknown[0]}",
                    )
        changes["custom_models"] = dump_custom_models(custom_models)

    if changes:
        update_config(changes)
    return config_response()


async def _open_chunk(
    api_key: str, request: ReadingRequest, text: str, *, retry: bool = False
) -> SpeechStream:
    """Open one chunk's speech request, retrying a transient failure once.

    Retry belongs to the chunking path: the single-request slice must make
    exactly one upstream call, just as it did before chunking existed.
    """
    try:
        return await OpenRouterClient(api_key).open_speech(
            model=request.model, text=text, voice=request.voice
        )
    except OpenRouterAPIError as exc:
        if not retry or exc.status_code not in RETRYABLE_STATUSES:
            raise _openrouter_http_error(exc.status_code) from exc

    try:
        return await OpenRouterClient(api_key).open_speech(
            model=request.model, text=text, voice=request.voice
        )
    except OpenRouterAPIError as retried:
        raise _openrouter_http_error(retried.status_code) from retried


def _openrouter_http_error(status_code: int) -> HTTPException:
    if status_code in _FRIENDLY_OPENROUTER_ERRORS:
        return HTTPException(
            status_code=status_code, detail=_FRIENDLY_OPENROUTER_ERRORS[status_code]
        )
    return HTTPException(status_code=502, detail="OpenRouter could not generate the audio.")


@app.post("/api/readings")
async def create_reading(request: ReadingRequest) -> StreamingResponse:
    api_key = get_config().get("key")
    if not api_key:
        raise HTTPException(
            status_code=400,
            detail="No OpenRouter API key is configured. Add a key on the Config page.",
        )

    voice = (request.voice or "").strip() or None
    if voice != request.voice:
        request = request.model_copy(update={"voice": voice})

    # Short Text keeps the pre-chunking single-request path exactly, including
    # no catalog round-trip: the chunk limit only matters once Text is long.
    chunks = [request.text]
    chunked = len(request.text) > CHUNK_CHARS
    if chunked:
        try:
            catalog = await _fetch_catalog()
        except OpenRouterError:
            catalog = []
        chunks = split_text(request.text, _chunk_limit(request.model, catalog))
    speech = await _open_chunk(api_key, request, chunks[0], retry=chunked)

    reading_id = str(uuid.uuid4())
    audio_path = Path("audio") / f"{reading_id}.mp3"
    audio_file = data_dir() / audio_path
    audio_file.parent.mkdir(parents=True, exist_ok=True)

    with connect() as db:
        db.execute(
            "INSERT INTO readings "
            "(id, text, model, voice, audio_path, generation_id, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                reading_id,
                request.text,
                request.model,
                request.voice,
                str(audio_path),
                speech.generation_id,
                "generating",
                datetime.now(UTC).isoformat(),
            ),
        )

    async def tee() -> AsyncIterator[bytes]:
        current: SpeechStream | None = speech
        pending_costs: list[tuple[str | None, str]] = []
        complete = False

        async def record_pending_costs() -> None:
            # Successful entries are removed so an abort never writes twice.
            while pending_costs:
                generation_id, model = pending_costs[0]
                await cost_reading(reading_id, model, generation_id, api_key)
                pending_costs.pop(0)

        try:
            with audio_file.open("wb") as handle:
                for index, chunk in enumerate(chunks):
                    if current is None:
                        current = await _open_chunk(api_key, request, chunk, retry=True)
                    stream = current
                    async for piece in stream:
                        handle.write(piece)
                        yield piece
                    if index == len(chunks) - 1:
                        # Every byte has been yielded. A client that goes away
                        # from here on must not lose the finished Reading.
                        complete = True
                    pending_costs.append((stream.generation_id, request.model))
                    await stream.aclose()
                    current = None
            # Look the costs up only after the final chunk has streamed, in
            # chunk order: never interleaved with live playback.
            #
            # Every byte has been delivered by now, so the Reading is finished
            # whatever costing does. A cost-write failure must never delete a
            # delivered Reading or its audio: mark it complete regardless (its
            # cost simply stays null) and log the failure at error level rather
            # than swallowing it. Only failures during streaming abort.
            try:
                await record_pending_costs()
            except Exception:
                logger.exception(
                    "Could not record cost events for Reading %s; "
                    "the Reading is complete but its cost is missing.",
                    reading_id,
                )
            finally:
                with connect() as db:
                    db.execute(
                        "UPDATE readings SET status = 'complete' WHERE id = ?", (reading_id,)
                    )
        finally:
            if current is not None:
                await current.aclose()
            if not complete:
                # A chunk that completed before a later failure was already
                # billed, so its cost event is immutable spend and must stay.
                # Record any lookups still pending, but never mask the abort
                # with a cost-write error, then remove only the Reading and
                # its audio file.
                try:
                    await record_pending_costs()
                except Exception:
                    pass
                with connect() as db:
                    db.execute("DELETE FROM readings WHERE id = ?", (reading_id,))
                audio_file.unlink(missing_ok=True)

    return StreamingResponse(tee(), media_type="audio/mpeg", headers={"X-Reading-Id": reading_id})


@app.get("/api/readings")
def list_readings() -> list[dict[str, Any]]:
    with connect() as db:
        rows = db.execute(
            "SELECT r.id, r.created_at, r.model, "
            f"{_READING_COST} AS cost "
            "FROM readings r ORDER BY r.created_at DESC"
        ).fetchall()
    return [dict(row) for row in rows]


@app.delete("/api/readings/{reading_id}")
def delete_reading(reading_id: str) -> Response:
    reading = _get_reading(reading_id)
    if reading is None:
        raise HTTPException(status_code=404, detail="Reading not found")

    with connect() as db:
        db.execute("DELETE FROM readings WHERE id = ?", (reading_id,))
    (data_dir() / reading["audio_path"]).unlink(missing_ok=True)
    return Response(status_code=204)


@app.get("/api/costs/monthly")
def monthly_costs() -> list[dict[str, Any]]:
    with connect() as db:
        rows = db.execute(
            "SELECT strftime('%Y-%m', created_at) AS month, SUM(amount) AS total "
            "FROM cost_events GROUP BY month ORDER BY month"
        ).fetchall()
    # Typical TTS spend is fractions of a cent, so no SQL rounding to cents:
    # six decimals only trims float noise from the REAL sum.
    return [{"month": month, "total": round(total, 6)} for month, total in rows]


@app.get("/api/readings/{reading_id}")
def reading_details(reading_id: str) -> dict[str, Any]:
    reading = _get_reading(reading_id)
    if reading is None:
        raise HTTPException(status_code=404, detail="Reading not found")

    reading["audio_available"] = (data_dir() / reading["audio_path"]).is_file()
    return reading


@app.get("/api/readings/{reading_id}/audio")
def reading_audio(reading_id: str, download: bool = False) -> FileResponse:
    reading = _get_reading(reading_id)
    if reading is None:
        raise HTTPException(status_code=404, detail="Reading not found")

    audio_file = data_dir() / reading["audio_path"]
    if not audio_file.is_file():
        raise HTTPException(status_code=410, detail="The audio for this reading is gone")

    return FileResponse(
        audio_file,
        media_type="audio/mpeg",
        filename=f"{reading_id}.mp3" if download else None,
    )


async def _fetch_catalog() -> list[dict[str, Any]]:
    """Fetch the speech catalog, raising openrouter.OpenRouterError if unreachable."""
    return await OpenRouterClient(get_config().get("key")).speech_catalog()


async def _models_with_catalog_status() -> tuple[list[dict[str, Any]], bool]:
    """Model options plus whether the live catalog was unreachable."""
    try:
        catalog = await _fetch_catalog()
    except OpenRouterError:
        return model_options([], get_custom_models()), True
    return model_options(catalog, get_custom_models()), False


@app.get("/api/models")
async def list_models(response: Response) -> list[dict[str, Any]]:
    models, catalog_error = await _models_with_catalog_status()
    if catalog_error:
        response.headers["X-Catalog-Error"] = "true"
    return models


async def _models_for_page() -> tuple[list[dict[str, Any]], bool]:
    """The catalog is a nicety on pages: fall back to the curated defaults."""
    return await _models_with_catalog_status()


def _selected_model(models: list[dict[str, Any]], slug: str | None) -> dict[str, Any] | None:
    for model in models:
        if model["slug"] == slug:
            return model
    return None


def _custom_models_for_page(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    custom_ids = set(get_custom_models())
    curated = {model.slug for model in CURATED_MODELS}
    return [
        model for model in models if model["slug"] in custom_ids and model["slug"] not in curated
    ]


def _voices_for(models: list[dict[str, Any]], slug: str | None) -> list[str]:
    for model in models:
        if model["slug"] == slug:
            return model["voices"]
    return []


def _page_context(request: Request) -> dict[str, Any]:
    config = config_response()
    return {"request": request, "config": config, "theme": config["theme"] or "light"}


@app.get("/config", response_class=HTMLResponse)
async def config_page(request: Request) -> HTMLResponse:
    context = _page_context(request)
    models, catalog_error = await _models_for_page()
    context.update(
        {
            "models": models,
            "catalog_error": catalog_error,
            "selected_model": _selected_model(models, context["config"]["model"]),
            "voices": _voices_for(models, context["config"]["model"]),
            "custom_models": _custom_models_for_page(models),
        }
    )
    return templates.TemplateResponse(request, "config.html", context)


@app.get("/", response_class=HTMLResponse)
@app.get("/generate", response_class=HTMLResponse)
def generate_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request, "generate.html", _page_context(request))


@app.get("/history", response_class=HTMLResponse)
def history_page(request: Request) -> HTMLResponse:
    context = _page_context(request)
    context["readings"] = _history_readings()
    return templates.TemplateResponse(request, "history.html", context)


def _history_readings() -> list[dict[str, Any]]:
    with connect() as db:
        rows = db.execute(
            "SELECT r.id, r.text, r.created_at, r.model, "
            f"{_READING_COST} AS cost "
            "FROM readings r ORDER BY r.created_at DESC"
        ).fetchall()
    return [dict(row) for row in rows]
