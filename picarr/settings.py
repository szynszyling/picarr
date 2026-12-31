# SPDX-License-Identifier: GPL-2.0-or-later
"""Server-wide working preferences shared by matching and the settings UI."""

import json

DEFAULTS = {
    "minimum_compatibility": 79,
    "minimum_track_compatibility": 72,
    "ambiguity_margin": 3.5,
    "cover_tolerance": 9,
    "cover_resolution": "500",
    "request_timeout": 20,
    "preserve_tags": [],
    "id3_tag_version": "2.4",
    "windows_names": True,
    "ascii_names": False,
}


def preferences(db):
    return DEFAULTS | {
        row["key"]: json.loads(row["value"])
        for row in db.execute(
            "SELECT key,value FROM album_preferences WHERE key NOT LIKE 'artist:%' "
            "AND key NOT LIKE 'picard:%' AND key NOT LIKE 'profile:%'"
        )
    }
