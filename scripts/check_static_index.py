#!/usr/bin/env python3
"""Check a published static index: every listed segment loads and every corpus answers.

    python scripts/check_static_index.py https://<bucket host>/slicer-skill
    python scripts/check_static_index.py static-bundle

Run by the publish workflow after upload, through the public URL, so it sees
what clients see (CDN, CORS-independent).
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from static_index_lib import StaticCorpus, open_store, read_manifest  # noqa: E402

PROBES = {"discourse": "segmentation", "source": "vtkMRMLScene", "ctk": "ctkDICOMDatabase",
          "vtkaddon": "vtkAddon", "slicerexecutionmodel": "ModuleDescription"}


def main(location: str) -> int:
    store = open_store(location)
    manifest = read_manifest(store)
    if not manifest:
        print(f"no manifest.json at {location}")
        return 1
    print(f"{location}: generated {manifest['generated_at']}")
    bad = 0
    for name, info in manifest["corpora"].items():
        try:
            sc = StaticCorpus(store, manifest, name)
            hits = sc.search_lexical(PROBES.get(name, "the"), 3)
            vh = [s.vhead for s in sc.segments]
            ok = bool(hits) and all(h.snippet for h in hits)
            print(f"  {'ok ' if ok else 'BAD'} {name}: {sc.n_docs} docs, "
                  f"{len(sc.segments)} segment(s), vectors={'yes' if all(vh) else 'no'}, "
                  f"top hit {hits[0].path if hits else '-'}")
            bad += not ok
        except Exception as e:  # noqa: BLE001 — report every corpus
            print(f"  BAD {name}: {type(e).__name__}: {e}")
            bad += 1
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "static-bundle"))
