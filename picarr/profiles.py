# SPDX-License-Identifier: GPL-2.0-or-later
"""Named snapshots of every preference, in the spirit of Picard's profiles.

Picard layers profiles over the settings; here switching replaces them, which is
easier to follow on a phone. Artist rules are data rather than settings and stay.
"""

import json

from . import picard_options
from .store import Problem, dump

PREFIX = "profile:"
SETTINGS = "key NOT LIKE 'artist:%' AND key NOT LIKE 'profile:%'"


def names(db):
    return sorted(
        (
            row["key"].removeprefix(PREFIX)
            for row in db.execute(
                "SELECT key FROM album_preferences WHERE key LIKE 'profile:%'"
            )
        ),
        key=str.casefold,
    )


def load(db, name):
    row = db.execute(
        "SELECT value FROM album_preferences WHERE key=?", (PREFIX + name,)
    ).fetchone()
    if row is None:
        raise Problem(404, "missing_profile", "That profile no longer exists.")
    return json.loads(row["value"])


def save(db, name):
    if name not in names(db) and len(names(db)) >= 20:
        raise Problem(400, "profile_limit", "Delete a profile before adding more.")
    snapshot = dict(
        db.execute(f"SELECT key,value FROM album_preferences WHERE {SETTINGS}")
    )
    db.execute(
        "INSERT OR REPLACE INTO album_preferences VALUES (?,?)",
        (PREFIX + name, dump(snapshot)),
    )


def apply(db, name):
    snapshot = load(db, name)
    # Picard's live configuration keeps a value until told otherwise, so options
    # the profile never changed are written back as their defaults.
    for option in picard_options.overrides(db):
        snapshot.setdefault(
            picard_options.PREFIX + option, dump(picard_options.default(option))
        )
    db.execute(f"DELETE FROM album_preferences WHERE {SETTINGS}")
    db.executemany("INSERT INTO album_preferences VALUES (?,?)", list(snapshot.items()))


def delete(db, name):
    load(db, name)
    db.execute("DELETE FROM album_preferences WHERE key=?", (PREFIX + name,))
