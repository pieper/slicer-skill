#!/usr/bin/env python3
"""Copy a published static index (manifest.json and every segment it lists) into a directory.

    python scripts/mirror_static_index.py https://pieper.github.io/slicer-skill site

The GitHub Pages workflow runs this before building, because each deploy
replaces the whole site: segments that are not rebuilt are carried over from
the live site, and so are the previous manifest's segments, which clients that
still hold that manifest need for a while.

Segments already in the directory are kept. Each download is checked against
its content address (the segment's directory name). When nothing is published
yet, it says so and leaves the directory empty.
"""

from __future__ import annotations

import json
import shutil
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from static_index_lib import segment_id  # noqa: E402

# Every file a segment can have (static-index/FORMAT.md); the optional ones answer 404.
FILES = ["head.json.gz", "postings.bin", "texts.pack", "vhead.json.gz", "vectors.i8", "centroids.i8"]


def fetch(url: str) -> bytes | None:
    """The file's bytes, or None when the server answers 404. Retries other failures."""
    for attempt in range(4):
        try:
            with urllib.request.urlopen(url, timeout=300) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if attempt == 3:
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt == 3:
                raise
        time.sleep(5 * (attempt + 1))
    return None


def main(base: str, out: Path) -> int:
    base = base.rstrip("/")
    manifest = fetch(f"{base}/manifest.json")
    if manifest is None:
        print(f"nothing published at {base} yet")
        return 0
    corpora = json.loads(manifest)["corpora"]
    segments = sorted({s for c in corpora.values() for s in c["segments"]})
    fetched = 0
    for seg in segments:
        dest = out / seg
        if dest.is_dir() and segment_id(dest) == dest.name:
            continue
        tmp = dest.with_name(dest.name + ".part")
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        for name in FILES:
            data = fetch(f"{base}/{seg}/{name}")
            if data is not None:
                (tmp / name).write_bytes(data)
                fetched += len(data)
        got = segment_id(tmp)
        if got != dest.name:
            print(f"{seg}: the downloaded files hash to {got}, not {dest.name}")
            return 1
        shutil.rmtree(dest, ignore_errors=True)
        tmp.rename(dest)
    (out / "manifest.json").write_bytes(manifest)
    print(f"{base}: {len(segments)} segments, {fetched / 1e6:.1f} MB downloaded")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    sys.exit(main(sys.argv[1], Path(sys.argv[2])))
