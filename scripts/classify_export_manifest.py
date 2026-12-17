#!/usr/bin/env python3
"""Classify template-delivered paths in a consumer's public-export manifest.

A consumer that publishes a public export keeps export/public-surface-manifest.json,
and its test requires every tracked path to carry exactly one class. A copier
update that adds template files therefore fails that test until each new path is
classified. This runs after the update renders: it adds every new, unclassified
path to the private class, since template-delivered files are not part of a
consumer's public surface unless the consumer moves them. A consumer without the
manifest is left alone.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

MANIFEST = Path("export/public-surface-manifest.json")
CLASSES = ("public", "private", "transform")


def _new_paths() -> list[str]:
    out = subprocess.run(
        ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    paths = []
    for entry in out.split("\0"):
        if entry[:2] in ("??", "A ", "AM"):
            paths.append(entry[3:])
    return paths


def classify(manifest_path: Path = MANIFEST) -> list[str]:
    if not manifest_path.is_file():
        return []
    manifest = json.loads(manifest_path.read_text())
    classified = {p for name in CLASSES for p in manifest["paths"].get(name, [])}
    added = sorted(
        p for p in _new_paths() if p not in classified and p != str(manifest_path)
    )
    if added:
        private = set(manifest["paths"]["private"]) | set(added)
        manifest["paths"]["private"] = sorted(private)
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
    return added


def main() -> int:
    for path in classify():
        print(f"classified as private: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
