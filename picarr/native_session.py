# SPDX-License-Identifier: GPL-2.0-or-later
"""Translate Picard's session interchange format into indexed workspaces."""

import base64
import gzip
import io
import json
import re
import zlib
from pathlib import PurePosixPath, PureWindowsPath

import yaml
from picard.session.constants import SessionConstants
from picard.session.metadata_handler import MetadataHandler

from .http import MBID, require, tags
from .store import Store, dump, uid

MAX_TEXT = 2_000_000


def decode(encoded):
    require(isinstance(encoded, str), "Choose a Picard session file.")
    try:
        raw = base64.b64decode(encoded, validate=True)
        if raw.startswith(b"\x1f\x8b"):
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
                raw = stream.read(MAX_TEXT + 1)
        require(len(raw) <= MAX_TEXT, "The decompressed session exceeds 2 MB.")
        text = raw.decode("utf-8")
        require(
            not any(
                isinstance(token, (yaml.tokens.AliasToken, yaml.tokens.AnchorToken))
                for token in yaml.scan(text)
            ),
            "Session aliases and anchors are unsupported.",
        )
        value = yaml.safe_load(text)
    except (ValueError, EOFError, OSError, yaml.YAMLError, zlib.error):
        require(False, "Invalid Picard YAML or gzip session.")
    require(
        isinstance(value, dict)
        and type(value.get("version")) is int
        and value["version"] == SessionConstants.SESSION_FORMAT_VERSION,
        "Unsupported Picard session version.",
    )
    items = value.get("items")
    require(
        isinstance(items, list) and 0 < len(items) <= 500,
        "Import between 1 and 500 session items.",
    )
    return value


def mapped_path(raw, prefix):
    require(
        isinstance(raw, str) and 0 < len(raw) <= 4096 and "\x00" not in raw,
        "Invalid session file path.",
    )
    path_type = (
        PureWindowsPath if re.match(r"[A-Za-z]:|\\\\", prefix) else PurePosixPath
    )
    parent, path = path_type(prefix), path_type(raw)
    require(
        parent.is_absolute() and ".." not in parent.parts and ".." not in path.parts,
        "Session paths must remain inside the selected source prefix.",
    )
    try:
        relative = path.relative_to(parent)
    except ValueError:
        require(False, "A session file is outside the selected source prefix.")
    require(relative.parts, "A session item must be a file path.")
    return relative.as_posix()


def clean_location(location, allowed):
    require(isinstance(location, dict), "Invalid session item location.")
    kind = location.get("type", "unclustered")
    require(
        kind in ("unclustered", "cluster", "track", "album_unmatched", "nat"),
        "Unknown session location.",
    )
    result = {"type": kind}
    for key in ("album_id", "recording_id"):
        if key in location and location[key] is not None:
            value = location[key]
            require(
                isinstance(value, str) and MBID.fullmatch(value),
                "Invalid MusicBrainz session identifier.",
            )
            result[key] = value
        elif key in allowed.get(kind, ()):
            require(False, "A matched item is missing its MusicBrainz identifier.")
    if kind == "cluster":
        for key in ("cluster_title", "cluster_artist"):
            value = location.get(key, "")
            require(
                isinstance(value, str) and len(value) <= 100,
                "Invalid session cluster label.",
            )
            result[key] = value
    return result


