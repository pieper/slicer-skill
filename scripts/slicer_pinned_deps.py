#!/usr/bin/env python3
"""Print the dependency repositories and commits a Slicer checkout pins.

    python scripts/slicer_pinned_deps.py slicer-source
    CTK https://github.com/commontk/CTK.git 768e2c9662c7afb51dfa322c89f4a2e0c82c3aa9
    ...

Used by the publish workflow to index CTK, vtkAddon and SlicerExecutionModel
at exactly the versions the indexed Slicer builds against.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

# dependency name -> SuperBuild file (relative to the Slicer source root) that pins it
DEPS = {
    "CTK": "SuperBuild/External_CTK.cmake",
    "vtkAddon": "SuperBuild.cmake",
    "SlicerExecutionModel": "SuperBuild/External_SlicerExecutionModel.cmake",
}


def pinned(slicer_root: Path) -> list[tuple[str, str, str]]:
    out = []
    for name, rel in DEPS.items():
        text = (slicer_root / rel).read_text(encoding="utf-8")
        repo = re.search(r"github\.com/([\w.-]+)/" + re.escape(name) + r"(\.git)?\b", text)
        if not repo:
            raise SystemExit(f"{name}: repository not found in {rel}")
        tag = re.search(r'GIT_TAG\s+"?([^"\s)]+)', text[repo.end():])
        if not tag:
            raise SystemExit(f"{name}: GIT_TAG not found after the repository in {rel}")
        out.append((name, f"https://github.com/{repo.group(1)}/{name}.git", tag.group(1)))
    return out


if __name__ == "__main__":
    for name, url, ref in pinned(Path(sys.argv[1] if len(sys.argv) > 1 else "slicer-source")):
        print(name, url, ref)
