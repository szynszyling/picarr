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


def exact_track(local, tracks, release_id):
    tags = local["tags"]
    if any(item != release_id for item in tags.get("musicbrainz_albumid") or []):
        return None
    track_ids = set(tags.get("musicbrainz_trackid") or [])
    recordings = set(tags.get("musicbrainz_recordingid") or [])
    if len(track_ids) > 1 or len(recordings) > 1:
        return None
    if not track_ids and (
        not recordings or value(tags, "musicbrainz_albumid") != release_id
    ):
        return None
    candidates = [
        index
        for index, track in enumerate(tracks)
        if (not track_ids or value(track["tags"], "musicbrainz_trackid") in track_ids)
        and (
            not recordings
            or value(track["tags"], "musicbrainz_recordingid") in recordings
        )
    ]
    return candidates[0] if len(candidates) == 1 else None


def compare_album(local, release, tracks, preferences):
    if not local or not tracks:
        return {
            "score": 0,
            "ranking_score": 0,
            "compatibility": 0,
            "mapping": [],
            "ambiguous": 0,
            "unmatched": len(local),
            "coverage": 0,
            "missing": len(tracks),
            "additional_copies": 0,
            "reasons": [
                "No local tracks or release tracks were available for comparison."
            ],
        }
    scored = [[evidence(row, candidate) for candidate in tracks] for row in local]
    weights = [[score for score, _ in row] for row in scored]
    exact = {
        row: column
        for row, item in enumerate(local)
        if (column := exact_track(item, tracks, release["id"])) is not None
    }
    mapped_slots = set(exact.values())
    remaining_rows = [row for row in range(len(local)) if row not in exact]
    remaining_slots = [
        column for column in range(len(tracks)) if column not in mapped_slots
    ]
    fuzzy = {}
    if remaining_rows and remaining_slots:
        matrix = [
            [weights[row][column] for column in remaining_slots]
            for row in remaining_rows
        ]
        fuzzy = {
            remaining_rows[row]: remaining_slots[column]
            for row, column in assignment(matrix).items()
            if column < len(remaining_slots)
        }
    mapping = []
    ambiguous = 0
    for row, column in sorted((exact | fuzzy).items()):
        score, signals = scored[row][column]
        if row in exact:
            score = 1
            signals = signals | {"embedded_identity": 1}
        else:
            if score < preferences.get("minimum_track_compatibility", 72) / 100:
                continue
            if any(
                other != column and abs(weights[row][other] - score) < 0.04
                for other in remaining_slots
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
    occupied = {item["release_track"] for item in mapping}
    additional_copies = len(mapping) - len(occupied)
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
    perfect = (
        len(mapping) == len(local)
        and len(occupied) == len(tracks)
        and local_title == album_artist == 1
        and all(
            item["local"] in exact or weights[item["local"]][item["release_track"]] == 1
            for item in mapping
        )
    )
    compatibility = (
        track_score * 0.80
        + 0.08 * local_title
        + 0.05 * album_artist
        + 0.07 * len(occupied) / max(len(tracks), len(local) - additional_copies)
    )
    if release["id"] in releases and len(releases) == 1:
        compatibility = min(1, compatibility + 0.09)
    compatibility = 1.0 if perfect else min(0.994, compatibility)
    bonus = 0.0
    for key, candidates in (
        ("countries", release.get("countries", [release.get("country")])),
        ("formats", (release.get("format") or "").split(" / ")),
        ("statuses", [release.get("status")]),
        ("types", release.get("types", [])),
    ):
        choices = {normalize(candidate) for candidate in candidates if candidate}
        for index, option in enumerate(preferences.get(key, [])):
            if normalize(option) in choices:
                bonus += 0.015 * (10 - index) / 10
                break
    discouraged = {normalize(option) for option in preferences.get("discouraged", [])}
    avoided = discouraged & {normalize(kind) for kind in release.get("types", [])}
    if avoided:
        bonus -= 0.015
    return {
        "score": round(min(1, compatibility + bonus), 3),
        "ranking_score": round(compatibility + bonus, 5),
        "compatibility": round(compatibility, 3),
        "mapping": mapping,
        "ambiguous": ambiguous,
        "unmatched": len(local) - len(mapping),
        "coverage": round(coverage, 3),
        "missing": len(tracks) - len(occupied),
        "additional_copies": additional_copies,
        "reasons": [
            f"{len(mapping)} of {len(local)} local files assigned",
            f"{len(tracks)} release tracks",
            f"{track_score:.0%} track evidence",
        ]
        + (
            [f"{additional_copies} additional files share a verified release track"]
            if additional_copies
            else []
        )
        + (["Existing release ID agrees"] if release["id"] in releases else [])
        + (["Configured edition preferences applied"] if bonus else [])
        + (["A release type you discourage"] if avoided else []),
    }
