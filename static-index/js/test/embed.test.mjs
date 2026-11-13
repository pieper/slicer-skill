// Query embeddings from transformers.js must match the fastembed vectors the
// index was built with. Downloads the model on first run, so it only runs with
// RUN_EMBED_TEST=1.

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { transformersEmbedder } from "../src/embed.js";

const expected = JSON.parse(readFileSync(new URL("./fixtures/synthetic/expected.json", import.meta.url), "utf8"));
const skip = process.env.RUN_EMBED_TEST ? false : "set RUN_EMBED_TEST=1 (downloads the model)";

function cosine(a, b) {
  let d = 0;
  let na = 0;
  let nb = 0;
  for (let i = 0; i < a.length; i++) {
    d += a[i] * b[i];
    na += a[i] * a[i];
    nb += b[i] * b[i];
  }
  return d / Math.sqrt(na * nb);
}

for (const [dtype, min] of [["fp32", 0.9999], ["q8", 0.98]]) {
  test(`transformers.js ${dtype} query vectors match fastembed (cosine >= ${min})`, { skip }, async () => {
    const e = transformersEmbedder({ dtype });
    const cos = [];
    for (const [i, q] of expected.queries.entries()) cos.push(cosine(await e.embed(q), expected.query_vectors[i]));
    console.log(`${dtype}: min cosine ${Math.min(...cos).toFixed(6)}`);
    assert.ok(Math.min(...cos) >= min, cos.join(", "));
  });
}
