"""Static, range-request-friendly search index for slicer-skill ("format 1").

The local indexes (.bm25-index/, .vector-index/) are built for a process that
has the whole corpus on disk. This format is built for clients that only have
HTTP: a browser tab or an MCP server that fetches what each query needs from a
bucket with Range requests and caches it. See static-index/FORMAT.md for the
full description; the short version:

  manifest.json                    the only file rewritten in place; lists the
                                   segments that make up each corpus
  seg/<corpus>/<id>/head.json.gz   doc table, term dictionary, BM25 stats
  seg/<corpus>/<id>/postings.bin   varint (doc-gap, tf) pairs, in term order
  seg/<corpus>/<id>/texts.pack     one gzip member per doc: the raw file text
  seg/<corpus>/<id>/vhead.json.gz  chunk table, IVF list sizes, int8 scales
  seg/<corpus>/<id>/vectors.i8     int8 chunk embeddings grouped by IVF list
  seg/<corpus>/<id>/centroids.i8   int8 IVF centroids (only when nlist > 1)

Segment directories are named by a hash of their contents, so they never
change once written and can be cached forever by CDNs and browsers.

BM25 is stored as raw term frequencies plus document lengths, not as
precomputed scores. IDF and the average document length are computed at query
time from per-segment statistics. That is what lets a corpus be split into a
large, rarely rebuilt *base* segment plus a small *delta* segment: adding or
changing a document only rewrites the delta, and the delta's tombstones
(base documents it supersedes, with the per-term document counts they
contributed) keep the combined scores identical to a full rebuild.

This module holds the writer used by build_static_index.py and a reference
reader/searcher used by the tests to check the JavaScript client against.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import shutil
import tempfile
import urllib.error
import urllib.request
from array import array
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import numpy as np

from bm25_lib import tokenize
from vector_lib import EMBED_DIM, EMBED_MODEL, chunk_lines

FORMAT = 1
TOKENIZER_VERSION = 1
# Bumped when the text given to the tokenizer/embedder changes for a corpus
# kind (e.g. a new HTML stripping rule), forcing a rebase.
TEXT_TRANSFORM_VERSION = 1
BM25_PARAMS = {"method": "lucene", "k1": 1.5, "b": 0.75}
IVF_MIN_CHUNKS = 2000        # below this a segment's vectors are one flat list
IVF_TARGET_LIST_SIZE = 100   # chunks per IVF list (~38 KB of int8 rows)


# ─── small helpers ──────────────────────────────────────────────────────────

def gz(data: bytes) -> bytes:
    """Deterministic gzip (fixed mtime) so identical input gives identical bytes."""
    return gzip.compress(data, compresslevel=9, mtime=0)


def json_bytes(obj) -> bytes:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def encode_varints(values: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """LEB128-encode an array of non-negative ints. Returns (bytes, bytes_per_value)."""
    vals = np.asarray(values, dtype=np.uint64)
    nbytes = np.ones(len(vals), dtype=np.int64)
    for k in range(1, 10):
        nbytes += vals >= np.uint64(1 << (7 * k))
    out = np.zeros(int(nbytes.sum()), dtype=np.uint8)
    offs = np.cumsum(nbytes) - nbytes
    for k in range(int(nbytes.max(initial=1))):
        mask = nbytes > k
        byte = (vals[mask] >> np.uint64(7 * k)) & np.uint64(0x7F)
        cont = (nbytes[mask] > k + 1).astype(np.uint64) << np.uint64(7)
        out[offs[mask] + k] = (byte | cont).astype(np.uint8)
    return out, nbytes


def decode_varints(buf: bytes) -> list[int]:
    res: list[int] = []
    v = shift = 0
    for byte in buf:
        v |= (byte & 0x7F) << shift
        if byte & 0x80:
            shift += 7
        else:
            res.append(v)
            v = shift = 0
    return res


def py_splitlines(text: str) -> list[str]:
    return text.splitlines()


# ─── documents ──────────────────────────────────────────────────────────────

@dataclass
class Doc:
    path: str   # path relative to the corpus root, '/'-separated
    raw: str    # file text as read (utf-8, errors=replace): what read_file returns
    text: str   # text given to the tokenizer and embedder (raw, or HTML-stripped)

    @property
    def hash(self) -> str:
        return hashlib.sha1(self.raw.encode("utf-8")).hexdigest()[:12]


def searchable_text(doc_path: str, text: str) -> str:
    """Same as build_bm25.make_searchable_text: path tokens are searchable."""
    return f"{doc_path}\n{text}"


def searchable_chunk(doc_path: str, chunk_text: str) -> str:
    """Same as build_vector.make_searchable_chunk."""
    return f"{doc_path}\n\n{chunk_text}"


# ─── embeddings (cached by chunk text) ──────────────────────────────────────

class EmbeddingCache:
    """Embeddings keyed by a hash of (model, text), persisted as two .npy files.

    Every vector a segment uses is read back from the cache, including ones
    computed in this run. Batch padding makes fastembed's output differ in the
    last bits between runs; reading from the cache makes a rebuild of unchanged
    input produce byte-identical segments (and so the same segment id).
    """

    def __init__(self, directory: Path | None, model: str = EMBED_MODEL):
        self.directory = directory
        self.model_name = model
        self._rows: dict[bytes, np.ndarray] = {}
        self._dirty = False
        self._model = None
        if directory is not None:
            keys_f, vecs_f = directory / "keys.npy", directory / "vecs.npy"
            if keys_f.exists() and vecs_f.exists():
                keys = np.load(keys_f)
                vecs = np.load(vecs_f)
                for k, v in zip(keys, vecs):
                    self._rows[k.tobytes()] = v

    def key(self, text: str) -> bytes:
        return hashlib.sha256(f"{self.model_name}\n{text}".encode("utf-8")).digest()[:16]

    def __len__(self) -> int:
        return len(self._rows)

    def put(self, text: str, vec: np.ndarray) -> None:
        k = self.key(text)
        if k not in self._rows:
            self._rows[k] = np.asarray(vec, dtype=np.float32)
            self._dirty = True

    def embed(self, texts: list[str], log=print) -> np.ndarray:
        keys = [self.key(t) for t in texts]
        missing = sorted({i for i, k in enumerate(keys) if k not in self._rows},
                         key=lambda i: i)
        # de-duplicate identical texts among the misses
        todo: dict[bytes, int] = {}
        for i in missing:
            todo.setdefault(keys[i], i)
        if todo:
            from vector_lib import embed_batches
            if self._model is None:
                from fastembed import TextEmbedding
                self._model = TextEmbedding(self.model_name)
            idx = list(todo.values())
            log(f"    embedding {len(idx)} new chunks ({len(texts) - len(missing)} cached)")
            vecs = embed_batches([texts[i] for i in idx], self._model, batch_size=64)
            for i, v in zip(idx, vecs):
                self._rows[keys[i]] = v.astype(np.float32)
            self._dirty = True
        if not texts:
            return np.zeros((0, EMBED_DIM), dtype=np.float32)
        return np.stack([self._rows[k] for k in keys]).astype(np.float32)

    def save(self) -> None:
        if self.directory is None or not self._dirty:
            return
        self.directory.mkdir(parents=True, exist_ok=True)
        keys = np.frombuffer(b"".join(self._rows.keys()), dtype=np.uint8).reshape(-1, 16)
        vecs = np.stack(list(self._rows.values())).astype(np.float32)
        np.save(self.directory / "keys.npy", keys)
        np.save(self.directory / "vecs.npy", vecs)
        self._dirty = False


# ─── vectors: quantization and IVF ──────────────────────────────────────────

def int8_scale(vectors: np.ndarray) -> np.ndarray:
    """Per-dimension scale so that round(v / scale) fits in [-127, 127]."""
    if len(vectors) == 0:
        return np.full(EMBED_DIM, 1.0 / 127, dtype=np.float32)
    m = np.abs(vectors).max(axis=0)
    return (np.maximum(m, 1e-8) / 127.0).astype(np.float32)


def quantize(vectors: np.ndarray, scale: np.ndarray) -> np.ndarray:
    return np.clip(np.rint(vectors / scale), -127, 127).astype(np.int8)


def spherical_kmeans(x: np.ndarray, k: int, iters: int = 20, seed: int = 0,
                     batch: int = 16384) -> tuple[np.ndarray, np.ndarray]:
    """Cosine k-means on unit vectors. Returns (centroids [k, d], assignment [n])."""
    rng = np.random.default_rng(seed)
    n = len(x)
    centroids = x[rng.choice(n, size=k, replace=False)].copy()
    assign = np.zeros(n, dtype=np.int64)
    for _ in range(iters):
        for s in range(0, n, batch):
            assign[s:s + batch] = np.argmax(x[s:s + batch] @ centroids.T, axis=1)
        sums = np.zeros_like(centroids)
        np.add.at(sums, assign, x)
        counts = np.bincount(assign, minlength=k)
        empty = counts == 0
        if empty.any():  # re-seed empty lists from random points
            sums[empty] = x[rng.choice(n, size=int(empty.sum()), replace=False)]
        norms = np.linalg.norm(sums, axis=1, keepdims=True)
        centroids = sums / np.maximum(norms, 1e-12)
    for s in range(0, n, batch):
        assign[s:s + batch] = np.argmax(x[s:s + batch] @ centroids.T, axis=1)
    return centroids.astype(np.float32), assign


# ─── segment writer ─────────────────────────────────────────────────────────

@dataclass
class Tombstones:
    """Base documents a delta supersedes, and what they contributed to BM25 stats."""
    docs: list[int]
    total_len: int
    df: dict[str, int]

    def to_json(self) -> dict:
        terms = sorted(self.df)
        return {"docs": sorted(self.docs), "total_len": self.total_len,
                "terms": "\n".join(terms), "df": [self.df[t] for t in terms]}


def _write(path: Path, data: bytes) -> None:
    path.write_bytes(data)


def segment_id(directory: Path) -> str:
    """A segment's content address: its directory name, from its file names and contents."""
    h = hashlib.sha256()
    for p in sorted(directory.iterdir()):
        h.update(p.name.encode() + b"\0" + hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()[:20]


def build_segment(out_root: Path, corpus: str, kind: str, docs: list[Doc], *,
                  base_id: str | None = None, tomb: Tombstones | None = None,
                  embedder: EmbeddingCache | None = None, log=print) -> dict:
    """Write one segment for `docs` (sorted by path) and return its summary.

    The directory is first written to a temp dir, then renamed to
    seg/<corpus>/<id> where id hashes the contents.
    """
    docs = sorted(docs, key=lambda d: d.path)
    seg_parent = out_root / "seg" / corpus
    seg_parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".tmp-", dir=seg_parent))

    # ── lexical: tokenize, count, sort by (term, doc)
    vocab: dict[str, int] = {}
    t_ids, d_ids, tfs = array("I"), array("I"), array("I")
    lens: list[int] = []
    for i, d in enumerate(docs):
        toks = tokenize(searchable_text(d.path, d.text))
        lens.append(len(toks))
        for term, tf in Counter(toks).items():
            tid = vocab.get(term)
            if tid is None:
                tid = vocab[term] = len(vocab)
            t_ids.append(tid)
            d_ids.append(i)
            tfs.append(tf)
    terms = sorted(vocab)
    rank = np.empty(len(vocab), dtype=np.int64)
    for r, term in enumerate(terms):
        rank[vocab[term]] = r
    T = rank[np.frombuffer(t_ids, dtype=np.uint32)] if len(t_ids) else np.zeros(0, np.int64)
    D = np.frombuffer(d_ids, dtype=np.uint32).astype(np.int64)
    F = np.frombuffer(tfs, dtype=np.uint32).astype(np.int64)
    order = np.lexsort((D, T))
    T, D, F = T[order], D[order], F[order]
    df = np.bincount(T, minlength=len(terms)).astype(np.int64)
    starts = np.cumsum(df) - df
    gaps = D.copy()
    if len(gaps):
        gaps[1:] -= D[:-1]
        gaps[starts[df > 0]] = D[starts[df > 0]]
    pairs = np.empty(2 * len(D), dtype=np.int64)
    pairs[0::2], pairs[1::2] = gaps, F
    post_bytes, nb = encode_varints(pairs)
    pair_bytes = nb[0::2] + nb[1::2]
    post_size = (np.add.reduceat(pair_bytes, starts) if len(terms) else np.zeros(0, np.int64))
    _write(tmp / "postings.bin", post_bytes.tobytes())

    # ── texts: one gzip member per doc, raw file text
    text_sizes: list[int] = []
    with (tmp / "texts.pack").open("wb") as f:
        for d in docs:
            blob = gz(d.raw.encode("utf-8"))
            text_sizes.append(len(blob))
            f.write(blob)

    head = {
        "format": FORMAT,
        "corpus": corpus,
        "kind": kind,
        "base": base_id,
        "tokenizer_version": TOKENIZER_VERSION,
        "n_docs": len(docs),
        "total_len": int(sum(lens)),
        "docs": {
            "path": [d.path for d in docs],
            "hash": [d.hash for d in docs],
            "len": lens,
            "text_size": text_sizes,
        },
        "terms": "\n".join(terms),
        "df": df.tolist(),
        "post_size": [int(x) for x in post_size],
        "tomb": tomb.to_json() if tomb else None,
    }
    _write(tmp / "head.json.gz", gz(json_bytes(head)))

    # ── vectors
    n_chunks = nlist = 0
    if embedder is not None:
        chunk_doc, chunk_l0, chunk_l1, chunk_texts = [], [], [], []
        for i, d in enumerate(docs):
            for l0, l1, body in chunk_lines(d.text):
                chunk_doc.append(i)
                chunk_l0.append(l0)
                chunk_l1.append(l1)
                chunk_texts.append(searchable_chunk(d.path, body))
        n_chunks = len(chunk_texts)
        vecs = embedder.embed(chunk_texts, log=log)
        scale = int8_scale(vecs)
        if n_chunks >= IVF_MIN_CHUNKS:
            nlist = max(2, round(n_chunks / IVF_TARGET_LIST_SIZE))
            log(f"    k-means: {n_chunks} chunks -> {nlist} lists")
            centroids, assign = spherical_kmeans(vecs, nlist)
            _write(tmp / "centroids.i8", quantize(centroids, scale).tobytes())
        else:
            nlist = 1
            assign = np.zeros(n_chunks, dtype=np.int64)
        order = np.lexsort((np.arange(n_chunks), assign))  # by list, stable
        list_size = np.bincount(assign, minlength=nlist)
        _write(tmp / "vectors.i8", quantize(vecs[order], scale).tobytes())
        vhead = {
            "format": FORMAT,
            "model": embedder.model_name,
            "dim": EMBED_DIM,
            "n_chunks": n_chunks,
            "nlist": nlist,
            "list_size": list_size.tolist(),
            "doc": [chunk_doc[j] for j in order],
            "l0": [chunk_l0[j] for j in order],
            "l1": [chunk_l1[j] for j in order],
            "scale": [float(s) for s in scale],
        }
        _write(tmp / "vhead.json.gz", gz(json_bytes(vhead)))

    # ── content address
    files = {p.name: p.stat().st_size for p in sorted(tmp.iterdir())}
    seg_id = segment_id(tmp)
    final = seg_parent / seg_id
    if final.exists():
        shutil.rmtree(tmp)
    else:
        tmp.rename(final)
    return {"id": seg_id, "path": f"seg/{corpus}/{seg_id}", "kind": kind,
            "n_docs": len(docs), "n_chunks": n_chunks, "nlist": nlist,
            "bytes": files}


