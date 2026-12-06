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
    planMultiAspectWrap: $("#plan-multi-aspect-wrap"),
    planMultiAspect: $("#plan-multi-aspect"),
    planPreviewBtn: $("#plan-preview-btn"),
    planRenderBtn: $("#plan-render-btn"),
    planTitlesBar: $("#plan-titles-bar"),
    planTitleText: $("#plan-title-text"),
    planTitleSub: $("#plan-title-sub"),
    planOutroText: $("#plan-outro-text"),
    planChaptersCheck: $("#plan-chapters-check"),
    planApplyTitlesBtn: $("#plan-apply-titles-btn"),
    planTileTemplate: $("#plan-tile-template"),
    programMonitor: $("#program-monitor"),
    monitorStage: $("#monitor-stage"),
    deckA: $("#deck-a"),
    deckB: $("#deck-b"),
    deckStill: $("#deck-still"),
    deckBlack: $("#deck-black"),
    deckTitleOverlay: $("#deck-title-overlay"),
    deckTitleMain: $("#deck-title-main"),
    deckTitleSub: $("#deck-title-sub"),
    monitorCutHud: $("#monitor-cut-hud"),
    monitorPrevBtn: $("#monitor-prev-btn"),
    monitorPlayBtn: $("#monitor-play-btn"),
    monitorNextBtn: $("#monitor-next-btn"),
    monitorSplitBtn: $("#monitor-split-btn"),
    monitorTimecode: $("#monitor-timecode"),
    monitorProxyStatus: $("#monitor-proxy-status"),
    monitorScrub: $("#monitor-scrub"),
    monitorWaveform: $("#monitor-waveform"),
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
  let monitorPlaying = false;
  let monitorTimeS = 0;
  let monitorTotalS = 0;
  let monitorActiveCutIdx = -1;
  let monitorActiveDeck = "a";
  let monitorRafId = null;
  let monitorLastWallMs = 0;
  let monitorWaveformPeaks = [];
  let monitorWaveformSong = "";
  let proxyPollTimer = null;
  let isScrubbingMonitor = false;

  async function loadEngineInfo() {
    if (!els.engineBadge) return;
    try {
      const info = await fetch("/api/engine").then((r) => (r.ok ? r.json() : null));
      if (!info || !info.engine) return;
      const isRust = info.engine === "rust";
      isRustEngine = isRust;
      els.engineBadge.textContent = isRust ? "⚡ Rust" : "Python";
      els.engineBadge.classList.toggle("is-rust", isRust);
      els.engineBadge.classList.remove("hidden");
      els.engineBadge.title = isRust
        ? `Native Rust realtime engine v${info.version || "0.10.0"} (${info.workers || ""} threads)`
        : `Python editor server v${info.version || "0.10.0"}`;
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

  async function renderCurrentPlan(isPreview = false) {
    if (!currentPlan) {
      toast("Generate a plan first.", "error");
      return;
    }
    const multiAspect = !isPreview && Boolean(els.planMultiAspect && els.planMultiAspect.checked);
    const payload = { preview: !!isPreview };
    if (multiAspect) payload.multi_aspect = true;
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

  function renderPreview() {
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
    if (els.planRenderBtn) els.planRenderBtn.classList.add("hidden");
    if (els.planUndoBtn) els.planUndoBtn.classList.add("hidden");
    if (els.planRedoBtn) els.planRedoBtn.classList.add("hidden");
    if (els.planMultiAspectWrap) els.planMultiAspectWrap.classList.add("hidden");
    if (els.planTitlesBar) els.planTitlesBar.classList.add("hidden");
    stopMonitorPlayback();
    if (els.programMonitor) els.programMonitor.classList.add("hidden");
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

  function renderPlanTimeline(entries, plan) {
    currentPlan = plan || { entries };
    inPlanPaths.clear();
    for (const e of entries) {
      if (e.source) inPlanPaths.add(e.source);
      if (e.origin_still) inPlanPaths.add(e.origin_still);
    }
    lastPlayingPlanIdx = -1;
    els.planPanel.classList.remove("hidden");
    els.planEmpty.classList.add("hidden");
    if (els.planPreviewBtn) els.planPreviewBtn.classList.remove("hidden");
    if (els.planRenderBtn) els.planRenderBtn.classList.remove("hidden");
    if (els.planMultiAspectWrap) els.planMultiAspectWrap.classList.remove("hidden");
    updateHistoryButtons(currentPlan);
    syncTitlesBarFromPlan(currentPlan);

    const chapterByIdx = mapChapterLabelsByIndex(entries, currentPlan);
    els.planTimeline.replaceChildren();
    const frag = document.createDocumentFragment();
    entries.forEach((entry, idx) => {
      frag.appendChild(buildPlanTile(entry, idx, entries.length, chapterByIdx.get(idx) || null));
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

    // Refresh clip grid badges (`✓ Plan` & `+ Plan` buttons) cleanly.
    if (sources.length) renderGrid();

    if (inspectedEntryIdx != null && inspectedEntryIdx < entries.length) {
      openPlanInspector(inspectedEntryIdx);
    } else if (els.planInspector) {
      inspectedEntryIdx = null;
      els.planInspector.classList.add("hidden");
    }
    if (lastSongInfo) renderSparkline(lastSongInfo);
    refreshProgramMonitor(entries, currentPlan);
    syncPlayingPlanTile();
  }

  // -------- Realtime Dual-Deck Program Monitor & Rust Edit-Proxy Engine --------
  function proxyUrlFor(path) {
    const endpoint = isRustEngine ? "/api/media/proxy" : "/api/media/clip";
    return `${endpoint}?path=${encodeURIComponent(path)}`;
  }

  function formatTimecode(s) {
    const clamped = Math.max(0, Number(s) || 0);
    const m = Math.floor(clamped / 60);
    const sec = (clamped % 60).toFixed(1).padStart(4, "0");
    return `${String(m).padStart(2, "0")}:${sec}`;
  }

  function computeCutWindows(entries) {
    const wins = [];
    let cursor = 0;
    for (let i = 0; i < entries.length; i += 1) {
      const e = entries[i];
      const dur = Number(e.out_duration_s) || Math.max(0.3, Number(e.end_s) - Number(e.start_s)) || 1.5;
      const startT = Number.isFinite(Number(e.beat_time_s)) && Number(e.beat_time_s) >= cursor - 0.05
        ? Number(e.beat_time_s)
        : cursor;
      wins.push({ idx: i, startT, endT: startT + dur, dur, entry: e });
      cursor = startT + dur;
    }
    return { wins, total: cursor };
  }

  function refreshProgramMonitor(entries, plan) {
    if (!els.programMonitor || !entries.length) return;
    els.programMonitor.classList.remove("hidden");
    const { wins, total } = computeCutWindows(entries);
    monitorTotalS = total;
    if (monitorTimeS > total) monitorTimeS = 0;

    if (els.monitorStage) {
      const aspect = String((plan && plan.aspect) || (els.aspect && els.aspect.value) || "16:9");
      els.monitorStage.classList.toggle("aspect-9-16", aspect === "9:16");
      els.monitorStage.classList.toggle("aspect-1-1", aspect === "1:1");
    }

    const active = findCutAtTime(wins, monitorTimeS);
    if (active) {
      activateMonitorCut(active.idx, monitorTimeS - active.startT, false, wins);
    }
    updateMonitorTimecodeUI();
    renderMonitorTitles(monitorTimeS);
    renderMonitorWaveformCanvas();
    loadMonitorWaveform();
    scheduleProxyStatusPoll(true);
  }

  function findCutAtTime(wins, t) {
    if (!wins.length) return null;
    for (const w of wins) {
      if (t >= w.startT && t < w.endT) return w;
    }
    return t >= wins[wins.length - 1].endT ? wins[wins.length - 1] : wins[0];
  }

  function setDeckVideo(deck, srcUrl, targetTime, rate, shouldPlay) {
    if (!deck) return;
    const sameSrc = deck.dataset.srcUrl === srcUrl;
    if (!sameSrc) {
      deck.dataset.srcUrl = srcUrl;
      deck.src = srcUrl;
      const onLoaded = () => {
        try {
          if (Number.isFinite(targetTime) && targetTime >= 0) {
            deck.currentTime = Math.min(targetTime, Math.max(0, (deck.duration || targetTime + 1) - 0.05));
          }
          deck.playbackRate = rate;
          if (shouldPlay) deck.play().catch(() => {});
        } catch {}
      };
      deck.addEventListener("loadedmetadata", onLoaded, { once: true });
    } else {
      try {
        if (Math.abs((deck.currentTime || 0) - targetTime) > 0.18 && deck.readyState >= 1) {
          deck.currentTime = targetTime;
        }
        deck.playbackRate = rate;
        if (shouldPlay && deck.paused) deck.play().catch(() => {});
        if (!shouldPlay && !deck.paused) deck.pause();
      } catch {}
    }
  }

  function preloadNextMonitorDeck(standbyDeck, nextEntry) {
    if (!standbyDeck || !nextEntry || !nextEntry.source) return;
    const src = nextEntry.source;
    if (Boolean(nextEntry.origin_still) && !String(src).toLowerCase().endsWith(".mp4")) return;
    const url = proxyUrlFor(src);
    const startS = Number(nextEntry.start_s || 0);
    if (standbyDeck.dataset.srcUrl !== url) {
      standbyDeck.dataset.srcUrl = url;
      standbyDeck.src = url;
      standbyDeck.addEventListener("loadedmetadata", () => {
        try {
          standbyDeck.currentTime = startS;
          standbyDeck.pause();
        } catch {}
      }, { once: true });
    } else if (standbyDeck.readyState >= 1 && Math.abs((standbyDeck.currentTime || 0) - startS) > 0.2) {
      try {
        standbyDeck.currentTime = startS;
        standbyDeck.pause();
      } catch {}
    }
  }

  function activateMonitorCut(idx, offsetInCut = 0, withTransition = false, winsArg = null) {
    if (!currentPlan) return;
    const entries = extractPlanEntries(currentPlan);
    const wins = winsArg || computeCutWindows(entries).wins;
    const win = wins[idx];
    if (!win) return;
    const entry = win.entry;
    const prevIdx = monitorActiveCutIdx;
    monitorActiveCutIdx = idx;

    const displayPath = entry.origin_still || entry.source || "";
    const srcPath = entry.source || displayPath;
    const isStill = Boolean(entry.origin_still) && !String(srcPath).toLowerCase().endsWith(".mp4");
    const speed = Math.max(0.25, Math.min(4.0, Number(entry.speed_start ?? entry.speed ?? 1)));
    const targetSrcT = Math.max(0, Number(entry.start_s || 0) + Math.max(0, offsetInCut) * speed);
    const trKind = (entry.transition_in && entry.transition_in.kind) || "cut";

    if (els.monitorCutHud) {
      const tags = [`Cut ${idx + 1}/${entries.length}`, basename(displayPath)];
      if (Math.abs(speed - 1) > 0.05) tags.push(`${speed.toFixed(1)}×`);
      if (entry.audio_spotlight) tags.push("🎙️ Spotlight");
      els.monitorCutHud.textContent = tags.join(" · ");
    }

    // Smooth music ducking when Audio Spotlight is active on this cut.
    if (els.songAudio) {
      els.songAudio.volume = entry.audio_spotlight ? 0.42 : 1.0;
    }

    if (isStill) {
      if (els.deckA) { els.deckA.pause(); els.deckA.classList.remove("active"); }
      if (els.deckB) { els.deckB.pause(); els.deckB.classList.remove("active"); }
      if (els.deckStill) {
        const thumb = sourceThumbByPath.get(displayPath) || sourceThumbByPath.get(srcPath) || "";
        if (thumb) els.deckStill.src = thumb;
        els.deckStill.classList.remove("hidden", "ken-burns");
        void els.deckStill.offsetWidth;
        els.deckStill.classList.add("active", "ken-burns");
      }
    } else {
      if (els.deckStill) els.deckStill.classList.add("hidden");
      const switchedCut = prevIdx !== idx;
      if (switchedCut) {
        monitorActiveDeck = monitorActiveDeck === "a" ? "b" : "a";
      }
      const activeDeck = monitorActiveDeck === "a" ? els.deckA : els.deckB;
      const standbyDeck = monitorActiveDeck === "a" ? els.deckB : els.deckA;
      if (activeDeck) {
        activeDeck.classList.remove("tr-crossfade", "tr-whip", "whip-enter");
        if (withTransition && trKind === "crossfade") activeDeck.classList.add("tr-crossfade");
        if (withTransition && trKind === "whip") {
          activeDeck.classList.add("tr-whip", "whip-enter");
          requestAnimationFrame(() => activeDeck.classList.remove("whip-enter"));
        }
        if (withTransition && trKind === "fadeblack" && els.deckBlack) {
          els.deckBlack.classList.add("flash");
          setTimeout(() => els.deckBlack && els.deckBlack.classList.remove("flash"), 190);
        }
        const allowClipAudio = Boolean(entry.audio_spotlight)
          || (els.audioMix && els.audioMix.value === "clip_only");
        activeDeck.muted = !allowClipAudio;
        setDeckVideo(activeDeck, proxyUrlFor(srcPath), targetSrcT, speed, monitorPlaying);
        activeDeck.classList.add("active");
      }
      if (standbyDeck) {
        standbyDeck.muted = true;
        standbyDeck.classList.remove("active");
        standbyDeck.pause();
        const nextWin = wins[idx + 1];
        if (nextWin) preloadNextMonitorDeck(standbyDeck, nextWin.entry);
      }
    }

    // Highlight matching timeline tile
    if (els.planTimeline) {
      for (const tile of els.planTimeline.children) {
        const isMatch = Number(tile.dataset.index) === idx;
        tile.classList.toggle("is-playing", isMatch);
        if (isMatch && monitorPlaying && switchedCutSafe(prevIdx, idx) && typeof tile.scrollIntoView === "function") {
          tile.scrollIntoView({ behavior: "smooth", inline: "nearest", block: "nearest" });
        }
      }
    }
  }

  function switchedCutSafe(prevIdx, idx) {
    return prevIdx !== idx;
  }

  function renderMonitorTitles(t) {
    if (!els.deckTitleOverlay || !currentPlan) return;
    const cards = Array.isArray(currentPlan.titles) ? currentPlan.titles : [];
    let match = null;
    for (const c of cards) {
      if (!c || !c.text) continue;
      const dur = Number(c.duration_s || 2.2);
      if (c.kind === "intro" && t >= 0 && t <= dur) {
        match = c;
        break;
      }
      if (c.kind === "chapter") {
        const s = Number(c.start_s ?? 0);
        if (t >= s && t <= s + dur) {
          match = c;
          break;
        }
      }
      if (c.kind === "outro" && monitorTotalS > 0 && t >= Math.max(0, monitorTotalS - dur)) {
        match = c;
        break;
      }
    }
    if (!match) {
      els.deckTitleOverlay.classList.add("hidden");
      return;
    }
    els.deckTitleOverlay.classList.remove("hidden");
    els.deckTitleOverlay.classList.toggle("lower-third", match.kind === "chapter");
    if (els.deckTitleMain) els.deckTitleMain.textContent = String(match.text || "");
    if (els.deckTitleSub) els.deckTitleSub.textContent = String(match.subtitle || "");
  }

  function updateMonitorTimecodeUI() {
    if (els.monitorTimecode) {
      els.monitorTimecode.textContent = `${formatTimecode(monitorTimeS)} / ${formatTimecode(monitorTotalS)}`;
    }
    if (els.monitorPlayBtn) {
      els.monitorPlayBtn.textContent = monitorPlaying ? "⏸ Pause" : "▶ Play";
    }
    if (els.monitorScrub && monitorTotalS > 0) {
      els.monitorScrub.setAttribute(
        "aria-valuenow",
        String(Math.round((monitorTimeS / monitorTotalS) * 100)),
      );
    }
  }

  function startMonitorPlayback() {
    if (!currentPlan) return;
    const entries = extractPlanEntries(currentPlan);
    if (!entries.length) return;
    if (monitorTimeS >= monitorTotalS - 0.05) monitorTimeS = 0;
    monitorPlaying = true;
    monitorLastWallMs = performance.now();
    const startOffset = Number(currentPlan.song_start_s || 0);
    if (els.songAudio && currentSongPath) {
      try {
        els.songAudio.currentTime = startOffset + monitorTimeS;
        els.songAudio.play().catch(() => {});
      } catch {}
    }
    const { wins } = computeCutWindows(entries);
    const active = findCutAtTime(wins, monitorTimeS);
    if (active) activateMonitorCut(active.idx, monitorTimeS - active.startT, false, wins);
    updateMonitorTimecodeUI();
    if (monitorRafId) cancelAnimationFrame(monitorRafId);
    monitorRafId = requestAnimationFrame(monitorTick);
  }

  function stopMonitorPlayback() {
    monitorPlaying = false;
    if (monitorRafId) {
      cancelAnimationFrame(monitorRafId);
      monitorRafId = null;
    }
    if (els.deckA) els.deckA.pause();
    if (els.deckB) els.deckB.pause();
    if (els.songAudio && !els.songAudio.paused) els.songAudio.pause();
    updateMonitorTimecodeUI();
  }

  function toggleMonitorPlayback() {
    if (monitorPlaying) stopMonitorPlayback();
    else startMonitorPlayback();
  }

  function seekMonitorToTimeline(t) {
    if (!currentPlan) return;
    const entries = extractPlanEntries(currentPlan);
    if (!entries.length) return;
    const { wins, total } = computeCutWindows(entries);
    monitorTotalS = total;
    monitorTimeS = Math.max(0, Math.min(total, t));
    const startOffset = Number(currentPlan.song_start_s || 0);
    if (els.songAudio && currentSongPath && els.songAudio.readyState >= 1) {
      try {
        els.songAudio.currentTime = startOffset + monitorTimeS;
        updateSparklinePlayhead();
      } catch {}
    }
    const active = findCutAtTime(wins, monitorTimeS);
    if (active) {
      activateMonitorCut(active.idx, monitorTimeS - active.startT, false, wins);
    }
    renderMonitorTitles(monitorTimeS);
    updateMonitorTimecodeUI();
    renderMonitorWaveformCanvas();
  }

  function monitorTick(nowMs) {
    if (!monitorPlaying || !currentPlan) return;
    const entries = extractPlanEntries(currentPlan);
    if (!entries.length) {
      stopMonitorPlayback();
      return;
    }
    const { wins, total } = computeCutWindows(entries);
    monitorTotalS = total;
    const startOffset = Number(currentPlan.song_start_s || 0);

    // Lock master clock to song audio when playing smoothly, else wall-clock fallback.
    if (els.songAudio && currentSongPath && !els.songAudio.paused && Number.isFinite(els.songAudio.currentTime)) {
      monitorTimeS = Math.max(0, els.songAudio.currentTime - startOffset);
    } else {
      const dt = Math.min(0.12, Math.max(0, (nowMs - monitorLastWallMs) / 1000));
      monitorTimeS += dt;
    }
    monitorLastWallMs = nowMs;

    if (monitorTimeS >= total) {
      monitorTimeS = total;
      stopMonitorPlayback();
      renderMonitorWaveformCanvas();
      return;
    }

    const active = findCutAtTime(wins, monitorTimeS);
    if (active && active.idx !== monitorActiveCutIdx) {
      activateMonitorCut(active.idx, monitorTimeS - active.startT, true, wins);
    }
    renderMonitorTitles(monitorTimeS);
    updateMonitorTimecodeUI();
    renderMonitorWaveformCanvas();
    monitorRafId = requestAnimationFrame(monitorTick);
  }

  function jumpMonitorCut(delta) {
    if (!currentPlan) return;
    const entries = extractPlanEntries(currentPlan);
    const { wins } = computeCutWindows(entries);
    if (!wins.length) return;
    const cur = monitorActiveCutIdx >= 0 ? monitorActiveCutIdx : 0;
    const next = Math.max(0, Math.min(wins.length - 1, cur + delta));
    seekMonitorToTimeline(wins[next].startT);
    openPlanInspector(next);
  }

  function splitAtMonitorPlayhead() {
    if (!currentPlan) return;
    const entries = extractPlanEntries(currentPlan);
    const { wins } = computeCutWindows(entries);
    const active = findCutAtTime(wins, monitorTimeS);
    if (!active) return;
    const rawOffset = monitorTimeS - active.startT;
    const offset = (rawOffset > 0.25 && rawOffset < active.dur - 0.25)
      ? rawOffset
      : active.dur * 0.5;
    editPlan([{ op: "split", index: active.idx, at_offset_s: Number(offset.toFixed(3)) }], active.idx);
    toast(`Split cut #${active.idx + 1} at +${offset.toFixed(1)}s`, "ok");
  }

  async function loadMonitorWaveform() {
    if (!currentSongPath || monitorWaveformSong === currentSongPath) return;
    monitorWaveformSong = currentSongPath;
    try {
      const res = await fetch("/api/media/waveform?buckets=360");
      if (!res.ok) return;
      const data = await res.json();
      if (Array.isArray(data.peaks) && data.peaks.length) {
        monitorWaveformPeaks = data.peaks;
        renderMonitorWaveformCanvas();
      }
    } catch {
      // Optional fast Rust waveform endpoint
    }
  }

  function renderMonitorWaveformCanvas() {
    const canvas = els.monitorWaveform;
    if (!canvas || !currentPlan) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    const w = canvas.width;
    const h = canvas.height;
    ctx.clearRect(0, 0, w, h);

    const entries = extractPlanEntries(currentPlan);
    const { wins, total } = computeCutWindows(entries);
    if (total <= 0) return;

    // 1. Highlight active cut span
    const activeWin = wins[monitorActiveCutIdx];
    if (activeWin) {
      const x0 = (activeWin.startT / total) * w;
      const x1 = (activeWin.endT / total) * w;
      ctx.fillStyle = "rgba(78, 161, 255, 0.16)";
      ctx.fillRect(x0, 0, Math.max(2, x1 - x0), h);
    }

    // 2. Waveform peak bars (from Rust /api/media/waveform or song_info fallback)
    const peaks = monitorWaveformPeaks.length
      ? monitorWaveformPeaks
      : (lastSongInfo && Array.isArray(lastSongInfo.energy_curve_samples) ? lastSongInfo.energy_curve_samples : []);
    if (peaks.length) {
      const barW = Math.max(1.5, w / peaks.length);
      const playedX = (monitorTimeS / total) * w;
      for (let i = 0; i < peaks.length; i += 1) {
        const amp = Math.max(0.06, Math.min(1, Number(peaks[i]) || 0));
        const bh = amp * (h - 10);
        const x = (i / peaks.length) * w;
        ctx.fillStyle = x <= playedX ? "rgba(78, 161, 255, 0.85)" : "rgba(154, 160, 170, 0.35)";
        ctx.fillRect(x, (h - bh) * 0.5, Math.max(1, barW - 0.8), bh);
      }
    }

    // 3. Cut boundary ticks
    ctx.strokeStyle = "rgba(255, 255, 255, 0.25)";
    ctx.lineWidth = 1;
    for (const win of wins) {
      const x = Math.round((win.startT / total) * w) + 0.5;
      ctx.beginPath();
      ctx.moveTo(x, 0);
      ctx.lineTo(x, h);
      ctx.stroke();
    }

    // 4. Playhead needle
    const px = Math.max(1, Math.min(w - 1, (monitorTimeS / total) * w));
    ctx.strokeStyle = "#ff4d5e";
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(px, 0);
    ctx.lineTo(px, h);
    ctx.stroke();
  }

  async function scheduleProxyStatusPoll(kickWarm = false) {
    if (!els.monitorProxyStatus || !isRustEngine) return;
    if (proxyPollTimer) {
      clearTimeout(proxyPollTimer);
      proxyPollTimer = null;
    }
    try {
      if (kickWarm) {
        await fetch("/api/proxies/warm", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: "{}",
        }).catch(() => {});
      }
      const st = await fetch("/api/proxies/status").then((r) => (r.ok ? r.json() : null));
      if (!st || !st.total) {
        els.monitorProxyStatus.classList.add("hidden");
        return;
      }
      els.monitorProxyStatus.classList.remove("hidden");
      const allReady = st.ready >= st.total;
      els.monitorProxyStatus.classList.toggle("ready", allReady);
      els.monitorProxyStatus.textContent = allReady
        ? `⚡ ${st.ready}/${st.total} Proxies ready`
        : `⚡ Proxies ${st.ready}/${st.total}…`;
      if (!allReady) {
        proxyPollTimer = setTimeout(() => scheduleProxyStatusPoll(false), 1200);
      }
    } catch {
      // ignore poll failure
    }
  }

  function buildPlanTile(entry, idx = 0, total = 1, chapterLabel = null) {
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
    if (entry.audio_spotlight || Number(entry.audio_interest || 0) >= 0.7) {
      addSmartPill("🎙️ Spotlight", "pill-spotlight");
    }
    if (Number(entry.audio_lead_in_s || 0) > 0.05) {
      addSmartPill("🎵 J-cut", "pill-jcut");
    }
    if (entry.section === "drop" || entry.drop_punch) {
      addSmartPill("⚡ Drop", "pill-drop");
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
      openPlanInspector(idx);
      seekSongToPlanEntry(entry);
      if (currentPlan) {
        const { wins } = computeCutWindows(extractPlanEntries(currentPlan));
        if (wins[idx]) seekMonitorToTimeline(wins[idx].startT);
      }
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
      else renderPlanTimeline(entries, updated);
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
      else renderPlanTimeline(entries, updated);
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
      else renderPlanTimeline(entries, updated);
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
      vid.src = proxyUrlFor(srcPath);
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

      // 8-frame Rust Filmstrip & live In/Out Trim sliders
      const srcMeta = sources.find((s) => s.path === srcPath);
      const maxDur = Math.max(endS + 2, Number(srcMeta && srcMeta.duration_s) || endS + 4, 2.0);
      const filmWrap = document.createElement("div");
      filmWrap.className = "inspector-filmstrip-wrap";
      const strip = document.createElement("img");
      strip.className = "inspector-filmstrip";
      strip.alt = "Clip filmstrip";
      strip.loading = "lazy";
      strip.src = `/api/media/filmstrip?path=${encodeURIComponent(srcPath)}`;
      strip.addEventListener("error", () => strip.classList.add("hidden"));
      filmWrap.appendChild(strip);

      const makeTrimRow = (labelText, curVal, onCommit) => {
        const row = document.createElement("label");
        row.className = "inspector-trim-row";
        const lbl = document.createElement("span");
        lbl.textContent = labelText;
        const inp = document.createElement("input");
        inp.type = "range";
        inp.min = "0";
        inp.max = maxDur.toFixed(2);
        inp.step = "0.1";
        inp.value = Math.min(maxDur, Math.max(0, curVal)).toFixed(2);
        const valSpan = document.createElement("span");
        valSpan.textContent = `${Number(inp.value).toFixed(1)}s`;
        inp.addEventListener("input", () => {
          valSpan.textContent = `${Number(inp.value).toFixed(1)}s`;
          try { vid.currentTime = Number(inp.value); } catch {}
        });
        inp.addEventListener("change", () => onCommit(Number(inp.value)));
        row.append(lbl, inp, valSpan);
        return { row, inp };
      };
      const inTrim = makeTrimRow("In", startS, (val) => {
        const nextEnd = Math.max(val + 0.3, Number(outTrim.inp.value));
        editPlan([{ op: "trim", index: idx, start_s: val, end_s: nextEnd }], idx);
      });
      const outTrim = makeTrimRow("Out", endS, (val) => {
        const nextStart = Math.min(Number(inTrim.inp.value), Math.max(0, val - 0.3));
        editPlan([{ op: "trim", index: idx, start_s: nextStart, end_s: Math.max(nextStart + 0.3, val) }], idx);
      });
      filmWrap.append(inTrim.row, outTrim.row);
      playerCol.appendChild(filmWrap);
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
    actRow.appendChild(makeCutBtn(
      "✂ Split",
      "Split this cut in half into two consecutive cuts",
      () => editPlan([{ op: "split", index: idx, at_offset_s: Number(((Number(entry.out_duration_s) || 2) * 0.5).toFixed(3)) }], idx),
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
    if (entry.stabilize) addMeta("Stabilize", "deshake active");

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
        tick.setAttribute("stroke", idx === inspectedEntryIdx ? "#ffffff" : "rgba(255,255,255,0.45)");
        tick.setAttribute("stroke-width", idx === inspectedEntryIdx ? "1.6" : "0.9");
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
    playhead.setAttribute("stroke", "#ffffff");
    playhead.setAttribute("stroke-width", "1.4");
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
      if (isMatch && playing && typeof tile.scrollIntoView === "function") {
        tile.scrollIntoView({ behavior: "smooth", inline: "nearest", block: "nearest" });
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

  function showShortcutsHelp() {
    toast("Shortcuts: ←/→ navigate · Space play/pause · F favorite · X exclude · Drag cuts to reorder");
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
  if (els.planPreviewBtn) els.planPreviewBtn.addEventListener("click", () => renderCurrentPlan(true));
  if (els.planRenderBtn) els.planRenderBtn.addEventListener("click", () => renderCurrentPlan(false));
  if (els.planUndoBtn) els.planUndoBtn.addEventListener("click", undoPlan);
  if (els.planRedoBtn) els.planRedoBtn.addEventListener("click", redoPlan);
  if (els.planApplyTitlesBtn) els.planApplyTitlesBtn.addEventListener("click", applyPlanTitles);
  if (els.monitorPlayBtn) els.monitorPlayBtn.addEventListener("click", toggleMonitorPlayback);
  if (els.monitorPrevBtn) els.monitorPrevBtn.addEventListener("click", () => jumpMonitorCut(-1));
  if (els.monitorNextBtn) els.monitorNextBtn.addEventListener("click", () => jumpMonitorCut(1));
  if (els.monitorSplitBtn) els.monitorSplitBtn.addEventListener("click", splitAtMonitorPlayhead);
  if (els.monitorScrub) {
    const scrubFromClientX = (clientX) => {
      const rect = els.monitorScrub.getBoundingClientRect();
      if (!rect || rect.width <= 0 || monitorTotalS <= 0) return;
      const frac = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
      seekMonitorToTimeline(frac * monitorTotalS);
    };
    els.monitorScrub.addEventListener("pointerdown", (e) => {
      isScrubbingMonitor = true;
      if (typeof els.monitorScrub.setPointerCapture === "function") {
        try { els.monitorScrub.setPointerCapture(e.pointerId); } catch {}
      }
      scrubFromClientX(e.clientX);
    });
    els.monitorScrub.addEventListener("pointermove", (e) => {
      if (isScrubbingMonitor) scrubFromClientX(e.clientX);
    });
    els.monitorScrub.addEventListener("pointerup", () => { isScrubbingMonitor = false; });
    els.monitorScrub.addEventListener("pointercancel", () => { isScrubbingMonitor = false; });
  }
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
    els.songAudio.addEventListener("seeked", updateSparklinePlayhead);
    els.songAudio.addEventListener("ended", updateSparklinePlayhead);
  }

  els.modalClose.addEventListener("click", closeModal);
  els.copyPath.addEventListener("click", copyPath);
  els.modal.addEventListener("click", (e) => { if (e.target === els.modal) closeModal(); });
  document.addEventListener("keydown", (e) => {
    const modalOpen = !els.modal.classList.contains("hidden");
    if (e.key === "Escape" && modalOpen) {
      closeModal();
      return;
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
    if (e.metaKey || e.ctrlKey || e.altKey || isEditableTarget(e.target)) return;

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
      showShortcutsHelp();
      return;
    }
    if (e.key === " ") {
      // Let focused buttons/thumb-wraps handle Space natively; otherwise toggle song audio.
      const activeTag = (document.activeElement && document.activeElement.tagName || "").toUpperCase();
      if (activeTag === "BUTTON" || (document.activeElement && document.activeElement.classList.contains("thumb-wrap"))) {
        return;
      }
      if (els.songAudio && currentSongPath) {
        e.preventDefault();
        if (currentPlan && els.programMonitor && !els.programMonitor.classList.contains("hidden")) {
          toggleMonitorPlayback();
        } else if (els.songAudio.paused) {
          els.songAudio.play().catch(() => {});
        } else {
          els.songAudio.pause();
        }
      }
      return;
    }
    if (currentPlan && (e.key === "j" || e.key === "J" || e.key === "k" || e.key === "K" || e.key === "l" || e.key === "L" || e.key === "s" || e.key === "S")) {
      const k = e.key.toLowerCase();
      e.preventDefault();
      if (k === "j") seekMonitorToTimeline(monitorTimeS - 2.0);
      else if (k === "k") stopMonitorPlayback();
      else if (k === "l") {
        if (!monitorPlaying) startMonitorPlayback();
      } else if (k === "s") splitAtMonitorPlayhead();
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
