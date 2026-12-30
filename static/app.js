/* Aloud — small vanilla helpers for the three pages. No build step. */

const byId = (id) => document.getElementById(id);

const currencyFormatter = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
  minimumFractionDigits: 2,
  maximumFractionDigits: 6,
});

function formatEstimate(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "estimate unavailable";
  }
  return `~$${Number(value).toFixed(3)}/min (estimate)`;
}

function setStatus(element, message, isError = false) {
  if (!element) return;
  element.textContent = message;
  element.classList.toggle("error", isError);
}

async function api(path, options = {}) {
  const response = await fetch(path, options);
  if (!response.ok) {
    let message = `Request failed (${response.status})`;
    try {
      const body = await response.json();
      if (typeof body.detail === "string") message = body.detail;
      else if (body.detail) message = JSON.stringify(body.detail);
    } catch {
      /* non-JSON error body */
    }
    const error = new Error(message);
    error.status = response.status;
    throw error;
  }
  return response;
}

function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme === "dark" ? "dark" : "light";
}

let themeStatusTimer = null;

function reportThemeSaveFailure(error) {
  console.warn("Theme preference was not saved:", error);
  const element = byId("app-status");
  if (!element) return;
  setStatus(element, `Theme not saved — ${error.message}`, true);
  clearTimeout(themeStatusTimer);
  themeStatusTimer = setTimeout(() => setStatus(element, ""), 6000);
}

function syncThemeToggle(toggle, theme) {
  const dark = theme === "dark";
  toggle.setAttribute("aria-checked", dark ? "true" : "false");
  toggle.setAttribute("aria-label", dark ? "Switch to light mode" : "Switch to dark mode");
}

function syncIconToggle(toggle, playing, playLabel = "Play", pauseLabel = "Pause") {
  if (!toggle) return;
  const playIcon = toggle.querySelector('[data-toggle-icon="play"]');
  const pauseIcon = toggle.querySelector('[data-toggle-icon="pause"]');
  if (playIcon) playIcon.hidden = playing;
  if (pauseIcon) pauseIcon.hidden = !playing;
  const label = playing ? pauseLabel : playLabel;
  toggle.setAttribute("aria-label", label);
  toggle.setAttribute("title", label);
}

async function initTheme() {
  let currentTheme = document.documentElement.dataset.theme === "dark" ? "dark" : "light";
  try {
    const config = await api("/api/config").then((response) => response.json());
    if (config.theme) {
      currentTheme = config.theme === "dark" ? "dark" : "light";
      applyTheme(currentTheme);
    }
  } catch {
    /* keep the server-rendered theme */
  }

  const toggle = byId("theme-toggle");
  if (toggle) {
    syncThemeToggle(toggle, currentTheme);
    toggle.addEventListener("click", async () => {
      const previous = currentTheme;
      const next = previous === "dark" ? "light" : "dark";
      const appStatus = byId("app-status");
      applyTheme(next);
      syncThemeToggle(toggle, next);
      try {
        await api("/api/config", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ theme: next }),
        });
        currentTheme = next;
        clearTimeout(themeStatusTimer);
        if (appStatus) setStatus(appStatus, "");
      } catch (error) {
        // Revert the optimistic switch and report the failure on any page.
        applyTheme(previous);
        syncThemeToggle(toggle, previous);
        reportThemeSaveFailure(error);
      }
    });
  }
}

/* Shared navigable playback */

let navigablePlayer = null;

function waitForWaveSurfer() {
  return new Promise((resolve) => {
    if (window.WaveSurfer) {
      resolve(window.WaveSurfer);
      return;
    }
    const started = Date.now();
    const timer = setInterval(() => {
      if (window.WaveSurfer || Date.now() - started > 10000) {
        clearInterval(timer);
        resolve(window.WaveSurfer ?? null);
      }
    }, 50);
  });
}

function renderPlayerUnavailable(container, status, downloadLink, audioUrl) {
  // Navigable playback must never fall back to a seekable bare <audio>:
  // an explicit, non-seekable error state is the honest degradation.
  if (downloadLink) downloadLink.href = `${audioUrl}?download=true`;
  const message = document.createElement("p");
  message.className = "status error";
  message.textContent = "Player unavailable";
  container.replaceChildren(message);
  setStatus(status, "Player unavailable — download the MP3 instead.", true);
}

