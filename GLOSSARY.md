# Glossary

Aloud is a single-context app: one user, one local server, one domain — turning pasted text into speech they can listen to, navigate and pay for. This glossary is the project's shared vocabulary; code, issues and docs should use these terms.

## Readings

**Reading**:
The atomic unit of the app — one piece of text turned into speech, with its audio, the model and voice used, and its cost. A Reading appears once in History.
_Avoid_: Transcript, recording, clip, generation, job

**Generation**:
A single text-to-speech request sent to OpenRouter, identified by its generation id. A Reading is backed by one or more Generations — one per chunk when its Text is chunked — and their Actual costs sum to the Reading's cost.
_Avoid_: Request, call, job

**Text**:
The input the user pastes in. Untouched by the app except for validation limits — it is not a title, transcript or document.
_Avoid_: Script, content, document

## Cost

**Cost event**:
An immutable spend record: model used, amount, timestamp, characters. A Cost event is created from OpenRouter's reported usage after a Generation completes. Deleting a Reading does not delete its Cost event — costings must never silently disappear.
_Avoid_: Charge, expense, transaction, entry

**Actual cost**:
The only cost the app shows for a Reading. Never computed or guessed; always sourced from OpenRouter's usage lookup after generation completes. Until it arrives, a Reading shows no amount.
_Avoid_: Final cost, billed cost, price

**Per-minute estimate**:
A display-only figure shown in Config for choosing a model: the model's per-character rate × 1,000 characters per minute, or its per-second rate × 60 seconds per minute. Labelled an estimate at every appearance; never persisted, never used for accounting.
_Avoid_: Predicted cost, quote, price-per-minute (unqualified)

## Playback

**Live playback**:
The phase during generation: audio plays as bytes stream in. Minimal controls, no seeking.
_Avoid_: Streaming mode, raw playback

**Navigable playback**:
The phase after the audio file is complete: waveform, scrubbing and speed control over the finished file.
_Avoid_: Full player, advanced playback

**Waveform**:
The rendered visual of the finished audio used for scrubbing. Client-side only.
_Avoid_: Spectrum, peaks (as a product term)

**Speed control**:
Playback-rate adjustment applied client-side after generation. Pitch shift is accepted. Server-side speed (a model parameter) is a per-model nicety, not the default.
_Avoid_: Playback speed (when the model's `speed` parameter is meant)

## Configuration

**Config**:
The page and saved state holding the OpenRouter key, the selected model, the selected voice and the theme.
_Avoid_: Settings, preferences

**Model (TTS model)**:
A text-to-speech model from the OpenRouter speech catalog, identified by its slug. Chosen from the curated defaults or a user-added custom model.
_Avoid_: Voice model, engine, voice (when the model is meant)

**Custom model**:
A model the user added manually by its OpenRouter model id. Its name, rate, per-minute estimate and voices come from the OpenRouter catalog when available.
_Avoid_: BYOK model, third-party model

**Voice**:
A model-specific voice identifier (e.g. `george` for Eleven v4). The set of valid voices comes from the catalog, not from the model id.
_Avoid_: Speaker, narrator, character

**Theme**:
The light or dark appearance of the UI, persisted per user.
_Avoid_: Mode, skin

_Core language note:_ the app does **TTS** (text-to-speech). STT, transcription and speech-to-text are not part of Aloud and its terms must not be used to describe its features.
