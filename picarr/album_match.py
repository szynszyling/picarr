# SPDX-License-Identifier: GPL-2.0-or-later
"""Compatibility scoring for a local album and an indexed release candidate."""

import re
from difflib import SequenceMatcher

from .store import normalize


def value(tags, key):
    return next(iter(tags.get(key) or []), "")


def similarity(a, b):
    a, b = normalize(a).strip(), normalize(b).strip()
    return SequenceMatcher(None, a, b, autojunk=False).ratio() if a and b else 0


def number(value):
    match = re.match(r"[0-9]+", value)
    return int(match[0]) if match else None


def evidence(local, remote):
    local_tags, remote_tags = local["tags"], remote["tags"]
    comparisons = []
    for key in ("musicbrainz_trackid", "musicbrainz_recordingid"):
        a, b = value(local_tags, key), value(remote_tags, key)
        if a and b:
            comparisons.append(
                (key, float(a == b), 7 if key == "musicbrainz_trackid" else 5)
            )
    for key, weight in (("title", 5), ("artist", 2)):
        a, b = value(local_tags, key), value(remote_tags, key)
        if a and b:
            comparisons.append((key, similarity(a, b), weight))
    for key, weight in (("tracknumber", 3), ("discnumber", 3)):
        a, b = number(value(local_tags, key)), number(value(remote_tags, key))
        if a is not None and b is not None:
            comparisons.append((key, float(a == b), weight))
    duration, expected = local["duration"], remote["duration"]
    if duration and expected:
        gap = abs(duration - expected)
        comparisons.append(("duration", max(0, 1 - max(0, gap - 1500) / 12000), 3))
    if not comparisons:
        return 0, {}
    signals = {name: round(match, 3) for name, match, _ in comparisons}
    identity = max(
        signals.get("musicbrainz_trackid", 0), signals.get("musicbrainz_recordingid", 0)
    )
    title = signals.get("title", 0)
    score = sum(match * weight for _, match, weight in comparisons) / sum(
        weight for _, _, weight in comparisons
    )
    if not identity and (title < 0.6 or len(signals) < 2):
        score = min(score, 0.6)
    return score, signals


def assignment(scores):
    """Minimum-cost augmenting paths for maximum-weight one-to-one assignment."""
    size = len(scores)
    width = max(len(scores[0]), size)
    left = [0.0] * (size + 1)
    right = [0.0] * (width + 1)
    owner = [0] * (width + 1)
    back = [0] * (width + 1)
    for row in range(1, size + 1):
        owner[0] = row
        column = 0
        distance = [float("inf")] * (width + 1)
        used = [False] * (width + 1)
        while True:
            used[column] = True
            active = owner[column]
            next_column, delta = 0, float("inf")
            for candidate in range(1, width + 1):
                if used[candidate]:
                    continue
                weight = (
                    scores[active - 1][candidate - 1]
                    if candidate <= len(scores[0])
                    else 0
                )
                cost = -weight - left[active] - right[candidate]
                if cost < distance[candidate]:
                    distance[candidate], back[candidate] = cost, column
                if distance[candidate] < delta:
                    delta, next_column = distance[candidate], candidate
            for candidate in range(width + 1):
                if used[candidate]:
                    left[owner[candidate]] += delta
                    right[candidate] -= delta
                else:
                    distance[candidate] -= delta
            column = next_column
            if not owner[column]:
                break
        while column:
            previous = back[column]
            owner[column] = owner[previous]
            column = previous
    return {row - 1: column - 1 for column, row in enumerate(owner[1:], 1) if row}


def compare_album(local, release, tracks, preferences):
    if not local or not tracks:
        return {
            "score": 0,
            "compatibility": 0,
            "mapping": [],
            "ambiguous": 0,
            "unmatched": len(local),
        }
    scored = [[evidence(row, candidate) for candidate in tracks] for row in local]
    weights = [[score for score, _ in row] for row in scored]
    mapping = []
    ambiguous = 0
    for row, column in sorted(assignment(weights).items()):
        if column >= len(tracks):
            continue
        score, signals = scored[row][column]
        if score < 0.72:
            continue
        if any(
            other != column and abs(candidate - score) < 0.04
            for other, candidate in enumerate(weights[row])
        ):
            ambiguous += 1
        mapping.append(
            {
                "local": row,
                "release_track": column,
                "score": round(score, 3),
                "evidence": signals,
            }
        )
    local_title = max(
        similarity(value(row["tags"], "album"), release["title"]) for row in local
    )
    album_artist = max(
        similarity(value(row["tags"], "albumartist"), release["artist"])
        for row in local
    )
    releases = {value(row["tags"], "musicbrainz_albumid") for row in local} - {""}
    coverage = len(mapping) / len(local)
    track_score = sum(item["score"] for item in mapping) / len(local)
    compatibility = (
        track_score * 0.80
        + 0.08 * local_title
        + 0.05 * album_artist
        + 0.07 * min(len(local), len(tracks)) / max(len(local), len(tracks))
    )
    if release["id"] in releases and len(releases) == 1:
        compatibility = min(1, compatibility + 0.09)
    bonus = 0.015 * sum(
        any(
            normalize(option) in normalize(release.get(field) or "")
            for option in preferences.get(key, [])
        )
        for field, key in (
            ("country", "countries"),
            ("format", "formats"),
            ("status", "statuses"),
        )
    )
    return {
        "score": round(min(1, compatibility + bonus), 3),
        "compatibility": round(compatibility, 3),
        "mapping": mapping,
        "ambiguous": ambiguous,
        "unmatched": len(local) - len(mapping),
        "coverage": round(coverage, 3),
        "missing": len(tracks) - len(mapping),
        "reasons": [
            f"{len(mapping)} of {len(local)} local files assigned",
            f"{len(tracks)} release tracks",
            f"{track_score:.0%} track evidence",
        ]
        + (["Existing release ID agrees"] if release["id"] in releases else [])
        + (["Configured edition preferences applied"] if bonus else []),
    }
