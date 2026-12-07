"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "../../src/ace/static/js/bridge.js"), "utf8");
const from = source.indexOf("  const CONTAIN_SLOP =");
const to = source.indexOf("  /**\n   * Extend wrapped lines", from);
assert(from >= 0 && to > from);
const context = vm.createContext({});
vm.runInContext(source.slice(from, to), context);
const prepare = context._indexParaBreaks || (rects => rects);
const merge = context._mergeRectsByLine;

function rect(top, bottom, left = 0, right = 100) {
  return { top, bottom, left, right, width: right - left, height: bottom - top };
}

// Compare complete geometry against an independent linear containment check.
// The remaining line-merging rules are unchanged and exercised by browser tests.
const referenceSource = source.slice(from, to).replace(
  /const lastBreak = firstTopAfter\(breaks, r.top \+ PARA_SLOP\) - 1;\s*return lastBreak < 0 \|\| breakBottoms\[lastBreak\] < r.bottom - PARA_SLOP;/,
  "return !referenceBreaks.some(br => br.top <= r.top + PARA_SLOP && br.bottom >= r.bottom - PARA_SLOP);"
);
assert.notEqual(referenceSource, source.slice(from, to));
const reference = vm.createContext({ referenceBreaks: [] });
vm.runInContext(referenceSource, reference);
let seed = 337;
function random(n) {
  seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
  return (seed % (n * 4)) / 4;
}
for (let run = 0; run < 300; run++) {
  const breaks = Array.from({ length: run % 25 }, () => {
    const top = random(300);
    return rect(top, top + random(80));
  });
  const ranges = Array.from({ length: run % 35 }, () => {
    const top = random(400);
    const left = random(150);
    return rect(top, top + random(60), left, left + random(200));
  });
  const original = JSON.stringify(breaks);
  reference.referenceBreaks = breaks;
  assert.equal(JSON.stringify(merge(ranges, prepare(breaks))),
    JSON.stringify(reference._mergeRectsByLine(ranges, prepare(breaks))));
  assert.equal(JSON.stringify(breaks), original, "Preparation mutated DOM rectangle input");
}

// Count paragraph work, independently of timings: one preparation must serve
// every annotation in the redraw, then new geometry must replace that index.
for (const size of [100, 400]) {
  let bottomReads = 0;
  const breaks = Array.from({ length: size }, (_, i) => ({
    top: i * 40 + 25,
    get bottom() { bottomReads++; return i * 40 + 35; },
  })).reverse();
  const index = prepare(breaks);
  for (let i = 0; i < size; i++) {
    const result = merge([rect(i * 40, i * 40 + 20)], index);
    assert.equal(result.length, 1);
  }
  assert(bottomReads <= size, `${size} annotations read paragraph bottoms ${bottomReads} times`);
}
assert.equal(merge([rect(0, 20)], prepare([rect(30, 40)])).length, 1);
assert.equal(merge([rect(0, 20)], prepare([rect(0, 25)])).length, 0);
assert.equal(merge([rect(0, 20)], prepare([])).length, 1);