async function mountNavigablePlayer({
  container,
  audioUrl,
  speedSelect,
  toggleButton,
  downloadLink,
  status,
  readyMessage,
  autoPlay = false,
  initialTime = 0,
}) {
  if (!container) return;
  navigablePlayer?.destroy();
  navigablePlayer = null;
  container.replaceChildren();
  if (downloadLink) downloadLink.href = `${audioUrl}?download=true`;

  const WaveSurfer = await waitForWaveSurfer();
  if (!WaveSurfer) {
    renderPlayerUnavailable(container, status, downloadLink, audioUrl);
    return;
  }

  const player = WaveSurfer.create({
    container,
    height: 80,
    normalize: true,
    dragToSeek: true,
    waveColor: cssVar("--wave"),
    progressColor: cssVar("--wave-progress"),
    url: audioUrl,
  });
  navigablePlayer = player;
  if (speedSelect) {
    player.setPlaybackRate(Number(speedSelect.value || 1));
    speedSelect.onchange = () => player.setPlaybackRate(Number(speedSelect.value));
  }
  if (toggleButton) {
    toggleButton.disabled = true;
    const syncToggle = () => {
      syncIconToggle(toggleButton, player.isPlaying());
    };
    syncToggle();
    toggleButton.onclick = (event) => {
      event.preventDefault();
      player.playPause().catch(() => {});
    };
    player.on("play", syncToggle);
    player.on("pause", syncToggle);
    player.on("finish", syncToggle);
  }

  // "Ready" only once the audio has actually loaded, so a missing or broken
  // file cannot show a ready label over an empty waveform.
  player.on("ready", async () => {
    if (navigablePlayer !== player) return;
    if (toggleButton) toggleButton.disabled = false;
    if (status && readyMessage) setStatus(status, readyMessage);
    if (initialTime > 0) {
      const duration = player.getDuration();
      const limit =
        Number.isFinite(duration) && duration > 0 ? Math.max(0, duration - 0.05) : initialTime;
      try {
        await player.setTime(Math.min(initialTime, limit));
      } catch {
        /* fall back to the start if seeking fails */
      }
    }
    if (navigablePlayer !== player) return;
    if (autoPlay) player.play().catch(() => {});
  });
  player.on("error", () => {
    if (navigablePlayer !== player) return;
    navigablePlayer = null;
    if (toggleButton) toggleButton.disabled = true;
    player.destroy();
    renderPlayerUnavailable(container, status, downloadLink, audioUrl);
  });
}

/* Config page: the form is server-rendered; JS saves and refreshes labels. */

