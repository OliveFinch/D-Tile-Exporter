"""Finding and stamping the measured-coverage file.

The file says, per park, which tiles exist and which version that was
measured against. Two tabs care: Download plans from it, and Bounds check can
now confirm it still describes the current map.
"""

from __future__ import annotations

import json
from pathlib import Path

COVERAGE_NAME = "measured-coverage.json"


def coverage_candidates(config_dir=None) -> list[Path]:
    """Everywhere the file is normally found, nearest first."""
    candidates: list[Path] = []
    if config_dir:
        candidates += [
            Path(config_dir) / COVERAGE_NAME,
            Path(config_dir).parent / COVERAGE_NAME,
            Path(config_dir).parent / "tools" / COVERAGE_NAME,
        ]
    import sys

    bundled = getattr(sys, "_MEIPASS", None)
    if bundled:
        candidates.append(Path(bundled) / "tools" / COVERAGE_NAME)
    here = Path(__file__).resolve()
    candidates += [
        here.parents[2] / "tools" / COVERAGE_NAME,
        here.parents[3] / "tools" / COVERAGE_NAME,
    ]
    return candidates


def find_coverage_file(config_dir=None) -> Path | None:
    for candidate in coverage_candidates(config_dir):
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def park_entry(path: Path, park_id: str) -> dict | None:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    maps = payload.get("maps")
    return maps.get(park_id) if isinstance(maps, dict) else None


def is_all_rectangles(path: Path, park_id: str) -> bool:
    """True when this park's footprint is plain boxes at every zoom.

    It matters because measuring the declared bounds checks four edges per
    zoom and nothing else. For a park that is rectangles all the way down
    that is the whole footprint, so a clean measurement really does confirm
    it. For one with an L or a notch -- Hong Kong, Disneyland -- the edges
    can match while the inside has changed, and a clean measurement proves
    much less.
    """
    entry = park_entry(path, park_id)
    if not entry:
        return False
    zooms = entry.get("zooms") or {}
    if not zooms:
        return False
    return all(
        not z.get("runs") and z.get("shape", "rectangle") == "rectangle"
        for z in zooms.values()
    )


def measured_against(path: Path, park_id: str) -> dict | None:
    entry = park_entry(path, park_id)
    return entry.get("measuredAgainst") if entry else None


def stamp_measured_against(
    path: Path, park_id: str, version: str, label: str | None
) -> None:
    """Record that this park's footprint has been confirmed against `version`.

    Rewrites only that one field, keeping the rest of the file byte for byte
    as the tracer wrote it.
    """
    path = Path(path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    entry = payload["maps"][park_id]
    entry["measuredAgainst"] = {"version": str(version), "label": label or str(version)}
    entry["confirmedBy"] = "bounds check"
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