def import_session(db, roots, data):
    name, root, source = data.get("name"), data.get("root"), data.get("prefix")
    require(
        isinstance(name, str)
        and 0 < len(name.strip()) <= 80
        and isinstance(root, str)
        and root in roots,
        "Enter a workspace name and choose an indexed root.",
    )
    require(
        isinstance(source, str) and 0 < len(source) <= 4096,
        "Enter the source path prefix.",
    )
    require(
        db.execute("SELECT COUNT(*) FROM workspaces").fetchone()[0] < 100,
        "Workspace limit reached.",
    )
    session = decode(data.get("data"))
    workspace = uid()
    db.execute("INSERT INTO workspaces(id,name) VALUES (?,?)", (workspace, name))
    imported, missing, draft_conflicts = 0, [], []
    locations = {
        "track": ("album_id", "recording_id"),
        "album_unmatched": ("album_id",),
        "nat": ("recording_id",),
    }
    seen = set()
    album_overrides = session.get("album_overrides", {})
    track_overrides = session.get("album_track_overrides", {})
    require(
        isinstance(album_overrides, dict) and isinstance(track_overrides, dict),
        "Invalid session overrides.",
    )
    for entry in session["items"]:
        require(isinstance(entry, dict), "Invalid session item.")
        relative = mapped_path(entry.get("file_path"), source)
        require(relative not in seen, "The session repeats a file path.")
        seen.add(relative)
        location = clean_location(entry.get("location", {}), locations)
        metadata = entry.get("metadata", {})
        require(
            isinstance(metadata, dict) and isinstance(metadata.get("tags", {}), dict),
            "Invalid session tags.",
        )
        album_id = location.get("album_id")
        recording_id = location.get("recording_id")
        album_tags = album_overrides.get(album_id, {})
        album_tracks = track_overrides.get(album_id, {})
        require(
            isinstance(album_tags, dict) and isinstance(album_tracks, dict),
            "Invalid album overrides.",
        )
        track_tags = album_tracks.get(recording_id, {})
        require(isinstance(track_tags, dict), "Invalid track overrides.")
        combined = album_tags | track_tags | metadata.get("tags", {})
        patch = tags(
            {
                key: None if value == [] else MetadataHandler.as_list(value)
                for key, value in combined.items()
            }
        )
        file = db.execute(
            "SELECT id FROM files WHERE root=? AND path=?", (root, relative)
        ).fetchone()
        if not file:
            missing.append(relative)
            continue
        row = Store.file(db, file["id"])
        cluster = (
            location.get("cluster_title") if location["type"] == "cluster" else None
        )
        db.execute(
            "INSERT INTO items(workspace,file,cluster,assignment,native_location,cluster_id) VALUES (?,?,?,?,?,?)",
            (
                workspace,
                row["id"],
                cluster,
                location.get("recording_id"),
                dump(location),
                Store.import_cluster(db, workspace, cluster),
            ),
        )
        if patch:
            if row["patch"] or row["art_patch"]:
                draft_conflicts.append(relative)
            else:
                Store.edit(db, row, patch, row["revision"], row["edit_revision"])
        imported += 1
    require(imported, "None of the session files are indexed under the selected root.")
    return {
        "id": workspace,
        "imported": imported,
        "missing": missing,
        "draft_conflicts": draft_conflicts,
    }


def export_session(rows, roots, root, prefix):
    require(
        isinstance(root, str) and root in roots, "Choose an indexed root to export."
    )
    source = prefix or roots[root][1]
    require(
        isinstance(source, str) and len(source) <= 4096, "Invalid export path prefix."
    )
    path_type = (
        PureWindowsPath if re.match(r"[A-Za-z]:|\\\\", source) else PurePosixPath
    )
    destination = path_type(source)
    require(
        destination.is_absolute() and ".." not in destination.parts,
        "Export prefix must be an absolute path.",
    )
    items = []
    for row in rows:
        path = str(destination.joinpath(*PurePosixPath(row["path"]).parts))
        location = {"type": "unclustered"}
        if row["native_location"]:
            location = json.loads(row["native_location"])
        elif row["assignment"]:
            metadata = json.loads(row["tags"]) | json.loads(row["patch"] or "{}")
            release = metadata.get("musicbrainz_albumid") or []
            recording = metadata.get("musicbrainz_recordingid") or []
            if (
                recording
                and recording[0] == row["assignment"]
                and release
                and MBID.fullmatch(release[0])
            ):
                location = {
                    "type": "track",
                    "recording_id": row["assignment"],
                    "album_id": release[0],
                }
            else:
                location = {"type": "nat", "recording_id": row["assignment"]}
        if (
            row["cluster"]
            and not row["assignment"]
            and location["type"] != "album_unmatched"
        ):
            location = {
                "type": "cluster",
                "cluster_title": row["cluster"],
                "cluster_artist": location.get("cluster_artist", ""),
            }
        item = {"file_path": path, "location": location}
        if row["patch"]:
            patch = json.loads(row["patch"])
            item["metadata"] = {
                "tags": {
                    key: value if value is not None else []
                    for key, value in patch.items()
                }
            }
        items.append(item)
    require(items, "The workspace contains no files in this root.")
    value = {
        "version": SessionConstants.SESSION_FORMAT_VERSION,
        "options": {
            "rename_files": False,
            "move_files": False,
            "enable_tag_saving": False,
        },
        "items": items,
        "album_track_overrides": {},
        "album_overrides": {},
        "unmatched_albums": [],
    }
    return gzip.compress(yaml.safe_dump(value, allow_unicode=True).encode("utf-8"))
