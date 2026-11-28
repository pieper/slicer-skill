// A small synthetic corpus built two ways by the Python builder: as a base
// segment plus a delta (6 modified, 4 removed, 7 added documents), and from
// scratch. The client must return the Python reference results for both, and
// the two bundles must rank identically. Also exercises HTTP Range reads and
// the persistent cache through the dev server.

import assert from "node:assert/strict";
import { cpSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, test } from "node:test";
import { fileURLToPath } from "node:url";

import { Bundle } from "../src/bundle.js";
import { FsBackend } from "../src/store.js";
import { createServer } from "../tools/serve.mjs";

const FIX = path.join(path.dirname(fileURLToPath(import.meta.url)), "fixtures", "synthetic");
const expected = JSON.parse(readFileSync(path.join(FIX, "expected.json"), "utf8"));
const qvecs = expected.query_vectors.map((v) => Float32Array.from(v));

function close(a, b, tol, msg) {
  assert.ok(Math.abs(a - b) <= tol, `${msg}: ${a} vs ${b}`);
}

function checkHits(got, want, tol, msg) {
  assert.deepEqual(got.map((h) => h.path), want.map((h) => h.path), `${msg}: paths`);
  got.forEach((h, i) => {
    close(h.score, want[i].score, tol, `${msg}: score of ${h.path}`);
    assert.equal(h.line, want[i].line, `${msg}: line of ${h.path}`);
    assert.equal(h.snippet, want[i].snippet, `${msg}: snippet of ${h.path}`);
  });
}

for (const which of ["delta", "full"]) {
  test(`${which} bundle matches the Python reference`, async () => {
    const bundle = await Bundle.open(path.join(FIX, which), { persist: null });
    const corpus = await bundle.corpus("synthetic");
    assert.equal(corpus.segments.length, expected.results[which].segments);
    for (const [i, q] of expected.queries.entries()) {
      checkHits(await corpus.searchLexical(q, 10), expected.results[which].lexical[i], 1e-6, `lexical ${q}`);
      checkHits(await corpus.searchVector(qvecs[i], 10), expected.results[which].vector[i], 2e-4, `vector ${q}`);
    }
  });
}

test("base + delta ranks exactly like a full rebuild", async () => {
  const delta = await (await Bundle.open(path.join(FIX, "delta"), { persist: null })).corpus("synthetic");
  const full = await (await Bundle.open(path.join(FIX, "full"), { persist: null })).corpus("synthetic");
  assert.equal(delta.nDocs, full.nDocs);
  assert.equal(delta.avgdl, full.avgdl);
  for (const q of expected.queries) {
    const a = await delta.searchLexical(q, 20, { snippets: false });
    const b = await full.searchLexical(q, 20, { snippets: false });
    assert.deepEqual(a.map((h) => [h.path, h.score]), b.map((h) => [h.path, h.score]), q);
  }
});

test("removed and modified documents resolve to their current versions", async () => {
  const corpus = await (await Bundle.open(path.join(FIX, "delta"), { persist: null })).corpus("synthetic");
  for (const p of expected.removed) assert.equal(corpus.locate(p), null, p);
  for (const p of expected.modified) {
    const f = await corpus.readFile(p, { limit: 1 });
    assert.match(f.text, /version 1$/, p);
  }
  const hits = await corpus.searchLexical("document version", 100, { snippets: false });
  for (const h of hits) assert.ok(!expected.removed.includes(h.path), `removed ${h.path} returned`);
});

let server;
let stats;
let base;
let cacheDir;

before(async () => {
  ({ server, stats } = createServer({ "/b": FIX }));
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  base = `http://127.0.0.1:${server.address().port}/b/delta`;
  cacheDir = mkdtempSync(path.join(tmpdir(), "static-index-cache-"));
});

after(() => {
  server.close();
  rmSync(cacheDir, { recursive: true, force: true });
});