async function initConfigPage() {
  const form = byId("config-form");
  if (!form) return;

  const keyField = byId("key");
  const keyHint = byId("key-hint");
  const keyDirty = byId("key-dirty");
  const revealKey = document.querySelector("[data-reveal-key]");
  const modelSelect = byId("model");
  const voiceSelect = byId("voice");
  const voiceCustom = byId("voice-custom");
  const status = byId("config-status");
  const keyChip = byId("key-chip");
  const keyChipText = byId("key-chip-text");
  let models = [];

  function setKeyHint(maskedKey) {
    if (!keyHint) return;
    keyHint.textContent = maskedKey
      ? `Saved key: ${maskedKey}. Leave this field empty to keep it, or paste a new key to replace it.`
      : "Paste your OpenRouter key. It is stored server-side and never sent back to the browser.";
  }

  function setKeyChip(maskedKey) {
    if (!keyChip) return;
    keyChip.classList.toggle("ok", Boolean(maskedKey));
    keyChip.classList.toggle("warn", !maskedKey);
    if (keyChipText) keyChipText.textContent = maskedKey ? maskedKey : "No key saved";
    const warnIcon = keyChip.querySelector("[data-key-icon-warn]");
    const okIcon = keyChip.querySelector("[data-key-icon-ok]");
    if (warnIcon) warnIcon.hidden = Boolean(maskedKey);
    if (okIcon) okIcon.hidden = !maskedKey;
  }

  function fillVoices(slug, preferred = "") {
    const model = models.find((candidate) => candidate.slug === slug);
    const voices = model?.voices ?? [];
    voiceSelect.replaceChildren();
    if (voices.length === 0) {
      const option = document.createElement("option");
      option.setAttribute("value", "");
      option.textContent = "model default";
      voiceSelect.append(option);
    } else {
      for (const voice of voices) {
        const option = document.createElement("option");
        option.value = voice;
        option.textContent = voice;
        voiceSelect.append(option);
      }
    }
    if (preferred && !voices.includes(preferred)) {
      voiceCustom.value = preferred;
      voiceSelect.value = voices[0] ?? "";
    } else if (preferred) {
      voiceSelect.value = preferred;
    } else {
      voiceSelect.value = voices[0] ?? "";
    }
  }

  if (revealKey && keyField) {
    const eyeShow = revealKey.querySelector("[data-eye-show]");
    const eyeHide = revealKey.querySelector("[data-eye-hide]");
    revealKey.addEventListener("click", () => {
      const show = keyField.type === "password";
      keyField.type = show ? "text" : "password";
      revealKey.setAttribute("aria-label", show ? "Hide key" : "Show key");
      revealKey.setAttribute("title", show ? "Hide key" : "Show key");
      if (eyeShow) eyeShow.hidden = show;
      if (eyeHide) eyeHide.hidden = !show;
    });
  }

  keyField?.addEventListener("input", () => {
    if (!keyDirty) return;
    keyDirty.textContent = keyField.value.trim()
      ? "New key typed — press Save Config to validate and store it."
      : "";
  });

  try {
    const response = await api("/api/models");
    const payload = await response.json();
    models = Array.isArray(payload) ? payload : [];
    fillVoices(modelSelect.value, voiceCustom.value || voiceSelect.value || form.dataset.voice || "");
    if (response.headers.get("X-Catalog-Error") === "true") {
      // Curated options are still usable; only the live catalog is stale.
      setStatus(status, "Model catalog unavailable — using saved model defaults.");
    }
  } catch (error) {
    setStatus(status, `Could not load models: ${error.message}`, true);
  }

  modelSelect.addEventListener("change", () => {
    voiceCustom.value = "";
    fillVoices(modelSelect.value);
  });

  let saving = false;
  async function save() {
    if (saving) return;
    saving = true;
    setStatus(status, "Saving…");
    const payload = {
      model: modelSelect.value,
      voice: voiceCustom.value.trim() || voiceSelect.value,
    };
    const key = keyField.value.trim();
    if (key) payload.key = key;
    try {
      const saved = await api("/api/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      }).then((response) => response.json());
      keyField.value = "";
      if (keyDirty) keyDirty.textContent = "";
      setKeyHint(saved.masked_key);
      setKeyChip(saved.masked_key);
      setStatus(status, "Saved.");
    } catch (error) {
      setStatus(status, error.message, true);
    } finally {
      saving = false;
    }
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    save();
  });
  byId("config-save")?.addEventListener("click", (event) => {
    event.preventDefault();
    save();
  });

  /* Custom models are stored as OpenRouter model ids; add/remove sends the whole list. */

  const customForm = byId("custom-model-form");
  const customStatus = byId("custom-model-status");

  function currentCustomModels() {
    return [...document.querySelectorAll("[data-remove-custom-model]")].map(
      (button) => button.dataset.removeCustomModel,
    );
  }

  async function saveCustomModels(customModels, message) {
    try {
      await api("/api/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ custom_models: customModels }),
      });
      setStatus(customStatus, message);
      // The model dropdown and the custom-model list are server-rendered.
      window.location.reload();
    } catch (error) {
      setStatus(customStatus, error.message, true);
    }
  }

  customForm?.addEventListener("submit", (event) => {
    event.preventDefault();
    const id = byId("custom-model-id").value.trim();
    if (!id) {
      setStatus(customStatus, "Enter the model id first.", true);
      return;
    }
    const customModels = currentCustomModels().filter((model) => model !== id);
    customModels.push(id);
    saveCustomModels(customModels, "Custom model saved.");
  });

  for (const button of document.querySelectorAll("[data-remove-custom-model]")) {
    button.addEventListener("click", () => {
      const id = button.dataset.removeCustomModel;
      const customModels = currentCustomModels().filter((model) => model !== id);
      saveCustomModels(customModels, "Custom model removed.");
    });
  }
}

