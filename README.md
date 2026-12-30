# aloud

A small, local web app that reads your text aloud using [OpenRouter](https://openrouter.ai) text-to-speech (TTS).

Paste text, pick a model and voice, and the audio plays **live** as it's generated. When it finishes, a **navigable player** takes over — waveform, scrubbing and speed control — so you never lose your place in long text. Everything lands in History with playback, download and delete, and a monthly graph tracks what you've actually spent.

No auth — it's built to run locally or behind something like [Pangolin](https://pangolin.to).

## Stack

- **Python** / **FastAPI** (uv, ruff, ty)
- **Jinja2** templates + a local Material 3 CSS design system (native controls, left navigation rail) — no SPA build step, no framework, no UI CDN dependency
- **SQLite** via raw SQL, applied through numbered migrations
- **Docker** — one image, published to GHCR by CI; example `docker-compose.yml` included
- Client-side bits kept to a minimum: `wavesurfer.js` (playback) and Chart.js (monthly graph), both pinned

## Quick start

```bash
docker compose up
```

Open <http://localhost:8000>. Your OpenRouter key, the SQLite database and all audio files live in the mounted `./data` directory.

> The key is stored server-side in SQLite and masked in the UI after saving; it never leaves the container.

## Configure

Enter your OpenRouter API key, pick a TTS model, then a voice for that model (voices are model-specific, e.g. `george` for Eleven v4).

Each model shows a **per-minute estimate** — its per-character rate × 1,000 chars/min, or its per-second rate × 60. It is an estimate for choosing a model, nothing more; the amount you're actually charged per reading is shown separately once OpenRouter reports usage.

Default models, chosen for a price/performance spread:

| Model | ≈ per-minute estimate |
|---|---|
| `mistralai/voxtral-mini-tts-3-1` | ~$0.013 |
| `speechify/simba-3.5` | ~$0.015 |
| `qwen/qwen-audio-3.1-tts-plus` | ~$0.030 |
| `elevenlabs/eleven-v4` | ~$0.080 |

You can also add a **custom model** by entering its OpenRouter model id; its name, rate, per-minute estimate and voices are read from the OpenRouter catalog.

## Features

- **Live playback** — audio plays while generation streams.
- **Chunked TTS streaming** — Text over 2,000 characters is split into sentence-aware chunks up to the model's catalog input limit (or 2,000), then streamed into one Reading. Each chunk is its own Generation; the Reading's summed Actual cost is built from those per-chunk Generations. Cost events are immutable, so they survive both a user's delete and an aborted later chunk.
- **Navigable playback** — waveform, scrubbing and speed control once the file is complete.
- **Actual cost** — the real spend per Reading, pulled from OpenRouter after generation; never a guess. Nothing is shown until it's fetched.
- **History** — a table of past Readings with expandable text, play, download and delete.
- **Delete keeps costs** — deleting a Reading removes its text and audio but leaves its cost event, so the monthly graph stays accurate.
- **Monthly cost graph** — total spend per UTC calendar month (Chart.js).

## Known limitations

- **Seams in chunked audio (v1)** — a very long Text is generated as multiple MP3 segments and the app concatenates them into one file. Brief audible seams or ID3 artifacts can occur where those segments meet. The splitter reduces the risk by preferring paragraph and sentence boundaries, but playback is not gapless.

## Architecture

```
browser ──► FastAPI (Jinja2 + MWC) ──► OpenRouter /api/v1/audio/speech
                 │
                 ├── SQLite (raw SQL, migrations by PRAGMA user_version)
                 └── data/audio/*.mp3  (mounted volume)
```

Generations are proxied through the backend: the server streams response bytes to the browser while writing the MP3 to disk, and captures the generation id for the cost lookup.

Terminology lives in [GLOSSARY.md](GLOSSARY.md) — code, issues and docs should follow it.

## Development

```bash
uv sync
ruff check .
ty check .
pytest
```

## License

[MIT](LICENSE)
