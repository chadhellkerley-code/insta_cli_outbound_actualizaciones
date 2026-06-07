from __future__ import annotations

import os
import sys
from pathlib import Path


def _candidate_paths() -> list[Path]:
    candidates: list[Path] = []
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidates.append(Path(sys._MEIPASS) / "build_meta" / "version.txt")

    base_dir = Path(__file__).resolve().parent.parent
    candidates.append(base_dir / "build_meta" / "version.txt")
    candidates.append(base_dir / "version.txt")
    return candidates


def _load_version() -> str:
    env_value = (os.getenv("INSTA_CLI_BUILD_VERSION") or "").strip()
    if env_value:
        return env_value.lstrip("v")

    for candidate in _candidate_paths():
        try:
            value = candidate.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if value:
            return value.lstrip("v")

    return "0.0.0-dev"


VERSION = _load_version()
