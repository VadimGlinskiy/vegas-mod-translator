"""Portable Windows launcher for vegas-translate."""
from __future__ import annotations

import sys
from pathlib import Path


def main() -> None:
    import eet_tool

    if getattr(sys, "frozen", False):
        bundle_root = Path(sys.executable).resolve().parent
        eet_tool.REPO_DIR = bundle_root
        eet_tool.DEFAULT_DB = bundle_root / "data" / "bdd.sqlite"

    eet_tool.main()


if __name__ == "__main__":
    main()