/* Generate page */

async function mountPlayer(readingId, { initialTime = 0, autoPlay = false } = {}) {
  const liveAudio = byId("live-audio");
  const liveState = byId("live-state");
  const liveControls = byId("live-controls");
  const status = byId("generate-status");
  const audioUrl = `/api/readings/${readingId}/audio`;

  liveAudio.pause();
  liveAudio.hidden = true;
  if (liveState) liveState.hidden = true;
  if (liveControls) liveControls.hidden = true;

  await mountNavigablePlayer({
    container: byId("player"),
    audioUrl,
    speedSelect: byId("speed"),
    toggleButton: byId("player-toggle"),
    downloadLink: byId("download"),
    status,
    initialTime,
    autoPlay,
  });
  byId("player-controls").hidden = false;
}

async function initGeneratePage() {
  const form = byId("generate-form");
  if (!form) return;

  const textarea = byId("text");
  const status = byId("generate-status");
  const liveAudio = byId("live-audio");
  const liveState = byId("live-state");
  const liveControls = byId("live-controls");
  const liveToggle = byId("live-toggle");
  const liveAbort = byId("live-abort");
  const player = byId("player");
  const controls = byId("player-controls");
  let generating = false;
  let liveUrl = null;
  let liveStream = null;
  let abortController = null;
  let livePaused = false;

  function stopLive() {
    liveStream?.destroy();
    liveStream = null;
    liveAudio.pause();
    liveAudio.removeAttribute("src");
    if (liveUrl) {
      URL.revokeObjectURL(liveUrl);
      liveUrl = null;
    }
  }

  // Minimal live controls: pause/resume and abort, never seeking. The live
  // <audio> keeps its controls attribute off (GLOSSARY "Live playback").
  function refreshLiveToggle() {
    syncIconToggle(liveToggle, !livePaused, "Resume", "Pause");
  }

  function toggleLivePlayback() {
    livePaused = !livePaused;
    if (livePaused) {
      liveAudio.pause();
    } else if (liveAudio.src) {
      liveAudio.play().catch(() => {});
    }
    refreshLiveToggle();
  }

  liveToggle?.addEventListener("click", (event) => {
    event.preventDefault();
    toggleLivePlayback();
  });
  liveAbort?.addEventListener("click", (event) => {
    event.preventDefault();
    abortController?.abort();
  });
  liveAudio.addEventListener("pause", refreshLiveToggle);
  liveAudio.addEventListener("play", refreshLiveToggle);

  // Preferred live playback: one MediaSource whose buffer grows with the
  // response, so the audio keeps playing without restarting.
  function createMediaSourceLive() {
    if (typeof MediaSource === "undefined" || !MediaSource.isTypeSupported("audio/mpeg")) {
      return null;
    }
    const mediaSource = new MediaSource();
    liveUrl = URL.createObjectURL(mediaSource);
    liveAudio.src = liveUrl;
    const queue = [];
    let sourceBuffer = null;
    let ended = false;
    let started = false;

    function pump() {
      if (sourceBuffer && !sourceBuffer.updating && queue.length > 0) {
        const bytes = queue[0];
        try {
          sourceBuffer.appendBuffer(bytes);
          queue.shift();
        } catch (error) {
          // Keep a full buffer queued for a later retry; drop a segment the
          // browser cannot parse rather than wedging playback.
          if (error.name === "QuotaExceededError") setTimeout(pump, 100);
          else queue.shift();
          return;
        }
        if (!started) {
          started = true;
          if (!livePaused) liveAudio.play().catch(() => {});
        }
      }
      if (ended && queue.length === 0 && mediaSource.readyState === "open") {
        ended = false;
        mediaSource.endOfStream();
      }
    }

    mediaSource.addEventListener(
      "sourceopen",
      () => {
        try {
          sourceBuffer = mediaSource.addSourceBuffer("audio/mpeg");
        } catch {
          return;
        }
        try {
          sourceBuffer.mode = "sequence";
        } catch {
          /* the buffer's default mode is usable */
        }
        sourceBuffer.addEventListener("updateend", pump);
        pump();
      },
      { once: true },
    );

    return {
      push(value) {
        queue.push(value instanceof ArrayBuffer ? value : value.slice().buffer);
        pump();
      },
      finish() {
        ended = true;
        pump();
      },
      destroy() {
        ended = true;
        queue.length = 0;
      },
    };
  }

  // Fallback for browsers without MediaSource mp3: refresh the growing blob,
  // but resume at the position already reached rather than starting over.
  function createBlobLive() {
    const chunks = [];
    let started = false;
    let lastRefresh = 0;

    function refresh() {
      const shouldPlay = !started || !liveAudio.paused;
      const resumeAt = started ? liveAudio.currentTime : 0;
      started = true;
      const blob = new Blob(chunks, { type: "audio/mpeg" });
      const url = URL.createObjectURL(blob);
      const previousUrl = liveUrl;
      liveUrl = url;
      liveAudio.onloadedmetadata = () => {
        if (resumeAt > 0) {
          const limit = Number.isFinite(liveAudio.duration)
            ? Math.max(0, liveAudio.duration - 0.05)
            : resumeAt;
          liveAudio.currentTime = Math.min(resumeAt, limit);
        }
        if (shouldPlay && !livePaused) liveAudio.play().catch(() => {});
      };
      liveAudio.src = url;
      if (previousUrl) URL.revokeObjectURL(previousUrl);
    }

    return {
      push(value) {
        chunks.push(value);
        const now = performance.now();
        if (!started || now - lastRefresh > 600) {
          lastRefresh = now;
          refresh();
        }
      },
      finish() {
        if (chunks.length > 0) refresh();
      },
      destroy() {
        chunks.length = 0;
      },
    };
  }

  function startLive() {
    stopLive();
    liveAudio.hidden = false;
    if (liveState) liveState.hidden = false;
    liveStream = createMediaSourceLive() ?? createBlobLive();
  }

  async function generate() {
    if (generating) return;
    const text = textarea.value.trim();
    if (!text) {
      setStatus(status, "Paste some Text first.", true);
      return;
    }

    byId("player-section").hidden = false;

    let model = form.dataset.model;
    let voice = form.dataset.voice;
    if (!model) {
      try {
        const config = await api("/api/config").then((response) => response.json());
        model = config.model;
        voice = config.voice;
      } catch {
        /* the error below explains the missing model */
      }
    }
    if (!model) {
      setStatus(status, "Choose a model on the Config page first.", true);
      return;
    }

    generating = true;
    livePaused = false;
    refreshLiveToggle();
    if (liveControls) liveControls.hidden = false;
    abortController = new AbortController();
    setStatus(status, "Generating…");
    navigablePlayer?.destroy();
    navigablePlayer = null;
    player.replaceChildren();
    controls.hidden = true;

    try {
      const response = await fetch("/api/readings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text, model, voice: voice || null }),
        signal: abortController.signal,
      });
      if (!response.ok) {
        let message = `Reading failed (${response.status})`;
        try {
          const body = await response.json();
          if (typeof body.detail === "string") message = body.detail;
        } catch {
          /* non-JSON error body */
        }
        throw new Error(message);
      }

      const readingId = response.headers.get("X-Reading-Id");
      const reader = response.body?.getReader();
      startLive();

      let streamError = null;
      if (reader) {
        try {
          while (true) {
            const { done, value } = await reader.read();
            if (done) break;
            if (value) liveStream?.push(value);
          }
          liveStream?.finish();
        } catch (error) {
          // An aborted chunked generation may close the connection without a
          // clean end; the Reading check below is the source of truth.
          streamError = error;
        }
      }

      let completedId = readingId;
      if (!completedId) {
        const readings = await api("/api/readings").then((result) => result.json());
        completedId = readings[0]?.id;
      }
      if (!completedId) throw new Error("The Reading was generated but its id was lost.");

      // A chunk failure after the stream started cannot change the already-sent
      // 200, so the backend aborts by deleting the Reading row. Verify it first.
      try {
        await api(`/api/readings/${completedId}`);
      } catch (error) {
        if (error.status === 404) {
          throw new Error("Reading failed partway — check credits/rate limits");
        }
        throw error;
      }
      if (streamError) throw streamError;

      // Hand off from live playback in place: taking the live stream down must
      // not cut off audio the user is still hearing or restart it from zero.
      const livePosition = Number.isFinite(liveAudio.currentTime) ? liveAudio.currentTime : 0;
      const resumePlayback = !livePaused && !liveAudio.ended;
      stopLive();
      if (liveControls) liveControls.hidden = true;
      setStatus(status, "");
      await mountPlayer(completedId, { initialTime: livePosition, autoPlay: resumePlayback });
    } catch (error) {
      stopLive();
      liveAudio.hidden = true;
      if (liveState) liveState.hidden = true;
      if (error.name === "AbortError") {
        setStatus(status, "Reading cancelled.");
      } else {
        setStatus(status, error.message, true);
      }
    } finally {
      generating = false;
      abortController = null;
      if (liveControls) liveControls.hidden = true;
    }
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    generate();
  });
  byId("generate-button")?.addEventListener("click", (event) => {
    event.preventDefault();
    generate();
  });
}

