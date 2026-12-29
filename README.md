# aloud

A small, local web app that reads your text aloud using [OpenRouter](https://openrouter.ai) text-to-speech (TTS).

Paste text, pick a voice and model, stream the audio as it's generated, then use a navigable player (waveform, scrubbing, speed) to listen without losing your place. Past readings land in a history table with playback, download and delete, and a monthly cost graph keeps track of what you've spent.

No auth — it's designed to run locally or behind something like [Pangolin](https://pangolin.to) for access control.

## Stack

- **Python 3.12** / **FastAPI**
- **Jinja2** templates + **Material Web Components** (Material 3), no SPA build step
- **SQLite** via raw SQL (no ORM), numbered `.sql` migrations
- **uv** for deps, **ruff** for lint/format, **ty** for type checking
- **Docker** — single container, published to GHCR by CI

## Quick start

```bash
docker compose up
```

Then open <http://localhost:8000>. Your API key, SQLite database and audio files live in the mounted `./data` directory.

> Your OpenRouter key is stored server-side in SQLite and never leaves the container (it's masked in the UI after saving).

## Configure

On the Config page you enter your OpenRouter API key and pick a TTS model. Each model shows an **estimated price per minute**, derived from OpenRouter's current per-character rate at a fixed 1,000 chars ≈ 1 minute of speech (clearly labelled as an estimate).

Default models, chosen for a price/performance spread:

| Model | ≈ $/min (est.) |
|---|---|
| `mistralai/voxtral-mini-tts-3-1` | ~0.013 |
| `speechify/simba-3.5` | ~0.015 |
| `qwen/qwen-audio-3.1-tts-plus` | ~0.030 |
| `elevenlabs/eleven-v4` | ~0.080 |

You can also add a custom model by entering its ID and manual rate.

## Features

- **Streaming generation** — audio bytes play as they arrive.
- **Navigable playback** — waveform, scrubbing and speed control after a reading finishes.
- **Actual cost** — per-reading cost is pulled from OpenRouter (never a guess) and shown once available.
- **History** — table with expandable text, play, download and delete.
- **Delete keeps costs** — deleting a reading removes its text and audio but leaves the cost ledger intact.
- **Monthly cost graph** — total spend per UTC calendar month.

## Architecture

```
browser ──► FastAPI (Jinja2 + MWC) ──► OpenRouter `/api/v1/audio/speech`
                 │
                 ├── SQLite (raw SQL, in /data)
                 └── audio/*.mp3 (in /data)
```

TTS calls are proxied through the backend: the server streams response bytes to the browser while writing the audio file to disk, and captures the generation id for cost lookup.

## Development

```bash
uv sync
ruff check .
ty check .
```

## License

[MIT](LICENSE)
