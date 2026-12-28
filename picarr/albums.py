# SPDX-License-Identifier: GPL-2.0-or-later
"""Album identity, workspace membership and proposal storage."""

import hashlib
import json
import re
from collections import Counter
from pathlib import PurePosixPath

from .store import Problem, Store, dump, normalize, tags_writable


def album_key(root, path, tags):
    folder = PurePosixPath(path).parent
    if re.fullmatch(r"(?:cd|disc|disk)[ _.-]*[0-9]+", folder.name, re.IGNORECASE):
        folder = folder.parent
    title = next(iter(tags.get("album") or []), "")
    release = next(iter(tags.get("musicbrainz_albumid") or []), "")
    if not title and not release and str(folder) == ".":
        return None
    # Paths distinguish separate local copies. Track artist never splits a compilation.
    return hashlib.sha256(
        dump([root, str(folder), normalize(title.strip()) or release]).encode()
    ).hexdigest()


def embedded_release(tags):
    ids = {value.strip().lower() for value in tags.get("musicbrainz_albumid") or []}
    if len(ids) == 1:
        return next(iter(ids))
    return None


def edition_key(base, release):
    return hashlib.sha256(dump([base, release]).encode()).hexdigest()


def indexed_album_key(db, root, path, tags):
    base = album_key(root, path, tags)
    release = embedded_release(tags)
    if base and release:
        edition = edition_key(base, release)
        if db.execute(
            "SELECT 1 FROM album_keys WHERE identity=?", (edition,)
        ).fetchone():
            return edition
    return base


def split_verified_editions(db, album, verified):
    """Split an existing group only when multiple embedded IDs were verified."""
    members = {}
    bases = set()
    for row in db.execute(
        "SELECT id,root,path,tags FROM files WHERE group_id=? AND state!='missing' ORDER BY id",
        (album,),
    ):
        tags = json.loads(row["tags"])
        base = album_key(row["root"], row["path"], tags)
        bases.add(base)
        release = embedded_release(tags)
        if release in verified:
            members.setdefault(release, []).append(row["id"])
    if len(members) < 2 or len(bases) != 1 or None in bases:
        return []
    base = bases.pop()
    keys = {release: edition_key(base, release) for release in members}
    existing = {
        release: row["album"]
        for release, key in keys.items()
        if (
            row := db.execute(
                "SELECT album FROM album_keys WHERE identity=?", (key,)
            ).fetchone()
        )
    }
    primary = next(
        (release for release, group in existing.items() if group == album),
        min(members, key=lambda release: (-len(members[release]), release)),
    )
    destinations = []
    notice = dump(
        {
            "reasons": [
                "This folder contained multiple verified MusicBrainz editions. Run Lookup for this edition."
            ]
        }
    )
    for release, files in members.items():
        key = keys[release]
        group = existing.get(release, album if release == primary else key)
        db.execute("INSERT OR IGNORE INTO album_keys VALUES (?,?)", (key, group))
        if group == album:
            continue
        db.executemany(
            "UPDATE files SET group_id=? WHERE id=?", ((group, file) for file in files)
        )
        refresh_album(db, group)
        db.execute(
            "INSERT OR IGNORE INTO album_workspace SELECT workspace,?,selected FROM album_workspace WHERE album=?",
            (group, album),
        )
        db.execute(
            "INSERT OR IGNORE INTO album_policy SELECT ?,local_only FROM album_policy WHERE album=?",
            (group, album),
        )
        db.execute(
            "INSERT OR IGNORE INTO album_proposals SELECT workspace,?,job,'attention',? FROM album_proposals WHERE album=?",
            (group, notice, album),
        )
        destinations.append(group)
    if destinations:
        refresh_album(db, album)
        db.execute(
            "UPDATE album_proposals SET state='attention',data=? WHERE album=?",
            (notice, album),
        )
        db.execute("DELETE FROM album_audits WHERE album=?", (album,))
    return destinations


