#!/usr/bin/env python3
"""Generate the fixtures that static-index/js tests compare against.

The Python side is the reference: these fixtures record what the Python
tokenizer, snippet rules and static-index reader produce, and the JavaScript
tests check that the client produces exactly the same.

    .venv/bin/python scripts/make_static_index_fixtures.py            # text + synthetic
    .venv/bin/python scripts/make_static_index_fixtures.py --bundle static-bundle

Writes to static-index/js/test/fixtures/:
  text-cases.json        tokenizer / splitlines / snippet cases        (committed)
  synthetic/             a small corpus built twice — as base + delta,
                         and from scratch — plus the expected results  (committed)
  real/expected.json     reference results for a real bundle (--bundle; not committed)
"""

from __future__ import annotations

import argparse
import json
import random
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bm25_lib import tokenize  # noqa: E402
from static_index_lib import (  # noqa: E402
    StaticCorpus,
    best_snippet,
    open_store,
    read_lines,
    read_manifest,
)

WORKSPACE = Path(__file__).resolve().parent.parent
FIXTURES = WORKSPACE / "static-index" / "js" / "test" / "fixtures"
BUILDER = WORKSPACE / "scripts" / "build_static_index.py"
QUERIES = json.loads((WORKSPACE / "static-index" / "test-queries.json").read_text())["queries"]

EDGE_CASES = [
    "vtkMRMLScalarVolumeNode", "arrayFromVolume(volumeNode)", "slicer.util.getNode('CT')",
    "CMAKE_PREFIX_PATH", "__init__", "snake_case_name", "HTTPServerError", "XMLHttpRequest2",
    "C++ and C# and F# and Objective-C and ObjectiveC", "xC++ notC#", "Objective-Cfoo",
    "ÉObjective-C", "value 42 and ٤٢ (Arabic-Indic) and 𝟒𝟐 (math)", "naïve café",
    "ID_1234_abc", "a_b_C_d", "ABCDef", "getIJKToRASMatrix", "", "   ", "!!!",
    "<p>HTML &amp; tags</p>", "tab\tseparated\tvalues", "UPPER lower MiXeD",
]

SPLIT_CASES = [
    "", "a", "a\n", "a\n\nb", "\n", "\n\n", "a\r\nb\rc\nd", "a\x0bb\x0cc", "a\x1cb\x1dc\x1ed",
    "a\x85b c d", "x\x1fy", "trailing\r\n", "  \n\t\n", "line nbsp",
]


def text_cases() -> dict:
    rng = random.Random(1)
    samples: list[str] = []
    for rel in ["slicer-source/Base/Python/slicer/util.py",
                "slicer-source/Libs/MRML/Core/vtkMRMLScene.cxx",
                "slicer-source/Docs/developer_guide/script_repository/segmentations.md"]:
        p = WORKSPACE / rel
        if p.exists():
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            samples += rng.sample(lines, min(80, len(lines)))
    tok = [{"text": t, "tokens": tokenize(t)} for t in EDGE_CASES + samples]
    split = [{"text": t, "lines": t.splitlines()} for t in SPLIT_CASES]
    snippet_text = "\n".join([
        "# header", "", "def arrayFromVolume(volumeNode):", "    '''Return voxel array'''",
        "   ", "    return slicer.util.arrayFromVolume(volumeNode)", "", "x = 1", "\x1f",
    ])
    snip = []
    for q in ["arrayFromVolume", "voxel array return", "nothing matches here", "x"]:
        line, s = best_snippet(snippet_text, set(tokenize(q)), 5)
        snip.append({"text": snippet_text, "query": q, "line": line, "snippet": s})
    reads = [{"text": snippet_text, "l0": a, "l1": b, "snippet": read_lines(snippet_text, a, b)}
             for a, b in [(1, 3), (3, 20), (8, 9), (40, 50)]]
    return {"tokenize": tok, "splitlines": split, "best_snippet": snip, "read_lines": reads}


# ─── synthetic corpus for base + delta exactness ────────────────────────────

WORDS = ("volume segment markups transform scene node display render slice view "
         "threshold island smoothing export import dicom series model surface curve "
         "fiducial plane roi crop resample registration elastix landmark matrix "
         "vtkMRMLScalarVolumeNode vtkMRMLSegmentationNode arrayFromVolume getNode "
         "qMRMLNodeComboBox SegmentEditorEffect C++ python CMakeLists ITK VTK").split()


def synth_doc(rng: random.Random, i: int, version: int = 0) -> str:
    lines = [f"# document {i} version {version}"]
    for _ in range(rng.randint(5, 60)):
        n = rng.randint(0, 14)
        lines.append(" ".join(rng.choice(WORDS) for _ in range(n)))
    return "\n".join(lines) + "\n"


def write_corpus(root: Path, docs: dict[str, str]) -> None:
    if root.exists():
        shutil.rmtree(root)
    for rel, text in docs.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