# ─── reader (reference implementation for tests and the builder) ────────────

class Store:
    def read(self, rel: str) -> bytes:
        raise NotImplementedError

    def read_range(self, rel: str, start: int, end: int) -> bytes:
        raise NotImplementedError


class LocalStore(Store):
    def __init__(self, root: Path):
        self.root = Path(root)

    def read(self, rel: str) -> bytes:
        return (self.root / rel).read_bytes()

    def read_range(self, rel: str, start: int, end: int) -> bytes:
        with (self.root / rel).open("rb") as f:
            f.seek(start)
            return f.read(end - start)

    def exists(self, rel: str) -> bool:
        return (self.root / rel).exists()


class HttpStore(Store):
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")

    def _get(self, rel: str, headers: dict) -> bytes:
        req = urllib.request.Request(f"{self.base}/{rel}", headers=headers)
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.read()

    def read(self, rel: str) -> bytes:
        return self._get(rel, {})

    def read_range(self, rel: str, start: int, end: int) -> bytes:
        data = self._get(rel, {"Range": f"bytes={start}-{end - 1}"})
        if len(data) > end - start:  # server ignored Range
            data = data[start:end]
        return data


def open_store(location: str | Path) -> Store:
    s = str(location)
    if s.startswith("http://") or s.startswith("https://"):
        return HttpStore(s)
    return LocalStore(Path(s))


