import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

PRICING_UNITS = ("per-char", "per-sec")


@dataclass(frozen=True)
class CuratedModel:
    slug: str
    name: str
    rate: float
    pricing_unit: str = "per-char"


CURATED_MODELS: tuple[CuratedModel, ...] = (
    CuratedModel("mistralai/voxtral-mini-tts-3-1", "Voxtral Mini TTS 3.1", 0.000013),
    CuratedModel("speechify/simba-3.5", "Speechify Simba 3.5", 0.000015),
    CuratedModel("qwen/qwen-audio-3.1-tts-plus", "Qwen Audio 3.1 TTS Plus", 0.00003),
    CuratedModel("elevenlabs/eleven-v4", "ElevenLabs Eleven v4", 0.00008),
)


def per_minute_estimate(rate: float, pricing_unit: str) -> float:
    if pricing_unit == "per-char":
        return rate * 1000
    if pricing_unit == "per-sec":
        return rate * 60
    raise ValueError(f"Unknown pricing unit: {pricing_unit}")


def parse_custom_models(value: str | None) -> list[str]:
    """Read the JSON custom-model id list stored in Config; ignore malformed entries.

    Older Config rows stored ``{id, rate, unit}`` objects; their ids are kept
    so existing installations migrate without a database change.
    """
    if not value:
        return []
    try:
        stored = json.loads(value)
    except json.JSONDecodeError:
        return []
    if not isinstance(stored, list):
        return []

    models: list[str] = []
    for entry in stored:
        if isinstance(entry, str):
            model_id = entry.strip()
        elif isinstance(entry, dict):
            raw_id = entry.get("id")
            model_id = raw_id.strip() if isinstance(raw_id, str) else ""
        else:
            continue
        if model_id and model_id not in models:
            models.append(model_id)
    return models


def dump_custom_models(models: Iterable[str]) -> str:
    ids: list[str] = []
    for model in models:
        model_id = str(model).strip()
        if model_id and model_id not in ids:
            ids.append(model_id)
    return json.dumps(ids, separators=(",", ":"))


def _rate(value: Any) -> float | None:
    """A pricing figure as a float, or None when it is not a usable number."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _catalog_pricing(catalog_model: dict[str, Any]) -> tuple[float, str] | None:
    """The catalog's rate + unit for a model, when it publishes TTS pricing.

    For speech models OpenRouter carries the spoken rate under
    ``pricing.completion`` (per character or per second, per the model's
    declared unit). ``pricing.prompt`` is the documented fallback. Other
    pricing keys are not guessed at.
    """
    pricing = catalog_model.get("pricing")
    if not isinstance(pricing, dict):
        return None

    unit = catalog_model.get("pricing_unit")
    if unit not in PRICING_UNITS:
        unit = "per-char"

    rate = _rate(pricing.get("completion"))
    if not rate:
        rate = _rate(pricing.get("prompt"))
    if not rate:
        return None
    return rate, unit


def _voice_values(parameters: Any) -> list[str]:
    if not isinstance(parameters, dict):
        return []
    voice = parameters.get("voice")
    if not isinstance(voice, dict):
        return []
    values = voice.get("values")
    if not isinstance(values, list):
        return []
    return [str(value) for value in values]


def _voices(catalog_model: dict[str, Any]) -> list[str]:
    """Voice ids from the speech catalog's output modality, or the legacy shape."""
    voices: list[str] = []
    modalities = catalog_model.get("output_modalities")
    if isinstance(modalities, list):
        for modality in modalities:
            if not isinstance(modality, dict) or modality.get("type") != "speech":
                continue
            for value in _voice_values(modality.get("supported_parameters")):
                if value not in voices:
                    voices.append(value)
    if voices:
        return voices
    return _voice_values(catalog_model.get("supported_parameters"))


def model_options(
    catalog: list[dict[str, Any]], custom_models: Iterable[str] = ()
) -> list[dict[str, Any]]:
    catalog_by_slug = {model.get("id"): model for model in catalog}
    options: list[dict[str, Any]] = []
    for curated in CURATED_MODELS:
        catalog_model = catalog_by_slug.get(curated.slug, {})
        rate, unit = curated.rate, curated.pricing_unit
        catalog_pricing = _catalog_pricing(catalog_model)
        if catalog_pricing is not None:
            rate, unit = catalog_pricing
        options.append(
            {
                "slug": curated.slug,
                "name": catalog_model.get("name", curated.name),
                "price_per_min_estimate": per_minute_estimate(rate, unit),
                "pricing_unit": unit,
                "voices": _voices(catalog_model),
            }
        )

    known = {option["slug"] for option in options}
    for custom in custom_models:
        slug = str(custom).strip()
        if not slug or slug in known:
            continue
        known.add(slug)
        catalog_model = catalog_by_slug.get(slug, {})
        catalog_pricing = _catalog_pricing(catalog_model)
        estimate: float | None = None
        unit: str | None = None
        if catalog_pricing is not None:
            rate, unit = catalog_pricing
            estimate = per_minute_estimate(rate, unit)
        options.append(
            {
                "slug": slug,
                "name": catalog_model.get("name", slug),
                "price_per_min_estimate": estimate,
                "pricing_unit": unit,
                "voices": _voices(catalog_model),
            }
        )
    return options
