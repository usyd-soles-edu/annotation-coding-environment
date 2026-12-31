import {
  createOnDropHandler,
  createTree,
  dragAndDropFeature,
  hotkeysCoreFeature,
  keyboardDragAndDropFeature,
  renamingFeature,
  syncDataLoaderFeature,
} from "@headless-tree/core";

(function () {
  "use strict";

  const ROOT_ID = "root";
  let tree = null;
  let items = {};
  let renderQueued = false;
  let renderedShortcuts = [];
  let reuseRows = false;
  let focusRenderQueued = false;
  let renderedFocusedId = "";
  let renderedParentById = new Map();
  let dragRenderQueued = false;
  let dropLog = [];
  let mountedElement = null;
  let changedDropScopes = null;
  let lastAssistiveDragName = "";
  let suppressNextRefocus = false;
  let searchRaw = "";
  let searchText = "";
  let chordHighlightActive = false;
  let reportedChordPrefix = "";
  let reportedChordMatches = null;
  let chordHintShown = false;
  let codeCueIds = new Set();
  let cutItemId = null;
  let pendingSidebarState = null;
  let pendingWrappedFolderId = null;
  let initGeneration = 0;
  let initializedGeneration = 0;
  let nextReorderRequestId = 0;
  const pendingReorders = new Map();
  const reorderScopes = new Map();
  let reorderResolutionVersion = 0;
  let refreshedTreeData = null;
  let deferredTreeData = null;
  let rebuildAfterRename = false;
  const queuedKeyboardReorders = [];
  let activeKeyboardReorderId = null;
  let reorderFailureVisible = false;
  let nextCreateRequestId = 0;
  const pendingCreates = new Set();
  let createFailureVisible = false;
  let nextFeedbackRequestId = 0;
  const pendingFeedbackRequests = new Map();
  let visibleMutationError = "";
  const RESERVED_SINGLE_KEYS = new Set(["q", "x", "z", "n", "v"]);
  const SINGLE_KEY_LABELS = Array.from("1234567890abcdefghijklmnopqrstuvwxyz")
    .filter(function (label) { return !RESERVED_SINGLE_KEYS.has(label); });
  const MODE_POLICIES = Object.freeze({
    coding: Object.freeze({
      enterOnCode: "apply",
      enterOnFolder: "toggle",
      spaceOnCode: "none",
      autoViewOnFocus: false,
      editingDisabled: false,
    }),
    audit: Object.freeze({
      enterOnCode: "rename",
      enterOnFolder: "toggle",
      spaceOnCode: "view",
      autoViewOnFocus: true,
      editingDisabled: false,
    }),
    readonly: Object.freeze({
      enterOnCode: "view",
      enterOnFolder: "toggle",
      spaceOnCode: "view",
      autoViewOnFocus: false,
      editingDisabled: true,
    }),
  });

  function clearCodebookActiveState() {
    const active = document.activeElement;
    if (active?.closest?.("#ace-headless-tree-mount .ace-ht-row")) active.blur();
    if (document.body?.dataset?.activeZone === "codebook") {
      document.body.dataset.activeZone = "source";
    }
  }

  function clearCodebookActiveStateAfterFrame() {
    clearCodebookActiveState();
    requestAnimationFrame(function () {
      clearCodebookActiveState();
      requestAnimationFrame(clearCodebookActiveState);
    });
    setTimeout(clearCodebookActiveState, 0);
    setTimeout(clearCodebookActiveState, 50);
  }

  function itemData(id) {
    return items[id];
  }

  function childrenOf(id) {
    return itemData(id)?.children ?? [];
  }

  function snapshotChildrenByParent() {
    const snapshot = {};
    Object.entries(items).forEach(function ([id, item]) {
      if (Array.isArray(item.children)) snapshot[id] = [...item.children];
    });
    return snapshot;
  }

  function restoreChildrenByParent(snapshot) {
    if (!snapshot) return;
    Object.entries(snapshot).forEach(function ([id, children]) {
      if (items[id]) items[id].children = [...children];
    });
    tree?.rebuildTree?.();
    scheduleRender();
  }

  function findParentId(itemId) {
    for (const [id, item] of Object.entries(items)) {
      if ((item.children || []).includes(itemId)) return id;
    }
    return null;
  }

  function folderIds() {
    return Object.values(items)
      .filter((item) => item.kind === "folder" && item.id !== ROOT_ID)
      .map((item) => item.id);
  }

  function folderOptions() {
    const options = [];
    function visit(parentId) {
      for (const id of childrenOf(parentId)) {
        const folder = itemData(id);
        if (folder?.kind !== "folder") continue;
        options.push({ id, name: folder.name || "(folder)" });
        visit(id);
      }
    }
    visit(ROOT_ID);
    return options;
  }

  function itemLabel(id) {
    return itemData(id)?.name || "";
  }

  function reconcileCutItem(serverItems) {
    if (cutItemId && !serverItems[cutItemId]) {
      controller.setCutItemId(null);
      window._setStatus?.("Cut cleared (item removed)", "ok");
    }
  }

  function keyLabel(index) {
    return SINGLE_KEY_LABELS[index] || "";
  }

  function visibleTreeItems() {
    const current = tree.getItems();
    if (!searchText || chordHighlightActive) return current;
    const matches = new Map();
    function matchesSearch(id) {
      if (matches.has(id)) return matches.get(id);
      const item = itemData(id);
      const match = !!item && ((item.name || "").toLowerCase().includes(searchText)
        || childrenOf(id).some(matchesSearch));
      matches.set(id, match);
      return match;
    }
    return current.filter(item => matchesSearch(item.getId()));
  }

  function folderAboveItem(visible, index) {
    if (index <= 0) return null;
    const above = visible[index - 1];
    if (above.getItemData().kind === "folder") return above;
    const parentId = findParentId(above.getId());
    return parentId && parentId !== ROOT_ID ? tree.getItemInstance(parentId) : null;
  }

  function moveIntoFolder(item, folder) {
    if (findParentId(item.getId()) === folder.getId()) {
      window.aceAnnounce?.("Already in that folder.");
      return;
    }
    controller.moveItemToParent(item.getId(), folder.getId());
  }

  function visibleCodeItems() {
    return visibleTreeItems().filter(function (item) {
      return item.getItemData().kind === "code";
    });
  }

  function lookupSingleKey(key) {
    const position = SINGLE_KEY_LABELS.indexOf(key.toLowerCase());
    if (position < 0 || codeApplicationDisabled() || !tree ||
        initializedGeneration !== initGeneration ||
        mountedElement !== document.getElementById("ace-headless-tree-mount")) return null;
    // Use the same ranking that painted the keycaps. During a queued
    // redraw, resolve against the new state instead of the old labels.
    const codes = renderQueued
      ? visibleCodeItems().filter(item => !item.getItemData().chord).map(item => item.getId())
      : renderedShortcuts;
    return { codeId: codes[position] || null, availableCount: codes.length };
  }

  function lookupChord(chord) {
    if (codeApplicationDisabled() || !tree ||
        initializedGeneration !== initGeneration ||
        mountedElement !== document.getElementById("ace-headless-tree-mount")) return null;
    const match = Object.entries(items).find(function ([, data]) {
      return data.kind === "code" && data.chord === chord;
    });
    return match?.[0] || null;
  }

  function firstVisibleCodeItem() {
    return visibleCodeItems()[0] || null;
  }

  function normalisedName(name) {
    return (name || "").trim().toLowerCase();
  }

  function findDuplicateName(kind, name) {
    const target = normalisedName(name);
    if (!target) return null;
    return Object.values(items).find(function (item) {
      return item.kind === kind && normalisedName(item.name) === target;
    }) || null;
  }

  function parentMap() {
    const parents = new Map();
    Object.entries(items).forEach(function ([parentId, item]) {
      for (const childId of item.children || []) parents.set(childId, parentId);
    });
    return parents;
  }

  function pathNamesFor(id, parents) {
    const names = [];
    let current = id;
    const seen = new Set();
    while (current && current !== ROOT_ID && !seen.has(current)) {
      seen.add(current);
      const item = itemData(current);
      if (!item) break;
      names.push(item.name || "");
      current = parents.get(current);
    }
    return names.reverse().filter(Boolean);
  }

  function ancestorIdsFor(id, parents) {
    const ancestors = [];
    let current = parents.get(id);
    const seen = new Set();
    while (current && current !== ROOT_ID && !seen.has(current)) {
      seen.add(current);
      ancestors.push(current);
      current = parents.get(current);
    }
    return new Set(ancestors);
  }

  function activeDragTarget() {
    return tree?.getDragTarget?.() || null;
  }

  function dropReceiverFolderId() {
    const target = activeDragTarget();
    const targetId = target?.item?.getId?.();
    if (!targetId || targetId === ROOT_ID) return "";
    return target.item.getItemData?.()?.kind === "folder" ? targetId : "";
  }

  function nativeDragPayload(draggedItems) {
    return {
      format: "text/plain",
      data: draggedItems.map(function (item) {
        return item.getItemName?.() || "";
      }).filter(Boolean).join("\n"),
      dropEffect: "move",
      effectAllowed: "move",
    };
  }

  function dragTargetText(target) {
    if (!target) return "Choose a destination.";
    const targetName = target.item.getId() === ROOT_ID
      ? "the top level"
      : target.item.getItemName();
    if (!("insertionIndex" in target)) return `inside ${targetName}`;
    return `at position ${target.insertionIndex + 1} in ${targetName}`;
  }

  function updateDndAnnouncement() {
    const announcer = document.getElementById("ace-headless-tree-dnd-live");
    if (!announcer || !tree) return;

    const state = tree.getState?.() || {};
    const assistiveState = state.assistiveDndState || 0;
    const draggedItems = state.dnd?.draggedItems || [];
    if (draggedItems.length) {
      lastAssistiveDragName = draggedItems
        .map(function (item) { return item.getItemName?.() || item.getId?.() || "item"; })
        .join(", ");
    }
    const name = lastAssistiveDragName || "item";
    const target = activeDragTarget();
    const targetText = dragTargetText(target);
    const canDropTarget = target && canDrop(draggedItems, target);

    if (assistiveState === 1) {
      announcer.textContent = `Moving ${name}. Use arrow keys to choose a position, Enter to move, Escape to cancel.`;
    } else if (assistiveState === 2) {
      const prefix = canDropTarget === false ? "Cannot drop there. " : "";
      announcer.textContent = `${prefix}Moving ${name} ${targetText}. Enter to move, Escape to cancel.`;
    } else if (assistiveState === 3) {
      announcer.textContent = `Moved ${name}.`;
    } else if (assistiveState === 4) {
      announcer.textContent = "Move cancelled.";
    } else if (!lastAssistiveDragName) {
      announcer.textContent = "";
    }
  }

  function announceKeyboardDragCancel(event) {
    if (event.key !== "Escape" || !tree?.getState?.().dnd) return;
    const announcer = document.getElementById("ace-headless-tree-dnd-live");
    if (announcer) announcer.textContent = "Move cancelled.";
  }

  async function persistDrop(id, previousParent, nextParent, order, restoreSnapshot) {
    if (denyCodebookEditing()) {
      restoreChildrenByParent(restoreSnapshot);
      return;
    }
    const saveGeneration = initGeneration;
    reorderFailureVisible = false;
    createFailureVisible = false;
    setStatus(mutationStatusText());
    try {
      if (previousParent === nextParent) {
        await htmxDragSwap("POST", "/api/codes/reorder-in-scope", {
          code_ids: JSON.stringify(order),
          parent_id: formParentId(nextParent),
          current_index: currentIndex(),
        });
      } else {
        await htmxDragSwap("PUT", `/api/codes/${id}/parent`, {
          parent_id: formParentId(nextParent),
          target_order_ids: JSON.stringify(order),
          current_index: currentIndex(),
        });
      }
      if (isCodingMode()) void refreshSavedTree(++reorderResolutionVersion);
    } catch (error) {
      reorderFailureVisible = true;
      if (saveGeneration === initGeneration) restoreChildrenByParent(restoreSnapshot);
      window.__aceHeadlessTreePreviewError = String(error && error.message || error);
      throw error;
    }
  }

  function scheduleRender(reason) {
    const canReuse = reason === "filter" || reason === "toggle";
    if (renderQueued) {
      reuseRows = reuseRows && canReuse;
      return;
    }
    reuseRows = canReuse;
    renderQueued = true;
    queueMicrotask(function () {
      renderQueued = false;
      renderTree(reuseRows);
    });
  }

  function scheduleFocusRender() {
    if (focusRenderQueued || renderQueued) return;
    focusRenderQueued = true;
    queueMicrotask(function () {
      focusRenderQueued = false;
      if (renderQueued || !tree || !mountedElement?.isConnected) return;
      const nextId = tree.getFocusedItem?.()?.getId?.() || "";
      if (nextId === renderedFocusedId) return;

      const previousRow = rowByItemId(renderedFocusedId);
      const nextRow = rowByItemId(nextId);
      if (previousRow) previousRow.tabIndex = -1;
      if (nextRow) nextRow.tabIndex = 0;

      const previousAncestors = ancestorIdsFor(renderedFocusedId, renderedParentById);
      const nextAncestors = ancestorIdsFor(nextId, renderedParentById);
      for (const id of previousAncestors) {
        if (!nextAncestors.has(id)) rowByItemId(id)?.classList.remove("ace-ht-row--path-parent");
      }
      for (const id of nextAncestors) {
        rowByItemId(id)?.classList.add("ace-ht-row--path-parent");
      }
      renderedFocusedId = nextId;

      const active = document.activeElement;
      if (!tree.getRenamingItem?.() && nextRow &&
          (!active || active === document.body || mountedElement.contains(active))) {
        nextRow.focus({ preventScroll: true });
      }
    });
  }

  function setStatus(text) {
    const el = document.querySelector("[data-headless-tree-status]");
    if (el) el.textContent = text;
  }

  function mutationStatusText() {
    if (pendingReorders.size || dragSavePending) return "Saving";
    if (pendingCreates.size) return "Creating";
    if (reorderFailureVisible) return "Move failed";
    if (createFailureVisible) return "Create failed";
    return "";
  }

  function hasOobError(responseText) {
    if (!responseText?.includes("ace-statusbar-event--err")) return false;
    const template = document.createElement("template");
    template.innerHTML = responseText;
    return !!template.content.querySelector("#ace-statusbar-event.ace-statusbar-event--err");
  }

  function setScopeOrder(parentId, desired) {
    const parent = items[parentId];
    if (!parent) return false;
    const current = parent.children || [];
    const available = new Set(current);
    const next = desired.filter(function (id) { return available.has(id); });
    const included = new Set(next);
    current.forEach(function (id) {
      if (!included.has(id)) next.push(id);
    });
    if (next.every(function (id, index) { return id === current[index]; })) return false;
    parent.children = next;
    return true;
  }

  function latestPendingOrder(scope) {
    const pendingIds = [...scope.pending];
    return pendingReorders.get(pendingIds[pendingIds.length - 1])?.order;
  }

  function reconcileFetchedReorders(fetchStartedVersion) {
    if (refreshedTreeData?.version > fetchStartedVersion &&
        refreshedTreeData.generation === initGeneration) {
      applyAuthoritativeTreeData(refreshedTreeData.items);
    }
  }

  function applyAuthoritativeTreeData(serverItems) {
    let changed = false;
    Object.entries(items).forEach(function ([id, item]) {
      const saved = serverItems[id];
      if (!saved) return;
      if (Array.isArray(item.children) && Array.isArray(saved.children)) {
        const next = saved.children.filter(function (childId) { return !!items[childId]; });
        if (next.length !== item.children.length ||
            next.some(function (childId, index) { return childId !== item.children[index]; })) {
          item.children = next;
          changed = true;
        }
      }
      if (item.kind === "code" && item.chord !== (saved.chord || null)) {
        item.chord = saved.chord || null;
        changed = true;
      }
    });
    return changed;
  }

  async function refreshSavedTree(version) {
    const sidebarGeneration = initGeneration;
    try {
      const response = await fetch("/api/codes/tree", { headers: { Accept: "application/json" } });
      if (!response.ok) throw new Error(`status ${response.status}`);
      const payload = await response.json();
      if (version !== reorderResolutionVersion || sidebarGeneration !== initGeneration ||
          pendingReorders.size) return;
      reconcileCutItem(payload.items || {});
      refreshedTreeData = { version, generation: sidebarGeneration, items: payload.items || {} };
      // Completing or cancelling a rename will apply and render this result.
      if (tree?.getRenamingItem?.()) {
        deferredTreeData = refreshedTreeData;
        return;
      }
      if (initializedGeneration !== initGeneration) return;
      if (applyAuthoritativeTreeData(refreshedTreeData.items)) tree.rebuildTree();
      scheduleRender();
    } catch (error) {
      setStatus("Codebook refresh failed");
      window.__aceHeadlessTreePreviewError = String(error?.message || error);
    }
  }

  function sendNextKeyboardReorder() {
    if (activeKeyboardReorderId) return;
    if (document.body.dataset.aceNavigating === "1") {
      // Navigation deliberately skips codebook mutations. Keep this request
      // queued until the navigation guard is removed.
      setTimeout(sendNextKeyboardReorder, 50);
      return;
    }
    const requestId = queuedKeyboardReorders.shift();
    if (!requestId) return;
    const request = pendingReorders.get(requestId);
    if (!request) return sendNextKeyboardReorder();
    activeKeyboardReorderId = requestId;
    htmxSwap("POST", "/api/codes/reorder-in-scope", {
      code_ids: JSON.stringify(request.order),
      parent_id: formParentId(request.parentId),
      current_index: currentIndex(),
      _ace_reorder_request_id: requestId,
    }, document.head).catch(function (error) {
      settleKeyboardReorder(requestId, false, error);
    });
  }

  function settleKeyboardReorder(requestId, successful, error) {
    const request = pendingReorders.get(requestId);
    if (!request) return;
    pendingReorders.delete(requestId);
    const scope = reorderScopes.get(request.parentId);
    if (!scope) return;
    scope.pending.delete(requestId);
    if (successful) {
      scope.confirmed = request.order;
      if (!pendingReorders.size) reorderFailureVisible = false;
    } else {
      reorderFailureVisible = true;
      window.__aceHeadlessTreePreviewError = String(error?.message || error || "Save failed");
    }
    ++reorderResolutionVersion;
    const displayOrder = latestPendingOrder(scope) || scope.confirmed;
    const active = document.activeElement;
    const keepReorderFocus = active?.matches?.(
      "#ace-headless-tree-mount .ace-ht-row[data-item-id]",
    ) && itemIdFromElement(active) === request.itemId;
    if (request.initGeneration === initGeneration &&
        setScopeOrder(request.parentId, displayOrder) && tree) {
      // Keep an in-progress rename input mounted. The authoritative refresh
      // below defers its render until renaming is completed or cancelled.
      if (tree.getRenamingItem?.()) {
        rebuildAfterRename = true;
      } else {
        tree.rebuildTree();
        if (keepReorderFocus) focusItemById(request.itemId);
        scheduleRender();
      }
    }
    if (!scope.pending.size) {
      reorderScopes.delete(request.parentId);
    }
    setStatus(mutationStatusText());
    if (activeKeyboardReorderId === requestId) {
      activeKeyboardReorderId = null;
      // HTMX finishes its request bookkeeping after htmx:afterRequest.
      setTimeout(sendNextKeyboardReorder, 0);
    }
    if (!pendingReorders.size) void refreshSavedTree(reorderResolutionVersion);
  }

  document.addEventListener("htmx:afterRequest", function (event) {
    const detail = event.detail;
    const requestId = detail?.requestConfig?.parameters?._ace_reorder_request_id;
    if (!requestId) return;
    const failedStatus = hasOobError(detail.xhr?.responseText);
    settleKeyboardReorder(
      String(requestId), detail.successful && !failedStatus,
      detail.xhr?.status ? `HTTP ${detail.xhr.status}` : "Request failed"
    );
  });

  function finishCreateRequest(requestId, failed, error) {
    if (!pendingCreates.delete(requestId)) return;
    createFailureVisible = failed;
    if (failed) {
      window.__aceHeadlessTreePreviewError = String(error?.message || error || "Create failed");
    }
    setStatus(mutationStatusText());
  }

  document.addEventListener("htmx:afterRequest", function (event) {
    const detail = event.detail;
    const requestId = detail?.requestConfig?.parameters?._ace_create_request_id;
    if (!requestId) return;
    finishCreateRequest(
      String(requestId),
      !detail.successful || hasOobError(detail.xhr?.responseText),
      detail.xhr?.status ? `HTTP ${detail.xhr.status}` : "Request failed"
    );
  });

  document.addEventListener("htmx:afterRequest", function (event) {
    const detail = event.detail;
    const requestId = detail?.requestConfig?.parameters?._ace_mutation_feedback_id;
    const errorMessage = pendingFeedbackRequests.get(String(requestId));
    if (!errorMessage) return;
    pendingFeedbackRequests.delete(String(requestId));
    if (!detail.successful) {
      const status = detail.xhr?.status || 0;
      if (status === 0 || status >= 500) showMutationError(errorMessage);
      else if (visibleMutationError === errorMessage) visibleMutationError = "";
    } else if (!hasOobError(detail.xhr?.responseText)) {
      clearMutationError(errorMessage);
    }
  });

  function showMutationError(message) {
    visibleMutationError = message;
    window._setStatus?.(message, "err");
  }

  function clearMutationError(message) {
    if (visibleMutationError !== message) return;
    visibleMutationError = "";
    if (document.getElementById("ace-statusbar-event")?.textContent === message) {
      window._setStatus?.("", "ok");
    }
  }

  function mutationWithFeedback(method, url, values, errorMessage, send = htmxSwap) {
    const requestId = String(++nextFeedbackRequestId);
    pendingFeedbackRequests.set(requestId, errorMessage);
    return send(method, url, {
      ...values,
      _ace_mutation_feedback_id: requestId,
    }).catch(function () {
      if (!pendingFeedbackRequests.delete(requestId)) return;
      showMutationError(errorMessage);
    });
  }

  function maybeShowChordHint() {
    if (chordHintShown || !isCodingMode() || !document.getElementById("text-panel")) return;
    if (!Object.values(items).some((item) => item.kind === "code" && item.chord)) return;
    if (typeof window._setStatus !== "function") return;
    chordHintShown = true;
    try {
      if (localStorage.getItem("ace-chord-hint-seen") === "1") return;
      localStorage.setItem("ace-chord-hint-seen", "1");
    } catch (_) {}
    window._setStatus("Codes after 31 use ; then the two letters shown on the code chip.", "ok-sticky");
  }

  function currentIndex() {
    return window.__aceCurrentIndex || 0;
  }

  function currentCodebookMode() {
    const mount = document.getElementById("ace-headless-tree-mount");
    const mode = mount?.dataset?.codebookMode || "coding";
    return MODE_POLICIES[mode] ? mode : "coding";
  }

  function modePolicy(mode) {
    return MODE_POLICIES[mode || currentCodebookMode()] || MODE_POLICIES.coding;
  }

  function isCodingMode() {
    return currentCodebookMode() === "coding";
  }

  function isAuditMode() {
    return currentCodebookMode() === "audit";
  }

  function isReadonlyMode() {
    return currentCodebookMode() === "readonly";
  }

  function codebookEditingDisabled() {
    return modePolicy().editingDisabled || document.body.dataset.aceNavigating === "1";
  }

  function codeApplicationDisabled() {
    return modePolicy().enterOnCode !== "apply";
  }

  function applicationDisabled() {
    return codeApplicationDisabled()
      || document.body.dataset.aceNavigating === "1"
      || !document.getElementById("text-panel");
  }

  function editingDeniedMessage() {
    if (!codebookEditingDisabled()) return null;
    return document.body.dataset.aceNavigating === "1"
      ? "Wait for source navigation to finish"
      : "Back to source to edit the codebook";
  }

  function denyCodebookEditing(showGlobalStatus = false) {
    const message = editingDeniedMessage();
    if (!message) return false;
    setStatus(message);
    if (showGlobalStatus) window._setStatus?.(message, "ok");
    return true;
  }

  function formParentId(parentId) {
    return parentId && parentId !== ROOT_ID ? parentId : "";
  }

  function codebookMutationContext() {
    const mount = document.getElementById("ace-headless-tree-mount");
    const codeView = document.getElementById("code-view");
    return {
      mode: mount?.dataset?.codebookMode || "coding",
      currentCodeId: codeView?.dataset?.codeId || "",
    };
  }

  function codebookMutationValues(values) {
    const next = { ...(values || {}) };
    const ctx = codebookMutationContext();
    if (ctx.mode !== "coding") next.codebook_mode = ctx.mode;
    if (ctx.currentCodeId && !next.current_code_id) {
      next.current_code_id = ctx.currentCodeId;
    }
    return next;
  }

  async function htmxSwap(method, url, values, source) {
    if (document.body.dataset.aceNavigating === "1") return;
    if (!window.htmx || typeof window.htmx.ajax !== "function") {
      throw new Error("HTMX is unavailable");
    }
    return window.htmx.ajax(method, url, {
      source,
      target: document.getElementById("text-panel") ? "#text-panel" : "#code-sidebar",
      swap: document.getElementById("text-panel") ? "outerHTML" : "none",
      // DELETE carries its Query fields in the URL; adding them here would
      // duplicate them because HTMX serialises DELETE values as URL params.
      values: method === "DELETE" ? values : codebookMutationValues(values),
    });
  }

  let dragRequestSource = null;
  let nextDragRequestId = 0;
  let dragSavePending = false;

  function htmxDragSwap(method, url, values) {
    if (document.body.dataset.aceNavigating === "1") {
      return Promise.reject(new Error("Source navigation is in progress"));
    }
    if (!window.htmx || typeof window.htmx.ajax !== "function") {
      return Promise.reject(new Error("HTMX is unavailable"));
    }
    if (!dragRequestSource?.isConnected) {
      dragRequestSource = document.createElement("span");
      dragRequestSource.hidden = true;
      dragRequestSource.setAttribute("hx-sync", "this:queue all");
      document.body.appendChild(dragRequestSource);
    }
    const requestId = String(++nextDragRequestId);
    return new Promise(function (resolve, reject) {
      function onResponse(event) {
        if (event.detail?.requestConfig?.parameters?._ace_drag_request_id !== requestId) return;
        document.removeEventListener("htmx:afterRequest", onResponse);
        const status = event.detail.xhr?.status || 0;
        if (status >= 200 && status < 300) resolve();
        else reject(new Error(`Drag save failed (HTTP ${status})`));
      }
      document.addEventListener("htmx:afterRequest", onResponse);
      try {
        const target = document.getElementById("text-panel") ? "#text-panel" : "#code-sidebar";
        window.htmx.ajax(method, url, {
          source: dragRequestSource,
          target,
          swap: target === "#text-panel" ? "outerHTML" : "none",
          values: codebookMutationValues({ ...values, _ace_drag_request_id: requestId }),
        }).catch(function (error) {
          document.removeEventListener("htmx:afterRequest", onResponse);
          reject(error);
        });
      } catch (error) {
        document.removeEventListener("htmx:afterRequest", onResponse);
        reject(error);
      }
    });
  }

  async function htmxSidebarSwap(method, url, values, swap = "outerHTML") {
    if (document.body.dataset.aceNavigating === "1") return;
    if (!window.htmx || typeof window.htmx.ajax !== "function") {
      throw new Error("HTMX is unavailable");
    }
    return window.htmx.ajax(method, url, {
      target: "#code-sidebar",
      swap,
      values: codebookMutationValues(values),
    });
  }

  function applyProps(element, props) {
    Object.entries(props).forEach(function ([key, value]) {
      if (value === undefined || value === null) return;
      if (key === "ref") {
        value(element);
        return;
      }
      if (key === "style" && typeof value === "object") {
        Object.assign(element.style, value);
        return;
      }
      if (key === "tabIndex") {
        element.tabIndex = value;
        return;
      }
      if (key === "draggable") {
        element.draggable = Boolean(value);
        return;
      }
      if (key === "value") {
        element.value = value;
        return;
      }
      if (key.startsWith("on") && typeof value === "function") {
        const raw = key.slice(2).toLowerCase();
        const eventName = raw === "change" ? "input" : raw;
        element.addEventListener(eventName, value);
        return;
      }
      if (key === "aria-selected") return;
      element.setAttribute(key, String(value));
    });
  }

  function updateChildren(item, newChildren) {
    const id = item.getId();
    if (!items[id]) return;
    items[id].children = [...newChildren];
    if (changedDropScopes) changedDropScopes.set(id, [...newChildren]);
  }

  const applyLibraryDrop = createOnDropHandler(updateChildren);

  async function handleDrop(draggedItems, target) {
    if (draggedItems.length !== 1 || dragSavePending || pendingReorders.size) return;
    dragSavePending = true;
    try {
      const item = draggedItems[0];
      const id = item.getId();
      const restoreSnapshot = snapshotChildrenByParent();
      const previousParent = findParentId(id) || ROOT_ID;
      changedDropScopes = new Map();
      let changedScopes;
      try {
        await applyLibraryDrop(draggedItems, target);
        changedScopes = changedDropScopes;
      } finally {
        changedDropScopes = null;
      }
      const nextParent = findParentId(id) || ROOT_ID;
      const order = changedScopes?.get(nextParent) || [...childrenOf(nextParent)];
      dropLog.push({
        id,
        from: previousParent,
        to: nextParent,
        order,
      });
      tree.rebuildTree();
      scheduleRender();

      await persistDrop(id, previousParent, nextParent, order, restoreSnapshot);
    } finally {
      dragSavePending = false;
      setStatus(mutationStatusText());
    }
  }

  function canDrop(draggedItems, target) {
    if (draggedItems.length !== 1) return false;
    if (!target || !target.item) return false;
    const dragged = draggedItems[0];
    const targetId = target.item.getId();
    const targetData = target.item.getItemData?.() || {};
    if (dragged.getId() === ROOT_ID) return false;
    if (dragged.getId() === targetId) return false;
    if (target.item.isDescendentOf(dragged.getId())) return false;
    if (targetId === ROOT_ID) return true;
    if (!("insertionIndex" in target)) {
      return targetData.kind === "folder";
    }
    return targetData.kind === "folder";
  }

  function applyCode(item) {
    const data = item.getItemData();
    if (data.kind !== "code") return;
    if (document.body.dataset.aceNavigating === "1") return;
    if (codeApplicationDisabled()) {
      viewCode(item, {});
      return;
    }
    document.dispatchEvent(new CustomEvent("ace:apply-code", {
      detail: {
        codeId: item.getId(),
        codeName: data.name || "",
      },
    }));
  }

  function viewCode(item, options) {
    const data = item.getItemData();
    if (data.kind !== "code") return;
    options = options || {};
    document.dispatchEvent(new CustomEvent("ace:view-code", {
      detail: {
        codeId: item.getId(),
        codeName: data.name || "",
        pushHistory: options.pushHistory,
        viewTransition: options.viewTransition,
      },
    }));
  }

  function focusTreeItemInstance(item, options) {
    if (!item) return;
    options = options || {};
    item.setFocused();
    queueMicrotask(function () {
      item.getElement()?.focus({ preventScroll: true });
    });
    if (options.activate && item.getItemData?.().kind === "code") {
      viewCode(item, {
        pushHistory: options.pushHistory,
        viewTransition: options.viewTransition,
      });
    }
  }

  function persistRename(item, name) {
    if (denyCodebookEditing(true)) return;
    const next = name.trim();
    if (!next || next === item.getItemData().name) return;
    mutationWithFeedback("PUT", `/api/codes/${item.getId()}`, {
      name: next,
      current_index: currentIndex(),
    }, "Could not rename item");
  }

  function deleteItem(item) {
    if (item.getId() === ROOT_ID) return;
    if (!confirmDelete(item)) return;
    // The DELETE route reads mutation context from Query fields. Keep those
    // fields in the URL so this remains correct regardless of HTMX settings.
    const query = new URLSearchParams();
    Object.entries(codebookMutationValues({ current_index: currentIndex() }))
      .forEach(function ([key, value]) {
        if (value !== undefined && value !== null && value !== "") {
          query.set(key, value);
        }
      });
    mutationWithFeedback("DELETE", `/api/codes/${item.getId()}?${query}`, {},
      "Could not delete item");
  }

  function deleteItemById(itemId) {
    if (denyCodebookEditing(true)) return;
    const item = itemId && tree?.getItemInstance(itemId);
    if (item) deleteItem(item);
  }

  function requiresDeleteConfirmation(item) {
    if (!item || !isAuditMode()) return false;
    const data = item.getItemData?.() || {};
    if (data.kind === "folder") return true;
    if (data.kind !== "code") return false;
    return item.getId() === codebookMutationContext().currentCodeId;
  }

  function confirmDelete(item) {
    if (!requiresDeleteConfirmation(item)) return true;
    const label = item.getItemName?.() || "this item";
    return window.confirm(`Delete "${label}"? You can undo this.`);
  }

  function clearSearchInput() {
    const input = document.getElementById("code-search-input");
    searchRaw = "";
    searchText = "";
    if (input) {
      input.value = "";
      input.dispatchEvent(new Event("input", { bubbles: true }));
    }
    scheduleRender();
  }

  function focusItemById(id, options = {}) {
    if (!id || !tree) return;
    const item = tree.getItemInstance(id);
    if (!item) return;
    if (options.revealHidden) {
      for (const ancestorId of ancestorIdsFor(id, parentMap())) {
        const ancestor = tree.getItemInstance(ancestorId);
        if (ancestor?.isFolder?.() && !ancestor.isExpanded()) ancestor.expand();
      }
    }
    focusTreeItemInstance(item, {});
  }

  function plainTreeKey(event) {
    return !event.altKey && !event.shiftKey && !event.ctrlKey && !event.metaKey;
  }

  function focusedVisibleCodeTarget(item, key) {
    const visibleCodes = visibleCodeItems();
    if (!visibleCodes.length) return null;
    if (key === "Home") return visibleCodes[0];
    if (key === "End") return visibleCodes[visibleCodes.length - 1];
    const currentVisibleIndex = visibleCodes.findIndex(function (candidate) {
      return candidate.getId() === item.getId();
    });
    if (currentVisibleIndex < 0) return null;
    if (key === "ArrowDown") {
      return visibleCodes[Math.min(currentVisibleIndex + 1, visibleCodes.length - 1)];
    }
    if (key === "ArrowUp") {
      return visibleCodes[Math.max(currentVisibleIndex - 1, 0)];
    }
    return null;
  }

  function rowByItemId(id) {
    if (!mountedElement || !id) return null;
    return mountedElement.querySelector(`.ace-ht-row[data-item-id="${CSS.escape(id)}"]`);
  }

  function itemIdFromElement(element) {
    return element?.getAttribute?.("data-item-id") || null;
  }

  function createCode(name) {
    if (denyCodebookEditing()) return;
    const next = name.trim();
    if (!next) return;
    const duplicate = findDuplicateName("code", next);
    if (duplicate) {
      clearSearchInput();
      focusItemById(duplicate.id, { revealHidden: true });
      setStatus("Already exists");
      return;
    }
    clearSearchInput();
    const requestId = String(++nextCreateRequestId);
    pendingCreates.add(requestId);
    createFailureVisible = false;
    reorderFailureVisible = false;
    setStatus(mutationStatusText());
    htmxSidebarSwap("POST", "/api/codes", {
      name: next,
      current_index: currentIndex(),
      _ace_create_request_id: requestId,
    }).catch(function (error) {
      finishCreateRequest(requestId, true, error);
    });
  }

  function createFolder(name) {
    if (denyCodebookEditing()) return;
    const next = name.trim();
    if (!next) return;
    const duplicate = findDuplicateName("folder", next);
    if (duplicate) {
      clearSearchInput();
      focusItemById(duplicate.id);
      setStatus("Already exists");
      return;
    }
    clearSearchInput();
    const requestId = String(++nextCreateRequestId);
    pendingCreates.add(requestId);
    createFailureVisible = false;
    reorderFailureVisible = false;
    setStatus(mutationStatusText());
    htmxSwap("POST", "/api/codes/folder", {
      name: next,
      current_index: currentIndex(),
      _ace_create_request_id: requestId,
    }).catch(function (error) {
      finishCreateRequest(requestId, true, error);
    });
  }

  function availableCreateActions() {
    const name = searchRaw.trim();
    if (!name || chordHighlightActive || codebookEditingDisabled() || firstVisibleCodeItem()) return [];

    const actions = [];
    if (!findDuplicateName("code", name)) {
      actions.push({ label: `Create code "${name}"`, name, hint: "Enter", create: createCode });
    }
    if (!findDuplicateName("folder", name)) {
      actions.push({ label: `Create folder "${name}"`, name, hint: "Shift Enter", create: createFolder });
    }
    return actions;
  }

  function renderCreateActions() {
    const mount = document.getElementById("ace-code-create-actions");
    if (!mount) return;

    const actions = availableCreateActions();
    if (!actions.length) {
      mount.replaceChildren();
      return;
    }

    function button(action) {
      const control = document.createElement("button");
      control.type = "button";
      control.tabIndex = 0;
      control.className = "ace-code-create-action";
      control.setAttribute("aria-label", action.label);

      const label = document.createElement("span");
      label.className = "ace-code-create-label";
      label.textContent = action.label;
      control.append(label);

      const hint = document.createElement("span");
      hint.className = "ace-code-create-hint";
      hint.setAttribute("aria-hidden", "true");
      hint.textContent = action.hint;
      control.append(hint);

      control.addEventListener("click", function () {
        action.create(action.name);
      });
      return control;
    }

    mount.replaceChildren(...actions.map(button));
  }

  function updateCurrentCodeMarker(row, codeId, currentCodeId) {
    const current = codeId === currentCodeId;
    row.classList.toggle("ace-ht-row--current", current);
    if (current) row.setAttribute("aria-current", "page");
    else row.removeAttribute("aria-current");
  }

  function updateShortcut(row, data, label) {
    const chip = row.querySelector(".ace-ht-chip");
    if (chip.textContent === label) return;
    chip.textContent = label;
    chip.title = label ? `Press ${label} or Enter to apply ${data.name}` : `Apply ${data.name}`;
    row.setAttribute("aria-keyshortcuts", label
      ? `${label} Shift+F10 ContextMenu` : "Shift+F10 ContextMenu");
  }

  function rowForItem(item, context) {
    const data = item.getItemData();
    const singleKeyLabel = data.kind === "code" && !data.chord && !codeApplicationDisabled()
      ? keyLabel(context.codeRanks.get(item.getId())) : "";
    const row = document.createElement("div");
    const dropReceiverId = dropReceiverFolderId();
    const itemProps = { ...item.getProps() };
    const defaultKeyDown = itemProps.onKeyDown;
    const defaultClick = itemProps.onClick;
    let renamePointerQueued = false;
    function queueRenamingFromPointer(event) {
      if (denyCodebookEditing()) return true;
      if (event.target?.closest?.(".ace-ht-toggle, .ace-ht-chip, input, textarea, button, a")) return false;
      event.preventDefault();
      event.stopPropagation();
      if (renamePointerQueued) return true;
      renamePointerQueued = true;
      setTimeout(function () {
        if (denyCodebookEditing()) {
          renamePointerQueued = false;
          return;
        }
        item.setFocused();
        item.startRenaming?.();
        scheduleRender();
      }, 0);
      return true;
    }
    itemProps.onKeyDown = function (event) {
      if (event.key === "F2" && codebookEditingDisabled()) {
        event.preventDefault();
        event.stopPropagation();
        denyCodebookEditing(true);
        return;
      }
      if (tree?.getState?.().dnd) {
        if (typeof defaultKeyDown === "function") defaultKeyDown(event);
        return;
      }
      if (event.altKey && event.shiftKey &&
          (event.key === "ArrowUp" || event.key === "ArrowDown")) {
        if (window.aceIsChordAwaiting?.()) return;
        event.preventDefault();
        event.stopPropagation();
        if (denyCodebookEditing(true)) return;
        if (data.kind === "code") {
          row.classList.add("ace-code-row--reordering");
        }
        controller.moveItemInDirection(
          item.getId(), event.key === "ArrowUp" ? -1 : 1,
        );
        if (data.kind === "code") {
          setTimeout(function () { row.classList.remove("ace-code-row--reordering"); }, 300);
        }
        return;
      }
      if (event.target === row && event.altKey &&
          (event.key === "ArrowRight" ||
           (event.key === "ArrowLeft" && !event.shiftKey))) {
        if (window.aceIsChordAwaiting?.()) return;
        event.preventDefault();
        event.stopPropagation();
        if (denyCodebookEditing(true)) return;

        const itemId = item.getId();
        const parentId = findParentId(itemId);
        if (event.key === "ArrowLeft") {
          if (!parentId || parentId === ROOT_ID) {
            window.aceAnnounce?.("Already at root.");
          } else {
            const grandparentId = findParentId(parentId);
            controller.moveItemToParent(itemId, grandparentId || "");
          }
          return;
        }

        const visible = visibleTreeItems();
        const index = visible.findIndex(function (candidate) {
          return candidate.getId() === itemId;
        });
        const folderAbove = folderAboveItem(visible, index);
        if (!event.shiftKey) {
          if (folderAbove) moveIntoFolder(item, folderAbove);
          else if (data.kind === "folder") {
            window.aceAnnounce?.("No folder above to move into.");
          } else {
            window.aceAnnounce?.("Press Alt-Shift-Right to create a folder around sibling codes.");
            window._setStatus?.("⌥⇧→ to wrap into a new folder", "ok");
          }
          return;
        }

        if (data.kind === "folder") {
          if (folderAbove) moveIntoFolder(item, folderAbove);
          else window.aceAnnounce?.("No folder above to move into.");
          return;
        }
        if (index <= 0) {
          window.aceAnnounce?.("No row above. Need two sibling codes to make a folder.");
          window._setStatus?.("Need a row above to wrap into a folder", "err");
          return;
        }
        const above = visible[index - 1];
        if (above.getItemData().kind === "folder") {
          moveIntoFolder(item, above);
          return;
        }
        if (findParentId(above.getId()) !== parentId) {
          window.aceAnnounce?.("Need two sibling codes to make a folder.");
          window._setStatus?.("Need two sibling codes to wrap into a folder", "err");
          return;
        }
        controller.wrapSiblingCodes(itemId, above.getId());
        return;
      }
      if (
        event.key === "ArrowRight"
        && isCodingMode()
        && !event.altKey
        && !event.shiftKey
        && !event.ctrlKey
        && !event.metaKey
        && typeof window.aceCodingKeyboard?.returnToSource === "function"
      ) {
        event.preventDefault();
        event.stopPropagation();
        window.aceCodingKeyboard.returnToSource();
        return;
      }
      if (data.kind === "folder" && event.key === "Enter" && plainTreeKey(event)) {
        event.preventDefault();
        event.stopPropagation();
        if (item.isExpanded()) item.collapse();
        else item.expand();
        scheduleRender("toggle");
        return;
      }
      if (
        modePolicy().autoViewOnFocus
        && data.kind === "code"
        && plainTreeKey(event)
        && (event.key === "ArrowDown" || event.key === "ArrowUp" || event.key === "Home" || event.key === "End")
      ) {
        event.preventDefault();
        event.stopPropagation();
        const nextItem = focusedVisibleCodeTarget(item, event.key);
        if (!nextItem) return;
        focusTreeItemInstance(nextItem, {
          activate: true,
          pushHistory: false,
          viewTransition: false,
        });
        return;
      }
      if (data.kind === "code" && event.key === "Enter" && plainTreeKey(event)) {
        event.preventDefault();
        event.stopPropagation();
        const policy = modePolicy();
        if (policy.enterOnCode === "apply") {
          applyCode(item);
          return;
        }
        if (policy.enterOnCode === "rename") {
          if (denyCodebookEditing()) return;
          item.startRenaming?.();
          scheduleRender();
          return;
        }
        if (policy.enterOnCode === "view") {
          viewCode(item, { pushHistory: true });
          return;
        }
      }
      if (
        data.kind === "code"
        && (event.key === " " || event.code === "Space")
        && plainTreeKey(event)
        && modePolicy().spaceOnCode === "view"
      ) {
        event.preventDefault();
        event.stopPropagation();
        viewCode(item, { pushHistory: true });
        return;
      }
      if ((event.key === "Delete" || event.key === "Backspace") && item.getId() !== ROOT_ID) {
        event.preventDefault();
        event.stopPropagation();
        if (denyCodebookEditing()) return;
        deleteItem(item);
        return;
      }
      if (typeof defaultKeyDown === "function") defaultKeyDown(event);
    };
    itemProps.onClick = function (event) {
      if (event.target?.closest?.(".ace-ht-rename, input, textarea")) {
        event.stopPropagation();
        return;
      }
      if (event.detail >= 2 && queueRenamingFromPointer(event)) return;
      if (data.kind === "folder" && !event.target?.closest?.(".ace-ht-toggle")) {
        event.preventDefault();
        event.stopPropagation();
        item.setFocused();
        return;
      }
      if (typeof defaultClick === "function") defaultClick(event);
    };
    applyProps(row, itemProps);
    row.addEventListener("dblclick", function (event) {
      queueRenamingFromPointer(event);
    });
    row.classList.add("ace-ht-row");
    row.classList.add(data.kind === "folder" ? "ace-ht-row--folder" : "ace-ht-row--code");
    if (data.kind === "code" || !modePolicy().editingDisabled) {
      row.setAttribute("aria-haspopup", "menu");
      row.setAttribute("aria-keyshortcuts", singleKeyLabel
        ? `${singleKeyLabel} Shift+F10 ContextMenu` : "Shift+F10 ContextMenu");
    }
    if (data.chord && !codeApplicationDisabled()) {
      // aria-keyshortcuts cannot represent a sequence: spaces mean alternatives.
      row.setAttribute("aria-description", `Shortcut: press semicolon, then ${data.chord.split("").join(" then ")}.`);
    }
    if (item.getId() === cutItemId) row.classList.add("ace-code-row--ghost");
    if (data.kind === "code") updateCurrentCodeMarker(row, item.getId(), context.currentCodeId);
    if (context.focusedAncestors.has(item.getId())) row.classList.add("ace-ht-row--path-parent");
    if (dropReceiverId === item.getId()) row.classList.add("ace-ht-row--drop-receiver");
    row.dataset.itemId = item.getId();
    row.dataset.kind = data.kind;
    if (data.kind === "folder") row.dataset.folderId = item.getId();
    if (data.kind === "code") row.dataset.codeId = item.getId();
    if (data.kind === "code" && data.definition) row.dataset.definition = data.definition;
    if (data.chord) row.dataset.chord = data.chord;
    const level = item.getItemMeta().level + 1;
    const path = pathNamesFor(item.getId(), context.parents);
    row.dataset.level = String(level);
    row.dataset.path = path.join(" / ");
    row.style.setProperty("--ht-indent", `${Math.max(0, level - 1) * 14}px`);
    if (data.colour) row.style.setProperty("--row-colour", data.colour);
    if (item.isDragTargetAbove?.()) row.dataset.dropTarget = "above";
    if (item.isDragTargetBelow?.()) row.dataset.dropTarget = "below";
    if (item.isUnorderedDragTarget?.()) row.dataset.dropTarget = "inside";

    const toggle = document.createElement("span");
    toggle.className = "ace-ht-toggle";
    toggle.setAttribute("aria-hidden", "true");
    toggle.textContent = item.isFolder() ? (item.isExpanded() ? "v" : ">") : "";
    if (item.isFolder()) {
      toggle.addEventListener("click", function (event) {
        event.preventDefault();
        event.stopPropagation();
        item.setFocused();
        if (item.isExpanded()) item.collapse();
        else item.expand();
        scheduleRender("toggle");
      });
    }
    row.append(toggle);

    if (item.isRenaming?.()) {
      const input = document.createElement("input");
      input.className = "ace-ht-rename";
      input.setAttribute("aria-label", `Rename ${data.name}`);
      input.dataset.itemId = item.getId();
      const renameProps = { ...item.getRenameInputProps() };
      delete renameProps.onKeyDown;
      delete renameProps.onBlur;
      applyProps(input, renameProps);
      let renameCommitted = false;
      let pointerAwayArmed = false;
      function removePointerAwayListener() {
        if (!pointerAwayArmed) return;
        pointerAwayArmed = false;
        document.removeEventListener("pointerdown", onRenamePointerAway, true);
      }
      function commitRename() {
        if (renameCommitted) return;
        renameCommitted = true;
        removePointerAwayListener();
        persistRename(item, input.value);
        tree.completeRenaming();
      }
      function commitRenameAway(focusTarget) {
        if (renameCommitted) return;
        renameCommitted = true;
        removePointerAwayListener();
        persistRename(item, input.value);
        tree.completeRenaming();
        suppressNextRefocus = true;
        clearCodebookActiveStateAfterFrame();
        queueMicrotask(function () {
          if (
            focusTarget &&
            typeof focusTarget.focus === "function" &&
            focusTarget.isConnected
          ) {
            focusTarget.focus({ preventScroll: true });
          }
        });
      }
      function cancelRename(focusTarget, allowSameRowFocus) {
        if (renameCommitted) return;
        renameCommitted = true;
        removePointerAwayListener();
        const rowElement = item.getElement?.();
        tree.abortRenaming();
        if (!allowSameRowFocus) {
          suppressNextRefocus = true;
          clearCodebookActiveStateAfterFrame();
        }
        queueMicrotask(function () {
          const targetIsSameRow = focusTarget && rowElement?.contains?.(focusTarget);
          if (
            focusTarget &&
            (!targetIsSameRow || allowSameRowFocus)
          ) {
            if (typeof focusTarget.focus === "function" && focusTarget.isConnected) {
              focusTarget.focus({ preventScroll: true });
              return;
            }
          }
          const active = document.activeElement;
          if (active?.closest?.("#ace-headless-tree-mount .ace-ht-row")) active.blur();
        });
      }
      function renameChanged() {
        const next = input.value.trim();
        return !!next && next !== item.getItemData().name;
      }
      function onRenamePointerAway(event) {
        if (row.contains(event.target)) return;
        if (renameChanged()) {
          commitRenameAway(event.target);
          return;
        }
        cancelRename(event.target, false);
      }
      input.addEventListener("keydown", function (event) {
        event.stopPropagation();
        if (event.key === "Enter") {
          event.preventDefault();
          commitRename();
        } else if (event.key === "Escape") {
          event.preventDefault();
          cancelRename(item.getElement?.(), true);
        }
      });
      input.addEventListener("blur", function (event) {
        if (renameChanged()) {
          commitRenameAway(event.relatedTarget);
          return;
        }
        cancelRename(event.relatedTarget, false);
      }, { once: true });
      pointerAwayArmed = true;
      document.addEventListener("pointerdown", onRenamePointerAway, true);
      row.append(input);
      queueMicrotask(function () {
        if (!input.isConnected || renameCommitted) return;
        input.focus({ preventScroll: true });
        input.select();
      });
      return row;
    }

    const label = document.createElement("span");
    label.className = "ace-ht-label";
    label.textContent = item.getItemName();
    row.append(label);

    if (data.kind === "code") {
      const count = document.createElement("span");
      count.className = "ace-ht-count";
      count.textContent = data.count ? String(data.count) : "";
      count.setAttribute("aria-hidden", "true");
      row.append(count);

      const chip = document.createElement("span");
      chip.className = data.chord ? "ace-ht-chip ace-ht-chip--chord" : "ace-ht-chip";
      chip.setAttribute("aria-hidden", "true");
      if (!codeApplicationDisabled()) {
        const label = data.chord || singleKeyLabel;
        chip.textContent = label;
        chip.setAttribute(
          "title",
          data.chord
            ? `Press ; then ${data.chord} or Enter to apply ${data.name}`
            : (label ? `Press ${label} or Enter to apply ${data.name}` : `Apply ${data.name}`)
        );
      }
      chip.addEventListener("click", function (event) {
        event.preventDefault();
        event.stopPropagation();
        item.setFocused();
        applyCode(item);
      });
      row.append(chip);
    }

    return row;
  }

  function renderTree(canReuse = false, keepPageFocus = false) {
    const mount = document.getElementById("ace-headless-tree-mount");
    if (!mount || !tree) return;
    if (!tree.getRenamingItem?.()) {
      let needsRebuild = rebuildAfterRename;
      rebuildAfterRename = false;
      if (deferredTreeData) {
        const deferred = deferredTreeData;
        deferredTreeData = null;
        if (deferred.version === reorderResolutionVersion &&
            deferred.generation === initGeneration && !pendingReorders.size &&
            applyAuthoritativeTreeData(deferred.items)) {
          needsRebuild = true;
        }
      }
      if (needsRebuild) { canReuse = false; tree.rebuildTree(); }
    }

    const visibleItems = visibleTreeItems();
    const parents = parentMap();
    const focusedId = tree.getFocusedItem?.()?.getId?.() || "";
    const codeRanks = new Map();
    for (const item of visibleItems) {
      const data = item.getItemData();
      if (data.kind === "code" && !data.chord) codeRanks.set(item.getId(), codeRanks.size);
    }
    const context = {
      parents,
      codeRanks,
      currentCodeId: codebookMutationContext().currentCodeId,
      focusedAncestors: ancestorIdsFor(focusedId, parents),
    };
    renderedShortcuts = Array.from(codeRanks.keys());
    // Search and expansion change visible membership. Keep existing handlers
    // except on folders whose expansion state (including ARIA props) changed.
    const previous = new Map();
    if (canReuse && !tree.getRenamingItem?.() && !mount.querySelector(".ace-ht-rename")) {
      for (const row of mount.querySelectorAll(".ace-ht-row")) {
        previous.set(row.dataset.itemId, row);
      }
    }
    const rows = visibleItems.map(function (item) {
      const row = previous.get(item.getId());
      if (!row || (item.isFolder() &&
          row.getAttribute("aria-expanded") !== String(item.isExpanded()))) {
        return rowForItem(item, context);
      }
      row.tabIndex = item.getId() === focusedId ? 0 : -1;
      row.classList.toggle("ace-ht-row--path-parent", context.focusedAncestors.has(item.getId()));
      const data = item.getItemData();
      if (data.kind === "code" && !data.chord && !codeApplicationDisabled()) {
        updateShortcut(row, data, keyLabel(codeRanks.get(item.getId())));
      }
      return row;
    });
    mount.replaceChildren(...rows);
    syncChordMatches();
    if (codeCueIds.size) syncCodeCueRows();
    renderedParentById = parents;
    renderedFocusedId = focusedId;
    renderCreateActions();
    const dragLine = document.createElement("div");
    dragLine.className = "ace-ht-drag-line";
    Object.assign(dragLine.style, tree.getDragLineStyle?.() || { display: "none" });
    mount.append(dragLine);
    updateDndAnnouncement();

    const active = document.activeElement;
    if (suppressNextRefocus) {
      suppressNextRefocus = false;
      clearCodebookActiveState();
      return;
    }
    if (!keepPageFocus && !tree.getRenamingItem?.() && (!active || active === document.body || mount.contains(active))) {
      tree.getFocusedItem()?.getElement()?.focus({ preventScroll: true });
    }
  }

  function syncCodeCueRows() {
    document.getElementById("ace-headless-tree-mount")
      ?.querySelectorAll(".ace-ht-row--code[data-code-id]")
      .forEach(function (row) {
        row.classList.toggle("ace-ht-row--cue", codeCueIds.has(row.dataset.codeId));
      });
  }

  function syncChordMatches() {
    const mount = document.getElementById("ace-headless-tree-mount");
    const prefix = chordHighlightActive ? document.body.dataset.chordBuffer : "";
    let matches = 0;
    mount?.querySelectorAll(".ace-ht-chip--chord").forEach(function (chip) {
      const chord = chip.closest(".ace-ht-row--code")?.dataset.chord;
      const match = !!(prefix?.length === 1 && chord?.startsWith(prefix));
      chip.classList.toggle("ace-chord-match", match);
      if (match) matches++;
    });
    if (prefix?.length === 1) {
      if (prefix !== reportedChordPrefix || matches !== reportedChordMatches) {
        reportedChordPrefix = prefix;
        reportedChordMatches = matches;
        document.dispatchEvent(new CustomEvent("ace:chord-matches", {
          detail: { prefix, matches },
        }));
      }
    } else {
      reportedChordPrefix = "";
      reportedChordMatches = null;
    }
    return matches;
  }

  function scheduleDragStateRender() {
    if (dragRenderQueued) return;
    dragRenderQueued = true;
    queueMicrotask(function () {
      dragRenderQueued = false;
      renderDragState();
    });
  }

  function renderDragState() {
    const mount = document.getElementById("ace-headless-tree-mount");
    if (!mount || !tree) return;

    const dropReceiverId = dropReceiverFolderId();
    mount.querySelectorAll(".ace-ht-row[data-item-id]").forEach(function (row) {
      row.classList.remove("ace-ht-row--drop-receiver");
      row.removeAttribute("data-drop-target");
    });

    visibleTreeItems().forEach(function (item) {
      const row = rowByItemId(item.getId());
      if (!row) return;
      if (dropReceiverId === item.getId()) row.classList.add("ace-ht-row--drop-receiver");
      if (item.isDragTargetAbove?.()) row.dataset.dropTarget = "above";
      if (item.isDragTargetBelow?.()) row.dataset.dropTarget = "below";
      if (item.isUnorderedDragTarget?.()) row.dataset.dropTarget = "inside";
    });

    const dragLine = mount.querySelector(".ace-ht-drag-line");
    if (dragLine) {
      dragLine.style.cssText = "";
      Object.assign(dragLine.style, tree.getDragLineStyle?.() || { display: "none" });
    }
    updateDndAnnouncement();
  }

  const aceDomFocusFeature = {
    key: "ace-dom-focus",
    treeInstance: {
      updateDomFocus: function ({ tree }) {
        // The library defers this focus, which can pull it back into the tree
        // after ArrowRight has returned the user to the source text.
        if (!mountedElement?.isConnected ||
            !mountedElement.contains(document.activeElement) ||
            tree.getRenamingItem?.()) return;
        tree.getFocusedItem?.()?.getElement?.()?.focus();
      },
    },
  };

  function buildTree(focusedItemId, collapsedFolderIds) {
    const collapsed = new Set(collapsedFolderIds || []);
    let restoredFocusId = focusedItemId && items[focusedItemId]
      ? focusedItemId : childrenOf(ROOT_ID)[0];
    for (const ancestorId of ancestorIdsFor(restoredFocusId, parentMap())) {
      if (collapsed.has(ancestorId)) restoredFocusId = ancestorId;
    }
    tree = createTree({
      rootItemId: ROOT_ID,
      initialState: {
        expandedItems: folderIds().filter((id) => !collapsed.has(id)),
        focusedItem: restoredFocusId,
      },
      getItemName: function (item) { return item.getItemData().name; },
      isItemFolder: function (item) { return item.getItemData().kind === "folder"; },
      dataLoader: {
        getItem: function (id) { return itemData(id); },
        getChildren: function (id) { return childrenOf(id); },
      },
      indent: 14,
      reorderAreaPercentage: 0.30,
      createForeignDragObject: nativeDragPayload,
      canDrag: function (draggedItems) {
        if (codebookEditingDisabled() || dragSavePending || pendingReorders.size) return false;
        return draggedItems.every(function (item) { return item.getId() !== ROOT_ID; });
      },
      canDrop,
      onDrop: handleDrop,
      // The server's sidebar response supplies the saved name. Applying it
      // here would leave a rejected rename visible as though it had saved.
      setExpandedItems: () => scheduleRender("toggle"),
      setFocusedItem: scheduleFocusRender,
      setRenamingItem: scheduleRender,
      setRenamingValue: function () {},
      setDndState: scheduleDragStateRender,
      setAssistiveDndState: scheduleDragStateRender,
      features: [
        syncDataLoaderFeature,
        hotkeysCoreFeature,
        dragAndDropFeature,
        keyboardDragAndDropFeature,
        renamingFeature,
        aceDomFocusFeature,
      ],
    });
  }

  function createController() {
    let lastCountPayload = "";
    let lastCountPatchEl = null;
    let lastCountGeneration = -1;
    let pendingCountReload = null;

    function rootElement() {
      return mountedElement?.isConnected ? mountedElement : null;
    }

    function refresh() {
      const root = rootElement();
      if (root) root.setAttribute("data-ace-tree-controller", "headless");
      return api;
    }

    function getTreeItems() {
      const root = rootElement();
      return root ? Array.from(root.querySelectorAll('[role="treeitem"]')) : [];
    }

    function getActiveTreeItem() {
      const root = rootElement();
      return root ? root.querySelector('[role="treeitem"][tabindex="0"]') : null;
    }

    function focusTreeZone() {
      const target = getActiveTreeItem() || getTreeItems()[0];
      if (!target) return false;
      focusTreeItem(target, { activate: false });
      return true;
    }

    function itemForElement(element) {
      const id = itemIdFromElement(element);
      return id && tree ? tree.getItemInstance(id) : null;
    }

    function focusTreeItem(element, options) {
      const item = itemForElement(element);
      if (!item) return;
      options = options || {};
      const shouldActivate =
        Object.prototype.hasOwnProperty.call(options, "activate")
          ? options.activate
          : isAuditMode() && item.getItemData?.().kind === "code";
      focusTreeItemInstance(item, {
        activate: shouldActivate,
        pushHistory: false,
        viewTransition: false,
      });
    }

    function isFolderRow(element) {
      return element?.getAttribute?.("data-kind") === "folder";
    }

    function parentFolderRow(element) {
      const parentId = findParentId(itemIdFromElement(element));
      return parentId && parentId !== ROOT_ID ? rowByItemId(parentId) : null;
    }

    function firstChildOfFolderRow(element) {
      const id = itemIdFromElement(element);
      const childId = id ? childrenOf(id)[0] : null;
      return childId ? rowByItemId(childId) : null;
    }

    function expandFolder(element) {
      const item = itemForElement(element);
      if (item?.isFolder?.()) {
        item.expand();
        scheduleRender("toggle");
      }
    }

    function collapseFolder(element) {
      const item = itemForElement(element);
      if (item?.isFolder?.()) {
        item.collapse();
        scheduleRender("toggle");
      }
    }

    function moveItemInDirection(itemId, direction) {
      if (denyCodebookEditing() || dragSavePending) return;
      const parentId = findParentId(itemId) || ROOT_ID;
      const order = [...childrenOf(parentId)];
      const index = order.indexOf(itemId);
      const nextIndex = index + direction;
      if (index < 0 || nextIndex < 0 || nextIndex >= order.length) return;
      reorderFailureVisible = false;
      createFailureVisible = false;
      let scope = reorderScopes.get(parentId);
      if (!scope) {
        scope = { confirmed: [...order], pending: new Set() };
        reorderScopes.set(parentId, scope);
      }
      order.splice(index, 1);
      order.splice(nextIndex, 0, itemId);
      items[parentId].children = order;
      tree.rebuildTree();
      focusItemById(itemId);
      const requestId = String(++nextReorderRequestId);
      scope.pending.add(requestId);
      pendingReorders.set(requestId, { parentId, itemId, order, initGeneration });
      setStatus("Saving");
      queuedKeyboardReorders.push(requestId);
      sendNextKeyboardReorder();
    }

    function startRenaming(itemId) {
      const item = itemId && tree ? tree.getItemInstance(itemId) : null;
      if (!item?.startRenaming) return;
      item.startRenaming();
      scheduleRender();
    }

    function firstCodeItem() {
      const item = visibleTreeItems().find(function (candidate) {
        return candidate.getItemData().kind === "code";
      });
      return item ? rowByItemId(item.getId()) : null;
    }

    function activeCodeItem() {
      const active = getActiveTreeItem();
      return active?.getAttribute("data-kind") === "code" ? active : null;
    }

    function syncCurrentCode() {
      const currentCodeId = codebookMutationContext().currentCodeId;
      rootElement()?.querySelectorAll(".ace-ht-row--code[data-item-id]").forEach(function (row) {
        updateCurrentCodeMarker(row, row.dataset.itemId, currentCodeId);
      });
    }

    function setChordHighlight(active) {
      const next = !!active;
      if (chordHighlightActive === next) return;
      chordHighlightActive = next;
      syncChordMatches();
      if (searchText) scheduleRender();
      else renderCreateActions();
    }

    function setCodeCueIds(ids) {
      const next = new Set(ids || []);
      if (next.size === codeCueIds.size &&
          Array.from(next).every(function (id) { return codeCueIds.has(id); })) return;
      codeCueIds = next;
      syncCodeCueRows();
    }

    function setCutItemId(id) {
      cutItemId = id || null;
      rootElement()?.querySelectorAll(".ace-ht-row[data-item-id]").forEach(function (row) {
        row.classList.toggle("ace-code-row--ghost", row.dataset.itemId === cutItemId);
      });
    }

    function pasteCutItem(targetId) {
      const sourceId = cutItemId;
      if (!sourceId || targetId === sourceId || codebookEditingDisabled()) return;
      return mutationWithFeedback("POST", "/api/codes/cut-paste", {
        code_id: sourceId,
        target_id: targetId || "",
        current_index: currentIndex(),
      }, "Could not paste item");
    }

    function moveItemToParent(itemId, parentId) {
      if (!itemId || codebookEditingDisabled()) return;
      return mutationWithFeedback("PUT", `/api/codes/${itemId}/parent`, {
        parent_id: formParentId(parentId),
        current_index: currentIndex(),
      }, "Could not move item");
    }

    function setItemColour(itemId, colour) {
      if (!itemId || codebookEditingDisabled()) return;
      return mutationWithFeedback("PUT", `/api/codes/${itemId}`, {
        colour,
        current_index: currentIndex(),
      }, "Could not change code colour");
    }

    function convertItemToFolder(itemId) {
      if (!itemId || codebookEditingDisabled()) return;
      return mutationWithFeedback("POST", `/api/codes/${itemId}/convert-to-folder`, {
        current_index: currentIndex(),
      }, "Could not convert code");
    }

    function wrapSiblingCodes(itemId, aboveItemId) {
      if (!itemId || !aboveItemId || codebookEditingDisabled()) return;
      return mutationWithFeedback("POST", `/api/codes/${itemId}/indent-promote`, {
        above_code_id: aboveItemId,
        folder_name: "New folder",
        current_index: currentIndex(),
      }, "Could not create folder");
    }

    function importCodes(codesJson, index, mode, currentCodeId) {
      if (codebookEditingDisabled()) return;
      return mutationWithFeedback("POST", "/api/codes/import", {
        codes_json: codesJson,
        current_index: index,
        codebook_mode: mode,
        current_code_id: currentCodeId,
      }, "Could not import codebook", function (method, url, values) {
        return htmxSidebarSwap(method, url, values,
          mode === "audit" ? "none" : "outerHTML");
      });
    }

    // HTMX resolves ajax() immediately when a request is queued. The actual
    // response event is the only reliable point to clear a successfully
    // pasted item; a rejected or dropped request leaves it available to retry.
    document.addEventListener("htmx:afterRequest", function (event) {
      const detail = event.detail;
      if (!detail?.successful ||
          detail.requestConfig?.path !== "/api/codes/cut-paste" ||
          detail.requestConfig.parameters?.code_id !== cutItemId) return;
      setCutItemId(null);
      window._setStatus?.("", "ok");
    });

    function setCodeCounts(counts) {
      Object.entries(items).forEach(function ([id, data]) {
        if (data.kind !== "code") return;
        const count = Number(counts.get(id)) || 0;
        data.count = count > 0 ? count : 0;
      });
      rootElement()?.querySelectorAll(".ace-ht-row--code[data-item-id]").forEach(function (row) {
        const count = items[row.dataset.itemId]?.count || 0;
        const chip = row.querySelector(".ace-ht-count");
        if (chip) chip.textContent = count ? String(count) : "";
      });
    }

    function patchCodeCount(id, value) {
      const item = items[id];
      if (!item || item.kind !== "code") return;
      item.count = Math.max(0, Number(value) || 0);
      const row = rootElement()?.querySelector(
        `.ace-ht-row--code[data-item-id="${CSS.escape(id)}"]`
      );
      const chip = row?.querySelector(".ace-ht-count");
      if (chip) chip.textContent = item.count ? String(item.count) : "";
    }

    function syncCodeCounts(dataEl) {
      if (dataEl.dataset.codePatchId) {
        if (dataEl === lastCountPatchEl) return;
        lastCountPatchEl = dataEl;
        // A full snapshot must still apply after a patch, even when its
        // payload matches the snapshot seen before the patch.
        lastCountPayload = "";
        pendingCountReload?.patches.set(
          dataEl.dataset.codePatchId, dataEl.dataset.codePatchCount
        );
        patchCodeCount(dataEl.dataset.codePatchId, dataEl.dataset.codePatchCount);
        return;
      }

      const payload = dataEl.dataset.codeCounts || "";
      if (!payload || (payload === lastCountPayload &&
          lastCountGeneration === initGeneration)) return;
      let parsedCounts;
      try {
        parsedCounts = JSON.parse(payload);
      } catch (_) {
        return;
      }
      if (!parsedCounts || typeof parsedCounts !== "object" ||
          Array.isArray(parsedCounts)) return;

      // This snapshot covers all sources; this element's annotation data
      // describes only the currently selected source.
      const counts = new Map();
      Object.entries(parsedCounts).forEach(function ([codeId, value]) {
        const n = Number(value);
        counts.set(String(codeId), Number.isFinite(n) ? n : 0);
      });
      setCodeCounts(counts);
      if (pendingCountReload) {
        pendingCountReload.snapshot = counts;
        pendingCountReload.patches.clear();
      }
      lastCountPayload = payload;
      lastCountGeneration = initGeneration;
    }

    function beginCountReload(generation) {
      pendingCountReload = { generation, snapshot: null, patches: new Map() };
    }

    function finishCountReload(generation, apply) {
      const pending = pendingCountReload;
      if (!pending || pending.generation !== generation) return;
      pendingCountReload = null;
      if (!apply) return;
      if (pending.snapshot) setCodeCounts(pending.snapshot);
      pending.patches.forEach(function (count, id) {
        patchCodeCount(id, count);
      });
    }

    const api = {
      kind: "headless",
      refresh,
      rootElement,
      expandFolder,
      collapseFolder,
      getMode: currentCodebookMode,
      modePolicy: function () { return { ...modePolicy() }; },
      isCodingMode,
      isAuditMode,
      isReadonlyMode,
      editingDisabled: codebookEditingDisabled,
      editingDeniedMessage,
      applicationDisabled,
      getTreeItems,
      focusTreeZone,
      focusTreeItem,
      getActiveTreeItem,
      isFolderRow,
      containingGroupForItem: function () { return null; },
      parentFolderRow,
      isHiddenByCollapsedAncestor: function () { return false; },
      itemIdFromTreeElement: itemIdFromElement,
      firstChildOfFolderRow,
      moveItemInDirection,
      setItemColour,
      convertItemToFolder,
      wrapSiblingCodes,
      importCodes,
      startRenaming,
      firstCodeItem,
      activeCodeItem,
      syncCurrentCode,
      setChordHighlight,
      setCodeCueIds,
      syncChordMatches,
      getCutItemId: function () { return cutItemId; },
      setCutItemId,
      pasteCutItem,
      moveItemToParent,
      lookupSingleKey,
      lookupChord,
      deleteItemById,
      folderOptions,
      itemLabel,
      syncCodeCounts,
      beginCountReload,
      finishCountReload,
      mutationContext: codebookMutationContext,
      mutationValues: codebookMutationValues,
    };

    return api;
  }

  let controller = createController();

  function renameWrappedFolderWhenReady() {
    const folderId = pendingWrappedFolderId;
    if (!folderId || initializedGeneration !== initGeneration ||
        !mountedElement?.isConnected || !items[folderId]) return;
    pendingWrappedFolderId = null;
    focusItemById(folderId);
    controller.startRenaming(folderId);
  }

  document.addEventListener("ace:folder-wrapped", function (event) {
    const folderId = event.detail?.folder_id;
    if (typeof folderId !== "string" || !folderId) return;
    pendingWrappedFolderId = folderId;
    renameWrappedFolderWhenReady();
  });

  async function init() {
    const mount = document.getElementById("ace-headless-tree-mount");
    if (!mount) return;
    if (mount === mountedElement && tree) return;
    const generation = ++initGeneration;
    rebuildAfterRename = false;
    controller.beginCountReload(generation);
    const fetchStartedVersion = reorderResolutionVersion;
    const restore = pendingSidebarState;
    let entryFocusId = "";
    if (!restore && isAuditMode()) {
      try {
        if (sessionStorage.getItem("cv-restore-codebook-focus") === "1") {
          entryFocusId = codebookMutationContext().currentCodeId;
        }
      } catch (_) {}
    }
    mountedElement = mount;
    dropLog = [];
    const search = document.getElementById("code-search-input");
    if (restore && search) {
      search.value = restore.searchText;
      if (restore.zone === "search") search.focus({ preventScroll: true });
    }
    try {
      let payload;
      if (mount.dataset.treePayload) {
        payload = JSON.parse(mount.dataset.treePayload);
        delete mount.dataset.treePayload;
      } else {
        setStatus(mutationStatusText() || "Loading");
        const response = await fetch("/api/codes/tree", { headers: { Accept: "application/json" } });
        if (!response.ok) throw new Error(`status ${response.status}`);
        payload = await response.json();
      }
      if (generation !== initGeneration || mount !== document.getElementById("ace-headless-tree-mount")) {
        return;
      }
      items = payload.items || {};
      reconcileCutItem(items);
      reconcileFetchedReorders(fetchStartedVersion);
      controller.finishCountReload(generation, true);
      searchRaw = search?.value.trim() || "";
      searchText = searchRaw.toLowerCase();
      buildTree(restore?.itemId || entryFocusId, restore?.collapsedFolderIds);
      applyProps(mount, tree.getContainerProps("Codebook tree"));
      mount.addEventListener("keydown", announceKeyboardDragCancel, true);
      tree.setMounted(true);
      tree.rebuildTree();
      initializedGeneration = generation;
      const keepPageFocus = isAuditMode() && !entryFocusId && restore?.zone !== "tree";
      renderTree(false, keepPageFocus);
      if (entryFocusId) {
        rowByItemId(entryFocusId)?.scrollIntoView({ block: "nearest" });
        try { sessionStorage.removeItem("cv-restore-codebook-focus"); } catch (_) {}
      }
      renameWrappedFolderWhenReady();
      if (restore) {
        mount.scrollTop = restore.scrollTop;
        if (pendingSidebarState === restore) pendingSidebarState = null;
      }
      controller.refresh();
      setStatus(mutationStatusText());
      maybeShowChordHint();
      replayEnterWhileLoading(search);
      window.__aceHeadlessTreePreview = {
        get tree() { return tree; },
        get items() { return items; },
        get dropLog() { return dropLog; },
        getController: function () { return controller.refresh(); },
        snapshot: function () {
          return {
            rootChildren: [...childrenOf(ROOT_ID)],
            visibleIds: visibleTreeItems().map(function (item) { return item.getId(); }),
            itemCount: Object.keys(items).length,
            dropLog: dropLog.map(function (entry) { return { ...entry }; }),
          };
        },
      };
    } catch (error) {
      controller.finishCountReload(generation, false);
      enterWhileLoading = null;
      setStatus("Unavailable");
      mount.textContent = "Could not load the preview.";
      window.__aceHeadlessTreePreviewError = String(error && error.message || error);
    }
  }

  window.AceHeadlessTreePreview = {
    init,
    getController: function () { return controller.refresh(); },
    isSidebarFocusPending: function () {
      return pendingSidebarState?.zone === "tree" || pendingSidebarState?.zone === "search";
    },
  };

  document.addEventListener("focusin", function (event) {
    const row = event.target?.closest?.(".ace-ht-row[data-item-id]");
    if (row !== event.target || !mountedElement?.contains(row) || !tree) return;
    const item = tree.getItemInstance(row.dataset.itemId);
    if (item && tree.getFocusedItem?.()?.getId?.() !== item.getId()) {
      item.setFocused();
    }
  }, true);

  document.addEventListener("htmx:beforeSwap", function (event) {
    if (!mountedElement?.isConnected) return;
    if (event.detail?.target?.id !== "code-sidebar" &&
        !event.detail?.xhr?.responseText?.includes('id="code-sidebar"')) return;
    const active = document.activeElement;
    const search = document.getElementById("code-search-input");
    const focusedRow = active?.closest?.(".ace-ht-row") || controller.getActiveTreeItem();
    const expanded = tree?.getState?.().expandedItems;
    pendingSidebarState = {
      zone: active === search ? "search"
        : mountedElement.contains(active) ? "tree" : null,
      itemId: focusedRow?.dataset.itemId || tree?.getFocusedItem?.()?.getId?.() || null,
      searchText: search?.value || "",
      scrollTop: mountedElement.scrollTop,
      collapsedFolderIds: Array.isArray(expanded)
        ? folderIds().filter((id) => !expanded.includes(id)) : [],
    };
  });

  function initIfHeadlessTarget(target) {
    if (
      target?.id === "code-sidebar" ||
      target?.querySelector?.("#ace-headless-tree-mount")
    ) {
      init();
    }
  }

  document.addEventListener("htmx:afterSettle", function (event) {
    initIfHeadlessTarget(event.target);
  });

  document.addEventListener("htmx:oobAfterSwap", function (event) {
    initIfHeadlessTarget(event.detail?.target || event.target);
  });

  function headlessSearchIsActive(event) {
    return event.target?.id === "code-search-input" && mountedElement?.isConnected && tree;
  }

  // Enter pressed before the first codebook load finished. Without this the
  // key would do nothing and the typed code would never be created.
  let enterWhileLoading = null;

  function replayEnterWhileLoading(search) {
    const held = enterWhileLoading;
    enterWhileLoading = null;
    // Only if the person is still there and has not changed the text since.
    if (!held || !search || document.activeElement !== search ||
        search.value.trim() !== held.value) return;
    submitSearch(held.value, held);
  }

  function handleSearchKeydown(event) {
    if (!headlessSearchIsActive(event)) {
      if (event.key === "Enter" && event.target?.id === "code-search-input" &&
          mountedElement?.isConnected && !tree && event.target.value.trim()) {
        event.preventDefault();
        event.stopImmediatePropagation();
        enterWhileLoading = {
          value: event.target.value.trim(),
          metaKey: event.metaKey, ctrlKey: event.ctrlKey, shiftKey: event.shiftKey,
        };
      }
      return;
    }
    const input = event.target;
    const value = input.value.trim();

    if (event.key === "Escape") {
      if (!value) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      clearSearchInput();
      window._setStatus?.("Filter cleared", "ok");
      return;
    }

    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      const items = visibleTreeItems();
      const item = event.key === "ArrowDown" ? items[0] : items[items.length - 1];
      if (!item) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      focusTreeItemInstance(item, {
        activate: isAuditMode() && item.getItemData?.().kind === "code",
        pushHistory: false,
        viewTransition: false,
      });
      return;
    }

    if (event.key !== "Enter") return;
    if (!value) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    submitSearch(value, event);
  }

  function submitSearch(value, modifiers) {
    if (modifiers.metaKey || modifiers.ctrlKey) {
      createCode(value);
      return;
    }
    if (modifiers.shiftKey) {
      createFolder(value);
      return;
    }
    const match = firstVisibleCodeItem();
    if (match) {
      clearSearchInput();
      applyCode(match);
      return;
    }
    createCode(value);
  }

  document.addEventListener("input", function (event) {
    if (!headlessSearchIsActive(event)) return;
    event.stopImmediatePropagation();
    const value = event.target.value || "";
    searchRaw = value.trim();
    searchText = searchRaw.toLowerCase();
    scheduleRender("filter");
  }, true);

  document.addEventListener("keydown", handleSearchKeydown, true);

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init, { once: true });
  } else {
    init();
  }
})();
