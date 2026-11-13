// Parity with the Python reference on a real bundle. Needs
// test/fixtures/real/expected.json, written by
//   .venv/bin/python scripts/make_static_index_fixtures.py --bundle <bundle dir>
// Skipped when that file (or the bundle it names) is absent.

import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { test } from "node:test";

import { Bundle } from "../src/bundle.js";

const FIXTURE = new URL("./fixtures/real/expected.json", import.meta.url);
const expected = existsSync(FIXTURE) ? JSON.parse(readFileSync(FIXTURE, "utf8")) : null;
const skip = !expected ? "no real-bundle fixture" : !existsSync(expected.bundle) ? `bundle ${expected.bundle} not found` : false;

test("lexical results match the Python reference on every test query", { skip }, async () => {
  const bundle = await Bundle.open(expected.bundle, { persist: null });
  for (const [name, c] of Object.entries(expected.corpora)) {
    const corpus = await bundle.corpus(name);
    for (const [i, q] of c.queries.entries()) {
      const got = await corpus.searchLexical(q, 10);
      const want = c.lexical[i];
      assert.equal(got.length, want.length, `${name} ${q}`);
      got.forEach((h, j) => {
        assert.ok(Math.abs(h.score - want[j].score) < 1e-5, `${name} ${q} #${j}: ${h.score} vs ${want[j].score}`);
        // equal scores may legitimately come back in another order
        if (h.path !== want[j].path) assert.equal(h.score, want[j].score, `${name} ${q} #${j}: ${h.path} vs ${want[j].path}`);
        else {
          assert.equal(h.line, want[j].line, `${name} ${q} ${h.path} line`);
          assert.equal(h.snippet, want[j].snippet, `${name} ${q} ${h.path} snippet`);
        }
      });
    }
  }
});

test("IVF vector results match the Python reference (nprobe 64)", { skip }, async () => {
  const bundle = await Bundle.open(expected.bundle, { persist: null });
  let total = 0;
  let same = 0;
  for (const [name, c] of Object.entries(expected.corpora)) {
    const corpus = await bundle.corpus(name);
    for (const [i, v] of c.query_vectors.entries()) {
      const got = (await corpus.searchVector(Float32Array.from(v), 10, { nprobe: 64 })).map((h) => h.path);
      const want = c.vector_nprobe64[i].map((h) => h.path);
      total += want.length;
      same += got.filter((p) => want.includes(p)).length;
    }
  }
  assert.ok(same / total >= 0.98, `overlap ${same}/${total}`);
});
