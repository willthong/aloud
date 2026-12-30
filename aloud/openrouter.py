import asyncio
from collections.abc import AsyncIterator
from typing import Any

import httpx

OPENROUTER_BASE_URL = "https://openrouter.ai"
SPEECH_MODELS_PATH = "/api/v1/audio/speech/models"
GENERAL_MODELS_PATH = "/api/v1/models"


class OpenRouterError(Exception):
    """An OpenRouter request could not be completed."""


class OpenRouterAPIError(OpenRouterError):
    """OpenRouter answered a request with a non-success status."""

    def __init__(self, status_code: int, detail: str | None = None) -> None:
        self.status_code = status_code
        self.detail = detail
        message = f"OpenRouter request failed with status {status_code}"
        if detail:
            message = f"{message}: {detail}"
        super().__init__(message)


class GenerationUsage:
    """OpenRouter's reported usage for one completed generation."""

    def __init__(self, cost: float, input_characters: int) -> None:
        self.cost = cost
        self.input_characters = input_characters


class SpeechStream:
    """An in-flight speech response, streamed and holding its generation id."""

    def __init__(self, response: httpx.Response, client: httpx.AsyncClient) -> None:
        self._response = response
        self._client = client
        self.generation_id = response.headers.get("X-Generation-Id")

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._response.aiter_bytes():
            yield chunk

    async def aclose(self) -> None:
        await self._response.aclose()
        await self._client.aclose()


def _error_detail(response: httpx.Response) -> str | None:
    """OpenRouter's error message from a JSON error body, when it has one."""
    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
    return None


def _merge_pricing(catalog: list[dict[str, Any]], pricing_catalog: list[Any]) -> None:
    """Copy advertised pricing from the general models catalog onto speech models."""
    pricing_by_id = {
        entry.get("id"): entry
        for entry in pricing_catalog
        if isinstance(entry, dict) and isinstance(entry.get("id"), str)
    }
    for model in catalog:
        if not isinstance(model, dict):
            continue
        source = pricing_by_id.get(model.get("id"))
        if source is None:
            continue
        for field in ("pricing", "pricing_unit"):
            if field not in model and field in source:
                model[field] = source[field]


class OpenRouterClient:
    def __init__(self, api_key: str | None = None) -> None:
        self._api_key = api_key

    async def speech_catalog(self) -> list[dict[str, Any]]:
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
        async with httpx.AsyncClient(base_url=OPENROUTER_BASE_URL, timeout=10.0) as client:

            async def get(path: str, params: dict[str, str] | None = None) -> httpx.Response | None:
                try:
                    return await client.get(path, params=params, headers=headers)
                except httpx.HTTPError:
                    return None

            # The speech catalog has voices and limits but no pricing; the
            # general models catalog carries pricing. Fetch both concurrently;
            # pricing is best-effort so an outage cannot hide voices or block
            # saving a key.
            response, pricing_response = await asyncio.gather(
                get(SPEECH_MODELS_PATH),
                get(GENERAL_MODELS_PATH, {"output_modalities": "speech"}),
            )
            if response is None:
                raise OpenRouterError("OpenRouter request failed")
            if response.status_code != 200:
                raise OpenRouterAPIError(response.status_code, _error_detail(response))

            try:
                catalog = response.json().get("data")
            except ValueError as exc:
                raise OpenRouterError("OpenRouter returned an unexpected catalog") from exc
            if not isinstance(catalog, list):
                raise OpenRouterError("OpenRouter returned an unexpected catalog")

            if pricing_response is not None and pricing_response.status_code == 200:
                try:
                    pricing_catalog = pricing_response.json().get("data")
                except ValueError:
                    pricing_catalog = None
                if isinstance(pricing_catalog, list):
                    _merge_pricing(catalog, pricing_catalog)
        return catalog

    async def generation_usage(self, generation_id: str) -> GenerationUsage:
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
        async with httpx.AsyncClient(base_url=OPENROUTER_BASE_URL, timeout=10.0) as client:
            try:
                response = await client.get(
                    "/api/v1/generation", params={"id": generation_id}, headers=headers
                )
            except httpx.HTTPError as exc:
                raise OpenRouterError("OpenRouter usage lookup failed") from exc

        if response.status_code != 200:
            raise OpenRouterAPIError(response.status_code, _error_detail(response))

        try:
            usage = response.json().get("data")
        except ValueError as exc:
            raise OpenRouterError("OpenRouter returned an unexpected usage payload") from exc
        if not isinstance(usage, dict):
            raise OpenRouterError("OpenRouter returned an unexpected usage payload")

        # TTS generations report the billed amount as ``total_cost`` (with a
        # numeric ``usage`` mirror); older/LLM-shaped payloads use ``cost``.
        cost = usage.get("total_cost")
        if not isinstance(cost, int | float) or isinstance(cost, bool):
            cost = usage.get("cost")
        if not isinstance(cost, int | float) or isinstance(cost, bool):
            cost = usage.get("usage")
        if not isinstance(cost, int | float) or isinstance(cost, bool):
            raise OpenRouterError("OpenRouter returned an unexpected usage payload")

        characters = usage.get("input_characters")
        if not isinstance(characters, int) or isinstance(characters, bool):
            characters = 0
        return GenerationUsage(cost=float(cost), input_characters=characters)

    async def open_speech(self, *, model: str, text: str, voice: str | None = None) -> SpeechStream:
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
        body: dict[str, Any] = {
            "model": model,
            "input": text,
            "response_format": "mp3",
        }
        if voice:
            body["voice"] = voice

        client = httpx.AsyncClient(base_url=OPENROUTER_BASE_URL, timeout=10.0)
        request = client.build_request("POST", "/api/v1/audio/speech", json=body, headers=headers)
        try:
            response = await client.send(request, stream=True)
        except httpx.HTTPError as exc:
            await client.aclose()
            raise OpenRouterError("OpenRouter request failed") from exc

        if response.status_code != 200:
            await response.aread()
            detail = _error_detail(response)
            await response.aclose()
            await client.aclose()
            raise OpenRouterAPIError(response.status_code, detail)
        return SpeechStream(response, client)
