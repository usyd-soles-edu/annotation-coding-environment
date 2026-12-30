"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(
  path.join(__dirname, "../../src/ace/static/js/code_view.js"),
  "utf8",
);

function section(start, end) {
  const from = source.indexOf(start);
  const to = source.indexOf(end, from);
  assert(from >= 0 && to > from, `Missing source section: ${start}`);
  return source.slice(from, to);
}

const dirtyFn = section("  function editorHasDirtyValues()", "\n\n  function confirmDiscardMetadataEdits()");
const captureFn = section("  function captureMetadataDraft(", "\n\n  function clearMetadataError()");
const populateFn = section("  function populateCodeEditor(", "\n\n  function setCodeViewMode(");

function makeHarness(initialCode) {
  const makeEl = (value) => ({ value, options: [{ value: "" }, { value: "f1" }] });
  const codeNameInput = makeEl(initialCode.name || "");
  const codeFolderSelect = makeEl(initialCode.parent_id || "");
  const codeDefinitionTextarea = makeEl(initialCode.definition || "");
  const context = {
    data: { code: { ...initialCode } },
    codeNameInput,
    codeFolderSelect,
    codeDefinitionTextarea,
    pendingMetadataSave: null,
    renderFolderOptions() {},
    clearMetadataError() {},
    document: { activeElement: null },
  };
  vm.createContext(context);
  vm.runInContext(dirtyFn + captureFn + populateFn, context);
  return context;
}

// 1. Typing newer name/definition while an accepted save reloads must keep newer text & dirty state.
{
  const ctx = makeHarness({ id: "c1", name: "Alpha", parent_id: "", definition: "Def 1" });
  ctx.codeNameInput.value = "Alpha saved";
  ctx.codeDefinitionTextarea.value = "Def saved";
  vm.runInContext('captureMetadataDraft(["name", "definition"])', ctx);
  ctx.pendingMetadataSave.accepted = true;

  // User keeps typing during save/reload window.
  ctx.codeNameInput.value = "Alpha newer unsaved";
  ctx.codeDefinitionTextarea.value = "Def newer unsaved";

  const prevCode = { ...ctx.data.code };
  ctx.data = { code: { id: "c1", name: "Alpha saved", parent_id: "", definition: "Def saved" } };
  ctx.prevCode = prevCode;
  vm.runInContext("populateCodeEditor(prevCode)", ctx);

  assert.equal(ctx.codeNameInput.value, "Alpha newer unsaved");
  assert.equal(ctx.codeDefinitionTextarea.value, "Def newer unsaved");
  assert.equal(vm.runInContext("editorHasDirtyValues()", ctx), true);
}

// 2. Unchanged submitted value syncs to server-trimmed baseline and clears dirty state.
{
  const ctx = makeHarness({ id: "c1", name: "Alpha", parent_id: "", definition: "" });
  ctx.codeNameInput.value = "  Alpha saved  ";
  vm.runInContext('captureMetadataDraft(["name"])', ctx);
  ctx.pendingMetadataSave.accepted = true;

  const prevCode = { ...ctx.data.code };
  ctx.data = { code: { id: "c1", name: "Alpha saved", parent_id: "", definition: "" } };
  ctx.prevCode = prevCode;
  vm.runInContext("populateCodeEditor(prevCode)", ctx);

  assert.equal(ctx.codeNameInput.value, "Alpha saved");
  assert.equal(vm.runInContext("editorHasDirtyValues()", ctx), false);
}

// 3. Cross-code switch always populates from the new code's server data.
{
  const ctx = makeHarness({ id: "c1", name: "Alpha", parent_id: "", definition: "" });
  ctx.codeNameInput.value = "Draft for c1";
  const prevCode = { ...ctx.data.code };
  ctx.data = { code: { id: "c2", name: "Beta", parent_id: "f1", definition: "Beta def" } };
  ctx.prevCode = prevCode;
  vm.runInContext("populateCodeEditor(prevCode)", ctx);

  assert.equal(ctx.codeNameInput.value, "Beta");
  assert.equal(ctx.codeFolderSelect.value, "f1");
  assert.equal(ctx.codeDefinitionTextarea.value, "Beta def");
}