test("over HTTP: Range reads, memory cache, persistent cache, gc", async () => {
  const b1 = await Bundle.open(base, { persist: new FsBackend(cacheDir) });
  const r1 = await b1.search("synthetic", "arrayFromVolume getNode", { mode: "lexical" });
  assert.ok(stats.ranges > 0, "used Range requests");
  const before2 = stats.requests;
  const r2 = await b1.search("synthetic", "arrayFromVolume getNode", { mode: "lexical" });
  assert.deepEqual(r2, r1);
  assert.equal(stats.requests, before2, "repeat query is served from memory");

  // A new client with the same cache directory needs only the manifest.
  const before3 = stats.requests;
  const b2 = await Bundle.open(base, { persist: new FsBackend(cacheDir) });
  const r3 = await b2.search("synthetic", "arrayFromVolume getNode", { mode: "lexical" });
  assert.deepEqual(r3, r1);
  assert.equal(stats.requests - before3, 1, "only manifest.json was fetched");
  assert.ok(b2.store.stats.persistHits > 0);

  // Entries of segments that are no longer listed are collected.
  assert.equal(await b2.gc(), 0, "nothing to collect while segments are current");
  assert.ok((await b2.store.gc([])) > 0, "everything collected when no segment is kept");
});

test("vector and hybrid search with a supplied query embedder", async () => {
  const embedder = { model: "fixture", embed: async (q) => qvecs[expected.queries.indexOf(q)] };
  const bundle = await Bundle.open(path.join(FIX, "delta"), { persist: null, embedder });
  const q = expected.queries[0];
  const v = await bundle.search("synthetic", q, { mode: "vector" });
  assert.equal(v.mode, "vector");
  assert.deepEqual(v.results.map((h) => h.path), expected.results.delta.vector[0].map((h) => h.path));
  const h = await bundle.search("synthetic", q);
  assert.equal(h.mode, "hybrid");
  assert.equal(h.results.length, 10);
  const lexOnly = await (await Bundle.open(path.join(FIX, "delta"), { persist: null })).search("synthetic", q);
  assert.equal(lexOnly.mode, "lexical", "auto falls back to lexical without an embedder");
});

test("a client outliving its manifest's segments re-reads the manifest", async () => {
  // GitHub Pages replaces the whole site on each publish: the old segments go away.
  const root = mkdtempSync(path.join(tmpdir(), "static-index-live-"));
  const live = createServer({ "/b": root });
  await new Promise((r) => live.server.listen(0, "127.0.0.1", r));
  try {
    cpSync(path.join(FIX, "delta"), path.join(root, "live"), { recursive: true });
    const url = `http://127.0.0.1:${live.server.address().port}/b/live`;
    const bundle = await Bundle.open(url, { persist: null });
    assert.equal((await bundle.search("synthetic", "segmentation", { mode: "lexical" })).results.length > 0, true);

    rmSync(path.join(root, "live"), { recursive: true });
    cpSync(path.join(FIX, "full"), path.join(root, "live"), { recursive: true });
    const q = expected.queries[0];
    const got = await bundle.search("synthetic", q, { mode: "lexical", topK: 5 });
    const want = await (await Bundle.open(path.join(FIX, "full"), { persist: null })).search("synthetic", q, { mode: "lexical", topK: 5 });
    assert.deepEqual(got, want, "answers from the new manifest after a 404");
    assert.deepEqual((await bundle.corpus("synthetic")).segments.map((s) => s.id), ["acacc0aef984ab9bc341"]);

    // And without a 404: a manifest older than maxAge is re-read before searching.
    cpSync(path.join(FIX, "delta"), path.join(root, "live"), { recursive: true, force: true });
    const fresh = await Bundle.open(url, { persist: null, maxAge: 0 });
    cpSync(path.join(FIX, "full", "manifest.json"), path.join(root, "live", "manifest.json"));
    await fresh.search("synthetic", q, { mode: "lexical" });
    assert.deepEqual(fresh.manifest, JSON.parse(readFileSync(path.join(FIX, "full", "manifest.json"), "utf8")));
  } finally {
    live.server.close();
    rmSync(root, { recursive: true, force: true });
  }
});
