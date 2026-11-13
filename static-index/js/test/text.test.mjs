// The tokenizer, line splitting and snippet rules must match Python exactly.
// Expected values come from scripts/make_static_index_fixtures.py.

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { bestSnippet, pySplitlines, readLines, tokenize } from "../src/text.js";

const cases = JSON.parse(readFileSync(new URL("./fixtures/text-cases.json", import.meta.url), "utf8"));

test("tokenize() matches bm25_lib.tokenize()", () => {
  for (const c of cases.tokenize) assert.deepEqual(tokenize(c.text), c.tokens, JSON.stringify(c.text));
});

test("pySplitlines() matches str.splitlines()", () => {
  for (const c of cases.splitlines) assert.deepEqual(pySplitlines(c.text), c.lines, JSON.stringify(c.text));
});

test("bestSnippet() matches bm25_lib._best_snippet()", () => {
  for (const c of cases.best_snippet) {
    assert.deepEqual(bestSnippet(c.text, new Set(tokenize(c.query)), 5), [c.line, c.snippet], c.query);
  }
});

test("readLines() matches vector_lib._read_lines()", () => {
  for (const c of cases.read_lines) assert.equal(readLines(c.text, c.l0, c.l1), c.snippet);
});