/* History page: rows are server-rendered; JS plays, deletes and charts. */

let costChart = null;

function historyRows() {
  const table = byId("readings");
  return table ? [...table.querySelectorAll("tr[data-reading-id]")] : [];
}

function removeHistoryRow(readingId) {
  document.querySelector(`[data-reading-id="${readingId}"]`)?.remove();
  document.querySelector(`[data-text-for="${readingId}"]`)?.remove();
}

function selectedHistoryIds() {
  return historyRows()
    .filter((row) => row.querySelector("[data-select-reading]")?.checked)
    .map((row) => row.dataset.readingId);
}

function syncHistorySelection() {
  const table = byId("readings");
  if (!table) return;
  const boxes = [...table.querySelectorAll("[data-select-reading]")];
  const selected = boxes.filter((box) => box.checked);
  const selectAll = byId("select-all-readings");
  if (selectAll) {
    selectAll.disabled = boxes.length === 0;
    selectAll.checked = boxes.length > 0 && selected.length === boxes.length;
    selectAll.indeterminate = selected.length > 0 && selected.length < boxes.length;
  }
  const bar = byId("history-selection");
  if (bar) bar.hidden = selected.length === 0;
  const count = byId("selection-count");
  if (count) count.textContent = `${selected.length} selected`;
}