def read_manifest(store: Store) -> dict | None:
    try:
        return json.loads(store.read("manifest.json"))
    except (OSError, ValueError, urllib.error.URLError):
        return None


class Segment:
    def __init__(self, store: Store, seg_path: str):
        self.store = store
        self.path = seg_path
        self.id = seg_path.rsplit("/", 1)[-1]
        self.head = json.loads(gzip.decompress(store.read(f"{seg_path}/head.json.gz")))
        h = self.head
        terms = h["terms"].split("\n") if h["terms"] else []
        self.term_index = {t: i for i, t in enumerate(terms)}
        self.df = h["df"]
        size = h["post_size"]
        self.post_off = [0] * (len(size) + 1)
        for i, s in enumerate(size):
            self.post_off[i + 1] = self.post_off[i] + s
        docs = h["docs"]
        self.paths: list[str] = docs["path"]
        self.lens: list[int] = docs["len"]
        self.text_off = [0] * (len(docs["text_size"]) + 1)
        for i, s in enumerate(docs["text_size"]):
            self.text_off[i + 1] = self.text_off[i] + s
        tomb = h.get("tomb")
        if tomb:
            tt = tomb["terms"].split("\n") if tomb["terms"] else []
            self.tomb_docs = set(tomb["docs"])
            self.tomb_len = tomb["total_len"]
            self.tomb_df = dict(zip(tt, tomb["df"]))
        else:
            self.tomb_docs, self.tomb_len, self.tomb_df = set(), 0, {}
        self._vhead = None

    def postings(self, term: str) -> list[tuple[int, int]]:
        i = self.term_index.get(term)
        if i is None:
            return []
        vals = decode_varints(self.store.read_range(
            f"{self.path}/postings.bin", self.post_off[i], self.post_off[i + 1]))
        out, doc = [], 0
        for j in range(0, len(vals), 2):
            doc = vals[j] if j == 0 else doc + vals[j]
            out.append((doc, vals[j + 1]))
        return out

    def text(self, doc: int) -> str:
        blob = self.store.read_range(f"{self.path}/texts.pack",
                                     self.text_off[doc], self.text_off[doc + 1])
        return gzip.decompress(blob).decode("utf-8")

    @property
    def vhead(self) -> dict | None:
        if self._vhead is None:
            try:
                self._vhead = json.loads(gzip.decompress(
                    self.store.read(f"{self.path}/vhead.json.gz")))
            except (OSError, urllib.error.URLError):
                self._vhead = {}
        return self._vhead or None


