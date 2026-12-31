// Coded text view — interactive tracks + excerpt table.
// Design spec: docs/superpowers/specs/2026-04-23-coded-text-view-design.md
// Mockup reference: docs/mockups/coded-text-view-options.html → Option 6C.

"use strict";

(function () {
  const dataEl = document.getElementById("ace-codeview-data");
  if (!dataEl) return;
  let data = JSON.parse(dataEl.textContent);
  let sources = data.sources;
  let sourcesByIdx = indexSources(sources);

  const tracksEl = document.getElementById("cv-tracks");
  const tableEl = document.getElementById("cv-table");
  const ctxEl = document.getElementById("cv-ctx");
  const clearBtn = document.getElementById("cv-clear");
  const modeHeadingEl = document.getElementById("cv-tracks-heading");
  const reviewPanelEl = document.querySelector("[data-cv-review-panel]");
  const editPanelEl = document.querySelector("[data-cv-edit-panel]");
  const reviewModeBtn = document.getElementById("cv-mode-review");
  const editModeBtn = document.getElementById("cv-mode-edit");
  const codeNameInput = document.getElementById("cv-code-name");
  const codeNameError = document.getElementById("cv-code-name-error");
  const codeFolderSelect = document.getElementById("cv-code-folder");
  const codeDefinitionTextarea = document.getElementById("cv-code-definition");
  const modeTitleEl = document.getElementById("cv-mode-title");
  const modeDescriptionEl = document.getElementById("cv-mode-description");
  const modeStatusEl = document.getElementById("cv-mode-status");
  const CODEBOOK_CODE_ROW_SELECTOR = ".ace-ht-row--code[data-code-id]";
  let lastReviewFocus = null;
  let pendingMetadataSave = null;
  let inFlightMetadataSave = null;
  const metadataQueue = [];
  let metadataRequestSequence = 0;
  let codeViewMode = "review";

  function codebookTreeElement() {
    return document.getElementById("ace-headless-tree-mount");
  }

  function sidebarCodeRows(root) {
    const scope = root || document;
    return Array.from(scope.querySelectorAll(`#code-sidebar ${CODEBOOK_CODE_ROW_SELECTOR}`));
  }

  function codebookCodeRowFromTarget(target) {
    return target?.closest?.(`#code-sidebar ${CODEBOOK_CODE_ROW_SELECTOR}`) || null;
  }

  function codeIdFromCodebookRow(row) {
    return row?.dataset?.codeId || row?.getAttribute?.("data-code-id") || "";
  }

  function escapeHtml(s) {
    return String(s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  // Throttled live-region announcer. Rapid arrow-key extension should
  // announce once at the end of a stream of changes, not on every key.
  const liveEl = document.getElementById("cv-live");
  let liveTimer = null;
  function announce(msg) {
    if (!liveEl) return;
    clearTimeout(liveTimer);
    liveTimer = setTimeout(() => { liveEl.textContent = msg; }, 120);
  }

  function isEditableElement(el) {
    if (!el) return false;
    const tag = (el.tagName || "").toLowerCase();
    return tag === "input" || tag === "textarea" || tag === "select" || el.isContentEditable;
  }

  const compactMediaQuery = window.matchMedia("(max-width: 900px)");

  function isVisible(el) {
    if (!el || !el.isConnected) return false;
    if (el.hidden || el.getAttribute("aria-hidden") === "true") return false;
    const style = window.getComputedStyle(el);
    return style.display !== "none" && style.visibility !== "hidden" && el.getClientRects().length > 0;
  }

  // Mark an event as fully handled — preventDefault + stopImmediatePropagation
  // so bridge.js's document-level handlers (which share keys like F2, Enter,
  // V, Escape, Arrows on tree rows) never also fire. Used pervasively in this
  // file's keydown branches.
  function claim(evt) {
    evt.preventDefault();
    evt.stopImmediatePropagation();
  }

  // Apply roving-tabindex semantics: exactly one row in `rows` has tabindex="0",
  // all others "-1". Pass -1 (or a value out of range) to mark every row "-1".
  function setRovingTabindex(rows, activeIdx) {
    rows.forEach((r, i) => r.setAttribute("tabindex", i === activeIdx ? "0" : "-1"));
  }

  function trackRowEls() {
    return Array.from(tracksEl.querySelectorAll(".cv-track-row"));
  }

  // Selection state
  let selectedSources = new Set();          // Set<source idx>
  let selectedExcerpt = null;               // {srcIdx, excerptIdx} | null
  let anchorIdx = null;                     // most recent plain/Cmd click target

  // Tracks cursor: -1 on initial load (no cursor, overview shown).
  // Becomes an index into displayOrder once the user enters the zone.
  let tracksCursorIdx = -1;
  let sortBy = "source";                    // wired in Task 5
  let filterText = "";                      // wired in Task 5

  // Excerpts cursor — uses annotation id so the cursor survives sort / filter
  // re-renders. null means "no cursor yet" (initial load).
  let excerptsCursorId = null;

  // Remembered cursor per zone — stable identifiers so cursors survive DOM
  // rerenders (the stored idx/id is resolved back to an element at focus time).
  // Declared early because renderForData() resets these fields on initial
  // bootstrap (before the zone helpers later in the IIFE run).
  const rememberedCursor = {
    tracks: null,    // integer index into displayOrder, or null
    excerpts: null,  // annotation id string, or null
  };

  function renderFolderOptions() {
    if (!codeFolderSelect) return;
    const currentParent = data?.code?.parent_id || "";
    const options = [new Option("None", "")];
    (data.folders || []).forEach((folder) => {
      options.push(new Option(folder.name || "", folder.id || ""));
    });
    codeFolderSelect.replaceChildren(...options);
    codeFolderSelect.value = currentParent;
  }

  function editorHasDirtyValues() {
    if (!codeNameInput || !codeFolderSelect || !codeDefinitionTextarea || !data?.code) {
      return false;
    }
    function isDirtyField(key, currentValue, savedValue) {
      if (
        pendingMetadataSave
        && pendingMetadataSave.accepted === true
        && pendingMetadataSave.codeId === data.code.id
        && pendingMetadataSave.savedKeys.has(key)
      ) {
        return currentValue !== pendingMetadataSave.submitted[key];
      }
      return currentValue !== savedValue;
    }
    return (
      isDirtyField("name", codeNameInput.value, data.code.name || "")
      || isDirtyField("parentId", codeFolderSelect.value, data.code.parent_id || "")
      || isDirtyField("definition", codeDefinitionTextarea.value, data.code.definition || "")
    );
  }

  function confirmDiscardMetadataEdits() {
    return !editorHasDirtyValues() || window.confirm("Discard unsaved code edits?");
  }

  function confirmAndDiscardMetadataEdits() {
    if (!editorHasDirtyValues()) return true;
    if (!confirmDiscardMetadataEdits()) return false;
    pendingMetadataSave = null;
    metadataQueue.length = 0;
    populateCodeEditor();
    return true;
  }

  function setModeCopy(nextMode) {
    const editing = nextMode === "edit";
    if (modeTitleEl) {
      modeTitleEl.textContent = editing ? "Edit code details" : "Review coded excerpts";
    }
    if (modeDescriptionEl) {
      modeDescriptionEl.textContent = editing
        ? "Dictionary fields for this code are ready to update."
        : "Coded excerpts are visible for audit and comparison.";
    }
    if (modeStatusEl) {
      modeStatusEl.textContent = editing ? "Editing" : "Review mode";
    }
    if (modeHeadingEl) {
      modeHeadingEl.textContent = editing ? "Edit code details" : "Sources";
    }
  }

  function preserveDirtyMetadataDraftForReload() {
    if (pendingMetadataSave && pendingMetadataSave.codeId === data?.code?.id) {
      const pendingAccepted = pendingMetadataSave.accepted === true;
      if (!pendingAccepted || !pendingMetadataSave.savedKeys.has("name")) {
        pendingMetadataSave.drafts.name = codeNameInput.value;
      }
      if (!pendingAccepted || !pendingMetadataSave.savedKeys.has("parentId")) {
        pendingMetadataSave.drafts.parentId = codeFolderSelect.value;
      }
      if (!pendingAccepted || !pendingMetadataSave.savedKeys.has("definition")) {
        pendingMetadataSave.drafts.definition = codeDefinitionTextarea.value;
      }
      pendingMetadataSave.restoreFocusId =
        document.activeElement?.id || pendingMetadataSave.restoreFocusId;
      return;
    }
    if (!editorHasDirtyValues()) return;
    const cleanKeys = [];
    const currentName = data.code.name || "";
    const currentParent = data.code.parent_id || "";
    const currentDefinition = data.code.definition || "";
    if (codeNameInput.value === currentName) cleanKeys.push("name");
    if (codeFolderSelect.value === currentParent) cleanKeys.push("parentId");
    if (codeDefinitionTextarea.value === currentDefinition) cleanKeys.push("definition");
    captureMetadataDraft(cleanKeys);
  }

  function captureMetadataDraft(savedKeys, opts) {
    if (!codeNameInput || !codeFolderSelect || !codeDefinitionTextarea || !data?.code) {
      if (!opts?.keepPending) pendingMetadataSave = null;
      return null;
    }
    const snapshot = {
      name: codeNameInput.value,
      parentId: codeFolderSelect.value,
      definition: codeDefinitionTextarea.value,
    };
    const envelope = {
      codeId: data.code.id,
      savedKeys: new Set(savedKeys || []),
      accepted: false,
      restoreFocusId: document.activeElement?.id || null,
      submitted: { ...snapshot },
      drafts: { ...snapshot },
    };
    if (!opts?.keepPending) pendingMetadataSave = envelope;
    return envelope;
  }

  function clearMetadataError() {
    if (!codeNameInput || !codeNameError) return;
    codeNameInput.removeAttribute("aria-invalid");
    codeNameInput.setAttribute("aria-describedby", "cv-code-name-hint");
    codeNameError.hidden = true;
    codeNameError.textContent = "";
  }

  function showMetadataError(message, envelope, shouldAnnounce) {
    if (!codeNameInput || !codeNameError) return;
    if (envelope?.codeId && data?.code?.id && envelope.codeId !== data.code.id) return;
    const affectsName = envelope?.savedKeys?.has("name");
    if (!affectsName) {
      if (shouldAnnounce) announce(message);
      return;
    }
    codeNameInput.setAttribute("aria-invalid", "true");
    codeNameInput.setAttribute(
      "aria-describedby",
      "cv-code-name-hint cv-code-name-error",
    );
    codeNameError.textContent = message;
    codeNameError.hidden = false;
    setCodeViewMode("edit", { announce: false, focusName: false });
    codeNameInput.focus({ preventScroll: true });
    if (shouldAnnounce) announce(message);
  }

  function populateCodeEditor(prevCode) {
    const sameCodeReload = Boolean(prevCode && data?.code && prevCode.id === data.code.id);
    const liveValues = sameCodeReload && codeNameInput && codeFolderSelect && codeDefinitionTextarea
      ? {
          name: codeNameInput.value,
          parentId: codeFolderSelect.value,
          definition: codeDefinitionTextarea.value,
        }
      : null;

    if (!sameCodeReload) clearMetadataError();
    renderFolderOptions();
    if (!codeNameInput || !codeFolderSelect || !codeDefinitionTextarea || !data?.code) {
      pendingMetadataSave = null;
      return null;
    }

    const nextBaseline = {
      name: data.code.name || "",
      parentId: data.code.parent_id || "",
      definition: data.code.definition || "",
    };
    const pending = pendingMetadataSave;
    let restoreFocusId = null;

    if (sameCodeReload && liveValues) {
      const prevBaseline = {
        name: prevCode.name || "",
        parentId: prevCode.parent_id || "",
        definition: prevCode.definition || "",
      };
      const pendingMatchesCode = Boolean(pending && pending.codeId === data.code.id);
      const resolveValue = (key) => {
        const acceptedForKey = Boolean(
          pendingMatchesCode
          && pending.accepted === true
          && pending.savedKeys.has(key)
        );
        if (acceptedForKey) {
          // Sync to server baseline only if the user hasn't typed after submit.
          return liveValues[key] === pending.submitted[key]
            ? nextBaseline[key]
            : liveValues[key];
        }
        return liveValues[key] !== prevBaseline[key]
          ? liveValues[key]
          : nextBaseline[key];
      };
      const targetName = resolveValue("name");
      let targetParent = resolveValue("parentId");
      if (
        targetParent !== nextBaseline.parentId
        && !Array.from(codeFolderSelect.options).some((opt) => opt.value === targetParent)
      ) {
        targetParent = nextBaseline.parentId;
      }
      const targetDef = resolveValue("definition");
      if (codeNameInput.value !== targetName) codeNameInput.value = targetName;
      if (codeFolderSelect.value !== targetParent) codeFolderSelect.value = targetParent;
      if (codeDefinitionTextarea.value !== targetDef) codeDefinitionTextarea.value = targetDef;
      if (pendingMatchesCode) restoreFocusId = pending.restoreFocusId;
    } else {
      codeNameInput.value = nextBaseline.name;
      codeFolderSelect.value = nextBaseline.parentId;
      codeDefinitionTextarea.value = nextBaseline.definition;
      if (pending && pending.codeId === data.code.id) {
        const pendingAccepted = pending.accepted === true;
        if (!pendingAccepted || !pending.savedKeys.has("name")) {
          codeNameInput.value = pending.drafts.name;
        }
        if (!pendingAccepted || !pending.savedKeys.has("parentId")) {
          codeFolderSelect.value = pending.drafts.parentId;
        }
        if (!pendingAccepted || !pending.savedKeys.has("definition")) {
          codeDefinitionTextarea.value = pending.drafts.definition;
        }
        restoreFocusId = pending.restoreFocusId;
      }
    }
    pendingMetadataSave = null;
    return restoreFocusId;
  }

  function setCodeViewMode(mode, opts) {
    opts = opts || {};
    const nextMode = mode === "edit" ? "edit" : "review";
    const prevMode = codeViewMode;
    const leavingDirtyEdit =
      prevMode === "edit"
      && nextMode !== "edit"
      && opts.skipDirtyCheck !== true
      && editorHasDirtyValues();

    if (leavingDirtyEdit && !confirmAndDiscardMetadataEdits()) {
      return false;
    }

    if (nextMode === "edit" && prevMode !== "edit") {
      const active = document.activeElement;
      if (reviewPanelEl && active && reviewPanelEl.contains(active)) {
        lastReviewFocus = active;
      }
    }

    const activeBeforeModeChange = document.activeElement;
    codeViewMode = nextMode;
    const shell = document.getElementById("code-view");
    if (shell) shell.dataset.cvMode = nextMode;
    if (reviewPanelEl) reviewPanelEl.hidden = nextMode !== "review";
    if (editPanelEl) editPanelEl.hidden = nextMode !== "edit";
    setModeCopy(nextMode);
    if (reviewModeBtn) reviewModeBtn.setAttribute("aria-pressed", nextMode === "review" ? "true" : "false");
    if (editModeBtn) editModeBtn.setAttribute("aria-pressed", nextMode === "edit" ? "true" : "false");
    if (prevMode !== nextMode && opts.announce !== false) {
      announce(nextMode === "edit" ? "Edit code details mode" : "Review excerpts mode");
    }

    // A slower refresh must not take focus from a control the user moved to.
    if (opts.restoreFocusId && document.activeElement === document.body) {
      const focusTarget = document.getElementById(opts.restoreFocusId);
      if (focusTarget && typeof focusTarget.focus === "function") {
        focusTarget.focus({ preventScroll: true });
        return true;
      }
    }

    if (nextMode === "edit") {
      if (prevMode !== "edit" && opts.focusName !== false && codeNameInput) {
        codeNameInput.focus({ preventScroll: true });
        codeNameInput.select();
      }
      return true;
    }

    if (
      prevMode === "edit"
      && lastReviewFocus
      && lastReviewFocus.isConnected
      && typeof lastReviewFocus.focus === "function"
    ) {
      lastReviewFocus.focus({ preventScroll: true });
      return true;
    }
    if (
      prevMode === "edit"
      && reviewModeBtn
      && editPanelEl
      && activeBeforeModeChange
      && editPanelEl.contains(activeBeforeModeChange)
    ) {
      reviewModeBtn.focus({ preventScroll: true });
    }
    return true;
  }

  function setMetadataBusy(busy) {
    const button = editPanelEl?.querySelector(".cv-save-button");
    if (!button) return;
    // Native disabling moves keyboard focus away from the submit button.
    const alreadySubmitted = busy
      && codeNameInput.value === submittedValue("name", data.code.name)
      && codeDefinitionTextarea.value === submittedValue("definition", data.code.definition);
    button.setAttribute("aria-disabled", String(alreadySubmitted));
    button.textContent = alreadySubmitted ? "Saving…" : "Save changes";
    editPanelEl.setAttribute("aria-busy", String(busy));
  }

  function startMetadataSave(envelope) {
    inFlightMetadataSave = envelope;
    setMetadataBusy(true);
    pendingMetadataSave = envelope;
    const requestValues = {
      codebook_mode: "audit",
      current_code_id: envelope.codeId,
      request_id: envelope.requestId,
      ...envelope.values,
    };
    function onTransportError() {
      if (!inFlightMetadataSave || inFlightMetadataSave.requestId !== envelope.requestId) return;
      showMetadataError("Code details could not be saved. Try again.", envelope, true);
      finishMetadataSave(envelope.requestId, false);
    }
    if (window.htmx?.ajax) {
      window.htmx.ajax("PUT", envelope.path, {
        target: "#code-sidebar",
        swap: "none",
        values: requestValues,
      })?.catch(onTransportError);
      return;
    }
    const headers = { "Content-Type": "application/x-www-form-urlencoded" };
    if (window.__aceEditorTabId) headers["X-Ace-Tab-Id"] = window.__aceEditorTabId;
    fetch(envelope.path, {
      method: "PUT",
      headers,
      body: new URLSearchParams(requestValues),
    }).then((response) => {
      if (response.status === 409 && response.headers.get("X-Ace-Tab-Displaced") === "1") {
        inFlightMetadataSave = null;
        metadataQueue.length = 0;
        pendingMetadataSave = null;
        setMetadataBusy(false);
        window.__aceMarkTabDisplaced?.();
        return;
      }
      if (!response.ok) throw new Error(`status ${response.status}`);
      finishMetadataSave(envelope.requestId, true);
    }).catch(onTransportError);
  }

  function queueMetadataSave(path, values, savedKeys) {
    if (!data?.code?.id) return;
    const envelope = captureMetadataDraft(savedKeys, {
      keepPending: Boolean(inFlightMetadataSave),
    });
    if (!envelope) return;
    envelope.requestId = `metadata-${++metadataRequestSequence}`;
    envelope.path = path;
    envelope.values = { ...values };
    if (inFlightMetadataSave) {
      // Folder moves and text edits use different endpoints. Only combine
      // adjacent saves to the same endpoint, keeping the latest value per field.
      const last = metadataQueue.at(-1);
      if (last?.path === path) {
        envelope.values = { ...last.values, ...envelope.values };
        envelope.savedKeys = new Set([...last.savedKeys, ...envelope.savedKeys]);
        for (const key of last.savedKeys) {
          if (!savedKeys.includes(key)) envelope.submitted[key] = last.submitted[key];
        }
        metadataQueue.pop();
      }
      metadataQueue.push(envelope);
      setMetadataBusy(true);
      return;
    }
    startMetadataSave(envelope);
  }

  function finishMetadataSave(requestId, succeeded) {
    if (!inFlightMetadataSave || inFlightMetadataSave.requestId !== requestId) return;
    const completed = inFlightMetadataSave;
    inFlightMetadataSave = null;
    if (succeeded && completed.savedKeys.has("name") && completed.codeId === data?.code?.id) {
      clearMetadataError();
    }
    if (!succeeded && !metadataQueue.length) pendingMetadataSave = completed;
    const next = metadataQueue.shift();
    if (!next) setMetadataBusy(false);
    if (next) {
      pendingMetadataSave = next;
      startMetadataSave(next);
    } else if (succeeded) {
      pendingMetadataSave = null;
    }
  }

  function submitCodeUpdate(values, savedKeys) {
    if (!data?.code?.id) return;
    queueMetadataSave(`/api/codes/${data.code.id}`, values, savedKeys);
  }

  // A user can revert an edit before the first response updates data.code.
  // Compare against the last submitted value, including queued requests.
  function submittedValue(key, baseline) {
    for (const save of [...metadataQueue].reverse().concat(inFlightMetadataSave)) {
      if (save?.codeId === data.code.id && save.savedKeys.has(key)) return save.submitted[key];
    }
    return baseline || "";
  }

  function submitChangedCodeDetails() {
    if (!codeNameInput || !codeDefinitionTextarea || !data?.code) return false;
    const values = {};
    const savedKeys = [];
    const nextName = codeNameInput.value;
    const nextDefinition = codeDefinitionTextarea.value;
    if (nextName !== submittedValue("name", data.code.name)) {
      values.name = nextName;
      savedKeys.push("name");
    }
    if (nextDefinition !== submittedValue("definition", data.code.definition)) {
      values.definition = nextDefinition;
      savedKeys.push("definition");
    }
    if (savedKeys.length === 0) return false;
    submitCodeUpdate(values, savedKeys);
    return true;
  }

  function submitFolderUpdate(parentId) {
    if (!data?.code?.id) return;
    queueMetadataSave(
      `/api/codes/${data.code.id}/parent`,
      { parent_id: parentId },
      ["parentId"],
    );
  }

  function responseTriggersCodebookMutation(xhr) {
    if (!xhr || typeof xhr.getResponseHeader !== "function") return false;
    return ["HX-Trigger", "HX-Trigger-After-Swap", "HX-Trigger-After-Settle"]
      .some((name) => (xhr.getResponseHeader(name) || "").includes("ace:codebook-mutated"));
  }

  function isPendingMetadataRequest(path, requestId) {
    if (!inFlightMetadataSave || !path ||
        requestId !== inFlightMetadataSave.requestId) return false;
    let pathname = "";
    try {
      pathname = new URL(path, window.location.origin).pathname;
    } catch (_e) {
      pathname = String(path);
    }
    const codePath = `/api/codes/${inFlightMetadataSave.codeId}`;
    return pathname === codePath || pathname === `${codePath}/parent`;
  }

  document.addEventListener("htmx:afterRequest", (evt) => {
    if (!inFlightMetadataSave) return;
    const detail = evt.detail || {};
    const requestPath =
      detail.pathInfo?.requestPath
      || detail.requestConfig?.path
      || detail.xhr?.responseURL
      || "";
    if (!isPendingMetadataRequest(
      requestPath, detail.requestConfig?.parameters?.request_id,
    )) return;
    if (responseTriggersCodebookMutation(detail.xhr)) return;
    if (
      detail.xhr?.status === 409 &&
      detail.xhr.getResponseHeader("X-Ace-Tab-Displaced") === "1"
    ) {
      inFlightMetadataSave = null;
      metadataQueue.length = 0;
      pendingMetadataSave = null;
      setMetadataBusy(false);
      window.__aceMarkTabDisplaced?.();
      return;
    }
    const failed = inFlightMetadataSave;
    let message = "Code details could not be saved. Try again.";
    const responseText = detail.xhr?.responseText || "";
    if (responseText.includes("already exists")) {
      message = "An item with that name already exists.";
    } else if (responseText.includes("cannot be empty")) {
      message = "Code name cannot be empty.";
    }
    showMetadataError(message, failed, !responseText);
    finishMetadataSave(failed.requestId, false);
  });

  // --- Static render: tracks ---
  function renderTracksFresh() {
    tracksEl.innerHTML = sources.map((s) => {
      const ticks = s.excerpts.map((e, ei) => {
        return `<span class="tick" data-ex="${ei}"
                    style="left:${e.pos_pct.toFixed(2)}%;width:${e.width_pct.toFixed(2)}%"
                    title="excerpt ${ei + 1}"
                    aria-hidden="true"></span>`;
      }).join("");
      const pad = String(s.idx).padStart(2, "0");
      const label = `Source ${s.idx} — ${s.name}, ${s.count} excerpts`;
      return `<div class="cv-track-row" role="option" aria-selected="false"
                 tabindex="-1" data-src-idx="${s.idx}"
                 aria-label="${escapeHtml(label)}">
      <span class="idx" aria-hidden="true">${pad}</span>
      <span class="ct" aria-hidden="true">${s.count}</span>
      <span class="track" aria-hidden="true">${ticks}</span>
    </div>`;
    }).join("");
  }

  // displayOrder drives both tracks order (left column) and table grouping.
  // Rebuilt whenever `sortBy` changes so the two columns read top-to-bottom
  // in the same order.
  let displayOrder = [];
  let tableScope = null;
  let filterTimer;

  function indexSources(items) {
    const lookup = new Map();
    for (const item of items) {
      // Preserve the first match for legacy sources with tied positions.
      if (!lookup.has(item.idx)) lookup.set(item.idx, item);
    }
    return lookup;
  }

  function bySrcIdx(idx) { return sourcesByIdx.get(idx); }

  function sameExcerpts(previous, next) {
    // The template and JSON endpoint serialise object keys in different orders.
    return previous.length === next.length && previous.every((source, i) => {
      const other = next[i];
      return source.idx === other.idx && source.name === other.name
        && source.excerpts.length === other.excerpts.length
        && source.excerpts.every((excerpt, j) => {
          const candidate = other.excerpts[j];
          return excerpt.id === candidate.id && excerpt.start === candidate.start
            && excerpt.end === candidate.end && excerpt.text === candidate.text
            && excerpt.pos_pct === candidate.pos_pct && excerpt.width_pct === candidate.width_pct;
        });
    });
  }

  function renderForData(newData) {
    const prevCode = data?.code || null;
    const sameContent = tableScope !== null && prevCode?.id === newData.code.id
      && sameExcerpts(sources, newData.sources);
    data = newData;
    sources = data.sources;
    sourcesByIdx = indexSources(sources);

    // A metadata-only refresh must leave the reader's place and focus intact.
    if (!sameContent) {
      clearTimeout(filterTimer);
      // Reset selection / cursor / filter state
      selectedSources.clear();
      selectedExcerpt = null;
      anchorIdx = null;
      tracksCursorIdx = -1;
      excerptsCursorId = null;
      filterText = "";
      if (searchEl) searchEl.value = "";
      rememberedCursor.tracks = null;
      rememberedCursor.excerpts = null;
      clearTimeout(liveTimer);

      // Reset sort chip — every code switch goes back to source-order sort
      sortBy = "source";
      if (toolbarEl) {
        toolbarEl.querySelectorAll("[data-sort]").forEach((c) =>
          c.setAttribute("aria-pressed", c.dataset.sort === "source" ? "true" : "false"));
      }

      // Rebuild tracks DOM and recompute display order
      renderTracksFresh();
      displayOrder = computeDisplayOrder();
      tableScope = null;
      updateUI({ announce: false });
    }

    // Header / title / colour
    const shell = document.getElementById("code-view");
    if (shell) shell.dataset.codeId = data.code.id;
    document.title = `${data.code.name} — Coded text — ACE`;
    const titleEl = document.querySelector(".cv-code-name");
    if (titleEl) titleEl.textContent = data.code.name;
    const summaryEl = document.querySelector(".cv-summary");
    if (summaryEl) {
      summaryEl.innerHTML =
        `<b>${data.stats.excerpts}</b> excerpts across `
        + `<b>${data.stats.sources_with_hits} of ${data.stats.total_sources}</b> sources`;
    }
    document.documentElement.style.setProperty("--code-colour", data.code.colour);
    document.documentElement.style.setProperty("--code-bg", data.code.colour + "22");
    if (tracksEl) {
      tracksEl.setAttribute("aria-label", `Sources with '${data.code.name}' excerpts`);
    }

    const restoreFocusId = populateCodeEditor(prevCode);
    window.AceHeadlessTreePreview?.getController?.()?.syncCurrentCode();
    setCodeViewMode(codeViewMode, {
      focusName: false,
      restoreFocusId,
      skipDirtyCheck: true,
    });
  }

  // Returns the set of source idx values currently visible in the excerpts
  // column, per the pinned ∪ cursor rule. Does NOT account for selectedExcerpt
  // (which overrides everything) — callers that need to short-circuit on
  // selectedExcerpt should do so before calling this.
  function getVisibleSources() {
    const visible = new Set(selectedSources);
    if (tracksCursorIdx >= 0 && tracksCursorIdx < displayOrder.length) {
      visible.add(displayOrder[tracksCursorIdx]);
    }
    return visible;
  }

  function computeDisplayOrder() {
    const entries = sources.slice();
    if (sortBy === "length") {
      // Longest single excerpt per source, desc.
      entries.sort((a, b) => {
        const aMax = a.excerpts.reduce((m, e) => Math.max(m, e.text.length), 0);
        const bMax = b.excerpts.reduce((m, e) => Math.max(m, e.text.length), 0);
        return bMax - aMax;
      });
    } else if (sortBy === "position") {
      // Earliest excerpt start (pos_pct), asc.
      entries.sort((a, b) => {
        const aMin = a.excerpts.reduce((m, e) => Math.min(m, e.pos_pct), Infinity);
        const bMin = b.excerpts.reduce((m, e) => Math.min(m, e.pos_pct), Infinity);
        return aMin - bMin;
      });
    }
    return entries.map((s) => s.idx);
  }

  // Reorder track rows in-place to match displayOrder. appendChild on an
  // already-attached node moves it; listeners and per-row state survive.
  function renderTracks() {
    const rowsByIdx = new Map();
    tracksEl.querySelectorAll(".cv-track-row[data-src-idx]").forEach((row) => {
      const key = row.dataset.srcIdx;
      if (!rowsByIdx.has(key)) rowsByIdx.set(key, row);
    });
    displayOrder.forEach((idx) => {
      const row = rowsByIdx.get(String(idx));
      if (row) tracksEl.appendChild(row);
    });
  }

  // --- Table rendering (respects selection + sort + filter) ---
  function renderTable() {
    let srcSet;
    if (selectedExcerpt) {
      srcSet = [selectedExcerpt.srcIdx];
    } else if (selectedSources.size === 0 && tracksCursorIdx < 0) {
      srcSet = displayOrder.slice(); // overview — no pins, no cursor
    } else {
      const visible = getVisibleSources();
      srcSet = displayOrder.filter((idx) => visible.has(idx));
    }

    const scope = JSON.stringify([srcSet, selectedExcerpt, sortBy, filterText]);
    if (scope === tableScope) return;
    tableScope = scope;

    // Flatten to {src, excerpt, localIdx}
    let items = [];
    srcSet.forEach((idx) => {
      const s = bySrcIdx(idx);
      if (!s) return;
      const excerpts = selectedExcerpt ? [s.excerpts[selectedExcerpt.excerptIdx]] : s.excerpts;
      excerpts.forEach((e, localEi) => {
        const ei = selectedExcerpt ? selectedExcerpt.excerptIdx : localEi;
        items.push({ srcIdx: idx, excerptIdx: ei, pos: e.pos_pct, len: e.text.length, text: e.text, annId: e.id });
      });
    });

    // Filter (wired in Task 5; code is here so the shape is ready)
    if (filterText) {
      const q = filterText.toLowerCase();
      items = items.filter((it) => it.text.toLowerCase().includes(q));
    }

    // Sort (wired in Task 5; code is here so the shape is ready)
    if (sortBy === "length") items.sort((a, b) => b.len - a.len);
    else if (sortBy === "position") items.sort((a, b) => a.pos - b.pos);
    // 'source' keeps source-then-offset order (already the case from srcSet iteration)

    // role="presentation" on non-option children — the parent #cv-table is a
    // listbox, so screen readers should only see .cv-row[role="option"] as
    // child items. The header and empty-state are decorative.
    let html = `<div class="cv-table-head" role="presentation"><span>#</span><span>Excerpt</span></div>`;
    if (items.length === 0) {
      const emptyText = data.stats && data.stats.excerpts === 0
        ? "No excerpts yet."
        : "No excerpts match the filter.";
      html += `<div class="cv-empty" role="presentation">${emptyText}</div>`;
    } else {
      items.forEach((it, i) => {
        const isSelected = (selectedExcerpt
                            && selectedExcerpt.srcIdx === it.srcIdx
                            && selectedExcerpt.excerptIdx === it.excerptIdx);
        const cls = isSelected ? " selected" : "";
        const isCursor = (it.annId != null && it.annId === excerptsCursorId);
        const ti = isCursor ? "0" : "-1";
        html += `<div class="cv-row${cls}"
                      role="option"
                      tabindex="${ti}"
                      aria-selected="${isSelected ? "true" : "false"}"
                      data-ann-id="${escapeHtml(it.annId)}"
                      data-src-idx="${it.srcIdx}" data-ex="${it.excerptIdx}">
          <span class="idx">${i + 1}</span>
          <span class="txt">${escapeHtml(it.text)}</span>
        </div>`;
      });
    }
    tableEl.innerHTML = html;
  }

  // After renderTable() rebuilds the DOM, make sure exactly one .cv-row has
  // tabindex="0". Uses annId so the cursor survives sort/filter re-renders.
  function reconcileExcerptsCursor() {
    const rows = Array.from(tableEl.querySelectorAll(".cv-row"));
    if (rows.length === 0) { excerptsCursorId = null; return; }
    // If we have a tracked cursor, make sure it's still present in the DOM
    if (excerptsCursorId != null) {
      const row = tableEl.querySelector(
        `.cv-row[data-ann-id="${CSS.escape(excerptsCursorId)}"]`,
      );
      if (row) {
        // cursor row still exists — the renderTable template already set tabindex
        return;
      }
      // Cursor no longer in DOM (filtered out / sorted away): reset
      excerptsCursorId = null;
    }
    // No cursor yet (initial load or after cursor loss): mark first row as the
    // tab stop but leave excerptsCursorId null so T2's "overview on load" rule
    // is preserved. A user Tab into this zone focuses row 0; first arrow press
    // promotes it to a real cursor.
    rows.forEach((r, i) => r.setAttribute("tabindex", i === 0 ? "0" : "-1"));
  }

  // In compact review the track and excerpts scroll together. Only focus
  // should reveal a track, or hovering can move the excerpt out from under the pointer.
  function highlightSource(idx, reveal = false) {
    tracksEl.querySelectorAll(".cv-track-row.hovered").forEach((r) => r.classList.remove("hovered"));
    const row = tracksEl.querySelector(`.cv-track-row[data-src-idx="${idx}"]`);
    if (row) {
      row.classList.add("hovered");
      if (reveal && compactMediaQuery.matches && codeViewMode === "review") {
        row.scrollIntoView({ block: "nearest" });
      }
    }
  }
  function clearHighlight() {
    tracksEl.querySelectorAll(".cv-track-row.hovered").forEach((r) => r.classList.remove("hovered"));
  }

  // --- Update all UI to match state ---
  function updateUI(opts) {
    opts = opts || {};
    const shouldAnnounce = opts.announce !== false; // default true

    // Track row selection + aria-selected
    tracksEl.querySelectorAll(".cv-track-row").forEach((r) => {
      const idx = Number(r.getAttribute("data-src-idx"));
      const isSel = selectedSources.has(idx);
      r.classList.toggle("selected", isSel);
      r.setAttribute("aria-selected", isSel ? "true" : "false");
    });
    // Tick selection (single excerpt)
    tracksEl.querySelectorAll(".tick").forEach((t) => {
      t.classList.remove("selected");
    });
    if (selectedExcerpt) {
      const sel = tracksEl.querySelector(
        `.cv-track-row[data-src-idx="${selectedExcerpt.srcIdx}"] .tick[data-ex="${selectedExcerpt.excerptIdx}"]`,
      );
      if (sel) sel.classList.add("selected");
    }
    // Context bar + Clear
    if (selectedExcerpt) {
      const s = bySrcIdx(selectedExcerpt.srcIdx);
      ctxEl.innerHTML = `Showing excerpt <b>${selectedExcerpt.excerptIdx + 1}</b>
                         from <b>${escapeHtml(s.name)}</b>`;
    } else if (selectedSources.size === 0 && tracksCursorIdx < 0) {
      // Overview — no cursor, no pins (initial load)
      ctxEl.innerHTML = `Showing <b>all</b> sources ·
                         <b>${data.stats.excerpts}</b> excerpts`;
    } else {
      // Cursor and/or pins contributing (pinned ∪ cursor rule)
      const visible = getVisibleSources();
      const n = visible.size;
      let excerptCount = 0;
      visible.forEach((srcIdx) => {
        const src = bySrcIdx(srcIdx);
        if (src) excerptCount += src.excerpts.length;
      });
      ctxEl.innerHTML = `Showing <b>${excerptCount}</b> excerpt${excerptCount === 1 ? "" : "s"}
                         from <b>${n}</b> source${n === 1 ? "" : "s"}`;
    }
    clearBtn.disabled = !selectedExcerpt && selectedSources.size === 0 && tracksCursorIdx < 0;

    renderTable();
    reconcileExcerptsCursor();

    // Announce current scope to screen readers (throttled)
    if (shouldAnnounce) {
      announce(ctxEl.textContent.replace(/\s+/g, " ").trim());
    }
  }

  // --- Mouse handlers on tracks ---
  tracksEl.addEventListener("click", (evt) => {
    const tick = evt.target.closest(".tick");
    const row = evt.target.closest(".cv-track-row");
    if (tick) {
      const srcIdx = Number(row.getAttribute("data-src-idx"));
      const excerptIdx = Number(tick.getAttribute("data-ex"));
      selectedExcerpt = { srcIdx, excerptIdx };
      selectedSources = new Set([srcIdx]);
      anchorIdx = srcIdx;
      // Set cursor to the clicked row's position and give it tabindex="0"
      const clickedPos = displayOrder.indexOf(srcIdx);
      tracksCursorIdx = clickedPos >= 0 ? clickedPos : -1;
      setRovingTabindex(trackRowEls(), tracksCursorIdx);
      updateUI(); // announce — selectedExcerpt changed
      return;
    }
    if (!row) return;
    const idx = Number(row.getAttribute("data-src-idx"));

    // Set cursor to the clicked row's position in displayOrder
    const clickedPos = displayOrder.indexOf(idx);
    tracksCursorIdx = clickedPos >= 0 ? clickedPos : -1;
    setRovingTabindex(trackRowEls(), tracksCursorIdx);

    // Shift+click with no anchor, or shift+click on the anchor row itself,
    // falls through to the plain-click branch (matches Finder/File Explorer).
    if (evt.shiftKey && anchorIdx !== null && anchorIdx !== idx) {
      const aPos = displayOrder.indexOf(anchorIdx);
      const bPos = displayOrder.indexOf(idx);
      if (aPos >= 0 && bPos >= 0) {
        const [lo, hi] = [Math.min(aPos, bPos), Math.max(aPos, bPos)];
        selectedSources = new Set(displayOrder.slice(lo, hi + 1));
      }
      selectedExcerpt = null;
    } else if (evt.metaKey || evt.ctrlKey) {
      if (selectedSources.has(idx)) selectedSources.delete(idx);
      else selectedSources.add(idx);
      selectedExcerpt = null;
      anchorIdx = idx;
    } else {
      if (selectedSources.size === 1 && selectedSources.has(idx) && !selectedExcerpt) {
        selectedSources.clear();
        anchorIdx = null;
      } else {
        selectedSources = new Set([idx]);
        selectedExcerpt = null;
        anchorIdx = idx;
      }
    }
    updateUI(); // announce — selectedSources or selectedExcerpt changed
  });

  // Delegated hover linkage — set once; survives every table re-render.
  // mouseover/mouseout bubble, unlike mouseenter/mouseleave — use those
  // with a closest() guard so the linkage triggers once per row entry.
  tableEl.addEventListener("mouseover", (evt) => {
    const row = evt.target.closest(".cv-row");
    if (!row || !tableEl.contains(row)) return;
    // Only fire when entering the row from outside it (mimic mouseenter)
    const related = evt.relatedTarget;
    if (related && row.contains(related)) return;
    highlightSource(Number(row.getAttribute("data-src-idx")));
  });
  tableEl.addEventListener("mouseout", (evt) => {
    const row = evt.target.closest(".cv-row");
    if (!row) return;
    // Only fire when leaving the row entirely (mimic mouseleave)
    const related = evt.relatedTarget;
    if (related && row.contains(related)) return;
    clearHighlight();
  });

  // Keyboard focus on an excerpt row has the same linkage to tracks as hover.
  // focus/blur don't bubble, so use capture phase.
  tableEl.addEventListener("focus", (evt) => {
    const row = evt.target.closest(".cv-row");
    if (!row) return;
    highlightSource(Number(row.getAttribute("data-src-idx")), true);
  }, true);
  tableEl.addEventListener("blur", (evt) => {
    const row = evt.target.closest(".cv-row");
    if (!row) return;
    clearHighlight();
  }, true);

  // --- Keyboard navigation on tracks (roving tabindex) ---
  function focusedRowIdx() {
    return trackRowEls().indexOf(document.activeElement);
  }
  function moveFocus(newPos, opts) {
    opts = opts || {};
    const silent = opts.announce === false;
    const rows = trackRowEls();
    if (rows.length === 0) return;
    const idx = Math.max(0, Math.min(newPos, rows.length - 1));
    setRovingTabindex(rows, idx);
    const target = rows[idx];
    target.focus();
    target.scrollIntoView({ block: "nearest" });
    tracksCursorIdx = idx;
    updateUI(silent ? { announce: false } : undefined);
  }
  function extendRange(toIdx) {
    if (anchorIdx === null) return;
    const aPos = displayOrder.indexOf(anchorIdx);
    const bPos = displayOrder.indexOf(toIdx);
    if (aPos < 0 || bPos < 0) return;
    const [lo, hi] = [Math.min(aPos, bPos), Math.max(aPos, bPos)];
    selectedSources = new Set(displayOrder.slice(lo, hi + 1));
    selectedExcerpt = null;
  }

  tracksEl.addEventListener("keydown", (evt) => {
    const rows = trackRowEls();
    if (rows.length === 0) return;
    const pos = focusedRowIdx();
    if (pos < 0) return;
    const focusedSrcIdx = Number(rows[pos].getAttribute("data-src-idx"));

    // Navigation — no selection change (silent cursor move)
    if (evt.key === "ArrowDown" && !evt.shiftKey) {
      evt.preventDefault(); moveFocus(pos + 1, { announce: false }); return;
    }
    if (evt.key === "ArrowUp" && !evt.shiftKey) {
      evt.preventDefault(); moveFocus(pos - 1, { announce: false }); return;
    }
    if (evt.key === "Home") { evt.preventDefault(); moveFocus(0, { announce: false }); return; }
    if (evt.key === "End")  { evt.preventDefault(); moveFocus(rows.length - 1, { announce: false }); return; }

    // Shift+Arrow — move focus AND extend range from anchor
    if (evt.shiftKey && (evt.key === "ArrowUp" || evt.key === "ArrowDown")) {
      evt.preventDefault();
      const next = Math.max(0, Math.min(rows.length - 1, pos + (evt.key === "ArrowDown" ? 1 : -1)));
      const targetIdx = Number(rows[next].getAttribute("data-src-idx"));
      if (anchorIdx === null) anchorIdx = focusedSrcIdx;
      extendRange(targetIdx);
      moveFocus(next); // announce — selectedSources range extended
      return;
    }

    // Space — toggle focused row like a plain click
    if ((evt.key === " " || evt.code === "Space") && !evt.shiftKey) {
      evt.preventDefault();
      tracksCursorIdx = pos; // keep cursor coherent with the row we just acted on
      if (selectedSources.size === 1 && selectedSources.has(focusedSrcIdx) && !selectedExcerpt) {
        selectedSources.clear();
        anchorIdx = null;
      } else {
        selectedSources = new Set([focusedSrcIdx]);
        selectedExcerpt = null;
        anchorIdx = focusedSrcIdx;
      }
      updateUI(); // announce — pin/unpin changed selectedSources
      return;
    }

    // Shift+Space — extend range from anchor to focused (no focus move)
    if ((evt.key === " " || evt.code === "Space") && evt.shiftKey) {
      evt.preventDefault();
      tracksCursorIdx = pos; // keep cursor coherent with the row we just acted on
      if (anchorIdx === null) anchorIdx = focusedSrcIdx;
      extendRange(focusedSrcIdx);
      updateUI(); // announce — selectedSources range extended
      return;
    }

    // Ctrl/Cmd+A — select all
    if ((evt.metaKey || evt.ctrlKey) && evt.key.toLowerCase() === "a") {
      evt.preventDefault();
      selectedSources = new Set(displayOrder);
      selectedExcerpt = null;
      // Cmd/Ctrl+A pins all tracks. tracksCursorIdx is deliberately NOT reset —
      // the cursor row stays where the user last was, and since every source is
      // now pinned, the cursor's contribution is already in the visible set.
      updateUI(); // announce — selectedSources changed to all
      return;
    }
  });

  clearBtn.addEventListener("click", () => {
    selectedSources.clear();
    selectedExcerpt = null;
    anchorIdx = null;
    tracksCursorIdx = -1;
    setRovingTabindex(trackRowEls(), -1); // no cursor
    updateUI(); // announce — all state cleared
  });

  // --- Keyboard navigation on excerpts (roving tabindex) ---
  function excerptRows() {
    return Array.from(tableEl.querySelectorAll(".cv-row"));
  }

  function moveExcerptsCursor(newIdx) {
    const rows = excerptRows();
    if (rows.length === 0) return;
    const idx = Math.max(0, Math.min(newIdx, rows.length - 1));
    rows.forEach((r, i) => r.setAttribute("tabindex", i === idx ? "0" : "-1"));
    const target = rows[idx];
    target.focus();
    target.scrollIntoView({ block: "nearest" });
    excerptsCursorId = target.dataset.annId || null;

    // Update context bar with "Excerpt N of M in <source>"
    const srcIdx = parseInt(target.dataset.srcIdx, 10);
    const src = bySrcIdx(srcIdx);
    const srcName = (src && (src.name || src.display_id)) || `Source ${srcIdx}`;
    if (ctxEl) {
      ctxEl.innerHTML = `Excerpt <b>${idx + 1}</b> of <b>${rows.length}</b> in <b>${escapeHtml(srcName)}</b>`;
    }
  }

  function currentExcerptsCursorPos() {
    const rows = excerptRows();
    return rows.findIndex((r) => r.getAttribute("tabindex") === "0");
  }

  tableEl.addEventListener("keydown", (evt) => {
    // Only handle when the focused element is a .cv-row inside this table.
    const target = evt.target;
    if (!target || !target.classList || !target.classList.contains("cv-row")) return;

    const rows = excerptRows();
    if (rows.length === 0) return;
    const pos = currentExcerptsCursorPos();

    if (evt.key === "ArrowDown") {
      evt.preventDefault();
      moveExcerptsCursor(pos >= 0 ? pos + 1 : 0);
      return;
    }
    if (evt.key === "ArrowUp") {
      evt.preventDefault();
      moveExcerptsCursor(pos >= 0 ? pos - 1 : 0);
      return;
    }
    if (evt.key === "Home") {
      evt.preventDefault();
      moveExcerptsCursor(0);
      return;
    }
    if (evt.key === "End") {
      evt.preventDefault();
      moveExcerptsCursor(rows.length - 1);
      return;
    }
  });

  // --- Global key handlers (Esc two-stage + N exits-and-opens-notes) ---
  // Registered on the capturing phase with stopImmediatePropagation so the
  // page's bridge.js (which also handles N and Esc on the coding page) never
  // sees these events when we're on /code/{id}/view.
  function auditDialogOpen() {
    return !!document.querySelector("#cv-cheatsheet-dialog[open], #modal-container dialog[open]");
  }

  document.addEventListener("keydown", (evt) => {
    // Native and dialog-specific keys take priority over audit navigation.
    if (auditDialogOpen()) return;
    if (evt.target.closest?.(".ace-context-menu, .ace-colour-popover")) return;

    // Don't hijack keys while the user is typing in any form control (filter,
    // sidebar search, etc). Special case: Esc in #cv-search clears the field
    // and blurs — other controls handle their own Esc via their own wiring.
    const searchEl = document.getElementById("cv-search");
    const tag = (evt.target.tagName || "").toLowerCase();
    const inFormControl =
      tag === "input" || tag === "textarea" || tag === "select" || evt.target.isContentEditable;
    if (inFormControl) {
      if (evt.target === searchEl && evt.key === "Escape") {
        evt.target.value = "";
        filterText = "";
        evt.target.blur();
        updateUI(); // announce — filter cleared, visible excerpts changed
        claim(evt);
      }
      return;
    }

    if (evt.key === "Escape") {
      if (filterText || selectedSources.size > 0 || selectedExcerpt || tracksCursorIdx >= 0) {
        filterText = "";
        selectedSources.clear();
        selectedExcerpt = null;
        anchorIdx = null;
        tracksCursorIdx = -1;
        setRovingTabindex(trackRowEls(), -1); // no cursor = overview
        if (searchEl) searchEl.value = "";
        updateUI(); // announce — all state cleared, back to overview
      } else {
        if (!confirmDiscardMetadataEdits()) {
          claim(evt);
          return;
        }
        window.location.href = "/code";
      }
      claim(evt);
      return;
    }

    if (evt.key === "n" || evt.key === "N") {
      if (!confirmDiscardMetadataEdits()) {
        claim(evt);
        return;
      }
      window.location.href = "/code?note=1";
      claim(evt);
      return;
    }
  }, true); // capture phase — wins over bridge.js

  // --- Sort chips ---
  const toolbarEl = document.getElementById("cv-toolbar");
  if (toolbarEl) {
    toolbarEl.querySelectorAll("[data-sort]").forEach((chip) => {
      chip.addEventListener("click", () => {
        toolbarEl.querySelectorAll("[data-sort]").forEach((c) =>
          c.setAttribute("aria-pressed", "false"));
        chip.setAttribute("aria-pressed", "true");
        sortBy = chip.getAttribute("data-sort");
        displayOrder = computeDisplayOrder();
        renderTracks();
        updateUI(); // announce — display order changed, visible excerpt set updated
      });
    });
  }

  // --- Text filter ---
  const searchEl = document.getElementById("cv-search");
  if (searchEl) {
    searchEl.addEventListener("input", (evt) => {
      filterText = evt.target.value.trim();
      clearTimeout(filterTimer);
      filterTimer = setTimeout(() => updateUI(), 90);
    });
  }

  // --- Code metadata editor ---

  if (reviewModeBtn) {
    reviewModeBtn.addEventListener("click", () => {
      setCodeViewMode("review");
    });
  }
  if (editModeBtn) {
    editModeBtn.addEventListener("click", () => {
      setCodeViewMode("edit");
    });
  }
  if (editPanelEl) {
    editPanelEl.addEventListener("input", () => {
      // Allow a new edit to be submitted while the previous save drains.
      if (inFlightMetadataSave) setMetadataBusy(true);
    });
    editPanelEl.addEventListener("submit", (evt) => {
      evt.preventDefault();
      if (evt.submitter?.getAttribute("aria-disabled") === "true") return;
      submitChangedCodeDetails();
    });
    editPanelEl.addEventListener("keydown", (evt) => {
      if (evt.key !== "Escape") return;
      claim(evt);
      setCodeViewMode("review");
    }, true);
  }
  if (codeNameInput) {
    codeNameInput.addEventListener("keydown", (evt) => {
      if (evt.key !== "Enter") return;
      claim(evt);
      submitCodeUpdate({ name: codeNameInput.value }, ["name"]);
    });
  }
  if (codeFolderSelect) {
    codeFolderSelect.addEventListener("change", () => {
      submitFolderUpdate(codeFolderSelect.value);
    });
  }
  if (codeDefinitionTextarea) {
    codeDefinitionTextarea.addEventListener("keydown", (evt) => {
      if (evt.key !== "Enter" || (!evt.metaKey && !evt.ctrlKey)) return;
      claim(evt);
      submitCodeUpdate({ definition: codeDefinitionTextarea.value }, ["definition"]);
    });
  }

  document.addEventListener("click", (evt) => {
    const backLink = evt.target?.closest?.(".cv-back");
    if (!backLink) return;
    if (!confirmDiscardMetadataEdits()) {
      claim(evt);
    }
  }, true);

  // --- Codebook sidebar wiring ---
  // The shared tree marks the viewed code; activation loads excerpts here.
  (function initSidebar() {
    document.addEventListener("click", (evt) => {
      const row = codebookCodeRowFromTarget(evt.target);
      if (!row) return;
      if (evt.target.closest(
        ".ace-context-menu, .ace-codebook-dropdown, .ace-ht-rename, .ace-ht-toggle, .ace-ht-chip, input, textarea, select, button, a"
      )) return;
      const id = codeIdFromCodebookRow(row);
      if (!id) return;
      if (id !== data.code.id && !confirmAndDiscardMetadataEdits()) {
        selectCodebookRowById(data.code.id);
        return;
      }
      selectCodebookRowById(id);
      loadCode(id, { pushHistory: true });
    });

    document.addEventListener("ace:view-code", (evt) => {
      const codeId = evt.detail && evt.detail.codeId;
      if (!codeId) return;
      if (codeId !== data.code.id && !confirmAndDiscardMetadataEdits()) {
        selectCodebookRowById(data.code.id);
        return;
      }
      selectCodebookRowById(codeId);
      loadCode(codeId, {
        pushHistory: evt.detail?.pushHistory !== false,
        viewTransition: evt.detail?.viewTransition !== false,
      });
    });
  })();

  window.ACE_RESIZE.initSidebar(
    document.getElementById("cv-resize-handle"),
    document.getElementById("code-view"),
  );

  renderForData(data);
  if (liveEl) {
    announce(ctxEl.textContent.replace(/\s+/g, " ").trim());
  }

  // --- Codebook keyboard navigation -------------------------------------
  // `/` focuses search; ↑/↓/Home/End on code rows move the roving tabindex;
  // Enter navigates; search handles ↓/↑/Esc.

  let previousFocusBeforeSearch = null;

  function visibleCodebookRows() {
    const treeEl = codebookTreeElement();
    if (!treeEl || !isVisible(treeEl)) return [];
    const all = Array.from(treeEl.querySelectorAll('.ace-ht-row[data-item-id]'));
    return all.filter((row) => {
      if (row.hidden || row.style.display === "none" || row.getAttribute("aria-hidden") === "true") {
        return false;
      }
      // The tree mounts only expanded, matching rows. Its visibility was checked above.
      return true;
    });
  }

  function moveCodebookCursor(targetRow) {
    if (!targetRow) return;
    window.AceHeadlessTreePreview?.getController?.()?.focusTreeItem(targetRow, { activate: false });
    targetRow.scrollIntoView({ block: "nearest" });
  }

  function selectCodebookRowById(codeId) {
    const row = sidebarCodeRows().find((candidate) => codeIdFromCodebookRow(candidate) === codeId);
    if (!row) return;
    moveCodebookCursor(row);
  }

  const navAbort = { ctl: null, generation: 0, codeId: null, pushHistory: false };
  let activeTransition = null;
  let previewTimer = null;
  let previewRequest = null;

  function stopOtherPreviews(codeId) {
    clearTimeout(previewTimer);
    if (previewRequest && previewRequest.id !== codeId) {
      previewRequest.controller.abort();
      if (dataCache.get(previewRequest.id) === previewRequest.promise) {
        dataCache.delete(previewRequest.id);
      }
      previewRequest = null;
    }
  }

  function showCodeLoading(loading) {
    const indicator = document.getElementById("cv-load-status");
    if (indicator) indicator.hidden = !loading;
  }

  async function loadCode(codeId, opts) {
    opts = opts || {};
    const pushHistory = opts.pushHistory !== false;
    const forceReload = opts.forceReload === true;
    if (!codeId) return { cancelled: false };
    if (!forceReload && navAbort.codeId === codeId) {
      // Share the load, but let the latest action (including Back) own history.
      navAbort.pushHistory = pushHistory;
      return { cancelled: false };
    }
    if (!forceReload && codeId !== data.code.id && !confirmAndDiscardMetadataEdits()) {
      return { cancelled: true };
    }
    stopOtherPreviews(forceReload ? null : codeId);
    activeTransition?.skipTransition?.();
    activeTransition = null;
    showCodeLoading(false);
    if (!forceReload && codeId === data.code.id) {
      navAbort.codeId = null;
      if (navAbort.ctl) navAbort.ctl.abort();
      navAbort.generation++;
      const currentUrl = `/code/${codeId}/view`;
      if (location.pathname !== currentUrl) {
        if (pushHistory) {
          history.pushState({ codeId }, "", currentUrl);
        } else {
          history.replaceState({ codeId }, "", currentUrl);
        }
      }
      return { cancelled: false };
    }
    if (navAbort.ctl) navAbort.ctl.abort();
    const controller = new AbortController();
    const generation = ++navAbort.generation;
    navAbort.ctl = controller;
    navAbort.codeId = codeId;
    navAbort.pushHistory = pushHistory;
    const loadingTimer = setTimeout(() => {
      if (isCurrent()) showCodeLoading(true);
    }, 180);
    const isCurrent = () => generation === navAbort.generation && !controller.signal.aborted;
    let json;
    try {
      const cached = dataCache.get(codeId);
      if (cached) {
        json = await cached;
        if (!isCurrent()) return { cancelled: false };
        if (json === null) {
          dataCache.delete(codeId);
        } else {
          _cacheTouch(codeId);
        }
      }
      if (!json) {
        const res = await fetch(`/api/code/${codeId}/view-data`,
                                { signal: controller.signal });
        if (!isCurrent()) return { cancelled: false };
        if (!res.ok) throw new Error(`status ${res.status}`);
        json = await res.json();
        if (!isCurrent()) return { cancelled: false };
        dataCache.set(codeId, Promise.resolve(json));
        _cacheEvictIfFull();
      }
    } catch (e) {
      if (!isCurrent() || (e && e.name === "AbortError")) return { cancelled: false };
      // Fallback: full navigate so something still works on fetch failure.
      window.location.href = `/code/${codeId}/view`;
      return { cancelled: false };
    } finally {
      clearTimeout(loadingTimer);
      if (isCurrent()) {
        if (!json) navAbort.codeId = null;
        showCodeLoading(false);
      }
    }
    if (!isCurrent()) return { cancelled: false };
    const commitNavigation = () => {
      if (!isCurrent()) return;
      const url = `/code/${codeId}/view`;
      const shouldPush = navAbort.pushHistory && location.pathname !== url;
      navAbort.codeId = null;
      renderForData(json);
      if (shouldPush) {
        history.pushState({ codeId }, "", url);
      } else {
        history.replaceState({ codeId }, "", url);
      }
    };
    const useViewTransition = opts.viewTransition !== false
      && !window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    if (useViewTransition && typeof document.startViewTransition === "function") {
      activeTransition = document.startViewTransition(commitNavigation);
    } else {
      commitNavigation();
    }
    return { cancelled: false };
  }

  const dataCache = new Map(); // codeId -> Promise<data | null>
  const DATA_CACHE_MAX = 8;
  dataCache.set(data.code.id, Promise.resolve(data));

  function _cacheTouch(codeId) {
    // Move to most-recent position by re-inserting. Map preserves insertion order
    // so the oldest entry is keys().next().value.
    if (dataCache.has(codeId)) {
      const v = dataCache.get(codeId);
      dataCache.delete(codeId);
      dataCache.set(codeId, v);
    }
  }

  function _cacheEvictIfFull() {
    while (dataCache.size > DATA_CACHE_MAX) {
      const oldest = dataCache.keys().next().value;
      dataCache.delete(oldest);
    }
  }

  function prefetch(codeId) {
    if (navAbort.codeId === codeId) return;
    stopOtherPreviews(navAbort.codeId || codeId);
    if (!codeId || codeId === data.code.id || navAbort.codeId) return;
    if (dataCache.has(codeId)) { _cacheTouch(codeId); return; }
    previewTimer = setTimeout(() => {
      if (dataCache.has(codeId) || navAbort.codeId || codeId === data.code.id) return;
      const controller = new AbortController();
      const promise = fetch(`/api/code/${codeId}/view-data`, { signal: controller.signal })
        .then((r) => r.ok ? r.json() : null)
        .catch(() => null)
        .then((json) => {
          if (previewRequest?.promise === promise) previewRequest = null;
          if (json === null && dataCache.get(codeId) === promise) dataCache.delete(codeId);
          return json;
        });
      previewRequest = { id: codeId, controller, promise };
      dataCache.set(codeId, promise);
      _cacheEvictIfFull();
    }, 100);
  }

  function requestAuditUndo(redo) {
    const currentCodeId = data?.code?.id || "";
    window.htmx?.ajax?.("POST", redo ? "/api/redo" : "/api/undo", {
      target: "#code-sidebar",
      swap: "none",
      values: {
        codebook_mode: "audit",
        current_code_id: currentCodeId,
      },
    });
  }

  document.addEventListener("ace:codebook-mutated", (evt) => {
    const detail = evt.detail || {};
    if (detail.mode !== "audit") return;
    const metadataEnvelope = (
      inFlightMetadataSave
      && detail.requestId
      && detail.requestId === inFlightMetadataSave.requestId
    ) ? inFlightMetadataSave : null;
    if (metadataEnvelope) metadataEnvelope.accepted = true;

    const affectedCodeIds = Array.isArray(detail.affectedCodeIds)
      ? detail.affectedCodeIds.filter(Boolean)
      : [];
    if (detail.folderListChanged === true) {
      dataCache.clear();
    } else if (affectedCodeIds.length > 0) {
      affectedCodeIds.forEach((codeId) => dataCache.delete(codeId));
    } else {
      dataCache.clear();
    }

    if (detail.fallbackCodeId) {
      loadCode(detail.fallbackCodeId, { pushHistory: false, viewTransition: false });
      return;
    }

    const currentCodeId = data && data.code ? data.code.id : null;
    const hasExplicitAuditReload = Object.prototype.hasOwnProperty.call(detail, "auditReload");
    const currentWasDeleted =
      !!currentCodeId
      && (
        detail.operation === "delete"
        || (
          detail.auditReload === false
          && detail.folderListChanged === true
          && !detail.fallbackCodeId
        )
      )
      && affectedCodeIds.includes(currentCodeId);
    if (currentWasDeleted) {
      dataCache.delete(currentCodeId);
      window.location.href = "/code";
      return;
    }
    const shouldReloadCurrent =
      !!currentCodeId
      && (
        detail.auditReload === true
        || (
          !hasExplicitAuditReload
          && detail.operation !== "delete"
          && affectedCodeIds.includes(currentCodeId)
        )
      );
    // A newly inserted sidebar can already be interactive before the
    // mutation settles. Never replace a newer navigation with that refresh.
    if (shouldReloadCurrent && (!navAbort.codeId || navAbort.codeId === currentCodeId)) {
      preserveDirtyMetadataDraftForReload();
      dataCache.delete(currentCodeId);
      const reload = loadCode(currentCodeId, {
        pushHistory: false,
        viewTransition: false,
        forceReload: true,
      });
      if (metadataEnvelope) {
        reload.finally(() => finishMetadataSave(metadataEnvelope.requestId, true));
      }
      return;
    }

    if (metadataEnvelope) finishMetadataSave(metadataEnvelope.requestId, true);
  });

  document.addEventListener("click", (evt) => {
    const undoButton = evt.target?.closest?.(".ace-statusbar-undo[data-ace-undo-affordance]");
    if (!undoButton) return;
    claim(evt);
    requestAuditUndo(false);
  }, true);

  // Document-level `/` → focus codebook search.
  // Registered at capture phase, matching the existing code_view.js convention.
  document.addEventListener("keydown", (evt) => {
    if (auditDialogOpen()) return;
    if (evt.target.closest?.(".ace-context-menu, .ace-colour-popover")) return;
    if (evt.target.closest?.("#cv-resize-handle") &&
        !evt.altKey && !evt.ctrlKey && !evt.metaKey && !evt.shiftKey &&
        ["ArrowLeft", "ArrowRight", "Home", "End"].includes(evt.key)) return;
    if (evt.key === "/") {
      if (evt.ctrlKey || evt.metaKey || evt.altKey) return;
      if (isEditableElement(document.activeElement)) return;
      const codeSearchInput = document.getElementById("code-search-input");
      if (codeSearchInput && isVisible(codeSearchInput)) {
        claim(evt);
        previousFocusBeforeSearch =
          document.activeElement && document.activeElement.isConnected
            ? document.activeElement
            : null;
        codeSearchInput.focus();
        codeSearchInput.select();
        return;
      }
      const cvSearch = document.getElementById("cv-search");
      if (!cvSearch || !isVisible(cvSearch) || codeViewMode !== "review") return;
      claim(evt);
      cvSearch.focus();
      cvSearch.select();
      return;
    }

    // ? → open cheat sheet
    if (evt.key === "?"
        && !evt.ctrlKey && !evt.metaKey && !evt.altKey) {
      // evt.shiftKey is TRUE for "?" on US layouts — don't reject it
      if (isEditableElement(document.activeElement)) return;
      claim(evt);
      openCheatSheet(document.activeElement);
      return;
    }

    // Shift+← / Shift+→ → move tracks cursor (works from any zone)
    if (evt.shiftKey && !evt.ctrlKey && !evt.metaKey && !evt.altKey
        && (evt.key === "ArrowLeft" || evt.key === "ArrowRight")) {
      if (isEditableElement(document.activeElement)) return;
      if (!isVisible(tracksEl)) return;
      const rows = trackRowEls();
      if (rows.length === 0) return;
      const dir = (evt.key === "ArrowRight") ? 1 : -1;
      const base = tracksCursorIdx >= 0 ? tracksCursorIdx : 0;
      const target = Math.max(0, Math.min(rows.length - 1, base + dir));
      evt.preventDefault();
      moveFocus(target, { announce: false });
      return;
    }

    // ← / → → move between columns: codebook → tracks → excerpts (no wrap).
    // Skipped inside form controls so plain ←/→ remains text-cursor movement.
    // Entering excerpts triggers a full reset (clears pinned tracks, search
    // filter, selected excerpt, cursor returns to row 0).
    if (!evt.shiftKey && !evt.ctrlKey && !evt.metaKey && !evt.altKey
        && (evt.key === "ArrowLeft" || evt.key === "ArrowRight")) {
      if (isEditableElement(document.activeElement)) return;
      const zone = currentZone();
      const ZONES_LR = activeZoneOrder();
      const idx = ZONES_LR.indexOf(zone);
      if (idx < 0) {
        // Fresh page entry — no zone has focus yet. Treat the arrow as the
        // entry direction: ← lands in the codebook (leftmost), → lands in
        // the tracks list (natural starting point for browsing sources).
        if (ZONES_LR.length === 0) return;
        claim(evt);
        focusZone(evt.key === "ArrowLeft" ? ZONES_LR[0] : (ZONES_LR.includes("tracks") ? "tracks" : ZONES_LR[0]));
        return;
      }
      const nextIdx = idx + (evt.key === "ArrowRight" ? 1 : -1);
      if (nextIdx < 0 || nextIdx >= ZONES_LR.length) return;
      claim(evt);
      if (ZONES_LR[nextIdx] === "excerpts") {
        // Full reset on entry: matches Clear-button behaviour plus clearing
        // the search filter. The tracksCursorIdx + tabindex reset is critical
        // — without it updateUI()'s context bar still filters by the cursor
        // (see the `selectedSources.size === 0 && tracksCursorIdx < 0` branch).
        selectedSources.clear();
        selectedExcerpt = null;
        anchorIdx = null;
        tracksCursorIdx = -1;
        setRovingTabindex(trackRowEls(), -1);
        filterText = "";
        const cvSearch = document.getElementById("cv-search");
        if (cvSearch) cvSearch.value = "";
        rememberedCursor.excerpts = null;
        updateUI({ announce: false });
      }
      focusZone(ZONES_LR[nextIdx]);
      return;
    }

    // V → exit back to coding. stopImmediatePropagation (via claim) is required
    // because bridge.js has its own V handler at document level
    // that navigates to /code/<id>/view; without claim it would re-enter this
    // page instead of exiting.
    if ((evt.key === "v" || evt.key === "V")
        && !evt.ctrlKey && !evt.metaKey && !evt.altKey && !evt.shiftKey) {
      if (isEditableElement(document.activeElement)) return;
      claim(evt);
      if (!confirmDiscardMetadataEdits()) return;
      window.location.href = "/code";
      return;
    }

    // Z / Shift+Z — audit-safe undo / redo. Editable fields keep native undo.
    if ((evt.key === "z" || evt.key === "Z")
        && !evt.ctrlKey && !evt.metaKey && !evt.altKey) {
      if (isEditableElement(document.activeElement)) return;
      claim(evt);
      requestAuditUndo(evt.shiftKey);
      return;
    }

    // q, x → reserved on this page (explicit no-op)
    if ((evt.key === "q" || evt.key === "Q"
         || evt.key === "x" || evt.key === "X")
        && !evt.ctrlKey && !evt.metaKey && !evt.altKey && !evt.shiftKey) {
      if (isEditableElement(document.activeElement)) return;
      evt.preventDefault();
      return;
    }

    // T6: ↓ from body focus → enter tracks. Zone handlers own ↓ when focus is
    // already inside a zone, so we only act when currentZone() is null.
    if (evt.key === "ArrowDown"
        && !evt.ctrlKey && !evt.metaKey && !evt.altKey && !evt.shiftKey) {
      if (isEditableElement(document.activeElement)) return;
      if (currentZone() !== null) return;
      if (!isVisible(tracksEl)) return;
      evt.preventDefault();
      focusTracksZone();
      return;
    }
  }, true); // capture phase — matches existing code_view.js convention

  // Keydown on the code tree is owned by the shared codebook controller.
  document.addEventListener("focusin", (evt) => {
    const codeId = codeIdFromCodebookRow(codebookCodeRowFromTarget(evt.target));
    if (codeId) prefetch(codeId);
  }, true);

  // The shared tree handles non-empty filters. Preserve audit's focus return
  // for whitespace-only input, which the tree treats as an empty filter.
  document.addEventListener("keydown", (evt) => {
    const input = evt.target;
    if (input.id !== "code-search-input" || evt.key !== "Escape" ||
        !input.value.length || input.value.trim()) return;
    claim(evt);
    input.value = "";
    input.dispatchEvent(new Event("input", { bubbles: true }));
    if (previousFocusBeforeSearch?.isConnected) {
      previousFocusBeforeSearch.focus();
    } else {
      input.blur();
    }
    previousFocusBeforeSearch = null;
  }, true);

  // --- Zone focus helpers (used by ←/→ zone-shift) ---------------------

  function currentZone() {
    const a = document.activeElement;
    if (!a || a === document.body || a === document.documentElement) return null;
    if (a.classList && a.classList.contains("cv-back")) return "back";
    if (a.id === "code-search-input" && isVisible(a)) return "codebook"; // search is "in" codebook
    if (a.closest && a.closest("#cv-code-editor") && isVisible(editPanelEl)) return "editor";
    if (a.closest && a.closest("#cv-tracks") && isVisible(tracksEl)) return "tracks";
    if (a.closest && a.closest("#cv-table") && isVisible(tableEl)) return "excerpts";
    const sidebar = document.getElementById("code-sidebar");
    if (a.closest && a.closest("#code-sidebar") && isVisible(sidebar)) return "codebook";
    return null;
  }

  function activeZoneOrder() {
    const zones = [];
    const sidebar = document.getElementById("code-sidebar");
    if (isVisible(sidebar) && visibleCodebookRows().length > 0) zones.push("codebook");
    if (isVisible(editPanelEl)) zones.push("editor");
    else if (isVisible(tracksEl) && trackRowEls().length > 0) zones.push("tracks");
    if (isVisible(tableEl) && excerptRows().length > 0) zones.push("excerpts");
    return zones;
  }

  function focusTracksZone() {
    if (!isVisible(tracksEl)) return;
    const rows = trackRowEls();
    if (rows.length === 0) return;
    let targetIdx = 0;
    if (rememberedCursor.tracks != null && rememberedCursor.tracks < rows.length) {
      targetIdx = rememberedCursor.tracks;
    } else if (tracksCursorIdx >= 0 && tracksCursorIdx < rows.length) {
      targetIdx = tracksCursorIdx;
    }
    // moveFocus sets tabindex, focuses, scrolls, updates tracksCursorIdx, and
    // calls updateUI. Use silent mode — Tab doesn't need to announce.
    moveFocus(targetIdx, { announce: false });
  }

  function focusExcerptsZone() {
    if (!isVisible(tableEl)) return;
    const rows = excerptRows();
    if (rows.length === 0) return;
    let target = null;
    if (rememberedCursor.excerpts != null) {
      target = tableEl.querySelector(
        `.cv-row[data-ann-id="${CSS.escape(rememberedCursor.excerpts)}"]`,
      );
    }
    if (!target) target = rows[0];
    moveExcerptsCursor(rows.indexOf(target));
  }

  function focusCodebookZone() {
    const sidebar = document.getElementById("code-sidebar");
    if (!isVisible(sidebar)) return;
    const rows = visibleCodebookRows();
    if (rows.length === 0) return;
    // The shared tree owns the roving cursor; fall back to the viewed code.
    const active = window.AceHeadlessTreePreview?.getController?.()?.getActiveTreeItem();
    const target = rows.includes(active) ? active
      : rows.find((r) => r.tabIndex === 0)
      || rows.find((r) => r.getAttribute("aria-current") === "page")
      || rows[0];
    moveCodebookCursor(target);
    updateUI({ announce: false });
  }

  function focusEditorZone() {
    if (!isVisible(editPanelEl)) return;
    const target = editPanelEl.querySelector(
      "input, select, textarea, button, [tabindex]:not([tabindex='-1'])",
    );
    if (target) target.focus({ preventScroll: true });
  }

  function focusBackLink() {
    const back = document.querySelector(".cv-back");
    if (back) {
      back.focus();
      back.scrollIntoView({ block: "nearest" });
    }
    updateUI({ announce: false });
  }

  function focusZone(name) {
    if (name === "tracks")   return focusTracksZone();
    if (name === "excerpts") return focusExcerptsZone();
    if (name === "codebook") return focusCodebookZone();
    if (name === "editor")   return focusEditorZone();
    if (name === "back")     return focusBackLink();
  }

  // focusout listener to save remembered cursors (capture phase)
  document.addEventListener("focusout", (evt) => {
    const a = evt.target;
    if (!a || !a.classList) return;
    if (a.classList.contains("cv-track-row")) {
      const idx = trackRowEls().indexOf(a);
      if (idx >= 0) rememberedCursor.tracks = idx;
    } else if (a.classList.contains("cv-row")) {
      if (a.dataset.annId) rememberedCursor.excerpts = a.dataset.annId;
    }
    // back link has no remembered state — not a roving zone
  }, true); // capture phase

  // --- Back/forward navigation ---
  window.addEventListener("popstate", () => {
    const m = location.pathname.match(/^\/code\/([^/]+)\/view\/?$/);
    if (m) {
      loadCode(m[1], { pushHistory: false }).then((result) => {
        if (result?.cancelled) {
          history.replaceState({ codeId: data.code.id }, "", `/code/${data.code.id}/view`);
        }
      });
    }
  });

  // --- Cheat sheet dialog close + focus restoration ---

  const cheatDlg = document.getElementById("cv-cheatsheet-dialog");
  const cheatCloseBtn = document.getElementById("cv-cheatsheet-close-btn");
  const cheatOpenBtn = document.getElementById("cv-shortcuts-button");
  function openCheatSheet(opener) {
    if (!cheatDlg || typeof cheatDlg.showModal !== "function" || cheatDlg.open) return;
    cheatDlg.__opener = opener;
    cheatDlg.showModal();
  }
  if (cheatOpenBtn) {
    cheatOpenBtn.addEventListener("click", () => openCheatSheet(cheatOpenBtn));
  }
  if (cheatCloseBtn && cheatDlg) {
    cheatCloseBtn.addEventListener("click", () => cheatDlg.close());
  }
  if (cheatDlg) {
    cheatDlg.addEventListener("close", () => {
      const opener = cheatDlg.__opener;
      if (opener && opener.isConnected && typeof opener.focus === "function") {
        opener.focus();
      }
      cheatDlg.__opener = null;
    });
  }
})();
