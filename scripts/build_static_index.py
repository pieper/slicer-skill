#!/usr/bin/env python3
"""Build (or incrementally update) the static search bundle for slicer-skill.

The bundle is a directory of plain files meant to be synced to a bucket and
searched over HTTP Range requests by static-index/js (see
static-index/FORMAT.md). Run with the workspace's .venv:

    .venv/bin/python scripts/build_static_index.py --out static-bundle
    .venv/bin/python scripts/build_static_index.py --out static-bundle \\
        --prev https://index.example.org/slicer-skill   # incremental vs published

Each corpus is a *base* segment plus, when anything changed since the base was
built, one *delta* segment holding the added/changed documents and tombstones
for the base documents they replace. The delta is rebuilt from scratch every
run (it is small); the base is only rebuilt when the delta would exceed
--rebase-fraction of it, when the format/tokenizer/model changes, or on
--rebase. Segment directories are content-addressed, so a run with no changes
writes nothing new and leaves every cached file valid.

Only new segment directories and manifest.json are written to --out; segments
reused from --prev are referenced, not copied. Upload seg/ first and
manifest.json last so readers never see a manifest pointing at missing files.
"""

from __future__ import annotations

import argparse
import calendar
import json
import os
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_bm25 import (  # noqa: E402 — same file walkers and limits as the local indexes
    MAX_FILE_BYTES,
    iter_discourse_files,
    iter_source_files,
    strip_html,
)
from static_index_lib import (  # noqa: E402
    BM25_PARAMS,
    EMBED_DIM,
    EMBED_MODEL,
    FORMAT,
    TEXT_TRANSFORM_VERSION,
    TOKENIZER_VERSION,
    Doc,
    EmbeddingCache,
    Segment,
    build_segment,
    chunk_lines,
    open_store,
    read_manifest,
    searchable_chunk,
    tombstones_for,
)

WORKSPACE = Path(__file__).resolve().parent.parent

# name → (root relative to the workspace, kind, label shown to agents).
# Labels match slicer-skill-search-mcp.py so tool descriptions read the same.
CORPORA = {
    "source": ("slicer-source", "source",
               "the Slicer source tree — C++ headers/sources, Python modules, "
               "CMake, and developer docs"),
    "discourse": ("slicer-discourse", "discourse",
                  "the Slicer Discourse forum archive — community threads as "
                  "rendered Markdown"),
    "ctk": ("slicer-dependencies/CTK", "source",
            "the CTK (Common Toolkit) source — Qt widgets, DICOM utilities, and "
            "core abstractions used throughout Slicer's UI layer"),
    "vtkaddon": ("slicer-dependencies/vtkAddon", "source",
                 "Slicer's vtkAddon library — VTK extensions shipped with Slicer "
                 "(markups helpers, volume rendering utilities, etc.)"),
    "slicerexecutionmodel": ("slicer-dependencies/SlicerExecutionModel", "source",
                             "SlicerExecutionModel — the framework for Slicer "
                             "command-line modules (GenerateCLP, parameter XML "
                             "descriptions, CLI plumbing)"),
}


def log(msg: str) -> None:
    print(msg, flush=True)


def index_text_for(kind: str):
    if kind == "discourse":
        return lambda _path, raw: strip_html(raw)
    return lambda _path, raw: raw


def load_docs(root: Path, kind: str) -> list[Doc]:
    walker = iter_discourse_files if kind == "discourse" else iter_source_files
    transform = index_text_for(kind)
    docs = []
    for p in walker(root):
        try:
            if p.stat().st_size > MAX_FILE_BYTES:
                continue
            raw = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = p.relative_to(root).as_posix()
        docs.append(Doc(rel, raw, transform(rel, raw)))
    docs.sort(key=lambda d: d.path)
    return docs


def git_info(root: Path) -> tuple[str | None, str | None]:
    def run(*args):
        try:
            return subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                                  text=True, check=True).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            return None
    url = run("remote", "get-url", "origin")
    if url:
        if url.startswith("git@github.com:"):
            url = "https://github.com/" + url[len("git@github.com:"):]
        url = url.removesuffix(".git")
    return url, run("rev-parse", "HEAD")


def url_spec(kind: str, repo: str | None, commit: str | None) -> dict | None:
    if kind == "discourse":
        return {"regex": r"-id(\d+)\.md$", "template": "https://discourse.slicer.org/t/{1}"}
    if repo and commit and "github.com" in repo:
        return {"template": f"{repo}/blob/{commit}/{{path}}#L{{line}}"}
    return None


