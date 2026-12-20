"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(
  path.join(__dirname, "../../src/ace/static/js/code_view.js"),
  "utf8",
);
const from = source.indexOf("  function renderTracks()");
const to = source.indexOf("\n\n  // --- Table rendering", from);
assert(from >= 0 && to > from, "Missing renderTracks section");
const renderTracksCode = source.slice(from, to);

function makeHarness(initialOrder, displayOrder) {
  let querySelectorCalls = 0;
  let querySelectorAllCalls = 0;
  const rows = initialOrder.map((idx, pos) => ({
    dataset: { srcIdx: String(idx) },
    id: `row-${pos}-${idx}`,
  }));
  const tracksEl = {
    rows,
    querySelector() {
      querySelectorCalls++;
      throw new Error("renderTracks should not call querySelector per row");
    },
    querySelectorAll(selector) {
      querySelectorAllCalls++;
      assert.equal(selector, ".cv-track-row[data-src-idx]");
      return rows.slice();
    },
    appendChild(node) {
      const i = rows.indexOf(node);
      if (i >= 0) rows.splice(i, 1);
      rows.push(node);
    },
  };
  const context = { tracksEl, displayOrder };
  vm.createContext(context);
  vm.runInContext(renderTracksCode, context);
  return {
    context,
    tracksEl,
    rows,
    get querySelectorCalls() { return querySelectorCalls; },
    get querySelectorAllCalls() { return querySelectorAllCalls; },
  };
}

// Reorders in-place, preserves node identities, skips missing indices.
{
  const h = makeHarness([1, 2, 3, 4], [4, 99, 2, 1, 3]);
  const originalByIdx = new Map(h.rows.map((r) => [r.dataset.srcIdx, r]));
  vm.runInContext("renderTracks()", h.context);
  assert.deepEqual(h.tracksEl.rows.map((r) => r.dataset.srcIdx), ["4", "2", "1", "3"]);
  for (const row of h.tracksEl.rows) {
    assert.equal(row, originalByIdx.get(row.dataset.srcIdx));
  }
  assert.equal(h.querySelectorCalls, 0);
  assert.equal(h.querySelectorAllCalls, 1);
}

// Keeps first-match semantics when duplicate data-src-idx rows exist.
{
  const h = makeHarness([1, 1, 2], [2, 1]);
  const firstOne = h.rows[0];
  const secondOne = h.rows[1];
  const two = h.rows[2];
  vm.runInContext("renderTracks()", h.context);
  assert.equal(h.tracksEl.rows[0], secondOne);
  assert.equal(h.tracksEl.rows[1], two);
  assert.equal(h.tracksEl.rows[2], firstOne);
}