@dataclass
class Hit:
    path: str
    score: float
    line: int
    snippet: str
    seg: int
    doc: int


class StaticCorpus:
    """Reference search over one corpus of a bundle (mirrors the JS client)."""

    def __init__(self, store: Store, manifest: dict, corpus: str):
        self.store = store
        self.manifest = manifest
        self.name = corpus
        self.info = manifest["corpora"][corpus]
        self.segments = [Segment(store, p) for p in self.info["segments"]]
        # tombstones in a later segment apply to the base (segment 0)
        self.dead: list[set[int]] = [set() for _ in self.segments]
        for s in self.segments[1:]:
            self.dead[0] |= s.tomb_docs
        self.n_docs = sum(s.head["n_docs"] for s in self.segments) - sum(
            len(s.tomb_docs) for s in self.segments)
        total = sum(s.head["total_len"] for s in self.segments) - sum(
            s.tomb_len for s in self.segments)
        self.avgdl = total / self.n_docs if self.n_docs else 0.0

    def df(self, term: str) -> int:
        n = 0
        for s in self.segments:
            i = s.term_index.get(term)
            if i is not None:
                n += s.df[i]
            n -= s.tomb_df.get(term, 0)
        return n

    def bm25_scores(self, query: str) -> dict[tuple[int, int], float]:
        k1, b = BM25_PARAMS["k1"], BM25_PARAMS["b"]
        N, avgdl = self.n_docs, self.avgdl
        f32 = np.float32
        scores: dict[tuple[int, int], np.float32] = {}
        post_cache: dict[tuple[int, str], list] = {}
        for term in tokenize(query):  # duplicates kept, like bm25s
            df = self.df(term)
            if df <= 0:
                continue
            idf = f32(math.log(1 + (N - df + 0.5) / (df + 0.5)))
            for si, s in enumerate(self.segments):
                key = (si, term)
                if key not in post_cache:
                    post_cache[key] = s.postings(term)
                dead = self.dead[si]
                for doc, tf in post_cache[key]:
                    if doc in dead:
                        continue
                    dl = s.lens[doc]
                    tfc = tf / (k1 * ((1 - b) + b * dl / avgdl) + tf)
                    contrib = f32(float(idf) * tfc)
                    scores[(si, doc)] = f32(scores.get((si, doc), f32(0)) + contrib)
        return {k: float(v) for k, v in scores.items()}

    def search_lexical(self, query: str, top_k: int = 10, snippet_lines: int = 5,
                       with_snippets: bool = True) -> list[Hit]:
        scores = self.bm25_scores(query)
        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:top_k]
        qset = set(tokenize(query))
        hits = []
        for (si, doc), score in ranked:
            s = self.segments[si]
            line, snip = (best_snippet(s.text(doc), qset, snippet_lines)
                          if with_snippets else (0, ""))
            hits.append(Hit(s.paths[doc], score, line, snip, si, doc))
        return hits


    def search_vector(self, qvec: np.ndarray, top_k: int = 10, nprobe: int | None = None,
                      file_dedup: bool = True, with_snippets: bool = True) -> list[Hit]:
        """IVF search over int8 vectors. nprobe=None probes every list (exact on int8)."""
        cands: list[tuple[float, int, int]] = []  # (score, seg, chunk)
        for si, s in enumerate(self.segments):
            vh = s.vhead
            if not vh:
                continue
            dim = vh["dim"]
            qs = qvec.astype(np.float32) * np.asarray(vh["scale"], dtype=np.float32)
            sizes = np.asarray(vh["list_size"], dtype=np.int64)
            starts = np.concatenate([[0], np.cumsum(sizes)])
            if vh["nlist"] > 1 and nprobe is not None and nprobe < vh["nlist"]:
                cents = np.frombuffer(s.store.read(f"{s.path}/centroids.i8"),
                                      dtype=np.int8).reshape(-1, dim)
                lists = np.argsort(-(cents.astype(np.float32) @ qs), kind="stable")[:nprobe]
            else:
                lists = range(vh["nlist"])
            dead = self.dead[si]
            for li in lists:
                a, b = int(starts[li]), int(starts[li + 1])
                if a == b:
                    continue
                rows = np.frombuffer(s.store.read_range(f"{s.path}/vectors.i8", a * dim, b * dim),
                                     dtype=np.int8).reshape(-1, dim)
                sc = rows.astype(np.float32) @ qs
                for r in range(b - a):
                    c = a + r
                    if vh["doc"][c] in dead:
                        continue
                    cands.append((float(sc[r]), si, c))
        cands.sort(key=lambda t: (-t[0], t[1], t[2]))
        oversample = top_k * 5 if file_dedup else top_k
        hits: list[Hit] = []
        seen: set[str] = set()
        for score, si, c in cands[:oversample]:
            s = self.segments[si]
            vh = s.vhead
            doc = vh["doc"][c]
            path = s.paths[doc]
            if file_dedup and path in seen:
                continue
            seen.add(path)
            snip = (read_lines(s.text(doc), vh["l0"][c], vh["l1"][c])
                    if with_snippets else "")
            hits.append(Hit(path, score, vh["l0"][c], snip, si, doc))
            if len(hits) >= top_k:
                break
        return hits