def build(out: Path, root: Path, emb_cache: Path, prev: Path | None = None) -> None:
    cmd = [sys.executable, str(BUILDER), "--out", str(out), "--extra", f"synthetic={root}",
           "--corpus", "synthetic", "--rebase-fraction", "0.5", "--emb-cache", str(emb_cache)]
    if prev is not None:
        cmd += ["--prev", str(prev)]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL)


def synthetic_versions() -> tuple[dict[str, str], dict[str, str], list[str]]:
    """Two versions of a small corpus: v2 modifies 6, removes 4 and adds 7 files."""
    rng = random.Random(7)
    v1 = {f"src/module{i % 5}/file{i:03d}.{'py' if i % 3 else 'cxx'}": synth_doc(rng, i)
          for i in range(80)}
    v2 = dict(v1)
    keys = sorted(v1)
    for k in keys[3:9]:                      # 6 modified
        v2[k] = synth_doc(rng, keys.index(k), version=1)
    for k in keys[20:24]:                    # 4 removed
        del v2[k]
    for i in range(80, 87):                  # 7 added
        v2[f"src/new/file{i:03d}.py"] = synth_doc(rng, i)
    return v1, v2, keys


def synthetic(emb_cache: Path) -> dict:
    v1, v2, keys = synthetic_versions()
    out_dir = FIXTURES / "synthetic"
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "synthetic"
        write_corpus(root, v1)
        build(out_dir / "delta", root, emb_cache)            # base from v1
        write_corpus(root, v2)
        build(out_dir / "delta", root, emb_cache)            # + delta for v2
        build(out_dir / "full", root, emb_cache)             # v2 from scratch

    queries = ["volume segment", "arrayFromVolume getNode", "C++ CMakeLists", "document 5 version 1",
               "elastix registration landmark", "threshold threshold island", "dicom"]
    from fastembed import TextEmbedding
    model = TextEmbedding("sentence-transformers/all-MiniLM-L6-v2")
    qvecs = [np.asarray(v, dtype=np.float32) for v in model.query_embed(queries)]

    expected = {"queries": queries, "query_vectors": [v.tolist() for v in qvecs],
                "removed": keys[20:24], "modified": keys[3:9], "results": {}}
    for which in ("delta", "full"):
        store = open_store(out_dir / which)
        sc = StaticCorpus(store, read_manifest(store), "synthetic")
        expected["results"][which] = {
            "segments": len(sc.segments),
            "lexical": [[hit_json(h) for h in sc.search_lexical(q, 10)] for q in queries],
            "vector": [[hit_json(h) for h in sc.search_vector(v, 10)] for v in qvecs],
        }
    # The delta bundle must rank exactly like the full rebuild.
    lex_d = [[(h["path"], h["score"]) for h in r] for r in expected["results"]["delta"]["lexical"]]
    lex_f = [[(h["path"], h["score"]) for h in r] for r in expected["results"]["full"]["lexical"]]
    assert lex_d == lex_f, "delta lexical results differ from full rebuild"
    (out_dir / "expected.json").write_text(json.dumps(expected, indent=1))
    return expected


def hit_json(h) -> dict:
    return {"path": h.path, "score": h.score, "line": h.line, "snippet": h.snippet}


def real(bundle: Path) -> None:
    store = open_store(bundle)
    man = read_manifest(store)
    from fastembed import TextEmbedding
    model = TextEmbedding("sentence-transformers/all-MiniLM-L6-v2")
    out = {"bundle": str(bundle.resolve()), "corpora": {}}
    for corpus, queries in QUERIES.items():
        if corpus not in man["corpora"]:
            continue
        sc = StaticCorpus(store, man, corpus)
        qvecs = [np.asarray(v, dtype=np.float32) for v in model.query_embed(queries)]
        out["corpora"][corpus] = {
            "queries": queries,
            "query_vectors": [v.tolist() for v in qvecs],
            "lexical": [[hit_json(h) for h in sc.search_lexical(q, 10)] for q in queries],
            "vector_nprobe64": [[hit_json(h) for h in sc.search_vector(v, 10, nprobe=64)]
                                for v in qvecs],
        }
        print(f"  {corpus}: {len(queries)} queries")
    (FIXTURES / "real").mkdir(parents=True, exist_ok=True)
    (FIXTURES / "real" / "expected.json").write_text(json.dumps(out))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bundle", type=Path, help="also record reference results for this bundle")
    ap.add_argument("--emb-cache", type=Path, default=WORKSPACE / ".static-index-emb-cache")
    args = ap.parse_args()
    FIXTURES.mkdir(parents=True, exist_ok=True)
    (FIXTURES / "text-cases.json").write_text(json.dumps(text_cases(), indent=1, ensure_ascii=False))
    print("wrote text-cases.json")
    synthetic(args.emb_cache)
    print("wrote synthetic/ (delta and full bundles agree)")
    if args.bundle:
        real(args.bundle)
        print("wrote real/expected.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
