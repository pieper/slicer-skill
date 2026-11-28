# Static search index

The slicer-skill search (BM25 + embeddings over the Slicer source, the
Discourse archive, CTK, vtkAddon and SlicerExecutionModel) published as plain
files, and a JavaScript client that searches them with HTTP Range requests. No
server runs anywhere: a browser tab or a local MCP server fetches only the
bytes a query needs and caches them.

It is rebuilt daily and published at **https://pieper.github.io/slicer-skill/**,
whose front page searches it in the browser.

```
scripts/build_static_index.py        build or incrementally update a bundle
scripts/static_index_lib.py          format writer + reference reader (Python)
scripts/check_static_index.py        check a published bundle
scripts/mirror_static_index.py       copy a published bundle (before a Pages deploy)
scripts/slicer_pinned_deps.py        dependency commits a Slicer checkout pins
static-index/FORMAT.md               the file format
static-index/js/                     the client: library, MCP server, search page, tests
.github/workflows/publish-static-index.yml   daily incremental publish to GitHub Pages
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
# open http://localhost:8791/?bundle=/bundle
```

`--seed-vector-index` reuses the vectors already computed for the local
indexes, so nothing is re-embedded.

### As an MCP server (Claude Code, Gemini CLI, …)

```sh
cd /path/to/slicer-skill/static-index/js && npm install
claude mcp add slicer-skill-static -- node /path/to/slicer-skill/static-index/js/bin/slicer-skill-search-mcp.mjs
```

It searches the published index; `--bundle URL|DIR` points it elsewhere.

Tools: `search_<corpus>` (same parameters and result shape as
`slicer-skill-search-mcp.py`, with a `url` instead of `abs_path`), `read_file`,
`list_files`, `index_status`. A forum result's `url` opens the post the match
is in, and it also has the topic's `title`; a code result's `url` opens the
matching lines on GitHub at the indexed commit. The cache lives in
`~/.cache/slicer-skill-static-index`. Query embeddings use transformers.js
(`--dtype fp32` by default, `--no-vectors` for lexical only).

### In a web page

```js
import { Bundle, transformersEmbedder, toolSpecs } from "./static-index/js/src/index.js";
const bundle = await Bundle.open("https://pieper.github.io/slicer-skill", {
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

## Publishing

`.github/workflows/publish-static-index.yml` runs daily on GitHub Actions and
publishes on the repository's GitHub Pages site. Pages answers Range requests
and sends `Access-Control-Allow-Origin: *`, so any page can search the index.
The client sends only a single-range `Range` header, which browsers do not
preflight (Pages refuses preflight requests).

A deploy replaces the whole site, so the job first copies the live index
(`mirror_static_index.py`), builds on top of it, and deploys the result: the
current segments plus the previous manifest's, kept one more day for clients
that still hold it. Clients re-read the manifest after an hour, or when a file
it lists has gone. A day with no changes deploys nothing. The site stays small
(the index is about 130 MB; Pages allows 1 GB).

To set it up in a fork: Settings → Pages → Source: **GitHub Actions**, then run
**Publish static search index** by hand once. The first run embeds every chunk
(about an hour); later runs embed only new chunks and take a few minutes. The
job re-enables itself on each scheduled run, because GitHub switches off
schedules in repositories without activity for 60 days.

The bundle is plain files, so any static host that honours Range requests
works as well, for example an S3 or R2 bucket (upload `seg/` before
`manifest.json`, and allow `Range` in its CORS policy).

Not done yet:
- **A middle tier between base and delta**, if deltas turn out to churn.
- **An opt-in background prefetch of a corpus's vectors**, so semantic search
  becomes exact and fully local after warm-up.
