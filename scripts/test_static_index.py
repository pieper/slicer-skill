#!/usr/bin/env python3
"""Tests for the static index builder and reference reader.

    .venv/bin/python scripts/test_static_index.py          # or: pytest scripts/test_static_index.py

The bm25s parity test also needs a bundle built from the same corpora as the
local .bm25-index/ (set STATIC_INDEX_BUNDLE=<dir>); it is skipped otherwise.
The JavaScript client has its own tests in static-index/js/test/.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from make_static_index_fixtures import FIXTURES, synthetic_versions, write_corpus  # noqa: E402
from static_index_lib import (  # noqa: E402
    StaticCorpus,
    decode_varints,
    encode_varints,
    open_store,
    read_manifest,
)

WORKSPACE = Path(__file__).resolve().parent.parent
BUILDER = WORKSPACE / "scripts" / "build_static_index.py"


def build(out: Path, root: Path, *extra: str) -> dict:
    report = out.parent / f"{out.name}-report.json"
    subprocess.run([sys.executable, str(BUILDER), "--out", str(out), "--extra", f"synthetic={root}",
                    "--corpus", "synthetic", "--no-vectors", "--rebase-fraction", "0.5",
                    "--report", str(report), *extra], check=True, stdout=subprocess.DEVNULL)
    return json.loads(report.read_text())


def corpus(bundle: Path) -> StaticCorpus:
    store = open_store(bundle)
    return StaticCorpus(store, read_manifest(store), "synthetic")


def test_varint_roundtrip():
    vals = np.array([0, 1, 127, 128, 255, 16383, 16384, 2**21, 2**28 + 5, 2**32 - 1, 2**40], dtype=np.uint64)
    data, nbytes = encode_varints(vals)
    assert decode_varints(data.tobytes()) == [int(v) for v in vals]
    assert int(nbytes.sum()) == len(data)


def test_delta_matches_full_rebuild_and_committed_fixture():
    v1, v2, _ = synthetic_versions()
    expected = json.loads((FIXTURES / "synthetic" / "expected.json").read_text())
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        root = tmp / "corpus"
        write_corpus(root, v1)
        build(tmp / "delta", root)
        write_corpus(root, v2)
        report = build(tmp / "delta", root)
        assert len(report["new_segments"]) == 1, "second build writes only a delta"
        build(tmp / "full", root)
        d, f = corpus(tmp / "delta"), corpus(tmp / "full")
        assert len(d.segments) == 2 and len(f.segments) == 1
        assert (d.n_docs, d.avgdl) == (f.n_docs, f.avgdl)
        for i, q in enumerate(expected["queries"]):
            got = [(h.path, h.score, h.line, h.snippet) for h in d.search_lexical(q, 10)]
            full = [(h.path, h.score, h.line, h.snippet) for h in f.search_lexical(q, 10)]
            want = [(h["path"], h["score"], h["line"], h["snippet"])
                    for h in expected["results"]["delta"]["lexical"][i]]
            assert got == full, q
            assert got == want, q


def test_unchanged_rebuild_writes_nothing():
    v1, _, _ = synthetic_versions()
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        write_corpus(tmp / "corpus", v1)
        first = build(tmp / "b", tmp / "corpus")
        manifest = (tmp / "b" / "manifest.json").read_bytes()
        again = build(tmp / "b", tmp / "corpus")
        assert len(first["new_segments"]) == 1
        assert again["new_segments"] == []
        assert (tmp / "b" / "manifest.json").read_bytes() == manifest, "manifest is byte-identical"
        # and an independent build of the same input gives the same segment id
        other = build(tmp / "c", tmp / "corpus")
        assert other["new_segments"] == first["new_segments"]


def test_bm25s_parity_on_real_bundle():
    bundle = os.environ.get("STATIC_INDEX_BUNDLE")
    if not bundle or not (WORKSPACE / ".bm25-index").exists():
        print("  skipped: set STATIC_INDEX_BUNDLE and build .bm25-index/ to run")
        return
    from bm25_lib import Index
    queries = json.loads((WORKSPACE / "static-index" / "test-queries.json").read_text())["queries"]
    store = open_store(bundle)
    man = read_manifest(store)
    for name, qs in queries.items():
        local = WORKSPACE / ".bm25-index" / name
        if name not in man["corpora"] or not local.exists():
            continue
        sc = StaticCorpus(store, man, name)
        ref = Index(name, local, WORKSPACE)
        for q in qs:
            a = [round(h.score, 4) for h in sc.search_lexical(q, 10, with_snippets=False)]
            b = [round(h.score, 4) for h in ref.search(q, 10)]
            assert a == b, f"{name} {q!r}: {a} != {b}"


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok   {name}")
            except AssertionError as e:
                failed += 1
                print(f"FAIL {name}: {e}")
    sys.exit(1 if failed else 0)