def seed_embedding_cache(cache: EmbeddingCache, vec_dir: Path, root: Path,
                         docs: list[Doc]) -> int:
    """Reuse vectors from a local .vector-index/<corpus> for unchanged files.

    Only files whose chunking matches exactly and whose mtime predates that
    index's build are reused, so a stale vector never enters the cache.
    """
    manifest_f = vec_dir / "manifest.json"
    if not manifest_f.exists():
        return 0
    meta = json.loads(manifest_f.read_text())
    if meta.get("embed_model") != cache.model_name:
        return 0
    built = calendar.timegm(time.strptime(meta["built_at"], "%Y-%m-%dT%H:%M:%SZ"))
    vecs = np.load(vec_dir / "vectors.npy", mmap_mode="r")
    rows: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
    with (vec_dir / "chunks.jsonl").open() as f:
        for i, line in enumerate(f):
            c = json.loads(line)
            rows[c["path"]].append((c["l0"], c["l1"], i))
    added = 0
    for d in docs:
        mine = chunk_lines(d.text)
        old = rows.get(d.path)
        if not old or [(a, b) for a, b, _ in mine] != [(a, b) for a, b, _ in old]:
            continue
        try:
            if os.stat(root / d.path).st_mtime > built:
                continue
        except OSError:
            continue
        for (_, _, body), (_, _, i) in zip(mine, old):
            cache.put(searchable_chunk(d.path, body), np.asarray(vecs[i]))
            added += 1
    return added


