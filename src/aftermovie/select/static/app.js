// Aftermovie clip-selection & plan-steering UI. Vanilla JS, no deps. Talks to /api/*.
(() => {
  "use strict";

  const KIND_BADGE = { video: "V", still: "S", live_photo: "L" };
  const SECTION_COLORS = {
    intro: "rgba(154, 160, 170, 0.20)",
    verse: "rgba(78, 161, 255, 0.16)",
    build: "rgba(255, 212, 96, 0.25)",
    drop: "rgba(255, 77, 94, 0.30)",
    outro: "rgba(154, 160, 170, 0.18)",
  };

  /** @type {Array<{path:string,name:string,kind:string,thumb_url:string,selected:boolean,captured_at:number|null,size_bytes:number|null}>} */
  let sources = [];
  /** @type {Map<string,string>} path -> thumb_url */
  const sourceThumbByPath = new Map();
  /** @type {Set<string>} */
  const excluded = new Set();
  const themes = new Map();

  let saveTimer = null;
  let pollTimer = null;
  let currentJobId = null;
  let currentJobRunning = false;
  let pollFailures = 0;
  let currentIsPreview = false;

  let activeFilter = "all";
  let searchQuery = "";
  let currentPlan = null;
  const inPlanPaths = new Set();
  let lastPlayingPlanIdx = -1;
  let inspectedEntryIdx = null;
  let focusedGridIdx = -1;
  let draggedPlanIdx = null;
  let lastFocusedBeforeModal = null;

  const $ = (sel) => document.querySelector(sel);

  const els = {
    engineBadge: $("#engine-badge"),
    grid: $("#grid"),
    status: $("#status"),
    counter: $("#counter"),
    toastContainer: $("#toast-container"),
    lengthMode: $("#length-mode"),
    lengthCustom: $("#length-custom"),
    lengthCustomSuffix: $("#length-custom-suffix"),
    pace: $("#pace"),
    lut: $("#lut"),
    theme: $("#theme"),
    transitions: $("#transitions"),
    audioMix: $("#audio-mix"),
    aspect: $("#aspect"),
    sourceCap: $("#source-cap"),
    momentsPerSource: $("#moments-per-source"),
    speedRamp: $("#speed-ramp"),
    reframe: $("#reframe"),
    keepBursts: $("#keep-bursts"),
    visualDup: $("#visual-dup"),
    strictChrono: $("#strict-chrono"),
    stabilize: $("#stabilize"),
    tonemap: $("#tonemap"),
    startAtDrop: $("#start-at-drop"),
    portraitBg: $("#portrait-bg"),
    polish: $("#polish"),
    telemetryHud: $("#telemetry-hud"),
    autoTitles: $("#auto-titles"),
    cleanAudio: $("#clean-audio"),
    dropPunch: $("#drop-punch"),
    selectAll: $("#select-all"),
    deselectAll: $("#deselect-all"),
    shortcutsBtn: $("#shortcuts-btn"),
    shortcutsModal: $("#shortcuts-modal"),
    shortcutsClose: $("#shortcuts-close"),
    gridSearch: $("#grid-search"),
    generatePlanBtn: $("#generate-plan-btn"),
    render: $("#render"),
    renderPreviewBtn: $("#render-preview-btn"),
    previewStatus: $("#preview-status"),
    previewBadge: $("#preview-badge"),
    previewMessage: $("#preview-message"),
    cacheIndicator: $("#cache-indicator"),
    reopenModalBtn: $("#reopen-modal-btn"),
    modal: $("#modal"),
    modalTitle: $("#modal-title"),
    modalState: $("#modal-state"),
    modalLog: $("#modal-log"),
    renderProgress: $("#render-progress"),
    renderStageLabel: $("#render-stage-label"),
    renderEta: $("#render-eta"),
    renderCpu: $("#render-cpu"),
    modalResult: $("#modal-result"),
    modalVideo: $("#modal-video"),
    modalPath: $("#modal-path"),
    modalExtraOutputs: $("#modal-extra-outputs"),
    modalCancel: $("#modal-cancel"),
    modalClose: $("#modal-close"),
    copyPath: $("#copy-path"),
    revealLink: $("#reveal-link"),
    promoteFinalBtn: $("#promote-final-btn"),
    template: $("#cell-template"),
    planPanel: $("#plan-panel"),
    planTimeline: $("#plan-timeline"),
    planEmpty: $("#plan-empty"),
    planMeta: $("#plan-meta"),
    planUndoBtn: $("#plan-undo-btn"),
    planRedoBtn: $("#plan-redo-btn"),
    planSortTimeBtn: $("#plan-sort-time-btn"),
    planDedupeBtn: $("#plan-dedupe-btn"),
    planMultiAspectWrap: $("#plan-multi-aspect-wrap"),
    planMultiAspect: $("#plan-multi-aspect"),
    planPreviewBtn: $("#plan-preview-btn"),
    planExportPreviewBtn: $("#plan-export-preview-btn"),
    planRenderBtn: $("#plan-render-btn"),
    planTitlesBar: $("#plan-titles-bar"),
    planTitleText: $("#plan-title-text"),
    planTitleSub: $("#plan-title-sub"),
    planOutroText: $("#plan-outro-text"),
    planChaptersCheck: $("#plan-chapters-check"),
    planApplyTitlesBtn: $("#plan-apply-titles-btn"),
    planTileTemplate: $("#plan-tile-template"),
    livePreviewShell: $("#live-preview-shell"),
    liveStage: $("#live-stage"),
    liveBgBlur: $("#live-bg-blur"),
    liveDeckA: $("#live-deck-a"),
    liveDeckB: $("#live-deck-b"),
    liveStill: $("#live-still"),
    liveLutCanvas: $("#live-lut-canvas"),
    liveBlackVeil: $("#live-black-veil"),
    liveTitleOverlay: $("#live-title-overlay"),
    liveTitleMain: $("#live-title-main"),
    liveTitleSub: $("#live-title-sub"),
    liveCutPill: $("#live-cut-pill"),
    liveEnginePill: $("#live-engine-pill"),
    liveBuffering: $("#live-buffering"),
    livePrevBtn: $("#live-prev-btn"),
    livePlayBtn: $("#live-play-btn"),
    liveNextBtn: $("#live-next-btn"),
    liveLoopBtn: $("#live-loop-btn"),
    liveTimecode: $("#live-timecode"),
    liveQuikSmoothBtn: $("#live-quik-smooth-btn"),
    liveStabMode: $("#live-stab-mode"),
    liveAutoPreview: $("#live-auto-preview"),
    liveProxyMode: $("#live-proxy-mode"),
    liveLutEnabled: $("#live-lut-enabled"),
    liveBeatSnap: $("#live-beat-snap"),
    liveMeterMusic: $("#live-meter-music"),
    liveMeterClip: $("#live-meter-clip"),
    exportPresetsBar: $("#export-presets-bar"),
    liveScrubber: $("#live-scrubber"),
    liveScrubberSegments: $("#live-scrubber-segments"),
    liveScrubberWaveform: $("#live-scrubber-waveform"),
    liveScrubberPlayhead: $("#live-scrubber-playhead"),
    liveQuickEdit: $("#live-quick-edit"),
    liveEditLabel: $("#live-edit-label"),
    liveEditWindow: $("#live-edit-window"),
    liveScoreBars: $("#live-score-bars"),
    qeSlipBackLg: $("#qe-slip-back-lg"),
    qeSlipBack: $("#qe-slip-back"),
    qeSlipFwd: $("#qe-slip-fwd"),
    qeSlipFwdLg: $("#qe-slip-fwd-lg"),
    qeFilmstripWrap: $("#qe-filmstrip-wrap"),
    qeFilmstrip: $("#qe-filmstrip"),
    qeFilmstripWindow: $("#qe-filmstrip-window"),
    qeFilmstripHandleL: $("#qe-filmstrip-handle-l"),
    qeFilmstripHandleR: $("#qe-filmstrip-handle-r"),
    qeTrimShortLg: $("#qe-trim-short-lg"),
    qeTrimShort: $("#qe-trim-short"),
    qeTrimLong: $("#qe-trim-long"),
    qeTrimLongLg: $("#qe-trim-long-lg"),
    qeSpeed: $("#qe-speed"),
    qeSpeedSeg: $("#qe-speed-seg"),
    qeTransition: $("#qe-transition"),
    qeTransitionSeg: $("#qe-transition-seg"),
    qeSpotlight: $("#qe-spotlight"),
    qeSplit: $("#qe-split"),
    qeStabilize: $("#qe-stabilize"),
    qeStabSeg: $("#qe-stab-seg"),
    qePin: $("#qe-pin"),
    qeSwap: $("#qe-swap"),
    qeMoveLeft: $("#qe-move-left"),
    qeMoveRight: $("#qe-move-right"),
    qeRemove: $("#qe-remove"),
    planInspector: $("#plan-inspector"),
    inspectorTitle: $("#inspector-title"),
    inspectorSubtitle: $("#inspector-subtitle"),
    inspectorBody: $("#inspector-body"),
    inspectorClose: $("#inspector-close"),
    importPanel: $("#import-panel"),
    importSince: $("#import-since"),
    importUntil: $("#import-until"),
    importSources: $("#import-sources"),
    importBtn: $("#import-btn"),
    dryRunBtn: $("#dry-run-btn"),
    importStatus: $("#import-status"),
    importStateBadge: $("#import-state-badge"),
    importProgress: $("#import-progress"),
    importError: $("#import-error"),
    importSuccess: $("#import-success"),
    importSuccessMsg: $("#import-success .import-success-msg"),
    importDest: $("#import-dest"),
    importUseFolder: $("#import-use-folder"),
    importLog: $("#import-log"),
    songSection: $("#song-section"),
    songCurrentPath: $("#song-current-path"),
    songMeta: $("#song-meta"),
    songSparkline: $("#song-sparkline"),
    songAudio: $("#song-audio"),
    songFile: $("#song-file"),
    songPath: $("#song-path"),
    songUsePathBtn: $("#song-use-path-btn"),
    songCandidates: $("#song-candidates"),
    songRecents: $("#song-recents"),
  };

  // -------- Toast helper (replaces blocking window.alert) --------
  function toast(message, kind = "") {
    if (!els.toastContainer) return;
    const node = document.createElement("div");
    node.className = `toast${kind ? " " + kind : ""}`;
    node.textContent = message;
    els.toastContainer.appendChild(node);
    setTimeout(() => node.remove(), 4200);
  }

  // -------- API helpers --------
  async function api(method, url, body) {
    const opts = { method, headers: { "Content-Type": "application/json" } };
    if (body !== undefined) opts.body = JSON.stringify(body);
    const res = await fetch(url, opts);
    if (!res.ok) {
      let detail = "";
      try {
        const j = await res.json();
        detail = j.detail || j.error || "";
      } catch {}
      throw new Error(detail || `${method} ${url} -> ${res.status}`);
    }
    return res.json();
  }

  let isRustEngine = false;
  let rustRealtimePreview = false;

  async function loadEngineInfo() {
    if (!els.engineBadge) return;
    try {
      const info = await fetch("/api/engine").then((r) => (r.ok ? r.json() : null));
      if (!info || !info.engine) return;
      isRustEngine = info.engine === "rust";
      rustRealtimePreview = Boolean(info.realtime_preview || isRustEngine);
      els.engineBadge.textContent = isRustEngine ? "⚡ Rust" : "Python";
      els.engineBadge.classList.toggle("is-rust", isRustEngine);
      els.engineBadge.classList.remove("hidden");
      els.engineBadge.title = isRustEngine
        ? `Native Rust editor server v${info.version || "0.9.0"} (${info.workers || ""} threads, real-time preview)`
        : `Python editor server v${info.version || "0.9.0"}`;
      updateLiveEnginePill();
    } catch {
      // Optional endpoint on older servers.
    }
  }

  async function loadSources() {
    setStatus("Loading sources…");
    try {
      sources = await fetch("/api/sources").then((r) => {
        if (!r.ok) throw new Error(`GET /api/sources -> ${r.status}`);
        return r.json();
      });
      excluded.clear();
      sourceThumbByPath.clear();
      for (const s of sources) {
        if (s.selected === false) excluded.add(s.path);
        if (s.path && s.thumb_url) sourceThumbByPath.set(s.path, s.thumb_url);
      }
      renderGrid();
      updateCounter();
      if (!sources.length) setStatus("No sources found. Drop clips into the watched folder and reload.");
      else setStatus("", true);
    } catch (err) {
      setStatus(`Failed to load sources: ${err.message}`, false, true);
    }
  }

  async function loadOptions() {
    try {
      const opts = await fetch("/api/options").then((r) => {
        if (!r.ok) throw new Error(`GET /api/options -> ${r.status}`);
        return r.json();
      });
      fillSelect(els.lut, [
        { value: "", label: "default" },
        { value: "none", label: "none (no LUT)" },
        ...(opts.luts || []).map((l) => ({ value: l.name, label: l.name })),
      ]);
      themes.clear();
      for (const t of opts.themes || []) themes.set(t.name, t);
      fillSelect(els.theme, [
        { value: "", label: "custom" },
        ...(opts.themes || []).map((t) => ({ value: t.name, label: t.name })),
      ]);
    } catch (err) {
      console.warn("Failed to load render options:", err);
    }
  }

  function fillSelect(select, items) {
    const current = select.value;
    select.replaceChildren();
    for (const item of items) {
      const opt = document.createElement("option");
      opt.value = item.value;
      opt.textContent = item.label;
      select.appendChild(opt);
    }
    if (items.some((item) => item.value === current)) select.value = current;
  }

  function setStatus(text, hide = false, error = false) {
    els.status.textContent = text;
    els.status.classList.toggle("hidden", hide);
    els.status.classList.toggle("error", error);
  }

  // -------- Grid Rendering & Filtering --------
  function isSourceInPlan(src) {
    return inPlanPaths.has(src.path) || (!currentPlan && Boolean(src.in_plan));
  }

  function matchesFilter(src) {
    if (searchQuery && !src.name.toLowerCase().includes(searchQuery)) return false;
    if (activeFilter === "all") return true;
    if (activeFilter === "selected") return !excluded.has(src.path);
    if (activeFilter === "favorited") return favorited.has(src.path);
    if (activeFilter === "banned") return banned.has(src.path);
    if (activeFilter === "not_in_plan") return !isSourceInPlan(src);
    return src.kind === activeFilter;
  }

  function renderGrid() {
    els.grid.replaceChildren();
    const frag = document.createDocumentFragment();
    for (const s of sources) {
      if (matchesFilter(s)) frag.appendChild(buildCell(s));
    }
    els.grid.appendChild(frag);
  }

  function buildCell(src) {
    const node = els.template.content.firstElementChild.cloneNode(true);
    const thumbWrap = node.querySelector(".thumb-wrap");
    const img = node.querySelector(".thumb");
    const badge = node.querySelector(".badge");
    const badgesWrap = node.querySelector(".cell-badges");
    const name = node.querySelector(".name");

    img.src = src.thumb_url;
    img.alt = src.name;
    name.textContent = src.name;
    name.title = src.path;

    const code = KIND_BADGE[src.kind] || "?";
    badge.textContent = code;
    badge.classList.add(`kind-${code}`);

    if (badgesWrap) {
      const addPill = (text, cls) => {
        const sp = document.createElement("span");
        sp.className = `cell-meta-pill ${cls}`;
        sp.textContent = text;
        badgesWrap.appendChild(sp);
      };
      if (isSourceInPlan(src)) addPill("✓ Plan", "pill-plan");
      if (src.has_hilight) addPill("★ HiLight", "pill-hilight");
      if (src.has_face) addPill("🙂 Face", "pill-face");
      if (src.is_hdr) addPill("HDR", "pill-hdr");
    }

    const isSelected = !excluded.has(src.path);
    setCellSelected(node, isSelected);
    node.dataset.path = src.path;

    thumbWrap.addEventListener("click", () => toggle(node, src.path));
    thumbWrap.addEventListener("keydown", (e) => {
      if (e.key === " " || e.key === "Enter") {
        e.preventDefault();
        toggle(node, src.path);
      }
    });

    const addPlanBtn = node.querySelector(".pref-add-plan");
    if (addPlanBtn) {
      addPlanBtn.classList.toggle("hidden", !currentPlan);
      addPlanBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        if (!currentPlan) {
          toast("Generate a plan first.", "error");
          return;
        }
        const insertAt = inspectedEntryIdx != null ? inspectedEntryIdx + 1 : null;
        const op = { op: "insert_clip", source: src.path };
        if (insertAt != null) op.at_index = insertAt;
        editPlan([op], insertAt != null ? insertAt : extractPlanEntries(currentPlan).length);
        toast(`Added ${src.name} to plan`, "ok");
      });
    }

    const favBtn = node.querySelector(".pref-fav");
    const banBtn = node.querySelector(".pref-ban");
    if (favBtn) {
      favBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        togglePreference(node, src.path, "favorited");
      });
    }
    if (banBtn) {
      banBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        togglePreference(node, src.path, "banned");
      });
    }
    applyPreferenceClasses(node, src.path);
    return node;
  }

  function setCellSelected(cell, isSelected) {
    cell.classList.toggle("selected", isSelected);
    const wrap = cell.querySelector(".thumb-wrap");
    if (wrap) wrap.setAttribute("aria-pressed", String(isSelected));
  }

  function toggle(cell, path) {
    if (excluded.has(path)) excluded.delete(path);
    else excluded.add(path);
    setCellSelected(cell, !excluded.has(path));
    updateCounter();
    scheduleSave();
  }

  function updateCounter() {
    const total = sources.length;
    const sel = total - excluded.size;
    els.counter.textContent = `${sel} of ${total} selected`;
  }

  // -------- Selection persistence (debounced + flushable) --------
  function scheduleSave() {
    if (saveTimer) clearTimeout(saveTimer);
    saveTimer = setTimeout(saveSelection, 400);
  }

  async function saveSelection() {
    if (saveTimer) {
      clearTimeout(saveTimer);
      saveTimer = null;
    }
    try {
      await api("POST", "/api/selection", { excluded: [...excluded] });
    } catch (err) {
      console.warn("Failed to persist selection:", err);
      toast(`Could not save selection: ${err.message}`, "error");
    }
  }

  async function flushPendingSaves() {
    const ops = [];
    if (saveTimer) ops.push(saveSelection());
    if (prefsSaveTimer) ops.push(savePreferences());
    if (ops.length) await Promise.all(ops);
  }

  // -------- Bulk actions --------
  function selectAll() {
    excluded.clear();
    for (const cell of els.grid.children) setCellSelected(cell, true);
    updateCounter();
    scheduleSave();
  }
  function deselectAll() {
    excluded.clear();
    for (const s of sources) excluded.add(s.path);
    for (const cell of els.grid.children) setCellSelected(cell, false);
    updateCounter();
    scheduleSave();
  }

  // -------- Shared render payload builder --------
  function buildRenderPayload(isPreview = false) {
    const momentsPerSource = els.momentsPerSource
      ? clampInt(els.momentsPerSource.value, 1, 8, 1)
      : 1;
    // Keep source_cap >= momentsPerSource so raising "Moments / source" isn't
    // silently clamped back to 1 by a stale Reuse input.
    const rawCap = clampInt(els.sourceCap.value, 1, 8, 1);
    const effectiveCap = Math.max(rawCap, momentsPerSource);

    const body = compactPayload({
      excluded: [...excluded],
      max_length: resolveMaxLength(),
      pace: els.pace.value || "auto",
      lut: els.lut.value || null,
      theme: els.theme.value || null,
      transitions: els.transitions.value || null,
      audio_mix: els.audioMix.value || null,
      aspect: els.aspect.value || null,
      source_cap: effectiveCap,
      moments_per_source: momentsPerSource,
      no_speed_ramp: !els.speedRamp.checked,
      no_reframe: !els.reframe.checked,
      burst_window_s: els.keepBursts.checked ? 0 : 3,
      visual_dup_threshold: clampInt(els.visualDup.value, 0, 64, 8),
      strict_chronological: els.strictChrono.checked || null,
      stabilize: (els.stabilize && els.stabilize.checked) || null,
      no_tonemap: (els.tonemap && !els.tonemap.checked) || null,
      start_at_drop: (els.startAtDrop && els.startAtDrop.checked) || null,
      portrait_bg: (els.portraitBg && els.portraitBg.value) || null,
      no_polish: (els.polish && !els.polish.checked) || null,
      telemetry_hud: (els.telemetryHud && els.telemetryHud.checked) || null,
      titles: (els.autoTitles && els.autoTitles.checked) ? "auto" : null,
      no_clean_audio: (els.cleanAudio && !els.cleanAudio.checked) || null,
      drop_punch: (els.dropPunch && els.dropPunch.checked) ? true : null,
    });
    if (isPreview) Object.assign(body, { preview: true });
    return body;
  }

  function setRenderButtonsDisabled(disabled) {
    els.render.disabled = disabled;
    els.renderPreviewBtn.disabled = disabled;
    if (els.generatePlanBtn) els.generatePlanBtn.disabled = disabled;
    if (els.planPreviewBtn) els.planPreviewBtn.disabled = disabled;
    if (els.planRenderBtn) els.planRenderBtn.disabled = disabled;
  }

  // -------- Score-only Plan generation --------
  async function generatePlan() {
    if (!currentSongPath) {
      toast("Pick a song first before generating a plan.", "error");
      return;
    }
    await flushPendingSaves();
    setRenderButtonsDisabled(true);
    setStatus("Scoring clips and building Plan…");
    try {
      const body = buildRenderPayload(false);
      const res = await api("POST", "/api/plan/generate", body);
      setStatus("", true);
      if (res && res.plan) {
        const entries = extractPlanEntries(res.plan);
        renderPlanTimeline(entries, res.plan);
        toast(
          `Plan ready: ${entries.length} entries${res.cache_hit ? " (cached analysis)" : ""}.`,
          "ok",
        );
      } else {
        await loadPlan();
      }
    } catch (err) {
      setStatus("", true);
      toast(`Plan generation failed: ${err.message}`, "error");
    } finally {
      setRenderButtonsDisabled(currentJobRunning);
    }
  }

  // -------- Render flow --------
  async function startRender(isPreview = false) {
    if (!currentSongPath) {
      toast("Pick a song first before rendering.", "error");
      return;
    }
    await flushPendingSaves();
    const body = buildRenderPayload(isPreview);
    await launchRenderJob("/api/render", body, isPreview, renderSummary(body));
  }

  let activeExportPreset = null;

  async function renderCurrentPlan(isPreview = false) {
    if (!currentPlan) {
      toast("Generate a plan first.", "error");
      return;
    }
    const multiAspect = !isPreview && Boolean(els.planMultiAspect && els.planMultiAspect.checked);
    const payload = { preview: !!isPreview };
    if (multiAspect) payload.multi_aspect = true;
    if (!isPreview && activeExportPreset) {
      if (activeExportPreset.resolution) payload.resolution = activeExportPreset.resolution;
      if (activeExportPreset.target_bitrate) payload.target_bitrate = activeExportPreset.target_bitrate;
      if (activeExportPreset.aspect) payload.aspect = activeExportPreset.aspect;
      if (activeExportPreset.rust_render) payload.rust_render = true;
    }
    const label = `POST /api/render-plan  ${isPreview ? "preview=true" : "final"}${multiAspect ? "  aspects=16:9+9:16" : ""}  entries=${extractPlanEntries(currentPlan).length}`;
    await launchRenderJob("/api/render-plan", payload, isPreview, label);
  }

  async function launchRenderJob(endpoint, body, isPreview, summaryLine) {
    openModal(isPreview);
    setModalState("starting…");
    appendLog(summaryLine);
    currentJobRunning = true;
    setRenderButtonsDisabled(true);
    currentIsPreview = isPreview;
    showPreviewStatus(isPreview, true);
    try {
      const { job_id } = await api("POST", endpoint, body);
      currentJobId = job_id;
      pollFailures = 0;
      appendLog(`job_id = ${job_id}`);
      if (els.modalCancel) els.modalCancel.classList.remove("hidden");
      pollStatus();
    } catch (err) {
      setModalState(`error: ${err.message}`, "error");
      currentJobRunning = false;
      setRenderButtonsDisabled(false);
      hidePreviewStatus();
    }
  }

  async function renderPreview() {
    if (!currentSongPath) {
      toast("Pick a song first before previewing.", "error");
      return;
    }
    if (!currentPlan) {
      await generatePlan();
    }
    if (currentPlan) {
      focusAndPlayLivePreview(0);
      return;
    }
    return startRender(true);
  }

  async function cancelActiveRender() {
    if (!currentJobId || !currentJobRunning) return;
    try {
      await api("POST", `/api/cancel/${encodeURIComponent(currentJobId)}`, {});
      setModalState("cancelling…");
      toast("Cancellation requested…");
    } catch (err) {
      toast(`Cancel failed: ${err.message}`, "error");
    }
  }

  function showPreviewStatus(isPreview, running = false) {
    if (!isPreview && !running) {
      hidePreviewStatus();
      return;
    }
    els.previewStatus.classList.remove("hidden");
    els.previewBadge.textContent = isPreview ? "Preview" : "Render";
    els.previewMessage.textContent = isPreview
      ? "Preview render: quarter-res, no LUT — fast iteration."
      : "Final render in progress…";
    if (els.reopenModalBtn) {
      els.reopenModalBtn.classList.toggle("hidden", !running);
    }
    els.cacheIndicator.classList.add("hidden");
  }

  function hidePreviewStatus() {
    els.previewStatus.classList.add("hidden");
    els.cacheIndicator.classList.add("hidden");
    if (els.reopenModalBtn) els.reopenModalBtn.classList.add("hidden");
  }

  function clampInt(v, min, max, dflt) {
    const n = parseInt(v, 10);
    if (!Number.isFinite(n)) return dflt;
    return Math.max(min, Math.min(max, n));
  }

  function resolveMaxLength() {
    const mode = (els.lengthMode && els.lengthMode.value) || "full";
    if (mode === "full") return null;
    if (mode === "custom") {
      return clampInt(els.lengthCustom && els.lengthCustom.value, 10, 600, 90);
    }
    const n = parseInt(mode, 10);
    return Number.isFinite(n) ? n : null;
  }

  function syncLengthCustomVisibility() {
    const isCustom = els.lengthMode && els.lengthMode.value === "custom";
    if (els.lengthCustom) els.lengthCustom.classList.toggle("hidden", !isCustom);
    if (els.lengthCustomSuffix) {
      els.lengthCustomSuffix.classList.toggle("hidden", !isCustom);
    }
    if (lastSongInfo) renderSparkline(lastSongInfo);
  }

  function compactPayload(body) {
    return Object.fromEntries(Object.entries(body).filter(([, value]) => value !== null && value !== ""));
  }

  function renderSummary(body) {
    const lengthLabel = body.max_length == null ? "full song" : `${body.max_length}s`;
    const bits = [
      `excluded=${(body.excluded || []).length}`,
      `length=${lengthLabel}`,
      `pace=${body.pace}`,
      `lut=${body.lut || "default"}`,
      `theme=${body.theme || "custom"}`,
      `transitions=${body.transitions}`,
      `audio=${body.audio_mix}`,
      `aspect=${body.aspect}`,
      `reuse=${body.source_cap}`,
      `moments=${body.moments_per_source || 1}`,
      `vdup=${body.visual_dup_threshold ?? 8}`,
      `nearby=${body.burst_window_s === 0 ? "keep" : "filter"}`,
    ];
    if (body.strict_chronological) bits.push("strict_chrono");
    if (body.stabilize) bits.push("stabilize");
    if (body.no_tonemap) bits.push("no_tonemap");
    if (body.start_at_drop) bits.push("start_at_drop");
    if (body.portrait_bg && body.portrait_bg !== "blur") bits.push(`portrait_bg=${body.portrait_bg}`);
    if (body.no_polish) bits.push("no_polish");
    if (body.telemetry_hud) bits.push("telemetry_hud");
    if (body.titles === "auto") bits.push("titles=auto");
    if (body.no_clean_audio) bits.push("no_clean_audio");
    if (body.drop_punch) bits.push("drop_punch");
    if (body.no_speed_ramp) bits.push("no_speed_ramp");
    if (body.no_reframe) bits.push("no_reframe");
    if (body.preview) bits.push("preview");
    return `POST /api/render  ${bits.join("  ")}`;
  }

  function applyTheme() {
    const theme = themes.get(els.theme.value);
    if (!theme) return;
    if (theme.lut) els.lut.value = theme.lut;
    if (theme.pace) els.pace.value = theme.pace;
    if (theme.transitions) els.transitions.value = theme.transitions;
    if (theme.audio_mix) els.audioMix.value = theme.audio_mix;
    els.speedRamp.checked = theme.no_speed_ramp !== true;
  }

  async function pollStatus() {
    if (!currentJobId) return;
    try {
      const s = await fetch(`/api/status/${encodeURIComponent(currentJobId)}`).then((r) => {
        if (!r.ok) throw new Error(`GET /api/status -> ${r.status}`);
        return r.json();
      });
      pollFailures = 0;
      const stateCls = s.state === "done" ? "done" : (s.state === "error" || s.state === "cancelled") ? "error" : "";
      setModalState(s.state, stateCls);
      if (s.log_tail) replaceLog(s.log_tail);
      if (s && s.cache_hit) {
        els.cacheIndicator.classList.remove("hidden");
      }
      updateRenderProgress(s);
      if (s.state === "done") {
        finalizeProgressBar();
        currentJobRunning = false;
        if (els.modalCancel) els.modalCancel.classList.add("hidden");
        showResult(s.output_path || "", currentJobId, !!s.is_preview, s.extra_outputs || []);
        setRenderButtonsDisabled(false);
        hidePreviewStatus();
        loadPlan();
        toast(s.is_preview ? "Preview ready!" : "Final aftermovie rendered!", "ok");
        return;
      }
      if (s.state === "error" || s.state === "cancelled") {
        currentJobRunning = false;
        if (els.modalCancel) els.modalCancel.classList.add("hidden");
        setRenderButtonsDisabled(false);
        hidePreviewStatus();
        if (s.state === "cancelled") toast("Render cancelled.");
        return;
      }
      pollTimer = setTimeout(pollStatus, 1000);
    } catch (err) {
      pollFailures += 1;
      if (pollFailures === 1 || pollFailures % 5 === 0) {
        appendLog(`status poll failed (${pollFailures}): ${err.message}`);
      }
      setModalState(`server disconnected; retrying (${pollFailures})`, "error");
      if (pollFailures >= 10) {
        appendLog("status polling stopped. Reopen the current GUI URL and start the render again.");
        currentJobRunning = false;
        setRenderButtonsDisabled(false);
        hidePreviewStatus();
        currentJobId = null;
        return;
      }
      pollTimer = setTimeout(pollStatus, 2000);
    }
  }

  function appendLog(line) {
    els.modalLog.textContent += (els.modalLog.textContent ? "\n" : "") + line;
    els.modalLog.scrollTop = els.modalLog.scrollHeight;
  }
  function replaceLog(text) {
    els.modalLog.textContent = text;
    els.modalLog.scrollTop = els.modalLog.scrollHeight;
  }
  function setModalState(text, cls = "") {
    els.modalState.textContent = text;
    els.modalState.className = `modal-state${cls ? " " + cls : ""}`;
  }

  const STAGE_LABELS = {
    "": "idle",
    analyze: "Analyzing source folder",
    score: "Scoring candidates",
    prerender: "Prerendering Entry",
    assemble: "Assembling cuts",
    mux: "Muxing audio",
    done: "Done",
    error: "Error",
    cancelled: "Cancelled",
  };

  function formatEta(seconds) {
    if (seconds == null || !Number.isFinite(seconds) || seconds <= 0) return "";
    if (seconds < 60) return `~${Math.ceil(seconds)}s left`;
    const m = Math.floor(seconds / 60);
    const s = Math.floor(seconds % 60);
    return `~${m}m${s.toString().padStart(2, "0")}s left`;
  }

  function updateRenderProgress(s) {
    if (!s) return;
    const pct = Math.max(0, Math.min(100, Number(s.progress_percent) || 0));
    els.renderProgress.value = pct;
    const stageBase = STAGE_LABELS[s.stage] != null ? STAGE_LABELS[s.stage] : s.stage;
    let label = stageBase;
    if (s.stage === "prerender" && s.stage_total > 0) {
      label = `${stageBase} ${s.stage_index} of ${s.stage_total}`;
    }
    els.renderStageLabel.textContent = `${label}  ·  ${pct.toFixed(1)}%`;
    els.renderEta.textContent = pct >= 5 ? formatEta(s.eta_s) : "";
    if (typeof s.cpu_seconds_used === "number" && s.cpu_seconds_used > 0) {
      els.renderCpu.textContent = `CPU ${s.cpu_seconds_used.toFixed(1)}s`;
    } else {
      els.renderCpu.textContent = "";
    }
  }

  function resetRenderProgress() {
    if (!els.renderProgress) return;
    els.renderProgress.value = 0;
    els.renderStageLabel.textContent = "starting…";
    els.renderEta.textContent = "";
    els.renderCpu.textContent = "";
  }

  function finalizeProgressBar() {
    els.renderProgress.value = 100;
    els.renderEta.textContent = "";
  }

  function openModal(isPreview = false) {
    lastFocusedBeforeModal = document.activeElement;
    if (els.modalTitle) {
      els.modalTitle.textContent = isPreview ? "Rendering Preview…" : "Rendering Final…";
    }
    els.modal.classList.remove("hidden");
    els.modalResult.classList.add("hidden");
    if (els.modalVideo) {
      els.modalVideo.pause();
      els.modalVideo.removeAttribute("src");
      els.modalVideo.classList.add("hidden");
    }
    if (els.promoteFinalBtn) els.promoteFinalBtn.classList.add("hidden");
    els.modalLog.textContent = "";
    resetRenderProgress();
    els.modalClose.focus();
  }

  function closeModal() {
    els.modal.classList.add("hidden");
    if (els.modalVideo) els.modalVideo.pause();
    // Do NOT kill polling when a job is still running — keep tracking in the
    // background so buttons re-enable on completion and the user can reopen.
    if (!currentJobRunning && pollTimer) {
      clearTimeout(pollTimer);
      pollTimer = null;
    }
    if (lastFocusedBeforeModal && typeof lastFocusedBeforeModal.focus === "function") {
      lastFocusedBeforeModal.focus();
    }
  }

  function showResult(outputPath, jobId, isPreview, extraOutputs = []) {
    if (!outputPath) return;
    els.modalPath.textContent = outputPath;
    els.revealLink.href = `file://${encodeURI(outputPath)}`;
    if (els.modalExtraOutputs) {
      els.modalExtraOutputs.replaceChildren();
      if (Array.isArray(extraOutputs) && extraOutputs.length) {
        const lbl = document.createElement("p");
        lbl.textContent = "Additional aspect outputs:";
        els.modalExtraOutputs.appendChild(lbl);
        for (const p of extraOutputs) {
          const code = document.createElement("code");
          code.className = "path";
          code.textContent = String(p);
          els.modalExtraOutputs.appendChild(code);
        }
        els.modalExtraOutputs.classList.remove("hidden");
      } else {
        els.modalExtraOutputs.classList.add("hidden");
      }
    }
    if (els.modalVideo && jobId) {
      els.modalVideo.src = `/api/media/output/${encodeURIComponent(jobId)}?t=${Date.now()}`;
      els.modalVideo.classList.remove("hidden");
    }
    if (els.promoteFinalBtn) {
      els.promoteFinalBtn.classList.toggle("hidden", !isPreview);
    }
    els.modalResult.classList.remove("hidden");
  }

  async function copyPath() {
    const path = els.modalPath.textContent;
    if (!path) return;
    try {
      await navigator.clipboard.writeText(path);
      els.copyPath.textContent = "Copied!";
      setTimeout(() => (els.copyPath.textContent = "Copy path"), 1200);
    } catch {
      els.copyPath.textContent = "Copy failed";
    }
  }

  // -------- Editable Plan timeline + "Why this won?" Inspector --------
  async function loadPlan() {
    try {
      const res = await fetch("/api/plan", { headers: { "Accept": "application/json" } });
      if (!res.ok) {
        showPlanEmpty();
        return;
      }
      const data = await res.json();
      const entries = extractPlanEntries(data);
      if (!entries.length) {
        showPlanEmpty();
        return;
      }
      renderPlanTimeline(entries, data);
    } catch (err) {
      console.warn("Failed to load plan:", err);
      showPlanEmpty();
    }
  }

  function extractPlanEntries(data) {
    if (!data) return [];
    if (Array.isArray(data)) return data;
    if (Array.isArray(data.entries)) return data.entries;
    return [];
  }

  function showPlanEmpty() {
    currentPlan = null;
    inPlanPaths.clear();
    lastPlayingPlanIdx = -1;
    inspectedEntryIdx = null;
    els.planPanel.classList.remove("hidden");
    els.planTimeline.replaceChildren();
    els.planEmpty.classList.remove("hidden");
    els.planMeta.textContent = "";
    if (els.planInspector) els.planInspector.classList.add("hidden");
    if (els.planPreviewBtn) els.planPreviewBtn.classList.add("hidden");
    if (els.planExportPreviewBtn) els.planExportPreviewBtn.classList.add("hidden");
    if (els.planRenderBtn) els.planRenderBtn.classList.add("hidden");
    if (els.planUndoBtn) els.planUndoBtn.classList.add("hidden");
    if (els.planRedoBtn) els.planRedoBtn.classList.add("hidden");
    if (els.planSortTimeBtn) els.planSortTimeBtn.classList.add("hidden");
    if (els.planDedupeBtn) els.planDedupeBtn.classList.add("hidden");
    if (els.planMultiAspectWrap) els.planMultiAspectWrap.classList.add("hidden");
    if (els.planTitlesBar) els.planTitlesBar.classList.add("hidden");
    teardownLivePreview();
    renderGrid();
  }

  function updateHistoryButtons(plan) {
    const h = plan && plan._history ? plan._history : null;
    if (els.planUndoBtn) {
      els.planUndoBtn.classList.remove("hidden");
      els.planUndoBtn.disabled = !(h && h.can_undo);
    }
    if (els.planRedoBtn) {
      els.planRedoBtn.classList.remove("hidden");
      els.planRedoBtn.disabled = !(h && h.can_redo);
    }
  }

  function syncTitlesBarFromPlan(plan) {
    if (!els.planTitlesBar) return;
    els.planTitlesBar.classList.remove("hidden");
    const cards = (plan && Array.isArray(plan.titles)) ? plan.titles : [];
    const intro = cards.find((c) => c && c.kind === "intro") || {};
    const outro = cards.find((c) => c && c.kind === "outro") || {};
    const hasChapters = cards.some((c) => c && c.kind === "chapter");
    if (els.planTitleText) els.planTitleText.value = intro.text || "";
    if (els.planTitleSub) els.planTitleSub.value = intro.subtitle || "";
    if (els.planOutroText) els.planOutroText.value = outro.text || "";
    if (els.planChaptersCheck) els.planChaptersCheck.checked = hasChapters;
  }

  function mapChapterLabelsByIndex(entries, plan) {
    const map = new Map();
    const cards = (plan && Array.isArray(plan.titles))
      ? plan.titles.filter((c) => c && c.kind === "chapter")
      : [];
    if (!cards.length || !entries.length) return map;
    for (const card of cards) {
      const at = Number(card.start_s ?? card.at_s ?? NaN);
      const label = String(card.text || card.title || card.label || "").trim();
      if (!label || !Number.isFinite(at)) continue;
      let bestIdx = 0;
      let bestDist = Infinity;
      let cursor = 0;
      entries.forEach((e, i) => {
        const beatT = Number.isFinite(Number(e.beat_time_s)) ? Number(e.beat_time_s) : cursor;
        const d = Math.abs(beatT - at);
        if (d < bestDist) {
          bestDist = d;
          bestIdx = i;
        }
        cursor += Number(e.out_duration_s) || (Number(e.end_s) - Number(e.start_s)) || 0;
      });
      if (!map.has(bestIdx)) map.set(bestIdx, label);
    }
    return map;
  }

  function renderPlanTimeline(entries, plan, editContext = null) {
    currentPlan = plan || { entries };
    const prevPlanKey = [...inPlanPaths].sort().join("\n");
    inPlanPaths.clear();
    for (const e of entries) {
      if (e.source) inPlanPaths.add(e.source);
      if (e.origin_still) inPlanPaths.add(e.origin_still);
    }
    const nextPlanKey = [...inPlanPaths].sort().join("\n");
    lastPlayingPlanIdx = -1;
    els.planPanel.classList.remove("hidden");
    els.planEmpty.classList.add("hidden");
    if (els.planPreviewBtn) els.planPreviewBtn.classList.remove("hidden");
    if (els.planExportPreviewBtn) els.planExportPreviewBtn.classList.remove("hidden");
    if (els.planRenderBtn) els.planRenderBtn.classList.remove("hidden");
    if (els.planMultiAspectWrap) els.planMultiAspectWrap.classList.remove("hidden");
    updateHistoryButtons(currentPlan);
    syncTitlesBarFromPlan(currentPlan);

    const chapterByIdx = mapChapterLabelsByIndex(entries, currentPlan);
    const sourceCounts = new Map();
    for (const e of entries) {
      const k = e.origin_still || e.source || "";
      if (k) sourceCounts.set(k, (sourceCounts.get(k) || 0) + 1);
    }
    let dupCount = 0;
    for (const c of sourceCounts.values()) {
      if (c > 1) dupCount += (c - 1);
    }
    if (els.planSortTimeBtn) {
      els.planSortTimeBtn.classList.remove("hidden");
    }
    if (els.planDedupeBtn) {
      els.planDedupeBtn.classList.remove("hidden");
      els.planDedupeBtn.classList.toggle("has-dups", dupCount > 0);
      els.planDedupeBtn.textContent = dupCount > 0
        ? `🧹 Remove ${dupCount} Duplicate${dupCount === 1 ? "" : "s"}`
        : "🧹 Deduplicate";
    }
    els.planTimeline.replaceChildren();
    const frag = document.createDocumentFragment();
    entries.forEach((entry, idx) => {
      const k = entry.origin_still || entry.source || "";
      const isDup = (sourceCounts.get(k) || 0) > 1;
      frag.appendChild(buildPlanTile(entry, idx, entries.length, chapterByIdx.get(idx) || null, isDup));
    });
    els.planTimeline.appendChild(frag);
    const totalDur = entries.reduce(
      (sum, e) => sum + (Number(e.out_duration_s) || (Number(e.end_s) - Number(e.start_s)) || 0),
      0,
    );
    const bits = [`${entries.length} entr${entries.length === 1 ? "y" : "ies"}`];
    if (totalDur > 0) bits.push(`${totalDur.toFixed(1)}s total`);
    if (plan && plan.target_length_s) bits.push(`target ${Number(plan.target_length_s).toFixed(0)}s`);
    els.planMeta.textContent = bits.join(" · ");

    // Only re-render the clip grid when plan membership actually changed so
    // live edits (slip, trim, speed, transition, reorder, titles) stay <5ms.
    if (sources.length && prevPlanKey !== nextPlanKey) renderGrid();

    if (inspectedEntryIdx != null && inspectedEntryIdx < entries.length) {
      openPlanInspector(inspectedEntryIdx);
    } else if (els.planInspector) {
      inspectedEntryIdx = null;
      els.planInspector.classList.add("hidden");
    }
    if (lastSongInfo) renderSparkline(lastSongInfo);
    syncLivePreviewWithPlan(currentPlan, editContext);
    syncPlayingPlanTile();
  }

  function buildPlanTile(entry, idx = 0, total = 1, chapterLabel = null, isDup = false) {
    const node = els.planTileTemplate.content.firstElementChild.cloneNode(true);
    const img = node.querySelector(".plan-thumb");
    const transitionBadge = node.querySelector(".plan-transition");
    const speedBadge = node.querySelector(".plan-speed");
    const durationEl = node.querySelector(".plan-duration");
    const scorePill = node.querySelector(".plan-score-pill");
    const nameEl = node.querySelector(".plan-name");
    const reasonsEl = node.querySelector(".plan-reasons");
    const audioEl = node.querySelector(".plan-audio");
    const audioBar = node.querySelector(".plan-audio-bar");

    // Resolve original still path first so photos show real thumbnails + names.
    const displayPath = entry.origin_still || entry.source || "";
    const thumbUrl =
      entry.thumb_url
      || sourceThumbByPath.get(displayPath)
      || sourceThumbByPath.get(entry.source)
      || "";
    const baseName = basename(displayPath);
    if (thumbUrl) {
      img.src = thumbUrl;
      img.alt = baseName;
    } else {
      img.classList.add("placeholder");
      img.removeAttribute("src");
      img.alt = "no thumbnail";
    }
    // Prevent native <img> dragging from hijacking .plan-tile drag-and-drop.
    img.draggable = false;

    nameEl.textContent = baseName;
    nameEl.title = displayPath;

    const dur = Number(entry.out_duration_s);
    const computed = Number(entry.end_s) - Number(entry.start_s);
    const shown = Number.isFinite(dur) && dur > 0 ? dur : (Number.isFinite(computed) ? computed : 0);
    durationEl.textContent = `${shown.toFixed(1)}s`;

    if (scorePill && Number.isFinite(Number(entry.score))) {
      scorePill.textContent = `★ ${Number(entry.score).toFixed(1)}`;
      scorePill.classList.remove("hidden");
    }

    const s0 = Number(entry.speed_start ?? entry.speed ?? 1);
    const s1 = Number(entry.speed_end ?? entry.speed ?? 1);
    if (speedBadge && (Math.abs(s0 - 1) > 0.05 || Math.abs(s1 - 1) > 0.05)) {
      const slowPrefix = s0 < 0.85 && s1 < 0.85 ? "🐢 " : "";
      speedBadge.textContent = Math.abs(s0 - s1) > 0.05
        ? `${slowPrefix}${s0.toFixed(1)}×→${s1.toFixed(1)}×`
        : `${slowPrefix}${s0.toFixed(1)}×`;
      speedBadge.classList.remove("hidden");
    }

    const t = entry.transition_in;
    if (t && typeof t === "object" && t.kind) {
      const kind = String(t.kind);
      transitionBadge.textContent = kind;
      transitionBadge.classList.remove("hidden");
      transitionBadge.classList.add(`kind-${kind}`);
    }

    const addSmartPill = (text, extraCls = "") => {
      const pill = document.createElement("span");
      pill.className = `plan-reason${extraCls ? " " + extraCls : ""}`;
      pill.textContent = text;
      reasonsEl.appendChild(pill);
    };
    if (chapterLabel) addSmartPill(chapterLabel, "pill-day");
    if (isDup) addSmartPill("🔁 Dup", "pill-dup");
    if (entry.audio_spotlight || Number(entry.audio_interest || 0) >= 0.7) {
      addSmartPill("🎙️ Spotlight", "pill-spotlight");
    }
    if (Number(entry.audio_lead_in_s || 0) > 0.05) {
      addSmartPill("🎵 J-cut", "pill-jcut");
    }
    if (entry.section === "drop" || entry.drop_punch) {
      addSmartPill("⚡ Drop", "pill-drop");
    }
    const stabModeTile = resolveEntryStabilizeMode(entry, currentPlan);
    if (stabModeTile !== "off") {
      addSmartPill(`🎥 ${stabModeTile === "locked" ? "Locked" : (stabModeTile === "gentle" ? "Gentle" : "Quik")}`, "pill-stab");
    }
    if (Array.isArray(entry.reasons)) {
      for (const reason of entry.reasons) {
        addSmartPill(String(reason));
      }
    }

    if (entry.audio_interest != null && Number.isFinite(Number(entry.audio_interest))) {
      const pct = Math.max(0, Math.min(1, Number(entry.audio_interest))) * 100;
      audioBar.style.width = `${pct.toFixed(0)}%`;
      audioEl.classList.remove("hidden");
      audioEl.setAttribute("title", `audio interest ${Number(entry.audio_interest).toFixed(2)}`);
    }

    if (entry.pinned) node.classList.add("is-pinned");
    if (inspectedEntryIdx === idx) node.classList.add("is-inspected");
    node.dataset.index = String(idx);
    node.draggable = true;

    node.addEventListener("dragstart", (e) => {
      draggedPlanIdx = idx;
      node.classList.add("is-dragging");
      if (e.dataTransfer) {
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData("text/plain", String(idx));
      }
    });
    node.addEventListener("dragenter", (e) => {
      if (draggedPlanIdx === idx) return;
      e.preventDefault();
      node.classList.add("is-drag-over");
    });
    node.addEventListener("dragover", (e) => {
      if (draggedPlanIdx === idx) return;
      e.preventDefault();
      if (e.dataTransfer) e.dataTransfer.dropEffect = "move";
      node.classList.add("is-drag-over");
    });
    node.addEventListener("dragleave", () => {
      node.classList.remove("is-drag-over");
    });
    node.addEventListener("drop", (e) => {
      e.preventDefault();
      node.classList.remove("is-drag-over");
      const fromIdx = draggedPlanIdx != null
        ? draggedPlanIdx
        : Number(e.dataTransfer ? e.dataTransfer.getData("text/plain") : NaN);
      draggedPlanIdx = null;
      if (Number.isInteger(fromIdx) && fromIdx >= 0 && fromIdx !== idx) {
        editPlan([{ op: "reorder", from_index: fromIdx, to_index: idx }], idx);
      }
    });
    node.addEventListener("dragend", () => {
      draggedPlanIdx = null;
      node.classList.remove("is-dragging");
      for (const tile of els.planTimeline.children) {
        tile.classList.remove("is-drag-over");
      }
    });

    node.addEventListener("click", () => {
      inspectedEntryIdx = idx;
      for (const tile of els.planTimeline.children) {
        tile.classList.toggle("is-inspected", Number(tile.dataset.index) === idx);
      }
      if (els.liveScrubberSegments) {
        for (const seg of els.liveScrubberSegments.children) {
          seg.classList.toggle("is-inspected", Number(seg.dataset.index) === idx);
        }
      }
      jumpLivePreviewToCut(idx, { preservePlay: true });
    });
    node.addEventListener("dblclick", () => {
      openPlanInspector(idx);
    });

    const leftBtn = node.querySelector(".plan-move-left");
    const rightBtn = node.querySelector(".plan-move-right");
    const pinBtn = node.querySelector(".plan-pin");
    const removeBtn = node.querySelector(".plan-remove");
    if (leftBtn) {
      leftBtn.disabled = idx <= 0;
      leftBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        editPlan([{ op: "reorder", from_index: idx, to_index: idx - 1 }], idx - 1);
      });
    }
    if (rightBtn) {
      rightBtn.disabled = idx >= total - 1;
      rightBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        editPlan([{ op: "reorder", from_index: idx, to_index: idx + 1 }], idx + 1);
      });
    }
    if (pinBtn) {
      if (entry.pinned) pinBtn.classList.add("active");
      pinBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        editPlan([{ op: "pin_toggle", index: idx }], idx);
      });
    }
    if (removeBtn) {
      removeBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        editPlan([{ op: "remove_entry", index: idx }], null);
      });
    }

    return node;
  }

  async function editPlan(ops, nextInspectIdx = inspectedEntryIdx) {
    try {
      const updated = await api("POST", "/api/plan/edit", { ops });
      inspectedEntryIdx = nextInspectIdx;
      const entries = extractPlanEntries(updated);
      if (!entries.length) showPlanEmpty();
      else renderPlanTimeline(entries, updated, { ops, focusIdx: nextInspectIdx });
    } catch (err) {
      toast(`Could not edit plan: ${err.message}`, "error");
    }
  }

  async function undoPlan() {
    if (!currentPlan) return;
    try {
      const updated = await api("POST", "/api/plan/undo", {});
      const entries = extractPlanEntries(updated);
      if (!entries.length) showPlanEmpty();
      else renderPlanTimeline(entries, updated, { ops: [{ op: "undo" }], focusIdx: liveActiveCutIdx });
      toast("Undid last plan change");
    } catch (err) {
      toast(`Undo unavailable: ${err.message}`, "error");
    }
  }

  async function redoPlan() {
    if (!currentPlan) return;
    try {
      const updated = await api("POST", "/api/plan/redo", {});
      const entries = extractPlanEntries(updated);
      if (!entries.length) showPlanEmpty();
      else renderPlanTimeline(entries, updated, { ops: [{ op: "redo" }], focusIdx: liveActiveCutIdx });
      toast("Redid plan change");
    } catch (err) {
      toast(`Redo unavailable: ${err.message}`, "error");
    }
  }

  function applyPlanTitles() {
    if (!currentPlan) return;
    const titleText = (els.planTitleText && els.planTitleText.value || "").trim();
    const subtitle = (els.planTitleSub && els.planTitleSub.value || "").trim();
    const outroText = (els.planOutroText && els.planOutroText.value || "").trim();
    const chapters = Boolean(els.planChaptersCheck && els.planChaptersCheck.checked);
    editPlan([{
      op: "set_titles",
      title_text: titleText,
      subtitle,
      outro_text: outroText,
      chapters,
    }], inspectedEntryIdx);
    toast("Updated plan titles & chapters", "ok");
  }

  function openPlanInspector(idx) {
    if (!currentPlan || !els.planInspector) return;
    const entries = extractPlanEntries(currentPlan);
    const entry = entries[idx];
    if (!entry) return;
    inspectedEntryIdx = idx;

    for (const tile of els.planTimeline.children) {
      tile.classList.toggle("is-inspected", Number(tile.dataset.index) === idx);
    }
    if (els.liveScrubberSegments) {
      for (const seg of els.liveScrubberSegments.children) {
        seg.classList.toggle("is-inspected", Number(seg.dataset.index) === idx);
      }
    }

    const displayPath = entry.origin_still || entry.source || "";
    const startS = Number(entry.start_s || 0);
    const endS = Number(entry.end_s || startS + Number(entry.out_duration_s || 2));
    els.inspectorTitle.textContent = `#${idx + 1} · ${basename(displayPath)}`;
    els.inspectorSubtitle.textContent =
      `score ${Number(entry.score || 0).toFixed(2)} · `
      + `source ${startS.toFixed(1)}s–${endS.toFixed(1)}s · `
      + `slot ${Number(entry.out_duration_s || 0).toFixed(2)}s`;

    els.inspectorBody.replaceChildren();

    // Column 1: Looping mini-videoplayer for this exact cut window + direct edit actions
    const playerCol = document.createElement("div");
    playerCol.className = "inspector-player-col";
    const srcPath = entry.source || displayPath;
    const isStill = Boolean(entry.origin_still) && !String(srcPath).toLowerCase().endsWith(".mp4");
    if (srcPath && !isStill) {
      const vid = document.createElement("video");
      vid.className = "inspector-video";
      vid.controls = true;
      vid.muted = true;
      vid.playsInline = true;
      vid.preload = "metadata";
      vid.src = `/api/media/clip?path=${encodeURIComponent(srcPath)}`;
      vid.addEventListener("loadedmetadata", () => {
        try {
          if (Number.isFinite(startS) && startS > 0 && startS < (vid.duration || Infinity)) {
            vid.currentTime = startS;
          }
        } catch {}
      });
      vid.addEventListener("timeupdate", () => {
        if (Number.isFinite(endS) && endS > startS && vid.currentTime >= endS) {
          try { vid.currentTime = startS; } catch {}
        }
      });
      playerCol.appendChild(vid);
    } else {
      const thumb = sourceThumbByPath.get(displayPath) || sourceThumbByPath.get(srcPath) || "";
      if (thumb) {
        const img = document.createElement("img");
        img.className = "inspector-video";
        img.src = thumb;
        img.alt = basename(displayPath);
        playerCol.appendChild(img);
      }
    }

    const actRow = document.createElement("div");
    actRow.className = "inspector-cut-actions";
    const makeCutBtn = (label, title, onClick, active = false) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = `btn ghost${active ? " active" : ""}`;
      b.textContent = label;
      b.title = title;
      b.addEventListener("click", onClick);
      return b;
    };
    actRow.appendChild(makeCutBtn(
      "◀ -0.5s", "Slip in/out window 0.5s earlier inside this clip",
      () => editPlan([{ op: "slip", index: idx, delta_s: -0.5 }], idx),
    ));
    actRow.appendChild(makeCutBtn(
      "+0.5s ▶", "Slip in/out window 0.5s later inside this clip",
      () => editPlan([{ op: "slip", index: idx, delta_s: 0.5 }], idx),
    ));
    const curSpeed = Number(entry.speed_start ?? entry.speed ?? 1);
    const isSlow = curSpeed < 0.85;
    actRow.appendChild(makeCutBtn(
      isSlow ? "🐢 0.5×" : "1× Speed",
      "Toggle half-speed slow motion (0.5× ↔ 1.0×)",
      () => editPlan([{ op: "set_speed", index: idx, speed: isSlow ? 1.0 : 0.5 }], idx),
      isSlow,
    ));
    const isSpot = Boolean(entry.audio_spotlight);
    actRow.appendChild(makeCutBtn(
      "🎙️ Spotlight",
      "Toggle Audio Spotlight (ducks music so clip audio shines)",
      () => editPlan([{ op: "toggle_spotlight", index: idx }], idx),
      isSpot,
    ));
    actRow.appendChild(makeCutBtn(
      "🔀 Swap shot",
      "Replace this cut with the next best unused clip",
      () => editPlan([{ op: "swap", index: idx }], idx),
    ));
    playerCol.appendChild(actRow);

    // Column 2: score component bars ("Why this won?")
    const barsCol = document.createElement("div");
    barsCol.className = "inspector-bars";
    const comps = entry.components && typeof entry.components === "object" ? entry.components : {};
    const compPairs = Object.entries(comps).sort((a, b) => Math.abs(Number(b[1])) - Math.abs(Number(a[1])));
    const maxAbs = Math.max(1.0, ...compPairs.map(([, v]) => Math.abs(Number(v) || 0)));
    if (compPairs.length) {
      for (const [k, rawVal] of compPairs) {
        const val = Number(rawVal) || 0;
        const row = document.createElement("div");
        row.className = "inspector-bar-row";
        const lbl = document.createElement("span");
        lbl.textContent = k;
        const track = document.createElement("div");
        track.className = "inspector-bar-track";
        const fill = document.createElement("div");
        fill.className = `inspector-bar-fill${val < 0 ? " neg" : ""}`;
        fill.style.width = `${Math.min(100, (Math.abs(val) / maxAbs) * 100).toFixed(1)}%`;
        track.appendChild(fill);
        const num = document.createElement("span");
        num.textContent = `${val >= 0 ? "+" : ""}${val.toFixed(2)}`;
        row.append(lbl, track, num);
        barsCol.appendChild(row);
      }
    } else {
      const none = document.createElement("span");
      none.className = "inspector-subtitle";
      none.textContent = "No component breakdown recorded for this entry.";
      barsCol.appendChild(none);
    }

    // Column 3: timing, transition picker & metadata
    const metaCol = document.createElement("div");
    metaCol.className = "inspector-meta-list";
    const addMeta = (k, v) => {
      const line = document.createElement("div");
      const strong = document.createElement("strong");
      strong.textContent = `${k}: `;
      line.append(strong, document.createTextNode(v));
      metaCol.appendChild(line);
    };
    addMeta("Beat anchor", `${Number(entry.beat_time_s || 0).toFixed(2)}s`);
    addMeta("Speed", `${Number(entry.speed_start ?? entry.speed ?? 1).toFixed(2)}× → ${Number(entry.speed_end ?? entry.speed ?? 1).toFixed(2)}×`);
    addMeta("Audio interest", `${Number(entry.audio_interest || 0).toFixed(2)}${isSpot ? " (Spotlight)" : ""}`);
    if (entry.luma_offset) addMeta("Luma nudge", `${Number(entry.luma_offset) >= 0 ? "+" : ""}${Number(entry.luma_offset).toFixed(3)}`);
    if (entry.stabilize || (entry.stabilize_mode && entry.stabilize_mode !== "off")) {
      addMeta("Stabilize", `HyperSmooth (${resolveEntryStabilizeMode(entry, currentPlan)})`);
    }

    if (idx > 0) {
      const trRow = document.createElement("label");
      trRow.className = "ctrl";
      const sp = document.createElement("span");
      sp.textContent = "Transition in";
      const sel = document.createElement("select");
      for (const optVal of ["cut", "crossfade", "whip", "fadeblack"]) {
        const o = document.createElement("option");
        o.value = optVal;
        o.textContent = optVal;
        sel.appendChild(o);
      }
      sel.value = (entry.transition_in && entry.transition_in.kind) || "cut";
      sel.addEventListener("change", () => {
        editPlan([{ op: "set_transition", index: idx, kind: sel.value }], idx);
      });
      trRow.append(sp, sel);
      metaCol.appendChild(trRow);
    }

    els.inspectorBody.append(playerCol, barsCol, metaCol);
    els.planInspector.classList.remove("hidden");
  }

  function basename(p) {
    if (!p) return "";
    const i = Math.max(p.lastIndexOf("/"), p.lastIndexOf("\\"));
    return i >= 0 ? p.slice(i + 1) : p;
  }

  // -------- Rust Real-Time Dual-Deck Live Preview Engine --------
  let liveSchedule = [];
  let liveTitles = [];
  let liveTotalDur = 0;
  let liveSongStartOffset = 0;
  let livePlaying = false;
  let liveClockT = 0;
  let liveLastFrameMs = 0;
  let liveRafId = null;
  let liveActiveCutIdx = -1;
  let liveLoopCut = false;
  let liveProxyMode = false;
  let livePrefetchGen = 0;
  let liveLastPrefetchIdx = -1;
  let liveScrubbing = false;
  let liveCurrentTitleKey = "";
  const nativeFailedPaths = new Set();
  /** @type {Map<string, {mode:string,fps:number,zoom:number,frames:Array<[number,number,number]>}>} */
  const stabCurveCache = new Map();
  /** @type {Set<string>} */
  const stabCurvePending = new Set();

  const liveDecks = [
    { id: "a", el: els.liveDeckA, slotIdx: -1, mediaUrl: "", isProxy: false, pendingSeek: null, pendingPlay: false },
    { id: "b", el: els.liveDeckB, slotIdx: -1, mediaUrl: "", isProxy: false, pendingSeek: null, pendingPlay: false },
  ];
  let liveActiveDeckIdx = 0;
  let liveOutgoingCutIdx = -1;

  function activeDeck() { return liveDecks[liveActiveDeckIdx]; }
  function standbyDeck() { return liveDecks[1 - liveActiveDeckIdx]; }

  function formatTimecode(sec) {
    const s = Math.max(0, Number(sec) || 0);
    const m = Math.floor(s / 60);
    const rem = s - m * 60;
    const whole = Math.floor(rem).toString().padStart(2, "0");
    const tenth = Math.floor((rem - Math.floor(rem)) * 10);
    return `${m}:${whole}.${tenth}`;
  }

  function updateLiveEnginePill(extra = "") {
    if (!els.liveEnginePill) return;
    const base = isRustEngine ? "⚡ Rust Live" : "Live Preview";
    const modeTag = liveProxyMode ? "480p proxy" : "direct";
    els.liveEnginePill.textContent = extra ? `${base} · ${extra}` : `${base} · ${modeTag}`;
  }

  function liveLookFilterCss() {
    const lut = ((els.lut && els.lut.value) || (currentPlan && currentPlan.lut) || "").toLowerCase();
    const theme = ((els.theme && els.theme.value) || (currentPlan && currentPlan.theme) || "").toLowerCase();
    const key = lut && lut !== "none" ? lut : theme;
    if (!key || lut === "none") return "";
    if (key.includes("vibrant") || key.includes("tropical") || key.includes("summer")) {
      return "contrast(1.06) saturate(1.22)";
    }
    if (key.includes("warm") || key.includes("golden") || key.includes("sunset")) {
      return "sepia(0.14) saturate(1.16) contrast(1.04)";
    }
    if (key.includes("nostalg") || key.includes("vintage") || key.includes("film")) {
      return "sepia(0.22) contrast(0.96) saturate(0.88)";
    }
    if (key.includes("moody") || key.includes("dark") || key.includes("teal")) {
      return "contrast(1.14) saturate(0.84) brightness(0.95)";
    }
    if (key.includes("punch") || key.includes("action")) {
      return "contrast(1.12) saturate(1.15)";
    }
    if (key.includes("cinematic") || key.includes("cinema")) {
      return "contrast(1.08) saturate(0.94)";
    }
    return "";
  }

  // -------- Live GPU 3D-LUT (.cube) WebGL Shader Renderer (v0.12) --------
  const liveLutCache = new Map();
  const liveLutPending = new Set();
  let liveLutGl = null;
  let liveLutGlFailed = false;
  let liveLutBoundName = "";
  let liveWaveformData = null;
  let liveWaveformPath = "";
  let lastFilmstripPath = "";

  function resolveActiveLutName() {
    if (els.liveLutEnabled && !els.liveLutEnabled.checked) return "";
    let raw = (els.lut && els.lut.value) || "";
    if (!raw && els.theme && els.theme.value && themes.has(els.theme.value)) {
      raw = themes.get(els.theme.value).lut || "";
    }
    if (!raw && currentPlan && currentPlan.lut) raw = String(currentPlan.lut);
    const cleaned = String(raw || "").trim().toLowerCase().replace(/\.cube$/, "");
    if (!cleaned || cleaned === "none" || cleaned === "off" || cleaned === "default") {
      return cleaned === "none" || cleaned === "off" ? "" : "cinematic";
    }
    return cleaned;
  }

  function initLiveLutGl() {
    if (liveLutGl || liveLutGlFailed || !els.liveLutCanvas) return liveLutGl;
    try {
      const gl = els.liveLutCanvas.getContext("webgl", {
        alpha: false,
        antialias: false,
        premultipliedAlpha: false,
        preserveDrawingBuffer: false,
      });
      if (!gl) {
        liveLutGlFailed = true;
        return null;
      }
      const vsSrc = `
        attribute vec2 a_pos;
        varying vec2 v_uv;
        void main() {
          v_uv = vec2(a_pos.x * 0.5 + 0.5, 0.5 - a_pos.y * 0.5);
          gl_Position = vec4(a_pos, 0.0, 1.0);
        }
      `;
      const fsSrc = `
        precision mediump float;
        uniform sampler2D u_frame;
        uniform sampler2D u_lut;
        uniform float u_size;
        varying vec2 v_uv;
        vec3 sampleLut3d(vec3 rgb) {
          float n = u_size;
          float maxIdx = n - 1.0;
          vec3 c = clamp(rgb, 0.0, 1.0);
          float bSlice = c.b * maxIdx;
          float b0 = floor(bSlice);
          float b1 = min(maxIdx, b0 + 1.0);
          float bf = bSlice - b0;
          float u0 = (b0 * n + c.r * maxIdx + 0.5) / (n * n);
          float u1 = (b1 * n + c.r * maxIdx + 0.5) / (n * n);
          float v  = (c.g * maxIdx + 0.5) / n;
          vec3 col0 = texture2D(u_lut, vec2(u0, v)).rgb;
          vec3 col1 = texture2D(u_lut, vec2(u1, v)).rgb;
          return mix(col0, col1, bf);
        }
        void main() {
          vec4 src = texture2D(u_frame, v_uv);
          gl_FragColor = vec4(sampleLut3d(src.rgb), 1.0);
        }
      `;
      const compile = (type, src) => {
        const sh = gl.createShader(type);
        gl.shaderSource(sh, src);
        gl.compileShader(sh);
        if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
          gl.deleteShader(sh);
          return null;
        }
        return sh;
      };
      const vs = compile(gl.VERTEX_SHADER, vsSrc);
      const fs = compile(gl.FRAGMENT_SHADER, fsSrc);
      if (!vs || !fs) {
        liveLutGlFailed = true;
        return null;
      }
      const prog = gl.createProgram();
      gl.attachShader(prog, vs);
      gl.attachShader(prog, fs);
      gl.linkProgram(prog);
      if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
        liveLutGlFailed = true;
        return null;
      }
      gl.useProgram(prog);

      const buf = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, buf);
      gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);
      const locPos = gl.getAttribLocation(prog, "a_pos");
      gl.enableVertexAttribArray(locPos);
      gl.vertexAttribPointer(locPos, 2, gl.FLOAT, false, 0, 0);

      const frameTex = gl.createTexture();
      gl.activeTexture(gl.TEXTURE0);
      gl.bindTexture(gl.TEXTURE_2D, frameTex);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);

      const lutTex = gl.createTexture();
      gl.activeTexture(gl.TEXTURE1);
      gl.bindTexture(gl.TEXTURE_2D, lutTex);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);

      gl.uniform1i(gl.getUniformLocation(prog, "u_frame"), 0);
      gl.uniform1i(gl.getUniformLocation(prog, "u_lut"), 1);

      liveLutGl = {
        gl,
        prog,
        frameTex,
        lutTex,
        uSizeLoc: gl.getUniformLocation(prog, "u_size"),
      };
      return liveLutGl;
    } catch {
      liveLutGlFailed = true;
      return null;
    }
  }

  function ensureLiveLut(name) {
    if (!name) return null;
    if (liveLutCache.has(name)) return liveLutCache.get(name);
    if (liveLutPending.has(name)) return null;
    liveLutPending.add(name);
    fetch(`/api/lut/${encodeURIComponent(name)}`)
      .then((r) => (r.ok ? r.json() : null))
      .then((lut) => {
        if (lut && Number(lut.size) >= 2 && Array.isArray(lut.data)) {
          liveLutCache.set(name, lut);
          if (liveSchedule.length) renderLiveFrame(liveClockT, false);
        }
      })
      .catch(() => {})
      .finally(() => liveLutPending.delete(name));
    return null;
  }

  function uploadLutTexture(ctx, lut) {
    const { gl, lutTex, uSizeLoc } = ctx;
    const n = Number(lut.size) || 17;
    const w = n * n;
    const h = n;
    const pixels = new Uint8Array(w * h * 4);
    const data = lut.data;
    // Adobe .cube ordering: R fastest, then G, then B slowest.
    let idx = 0;
    for (let b = 0; b < n; b += 1) {
      for (let g = 0; g < n; g += 1) {
        for (let r = 0; r < n; r += 1) {
          const px = (g * w + (b * n + r)) * 4;
          pixels[px] = Math.round(Math.max(0, Math.min(1, data[idx] || 0)) * 255);
          pixels[px + 1] = Math.round(Math.max(0, Math.min(1, data[idx + 1] || 0)) * 255);
          pixels[px + 2] = Math.round(Math.max(0, Math.min(1, data[idx + 2] || 0)) * 255);
          pixels[px + 3] = 255;
          idx += 3;
        }
      }
    }
    gl.activeTexture(gl.TEXTURE1);
    gl.bindTexture(gl.TEXTURE_2D, lutTex);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, w, h, 0, gl.RGBA, gl.UNSIGNED_BYTE, pixels);
    gl.uniform1f(uSizeLoc, n);
  }

  function hideLiveLutCanvas() {
    if (els.liveLutCanvas) els.liveLutCanvas.classList.add("hidden");
  }

  function renderLiveLutFrame(sourceEl, xform) {
    const lutName = resolveActiveLutName();
    if (!lutName || !sourceEl || !els.liveLutCanvas) {
      hideLiveLutCanvas();
      return false;
    }
    const lut = ensureLiveLut(lutName);
    if (!lut) {
      hideLiveLutCanvas();
      return false;
    }
    const isVideo = sourceEl.tagName === "VIDEO";
    if (isVideo && sourceEl.readyState < 2) {
      hideLiveLutCanvas();
      return false;
    }
    const srcW = isVideo ? (sourceEl.videoWidth || 0) : (sourceEl.naturalWidth || 0);
    const srcH = isVideo ? (sourceEl.videoHeight || 0) : (sourceEl.naturalHeight || 0);
    if (srcW < 16 || srcH < 16) {
      hideLiveLutCanvas();
      return false;
    }
    const ctx = initLiveLutGl();
    if (!ctx) {
      hideLiveLutCanvas();
      return false;
    }
    try {
      const { gl, frameTex } = ctx;
      const scale = Math.min(1, 960 / Math.max(srcW, srcH));
      const cw = Math.max(16, Math.round(srcW * scale));
      const ch = Math.max(16, Math.round(srcH * scale));
      if (els.liveLutCanvas.width !== cw || els.liveLutCanvas.height !== ch) {
        els.liveLutCanvas.width = cw;
        els.liveLutCanvas.height = ch;
      }
      if (liveLutBoundName !== lutName) {
        uploadLutTexture(ctx, lut);
        liveLutBoundName = lutName;
      }
      gl.viewport(0, 0, cw, ch);
      gl.activeTexture(gl.TEXTURE0);
      gl.bindTexture(gl.TEXTURE_2D, frameTex);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, sourceEl);
      gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);

      els.liveLutCanvas.classList.remove("hidden");
      els.liveLutCanvas.style.transform = xform || "none";
      return true;
    } catch {
      hideLiveLutCanvas();
      return false;
    }
  }

  // -------- 60ms Rust Song Waveform Behind Scrubber (v0.12) --------
  function loadLiveWaveform() {
    if (!currentSongPath || !els.liveScrubberWaveform) {
      liveWaveformData = null;
      liveWaveformPath = "";
      drawLiveWaveform();
      return;
    }
    if (liveWaveformPath === currentSongPath && liveWaveformData) {
      drawLiveWaveform();
      return;
    }
    const targetPath = currentSongPath;
    fetch("/api/media/waveform?buckets=360")
      .then((r) => (r.ok ? r.json() : null))
      .then((wf) => {
        if (wf && Array.isArray(wf.peaks) && currentSongPath === targetPath) {
          liveWaveformData = wf;
          liveWaveformPath = targetPath;
          drawLiveWaveform();
        }
      })
      .catch(() => {});
  }

  function drawLiveWaveform() {
    const canvas = els.liveScrubberWaveform;
    if (!canvas) return;
    const rect = canvas.getBoundingClientRect();
    const w = Math.max(240, Math.round((rect.width || 600) * (window.devicePixelRatio || 1)));
    const h = Math.max(24, Math.round((rect.height || 30) * (window.devicePixelRatio || 1)));
    if (canvas.width !== w || canvas.height !== h) {
      canvas.width = w;
      canvas.height = h;
    }
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.clearRect(0, 0, w, h);

    // 1. Song waveform peak bars
    if (liveWaveformData && Array.isArray(liveWaveformData.peaks) && liveWaveformData.peaks.length) {
      const peaks = liveWaveformData.peaks;
      const songDur = Number(liveWaveformData.duration_s) || liveTotalDur || 1;
      const startFrac = Math.max(0, Math.min(0.95, liveSongStartOffset / songDur));
      const endFrac = liveTotalDur > 0
        ? Math.max(startFrac + 0.02, Math.min(1, (liveSongStartOffset + liveTotalDur) / songDur))
        : 1;
      const loIdx = Math.floor(startFrac * peaks.length);
      const hiIdx = Math.max(loIdx + 1, Math.min(peaks.length, Math.ceil(endFrac * peaks.length)));
      const slice = peaks.slice(loIdx, hiIdx);
      const barW = w / Math.max(1, slice.length);
      const midY = h * 0.5;
      ctx.fillStyle = "rgba(15, 23, 42, 0.34)";
      for (let i = 0; i < slice.length; i += 1) {
        const amp = Math.max(0.06, Math.min(1, Number(slice[i]) || 0));
        const bh = amp * (h * 0.78);
        ctx.fillRect(i * barW, midY - bh * 0.5, Math.max(1, barW - 0.6), bh);
      }
    }

    // 2. Beat & Downbeat markers from librosa song analysis
    if (liveTotalDur > 0 && lastSongInfo && Array.isArray(lastSongInfo.beats)) {
      const downbeatSet = new Set(
        (Array.isArray(lastSongInfo.downbeats) ? lastSongInfo.downbeats : []).map((d) => Math.round(Number(d) * 20)),
      );
      for (const rawB of lastSongInfo.beats) {
        const t = Number(rawB) - liveSongStartOffset;
        if (t < 0 || t > liveTotalDur) continue;
        const x = (t / liveTotalDur) * w;
        const isDown = downbeatSet.has(Math.round(Number(rawB) * 20));
        ctx.fillStyle = isDown ? "rgba(0, 113, 227, 0.75)" : "rgba(15, 23, 42, 0.25)";
        ctx.fillRect(x, isDown ? 0 : h * 0.65, isDown ? 1.8 : 1.0, isDown ? h : h * 0.35);
      }
    }

    // 3. Live Audio Ducking Envelope (music gain line + spotlight clip-audio bands)
    if (liveTotalDur > 0 && liveSchedule.length) {
      const mode = (els.audioMix && els.audioMix.value) || (currentPlan && currentPlan.audio_mix) || "ducked";
      if (mode !== "music_only") {
        ctx.beginPath();
        ctx.lineWidth = Math.max(1.5, (window.devicePixelRatio || 1) * 1.3);
        ctx.strokeStyle = "rgba(16, 185, 129, 0.92)";
        for (let i = 0; i < liveSchedule.length; i += 1) {
          const s = liveSchedule[i];
          const x0 = (s.tStart / liveTotalDur) * w;
          const x1 = (s.tEnd / liveTotalDur) * w;
          const gain = mode === "clip_only" ? 0.08 : (s.isSpotlight ? 0.30 : 0.90);
          const y = h - gain * (h * 0.78) - h * 0.10;
          if (i === 0) ctx.moveTo(x0, y);
          else ctx.lineTo(x0, y);
          ctx.lineTo(x1, y);
          if (s.isSpotlight) {
            ctx.save();
            ctx.fillStyle = "rgba(16, 185, 129, 0.22)";
            ctx.fillRect(x0, h * 0.55, Math.max(2, x1 - x0), h * 0.45);
            ctx.restore();
          }
        }
        ctx.stroke();
      }
    }
  }

  function snapTimeToBeat(timelineT, toleranceS = 0.20) {
    if (!els.liveBeatSnap || !els.liveBeatSnap.checked) return timelineT;
    if (!lastSongInfo || !Array.isArray(lastSongInfo.beats) || !lastSongInfo.beats.length) {
      return timelineT;
    }
    let best = timelineT;
    let bestDist = toleranceS;
    for (const rawB of lastSongInfo.beats) {
      const bt = Number(rawB) - liveSongStartOffset;
      if (bt < 0 || bt > liveTotalDur) continue;
      const d = Math.abs(bt - timelineT);
      if (d < bestDist) {
        bestDist = d;
        best = bt;
      }
    }
    return best;
  }

  function updateLiveStageAppearance() {
    if (!els.liveStage) return;
    const aspect = (els.aspect && els.aspect.value) || (currentPlan && currentPlan.aspect) || "16:9";
    els.liveStage.classList.toggle("aspect-16-9", aspect === "16:9");
    els.liveStage.classList.toggle("aspect-9-16", aspect === "9:16");
    els.liveStage.classList.toggle("aspect-1-1", aspect === "1:1");
    const portraitBg = (els.portraitBg && els.portraitBg.value) || (currentPlan && currentPlan.portrait_bg) || "blur";
    els.liveStage.classList.toggle("cover-fill", aspect === "9:16" || aspect === "1:1");
    if (els.liveBgBlur && portraitBg !== "blur") {
      els.liveBgBlur.classList.add("hidden");
    }
  }

  function resolveEntryStabilizeMode(entry, plan) {
    if (!entry || entry.is_still) return "off";
    const raw = entry.stabilize_mode != null
      ? entry.stabilize_mode
      : (entry.stabilize ? "quik" : (plan && plan.stabilize_mode ? plan.stabilize_mode : "off"));
    const s = String(raw || "off").toLowerCase();
    if (s === "gentle" || s === "quik" || s === "locked" || s === "horizon") return s;
    if (raw === true || s === "true" || s === "on") return "quik";
    return "off";
  }

  function buildLiveSchedule(plan) {
    const entries = extractPlanEntries(plan);
    const sourceByPath = new Map();
    for (const s of sources) sourceByPath.set(s.path, s);

    const schedule = [];
    let cursor = 0;
    for (let i = 0; i < entries.length; i += 1) {
      const e = entries[i];
      const startS = Math.max(0, Number(e.start_s) || 0);
      const speedStart = Math.max(0.25, Math.min(4.0, Number(e.speed_start ?? e.speed ?? 1) || 1));
      const speedEnd = Math.max(0.25, Math.min(4.0, Number(e.speed_end ?? e.speed ?? speedStart) || speedStart));
      const avgSpeed = (speedStart + speedEnd) * 0.5;
      const rawSpan = Math.max(0.15, (Number(e.end_s) || (startS + 1.5)) - startS);
      const outDur = Number(e.out_duration_s);
      const dur = Number.isFinite(outDur) && outDur > 0.1 ? outDur : (rawSpan / avgSpeed);
      const endS = Math.max(startS + 0.15, Number(e.end_s) || (startS + dur * avgSpeed));
      const sourcePath = e.source || e.origin_still || "";
      const displayPath = e.origin_still || e.source || "";
      const ext = sourcePath.toLowerCase().split(".").pop() || "";
      const isStill = Boolean(e.origin_still && !["mp4", "mov", "m4v", "webm"].includes(ext))
        || ["heic", "heif", "jpg", "jpeg", "png"].includes(ext);
      const srcMeta = sourceByPath.get(sourcePath) || sourceByPath.get(displayPath) || null;
      const tr = e.transition_in && typeof e.transition_in === "object" ? e.transition_in : {};
      const trKind = i === 0 ? "cut" : String(tr.kind || "cut");
      const trDur = trKind === "cut" ? 0 : Math.min(dur * 0.45, Math.max(0.15, Number(tr.duration_s) || 0.35));

      schedule.push({
        idx: i,
        entry: e,
        tStart: cursor,
        tEnd: cursor + dur,
        dur,
        startS,
        endS,
        speedStart,
        speedEnd,
        avgSpeed,
        sourcePath,
        displayPath,
        name: basename(displayPath),
        thumbUrl: e.thumb_url || sourceThumbByPath.get(displayPath) || sourceThumbByPath.get(sourcePath) || "",
        isStill,
        isHdr: Boolean(srcMeta && srcMeta.is_hdr),
        stabilizeMode: isStill ? "off" : resolveEntryStabilizeMode(e, plan),
        srcW: Number(e.source_width || 0),
        srcH: Number(e.source_height || 0),
        transitionKind: trKind,
        transitionDur: trDur,
        fadeInS: Math.max(0, Number(e.fade_in_s) || 0),
        fadeOutS: Math.max(0, Number(e.fade_out_s) || 0),
        isDrop: e.section === "drop" || Boolean(e.drop_punch),
        isSpotlight: Boolean(e.audio_spotlight) || Number(e.audio_interest || 0) >= 0.7,
      });
      cursor += dur;
    }

    const totalDur = cursor;
    const titles = [];
    const rawTitles = Array.isArray(plan && plan.titles) ? plan.titles : [];
    for (const c of rawTitles) {
      if (!c || !c.text) continue;
      const kind = String(c.kind || "intro");
      const d = Math.max(0.6, Number(c.duration_s) || 2.2);
      let t0 = 0;
      if (kind === "outro") {
        t0 = Math.max(0, totalDur - d);
      } else if (kind === "chapter") {
        t0 = Math.max(0, Number(c.at_s ?? c.start_s ?? 0) || 0);
      } else {
        t0 = Math.max(0, Number(c.start_s ?? 0) || 0);
      }
      titles.push({
        kind,
        text: String(c.text || ""),
        subtitle: String(c.subtitle || ""),
        layout: String(c.layout || (kind === "chapter" ? "lower_third" : "center")),
        tStart: t0,
        tEnd: Math.min(totalDur, t0 + d),
      });
    }

    return {
      schedule,
      titles,
      totalDur,
      songStartOffset: Math.max(0, Number((plan && plan.song_start_s) || 0)),
    };
  }

  function curveKeyForSlot(slot) {
    if (!slot || !slot.sourcePath || !slot.stabilizeMode || slot.stabilizeMode === "off") return "";
    return `${slot.sourcePath}|${slot.startS.toFixed(2)}|${slot.endS.toFixed(2)}|${slot.stabilizeMode}`;
  }

  function ensureStabilizeCurve(slot) {
    if (!isRustEngine || !slot || slot.isStill || !slot.stabilizeMode || slot.stabilizeMode === "off") {
      return null;
    }
    const key = curveKeyForSlot(slot);
    const hit = stabCurveCache.get(key);
    if (hit) return hit;
    if (stabCurvePending.has(key)) return null;
    stabCurvePending.add(key);
    const q = new URLSearchParams({
      path: slot.sourcePath,
      start: slot.startS.toFixed(3),
      end: slot.endS.toFixed(3),
      speed: slot.avgSpeed.toFixed(2),
      stabilize: slot.stabilizeMode,
    });
    fetch(`/api/preview/stabilize-curve?${q.toString()}`)
      .then((r) => (r.ok ? r.json() : null))
      .then((curve) => {
        if (curve && Array.isArray(curve.frames)) {
          stabCurveCache.set(key, curve);
          // Re-apply immediately onto the live frame if we are still on this cut!
          if (liveSchedule[liveActiveCutIdx] && curveKeyForSlot(liveSchedule[liveActiveCutIdx]) === key) {
            renderLiveFrame(liveClockT, false);
          }
        }
      })
      .catch(() => {})
      .finally(() => {
        stabCurvePending.delete(key);
      });
    return null;
  }

  function sampleStabilizeTransform(slot, srcElapsedSec, extraScale = 1.0) {
    const curve = ensureStabilizeCurve(slot);
    if (!curve || !curve.frames || !curve.frames.length) {
      return extraScale > 1.0005 ? `scale(${extraScale.toFixed(4)})` : "none";
    }
    const fps = Number(curve.fps) || 25;
    const fIdx = Math.max(0, srcElapsedSec * fps);
    const i0 = Math.min(curve.frames.length - 1, Math.floor(fIdx));
    const i1 = Math.min(curve.frames.length - 1, i0 + 1);
    const frac = Math.max(0, Math.min(1, fIdx - i0));
    const a = curve.frames[i0];
    const b = curve.frames[i1];
    const tx = a[0] + (b[0] - a[0]) * frac;
    const ty = a[1] + (b[1] - a[1]) * frac;
    const ang = a[2] + (b[2] - a[2]) * frac;
    const zoom = (Number(curve.zoom) || 1.0) * extraScale;
    return `scale(${zoom.toFixed(4)}) translate3d(${tx.toFixed(3)}%, ${ty.toFixed(3)}%, 0) rotate(${ang.toFixed(5)}rad)`;
  }

  function mediaSpecForSlot(slot, forceProxy = false) {
    if (!slot || !slot.sourcePath) return { url: "", isProxy: false };
    if (slot.isStill) {
      const p = slot.displayPath || slot.sourcePath;
      return {
        url: isRustEngine ? `/api/preview/still?path=${encodeURIComponent(p)}` : (slot.thumbUrl || ""),
        isProxy: false,
      };
    }
    const stabMode = slot.stabilizeMode || "off";
    // Keep instant zero-wait Direct Range streaming even when stabilization is ON!
    // Rust's 2-pass HyperSmooth curve runs on the GPU at 60fps with ZERO video stalls.
    // Baked 480p Rust segments are only used when Proxy mode is enabled or native decode fails.
    const useProxy = Boolean(
      isRustEngine && (
        forceProxy
        || liveProxyMode
        || slot.isHdr
        || nativeFailedPaths.has(slot.sourcePath)
      ),
    );
    if (useProxy) {
      const q = new URLSearchParams({
        path: slot.sourcePath,
        start: slot.startS.toFixed(3),
        end: slot.endS.toFixed(3),
        speed: slot.avgSpeed.toFixed(2),
      });
      if (stabMode !== "off") q.set("stabilize", stabMode);
      return { url: `/api/preview/segment?${q.toString()}`, isProxy: true };
    }
    return { url: `/api/media/clip?path=${encodeURIComponent(slot.sourcePath)}`, isProxy: false };
  }

  function safePlayVideo(videoEl) {
    if (!videoEl || !videoEl.src) return;
    const p = videoEl.play();
    if (p && typeof p.catch === "function") {
      p.catch(() => {
        // Autoplay fallback if browser blocks unmuted video playback.
        if (!videoEl.muted) {
          videoEl.muted = true;
          videoEl.play().catch(() => {});
        }
      });
    }
  }

  function loadSlotIntoDeck(deck, slot, localElapsedSec, shouldPlay, forceProxy = false) {
    if (!deck || !deck.el || !slot || slot.isStill) return;
    const { url, isProxy } = mediaSpecForSlot(slot, forceProxy);
    if (!url) return;
    const targetSrcOffset = Math.max(0, localElapsedSec * slot.avgSpeed);
    const seekSec = isProxy ? targetSrcOffset : (slot.startS + targetSrcOffset);

    deck.slotIdx = slot.idx;
    deck.isProxy = isProxy;
    deck.pendingSeek = seekSec;
    deck.pendingPlay = shouldPlay;

    if (deck.mediaUrl === url && deck.el.readyState >= 1) {
      const clampedSeek = Number.isFinite(deck.el.duration) && deck.el.duration > 0.1
        ? Math.min(seekSec, Math.max(0, deck.el.duration - 0.05))
        : seekSec;
      if (Math.abs((deck.el.currentTime || 0) - clampedSeek) > 0.12 && !deck.el.seeking) {
        try { deck.el.currentTime = clampedSeek; } catch {}
      }
      try { deck.el.playbackRate = Math.max(0.25, Math.min(4.0, slot.speedStart)); } catch {}
      if (shouldPlay && deck.el.paused) safePlayVideo(deck.el);
      else if (!shouldPlay && !deck.el.paused) deck.el.pause();
      return;
    }

    deck.mediaUrl = url;
    deck.el.src = url;
    deck.el.load();
  }

  function preloadNextCut(fromIdx) {
    const nextIdx = fromIdx + 1;
    if (nextIdx >= liveSchedule.length) return;
    const nextSlot = liveSchedule[nextIdx];
    if (!nextSlot) return;
    if (nextSlot.isStill) {
      const { url } = mediaSpecForSlot(nextSlot);
      if (url) {
        const pre = new Image();
        pre.src = url;
      }
      return;
    }
    const sb = standbyDeck();
    if (sb.slotIdx === nextIdx && sb.mediaUrl === mediaSpecForSlot(nextSlot).url) return;
    sb.el.muted = true;
    loadSlotIntoDeck(sb, nextSlot, 0, false);
  }

  function triggerRustPrefetchWindow(centerIdx) {
    if (!isRustEngine || !liveSchedule.length) return;
    const start = Math.max(0, centerIdx);
    const proxyClips = [];
    const curveClips = [];
    for (let i = start; i < Math.min(liveSchedule.length, start + 8); i += 1) {
      const s = liveSchedule[i];
      if (!s || s.isStill || !s.sourcePath) continue;
      const stabMode = s.stabilizeMode || "off";
      const needsProxy = liveProxyMode || s.isHdr || nativeFailedPaths.has(s.sourcePath);
      if (needsProxy && proxyClips.length < 4) {
        proxyClips.push({
          path: s.sourcePath,
          start_s: s.startS,
          end_s: s.endS,
          speed: s.avgSpeed,
          stabilize: stabMode,
        });
      } else if (!needsProxy && stabMode !== "off") {
        curveClips.push({
          path: s.sourcePath,
          start_s: s.startS,
          end_s: s.endS,
          speed: s.avgSpeed,
          stabilize: stabMode,
        });
      }
    }

    // Warm 8 upcoming Rust HyperSmooth GPU curves in parallel (zero video stall!).
    if (curveClips.length) {
      const gen = ++livePrefetchGen;
      // Also kick off immediate JS fetch for active + next cut so they land in stabCurveCache right away.
      if (liveSchedule[start]) ensureStabilizeCurve(liveSchedule[start]);
      if (liveSchedule[start + 1]) ensureStabilizeCurve(liveSchedule[start + 1]);
      fetch("/api/preview/prefetch-curves", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ generation: gen, clips: curveClips }),
      })
        .then((r) => (r.ok ? r.json() : null))
        .then((res) => {
          if (!res) return;
          if (res.queued > 0) updateLiveEnginePill(`Rust HyperSmooth (${res.cached}/${curveClips.length})`);
          else updateLiveEnginePill("Rust HyperSmooth GPU");
        })
        .catch(() => {});
    }

    if (proxyClips.length) {
      const gen = ++livePrefetchGen;
      fetch("/api/preview/prefetch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ generation: gen, clips: proxyClips }),
      })
        .then((r) => (r.ok ? r.json() : null))
        .then((res) => {
          if (!res) return;
          const anyStab = proxyClips.some((c) => c.stabilize && c.stabilize !== "off");
          if (res.queued > 0) updateLiveEnginePill(anyStab ? `Rust HyperSmooth warming ${res.queued}` : `warming ${res.queued}`);
          else updateLiveEnginePill(anyStab ? "Rust HyperSmooth ready" : "");
        })
        .catch(() => {});
    }
  }

  function initLiveDecks() {
    for (const deck of liveDecks) {
      if (!deck.el) continue;
      deck.el.addEventListener("loadedmetadata", () => {
        if (deck.pendingSeek != null) {
          const maxT = Number.isFinite(deck.el.duration) && deck.el.duration > 0.1
            ? Math.max(0, deck.el.duration - 0.05)
            : deck.pendingSeek;
          try { deck.el.currentTime = Math.min(deck.pendingSeek, maxT); } catch {}
        }
        const slot = liveSchedule[deck.slotIdx];
        if (slot) {
          try { deck.el.playbackRate = Math.max(0.25, Math.min(4.0, slot.speedStart)); } catch {}
        }
        if (deck.pendingPlay && livePlaying && deck === activeDeck()) {
          safePlayVideo(deck.el);
        }
      });
      deck.el.addEventListener("waiting", () => {
        if (deck === activeDeck() && livePlaying && els.liveBuffering) {
          els.liveBuffering.classList.remove("hidden");
        }
      });
      deck.el.addEventListener("canplay", () => {
        if (deck === activeDeck() && els.liveBuffering) {
          els.liveBuffering.classList.add("hidden");
        }
      });
      deck.el.addEventListener("error", () => {
        const slot = liveSchedule[deck.slotIdx];
        if (!slot || deck.isProxy || !isRustEngine) return;
        // Seamless automatic fallback to Rust hardware-transcoded 480p H.264 segment!
        nativeFailedPaths.add(slot.sourcePath);
        loadSlotIntoDeck(deck, slot, Math.max(0, liveClockT - slot.tStart), deck === activeDeck() && livePlaying, true);
        triggerRustPrefetchWindow(slot.idx);
      });
    }
    if (els.liveStill) {
      els.liveStill.addEventListener("error", () => {
        const slot = liveSchedule[liveActiveCutIdx];
        if (slot && slot.thumbUrl && els.liveStill.src !== slot.thumbUrl) {
          els.liveStill.src = slot.thumbUrl;
        }
      });
    }
  }

  function scrollTileHorizontally(container, tile) {
    if (!container || !tile) return;
    const cRect = container.getBoundingClientRect();
    const tRect = tile.getBoundingClientRect();
    if (!cRect || cRect.width <= 0) return;
    if (tRect.left < cRect.left + 8) {
      container.scrollTo({
        left: Math.max(0, container.scrollLeft + (tRect.left - cRect.left) - 16),
        behavior: "smooth",
      });
    } else if (tRect.right > cRect.right - 8) {
      container.scrollTo({
        left: container.scrollLeft + (tRect.right - cRect.right) + 16,
        behavior: "smooth",
      });
    }
  }

  function findSlotIndexAtTime(t) {
    if (!liveSchedule.length) return -1;
    const clamped = Math.max(0, Math.min(liveTotalDur, t));
    let lo = 0;
    let hi = liveSchedule.length - 1;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1;
      const s = liveSchedule[mid];
      if (clamped < s.tStart) hi = mid - 1;
      else if (clamped >= s.tEnd && mid < liveSchedule.length - 1) lo = mid + 1;
      else return mid;
    }
    return Math.max(0, Math.min(liveSchedule.length - 1, lo));
  }

  function renderLiveScrubberSegments() {
    if (!els.liveScrubberSegments) return;
    els.liveScrubberSegments.replaceChildren();
    if (!liveSchedule.length || liveTotalDur <= 0) return;
    const frag = document.createDocumentFragment();
    for (const slot of liveSchedule) {
      const seg = document.createElement("div");
      seg.className = "live-seg";
      if (slot.isDrop) seg.classList.add("is-drop");
      else if (slot.isSpotlight) seg.classList.add("is-spotlight");
      if (slot.idx === inspectedEntryIdx) seg.classList.add("is-inspected");
      if (slot.idx === liveActiveCutIdx) seg.classList.add("is-active");
      seg.style.flexGrow = String(Math.max(0.2, slot.dur));
      seg.dataset.index = String(slot.idx);
      seg.title = `#${slot.idx + 1} · ${slot.name} (${slot.dur.toFixed(1)}s · ${slot.transitionKind})`;
      frag.appendChild(seg);
    }
    els.liveScrubberSegments.appendChild(frag);
  }

  function updateQuickEditBar(idx) {
    if (!els.liveQuickEdit) return;
    const slot = liveSchedule[idx];
    if (!slot) {
      els.liveQuickEdit.classList.add("hidden");
      return;
    }
    els.liveQuickEdit.classList.remove("hidden");
    const e = slot.entry;
    if (els.liveEditLabel) {
      els.liveEditLabel.textContent = `#${idx + 1}/${liveSchedule.length} · ${slot.name}`;
      els.liveEditLabel.title = `${slot.displayPath} (${slot.startS.toFixed(1)}s–${slot.endS.toFixed(1)}s)`;
    }
    if (els.liveEditWindow) {
      els.liveEditWindow.textContent = `${slot.startS.toFixed(1)}s – ${slot.endS.toFixed(1)}s · ${slot.dur.toFixed(2)}s slot`;
    }
    const spd = Number(e.speed_start ?? e.speed ?? 1);
    if (els.qeSpeed) {
      els.qeSpeed.textContent = spd < 0.85 ? `🐢 ${spd.toFixed(2)}×` : (spd > 1.2 ? `⚡ ${spd.toFixed(1)}×` : "1× Speed");
      els.qeSpeed.classList.toggle("active", Math.abs(spd - 1) > 0.05);
    }
    if (els.qeSpeedSeg) {
      for (const btn of els.qeSpeedSeg.querySelectorAll(".seg-btn")) {
        const val = Number(btn.dataset.speed);
        btn.disabled = slot.isStill;
        btn.classList.toggle("active", Math.abs(spd - val) < 0.08);
      }
    }
    if (els.qeTransition) {
      els.qeTransition.disabled = idx === 0;
      els.qeTransition.value = slot.transitionKind || "cut";
    }
    if (els.qeTransitionSeg) {
      const curTr = slot.transitionKind || "cut";
      for (const btn of els.qeTransitionSeg.querySelectorAll(".seg-btn")) {
        btn.disabled = idx === 0;
        btn.classList.toggle("active", btn.dataset.tr === curTr);
      }
    }
    if (els.qeSpotlight) {
      const isSpot = Boolean(e.audio_spotlight);
      els.qeSpotlight.classList.toggle("active", isSpot);
    }
    const sm = slot.stabilizeMode || "off";
    if (els.qeStabilize) {
      els.qeStabilize.disabled = slot.isStill;
      els.qeStabilize.classList.toggle("active", sm !== "off");
      els.qeStabilize.textContent = sm === "off"
        ? "🎥 Stab: Off"
        : (sm === "locked" ? "🎥 Locked" : (sm === "gentle" ? "🎥 Gentle" : "🎥 Quik"));
    }
    if (els.qeStabSeg) {
      for (const btn of els.qeStabSeg.querySelectorAll(".seg-btn")) {
        btn.disabled = slot.isStill;
        btn.classList.toggle("active", btn.dataset.stab === sm);
      }
    }
    if (els.qePin) {
      els.qePin.classList.toggle("active", Boolean(e.pinned));
    }
    if (els.qeMoveLeft) els.qeMoveLeft.disabled = idx <= 0;
    if (els.qeMoveRight) els.qeMoveRight.disabled = idx >= liveSchedule.length - 1;
    if (els.qeSlipBack) els.qeSlipBack.disabled = slot.isStill;
    if (els.qeSlipFwd) els.qeSlipFwd.disabled = slot.isStill;
    if (els.qeSlipBackLg) els.qeSlipBackLg.disabled = slot.isStill;
    if (els.qeSlipFwdLg) els.qeSlipFwdLg.disabled = slot.isStill;
    if (els.qeSplit) els.qeSplit.disabled = slot.dur < 0.75;

    // 8-frame Filmstrip Trim / Click-to-Slip bar
    if (els.qeFilmstripWrap && els.qeFilmstrip && els.qeFilmstripWindow) {
      if (slot.isStill || !slot.sourcePath) {
        els.qeFilmstripWrap.classList.add("hidden");
      } else {
        els.qeFilmstripWrap.classList.remove("hidden");
        const srcRow = sources.find((s) => s.path === slot.sourcePath);
        const srcDur = Math.max(slot.endS, Number(srcRow && srcRow.duration_s) || Math.max(slot.endS + 1, 8));
        const stripUrl = `/api/media/filmstrip?path=${encodeURIComponent(slot.sourcePath)}&duration=${srcDur.toFixed(2)}`;
        if (lastFilmstripPath !== stripUrl) {
          lastFilmstripPath = stripUrl;
          els.qeFilmstrip.src = stripUrl;
        }
        const leftPct = Math.max(0, Math.min(95, (slot.startS / srcDur) * 100));
        const widthPct = Math.max(6, Math.min(100 - leftPct, ((slot.endS - slot.startS) / srcDur) * 100));
        els.qeFilmstripWindow.style.left = `${leftPct.toFixed(2)}%`;
        els.qeFilmstripWindow.style.width = `${widthPct.toFixed(2)}%`;
      }
    }

    if (els.liveScoreBars) {
      els.liveScoreBars.replaceChildren();
      const comps = e.components && typeof e.components === "object" ? e.components : {};
      const pairs = Object.entries(comps)
        .sort((a, b) => Math.abs(Number(b[1])) - Math.abs(Number(a[1])))
        .slice(0, 4);
      if (pairs.length) {
        const heading = document.createElement("div");
        heading.className = "editor-score-title";
        heading.textContent = `Why this shot won · ★ ${Number(e.score || 0).toFixed(1)}`;
        els.liveScoreBars.appendChild(heading);
        const maxAbs = Math.max(1.0, ...pairs.map(([, v]) => Math.abs(Number(v) || 0)));
        for (const [k, rawVal] of pairs) {
          const val = Number(rawVal) || 0;
          const row = document.createElement("div");
          row.className = "inspector-bar-row";
          const lbl = document.createElement("span");
          lbl.textContent = k;
          const track = document.createElement("div");
          track.className = "inspector-bar-track";
          const fill = document.createElement("div");
          fill.className = `inspector-bar-fill${val < 0 ? " neg" : ""}`;
          fill.style.width = `${Math.min(100, (Math.abs(val) / maxAbs) * 100).toFixed(1)}%`;
          track.appendChild(fill);
          const num = document.createElement("span");
          num.textContent = `${val >= 0 ? "+" : ""}${val.toFixed(1)}`;
          row.append(lbl, track, num);
          els.liveScoreBars.appendChild(row);
        }
      }
    }
  }

  function applyLiveAudioMix(slot) {
    const mode = (els.audioMix && els.audioMix.value) || (currentPlan && currentPlan.audio_mix) || "ducked";
    const act = activeDeck();
    const sb = standbyDeck();
    if (sb && sb.el) sb.el.muted = true;

    let songVol = 0.92;
    let clipVol = 0.0;
    let clipMuted = true;

    if (mode === "music_only") {
      songVol = 1.0;
      clipMuted = true;
    } else if (mode === "clip_only") {
      songVol = 0.0;
      clipMuted = false;
      clipVol = 1.0;
    } else {
      // ducked (default): smoothly dip song when Spotlight or high audio interest
      if (slot && slot.isSpotlight) {
        songVol = 0.30;
        clipVol = 0.95;
        clipMuted = false;
      } else {
        songVol = 0.90;
        clipVol = 0.28;
        clipMuted = false;
      }
    }

    if (els.songAudio) {
      const cur = Number(els.songAudio.volume);
      const next = Number.isFinite(cur) ? cur + (songVol - cur) * 0.22 : songVol;
      try { els.songAudio.volume = Math.max(0, Math.min(1, next)); } catch {}
    }
    if (act && act.el && !slot.isStill) {
      act.el.muted = clipMuted || !livePlaying;
      try { act.el.volume = clipVol; } catch {}
    }
    if (els.liveMeterMusic) {
      els.liveMeterMusic.style.width = `${Math.round(Math.max(0, Math.min(1, songVol)) * 100)}%`;
    }
    if (els.liveMeterClip) {
      const effClip = (clipMuted || (slot && slot.isStill)) ? 0 : clipVol;
      els.liveMeterClip.style.width = `${Math.round(Math.max(0, Math.min(1, effClip)) * 100)}%`;
    }
  }

  function renderLiveTitleOverlay(t) {
    if (!els.liveTitleOverlay) return;
    let activeTitle = null;
    for (const card of liveTitles) {
      if (t >= card.tStart && t <= card.tEnd) {
        activeTitle = card;
        break;
      }
    }
    if (!activeTitle) {
      if (liveCurrentTitleKey !== "") {
        liveCurrentTitleKey = "";
        els.liveTitleOverlay.classList.add("hidden");
      }
      return;
    }
    const key = `${activeTitle.kind}|${activeTitle.text}|${activeTitle.subtitle}|${activeTitle.layout}`;
    if (key !== liveCurrentTitleKey) {
      liveCurrentTitleKey = key;
      els.liveTitleOverlay.classList.remove("hidden", "layout-center", "layout-lower_third");
      els.liveTitleOverlay.classList.add(`layout-${activeTitle.layout}`);
      if (els.liveTitleMain) els.liveTitleMain.textContent = activeTitle.text;
      if (els.liveTitleSub) {
        els.liveTitleSub.textContent = activeTitle.subtitle || "";
        els.liveTitleSub.style.display = activeTitle.subtitle ? "" : "none";
      }
    }
    // Smooth 0.25s fade in & out at edges of the title card.
    const fadeEdge = 0.25;
    const inF = Math.min(1, (t - activeTitle.tStart) / fadeEdge);
    const outF = Math.min(1, (activeTitle.tEnd - t) / fadeEdge);
    els.liveTitleOverlay.style.opacity = Math.max(0, Math.min(inF, outF)).toFixed(3);
  }

  function renderLiveFrame(t, forceSeek = false) {
    if (!liveSchedule.length) return;
    const clampedT = Math.max(0, Math.min(liveTotalDur, t));
    const idx = findSlotIndexAtTime(clampedT);
    const slot = liveSchedule[idx];
    if (!slot) return;

    const localT = Math.max(0, clampedT - slot.tStart);
    const progress = slot.dur > 0 ? Math.max(0, Math.min(1, localT / slot.dur)) : 0;
    const cutChanged = idx !== liveActiveCutIdx;

    if (cutChanged) {
      liveOutgoingCutIdx = liveActiveCutIdx;
      const sb = standbyDeck();
      const sbHasTarget = !slot.isStill && sb.slotIdx === idx && sb.mediaUrl === mediaSpecForSlot(slot).url;
      if (sbHasTarget) {
        liveActiveDeckIdx = 1 - liveActiveDeckIdx;
      }
      liveActiveCutIdx = idx;

      if (!slot.isStill) {
        if (els.liveStill) els.liveStill.classList.add("hidden");
        loadSlotIntoDeck(activeDeck(), slot, localT, livePlaying);
      } else {
        // Still photo: pause both decks and display cached high-res still with Ken Burns.
        for (const d of liveDecks) {
          if (d.el && !d.el.paused) d.el.pause();
          if (d.el) d.el.style.opacity = "0";
        }
        if (els.liveStill) {
          const { url } = mediaSpecForSlot(slot);
          if (url && els.liveStill.src !== url) els.liveStill.src = url;
          els.liveStill.classList.remove("hidden");
          els.liveStill.style.opacity = "1";
        }
        if (els.liveBuffering) els.liveBuffering.classList.add("hidden");
      }

      // Portrait blurred backdrop when vertical clip plays inside 16:9 stage.
      if (els.liveBgBlur) {
        const aspect = (els.aspect && els.aspect.value) || (currentPlan && currentPlan.aspect) || "16:9";
        const portraitBg = (els.portraitBg && els.portraitBg.value) || (currentPlan && currentPlan.portrait_bg) || "blur";
        const isPortraitClip = slot.srcH > slot.srcW && slot.srcW > 0;
        if (aspect === "16:9" && portraitBg === "blur" && isPortraitClip && slot.thumbUrl) {
          els.liveBgBlur.src = slot.thumbUrl;
          els.liveBgBlur.classList.remove("hidden");
        } else {
          els.liveBgBlur.classList.add("hidden");
        }
      }

      // Preload next cut in standby deck + trigger Rust sliding-window prefetch!
      if (slot.transitionDur <= 0.05) {
        preloadNextCut(idx);
      }
      if (idx !== liveLastPrefetchIdx) {
        liveLastPrefetchIdx = idx;
        triggerRustPrefetchWindow(idx);
      }

      // Update HUD pill, quick-edit bar, scrubber & plan timeline tile highlights.
      if (els.liveCutPill) {
        const spdTxt = Math.abs(slot.avgSpeed - 1) > 0.05 ? ` · ${slot.avgSpeed.toFixed(2)}×` : "";
        const trTxt = slot.transitionKind !== "cut" ? ` · ${slot.transitionKind}` : "";
        const stabTxt = slot.stabilizeMode && slot.stabilizeMode !== "off" ? ` · 🎥 ${slot.stabilizeMode}` : "";
        els.liveCutPill.textContent = `#${idx + 1}/${liveSchedule.length} · ${slot.name}${spdTxt}${trTxt}${stabTxt}`;
      }
      updateQuickEditBar(idx);
      if (els.liveScrubberSegments) {
        for (const seg of els.liveScrubberSegments.children) {
          seg.classList.toggle("is-active", Number(seg.dataset.index) === idx);
        }
      }
      if (els.planTimeline) {
        for (const tile of els.planTimeline.children) {
          const isMatch = Number(tile.dataset.index) === idx;
          tile.classList.toggle("is-playing", isMatch);
          if (isMatch && livePlaying) {
            scrollTileHorizontally(els.planTimeline, tile);
          }
        }
      }
    }

    // Active playback sync & dynamic speed ramp interpolation.
    const act = activeDeck();
    const sb = standbyDeck();
    const baseFilter = liveLookFilterCss();
    const curSpeed = Math.max(0.25, Math.min(4.0, slot.speedStart + (slot.speedEnd - slot.speedStart) * progress));

    if (!slot.isStill && act && act.el) {
      const avgUntilNow = (slot.speedStart + curSpeed) * 0.5;
      const expectedLocal = localT * avgUntilNow;
      const expectedVideoT = act.isProxy ? expectedLocal : (slot.startS + expectedLocal);
      if (act.el.readyState >= 1 && !act.el.seeking) {
        const drift = Math.abs((act.el.currentTime || 0) - expectedVideoT);
        if (forceSeek || (!livePlaying && drift > 0.06) || (livePlaying && drift > 0.32)) {
          const maxT = Number.isFinite(act.el.duration) && act.el.duration > 0.1
            ? Math.max(0, act.el.duration - 0.05)
            : expectedVideoT;
          try { act.el.currentTime = Math.min(expectedVideoT, maxT); } catch {}
        }
        try {
          if (Math.abs((act.el.playbackRate || 1) - curSpeed) > 0.04) {
            act.el.playbackRate = curSpeed;
          }
        } catch {}
      }
      if (livePlaying && act.el.paused && act.el.readyState >= 2) {
        safePlayVideo(act.el);
      } else if (!livePlaying && !act.el.paused) {
        act.el.pause();
      }
    }

    // Transitions (crossfade, whip, fadeblack) & Rust GPU HyperSmooth / Drop-punch / Ken Burns!
    const useGpuStab = Boolean(
      !slot.isStill && act && !act.isProxy && slot.stabilizeMode && slot.stabilizeMode !== "off",
    );
    if (els.liveStage) {
      const stageAspect = (els.aspect && els.aspect.value) || (currentPlan && currentPlan.aspect) || "16:9";
      const isPortrait = slot.srcH > slot.srcW && slot.srcW > 0;
      els.liveStage.classList.toggle("stab-crop", useGpuStab && !(stageAspect === "16:9" && isPortrait));
    }
    const srcElapsedForStab = localT * ((slot.speedStart + curSpeed) * 0.5);
    const inTransition = idx > 0
      && slot.transitionKind !== "cut"
      && slot.transitionDur > 0.02
      && localT < slot.transitionDur
      && liveOutgoingCutIdx === idx - 1;

    let blackAlpha = 0;
    if (inTransition) {
      hideLiveLutCanvas();
      const p = Math.max(0, Math.min(1, localT / slot.transitionDur));
      const incomingEl = slot.isStill ? els.liveStill : (act && act.el);
      const outgoingEl = sb && sb.el;
      const inStabXform = useGpuStab ? sampleStabilizeTransform(slot, srcElapsedForStab, 1.0) : "none";
      if (slot.transitionKind === "crossfade") {
        if (outgoingEl) {
          outgoingEl.style.opacity = (1 - p).toFixed(3);
          outgoingEl.style.filter = baseFilter;
          outgoingEl.style.zIndex = "2";
        }
        if (incomingEl) {
          incomingEl.style.opacity = p.toFixed(3);
          incomingEl.style.transform = inStabXform;
          incomingEl.style.filter = baseFilter;
          incomingEl.style.zIndex = "3";
        }
      } else if (slot.transitionKind === "whip") {
        const blurPx = (Math.sin(p * Math.PI) * 5.5).toFixed(1);
        const f = baseFilter ? `${baseFilter} blur(${blurPx}px)` : `blur(${blurPx}px)`;
        if (outgoingEl) {
          outgoingEl.style.opacity = (1 - p * 0.35).toFixed(3);
          outgoingEl.style.transform = `translateX(${(-p * 100).toFixed(2)}%)`;
          outgoingEl.style.filter = f;
          outgoingEl.style.zIndex = "2";
        }
        if (incomingEl) {
          incomingEl.style.opacity = "1";
          const whipShift = `translateX(${((1 - p) * 100).toFixed(2)}%)`;
          incomingEl.style.transform = inStabXform !== "none" ? `${whipShift} ${inStabXform}` : whipShift;
          incomingEl.style.filter = f;
          incomingEl.style.zIndex = "3";
        }
      } else if (slot.transitionKind === "fadeblack") {
        if (p < 0.5) {
          blackAlpha = p * 2;
          if (outgoingEl) { outgoingEl.style.opacity = "1"; outgoingEl.style.zIndex = "3"; }
          if (incomingEl) { incomingEl.style.opacity = "0"; incomingEl.style.zIndex = "2"; }
        } else {
          blackAlpha = (1 - p) * 2;
          if (outgoingEl) { outgoingEl.style.opacity = "0"; outgoingEl.style.zIndex = "2"; }
          if (incomingEl) { incomingEl.style.opacity = "1"; incomingEl.style.transform = inStabXform; incomingEl.style.zIndex = "3"; }
        }
      }
    } else {
      // Transition complete: preload next cut into standby deck now.
      if (sb && sb.el) {
        sb.el.style.opacity = "0";
        sb.el.style.transform = "none";
        sb.el.style.filter = "";
        sb.el.style.zIndex = "2";
        if (!sb.el.paused) sb.el.pause();
      }
      if (slot.transitionDur > 0.05 && sb && sb.slotIdx !== idx + 1) {
        preloadNextCut(idx);
      }

      // Drop-punch micro-zoom, still Ken Burns, or 60fps Rust GPU HyperSmooth!
      let extraScale = 1.0;
      if (slot.isStill) {
        extraScale = 1.0 + 0.075 * progress;
      } else if (slot.isDrop && localT < 0.35 && (els.dropPunch && els.dropPunch.checked)) {
        extraScale = 1.0 + 0.045 * (1 - localT / 0.35);
      }
      const xform = useGpuStab
        ? sampleStabilizeTransform(slot, srcElapsedForStab, extraScale)
        : (extraScale > 1.0005 ? `scale(${extraScale.toFixed(4)})` : "none");
      const visEl = slot.isStill ? els.liveStill : (act && act.el);
      if (visEl) {
        const usedGpuLut = renderLiveLutFrame(visEl, xform);
        visEl.style.opacity = "1";
        visEl.style.transform = xform;
        visEl.style.filter = usedGpuLut ? "" : baseFilter;
        visEl.style.zIndex = "3";
      } else {
        hideLiveLutCanvas();
      }
    }

    // Opening / closing fade-to-black.
    if (idx === 0 && slot.fadeInS > 0 && localT < slot.fadeInS) {
      blackAlpha = Math.max(blackAlpha, 1 - localT / slot.fadeInS);
    }
    if (idx === liveSchedule.length - 1 && slot.fadeOutS > 0 && (slot.dur - localT) < slot.fadeOutS) {
      blackAlpha = Math.max(blackAlpha, 1 - (slot.dur - localT) / slot.fadeOutS);
    }
    if (els.liveBlackVeil) {
      els.liveBlackVeil.style.opacity = Math.max(0, Math.min(1, blackAlpha)).toFixed(3);
    }

    applyLiveAudioMix(slot);
    renderLiveTitleOverlay(clampedT);

    // Scrubber playhead & timecode readout.
    if (els.liveTimecode) {
      els.liveTimecode.textContent = `${formatTimecode(clampedT)} / ${formatTimecode(liveTotalDur)}`;
    }
    if (els.liveScrubberPlayhead && liveTotalDur > 0) {
      const pct = Math.max(0, Math.min(100, (clampedT / liveTotalDur) * 100));
      els.liveScrubberPlayhead.style.left = `${pct.toFixed(3)}%`;
      if (els.liveScrubber) els.liveScrubber.setAttribute("aria-valuenow", String(Math.round(pct)));
    }
  }

  function liveTick(nowMs) {
    if (!livePlaying) {
      liveRafId = null;
      return;
    }
    const useAudioClock = Boolean(
      currentSongPath && els.songAudio && els.songAudio.src && !els.songAudio.paused && !els.songAudio.ended,
    );
    if (useAudioClock) {
      liveClockT = Math.max(0, els.songAudio.currentTime - liveSongStartOffset);
    } else if (liveLastFrameMs > 0) {
      const dt = Math.min(0.1, Math.max(0, (nowMs - liveLastFrameMs) / 1000));
      liveClockT += dt;
    }
    liveLastFrameMs = nowMs;

    if (liveLoopCut && liveActiveCutIdx >= 0 && liveSchedule[liveActiveCutIdx]) {
      const curSlot = liveSchedule[liveActiveCutIdx];
      if (liveClockT >= curSlot.tEnd - 0.03) {
        seekLivePreview(curSlot.tStart, { keepPlaying: true });
      }
    } else if (liveClockT >= liveTotalDur) {
      liveClockT = liveTotalDur;
      renderLiveFrame(liveClockT, false);
      pauseLivePreview();
      return;
    }

    renderLiveFrame(liveClockT, false);
    liveRafId = requestAnimationFrame(liveTick);
  }

  function updateLivePlayButton() {
    if (!els.livePlayBtn) return;
    els.livePlayBtn.textContent = livePlaying ? "⏸ Pause" : "▶ Play";
  }

  function playLivePreview() {
    if (!liveSchedule.length) return;
    if (liveClockT >= liveTotalDur - 0.05) {
      liveClockT = 0;
    }
    livePlaying = true;
    liveLastFrameMs = performance.now();
    updateLivePlayButton();
    if (currentSongPath && els.songAudio && els.songAudio.src) {
      const targetAudioT = liveSongStartOffset + liveClockT;
      try {
        if (Math.abs((els.songAudio.currentTime || 0) - targetAudioT) > 0.15) {
          els.songAudio.currentTime = targetAudioT;
        }
      } catch {}
      els.songAudio.play().catch(() => {});
    }
    renderLiveFrame(liveClockT, true);
    if (!liveRafId) liveRafId = requestAnimationFrame(liveTick);
  }

  function pauseLivePreview() {
    livePlaying = false;
    liveLastFrameMs = 0;
    if (liveRafId) {
      cancelAnimationFrame(liveRafId);
      liveRafId = null;
    }
    if (els.songAudio && !els.songAudio.paused) {
      els.songAudio.pause();
    }
    for (const d of liveDecks) {
      if (d.el && !d.el.paused) d.el.pause();
    }
    if (els.liveBuffering) els.liveBuffering.classList.add("hidden");
    updateLivePlayButton();
  }

  function toggleLivePlayback() {
    if (livePlaying) pauseLivePreview();
    else playLivePreview();
  }

  function seekLivePreview(targetT, { keepPlaying = livePlaying } = {}) {
    if (!liveSchedule.length) return;
    liveClockT = Math.max(0, Math.min(liveTotalDur, targetT));
    if (currentSongPath && els.songAudio && els.songAudio.src) {
      try {
        els.songAudio.currentTime = liveSongStartOffset + liveClockT;
        updateSparklinePlayhead();
      } catch {}
    }
    // Force clean re-evaluation of the target cut.
    liveActiveCutIdx = -1;
    liveOutgoingCutIdx = -1;
    renderLiveFrame(liveClockT, true);
    if (keepPlaying) {
      if (!livePlaying) playLivePreview();
    }
  }

  function jumpLivePreviewToCut(idx, { preservePlay = false, autoPlay = false, preRollS = 0 } = {}) {
    if (!liveSchedule.length) return;
    const clamped = Math.max(0, Math.min(liveSchedule.length - 1, idx));
    const slot = liveSchedule[clamped];
    if (!slot) return;
    const targetT = Math.max(0, slot.tStart - preRollS);
    seekLivePreview(targetT, { keepPlaying: autoPlay || (preservePlay && livePlaying) });
  }

  function focusAndPlayLivePreview(cutIdx = null) {
    if (!els.livePreviewShell || !liveSchedule.length) return;
    if (cutIdx != null) {
      jumpLivePreviewToCut(cutIdx, { autoPlay: true });
    } else {
      playLivePreview();
    }
  }

  function teardownLivePreview() {
    pauseLivePreview();
    liveSchedule = [];
    liveTitles = [];
    liveTotalDur = 0;
    liveClockT = 0;
    liveActiveCutIdx = -1;
    liveOutgoingCutIdx = -1;
    liveCurrentTitleKey = "";
    for (const d of liveDecks) {
      d.slotIdx = -1;
      d.mediaUrl = "";
      if (d.el) {
        d.el.removeAttribute("src");
        d.el.style.opacity = "0";
      }
    }
    if (els.livePreviewShell) els.livePreviewShell.classList.add("hidden");
    hideLiveLutCanvas();
  }

  function syncLivePreviewWithPlan(plan, editContext = null) {
    if (!els.livePreviewShell) return;
    const built = buildLiveSchedule(plan);
    liveSchedule = built.schedule;
    liveTitles = built.titles;
    liveTotalDur = built.totalDur;
    liveSongStartOffset = built.songStartOffset;
    liveCurrentTitleKey = "";
    liveLastPrefetchIdx = -1;

    if (!liveSchedule.length) {
      teardownLivePreview();
      return;
    }

    els.livePreviewShell.classList.remove("hidden");
    updateLiveStageAppearance();
    if (els.liveStabMode) {
      const planStab = (plan && plan.stabilize_mode)
        || (liveSchedule.length && liveSchedule.every((s) => s.isStill || s.stabilizeMode !== "off")
          ? (liveSchedule.find((s) => !s.isStill)?.stabilizeMode || "off")
          : "off");
      els.liveStabMode.value = ["off", "gentle", "quik", "locked", "horizon"].includes(planStab) ? planStab : "off";
    }
    const anyStabInPlan = liveSchedule.some((s) => s.stabilizeMode && s.stabilizeMode !== "off");
    updateLiveEnginePill(anyStabInPlan ? "HyperSmooth" : "");
    renderLiveScrubberSegments();
    loadLiveWaveform();

    // Clear stale deck slot bindings so modified start_s/end_s/speed/source always reloads cleanly.
    liveActiveCutIdx = -1;
    liveOutgoingCutIdx = -1;
    for (const d of liveDecks) {
      d.slotIdx = -1;
    }

    const autoPreview = Boolean(!els.liveAutoPreview || els.liveAutoPreview.checked);
    if (editContext && Array.isArray(editContext.ops) && editContext.ops.length) {
      const firstOp = editContext.ops[0] || {};
      const opKind = String(firstOp.op || "");
      const focusIdx = Number.isInteger(editContext.focusIdx)
        ? Math.max(0, Math.min(liveSchedule.length - 1, editContext.focusIdx))
        : Math.max(0, Math.min(liveSchedule.length - 1, inspectedEntryIdx ?? 0));

      if (opKind === "set_titles") {
        seekLivePreview(0, { keepPlaying: autoPreview });
      } else if (opKind === "set_transition") {
        // Pre-roll 0.55s before the cut so the user immediately watches the new transition!
        jumpLivePreviewToCut(focusIdx, { autoPlay: autoPreview, preRollS: 0.55 });
      } else {
        jumpLivePreviewToCut(focusIdx, { autoPlay: autoPreview });
      }
    } else {
      const clampedT = Math.max(0, Math.min(liveTotalDur, liveClockT));
      liveClockT = clampedT;
      renderLiveFrame(liveClockT, true);
    }
  }

  function activeEditCutIndex() {
    if (liveActiveCutIdx >= 0 && liveActiveCutIdx < liveSchedule.length) return liveActiveCutIdx;
    if (inspectedEntryIdx != null && inspectedEntryIdx < liveSchedule.length) return inspectedEntryIdx;
    return liveSchedule.length ? 0 : -1;
  }

  function scrubLiveFromClientX(clientX) {
    if (!els.liveScrubber || liveTotalDur <= 0) return;
    const rect = els.liveScrubber.getBoundingClientRect();
    if (!rect || rect.width <= 0) return;
    const frac = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
    const snapped = snapTimeToBeat(frac * liveTotalDur);
    seekLivePreview(snapped, { keepPlaying: livePlaying });
  }

  // -------- Preferences (favorite / ban) --------
  const favorited = new Set();
  const banned = new Set();
  let pinnedEntries = [];
  let prefsSaveTimer = null;

  async function loadPreferences() {
    try {
      const data = await fetch("/api/preferences").then((r) => {
        if (!r.ok) throw new Error(`GET /api/preferences -> ${r.status}`);
        return r.json();
      });
      favorited.clear();
      banned.clear();
      for (const p of data.favorited || []) favorited.add(p);
      for (const p of data.banned || []) banned.add(p);
      pinnedEntries = Array.isArray(data.pinned_entries) ? data.pinned_entries : [];
      for (const cell of els.grid.children) {
        const p = cell.dataset.path;
        if (p) applyPreferenceClasses(cell, p);
      }
    } catch (err) {
      console.warn("Failed to load preferences:", err);
    }
  }

  function togglePreference(cell, path, kind) {
    const target = kind === "favorited" ? favorited : banned;
    const other = kind === "favorited" ? banned : favorited;
    if (target.has(path)) {
      target.delete(path);
    } else {
      target.add(path);
      other.delete(path);
    }
    applyPreferenceClasses(cell, path);
    schedulePreferenceSave();
  }

  function applyPreferenceClasses(cell, path) {
    const isFav = favorited.has(path);
    const isBan = banned.has(path);
    cell.classList.toggle("is-favorited", isFav);
    cell.classList.toggle("is-banned", isBan);
    const favBtn = cell.querySelector(".pref-fav");
    const banBtn = cell.querySelector(".pref-ban");
    if (favBtn) favBtn.setAttribute("aria-pressed", String(isFav));
    if (banBtn) banBtn.setAttribute("aria-pressed", String(isBan));
  }

  function schedulePreferenceSave() {
    if (prefsSaveTimer) clearTimeout(prefsSaveTimer);
    prefsSaveTimer = setTimeout(savePreferences, 300);
  }

  async function savePreferences() {
    if (prefsSaveTimer) {
      clearTimeout(prefsSaveTimer);
      prefsSaveTimer = null;
    }
    try {
      await api("POST", "/api/preferences", {
        favorited: [...favorited],
        banned: [...banned],
        pinned_entries: pinnedEntries,
      });
    } catch (err) {
      console.warn("Failed to persist preferences:", err);
      toast(`Could not save preferences: ${err.message}`, "error");
    }
  }

  // -------- Import from devices --------
  let importSources = [];
  let importJobId = null;
  let importPollTimer = null;
  let importWasDryRun = false;

  async function loadImportSources() {
    try {
      const res = await fetch("/api/import-sources");
      if (res.status === 404) {
        els.importPanel.classList.add("hidden");
        return;
      }
      if (!res.ok) throw new Error(`GET /api/import-sources -> ${res.status}`);
      importSources = await res.json();
      els.importPanel.classList.remove("hidden");
      seedImportDates();
      renderImportSources();
      updateImportButtonState();
    } catch (err) {
      console.warn("Failed to load import sources:", err);
      els.importPanel.classList.add("hidden");
    }
  }

  function seedImportDates() {
    const today = new Date();
    const past = new Date(today.getTime() - 7 * 24 * 60 * 60 * 1000);
    if (!els.importSince.value) els.importSince.value = toDateInput(past);
    if (!els.importUntil.value) els.importUntil.value = toDateInput(today);
  }

  function toDateInput(d) {
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, "0");
    const day = String(d.getDate()).padStart(2, "0");
    return `${y}-${m}-${day}`;
  }

  function renderImportSources() {
    els.importSources.replaceChildren();
    const frag = document.createDocumentFragment();
    for (const src of importSources) {
      const label = document.createElement("label");
      label.className = "import-source";
      if (src.available === false) label.classList.add("unavailable");
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.value = src.name;
      cb.dataset.source = src.name;
      if (src.available === false) {
        cb.disabled = true;
        label.title = "source not detected — plug it in / install osxphotos";
      }
      cb.addEventListener("change", updateImportButtonState);
      label.appendChild(cb);
      const text = document.createElement("span");
      text.textContent = src.label || src.name;
      label.appendChild(text);
      if (src.available === false) {
        const badge = document.createElement("span");
        badge.className = "import-source-badge";
        badge.textContent = "unavailable";
        label.appendChild(badge);
      }
      frag.appendChild(label);
    }
    els.importSources.appendChild(frag);
  }

  function getCheckedImportSources() {
    return [...els.importSources.querySelectorAll("input[type=checkbox]:checked")].map(
      (cb) => cb.value,
    );
  }

  function updateImportButtonState() {
    const any = getCheckedImportSources().length > 0;
    const running = !!importJobId;
    els.importBtn.disabled = !any || running;
    els.dryRunBtn.disabled = !any || running;
  }

  async function startImport(dryRun = false) {
    const selected = getCheckedImportSources();
    if (!selected.length) return;
    if (!els.importSince.value || !els.importUntil.value) {
      toast("Both Since and Until dates are required.", "error");
      return;
    }
    importWasDryRun = !!dryRun;
    const body = {
      since: els.importSince.value,
      until: els.importUntil.value,
      sources: selected,
      dest_parent: null,
      dry_run: !!dryRun,
    };
    resetImportStatus();
    els.importStatus.classList.remove("hidden");
    setImportState("starting", "running");
    try {
      const res = await api("POST", "/api/import", body);
      importJobId = res.job_id;
      if (res.dest_folder) {
        els.importDest.textContent = res.dest_folder;
      }
      updateImportButtonState();
      pollImportStatus();
    } catch (err) {
      setImportState("error", "error");
      showImportError(err.message);
      importJobId = null;
      updateImportButtonState();
    }
  }

  async function pollImportStatus() {
    if (!importJobId) return;
    try {
      const res = await fetch(`/api/import-status/${encodeURIComponent(importJobId)}`);
      if (!res.ok) throw new Error(`GET /api/import-status -> ${res.status}`);
      const s = await res.json();
      renderImportStatus(s);
      if (s.state === "done" || s.state === "error") {
        importJobId = null;
        updateImportButtonState();
        return;
      }
      importPollTimer = setTimeout(pollImportStatus, 750);
    } catch (err) {
      setImportState("error", "error");
      showImportError(`status poll failed: ${err.message}`);
      importJobId = null;
      if (importPollTimer) clearTimeout(importPollTimer);
      importPollTimer = null;
      updateImportButtonState();
    }
  }

  function renderImportStatus(s) {
    const state = s.state || "running";
    setImportState(state, state);
    const copied = Number(s.copied) || 0;
    const total = Number(s.total) || 0;
    const skipped = Number(s.skipped) || 0;
    const failed = Number(s.failed) || 0;
    els.importProgress.textContent = importWasDryRun
      ? `(${total} item(s) found — dry run, nothing copied)`
      : `(${copied} / ${total} copied, ${skipped} skipped, ${failed} failed)`;

    const tail = typeof s.log_tail === "string" ? s.log_tail : "";
    if (state === "error") {
      showImportError(s.error || "import failed");
      els.importLog.textContent = lastLines(tail, 6);
    } else {
      els.importError.classList.add("hidden");
      els.importLog.textContent = lastLines(tail, 3);
    }
    els.importLog.scrollTop = els.importLog.scrollHeight;

    if (state === "done") {
      const dest = s.dest_folder || els.importDest.textContent || "";
      showImportSuccess(dest, importWasDryRun);
    } else {
      els.importSuccess.classList.add("hidden");
    }
  }

  function lastLines(text, n) {
    if (!text) return "";
    const lines = text.split("\n").filter((l) => l.length > 0);
    return lines.slice(-n).join("\n");
  }

  function setImportState(label, cls) {
    els.importStateBadge.textContent = label;
    els.importStateBadge.className = `import-state-badge${cls ? " " + cls : ""}`;
  }

  function showImportError(msg) {
    els.importError.textContent = msg || "";
    els.importError.classList.toggle("hidden", !msg);
    els.importSuccess.classList.add("hidden");
  }

  function showImportSuccess(destFolder, dryRun = false) {
    els.importSuccessMsg.textContent = dryRun ? "Dry-run target:" : "Imported to:";
    els.importDest.textContent = destFolder || "";
    if (els.importUseFolder) {
      els.importUseFolder.classList.toggle("hidden", dryRun || !destFolder);
      if (destFolder) {
        els.importUseFolder.href = `?clips=${encodeURIComponent(destFolder)}`;
      }
    }
    els.importSuccess.classList.remove("hidden");
    els.importError.classList.add("hidden");
  }

  function resetImportStatus() {
    els.importError.classList.add("hidden");
    els.importError.textContent = "";
    els.importSuccess.classList.add("hidden");
    els.importLog.textContent = "";
    els.importProgress.textContent = "";
    if (importPollTimer) clearTimeout(importPollTimer);
    importPollTimer = null;
  }

  // -------- Song picker (D1-D4) + Section-colored Energy Curve + Audio --------
  let currentSongPath = "";
  let lastSongInfo = null;
  let songInfoReqSeq = 0;

  async function loadCurrentSong() {
    try {
      const data = await fetch("/api/song").then((r) => {
        if (!r.ok) throw new Error(`GET /api/song -> ${r.status}`);
        return r.json();
      });
      renderCurrentSong(data);
      refreshSongChipActiveState();
      if (data && data.path) {
        loadSongInfo(data.path).catch(() => {});
      }
    } catch (err) {
      console.warn("Failed to load current song:", err);
    }
  }

  function renderCurrentSong(data) {
    const path = data && data.path ? String(data.path) : "";
    currentSongPath = path;
    lastSongInfo = null;
    if (path) {
      els.songCurrentPath.textContent = (data && data.name) || basename(path);
      els.songCurrentPath.title = path;
      if (els.songAudio) {
        els.songAudio.src = `/api/media/song?v=${encodeURIComponent(path)}`;
        els.songAudio.classList.remove("hidden");
      }
    } else {
      els.songCurrentPath.textContent = "none selected";
      els.songCurrentPath.title = "";
      if (els.songAudio) {
        els.songAudio.pause();
        els.songAudio.removeAttribute("src");
        els.songAudio.classList.add("hidden");
      }
    }
    if (data && (data.duration_s || data.tempo_bpm)) {
      els.songMeta.textContent = formatSongMeta(data);
    } else {
      els.songMeta.textContent = path ? "Analyzing tempo & sections…" : "";
    }
    els.songSparkline.replaceChildren();
    refreshSongChipActiveState();
    loadLiveWaveform();
  }

  function refreshSongChipActiveState() {
    for (const container of [els.songCandidates, els.songRecents]) {
      if (!container) continue;
      for (const chip of container.querySelectorAll(".song-chip")) {
        chip.classList.toggle("active", Boolean(currentSongPath && chip.title === currentSongPath));
      }
    }
  }

  function formatSongMeta(info) {
    const bits = [];
    const dur = Number(info.duration_s);
    if (Number.isFinite(dur) && dur > 0) bits.push(formatDuration(dur));
    const bpm = Number(info.tempo_bpm);
    if (Number.isFinite(bpm) && bpm > 0) bits.push(`${Math.round(bpm)} BPM`);
    return bits.join(" · ");
  }

  function formatDuration(s) {
    const m = Math.floor(s / 60);
    const sec = Math.floor(s % 60).toString().padStart(2, "0");
    return `${m}:${sec}`;
  }

  async function loadSongInfo(path) {
    const seq = ++songInfoReqSeq;
    try {
      const info = await fetch(`/api/song-info?path=${encodeURIComponent(path)}`)
        .then((r) => {
          if (!r.ok) throw new Error(`GET /api/song-info -> ${r.status}`);
          return r.json();
        });
      // Ignore stale responses if the user switched songs while librosa was running.
      if (seq !== songInfoReqSeq || path !== currentSongPath) return;
      lastSongInfo = info;
      els.songMeta.textContent = formatSongMeta(info);
      renderSparkline(info);
      drawLiveWaveform();
    } catch (err) {
      if (seq !== songInfoReqSeq) return;
      console.warn("Failed to load song info:", err);
      els.songMeta.textContent = "";
    }
  }

  function renderSparkline(infoOrSamples) {
    els.songSparkline.replaceChildren();
    const isObj = infoOrSamples && !Array.isArray(infoOrSamples);
    const samples = isObj ? (infoOrSamples.energy_curve_samples || []) : (infoOrSamples || []);
    if (!samples.length) return;
    const ns = "http://www.w3.org/2000/svg";
    const w = 200;
    const h = 28;
    const dur = isObj ? Number(infoOrSamples.duration_s || 0) : 0;

    // 1. Background colored section bands (intro / verse / build / drop / outro).
    if (isObj && Array.isArray(infoOrSamples.sections) && dur > 0) {
      for (const sec of infoOrSamples.sections) {
        const x0 = (Math.max(0, Number(sec.start_s) || 0) / dur) * w;
        const x1 = (Math.min(dur, Number(sec.end_s) || dur) / dur) * w;
        const rect = document.createElementNS(ns, "rect");
        rect.setAttribute("x", x0.toFixed(2));
        rect.setAttribute("y", "0");
        rect.setAttribute("width", Math.max(0.5, x1 - x0).toFixed(2));
        rect.setAttribute("height", String(h));
        rect.setAttribute("fill", SECTION_COLORS[sec.kind] || "transparent");
        els.songSparkline.appendChild(rect);
      }
    }

    // 2. Filled area + crisp energy polyline.
    const n = samples.length;
    const stride = n > 1 ? w / (n - 1) : w;
    const pts = samples.map((v, i) => {
      const x = i * stride;
      const y = h - Math.max(0, Math.min(1, Number(v) || 0)) * (h - 3) - 1;
      return `${x.toFixed(2)},${y.toFixed(2)}`;
    });
    const area = document.createElementNS(ns, "polygon");
    area.setAttribute("points", `0,${h} ${pts.join(" ")} ${w},${h}`);
    area.setAttribute("fill", "rgba(78, 161, 255, 0.22)");
    els.songSparkline.appendChild(area);

    const poly = document.createElementNS(ns, "polyline");
    poly.setAttribute("points", pts.join(" "));
    poly.setAttribute("fill", "none");
    poly.setAttribute("stroke", "currentColor");
    poly.setAttribute("stroke-width", "1.4");
    poly.setAttribute("stroke-linejoin", "round");
    els.songSparkline.appendChild(poly);

    // 3. Plan cut-marker ticks synced to the active plan.
    if (dur > 0 && currentPlan) {
      const entries = extractPlanEntries(currentPlan);
      const startOffset = Number(currentPlan.song_start_s || 0);
      let cursor = startOffset;
      entries.forEach((entry, idx) => {
        const tCut = Number.isFinite(Number(entry.beat_time_s)) && Number(entry.beat_time_s) >= startOffset
          ? Number(entry.beat_time_s)
          : cursor;
        const cutDur = Number(entry.out_duration_s) || (Number(entry.end_s) - Number(entry.start_s)) || 0;
        cursor = tCut + cutDur;
        if (tCut < 0 || tCut > dur) return;
        const x = (tCut / dur) * w;
        const tick = document.createElementNS(ns, "line");
        tick.setAttribute("x1", x.toFixed(2));
        tick.setAttribute("x2", x.toFixed(2));
        tick.setAttribute("y1", idx === inspectedEntryIdx ? "0" : String(h - 7));
        tick.setAttribute("y2", String(h));
        tick.setAttribute("stroke", idx === inspectedEntryIdx ? "#0071e3" : "rgba(15,23,42,0.22)");
        tick.setAttribute("stroke-width", idx === inspectedEntryIdx ? "1.8" : "0.9");
        tick.setAttribute("class", "sparkline-cut");
        els.songSparkline.appendChild(tick);
      });
    }

    // 4. Drop-hook start marker when "Start at drop" is active.
    if (dur > 0 && els.startAtDrop && els.startAtDrop.checked && isObj) {
      const dropStart = Number(infoOrSamples.drop_start_s || 0);
      if (dropStart > 0 && dropStart < dur) {
        const dx = (dropStart / dur) * w;
        const dLine = document.createElementNS(ns, "line");
        dLine.setAttribute("x1", dx.toFixed(2));
        dLine.setAttribute("x2", dx.toFixed(2));
        dLine.setAttribute("y1", "0");
        dLine.setAttribute("y2", String(h));
        dLine.setAttribute("stroke", "#4ef2c9");
        dLine.setAttribute("stroke-width", "1.5");
        dLine.setAttribute("stroke-dasharray", "2 2");
        els.songSparkline.appendChild(dLine);
      }
    }

    // 5. Target-length cutoff marker when shorter than full song.
    const maxLen = resolveMaxLength();
    if (dur > 0 && maxLen != null && maxLen < dur) {
      const startBase = (els.startAtDrop && els.startAtDrop.checked && isObj)
        ? Number(infoOrSamples.drop_start_s || 0)
        : 0;
      const cutoff = Math.min(dur, startBase + maxLen);
      const cx = (cutoff / dur) * w;
      const line = document.createElementNS(ns, "line");
      line.setAttribute("x1", cx.toFixed(2));
      line.setAttribute("x2", cx.toFixed(2));
      line.setAttribute("y1", "0");
      line.setAttribute("y2", String(h));
      line.setAttribute("stroke", "#ffd460");
      line.setAttribute("stroke-width", "1.5");
      line.setAttribute("stroke-dasharray", "3 2");
      els.songSparkline.appendChild(line);
    }

    // 6. Live audio playhead line.
    const playhead = document.createElementNS(ns, "line");
    playhead.setAttribute("class", "sparkline-playhead");
    playhead.setAttribute("x1", "0");
    playhead.setAttribute("x2", "0");
    playhead.setAttribute("y1", "0");
    playhead.setAttribute("y2", String(h));
    playhead.setAttribute("stroke", "#111827");
    playhead.setAttribute("stroke-width", "1.6");
    playhead.setAttribute("opacity", "0");
    els.songSparkline.appendChild(playhead);
    updateSparklinePlayhead();
  }

  function syncPlayingPlanTile() {
    if (!currentPlan || !els.songAudio || !els.planTimeline) return;
    const entries = extractPlanEntries(currentPlan);
    if (!entries.length) return;
    const cur = Number(els.songAudio.currentTime) || 0;
    const playing = !els.songAudio.paused && cur > 0;
    const startOffset = Number(currentPlan.song_start_s || 0);
    let activeIdx = -1;
    if (playing || cur > 0) {
      let cursor = startOffset;
      for (let i = 0; i < entries.length; i += 1) {
        const e = entries[i];
        const beatT = Number.isFinite(Number(e.beat_time_s)) && Number(e.beat_time_s) >= startOffset
          ? Number(e.beat_time_s)
          : cursor;
        const dur = Number(e.out_duration_s) || (Number(e.end_s) - Number(e.start_s)) || 0;
        const nextEnd = beatT + dur;
        cursor = nextEnd;
        if (cur >= beatT && cur < nextEnd) {
          activeIdx = i;
          break;
        }
      }
    }
    if (activeIdx === lastPlayingPlanIdx) return;
    lastPlayingPlanIdx = activeIdx;
    for (const tile of els.planTimeline.children) {
      const isMatch = Number(tile.dataset.index) === activeIdx;
      tile.classList.toggle("is-playing", isMatch);
      if (isMatch && playing) {
        scrollTileHorizontally(els.planTimeline, tile);
      }
    }
  }

  function updateSparklinePlayhead() {
    syncPlayingPlanTile();
    if (!els.songSparkline || !els.songAudio) return;
    const head = els.songSparkline.querySelector(".sparkline-playhead");
    if (!head) return;
    const dur = Number(els.songAudio.duration) || Number(lastSongInfo && lastSongInfo.duration_s) || 0;
    const cur = Number(els.songAudio.currentTime) || 0;
    if (dur <= 0 || cur <= 0) {
      head.setAttribute("opacity", "0");
      els.songSparkline.setAttribute("aria-valuenow", "0");
      return;
    }
    const frac = Math.max(0, Math.min(1, cur / dur));
    const x = (frac * 200).toFixed(2);
    head.setAttribute("x1", x);
    head.setAttribute("x2", x);
    head.setAttribute("opacity", "0.95");
    els.songSparkline.setAttribute("aria-valuenow", String(Math.round(frac * 100)));
  }

  function seekSongToFraction(frac) {
    if (!els.songAudio || !currentSongPath) return;
    const dur = Number(els.songAudio.duration) || Number(lastSongInfo && lastSongInfo.duration_s) || 0;
    if (dur <= 0) return;
    const clamped = Math.max(0, Math.min(1, frac));
    try {
      els.songAudio.currentTime = clamped * dur;
      updateSparklinePlayhead();
      if (els.songAudio.paused) {
        els.songAudio.play().catch(() => {});
      }
    } catch {
      // Audio metadata not ready yet — ignore silently.
    }
  }

  function seekSongToPlanEntry(entry) {
    if (!entry || !els.songAudio || !currentSongPath) return;
    const dur = Number(els.songAudio.duration) || Number(lastSongInfo && lastSongInfo.duration_s) || 0;
    if (dur <= 0) return;
    const startOffset = Number((currentPlan && currentPlan.song_start_s) || 0);
    const beatT = Number(entry.beat_time_s || 0);
    const targetT = beatT >= startOffset ? beatT : startOffset + beatT;
    if (targetT >= 0 && targetT <= dur) {
      try {
        els.songAudio.currentTime = targetT;
        updateSparklinePlayhead();
      } catch {
        // ignore if audio not seekable yet
      }
    }
    if (lastSongInfo) renderSparkline(lastSongInfo);
  }

  function setFocusedGridCell(nextIdx) {
    const cells = Array.from(els.grid ? els.grid.children : []);
    if (!cells.length) {
      focusedGridIdx = -1;
      return null;
    }
    const clamped = Math.max(0, Math.min(cells.length - 1, nextIdx));
    focusedGridIdx = clamped;
    cells.forEach((c, i) => c.classList.toggle("is-kbd-focus", i === clamped));
    const cell = cells[clamped];
    if (cell && typeof cell.scrollIntoView === "function") {
      cell.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
    return cell;
  }

  function isEditableTarget(el) {
    if (!el) return false;
    const tag = (el.tagName || "").toUpperCase();
    return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || el.isContentEditable;
  }

  function showShortcutsHelp(toggleModal = true) {
    toast("Shortcuts: Space/K play · [/] cuts · J/L slip · -/= trim · S split · H stab · T trans · V speed · ⌘Z undo");
    if (toggleModal && els.shortcutsModal) {
      els.shortcutsModal.classList.toggle("hidden");
    }
  }

  async function setSong(path) {
    try {
      const res = await fetch("/api/set-song-path", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path }),
      });
      if (!res.ok) {
        const detail = await res.json().catch(() => ({}));
        throw new Error(detail.detail || `POST /api/set-song-path -> ${res.status}`);
      }
      const data = await res.json();
      renderCurrentSong(data);
      els.songPath.value = "";
      loadSongInfo(data.path || path).catch(() => {});
      loadRecentSongs();
    } catch (err) {
      console.warn("Failed to set song:", err);
      toast(`Could not set song: ${err.message}`, "error");
    }
  }

  async function uploadSong(file) {
    if (!file) return;
    const form = new FormData();
    form.append("song", file, file.name || "song");
    try {
      const res = await fetch("/api/upload-song", {
        method: "POST",
        body: form,
      });
      if (!res.ok) {
        const detail = await res.json().catch(() => ({}));
        throw new Error(detail.detail || `POST /api/upload-song -> ${res.status}`);
      }
      const data = await res.json();
      renderCurrentSong(data);
      if (data.path) loadSongInfo(data.path).catch(() => {});
      loadRecentSongs();
      toast(`Loaded song: ${data.name || file.name}`, "ok");
    } catch (err) {
      console.warn("Failed to upload song:", err);
      toast(`Could not upload song: ${err.message}`, "error");
    }
  }

  async function loadCandidateSongs() {
    try {
      const rows = await fetch("/api/candidate-songs").then((r) => {
        if (!r.ok) throw new Error(`GET /api/candidate-songs -> ${r.status}`);
        return r.json();
      });
      renderSongChips(els.songCandidates, rows, "no audio files in this folder");
    } catch (err) {
      console.warn("Failed to load candidate songs:", err);
    }
  }

  async function loadRecentSongs() {
    try {
      const rows = await fetch("/api/recent-songs").then((r) => {
        if (!r.ok) throw new Error(`GET /api/recent-songs -> ${r.status}`);
        return r.json();
      });
      renderSongChips(els.songRecents, rows, "no recent songs");
    } catch (err) {
      console.warn("Failed to load recent songs:", err);
    }
  }

  function renderSongChips(container, rows, emptyHint) {
    container.replaceChildren();
    if (!rows || !rows.length) {
      const hint = document.createElement("span");
      hint.className = "song-chip-empty";
      hint.textContent = emptyHint;
      container.appendChild(hint);
      return;
    }
    const frag = document.createDocumentFragment();
    for (const row of rows) {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "song-chip";
      chip.title = row.path || "";
      const base = row.name || basename(row.path || "");
      chip.textContent = row.duration_s ? `${base} (${formatDuration(row.duration_s)})` : base;
      if (row.path && row.path === currentSongPath) {
        chip.classList.add("active");
      }
      chip.addEventListener("click", () => setSong(row.path));
      frag.appendChild(chip);
    }
    container.appendChild(frag);
  }

  // -------- Wire-up --------
  els.selectAll.addEventListener("click", selectAll);
  els.deselectAll.addEventListener("click", deselectAll);
  if (els.generatePlanBtn) els.generatePlanBtn.addEventListener("click", generatePlan);
  els.render.addEventListener("click", () => startRender(false));
  els.renderPreviewBtn.addEventListener("click", renderPreview);
  if (els.planPreviewBtn) {
    els.planPreviewBtn.addEventListener("click", () => focusAndPlayLivePreview(null));
  }
  if (els.planExportPreviewBtn) {
    els.planExportPreviewBtn.addEventListener("click", () => renderCurrentPlan(true));
  }
  if (els.planRenderBtn) els.planRenderBtn.addEventListener("click", () => renderCurrentPlan(false));

  // Real-time Live Preview transport, scrubber & quick-edit bar wiring
  initLiveDecks();
  if (els.livePlayBtn) els.livePlayBtn.addEventListener("click", toggleLivePlayback);
  if (els.livePrevBtn) {
    els.livePrevBtn.addEventListener("click", () => {
      const cur = activeEditCutIndex();
      jumpLivePreviewToCut(Math.max(0, cur - 1), { preservePlay: true });
    });
  }
  if (els.liveNextBtn) {
    els.liveNextBtn.addEventListener("click", () => {
      const cur = activeEditCutIndex();
      jumpLivePreviewToCut(Math.min(liveSchedule.length - 1, cur + 1), { preservePlay: true });
    });
  }
  if (els.liveLoopBtn) {
    els.liveLoopBtn.addEventListener("click", () => {
      liveLoopCut = !liveLoopCut;
      els.liveLoopBtn.classList.toggle("active", liveLoopCut);
      els.liveLoopBtn.setAttribute("aria-pressed", String(liveLoopCut));
    });
  }
  if (els.liveProxyMode) {
    els.liveProxyMode.addEventListener("change", () => {
      liveProxyMode = Boolean(els.liveProxyMode.checked);
      updateLiveEnginePill();
      liveActiveCutIdx = -1;
      liveLastPrefetchIdx = -1;
      for (const d of liveDecks) { d.slotIdx = -1; d.mediaUrl = ""; }
      if (liveSchedule.length) {
        renderLiveFrame(liveClockT, true);
        triggerRustPrefetchWindow(Math.max(0, activeEditCutIndex()));
      }
    });
  }
  if (els.liveScrubber) {
    els.liveScrubber.addEventListener("pointerdown", (e) => {
      liveScrubbing = true;
      if (typeof els.liveScrubber.setPointerCapture === "function") {
        try { els.liveScrubber.setPointerCapture(e.pointerId); } catch {}
      }
      scrubLiveFromClientX(e.clientX);
    });
    els.liveScrubber.addEventListener("pointermove", (e) => {
      if (!liveScrubbing) return;
      scrubLiveFromClientX(e.clientX);
    });
    const endScrub = () => { liveScrubbing = false; };
    els.liveScrubber.addEventListener("pointerup", endScrub);
    els.liveScrubber.addEventListener("pointercancel", endScrub);
    els.liveScrubber.addEventListener("keydown", (e) => {
      if (e.key === "ArrowRight") {
        e.preventDefault();
        seekLivePreview(liveClockT + 2.0, { keepPlaying: livePlaying });
      } else if (e.key === "ArrowLeft") {
        e.preventDefault();
        seekLivePreview(liveClockT - 2.0, { keepPlaying: livePlaying });
      }
    });
  }

  // Quick-edit studio panel right beside the live monitor (updates playback in real time!)
  if (els.qeSlipBackLg) {
    els.qeSlipBackLg.addEventListener("click", () => {
      const idx = activeEditCutIndex();
      if (idx >= 0) editPlan([{ op: "slip", index: idx, delta_s: -1.0 }], idx);
    });
  }
  if (els.qeSlipBack) {
    els.qeSlipBack.addEventListener("click", () => {
      const idx = activeEditCutIndex();
      if (idx >= 0) editPlan([{ op: "slip", index: idx, delta_s: -0.5 }], idx);
    });
  }
  if (els.qeSlipFwd) {
    els.qeSlipFwd.addEventListener("click", () => {
      const idx = activeEditCutIndex();
      if (idx >= 0) editPlan([{ op: "slip", index: idx, delta_s: 0.5 }], idx);
    });
  }
  if (els.qeSlipFwdLg) {
    els.qeSlipFwdLg.addEventListener("click", () => {
      const idx = activeEditCutIndex();
      if (idx >= 0) editPlan([{ op: "slip", index: idx, delta_s: 1.0 }], idx);
    });
  }
  if (els.qeTrimShortLg) {
    els.qeTrimShortLg.addEventListener("click", () => {
      const idx = activeEditCutIndex();
      if (idx >= 0) editPlan([{ op: "trim", index: idx, delta_s: -0.5 }], idx);
    });
  }
  if (els.qeTrimShort) {
    els.qeTrimShort.addEventListener("click", () => {
      const idx = activeEditCutIndex();
      if (idx >= 0) editPlan([{ op: "trim", index: idx, delta_s: -0.25 }], idx);
    });
  }
  if (els.qeTrimLong) {
    els.qeTrimLong.addEventListener("click", () => {
      const idx = activeEditCutIndex();
      if (idx >= 0) editPlan([{ op: "trim", index: idx, delta_s: 0.25 }], idx);
    });
  }
  if (els.qeTrimLongLg) {
    els.qeTrimLongLg.addEventListener("click", () => {
      const idx = activeEditCutIndex();
      if (idx >= 0) editPlan([{ op: "trim", index: idx, delta_s: 0.5 }], idx);
    });
  }
  if (els.qeSpeedSeg) {
    for (const btn of els.qeSpeedSeg.querySelectorAll(".seg-btn")) {
      btn.addEventListener("click", () => {
        const idx = activeEditCutIndex();
        const spd = Number(btn.dataset.speed);
        if (idx >= 0 && Number.isFinite(spd)) editPlan([{ op: "set_speed", index: idx, speed: spd }], idx);
      });
    }
  }
  if (els.qeStabSeg) {
    for (const btn of els.qeStabSeg.querySelectorAll(".seg-btn")) {
      btn.addEventListener("click", () => {
        const idx = activeEditCutIndex();
        const mode = btn.dataset.stab || "off";
        if (idx >= 0 && liveSchedule[idx] && !liveSchedule[idx].isStill) {
          editPlan([{ op: "set_stabilize", index: idx, mode }], idx);
        }
      });
    }
  }
  if (els.qeTransitionSeg) {
    for (const btn of els.qeTransitionSeg.querySelectorAll(".seg-btn")) {
      btn.addEventListener("click", () => {
        const idx = activeEditCutIndex();
        const kind = btn.dataset.tr || "cut";
        if (idx > 0) editPlan([{ op: "set_transition", index: idx, kind }], idx);
      });
    }
  }
  if (els.qePin) {
    els.qePin.addEventListener("click", () => {
      const idx = activeEditCutIndex();
      if (idx >= 0) editPlan([{ op: "pin_toggle", index: idx }], idx);
    });
  }
  if (els.qeSpeed) {
    els.qeSpeed.addEventListener("click", () => {
      const idx = activeEditCutIndex();
      if (idx < 0 || !liveSchedule[idx]) return;
      const cur = Number(liveSchedule[idx].entry.speed_start ?? liveSchedule[idx].entry.speed ?? 1);
      const next = cur < 0.85 ? 1.5 : (cur > 1.2 ? 1.0 : 0.5);
      editPlan([{ op: "set_speed", index: idx, speed: next }], idx);
    });
  }
  if (els.qeTransition) {
    els.qeTransition.addEventListener("change", () => {
      const idx = activeEditCutIndex();
      if (idx > 0) editPlan([{ op: "set_transition", index: idx, kind: els.qeTransition.value }], idx);
    });
  }
  if (els.qeSpotlight) {
    els.qeSpotlight.addEventListener("click", () => {
      const idx = activeEditCutIndex();
      if (idx >= 0) editPlan([{ op: "toggle_spotlight", index: idx }], idx);
    });
  }
  function splitActiveCut() {
    const idx = activeEditCutIndex();
    if (idx < 0 || !liveSchedule[idx]) return;
    const slot = liveSchedule[idx];
    if (slot.dur < 0.75) {
      toast("Cut is too short to split (< 0.75s)");
      return;
    }
    const snappedGlobal = snapTimeToBeat(liveClockT);
    const localT = snappedGlobal - slot.tStart;
    const atOffset = (localT >= 0.35 && localT <= slot.dur - 0.35)
      ? Number(localT.toFixed(3))
      : Number((slot.dur * 0.5).toFixed(3));
    editPlan([{ op: "split", index: idx, at_offset_s: atOffset }], idx);
  }
  if (els.qeSplit) {
    els.qeSplit.addEventListener("click", splitActiveCut);
  }
  if (els.qeFilmstripWrap) {
    let stripDrag = null;
    const getStripMeta = (idx) => {
      const slot = liveSchedule[idx];
      if (!slot || slot.isStill) return null;
      const srcRow = sources.find((s) => s.path === slot.sourcePath);
      const srcDur = Math.max(slot.endS, Number(srcRow && srcRow.duration_s) || Math.max(slot.endS + 1, 8));
      return { slot, srcDur };
    };
    const updateStripVisual = (s0, s1, srcDur) => {
      if (!els.qeFilmstripWindow) return;
      const lp = Math.max(0, Math.min(95, (s0 / srcDur) * 100));
      const wp = Math.max(5, Math.min(100 - lp, ((s1 - s0) / srcDur) * 100));
      els.qeFilmstripWindow.style.left = `${lp.toFixed(2)}%`;
      els.qeFilmstripWindow.style.width = `${wp.toFixed(2)}%`;
      if (els.liveEditWindow) {
        els.liveEditWindow.textContent = `${s0.toFixed(1)}s – ${s1.toFixed(1)}s · ${(s1 - s0).toFixed(2)}s src`;
      }
    };
    els.qeFilmstripWrap.addEventListener("pointerdown", (e) => {
      const idx = activeEditCutIndex();
      const meta = idx >= 0 ? getStripMeta(idx) : null;
      if (!meta) return;
      const rect = els.qeFilmstripWrap.getBoundingClientRect();
      if (!rect || rect.width <= 0) return;
      let mode = "click";
      if (e.target === els.qeFilmstripHandleL) mode = "left";
      else if (e.target === els.qeFilmstripHandleR) mode = "right";
      else if (e.target === els.qeFilmstripWindow) mode = "slip";
      e.preventDefault();
      if (typeof els.qeFilmstripWrap.setPointerCapture === "function") {
        try { els.qeFilmstripWrap.setPointerCapture(e.pointerId); } catch {}
      }
      if (els.qeFilmstripWindow) els.qeFilmstripWindow.classList.add("is-dragging");
      stripDrag = {
        idx,
        mode,
        rect,
        startClientX: e.clientX,
        origStart: meta.slot.startS,
        origEnd: meta.slot.endS,
        curStart: meta.slot.startS,
        curEnd: meta.slot.endS,
        srcDur: meta.srcDur,
        moved: false,
      };
    });
    els.qeFilmstripWrap.addEventListener("pointermove", (e) => {
      if (!stripDrag) return;
      const dxPx = e.clientX - stripDrag.startClientX;
      if (Math.abs(dxPx) > 3) stripDrag.moved = true;
      const dt = (dxPx / stripDrag.rect.width) * stripDrag.srcDur;
      if (stripDrag.mode === "left") {
        stripDrag.curStart = Math.max(0, Math.min(stripDrag.origEnd - 0.4, stripDrag.origStart + dt));
        updateStripVisual(stripDrag.curStart, stripDrag.curEnd, stripDrag.srcDur);
      } else if (stripDrag.mode === "right") {
        stripDrag.curEnd = Math.max(stripDrag.origStart + 0.4, Math.min(stripDrag.srcDur, stripDrag.origEnd + dt));
        updateStripVisual(stripDrag.curStart, stripDrag.curEnd, stripDrag.srcDur);
      } else if (stripDrag.mode === "slip") {
        const span = Math.max(0.4, stripDrag.origEnd - stripDrag.origStart);
        const ns = Math.max(0, Math.min(stripDrag.srcDur - span, stripDrag.origStart + dt));
        stripDrag.curStart = ns;
        stripDrag.curEnd = ns + span;
        updateStripVisual(stripDrag.curStart, stripDrag.curEnd, stripDrag.srcDur);
      }
    });
    const finishStripDrag = (e) => {
      if (!stripDrag) return;
      const d = stripDrag;
      stripDrag = null;
      if (els.qeFilmstripWindow) els.qeFilmstripWindow.classList.remove("is-dragging");
      if (d.mode === "left" || d.mode === "right") {
        if (Math.abs(d.curStart - d.origStart) >= 0.05 || Math.abs(d.curEnd - d.origEnd) >= 0.05) {
          editPlan([{
            op: "trim",
            index: d.idx,
            start_s: Number(d.curStart.toFixed(3)),
            end_s: Number(d.curEnd.toFixed(3)),
          }], d.idx);
        }
      } else if (d.mode === "slip" && d.moved) {
        const delta = Number((d.curStart - d.origStart).toFixed(3));
        if (Math.abs(delta) >= 0.05) {
          editPlan([{ op: "slip", index: d.idx, delta_s: delta }], d.idx);
        }
      } else {
        // Simple click on filmstrip jumps the window center to clicked position.
        const frac = Math.max(0, Math.min(1, (e.clientX - d.rect.left) / d.rect.width));
        const span = Math.max(0.25, d.origEnd - d.origStart);
        const targetStart = Math.max(0, Math.min(d.srcDur - span, frac * d.srcDur - span * 0.5));
        const delta = Number((targetStart - d.origStart).toFixed(3));
        if (Math.abs(delta) >= 0.05) {
          editPlan([{ op: "slip", index: d.idx, delta_s: delta }], d.idx);
        }
      }
    };
    els.qeFilmstripWrap.addEventListener("pointerup", finishStripDrag);
    els.qeFilmstripWrap.addEventListener("pointercancel", () => {
      stripDrag = null;
      if (els.qeFilmstripWindow) els.qeFilmstripWindow.classList.remove("is-dragging");
    });
  }
  if (els.exportPresetsBar) {
    const EXPORT_PRESETS = {
      reel: {
        label: "Instagram Reel 9:16 (30s)",
        aspect: "9:16",
        lengthMode: "30",
        startAtDrop: true,
        pace: "fast",
        transitions: "whip",
        resolution: "1080x1920",
        target_bitrate: "10M",
        rust_render: true,
      },
      youtube4k: {
        label: "YouTube 4K 16:9",
        aspect: "16:9",
        lengthMode: "full",
        startAtDrop: false,
        pace: "auto",
        transitions: "soft",
        polish: true,
        resolution: "3840x2160",
        target_bitrate: "28M",
        rust_render: false,
      },
      whatsapp: {
        label: "WhatsApp Compact (720p · 2.5 Mbps)",
        aspect: "16:9",
        lengthMode: "45",
        startAtDrop: false,
        pace: "medium",
        transitions: "soft",
        resolution: "1280x720",
        target_bitrate: "2500k",
        rust_render: true,
      },
    };
    for (const btn of els.exportPresetsBar.querySelectorAll(".preset-chip")) {
      btn.addEventListener("click", () => {
        const key = btn.dataset.preset;
        const preset = EXPORT_PRESETS[key];
        if (!preset) return;
        activeExportPreset = preset;
        for (const b of els.exportPresetsBar.querySelectorAll(".preset-chip")) {
          b.classList.toggle("active", b === btn);
        }
        if (els.aspect) els.aspect.value = preset.aspect;
        if (els.lengthMode) {
          els.lengthMode.value = preset.lengthMode;
          syncLengthCustomVisibility();
        }
        if (els.startAtDrop) els.startAtDrop.checked = Boolean(preset.startAtDrop);
        if (els.pace) els.pace.value = preset.pace;
        if (els.transitions) els.transitions.value = preset.transitions;
        if (preset.polish != null && els.polish) els.polish.checked = Boolean(preset.polish);
        updateLiveStageAppearance();
        drawLiveWaveform();
        if (liveSchedule.length) renderLiveFrame(liveClockT, false);
        toast(`Preset applied: ${preset.label}`, "ok");
      });
    }
  }
  if (els.liveLutEnabled) {
    els.liveLutEnabled.addEventListener("change", () => {
      if (!els.liveLutEnabled.checked) hideLiveLutCanvas();
      if (liveSchedule.length) renderLiveFrame(liveClockT, false);
    });
  }
  if (els.liveQuikSmoothBtn) {
    els.liveQuikSmoothBtn.addEventListener("click", () => {
      if (!currentPlan) return;
      const curIdx = Math.max(0, activeEditCutIndex());
      editPlan([{ op: "quik_smooth", mode: "quik", slow_wild: true }], curIdx);
      toast("Applied GoPro Quik Smooth (HyperSmooth + silky crossfades + 0.65× wild 50fps cuts)", "ok");
    });
  }
  if (els.liveStabMode) {
    els.liveStabMode.addEventListener("change", () => {
      if (!currentPlan) return;
      const mode = els.liveStabMode.value || "off";
      const curIdx = Math.max(0, activeEditCutIndex());
      editPlan([{ op: "set_stabilize", all: true, mode }], curIdx);
      toast(mode === "off" ? "Stabilization turned off" : `Stabilization set to ${mode} (2-pass HyperSmooth)`, "ok");
    });
  }
  if (els.qeStabilize) {
    els.qeStabilize.addEventListener("click", () => {
      const idx = activeEditCutIndex();
      if (idx < 0 || !liveSchedule[idx] || liveSchedule[idx].isStill) return;
      const cur = liveSchedule[idx].stabilizeMode || "off";
      const next = cur === "off" ? "quik" : (cur === "quik" ? "locked" : "off");
      editPlan([{ op: "set_stabilize", index: idx, mode: next }], idx);
    });
  }
  if (els.qeSwap) {
    els.qeSwap.addEventListener("click", () => {
      const idx = activeEditCutIndex();
      if (idx >= 0) editPlan([{ op: "swap", index: idx }], idx);
    });
  }
  if (els.qeMoveLeft) {
    els.qeMoveLeft.addEventListener("click", () => {
      const idx = activeEditCutIndex();
      if (idx > 0) editPlan([{ op: "reorder", from_index: idx, to_index: idx - 1 }], idx - 1);
    });
  }
  if (els.qeMoveRight) {
    els.qeMoveRight.addEventListener("click", () => {
      const idx = activeEditCutIndex();
      if (idx >= 0 && idx < liveSchedule.length - 1) {
        editPlan([{ op: "reorder", from_index: idx, to_index: idx + 1 }], idx + 1);
      }
    });
  }
  if (els.qeRemove) {
    els.qeRemove.addEventListener("click", () => {
      const idx = activeEditCutIndex();
      if (idx >= 0) editPlan([{ op: "remove_entry", index: idx }], Math.max(0, idx - 1));
    });
  }

  // Live style/audio/framing updates the moment toolbar controls change
  for (const liveCtrl of [els.aspect, els.lut, els.theme, els.portraitBg, els.audioMix, els.dropPunch]) {
    if (!liveCtrl) continue;
    liveCtrl.addEventListener("change", () => {
      updateLiveStageAppearance();
      drawLiveWaveform();
      if (liveSchedule.length) renderLiveFrame(liveClockT, false);
    });
  }
  if (els.planUndoBtn) els.planUndoBtn.addEventListener("click", undoPlan);
  if (els.planRedoBtn) els.planRedoBtn.addEventListener("click", redoPlan);
  if (els.planSortTimeBtn) {
    els.planSortTimeBtn.addEventListener("click", async () => {
      if (!currentPlan) return;
      els.planSortTimeBtn.disabled = true;
      try {
        await editPlan([{ op: "sort_chronological" }], 0);
        const count = currentPlan ? extractPlanEntries(currentPlan).length : 0;
        toast(
          `Sorted ${count} cut${count === 1 ? "" : "s"} chronologically by capture time (⌘Z to undo)`,
          "ok",
        );
      } finally {
        els.planSortTimeBtn.disabled = false;
      }
    });
  }
  if (els.planDedupeBtn) {
    els.planDedupeBtn.addEventListener("click", async () => {
      if (!currentPlan) return;
      const before = extractPlanEntries(currentPlan).length;
      const thresh = els.visualDup ? clampInt(els.visualDup.value, 0, 24, 14) : 14;
      await editPlan([{ op: "deduplicate", visual_threshold: Math.max(12, thresh) }], 0);
      const after = currentPlan ? extractPlanEntries(currentPlan).length : 0;
      const removed = Math.max(0, before - after);
      toast(
        removed > 0
          ? `Removed ${removed} duplicate / near-identical clip${removed === 1 ? "" : "s"} (${after} unique cuts left)`
          : "No duplicate or near-identical clips found",
        removed > 0 ? "ok" : "",
      );
    });
  }
  if (els.planApplyTitlesBtn) els.planApplyTitlesBtn.addEventListener("click", applyPlanTitles);
  if (els.promoteFinalBtn) els.promoteFinalBtn.addEventListener("click", () => renderCurrentPlan(false));
  if (els.modalCancel) els.modalCancel.addEventListener("click", cancelActiveRender);
  if (els.reopenModalBtn) {
    els.reopenModalBtn.addEventListener("click", () => {
      els.modal.classList.remove("hidden");
    });
  }
  if (els.inspectorClose) {
    els.inspectorClose.addEventListener("click", () => {
      inspectedEntryIdx = null;
      els.planInspector.classList.add("hidden");
      for (const tile of els.planTimeline.children) tile.classList.remove("is-inspected");
    });
  }

  // Sync Reuse up automatically when Moments / source increases so the user
  // never hits the silent clamp bug.
  if (els.momentsPerSource && els.sourceCap) {
    els.momentsPerSource.addEventListener("change", () => {
      const m = clampInt(els.momentsPerSource.value, 1, 8, 1);
      const c = clampInt(els.sourceCap.value, 1, 8, 1);
      if (m > c) els.sourceCap.value = String(m);
    });
  }

  // Grid filter pills & filename search
  for (const pill of document.querySelectorAll(".filter-pill")) {
    pill.addEventListener("click", () => {
      activeFilter = pill.dataset.filter || "all";
      for (const p of document.querySelectorAll(".filter-pill")) {
        p.classList.toggle("active", p === pill);
      }
      renderGrid();
    });
  }
  if (els.gridSearch) {
    els.gridSearch.addEventListener("input", () => {
      searchQuery = (els.gridSearch.value || "").trim().toLowerCase();
      renderGrid();
    });
  }

  els.theme.addEventListener("change", applyTheme);
  if (els.lengthMode) {
    els.lengthMode.addEventListener("change", syncLengthCustomVisibility);
    syncLengthCustomVisibility();
  }
  if (els.lengthCustom) {
    els.lengthCustom.addEventListener("input", () => {
      if (lastSongInfo) renderSparkline(lastSongInfo);
    });
  }
  if (els.startAtDrop) {
    els.startAtDrop.addEventListener("change", () => {
      if (lastSongInfo) renderSparkline(lastSongInfo);
    });
  }
  if (els.shortcutsBtn) {
    els.shortcutsBtn.addEventListener("click", showShortcutsHelp);
  }
  if (els.songSparkline) {
    els.songSparkline.addEventListener("click", (e) => {
      const rect = els.songSparkline.getBoundingClientRect();
      if (!rect || rect.width <= 0) return;
      seekSongToFraction((e.clientX - rect.left) / rect.width);
    });
    els.songSparkline.addEventListener("keydown", (e) => {
      if (!els.songAudio) return;
      const dur = Number(els.songAudio.duration) || Number(lastSongInfo && lastSongInfo.duration_s) || 0;
      if (dur <= 0) return;
      const cur = Number(els.songAudio.currentTime) || 0;
      if (e.key === "ArrowRight") {
        e.preventDefault();
        seekSongToFraction((cur + 5) / dur);
      } else if (e.key === "ArrowLeft") {
        e.preventDefault();
        seekSongToFraction((cur - 5) / dur);
      }
    });
  }
  if (els.songAudio) {
    els.songAudio.addEventListener("timeupdate", updateSparklinePlayhead);
    els.songAudio.addEventListener("seeked", () => {
      updateSparklinePlayhead();
      if (liveSchedule.length && !liveScrubbing) {
        const mapped = Math.max(0, Math.min(liveTotalDur, (els.songAudio.currentTime || 0) - liveSongStartOffset));
        if (Math.abs(mapped - liveClockT) > 0.25) {
          liveClockT = mapped;
          renderLiveFrame(liveClockT, true);
        }
      }
    });
    els.songAudio.addEventListener("play", () => {
      if (liveSchedule.length && !livePlaying) {
        liveClockT = Math.max(0, Math.min(liveTotalDur, (els.songAudio.currentTime || 0) - liveSongStartOffset));
        livePlaying = true;
        liveLastFrameMs = performance.now();
        updateLivePlayButton();
        renderLiveFrame(liveClockT, true);
        if (!liveRafId) liveRafId = requestAnimationFrame(liveTick);
      }
    });
    els.songAudio.addEventListener("pause", () => {
      if (livePlaying) pauseLivePreview();
    });
    els.songAudio.addEventListener("ended", () => {
      updateSparklinePlayhead();
      if (livePlaying) pauseLivePreview();
    });
  }

  els.modalClose.addEventListener("click", closeModal);
  els.copyPath.addEventListener("click", copyPath);
  els.modal.addEventListener("click", (e) => { if (e.target === els.modal) closeModal(); });
  if (els.shortcutsClose && els.shortcutsModal) {
    els.shortcutsClose.addEventListener("click", () => els.shortcutsModal.classList.add("hidden"));
    els.shortcutsModal.addEventListener("click", (e) => {
      if (e.target === els.shortcutsModal) els.shortcutsModal.classList.add("hidden");
    });
  }
  document.addEventListener("keydown", (e) => {
    const shortcutsOpen = Boolean(els.shortcutsModal && !els.shortcutsModal.classList.contains("hidden"));
    const modalOpen = !els.modal.classList.contains("hidden");
    if (e.key === "Escape") {
      if (shortcutsOpen) {
        els.shortcutsModal.classList.add("hidden");
        return;
      }
      if (modalOpen) {
        closeModal();
        return;
      }
    }
    if ((e.metaKey || e.ctrlKey) && !e.altKey && !modalOpen && !isEditableTarget(e.target)) {
      const k = e.key.toLowerCase();
      if (k === "z" && !e.shiftKey) {
        e.preventDefault();
        undoPlan();
        return;
      }
      if ((k === "z" && e.shiftKey) || k === "y") {
        e.preventDefault();
        redoPlan();
        return;
      }
    }
    if (e.metaKey || e.ctrlKey || isEditableTarget(e.target)) return;

    // Alt+ArrowLeft / Alt+ArrowRight: reorder active cut earlier / later in timeline
    if (e.altKey && !modalOpen && liveSchedule.length && (e.key === "ArrowLeft" || e.key === "ArrowRight")) {
      const idx = activeEditCutIndex();
      if (e.key === "ArrowLeft" && idx > 0) {
        e.preventDefault();
        editPlan([{ op: "reorder", from_index: idx, to_index: idx - 1 }], idx - 1);
        return;
      }
      if (e.key === "ArrowRight" && idx >= 0 && idx < liveSchedule.length - 1) {
        e.preventDefault();
        editPlan([{ op: "reorder", from_index: idx, to_index: idx + 1 }], idx + 1);
        return;
      }
      return;
    }
    if (e.altKey) return;

    if (modalOpen) {
      if (e.key === " " && els.modalVideo && !els.modalVideo.classList.contains("hidden")) {
        e.preventDefault();
        if (els.modalVideo.paused) els.modalVideo.play().catch(() => {});
        else els.modalVideo.pause();
      }
      return;
    }

    if (e.key === "?") {
      e.preventDefault();
      showShortcutsHelp(true);
      return;
    }

    const kLower = e.key.toLowerCase();

    if (e.key === " " || kLower === "k") {
      const activeTag = (document.activeElement && document.activeElement.tagName || "").toUpperCase();
      if (e.key === " " && (activeTag === "BUTTON" || (document.activeElement && document.activeElement.classList.contains("thumb-wrap")))) {
        return;
      }
      if (liveSchedule.length) {
        e.preventDefault();
        toggleLivePlayback();
        return;
      }
      if (els.songAudio && currentSongPath) {
        e.preventDefault();
        if (els.songAudio.paused) els.songAudio.play().catch(() => {});
        else els.songAudio.pause();
      }
      return;
    }
    if ((e.key === "[" || e.key === "]" || e.key === "," || e.key === ".") && liveSchedule.length) {
      e.preventDefault();
      const cur = activeEditCutIndex();
      const back = e.key === "[" || e.key === ",";
      const next = back ? Math.max(0, cur - 1) : Math.min(liveSchedule.length - 1, cur + 1);
      jumpLivePreviewToCut(next, { preservePlay: true });
      return;
    }
    if ((e.key === "0" || e.key === "Home") && liveSchedule.length) {
      e.preventDefault();
      seekLivePreview(0, { keepPlaying: livePlaying });
      return;
    }
    if (kLower === "o" && liveSchedule.length) {
      e.preventDefault();
      if (els.liveLoopBtn) els.liveLoopBtn.click();
      return;
    }
    if ((kLower === "j" || kLower === "l") && liveSchedule.length) {
      const idx = activeEditCutIndex();
      if (idx >= 0 && liveSchedule[idx] && !liveSchedule[idx].isStill) {
        e.preventDefault();
        const step = e.shiftKey ? 1.0 : 0.5;
        editPlan([{ op: "slip", index: idx, delta_s: kLower === "j" ? -step : step }], idx);
        return;
      }
    }
    if ((e.key === "-" || e.key === "_" || e.key === "=" || e.key === "+") && liveSchedule.length) {
      const idx = activeEditCutIndex();
      if (idx >= 0) {
        e.preventDefault();
        const shorter = e.key === "-" || e.key === "_";
        const step = e.shiftKey ? 0.5 : 0.25;
        editPlan([{ op: "trim", index: idx, delta_s: shorter ? -step : step }], idx);
        return;
      }
    }
    if (kLower === "s" && liveSchedule.length) {
      e.preventDefault();
      splitActiveCut();
      return;
    }
    if ((e.key === "Backspace" || e.key === "Delete") && liveSchedule.length) {
      const idx = activeEditCutIndex();
      if (idx >= 0) {
        e.preventDefault();
        editPlan([{ op: "remove_entry", index: idx }], Math.max(0, idx - 1));
        toast(`Removed cut #${idx + 1} (⌘Z to undo)`);
        return;
      }
    }
    if (kLower === "h" && liveSchedule.length) {
      const idx = activeEditCutIndex();
      if (idx >= 0 && liveSchedule[idx] && !liveSchedule[idx].isStill) {
        e.preventDefault();
        const order = ["off", "gentle", "quik", "locked", "horizon"];
        const cur = liveSchedule[idx].stabilizeMode || "off";
        const next = order[(order.indexOf(cur) + 1) % order.length];
        editPlan([{ op: "set_stabilize", index: idx, mode: next }], idx);
        toast(`Cut #${idx + 1} stabilization: ${next}`);
        return;
      }
    }
    if (kLower === "t" && liveSchedule.length) {
      const idx = activeEditCutIndex();
      if (idx > 0 && liveSchedule[idx]) {
        e.preventDefault();
        const order = ["cut", "crossfade", "whip", "fadeblack"];
        const cur = liveSchedule[idx].transitionKind || "cut";
        const next = order[(order.indexOf(cur) + 1) % order.length];
        editPlan([{ op: "set_transition", index: idx, kind: next }], idx);
        toast(`Cut #${idx + 1} transition: ${next}`);
        return;
      }
    }
    if (kLower === "v" && liveSchedule.length) {
      const idx = activeEditCutIndex();
      if (idx >= 0 && liveSchedule[idx] && !liveSchedule[idx].isStill) {
        e.preventDefault();
        const order = [1.0, 0.5, 0.65, 1.5];
        const cur = Number(liveSchedule[idx].entry.speed_start ?? liveSchedule[idx].entry.speed ?? 1);
        const curPos = order.findIndex((v) => Math.abs(v - cur) < 0.08);
        const next = order[(curPos + 1) % order.length];
        editPlan([{ op: "set_speed", index: idx, speed: next }], idx);
        toast(`Cut #${idx + 1} speed: ${next}×`);
        return;
      }
    }
    if (kLower === "m" && liveSchedule.length) {
      const idx = activeEditCutIndex();
      if (idx >= 0) {
        e.preventDefault();
        editPlan([{ op: "toggle_spotlight", index: idx }], idx);
        return;
      }
    }
    if (kLower === "p" && liveSchedule.length) {
      const idx = activeEditCutIndex();
      if (idx >= 0) {
        e.preventDefault();
        editPlan([{ op: "pin_toggle", index: idx }], idx);
        return;
      }
    }
    if (kLower === "w" && liveSchedule.length) {
      const idx = activeEditCutIndex();
      if (idx >= 0) {
        e.preventDefault();
        editPlan([{ op: "swap", index: idx }], idx);
        return;
      }
    }
    if (kLower === "c" && els.liveLutEnabled) {
      e.preventDefault();
      els.liveLutEnabled.checked = !els.liveLutEnabled.checked;
      els.liveLutEnabled.dispatchEvent(new Event("change"));
      toast(`Live LUT: ${els.liveLutEnabled.checked ? "ON" : "OFF"}`);
      return;
    }
    if (kLower === "b" && els.liveBeatSnap) {
      e.preventDefault();
      els.liveBeatSnap.checked = !els.liveBeatSnap.checked;
      toast(`Beat Snap: ${els.liveBeatSnap.checked ? "ON" : "OFF"}`);
      return;
    }
    if (e.shiftKey && (e.key === "ArrowRight" || e.key === "ArrowLeft") && liveSchedule.length) {
      e.preventDefault();
      const delta = e.key === "ArrowRight" ? 2.0 : -2.0;
      seekLivePreview(snapTimeToBeat(liveClockT + delta), { keepPlaying: livePlaying });
      return;
    }
    if (e.key === "ArrowRight" || e.key === "ArrowLeft") {
      if (e.target === els.songSparkline) return;
      const delta = e.key === "ArrowRight" ? 1 : -1;
      if (inspectedEntryIdx != null && currentPlan) {
        const entries = extractPlanEntries(currentPlan);
        if (entries.length) {
          e.preventDefault();
          const next = Math.max(0, Math.min(entries.length - 1, inspectedEntryIdx + delta));
          openPlanInspector(next);
          seekSongToPlanEntry(entries[next]);
          return;
        }
      }
      const cells = Array.from(els.grid ? els.grid.children : []);
      if (cells.length) {
        e.preventDefault();
        const start = focusedGridIdx < 0 ? (delta > 0 ? 0 : cells.length - 1) : focusedGridIdx + delta;
        setFocusedGridCell(start);
      }
      return;
    }
    if (e.key === "f" || e.key === "F" || e.key === "x" || e.key === "X") {
      const cells = Array.from(els.grid ? els.grid.children : []);
      if (!cells.length) return;
      const cell = focusedGridIdx >= 0 && focusedGridIdx < cells.length
        ? cells[focusedGridIdx]
        : setFocusedGridCell(0);
      if (!cell || !cell.dataset.path) return;
      e.preventDefault();
      if (e.key === "f" || e.key === "F") {
        togglePreference(cell, cell.dataset.path, "favorited");
      } else if (e.shiftKey) {
        togglePreference(cell, cell.dataset.path, "banned");
      } else {
        toggle(cell, cell.dataset.path);
      }
    }
  });

  els.importBtn.addEventListener("click", () => startImport(false));
  els.dryRunBtn.addEventListener("click", () => startImport(true));

  els.songFile.addEventListener("change", (e) => {
    const file = e.target.files && e.target.files[0];
    if (file) uploadSong(file);
    e.target.value = "";
  });
  els.songUsePathBtn.addEventListener("click", () => {
    const p = (els.songPath.value || "").trim();
    if (p) setSong(p);
  });
  els.songPath.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      const p = (els.songPath.value || "").trim();
      if (p) setSong(p);
    }
  });

  window.addEventListener("beforeunload", () => {
    if (saveTimer) {
      navigator.sendBeacon(
        "/api/selection",
        new Blob([JSON.stringify({ excluded: [...excluded] })], { type: "application/json" }),
      );
    }
    if (prefsSaveTimer) {
      navigator.sendBeacon(
        "/api/preferences",
        new Blob([JSON.stringify({
          favorited: [...favorited],
          banned: [...banned],
          pinned_entries: pinnedEntries,
        })], { type: "application/json" }),
      );
    }
  });

  loadEngineInfo();
  loadOptions();
  loadPreferences();
  loadImportSources();
  loadCurrentSong();
  loadCandidateSongs();
  loadRecentSongs();
  loadSources().finally(loadPlan);
})();