async function deleteReading(readingId, status) {
  if (!window.confirm("Delete this Reading? Its cost stays in the monthly total.")) return;
  try {
    await api(`/api/readings/${readingId}`, { method: "DELETE" });
    removeHistoryRow(readingId);
    const empty = byId("history-empty");
    if (empty) empty.hidden = historyRows().length > 0;
    syncHistorySelection();
    await loadChart();
    setStatus(status, "Reading deleted. Its Cost event was kept.");
  } catch (error) {
    setStatus(status, error.message, true);
  }
}

async function deleteSelectedReadings(status) {
  const ids = selectedHistoryIds();
  if (ids.length === 0) return;
  const noun = ids.length === 1 ? "Reading" : "Readings";
  const possessive = ids.length === 1 ? "Its cost stays" : "Their costs stay";
  const confirmed = window.confirm(
    `Delete ${ids.length} selected ${noun}? ${possessive} in the monthly total.`,
  );
  if (!confirmed) return;

  const button = byId("delete-selected");
  if (button) button.disabled = true;
  let deleted = 0;
  let firstError = null;
  try {
    for (const id of ids) {
      try {
        await api(`/api/readings/${id}`, { method: "DELETE" });
        removeHistoryRow(id);
        deleted += 1;
      } catch (error) {
        if (!firstError) firstError = error;
      }
    }
    if (deleted > 0) {
      const empty = byId("history-empty");
      if (empty) empty.hidden = historyRows().length > 0;
      await loadChart();
    }
  } finally {
    if (button) button.disabled = false;
    syncHistorySelection();
  }

  if (firstError) {
    setStatus(status, `Deleted ${deleted} of ${ids.length} Readings — ${firstError.message}`, true);
  } else if (ids.length === 1) {
    setStatus(status, "Reading deleted. Its Cost event was kept.");
  } else {
    setStatus(status, "Readings deleted. Their Cost events were kept.");
  }
}