def compatible(prev: dict | None, vectors: bool) -> bool:
    if not prev:
        return False
    emb = prev.get("embedding")
    return (prev.get("format") == FORMAT
            and prev.get("tokenizer_version") == TOKENIZER_VERSION
            and prev.get("text_transform_version") == TEXT_TRANSFORM_VERSION
            and prev.get("bm25") == BM25_PARAMS
            and (not vectors or (emb or {}).get("model") == EMBED_MODEL))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, required=True, help="bundle directory to write")
    ap.add_argument("--prev", default=None,
                    help="previous bundle (directory or https URL); default: --out if it "
                         "already has a manifest.json")
    ap.add_argument("--corpus", action="append",
                    help="corpora to (re)build; default: all whose roots exist. "
                         "Others are carried over from --prev.")
    ap.add_argument("--root", action="append", default=[], metavar="NAME=PATH",
                    help="override a corpus root directory")
    ap.add_argument("--extra", action="append", default=[], metavar="NAME=PATH",
                    help="also index a source-style corpus at PATH under NAME (repeatable)")
    ap.add_argument("--rebase", action="store_true", help="rebuild base segments")
    ap.add_argument("--rebase-fraction", type=float, default=0.15,
                    help="rebuild the base when the delta would touch more than this "
                         "fraction of its documents (default 0.15)")
    ap.add_argument("--no-vectors", action="store_true", help="lexical only")
    ap.add_argument("--emb-cache", type=Path, default=WORKSPACE / ".static-index-emb-cache",
                    help="embedding cache directory (persist it between CI runs)")
    ap.add_argument("--seed-vector-index", type=Path, default=None,
                    help="seed the embedding cache from a local .vector-index/ directory")
    ap.add_argument("--report", type=Path, default=None,
                    help="write a JSON summary (new segments, cache growth) for CI")
    args = ap.parse_args()

    corpora = dict(CORPORA)
    roots = {name: WORKSPACE / rel for name, (rel, _, _) in corpora.items()}
    for spec in args.root:
        name, _, path = spec.partition("=")
        roots[name] = Path(path).expanduser()
    for spec in args.extra:
        name, _, path = spec.partition("=")
        name = name.strip().lower()
        if not name or not path or name in CORPORA:
            ap.error(f"--extra must be NAME=PATH with a new NAME, got {spec!r}")
        corpora[name] = (path, "source", f"the {name} source tree")
        roots[name] = Path(path).expanduser()

    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)
    prev_loc = args.prev or (str(out) if (out / "manifest.json").exists() else None)
    prev_store = open_store(prev_loc) if prev_loc else None
    prev = read_manifest(prev_store) if prev_store else None
    if prev_loc and not prev:
        log(f"no readable manifest at {prev_loc}; building from scratch")
    vectors = not args.no_vectors
    can_reuse = compatible(prev, vectors)
    if prev and not can_reuse:
        log("previous bundle uses a different format/tokenizer/model: rebasing everything")

    cache = EmbeddingCache(args.emb_cache) if vectors else None
    cache_before = len(cache) if cache is not None else 0
    if cache is not None:
        log(f"embedding cache: {cache_before} vectors in {args.emb_cache}")

    unknown = set(args.corpus or []) - set(corpora)
    if unknown:
        ap.error(f"unknown corpus: {', '.join(sorted(unknown))}")
    selected = args.corpus or [n for n in corpora if roots[n].exists()]
    corpora_out: dict[str, dict] = {}
    written: list[dict] = []
    t_start = time.time()

    for name, (_, kind, label) in corpora.items():
        prev_entry = (prev or {}).get("corpora", {}).get(name)
        if name not in selected or not roots[name].exists():
            if prev_entry and can_reuse:
                corpora_out[name] = prev_entry
                log(f"[{name}] carried over from previous bundle")
            continue

        t0 = time.time()
        root = roots[name]
        docs = load_docs(root, kind)
        repo, commit = git_info(root)
        log(f"[{name}] {len(docs)} documents from {root} ({commit[:10] if commit else 'no git'})")
        if cache is not None and args.seed_vector_index:
            n = seed_embedding_cache(cache, args.seed_vector_index / name, root, docs)
            if n:
                log(f"[{name}] seeded {n} cached vectors from {args.seed_vector_index / name}")

        segments: list[str] = []
        base = None
        if can_reuse and prev_entry and not args.rebase:
            base = Segment(prev_store, prev_entry["segments"][0])
            if base.head.get("kind") != "base":
                base = None
        if base is not None:
            base_idx = {p: i for i, p in enumerate(base.paths)}
            base_hash = base.head["docs"]["hash"]
            current = {d.path for d in docs}
            changed = [d for d in docs
                       if d.path not in base_idx or base_hash[base_idx[d.path]] != d.hash]
            removed = [i for p, i in base_idx.items() if p not in current]
            superseded = [base_idx[d.path] for d in changed if d.path in base_idx]
            touched = len(changed) + len(removed)
            log(f"[{name}] vs base {base.id}: {len(changed)} added/changed, "
                f"{len(removed)} removed")
            if touched > args.rebase_fraction * base.head["n_docs"]:
                log(f"[{name}] delta would touch {touched} docs "
                    f"(> {args.rebase_fraction:.0%} of base): rebasing")
                base = None
            elif touched == 0:
                segments = [base.path]
            else:
                tomb = tombstones_for(base, removed + superseded, index_text_for(kind))
                seg = build_segment(out, name, "delta", changed, base_id=base.id,
                                    tomb=tomb, embedder=cache, log=log)
                written.append(seg)
                segments = [base.path, seg["path"]]
        if base is None:
            seg = build_segment(out, name, "base", docs, embedder=cache, log=log)
            written.append(seg)
            segments = [seg["path"]]

        corpora_out[name] = {
            "label": label,
            "kind": kind,
            "repo": repo,
            "commit": commit,
            "url": url_spec(kind, repo, commit),
            "n_docs": len(docs),
            "segments": segments,
        }
        log(f"[{name}] segments: {', '.join(s.rsplit('/', 1)[-1] for s in segments)} "
            f"({time.time() - t0:.0f}s)")

    if cache is not None:
        cache.save()

    manifest = {
        "format": FORMAT,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "tokenizer_version": TOKENIZER_VERSION,
        "text_transform_version": TEXT_TRANSFORM_VERSION,
        "bm25": BM25_PARAMS,
        "embedding": {"model": EMBED_MODEL, "dim": EMBED_DIM} if vectors else None,
        "corpora": corpora_out,
    }
    # Keep the old timestamp when nothing changed, so manifest.json is
    # byte-identical and HTTP revalidation answers 304.
    if prev and {k: v for k, v in prev.items() if k != "generated_at"} == \
            {k: v for k, v in manifest.items() if k != "generated_at"}:
        manifest["generated_at"] = prev["generated_at"]
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n")

    for seg in written:
        mb = sum(seg["bytes"].values()) / 1e6
        log(f"wrote {seg['path']} ({seg['kind']}, {seg['n_docs']} docs, "
            f"{seg['n_chunks']} chunks, {seg['nlist']} lists, {mb:.1f} MB)")
    if not written:
        log("no segment changed")
    if args.report:
        args.report.write_text(json.dumps({
            "new_segments": [seg["path"] for seg in written],
            "embeddings_added": (len(cache) - cache_before) if cache is not None else 0,
            "manifest_changed": prev is None or prev != manifest,
        }, indent=1) + "\n")
    log(f"done in {time.time() - t_start:.0f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
