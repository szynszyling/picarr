# SPDX-License-Identifier: GPL-2.0-or-later
"""Identifiers MusicBrainz can look up, and the "add release" form.

The form fields are the ones MusicBrainz documents for seeding its release
editor, which Picard uses to submit a cluster as a new release.
"""

import re
from collections import defaultdict

ISRC = re.compile(r"[A-Za-z]{2}-?[A-Za-z0-9]{3}-?[0-9]{2}-?[0-9]{5}")
DISC_ID = re.compile(r"[A-Za-z0-9._]{27}-")


def identifier_route(query):
    """``(route, result key)`` when a search is really an identifier."""
    text = query.strip()
    if ISRC.fullmatch(text):
        return f"/isrc/{text.replace('-', '').upper()}", "recording"
    if DISC_ID.fullmatch(text):
        return f"/discid/{text}", "release"
    return None


def _first(tags, *keys):
    for key in keys:
        if values := tags.get(key):
            return values[0]
    return ""


def _number(tags, key):
    match = re.match(r"[0-9]+", _first(tags, key))
    return int(match[0]) if match else 0


def release_seed(rows):
    """Form fields describing one local album; ``rows`` are its indexed files."""
    files = [
        (row, row["tags"] | {k: v for k, v in row["patch"].items() if v})
        for row in rows
    ]
    album = _first(files[0][1], "album")
    artist = _first(files[0][1], "albumartist", "artist")
    fields = {
        "name": album,
        "artist_credit.names.0.name": artist,
        "edit_note": "Track list taken from file tags with Picarr.",
    }
    if date := re.match(
        r"([0-9]{4})(?:-([0-9]{2})(?:-([0-9]{2}))?)?", _first(files[0][1], "date")
    ):
        for part, value in zip(("year", "month", "day"), date.groups()):
            if value:
                fields[f"events.0.date.{part}"] = value
    mediums = defaultdict(list)
    for row, tags in files:
        mediums[_number(tags, "discnumber") or 1].append((row, tags))
    for medium, disc in enumerate(sorted(mediums)):
        ordered = sorted(
            mediums[disc],
            key=lambda item: (_number(item[1], "tracknumber"), item[0]["path"]),
        )
        for index, (row, tags) in enumerate(ordered):
            prefix = f"mediums.{medium}.track.{index}."
            fields[prefix + "name"] = _first(tags, "title")
            fields[prefix + "number"] = str(_number(tags, "tracknumber") or index + 1)
            if row["duration"]:
                fields[prefix + "length"] = str(row["duration"])
            if (track_artist := _first(tags, "artist")) and track_artist != artist:
                fields[prefix + "artist_credit.names.0.name"] = track_artist
    return fields
