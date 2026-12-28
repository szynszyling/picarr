# SPDX-License-Identifier: GPL-2.0-or-later
"""Read-only checks on indexed release identifiers and front artwork."""

import json
import re
from collections import Counter

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QImage

_RELEASE_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def release_ids(rows, expected=None, verified_ids=()):
    counts = Counter()
    files = []
    for row in rows:
        tags = row["tags"]
        if isinstance(tags, str):
            tags = json.loads(tags)
        raw = tags.get("musicbrainz_albumid") or []
        valid = sorted(
            {
                item.strip().lower()
                for item in raw
                if _RELEASE_ID.fullmatch(item.strip().lower())
            }
        )
        invalid = len(raw) != sum(
            bool(_RELEASE_ID.fullmatch(item.strip().lower())) for item in raw
        )
        if invalid or len(valid) > 1:
            state = "conflicting" if valid else "invalid"
        elif not valid:
            state = "missing"
        elif expected and valid != [expected]:
            state = "different"
        elif valid[0] in verified_ids:
            state = "verified"
        else:
            state = "unverified"
        counts[state] += 1
        files.append(
            {"file": row["id"], "path": row["path"], "ids": valid, "state": state}
        )
    return {
        "expected": expected,
        "verified_ids": sorted(verified_ids),
        "counts": dict(counts),
        "files": files,
    }


def cover_distance(left, right):
    """Compare small RGB thumbnails after resampling to common dimensions."""
    a, b = QImage(str(left)), QImage(str(right))
    if a.isNull() or b.isNull():
        raise ValueError("A cover thumbnail could not be decoded.")
    a = a.scaled(
        16,
        16,
        Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    b = b.scaled(
        16,
        16,
        Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    distance = 0
    for y in range(16):
        for x in range(16):
            p, q = a.pixel(x, y), b.pixel(x, y)
            distance += sum(
                abs((p >> shift & 255) - (q >> shift & 255)) for shift in (0, 8, 16)
            )
    return distance / (16 * 16 * 3 * 255)


def compare_covers(
    rows, directory, provider_cover, *, tolerance=0.09, unavailable=None
):
    counts = Counter()
    files = []
    distances = {}
    for row in rows:
        digest = row["art"]
        distance = None
        if not digest:
            state = "missing"
        elif not provider_cover:
            state = "unverified"
        else:
            if digest not in distances:
                try:
                    distances[digest] = cover_distance(
                        directory / f"{digest}.jpg", directory / f"{provider_cover}.jpg"
                    )
                except ValueError:
                    distances[digest] = None
            distance = distances[digest]
            state = (
                "unverified"
                if distance is None
                else "similar"
                if distance <= tolerance
                else "different"
            )
        counts[state] += 1
        files.append(
            {
                "file": row["id"],
                "path": row["path"],
                "embedded": digest,
                "state": state,
                "distance": round(distance, 3) if distance is not None else None,
            }
        )
    return {
        "reference": provider_cover,
        "counts": dict(counts),
        "files": files,
        "notice": unavailable,
    }