def reconcile_verified_editions(db):
    audits = db.execute(
        "SELECT album,json_extract(data,'$.audit.release_ids.verified_ids') AS ids FROM album_proposals "
        "WHERE json_array_length(data,'$.audit.release_ids.verified_ids') > 1 "
        "UNION SELECT album,json_extract(data,'$.release_ids.verified_ids') FROM album_audits "
        "WHERE json_array_length(data,'$.release_ids.verified_ids') > 1"
    ).fetchall()
    for audit in audits:
        split_verified_editions(db, audit["album"], set(json.loads(audit["ids"])))


def album_identity(db, key):
    if not key:
        return None
    row = db.execute("SELECT album FROM album_keys WHERE identity=?", (key,)).fetchone()
    if row:
        return row["album"]
    db.execute("INSERT INTO album_keys VALUES (?,?)", (key, key))
    return key


def album_members(db, album):
    files = db.execute(
        "SELECT id FROM files WHERE group_id=? AND state!='missing' ORDER BY id LIMIT 501",
        (album,),
    ).fetchall()
    if not files or len(files) > 500:
        raise Problem(
            400, "album_membership", "Select an indexed album with up to 500 files."
        )
    return [Store.file(db, row["id"]) for row in files]


def refresh_album(db, group):
    if not group:
        return
    rows = db.execute(
        "SELECT path,album,albumartist,artist,art FROM files WHERE group_id=? AND state!='missing' ORDER BY id",
        (group,),
    ).fetchall()
    if not rows:
        db.execute("DELETE FROM albums WHERE id=?", (group,))
        return
    titles = Counter(row["album"] for row in rows if row["album"])
    artists = Counter(row["albumartist"] for row in rows if row["albumartist"])
    track_artists = {row["artist"] for row in rows if row["artist"]}
    folder = PurePosixPath(rows[0]["path"]).parent
    if re.fullmatch(r"(?:cd|disc|disk)[ _.-]*[0-9]+", folder.name, re.IGNORECASE):
        folder = folder.parent
    title = titles.most_common(1)[0][0] if titles else folder.name or "Untitled album"
    artist = (
        artists.most_common(1)[0][0]
        if artists
        else (
            next(iter(track_artists))
            if len(track_artists) == 1
            else "Various Artists"
            if track_artists
            else ""
        )
    )
    art = next((row["art"] for row in rows if row["art"]), None)
    db.execute(
        "INSERT INTO albums VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
        "title=excluded.title,artist=excluded.artist,search=excluded.search,count=excluded.count,art=excluded.art",
        (group, title, artist, normalize(title + " " + artist), len(rows), art),
    )


def migrate_album_index(db):
    groups = {}
    occupied = set()
    rows = db.execute(
        "SELECT id,root,path,tags,group_id FROM files ORDER BY id"
    ).fetchall()
    for row in rows:
        key = album_key(row["root"], row["path"], json.loads(row["tags"]))
        if key:
            groups.setdefault(key, []).append(row)
    for key, members in groups.items():
        previous = Counter(row["group_id"] for row in members if row["group_id"])
        album = next(
            (group for group, _ in previous.most_common() if group not in occupied), key
        )
        occupied.add(album)
        db.execute("INSERT INTO album_keys VALUES (?,?)", (key, album))
        db.executemany(
            "UPDATE files SET group_id=? WHERE id=?",
            [(album, row["id"]) for row in members],
        )
        refresh_album(db, album)
    db.execute(
        "DELETE FROM albums WHERE id NOT IN (SELECT group_id FROM files WHERE group_id IS NOT NULL AND state!='missing')"
    )
    db.execute(
        "INSERT OR IGNORE INTO album_workspace(workspace,album,selected) "
        "SELECT items.workspace,group_id,MAX(items.selected) FROM items JOIN files ON files.id=items.file "
        "WHERE group_id IS NOT NULL GROUP BY items.workspace,group_id"
    )