async function playReading(readingId, status) {
  const section = byId("history-player-section");
  const downloadLink = byId("history-download");
  if (downloadLink) {
    downloadLink.href = `/api/readings/${readingId}/audio?download=true`;
  }
  if (section) section.hidden = false;
  await mountNavigablePlayer({
    container: byId("history-waveform"),
    audioUrl: `/api/readings/${readingId}/audio`,
    speedSelect: byId("history-speed"),
    toggleButton: byId("history-play-toggle"),
    downloadLink,
    status,
    autoPlay: true,
  });
  section?.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

const MONTH_NAMES = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
];

function formatMonthLabel(month) {
  const match = /^(\d{4})-(\d{2})$/.exec(String(month || ""));
  if (!match) return String(month || "");
  const monthIndex = Number(match[2]) - 1;
  if (monthIndex < 0 || monthIndex > 11) return String(month);
  return `${MONTH_NAMES[monthIndex]} ${match[1]}`;
}

async function loadChart() {
  const canvas = byId("cost-chart");
  if (!canvas || !window.Chart) return;

  let monthly = [];
  try {
    monthly = await api("/api/costs/monthly").then((response) => response.json());
  } catch {
    return;
  }

  costChart?.destroy();
  costChart = new window.Chart(canvas, {
    type: "bar",
    data: {
      labels: monthly.map((bucket) => formatMonthLabel(bucket.month)),
      datasets: [
        {
          label: "Actual cost (USD)",
          data: monthly.map((bucket) => bucket.total ?? 0),
          backgroundColor: cssVar("--md-sys-color-primary") || "#6750a4",
          borderRadius: 4,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: { legend: { display: false } },
      scales: {
        y: {
          beginAtZero: true,
          ticks: { callback: (value) => currencyFormatter.format(Number(value)) },
        },
      },
    },
  });
}

async function initHistoryPage() {
  const table = byId("readings");
  if (!table) return;

  const status = byId("history-status");
  table.addEventListener("click", (event) => {
    const action = event.target.closest("[data-action]");
    const row = action?.closest("[data-reading-id]");
    if (!action || !row) return;
    const readingId = row.dataset.readingId;
    if (action.dataset.action === "play") playReading(readingId, status);
    if (action.dataset.action === "delete") deleteReading(readingId, status);
  });
  table.addEventListener("change", (event) => {
    if (event.target.matches("[data-select-reading]")) syncHistorySelection();
  });
  table.addEventListener(
    "toggle",
    (event) => {
      const details = event.target;
      if (!(details instanceof Element) || !details.matches("[data-reading-details]")) return;
      const row = details.closest("tr[data-reading-id]");
      const textRow = row?.nextElementSibling;
      if (!textRow?.matches("tr[data-text-for]")) return;
      textRow.hidden = !details.open;
    },
    true,
  );
  byId("select-all-readings")?.addEventListener("change", (event) => {
    for (const box of table.querySelectorAll("[data-select-reading]")) {
      box.checked = event.target.checked;
    }
    syncHistorySelection();
  });
  byId("delete-selected")?.addEventListener("click", (event) => {
    event.preventDefault();
    deleteSelectedReadings(status);
  });
  syncHistorySelection();

  await loadChart();
}

async function init() {
  await initTheme();
  const page = document.body.dataset.page;
  if (page === "config") await initConfigPage();
  if (page === "generate") await initGeneratePage();
  if (page === "history") await initHistoryPage();
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", init);
} else {
  init();
}
