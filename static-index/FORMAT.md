# Static index format (version 1)

A bundle is a directory of plain files, meant to be served from a bucket and
read with HTTP Range requests. Everything except `manifest.json` is immutable.

```
manifest.json
seg/<corpus>/<id>/head.json.gz
seg/<corpus>/<id>/postings.bin
seg/<corpus>/<id>/texts.pack
seg/<corpus>/<id>/vhead.json.gz      (when the bundle has vectors)
seg/<corpus>/<id>/vectors.i8         (when the bundle has vectors)
seg/<corpus>/<id>/centroids.i8       (when the segment has more than one IVF list)
```

`<id>` is the first 20 hex digits of a SHA-256 over the segment's file names
and contents, so a segment directory never changes once written.

## manifest.json

```json
{
  "format": 1,
  "generated_at": "2026-11-07T18:55:19Z",
  "tokenizer_version": 1,
  "text_transform_version": 1,
  "bm25": {"method": "lucene", "k1": 1.5, "b": 0.75},
  "embedding": {"model": "sentence-transformers/all-MiniLM-L6-v2", "dim": 384},
  "corpora": {
    "source": {
      "label": "the Slicer source tree — ...",
      "kind": "source",
      "repo": "https://github.com/Slicer/Slicer",
      "commit": "15f6fdbd86c7...",
      "url": {"template": "https://github.com/Slicer/Slicer/blob/<commit>/{path}#L{line}"},
      "n_docs": 3631,
      "segments": ["seg/source/01af13bedf716829c371"]
    }
  }
}
```

A corpus is its first segment (the *base*) plus at most one *delta*. `url` is
either `{"template"}` with `{path}` and `{line}` placeholders, or
`{"regex", "template"}` where `{1}` is the regex's first group applied to the
path (the Discourse archive maps `...-id1234.md` to `https://discourse.slicer.org/t/1234`).
`generated_at` only changes when something else in the manifest does.

## head.json.gz

gzip of a JSON object:

| key | meaning |
|---|---|
| `kind` | `"base"` or `"delta"` |
| `base` | for a delta, the id of the base it applies to |
| `n_docs`, `total_len` | document count and total token count of this segment |
| `docs.path` | paths relative to the corpus root, sorted; a doc's index is its position |
| `docs.hash` | first 12 hex digits of SHA-1 of the raw text (change detection) |
| `docs.len` | token count of each doc (BM25 document length) |
| `docs.text_size` | byte length of each doc's member in `texts.pack` (offsets are prefix sums) |
| `terms` | sorted unique terms joined by `\n` |
| `df` | per term: number of docs in this segment containing it |
| `post_size` | per term: byte length of its postings in `postings.bin` (offsets are prefix sums) |
| `tomb` | delta only: `{docs, total_len, terms, df}` — base doc indices this delta supersedes, their total token count, and how many of them contain each term |

## postings.bin

For each term, in `terms` order: `df` pairs of unsigned LEB128 varints
`(doc, tf)`. The first `doc` is absolute, later ones are gaps from the
previous doc. `tf` is the term's count in the doc.

## texts.pack

For each doc, in order: one gzip member holding the raw file text in UTF-8
(decoded from the file with errors replaced), which is what `read_file`
returns and what snippets are cut from.

## Scoring

Tokenization is `bm25_lib.tokenize` applied to `path + "\n" + text`, where
`text` is the raw text, or for Discourse the text with HTML tags stripped.

For a corpus with segments S₀ (base) … Sₙ:

- N = Σ n_docs − Σ |tomb.docs|; avgdl = (Σ total_len − Σ tomb.total_len) / N
- df(t) = Σ df_S(t) − Σ tomb.df(t)
- docs listed in any `tomb.docs` are skipped in S₀
- score(q, d) = Σ over query tokens t (duplicates included) of
  f32(f32(ln(1 + (N − df + 0.5)/(df + 0.5))) · tf / (k1·((1 − b) + b·dl/avgdl) + tf)),
  accumulated in float32

This reproduces bm25s's "lucene" scores for a full rebuild exactly, whether or
not the corpus has a delta.

## vhead.json.gz, vectors.i8, centroids.i8

Chunks are `vector_lib.chunk_lines` of the indexed text, embedded as
`path + "\n\n" + chunk`, unit-normalized.

| vhead key | meaning |
|---|---|
| `dim`, `n_chunks`, `nlist` | embedding size, chunk count, IVF list count |
| `list_size` | chunks per list; rows are stored grouped by list |
| `doc`, `l0`, `l1` | per row: doc index, first and last line (1-based) |
| `scale` | per-dimension float32 scale: value ≈ int8 × scale |

`vectors.i8` is `n_chunks × dim` int8, row-major, in list order.
`centroids.i8` is `nlist × dim` int8 with the same scale (spherical k-means).
A query q is scored as Σⱼ int8ⱼ · (qⱼ·scaleⱼ); a client scores the centroids,
reads the best `nprobe` lists, and skips rows whose doc is tombstoned.