def album_selection(data, *, limit=500):
    supplied = data.get("albums")
    if (
        not isinstance(supplied, list)
        or not 0 < len(supplied) <= limit
        or any(
            not isinstance(album, str) or not re.fullmatch(r"[a-f0-9]{64}", album)
            for album in supplied
        )
    ):
        raise Problem(
            400, "album_selection", f"Select between 1 and {limit} indexed albums."
        )
    return list(dict.fromkeys(supplied))


def proposal(db, workspace, album):
    row = db.execute(
        "SELECT job,state,data FROM album_proposals WHERE workspace=? AND album=?",
        (workspace, album),
    ).fetchone()
    return (
        {"job": row["job"], "state": row["state"], "data": json.loads(row["data"])}
        if row
        else None
    )


def proposal_conflict(row, patch):
    draft = json.loads(row["patch"] or "{}")
    return bool(
        row["local_only"]
        or row["state"] != "available"
        or row["root_state"] in {"disabled", "offline"}
        or not tags_writable(row["path"])
        or ((row["patch"] or row["art_patch"]) and row["base"] != row["revision"])
        or any(
            key in draft and draft[key] != proposed for key, proposed in patch.items()
        )
    )


def accept_proposal(db, workspace, album, saved):
    if saved["state"] != "ready":
        raise Problem(
            409,
            "album_requires_review",
            "Resolve this album before accepting its match.",
        )
    policy = db.execute(
        "SELECT local_only FROM album_policy WHERE album=?", (album,)
    ).fetchone()
    if policy and policy["local_only"]:
        raise Problem(409, "local_album", "This album is now managed locally.")
    changes = saved["data"]["changes"]
    snapshots = {item["id"]: item for item in saved["data"]["files"]}
    members = {row["id"]: row for row in album_members(db, album)}
    if snapshots.keys() != members.keys():
        raise Problem(
            409, "album_membership", "Album membership changed. Run Lookup again."
        )
    for file_id, row in members.items():
        expected = snapshots[file_id]
        if (row["revision"], row["edit_revision"]) != (
            expected["revision"],
            expected["edit_revision"],
        ):
            raise Problem(
                409, "stale_album", "Album metadata changed. Run Lookup again."
            )
    for change in changes:
        row = members[change["id"]]
        Store.edit(db, row, change["patch"], row["revision"], row["edit_revision"])
        db.execute(
            "INSERT INTO items(workspace,file,assignment) VALUES(?,?,?) "
            "ON CONFLICT(workspace,file) DO UPDATE SET assignment=excluded.assignment",
            (workspace, row["id"], change["recording"]),
        )
    db.execute("UPDATE workspaces SET revision=revision+1 WHERE id=?", (workspace,))
    db.execute(
        "UPDATE album_proposals SET state='accepted' WHERE workspace=? AND album=?",
        (workspace, album),
    )


def auto_accept_proposal(db, workspace, album, saved):
    if (
        saved["state"] != "ready"
        or saved["data"].get("summary", {}).get("compatibility") != 1
    ):
        return saved["state"]
    db.execute("SAVEPOINT accept_perfect_album")
    try:
        accept_proposal(db, workspace, album, saved)
    except Problem as exc:
        db.execute("ROLLBACK TO accept_perfect_album")
        db.execute(
            "UPDATE album_proposals SET state='attention',data=? WHERE workspace=? AND album=?",
            (dump(saved["data"] | {"reasons": [exc.message]}), workspace, album),
        )
        return "attention"
    finally:
        db.execute("RELEASE accept_perfect_album")
    return "accepted"


def reconcile_exact_proposals(db):
    """Apply the exact-match policy to lookups saved by an earlier release."""
    candidates = db.execute(
        "SELECT workspace,album,data FROM album_proposals WHERE state='ready' "
        "AND json_extract(data,'$.summary.compatibility')=1"
    ).fetchall()
    for candidate in candidates:
        auto_accept_proposal(
            db,
            candidate["workspace"],
            candidate["album"],
            {"state": "ready", "data": json.loads(candidate["data"])},
        )