def read_lines(text: str, line_start: int, line_end: int, max_lines: int = 8) -> str:
    """Same rules as vector_lib._read_lines, on text instead of a file path."""
    lines = text.splitlines()
    if not lines:
        return ""
    start = max(0, line_start - 1)
    end = min(len(lines), start + min(max_lines, line_end - line_start + 1))
    return "\n".join(lines[start:end])


def best_snippet(text: str, query_tokens: set[str], n_lines: int) -> tuple[int, str]:
    """Same rules as bm25_lib._best_snippet, on text instead of a file path."""
    lines = text.splitlines()
    if not lines:
        return (0, "")
    best_idx, best_score = -1, 0
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        s = len(set(tokenize(line)) & query_tokens)
        if s > best_score:
            best_score, best_idx = s, i
    if best_idx < 0:
        for i, line in enumerate(lines):
            if line.strip():
                best_idx = i
                break
        if best_idx < 0:
            return (0, "")
    half = n_lines // 2
    start = max(0, best_idx - half)
    end = min(len(lines), start + n_lines)
    start = max(0, end - n_lines)
    return (best_idx + 1, "\n".join(lines[start:end]))


def tombstones_for(base: Segment, doc_indices: Iterable[int],
                   index_text) -> Tombstones:
    """Compute what the given base docs contributed to df and total length.

    `index_text(path, raw)` must reproduce the text the base was built from.
    """
    docs = sorted(set(doc_indices))
    df: Counter = Counter()
    total = 0
    for i in docs:
        path = base.paths[i]
        raw = base.text(i)
        toks = tokenize(searchable_text(path, index_text(path, raw)))
        total += len(toks)
        assert len(toks) == base.lens[i], f"tombstone length mismatch for {path}"
        df.update(set(toks))
    return Tombstones(docs=docs, total_len=total, df=dict(df))
