/* Voice modal: post-recording analyze flow (MediaRecorder + Web Speech backup),
 * 1-tap demo chips, editable transcript + Re-Analyze, confirm-to-submit. */
"use strict";

const Voice = (() => {
  const DEMO_CHIPS = {
    ch1: "I just visited Sunrise Cafe on 24 Queen Street in downtown Fergie. Their coffee is seriously the best in town.",
    ch2: "Went back to Sunrise Cafe on Queen Street today! Had another amazing coffee and a warm chocolate chip cookie out on their cozy patio. Very affordable $$ prices and vegan options too.",
    ch3: "Stopped by Bannock Bakehouse on Market Square this morning. The butter tarts and fresh sourdough bread are incredible, and the staff are always so friendly.",
    ch4: "Had a great evening at The Thistle & Thorn on Queen Street. Amazing whisky selection, great fish and chips, and live fiddle music on the riverside patio.",
  };

  let mediaRecorder = null;
  let audioChunks = [];
  let speechRecognition = null;
  let webSpeechText = "";
  let hintStoreId = null;
  let lastExtraction = null;
  let transcriptDirty = false; // user edited without re-analyzing
  let mediaStream = null;

  const $ = (id) => document.getElementById(id);

  function esc(str) {
    return String(str == null ? "" : str).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  function safeButtonState() {
    const btn = $("confirmSubmitBtn");
    if (!btn || !lastExtraction) return;
    const invalid = lastExtraction.is_valid_recommendation === false;
    btn.disabled = invalid || transcriptDirty;
  }

  function open(hint) {
    hintStoreId = hint || null;
    lastExtraction = null;
    transcriptDirty = false;
    webSpeechText = "";
    $("voicePreview").classList.add("hidden");
    $("voicePreview").innerHTML = "";
    $("transcriptBox").value = "";
    $("reanalyzeBtn").classList.add("hidden");
    $("confirmSubmitBtn").disabled = true;
    const hintBadge = $("voiceHintBadge");
    if (hintStoreId && window.AppState) {
      const store = window.AppState.stores.find((s) => s.id === hintStoreId);
      hintBadge.textContent = `Recommending: ${store ? store.name : hintStoreId}`;
      hintBadge.classList.remove("hidden");
    } else {
      hintBadge.classList.add("hidden");
    }
    $("voiceModal").classList.remove("hidden");
    $("voiceModal").setAttribute("aria-hidden", "false");
  }

  function close() {
    stopRecording(false);
    $("voiceModal").classList.add("hidden");
    $("voiceModal").setAttribute("aria-hidden", "true");
  }

  async function startRecording() {
    webSpeechText = "";
    audioChunks = [];
    lastExtraction = null;
    transcriptDirty = false;
    $("transcriptBox").value = "";
    $("reanalyzeBtn").classList.add("hidden");
    $("confirmSubmitBtn").disabled = true;
    try {
      mediaStream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (err) {
      $("recStatus").textContent = "Microphone unavailable — type or use a demo chip instead.";
      return;
    }
    try {
      mediaRecorder = new MediaRecorder(mediaStream);
    } catch (err) {
      mediaRecorder = null;
    }
    if (mediaRecorder) {
      mediaRecorder.ondataavailable = (ev) => {
        if (ev.data && ev.data.size > 0) audioChunks.push(ev.data);
      };
      mediaRecorder.onstop = onRecordingStopped;
      mediaRecorder.start();
    }
    // Web Speech API backup transcript runs in parallel.
    startWebSpeech();
    $("startRecBtn").classList.add("hidden");
    $("stopRecBtn").classList.remove("hidden");
    $("recStatus").textContent = "Recording… speak naturally, then tap Stop.";
    $("recStatus").classList.add("recording");
  }

  function startWebSpeech() {
    const SR =
      window.SpeechRecognition ||
      window.webkitSpeechRecognition ||
      window.mozSpeechRecognition ||
      window.msSpeechRecognition;
    if (!SR) return;
    try {
      speechRecognition = new SR();
      speechRecognition.continuous = true;
      speechRecognition.interimResults = true;
      speechRecognition.lang = "en-CA";
      speechRecognition.onresult = (ev) => {
        let finalText = "";
        let interim = "";
        for (let i = 0; i < ev.results.length; i++) {
          if (ev.results[i].isFinal) finalText += ev.results[i][0].transcript + " ";
          else interim += ev.results[i][0].transcript;
        }
        webSpeechText = finalText.trim();
        if (!finalText && interim) {
          $("recStatus").textContent = `Hearing: ${interim.slice(0, 60)}...`;
        }
      };
      speechRecognition.start();
    } catch (err) {
      speechRecognition = null;
    }
  }

  function stopWebSpeech() {
    if (speechRecognition) {
      try { speechRecognition.stop(); } catch (err) { /* non-fatal */ }
      speechRecognition = null;
    }
  }

  function stopRecording(autoAnalyze = true) {
    if (mediaRecorder && mediaRecorder.state !== "inactive") {
      mediaRecorder.stop(); // fires onstop -> onRecordingStopped
    } else if (autoAnalyze && (webSpeechText.trim() || $("transcriptBox").value.trim())) {
      analyzeText(webSpeechText.trim() || $("transcriptBox").value.trim());
    } else if (autoAnalyze) {
      resetRecordingUI();
    }
    if (mediaStream) {
      mediaStream.getTracks().forEach((t) => t.stop());
      mediaStream = null;
    }
    stopWebSpeech();
  }

  function resetRecordingUI() {
    $("startRecBtn").classList.remove("hidden");
    $("stopRecBtn").classList.add("hidden");
    $("recStatus").textContent = "";
    $("recStatus").classList.remove("recording");
  }

  function blobToBase64(blob) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onerror = reject;
      reader.onload = () => resolve(reader.result);
      reader.readAsDataURL(blob);
    });
  }

  function onRecordingStopped() {
    resetRecordingUI();
    const mimeType = (mediaRecorder && mediaRecorder.mimeType) || "audio/webm";
    const blob = new Blob(audioChunks, { type: mimeType });
    audioChunks = [];
    const textHint = webSpeechText.trim() || $("transcriptBox").value.trim() || "";
    if (!textHint && (!blob || blob.size === 0)) {
      $("recStatus").textContent = "Nothing captured — try again or type your recommendation.";
      return;
    }
    /* The flow requires audio to be analyzed even when audioChunks is empty
       but Web Speech or typed text exists. */
    analyzeWithAudio(blob.size > 0 ? blob : null, mimeType, textHint);
  }

  async function analyzeWithAudio(blob, mimeType, text) {
    if (!window.AppState.currentUser || window.AppState.currentUser.id === "visitor") {
      window.App.toast("Sign in as a demo resident first to record a recommendation.");
      return;
    }
    $("recStatus").textContent = "Analyzing your recording…";
    try {
      const form = new FormData();
      if (blob) {
        form.append("audio", blob, "recording.webm");
        if (mimeType) form.append("mime_type", mimeType);
      }
      if (text) form.append("text", text);
      if (hintStoreId) form.append("hint_store_id", hintStoreId);
      const res = await fetch("/api/voice/analyze", {
        method: "POST",
        body: form,
        headers: window.AppState.currentUser ? { "X-Demo-User-Id": window.AppState.currentUser.id } : {},
      });
      const data = await res.json();
      if (!res.ok) {
        $("recStatus").textContent = data.detail || "Analysis failed.";
        return;
      }
      lastExtraction = data;
      transcriptDirty = false;
      $("transcriptBox").value = data.transcript || "";
      $("recStatus").textContent = "";
      renderPreview(data);
    } catch (err) {
      $("recStatus").textContent = "Network error during analysis.";
    }
  }

  async function analyzeText(text) {
    if (!text || !text.trim()) {
      window.App.toast("Say or type something first.");
      return;
    }
    await analyzeWithAudio(null, null, text);
  }

  function renderPreview(extraction) {
    const box = $("voicePreview");
    const invalid = extraction.is_valid_recommendation === false;
    box.classList.toggle("invalid", invalid);
    const items = (extraction.endorsed_items || [])
      .map(
        (i) =>
          `<span class="item-chip" title="${esc(i.verbatim_quote || "")}">${esc(i.display_name)}</span>`
      )
      .join(" ");
    const reasons = (extraction.cluster_match_reasons || [])
      .map((r) => `<li>${esc(r)}</li>`)
      .join("");
    const storeLine = extraction.matched_business_id
      ? `<div class="match-line">🏪 Matched existing shop: <strong>${esc(extraction.store_name)}</strong></div>`
      : `<div class="match-line">✦ New store discovery: <strong>${esc(extraction.store_name || "(unnamed)")}</strong></div>`;
    const locBits = [
      extraction.location && extraction.location.street,
      extraction.location && extraction.location.neighbourhood,
      extraction.location && extraction.location.landmark,
    ].filter(Boolean);
    const loc = locBits.length ? `<div class="match-line">📍 ${esc(locBits.join(" · "))}</div>` : "";
    const price = extraction.attributes && extraction.attributes.price_level
      ? `<div class="match-line">Price: <strong>${esc(extraction.attributes.price_level)}</strong></div>`
      : "";
    const vibes = (extraction.attributes && extraction.attributes.vibe_tags || []).length
      ? `<div class="match-line">Vibes: ${extraction.attributes.vibe_tags.map(esc).join(", ")}</div>`
      : "";
    const diet = (extraction.attributes && extraction.attributes.dietary_options || []).length
      ? `<div class="match-line">Dietary: ${extraction.attributes.dietary_options.map(esc).join(", ")}</div>`
      : "";
    box.innerHTML = invalid
      ? `<h3>❌ Not a valid store recommendation</h3><p class="muted small">Try mentioning a specific shop and what you recommend there.</p>`
      : `<h3>✓ Structured extraction preview</h3>${storeLine}${loc}${price}${vibes}${diet}
         ${reasons ? `<ul class="reasons">${reasons}</ul>` : ""}
         ${items ? `<div class="item-pill-row">${items}</div>` : ""}`;
    box.classList.remove("hidden");
    $("reanalyzeBtn").classList.remove("hidden");
    safeButtonState();
  }

  async function submitRecommendation() {
    if (!lastExtraction) return;
    if (lastExtraction.is_valid_recommendation === false) {
      window.App.toast("This extraction is not a valid recommendation.");
      return;
    }
    if (transcriptDirty) {
      window.App.toast("Re-analyze your edited transcript before submitting.");
      return;
    }
    const payload = { extraction: lastExtraction };
    if (hintStoreId) payload.hint_store_id = hintStoreId;
    try {
      const res = await fetch("/api/recommendations", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Demo-User-Id": window.AppState.currentUser.id,
        },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (res.status === 201) {
        window.App.toast("Submitted for admin review — thank you!");
        close();
        await window.App.refresh();
      } else {
        window.App.toast(data.detail || "Submission failed.");
      }
    } catch (err) {
      window.App.toast("Network error during submission.");
    }
  }

  function onTranscriptEdit() {
    transcriptDirty = true;
    safeButtonState();
  }

  function wire() {
    $("startRecBtn").addEventListener("click", startRecording);
    $("stopRecBtn").addEventListener("click", () => stopRecording(true));
    $("reanalyzeBtn").addEventListener("click", () => analyzeText($("transcriptBox").value));
    $("confirmSubmitBtn").addEventListener("click", submitRecommendation);
    $("transcriptBox").addEventListener("input", onTranscriptEdit);
    document.querySelectorAll("#demoChips .chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        const utterance = DEMO_CHIPS[chip.dataset.utterance] || "";
        $("transcriptBox").value = utterance;
        transcriptDirty = true;
        analyzeText(utterance);
      });
    });
  }

  return {
    open,
    close,
    wire,
    analyzeText,
    DEMO_CHIPS,
  };
})();

window.Voice = Voice;
