"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "../../src/ace/static/js/code_view.js"), "utf8");

function section(start, end) {
  const from = source.indexOf(start);
  const to = source.indexOf(end, from);
  assert(from >= 0 && to > from, `Missing source section: ${start}`);
  return source.slice(from, to);
}

const initial = section("  let data =", "\n\n  const tracksEl");
const lookup = section(source.includes("  function indexSources(")
  ? "  function indexSources(" : "  function bySrcIdx(", "\n\n  function renderForData(");
const refresh = section("  function renderForData(", "    // A metadata-only refresh") + "}\n";
const table = section("  function renderTable()", "  // After renderTable()");
const escaping = section("  function escapeHtml(", "\n\n  // Throttled");

function harness(sources, overrides = {}) {
  const context = {
    dataEl: { textContent: "unused" },
    tableScope: null,
    JSON: { stringify: JSON.stringify, parse: () => ({ sources, stats: { excerpts: sources.length } }) },
    tableEl: { innerHTML: "" },
    displayOrder: sources.map(s => s.idx),
    selectedSources: new Set(), selectedExcerpt: null,
    tracksCursorIdx: -1, excerptsCursorId: null, filterText: "", sortBy: "source",
    getVisibleSources: () => new Set([2, 4]),
    ...overrides,
  };
  vm.createContext(context);
  vm.runInContext(initial + lookup + refresh + table + escaping, context);
  return context;
}

function fixtures(size) {
  return Array.from({ length: size }, (_, i) => ({
    idx: i + 1, name: `Source ${i}`, count: 2,
    excerpts: [0, 1].map(j => ({ id: `a-${i}-${j}`, text: `é < & source ${i} ${"text ".repeat(j + 1)}`,
      pos_pct: i + j, start: i, end: i + 1 })),
  }));
}

// Compare complete table HTML with the original linear-search behaviour in
// overview, sorted, filtered, pinned, and individual-excerpt modes.
for (const options of [{}, { sortBy: "length" }, { sortBy: "position" },
  { filterText: "source 2" }, { filterText: "absent" },
  { selectedSources: new Set([2, 4]) },
  { selectedExcerpt: { srcIdx: 3, excerptIdx: 1 }, excerptsCursorId: "a-2-1" }]) {
  const context = harness(fixtures(6), options);
  vm.runInContext("renderTable()", context);
  const actual = context.tableEl.innerHTML;
  vm.runInContext("tableScope = null; bySrcIdx = idx => sources.find(s => s.idx === idx); renderTable()", context);
  assert.equal(actual, context.tableEl.innerHTML);
}

// Replacing the displayed data must replace source identities even if the
// new code has the same source index. A missing index must not return stale data.
{
  const data = fixtures(3);
  const context = harness(data);
  context.replacement = { sources: [{ ...fixtures(1)[0], name: "Replacement" }] };
  vm.runInContext("renderForData(replacement)", context);
  assert.equal(vm.runInContext("bySrcIdx(1).name", context), "Replacement");
  assert.equal(vm.runInContext("bySrcIdx(2)", context), undefined);
}

// Retain Array.find's first-match behaviour for legacy duplicate indices.
{
  const data = fixtures(2);
  data[1].idx = data[0].idx;
  assert.equal(vm.runInContext("bySrcIdx(1).name", harness(data)), data[0].name);
}

for (const size of [100, 400]) {
  let reads = 0;
  const data = fixtures(size).map(item => ({ ...item, get idx() { reads++; return item.idx; } }));
  const context = harness(data);
  vm.runInContext("renderTable()", context);
  assert.equal((context.tableEl.innerHTML.match(/class="cv-row/g) || []).length, size * 2);
  assert(reads <= 8 * size, `${size} sources required ${reads} index reads`);
}
