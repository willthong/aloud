from collections.abc import AsyncIterator
from typing import Any

import httpx

OPENROUTER_BASE_URL = "https://openrouter.ai"


class OpenRouterError(Exception):
    """An OpenRouter request could not be completed."""


class OpenRouterAPIError(OpenRouterError):
    """OpenRouter answered a request with a non-success status."""

    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        super().__init__(f"OpenRouter request failed with status {status_code}")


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


class OpenRouterClient:
    def __init__(self, api_key: str | None = None) -> None:
        self._api_key = api_key

    async def speech_catalog(self) -> list[dict[str, Any]]:
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
        async with httpx.AsyncClient(base_url=OPENROUTER_BASE_URL, timeout=10.0) as client:
            try:
                response = await client.get(
                    "/api/v1/models",
                    params={"output_modalities": "speech"},
                    headers=headers,
                )
            except httpx.HTTPError as exc:
                raise OpenRouterError("OpenRouter request failed") from exc

        if response.status_code != 200:
            raise OpenRouterAPIError(response.status_code)

        catalog = response.json().get("data")
        if not isinstance(catalog, list):
            raise OpenRouterError("OpenRouter returned an unexpected catalog")
        return catalog

    async def generation_usage(self, generation_id: str) -> GenerationUsage:
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
        async with httpx.AsyncClient(base_url=OPENROUTER_BASE_URL, timeout=10.0) as client:
            try:
                response = await client.get(
                    "/api/v1/generation", params={"id": generation_id}, headers=headers
                )
                response.raise_for_status()
            except httpx.HTTPError as exc:
                raise OpenRouterError("OpenRouter usage lookup failed") from exc

        usage = response.json().get("data")
        if not isinstance(usage, dict):
            raise OpenRouterError("OpenRouter returned an unexpected usage payload")
        cost = usage.get("cost")
        characters = usage.get("input_characters")
        if not isinstance(cost, int | float) or not isinstance(characters, int):
            raise OpenRouterError("OpenRouter returned an unexpected usage payload")
        return GenerationUsage(cost=float(cost), input_characters=characters)

    async def open_speech(self, *, model: str, text: str, voice: str | None = None) -> SpeechStream:
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
        body: dict[str, Any] = {
            "model": model,
            "input": text,
            "response_format": "mp3",
        }
        if voice is not None:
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
            await response.aclose()
            await client.aclose()
            raise OpenRouterAPIError(response.status_code)
        return SpeechStream(response, client)
