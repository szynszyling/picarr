# SPDX-License-Identifier: GPL-2.0-or-later
"""Turn MusicBrainz responses into track tags the way Picard does.

Picard builds tags inside ``Album`` while it loads a release for its desktop
views. The same objects are used here, without registering them anywhere, so
that every metadata option (translation, standardisation, relationships, genres)
behaves exactly as it does in Picard.
"""

from picard.album import Album, _copy_artist_nodes, _create_artist_node_dict
from picard.config import get_config
from picard.mbjson import recording_to_metadata, release_group_to_metadata
from picard.metadata import Metadata
from picard.releasegroup import ReleaseGroup
from picard.track import Track

RELEASE_TRACK_LIMIT = 500
RELATIONSHIPS = (
    "artist-rels",
    "label-rels",
    "recording-rels",
    "release-rels",
    "series-rels",
    "url-rels",
    "work-rels",
)
RECORDING_RELATIONSHIPS = "artist-rels+label-rels+recording-rels+release-rels+url-rels+work-rels+work-level-rels"


def _genre_includes():
    return ["genres", "tags"] if get_config().setting["use_genres"] else []


def release_includes():
    setting = get_config().setting
    includes = [
        "aliases",
        "annotation",
        "artist-credits",
        "artists",
        "discids",
        "isrcs",
        "labels",
        "media",
        "recordings",
        "release-groups",
    ]
    if setting["release_ars"] or setting["track_ars"]:
        includes += [*RELATIONSHIPS, "release-group-level-rels"]
        if setting["track_ars"]:
            includes += ["recording-level-rels", "work-level-rels"]
    return "+".join(includes + _genre_includes())


def recording_includes():
    setting = get_config().setting
    includes = ["aliases", "artist-credits", "isrcs"]
    if setting["track_ars"]:
        includes += [*RELATIONSHIPS, "work-level-rels"]
    return "+".join(includes + _genre_includes())


def release_nodes(release):
    for medium in release.get("media") or []:
        if medium.get("pregap"):
            yield medium["pregap"]
        yield from medium.get("tracks") or []
        yield from medium.get("data-tracks") or []


def missing_recording_relationships(release):
    return get_config().setting["track_ars"] and any(
        "relations" not in track["recording"] for track in release_nodes(release)
    )


def _credited(node):
    node.setdefault("artist-credit", [])
    return node


def build_release(release):
    """Return ``[(release_track_node, metadata)]`` for every track of a release."""
    _credited(release)
    for track in release_nodes(release):
        _credited(track)
        _credited(track["recording"])

    album = Album(release["id"])
    album._new_metadata = Metadata()
    album._new_tracks = []
    album._release_artist_nodes = _create_artist_node_dict(release)
    album.release_group = ReleaseGroup("")
    if group := release.get("release-group"):
        album.release_group = ReleaseGroup(group.get("id", ""))
        if group.get("id"):
            _copy_artist_nodes(album._release_artist_nodes, _credited(group))
            release_group_to_metadata(
                group, album.release_group.metadata, album.release_group
            )
    release.setdefault("media", [])
    album._setup_release_metadata(release)
    album._release_node = release
    album._load_tracks()
    if album.errors:
        raise ValueError("MusicBrainz release metadata could not be processed.")
    return list(
        zip(
            list(release_nodes(release))[:RELEASE_TRACK_LIMIT],
            (track.metadata for track in album._new_tracks),
        )
    )


def build_recording(recording):
    track = Track(recording["id"])
    recording_to_metadata(_credited(recording), track.metadata, track)
    track._customize_metadata()
    return track.metadata
