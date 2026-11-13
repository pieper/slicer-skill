# Static search index

The slicer-skill search (BM25 + embeddings over the Slicer source, the
Discourse archive, CTK, vtkAddon and SlicerExecutionModel) published as plain
files in a bucket, and a JavaScript client that searches them with HTTP Range
requests. No server runs anywhere: a browser tab or a local MCP server fetches
only the bytes a query needs and caches them.

```
scripts/build_static_index.py        build or incrementally update a bundle
scripts/static_index_lib.py          format writer + reference reader (Python)
scripts/check_static_index.py        check a published bundle
scripts/slicer_pinned_deps.py        dependency commits a Slicer checkout pins
static-index/FORMAT.md               the file format
static-index/js/                     the client: library, MCP server, demo page, tests
.github/workflows/publish-static-index.yml   daily incremental publish to R2
```

## How it stays cacheable as the corpora grow

- **Segments never change.** Each segment directory is named by a hash of its
  contents, so CDNs and browsers may cache it forever. `manifest.json` (about
  3 kB) is the only file rewritten in place.
- **Base + delta.** Each corpus is a large *base* segment plus a small *delta*
  holding everything added or changed since the base. Each run rebuilds only
  the delta, and the base is rebuilt only when the delta would touch more
  than 15% of it (`--rebase-fraction`). A new forum thread or a Slicer commit
  therefore changes a few kB to a few MB of delta, and the base (87 MB for the
  forum) stays cached for months.
- **Exact scores across segments.** BM25 is stored as raw term frequencies,
  and IDF is computed at query time. A delta carries tombstones for the base
  documents it replaces, including the per-term counts they contributed, so a
  base + delta ranks exactly like a full rebuild. The tests check this.
- **No-change runs are free.** Identical input gives byte-identical segments,
  so a run with nothing new writes nothing and leaves `manifest.json`
  byte-identical (HTTP revalidation answers 304).
- **Clients cache natural units.** One cache entry is one term's postings, one
  IVF list or one document, fetched by exact range. Entries are kept in memory,
  then in IndexedDB (browser) or a directory (Node). The last good manifest is
  kept too, so search keeps working offline. `bundle.gc()` drops entries for
  segments the manifest no longer lists.

## Measurements (current corpora, this machine)

| | |
|---|---|
| bundle size | 130 MB (Discourse 87, source 29, CTK 13, others 1), against 340 MB of local indexes plus the clones |
| full build reusing local embeddings | 34 s; unchanged rebuild 3 s, writes nothing |
| one-time download per corpus (head) | Discourse 1.5 MB, source 0.5 MB, CTK 0.2 MB |
| BM25 vs the local server (bm25s) | identical scores, lines and snippets on all 41 test queries |
| vector search vs the local server's exact float32 search | top-10 file overlap 0.99–1.00 scanning all int8 vectors; 0.97 (forum), 0.98 (source), 1.00 (CTK) at the default nprobe = 64 |
| query embedding in JS vs fastembed | transformers.js fp32 cosine 1.000000; q8 (23 MB) ≥ 0.995 |
| Chrome, cold lexical forum query | 89 ms, 15 range requests, 1.6 MB (mostly the head) |
| Chrome, same query after reload | 71 ms, 0 requests (IndexedDB) |
| Chrome, first hybrid query | 2.6 s including the 23 MB model download; 82 requests, 3.0 MB |
| Chrome, hybrid query from cache | 0.4 s, 0 requests |

The timings were taken against a local server, so real network latency comes
on top for cold queries.

## Use it locally

```sh
.venv/bin/python scripts/build_static_index.py --out static-bundle --seed-vector-index .vector-index
cd static-index/js && npm install
node tools/serve.mjs --bundle ../../static-bundle      # bucket-like server with Range + CORS
# open http://localhost:8791/demo/?bundle=/bundle
```

`--seed-vector-index` reuses the vectors already computed for the local
indexes, so nothing is re-embedded.

### As an MCP server (Claude Code, Gemini CLI, …)

```sh
claude mcp add slicer-skill-static -- node /path/to/slicer-skill/static-index/js/bin/slicer-skill-search-mcp.mjs \
    --bundle https://<public bucket URL>
```

Tools: `search_<corpus>` (same parameters and result shape as
`slicer-skill-search-mcp.py`, with a `url` instead of `abs_path`), `read_file`,
`list_files`, `index_status`. The cache lives in
`~/.cache/slicer-skill-static-index`. Query embeddings use transformers.js
(`--dtype fp32` by default, `--no-vectors` for lexical only).

### In a web page

```js
import { Bundle, transformersEmbedder, toolSpecs } from "./static-index/js/src/index.js";
const bundle = await Bundle.open("https://<public bucket URL>", {
  embedder: transformersEmbedder({
    dtype: "q8",
    importer: () => import("https://cdn.jsdelivr.net/npm/@huggingface/transformers@4.3.1"),
  }),
});
const r = await bundle.search("discourse", "how do I export a segmentation to STL");
const tools = toolSpecs(bundle);   // JSON-Schema tools + handlers for an in-page agent
```

## Tests

```sh
.venv/bin/python scripts/make_static_index_fixtures.py --bundle static-bundle   # regenerate fixtures
STATIC_INDEX_BUNDLE=static-bundle .venv/bin/python scripts/test_static_index.py
cd static-index/js && npm test                       # RUN_EMBED_TEST=1 also checks the embedder
```

## Publishing to Cloudflare R2

1. Create a bucket and connect a custom domain to it. The `r2.dev` address is
   rate-limited and meant for development only.
2. Add this CORS policy to the bucket:
   ```json
   [{"AllowedOrigins": ["*"], "AllowedMethods": ["GET", "HEAD"], "AllowedHeaders": ["Range"],
     "ExposeHeaders": ["Content-Range", "Content-Length", "ETag", "Accept-Ranges"], "MaxAgeSeconds": 86400}]
   ```
3. Create an R2 API token with Object Read & Write on that bucket only.
4. In the GitHub repository settings, add:
   - variables `STATIC_INDEX_PUBLIC_URL` (for example
     `https://index.example.org/slicer-skill`), `R2_BUCKET` and
     `STATIC_INDEX_PREFIX` (here `slicer-skill`)
   - secrets `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID` and `R2_SECRET_ACCESS_KEY`
5. Run **Publish static search index** by hand once. The first run embeds
   every chunk (about an hour on a GitHub runner); later daily runs embed only
   new chunks and upload a delta.

The workflow does nothing until `STATIC_INDEX_PUBLIC_URL` is set.

Not done yet:
- **Deleting old segments from the bucket.** They are harmless, since clients
  holding an old manifest still need them; an R2 lifecycle rule or a script
  can remove segments unreferenced for more than a week.
- **A middle tier between base and delta**, if deltas turn out to churn.
- **An opt-in background prefetch of a corpus's vectors**, so semantic search
  becomes exact and fully local after warm-up.
