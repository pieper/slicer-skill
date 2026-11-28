// The tokenizer, line splitting and snippet rules must match Python exactly.
// Expected values come from scripts/make_static_index_fixtures.py.

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { bestSnippet, forumPost, pySplitlines, readLines, tokenize } from "../src/text.js";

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

test("forumPost finds the post a line is in, and the topic's title and URL", () => {
  const topic = [
    "---", "topic_id: 16416", "---", "",
    '# Is there any sort of "batch" segment statistics?', "",
    "**URL**: https://discourse.slicer.org/t/batch-segment-statistics/16416", "", "---", "",
    "## Post #1 by @Maxnach (2021-03-07 17:10 UTC)", "", "<p>Hello everyone,</p>", "", "---", "",
    "## Post #2 by @pieper (2021-03-08 16:22 UTC)", "", "<p>This is doable in Python.</p>",
  ].join("\n");
  const second = forumPost(topic, 19);
  assert.equal(second.title, 'Is there any sort of "batch" segment statistics?');
  assert.equal(second.topicUrl, "https://discourse.slicer.org/t/batch-segment-statistics/16416");
  assert.deepEqual([second.post, second.author, second.date, second.body, second.line],
    [2, "pieper", "2021-03-08 16:22 UTC", "<p>This is doable in Python.</p>", 17]);
  assert.equal(forumPost(topic, 13).body, "<p>Hello everyone,</p>", "the separator before the next post is dropped");
  assert.equal(forumPost(topic, 5).post, 1, "a match in the title counts as the first post");
  assert.equal(forumPost("# Empty topic\n", 1).post, null);
});
