# SPDX-License-Identifier: GPL-2.0-or-later
import base64
import copy
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from picard.cluster import Cluster
from picard.config import get_config
from picard.mbjson import (
    countries_from_node,
)
from picard.metadata import Metadata
from picard.webservice.api_helpers.acoustid import AcoustIdAPIHelper
from picard.webservice.api_helpers.musicbrainz import (
    build_lucene_query,
    escape_lucene_query,
)

from . import cover_archive, riplog
from .album_match import compare_album, value
from .albums import (
    album_members,
    auto_accept_proposal,
    proposal_conflict,
    split_verified_editions,
)
from .http import MBID, ids, musicbrainz_tag_patch, require, tags
from .media import directory, opened, safe_relative, stamp
from .musicbrainz_links import identifier_route
from .release import (
    RECORDING_RELATIONSHIPS,
    build_recording,
    build_release,
    missing_recording_relationships,
    recording_includes,
    release_includes,
    release_nodes,
)
from .release_audit import compare_covers
from .release_audit import release_ids as audit_release_ids
from .settings import preferences as configured_preferences
from .store import Problem, Store, dump, uid


def enqueue_request(db, data):
    action = data.get("action")
    require(
        isinstance(action, str)
        and action
        in {
            "search",
            "lookup",
            "release",
            "recording",
            "versions",
            "cluster",
            "fingerprint",
            "cdlog",
        },
        "Unknown metadata action.",
    )
    payload = {"action": action}
    if action in {"release", "recording", "versions"}:
        mbid = data.get("mbid")
        require(
            isinstance(mbid, str) and MBID.fullmatch(mbid),
            "Enter a valid MusicBrainz ID.",
        )
        payload["mbid"] = mbid
    if action == "search":
        query = data.get("query")
        entity = data.get("entity", "release")
        require(
            isinstance(query, str) and 0 < len(query.strip()) <= 140,
            "Enter a provider search query.",
        )
        require(
            entity in ("release", "recording", "artist"), "Invalid MusicBrainz entity."
        )
        payload.update(query=query, entity=entity)
    if action in {"lookup", "cluster", "fingerprint", "cdlog"} or data.get("files"):
        payload["files"] = ids(data.get("files"))
    if action != "cluster" and payload.get("files"):
        payload["files"] = [
            file_id
            for file_id in payload["files"]
            if file_lookup_enabled(db, Store.file(db, file_id))
        ]
        require(payload["files"], "The selection contains only local-only files.")
    if action == "lookup" and data.get("album_context") is True:
        payload["album_context"] = True
    if action == "fingerprint":
        require(len(payload["files"]) == 1, "Select one track for AcoustID.")
    if action == "cluster":
        workspace, revision = data.get("workspace"), data.get("revision")
        require(
            isinstance(workspace, str) and type(revision) is int,
            "Expected workspace revision.",
        )
        payload.update(workspace=workspace, revision=revision)
    return Store.enqueue(db, "matches", payload)


def file_lookup_enabled(db, row):
    return (
        not row["local_only"]
        and not db.execute(
            "SELECT 1 FROM album_policy WHERE album=? AND local_only=1",
            (row["group_id"],),
        ).fetchone()
    )


def cached_metadata(row, *, pending=False):
    data = json.loads(row["tags"])
    if pending:
        data.update(json.loads(row["patch"] or "{}"))
    metadata = Metadata()
    for key, values in data.items():
        if values is not None:
            metadata[key] = values
    metadata.length = row["duration"] or 0
    return metadata


def visible_tags(metadata):
    return {
        key: values for key, values in metadata.rawitems() if not key.startswith("~")
    }


def explain_match(observed, candidate):
    signals = {
        tag: "same" if observed.getall(tag) == candidate.getall(tag) else "different"
        for tag in (
            "title",
            "artist",
            "album",
            "tracknumber",
            "totaltracks",
            "discnumber",
            "totaldiscs",
        )
        if observed.getall(tag) and candidate.getall(tag)
    }
    if observed.length and candidate.length:
        signals["duration"] = abs(observed.length - candidate.length)
    return signals


def suggest_tracks(observed, candidates):
    scores = sorted(
        (
            (observed.compare(candidate), index)
            for index, candidate in enumerate(candidates)
        ),
        key=lambda entry: (-entry[0], entry[1]),
    )[:3]
    suggestions = [
        {
            "index": index,
            "score": round(score, 3),
            "signals": explain_match(observed, candidates[index]),
        }
        for score, index in scores
    ]
    notices = []
    if not suggestions:
        notices.append("This release has no track candidates.")
    else:
        if len(scores) >= 2 and round(scores[0][0] - scores[1][0], 3) <= 0.05:
            notices.append(
                "Ambiguous match. The two highest scores are within five percentage points."
            )
        if len(suggestions[0]["signals"]) < 2:
            notices.append(
                "Limited evidence. Fewer than two metadata fields could be compared."
            )
    return suggestions, notices


SCRIPT_WALL_SECONDS = 60


class Providers:
    def __init__(self, worker):
        self.worker = worker
        self.tagger = worker.media.tagger

    def request(self, job, key, submit):
        with self.worker.store.connect() as db:
            cached = db.execute(
                "SELECT body FROM provider_cache WHERE key=? AND expires>?",
                (key, time.time()),
            ).fetchone()
        if cached:
            return json.loads(cached["body"])
        returned = []

        def receive(document, reply, error):
            status = (
                self.tagger.webservice.http_response_code(reply)
                if reply is not None and error
                else None
            )
            returned.append((document, error, status))

        request = submit(receive)
        with self.worker.store.connect() as db:
            deadline = time.monotonic() + configured_preferences(db)["request_timeout"]
        try:
            while not returned:
                self.worker.checkpoint(job)
                if time.monotonic() >= deadline:
                    raise ValueError(
                        "Metadata provider timed out or asked Picarr to retry later."
                    )
                self.worker.stopped.wait(0.05)
        finally:
            if not returned:
                self.tagger.webservice.abort_task(request)
        document, error, status = returned[0]
        if status in {429, 503}:
            raise ValueError(
                f"Metadata provider temporarily unavailable (HTTP {status}). Retry later."
            )
        if error or not isinstance(document, (dict, bytes)):
            raise ValueError("Metadata provider did not return a usable response.")
        response = json.loads(document) if isinstance(document, bytes) else document
        if (
            not isinstance(response, dict)
            or response.get("status") == "error"
            or len(dump(response)) > 24_000_000
        ):
            raise ValueError("Metadata provider rejected the request.")
        with self.worker.store.connect(write=True) as db:
            db.execute("DELETE FROM provider_cache WHERE expires<=?", (time.time(),))
            db.execute(
                "INSERT OR REPLACE INTO provider_cache VALUES (?,?,?)",
                (key, dump(response), time.time() + 86400),
            )
        return response

    def musicbrainz(self, job, route, query):
        contact = os.environ.get("PICARR_CONTACT", "")
        if (
            not contact
            or not contact.isascii()
            or not all(32 <= ord(ch) < 127 for ch in contact)
        ):
            raise ValueError(
                "Set PICARR_CONTACT to an administrator email or URL to enable MusicBrainz."
            )
        return self.request(
            job,
            dump([route, query]),
            lambda callback: self.tagger.mb_api.get(
                route,
                callback,
                unencoded_queryargs=query | {"fmt": "json"},
                mblogin=False,
                headers={"User-Agent": f"Picarr/0.1 ({contact})"},
            ),
        )

    def release(self, job, release_id):
        query = {"inc": release_includes()}
        response = self.musicbrainz(job, f"/release/{release_id}", query)
        if not missing_recording_relationships(response):
            return response
        # MusicBrainz omits recording relationships from large releases.
        relations, offset = {}, 0
        while True:
            page = self.musicbrainz(
                job,
                "/recording",
                {
                    "release": release_id,
                    "inc": RECORDING_RELATIONSHIPS,
                    "limit": "100",
                    "offset": str(offset),
                },
            )
            recordings = page.get("recordings") or []
            for recording in recordings:
                relations[recording["id"]] = recording.get("relations", [])
            offset += len(recordings)
            if not recordings or offset >= page.get("recording-count", 0):
                break
        for track in release_nodes(response):
            recording = track["recording"]
            recording.setdefault("relations", relations.get(recording["id"], []))
        with self.worker.store.connect(write=True) as db:
            db.execute(
                "UPDATE provider_cache SET body=? WHERE key=?",
                (dump(response), dump([f"/release/{release_id}", query])),
            )
        return response

    def evaluate_scripts(self, job, script, rows, *, naming=False):
        items = []
        for row in rows:
            self.worker.checkpoint(job)
            context = cached_metadata(row, pending=not naming)
            items.append({"tags": visible_tags(context), "duration": context.length})
        naming_settings = {}
        if naming:
            settings = get_config().setting
            naming_settings = {
                key: settings[key]
                for key in (
                    "windows_compatibility",
                    "replace_dir_separator",
                    "ascii_filenames",
                    "win_compat_replacements",
                    "replace_spaces_with_underscores",
                )
            }
            with self.worker.store.connect() as db:
                prefs = configured_preferences(db)
            naming_settings.update(
                windows_compatibility=prefs["windows_names"],
                ascii_filenames=prefs["ascii_names"],
            )
        data = dump(
            {
                "script": script,
                "items": items,
                "naming": naming,
                "settings": naming_settings,
            }
        ).encode()
        with tempfile.TemporaryFile() as request, tempfile.TemporaryFile() as output:
            # Give the child the complete request even if it starts reading after a poll.
            request.write(data)
            request.seek(0)
            with subprocess.Popen(
                [sys.executable, "-m", "picarr.script_runner"],
                stdin=request,
                stdout=output,
            ) as process:
                deadline = time.monotonic() + SCRIPT_WALL_SECONDS
                try:
                    while True:
                        self.worker.checkpoint(job)
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise ValueError(
                                "Script preview exceeded its execution deadline."
                            )
                        try:
                            process.wait(timeout=min(remaining, 0.2))
                            break
                        except subprocess.TimeoutExpired:
                            continue
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait()
            if process.returncode:
                raise ValueError(
                    "Script preview exceeded its resource limits or the evaluator exited."
                )
            output.seek(0)
            response = json.load(output)
        if "error" in response:
            raise ValueError(f"Script preview failed: {response['error']}")
        return response["results"]

    def scripts(self, job, payload):
        with self.worker.store.connect() as db:
            rows = [Store.file(db, file) for file in payload["files"]]
        changes = []
        results = self.evaluate_scripts(job, payload["script"], rows)
        for row, result in zip(rows, results):
            protected = set(json.loads(row["protected_tags"]))
            patch = tags(
                {
                    key: value
                    for key, value in result["patch"].items()
                    if key not in protected
                }
            )
            output = result["output"]
            before = visible_tags(cached_metadata(row, pending=True))
            if patch or output:
                changes.append(
                    {
                        "id": row["id"],
                        "path": row["path"],
                        "patch": patch,
                        "before": {key: before.get(key) for key in patch},
                        "output": str(output)[:1024],
                        "revision": row["revision"],
                        "edit_revision": row["edit_revision"],
                    }
                )
        self.worker.checkpoint(job, {"script_changes": changes})

    def naming(self, job, payload):
        with self.worker.store.connect() as db:
            rows = [Store.file(db, file) for file in payload["files"]]
        changes = []
        destinations = set()
        results = self.evaluate_scripts(job, payload["script"], rows, naming=True)
        for row, result in zip(rows, results):
            self.worker.checkpoint(job)
            source = Path(row["path"])
            try:
                if "error" in result:
                    raise ValueError(result["error"])
                output = result["output"]
                if not output.strip():
                    raise ValueError("Script produced an empty filename.")
                relative = safe_relative(output + source.suffix)
                if not payload["move"]:
                    if len(relative.parts) != 1:
                        raise ValueError(
                            "Enable moves to use directories in a naming script."
                        )
                    relative = source.parent / relative
                if relative == source:
                    continue
                destination_key = (row["root"], str(relative).casefold())
                if destination_key in destinations:
                    raise ValueError(
                        "Two selected tracks have the same planned destination."
                    )
                destinations.add(destination_key)
                directories = self.worker.check_move(row, relative)
                changes.append(
                    {
                        "id": row["id"],
                        "path": str(source),
                        "destination": str(relative),
                        "root": row["root"],
                        "directories": directories,
                        "case_only": str(source).casefold() == str(relative).casefold(),
                        "patch": {},
                        "before": {},
                        "revision": row["revision"],
                        "edit_revision": row["edit_revision"],
                        "conflict": False,
                    }
                )
            except Exception as exc:  # noqa: BLE001
                message = (
                    str(exc)
                    if isinstance(exc, ValueError)
                    else "Cannot use the planned destination."
                )
                changes.append(
                    {
                        "id": row["id"],
                        "path": str(source),
                        "conflict": True,
                        "error": message,
                    }
                )
        valid = [change for change in changes if not change["conflict"]]
        plan = None
        if valid and not payload.get("defer_plan"):
            plan = uid()
            with self.worker.store.connect(write=True) as db:
                db.execute(
                    "INSERT INTO plans(id,created,changes) VALUES (?,?,?)",
                    (plan, time.time(), dump(valid)),
                )
        self.worker.checkpoint(job, {"naming_changes": changes, "plan": plan})

    def cover_search(self, job, payload):
        contact = os.environ.get("PICARR_CONTACT", "")
        if (
            not contact
            or not contact.isascii()
            or not all(32 <= ord(ch) < 127 for ch in contact)
        ):
            raise ValueError("Set PICARR_CONTACT to use Cover Art Archive.")
        with self.worker.store.connect() as db:
            resolution = configured_preferences(db)["cover_resolution"]
        key = dump(["cover-art-2", payload["release"], resolution])
        with self.worker.store.connect() as db:
            cached = db.execute(
                "SELECT body FROM provider_cache WHERE key=? AND expires>?",
                (key, time.time()),
            ).fetchone()
        if cached:
            candidates = json.loads(cached["body"])
            if all(
                (self.worker.media.uploads / (item["digest"] + ".jpg")).is_file()
                and (self.worker.media.artwork / (item["digest"] + ".jpg")).is_file()
                for item in candidates
            ):
                self.worker.checkpoint(job, {"covers": candidates, "file": payload})
                return
        candidates = []
        errors = 0
        front = False
        try:
            for entries in self.cover_sources(
                job, payload["release"], contact, resolution
            ):
                for item in entries:
                    self.worker.checkpoint(job)
                    download = (
                        cover_archive.fetch_linked
                        if item.get("linked")
                        else cover_archive.fetch
                    )
                    try:
                        content = download(
                            item["url"],
                            2_000_000,
                            {"image/jpeg", "image/png"},
                            contact,
                        )
                        if content is None:
                            continue
                        digest = self.worker.media.save_upload(
                            content,
                            maximum=int(resolution)
                            if resolution != "original"
                            else None,
                        )
                    except (OSError, ValueError):
                        errors += 1
                        continue
                    candidate = {"digest": digest, "label": item["label"]}
                    if "source" in item:
                        candidate["source"] = item["source"]
                    candidates.append(candidate)
                    front = front or is_front(item)
                # Picard only asks the next source while a front cover is missing.
                if front:
                    break
        except (OSError, TypeError):
            raise ValueError("Cover Art Archive is unavailable.") from None
        if errors and not candidates:
            raise ValueError(
                "The provider returned no downloadable JPEG or PNG artwork."
            )
        if not errors:
            with self.worker.store.connect(write=True) as db:
                db.execute(
                    "INSERT OR REPLACE INTO provider_cache VALUES (?,?,?)",
                    (key, dump(candidates), time.time() + 86400),
                )
        self.worker.checkpoint(job, {"covers": candidates, "file": payload})

    def fingerprint(self, job, row):
        filename = os.environ.get("PICARR_ACOUSTID_KEY_FILE")
        key = (
            Path(filename).read_text().strip()
            if filename
            else os.environ.get("PICARR_ACOUSTID_KEY")
        )
        if not key:
            raise ValueError(
                "Set a personal AcoustID API key to enable fingerprint lookup."
            )
        path = Path(row["path"])
        root = self.worker.roots.get(row["root"])
        if not root or row["state"] != "available":
            raise ValueError("The track is unavailable.")
        with (
            directory(root[1], path.parts[:-1], row["root_identity"]) as parent,
            opened(parent, path.name) as (fd, info),
        ):
            if stamp(info) != row["stamp"]:
                raise ValueError("File changed before fingerprinting. Scan again.")
            try:
                result = subprocess.run(
                    ["fpcalc", "-json", "-length", "120", f"/proc/self/fd/{fd}"],
                    pass_fds=(fd,),
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
                document = json.loads(result.stdout)
                duration = str(round(document["duration"]))
                fingerprint = document["fingerprint"]
            except (
                OSError,
                subprocess.TimeoutExpired,
                ValueError,
                KeyError,
                TypeError,
            ):
                raise ValueError(
                    "Chromaprint could not fingerprint this file."
                ) from None
        self.worker.checkpoint(job)
        settings = get_config().setting

        def submit(callback):
            previous = settings["acoustid_apikey"]
            settings["acoustid_apikey"] = key
            try:
                return AcoustIdAPIHelper(self.tagger.webservice).query_acoustid(
                    callback,
                    duration=duration,
                    fingerprint=fingerprint,
                    meta="recordings",
                )
            finally:
                settings["acoustid_apikey"] = previous

        response = self.request(
            job, dump(["acoustid", row["id"], row["stamp"]]), submit
        )
        candidates = []
        for item in response.get("results", [])[:10]:
            for recording in item.get("recordings", [])[:10]:
                if MBID.fullmatch(recording.get("id", "")):
                    candidates.append(
                        summary(recording | {"score": item.get("score")}, "recording")
                    )
        self.worker.checkpoint(
            job, {"candidates": candidates, "selection": [row["id"]]}
        )

    def rip_log_lookup(self, job, rows):
        """Releases for the discs described by the rip logs next to these files."""
        folders = {}
        for row in rows:
            folder = Path(row["path"]).parent
            folders[row["root"], folder] = row["root_identity"]
            # Logs for a multi-disc set often sit above the disc folders.
            if re.fullmatch(r"(?i)(cd|disc|disk)[ _.-]*[0-9]+", folder.name):
                folders[row["root"], folder.parent] = row["root_identity"]
        discs = {}
        for (root, folder), identity in folders.items():
            if root not in self.worker.roots:
                continue
            try:
                for disc in riplog.discs(
                    self.worker.roots[root][1], identity, folder.parts
                ):
                    discs[disc.id] = disc
            except OSError:
                raise ValueError("The album folder is unavailable.") from None
        if not discs:
            raise ValueError(
                "No readable rip log (EAC, XLD, whipper, cyanrip or dBpoweramp) "
                "was found beside these files."
            )
        releases = {}
        for disc in list(discs.values())[:5]:
            self.worker.checkpoint(job)
            response = self.musicbrainz(
                job,
                f"/discid/{disc.id}",
                # The table of contents finds close matches for unknown discs.
                {"toc": disc.toc_string, "inc": "artist-credits+labels+media"},
            )
            for item in response.get("releases", []):
                releases[item["id"]] = summary(item, "release")
        return {
            "candidates": list(releases.values())[:100],
            "selection": [row["id"] for row in rows],
        }

    def matches(self, job, payload):
        action = payload["action"]
        with self.worker.store.connect() as db:
            rows = [Store.file(db, file) for file in payload.get("files", [])]
            if action != "cluster" and rows:
                rows = [row for row in rows if file_lookup_enabled(db, row)]
                require(rows, "The selection contains only locally managed files.")
        if action == "cluster":
            self.cluster(payload, rows)
            return
        if action == "fingerprint":
            self.fingerprint(job, rows[0])
            return
        if action == "cdlog":
            result = self.rip_log_lookup(job, rows)
            self.worker.checkpoint(job, result)
            return
        if action in {"release", "recording"}:
            if action == "release":
                response = self.release(job, payload["mbid"])
            else:
                response = self.musicbrainz(
                    job, f"/recording/{payload['mbid']}", {"inc": recording_includes()}
                )
            if action == "release":
                with self.worker.store.connect() as db:
                    countries = configured_preferences(db).get("countries", [])
                candidates = release_tracks(response, countries)
            else:
                candidates = [recording_candidate(response)]
            local = [
                {
                    "id": row["id"],
                    "title": row["title"],
                    "path": row["path"],
                    "revision": row["revision"],
                    "edit_revision": row["edit_revision"],
                }
                for row in rows
            ]
            candidate_metadata = [
                Metadata(track["tags"], length=track["duration"])
                for track in candidates
            ]
            for row, item in zip(rows, local):
                item["suggestions"], item["notices"] = suggest_tracks(
                    cached_metadata(row), candidate_metadata
                )
            result = {
                "tracks": candidates,
                "release": payload["mbid"] if action == "release" else None,
                "files": local,
                "title": response.get("title", ""),
            }
        elif action == "versions":
            response = self.musicbrainz(
                job,
                "/release",
                {
                    "release-group": payload["mbid"],
                    "inc": "artist-credits+labels+media",
                    "limit": "100",
                },
            )
            result = {
                "versions": sorted(
                    (summary(item, "release") for item in response.get("releases", [])),
                    key=lambda item: (item["date"] or "9999", item["country"] or ""),
                ),
                "total": response.get("release-count", 0),
            }
        elif action == "lookup":
            result = self.contextual_lookup(
                job, rows, album_context=payload.get("album_context", False)
            )
        else:
            entity = payload.get("entity", "release")
            if direct := identifier_route(payload["query"]):
                # An ISRC or disc ID names its matches; no text search needed.
                route, entity = direct
                response = self.musicbrainz(job, route, {"inc": "artist-credits"})
            else:
                response = self.musicbrainz(
                    job,
                    f"/{entity}",
                    {
                        "query": payload["query"]
                        if get_config().setting["use_adv_search_syntax"]
                        else escape_lucene_query(payload["query"]),
                        "limit": str(get_config().setting["query_limit"]),
                    },
                )
            result = {
                "candidates": [
                    summary(item, entity) for item in response.get(entity + "s", [])
                ],
                "selection": payload.get("files", []),
            }
        self.worker.checkpoint(job, result)

    def album_lookup(self, job, payload):
        workspace = payload["workspace"]
        counts = {"accepted": 0, "ready": 0, "attention": 0, "local": 0, "processed": 0}
        pending = list(payload["albums"])
        for position, album in enumerate(pending):
            self.worker.checkpoint(job, counts)
            try:
                state, data = self.lookup_album(job, album, payload)
            except (ValueError, Problem) as exc:
                state, data = "attention", {"reasons": [str(exc)]}
            verified = (
                data.get("audit", {}).get("release_ids", {}).get("verified_ids", [])
            )
            if len(verified) > 1 and not payload.get("release"):
                with self.worker.store.connect(write=True) as db:
                    current = db.execute(
                        "SELECT 1 FROM album_proposals WHERE workspace=? AND album=? AND job=?",
                        (workspace, album, job),
                    ).fetchone()
                    split = (
                        split_verified_editions(db, album, set(verified))
                        if current
                        else []
                    )
                    if split:
                        db.executemany(
                            "INSERT OR REPLACE INTO album_proposals VALUES (?,?,?,'queued','{}')",
                            ((workspace, group, job) for group in [album, *split]),
                        )
                        pending.extend(
                            group
                            for group in [album, *split]
                            if group not in pending[position + 1 :]
                        )
                        db.execute(
                            "UPDATE jobs SET payload=json_set(payload,'$.albums',json(?)) WHERE id=?",
                            (dump(list(dict.fromkeys(pending))), job),
                        )
                if split:
                    continue
            state = self.save_album_proposal(
                job, workspace, album, state, data, queued=True
            )
            counts[state] += 1
            counts["processed"] += 1
            self.worker.checkpoint(job, counts)
        return "partial" if counts["attention"] else "done"

    def save_album_proposal(self, job, workspace, album, state, data, *, queued=False):
        with self.worker.store.connect(write=True) as db:
            cursor = db.execute(
                "INSERT INTO album_proposals VALUES (?,?,?,?,?) "
                "ON CONFLICT(workspace,album) DO UPDATE SET "
                "job=excluded.job,state=excluded.state,data=excluded.data "
                + ("WHERE album_proposals.job=excluded.job" if queued else ""),
                (workspace, album, job, state, dump(data)),
            )
            if cursor.rowcount:
                if data.get("audit"):
                    db.execute(
                        "DELETE FROM album_audits WHERE workspace=? AND album=?",
                        (workspace, album),
                    )
                return auto_accept_proposal(
                    db, workspace, album, {"state": state, "data": data}
                )
        return state

    def audit_release(
        self, job, rows, expected, verified=(), *, has_cover=None, preferences=None
    ):
        preferences = preferences or {}
        identifiers = audit_release_ids(rows, expected, verified)
        reference, notice = None, None
        if not expected:
            notice = "Select or tag a release before checking reference artwork."
        elif has_cover is False:
            notice = "MusicBrainz reports no front cover for this release."
        else:
            try:
                reference = self.front_cover_reference(
                    job, expected, preferences.get("cover_resolution", "500")
                )
                if reference is None:
                    notice = "Cover Art Archive has no approved front cover for this release."
            except (OSError, ValueError, TypeError) as exc:
                notice = (
                    str(exc)
                    if isinstance(exc, ValueError)
                    else "Cover Art Archive is unavailable."
                )
        return {
            "release_ids": identifiers,
            "covers": compare_covers(
                rows,
                self.worker.media.artwork,
                reference,
                tolerance=preferences.get("cover_tolerance", 9) / 100,
                unavailable=notice,
            ),
        }

    @staticmethod
    def cover_manifest(release, contact, resolution):
        if resolution == "500":
            return cover_archive.manifest(release, contact)
        return cover_archive.manifest(release, contact, resolution)

    def cover_sources(self, job, release, contact, resolution):
        """Picard's cover sources, in its order, each asked only when reached."""
        yield self.cover_manifest(release, contact, resolution)
        details = self.musicbrainz(
            job, f"/release/{release}", {"inc": "release-groups+url-rels"}
        )
        yield cover_archive.linked_covers(details)
        group = (details.get("release-group") or {}).get("id", "")
        if MBID.fullmatch(group):
            yield [
                item | {"label": item["label"] + " (release group)"}
                for item in cover_archive.manifest(
                    group, contact, resolution, entity="release-group"
                )
            ]

    def front_cover_reference(self, job, release, resolution):
        key = dump(["cover-front", release, resolution])
        with self.worker.store.connect() as db:
            cached = db.execute(
                "SELECT body FROM provider_cache WHERE key=? AND expires>?",
                (key, time.time()),
            ).fetchone()
        if cached:
            digest = json.loads(cached["body"])
            if not digest or (self.worker.media.artwork / f"{digest}.jpg").is_file():
                return digest
        contact = os.environ.get("PICARR_CONTACT", "")
        if (
            not contact
            or not contact.isascii()
            or not all(32 <= ord(ch) < 127 for ch in contact)
        ):
            raise ValueError(
                "Configure PICARR_CONTACT to compare artwork with Cover Art Archive."
            )
        front = next(
            (
                entry
                for entry in self.cover_manifest(release, contact, resolution)
                if is_front(entry)
            ),
            None,
        )
        digest = None
        if front:
            self.worker.checkpoint(job)
            image = cover_archive.fetch(
                front["url"], 2_000_000, {"image/jpeg", "image/png"}, contact
            )
            if image is not None:
                digest = self.worker.media.save_upload(
                    image, maximum=int(resolution) if resolution != "original" else None
                )
        with self.worker.store.connect(write=True) as db:
            db.execute(
                "INSERT OR REPLACE INTO provider_cache VALUES (?,?,?)",
                (key, dump(digest), time.time() + 86400),
            )
        return digest

    def lookup_album(self, job, album, payload):
        with self.worker.store.connect() as db:
            indexed = db.execute(
                "SELECT title,artist,art FROM albums WHERE id=?", (album,)
            ).fetchone()
            rows = album_members(db, album)
            policy = db.execute(
                "SELECT local_only FROM album_policy WHERE album=?", (album,)
            ).fetchone()
            preferences = configured_preferences(db) | payload.get("preferences", {})
            preserve = set(preferences["preserve_tags"])
            artist_rules = {
                row["key"].removeprefix("artist:"): json.loads(row["value"])
                for row in db.execute(
                    "SELECT key,value FROM album_preferences WHERE key LIKE 'artist:%'"
                )
            }
        if not indexed:
            return "attention", {"reasons": ["Album left the library."]}
        data = {"album": dict(indexed)}
        if (policy and policy["local_only"]) or all(row["local_only"] for row in rows):
            return "local", data
        local = [
            row | {"tags": json.loads(row["tags"])}
            for row in rows
            if not row["local_only"]
        ]
        embedded = audit_release_ids(local)
        ignore_ids = get_config().setting["ignore_file_mbids"]
        release_ids = (
            set()
            if ignore_ids
            else {key for file in embedded["files"] for key in file["ids"]}
        )
        data["audit"] = {"release_ids": embedded}
        matchable = (
            [
                row
                | {
                    "tags": {
                        key: values
                        for key, values in row["tags"].items()
                        if not key.startswith("musicbrainz_")
                    }
                }
                for row in local
            ]
            if ignore_ids
            else local
        )
        forced = payload.get("release")
        candidate_ids = (
            [forced]
            if forced
            else sorted(release_ids) + payload.get("candidate_releases", [])
        )
        request_errors = []
        if not forced:
            search = {"release": indexed["title"]}
            if indexed["artist"] and indexed["artist"] != "Various Artists":
                search["artist"] = indexed["artist"]
            try:
                found = self.musicbrainz(
                    job,
                    "/release",
                    {"query": build_lucene_query(search), "limit": "15"},
                )
            except ValueError as exc:
                request_errors.append(str(exc))
                found = {}
            # Search relevance supplies candidates. Compatibility is determined below.
            candidates = sorted(
                found.get("releases", []),
                key=lambda candidate: (
                    abs((candidate.get("track-count") or len(rows)) - len(rows)),
                    -(int(candidate.get("score") or 0)),
                ),
            )
            candidate_ids += [
                candidate["id"]
                for candidate in candidates
                if MBID.fullmatch(candidate.get("id", ""))
            ]
        ranked = []
        for candidate in list(dict.fromkeys(candidate_ids))[:8]:
            self.worker.checkpoint(job)
            try:
                release = self.release(job, candidate)
                if release.get("id") != candidate:
                    raise ValueError(
                        "MusicBrainz returned a different release ID than requested."
                    )
                tracks = release_tracks(release, preferences.get("countries", []))
                details = summary(release, "release")
                details["format"] = " / ".join(
                    dict.fromkeys(
                        medium["format"]
                        for medium in release.get("media", [])
                        if medium.get("format")
                    )
                )
                details["status"] = release.get("status")
                group = release.get("release-group") or {}
                details["group"] = group.get("id")
                details["types"] = [
                    group.get("primary-type"),
                    *(group.get("secondary-types") or []),
                ]
                details["countries"] = sorted(release_countries(release))
                details["country"] = preferred_release_country(
                    release, preferences.get("countries", [])
                )
                details["has_cover"] = bool(
                    (release.get("cover-art-archive") or {}).get("front")
                )
            except ValueError as exc:
                request_errors.append(str(exc))
                continue
            except (AttributeError, KeyError, TypeError):
                request_errors.append(
                    "MusicBrainz returned incomplete metadata for a candidate release."
                )
                continue
            fit = compare_album(matchable, details, tracks, preferences)
            ranked.append((details, fit, tracks))
        ranked.sort(key=lambda result: result[1]["ranking_score"], reverse=True)
        if not ranked:
            data["audit"] = self.audit_release(job, local, None)
            return "attention", data | {
                "reasons": list(dict.fromkeys(request_errors))
                or ["MusicBrainz returned no suitable releases."]
            }
        selected, best, tracks = ranked[0]
        verified = {entry[0]["id"] for entry in ranked}
        if forced:
            for embedded_id in sorted(release_ids - verified)[:8]:
                try:
                    detail = self.release(job, embedded_id)
                    if detail.get("id") == embedded_id:
                        verified.add(embedded_id)
                except ValueError:
                    continue
        data["audit"] = self.audit_release(
            job,
            local,
            selected["id"],
            verified,
            has_cover=selected["has_cover"],
            preferences=preferences,
        )
        comparable = ranked[1][1] if len(ranked) > 1 else None
        reasons = list(dict.fromkeys(request_errors))
        if len(release_ids) > 1 and not forced:
            reasons.append("Local files contain contradictory MusicBrainz release IDs.")
        if (
            data["audit"]["release_ids"]["counts"].get("invalid")
            and not forced
            and not ignore_ids
        ):
            reasons.append("Some embedded MusicBrainz release IDs are invalid.")
        if (
            data["audit"]["release_ids"]["counts"].get("different")
            and not forced
            and not ignore_ids
        ):
            reasons.append(
                "The leading MusicBrainz candidate disagrees with an embedded release ID."
            )
        if (
            best["compatibility"] < preferences.get("minimum_compatibility", 79) / 100
            or best["unmatched"]
        ):
            reasons.append(
                "Track evidence is insufficient to map every local file confidently."
            )
        if best["ambiguous"]:
            reasons.append("Some local files have similarly strong track assignments.")
        if (
            comparable
            and abs(best["ranking_score"] - comparable["ranking_score"])
            <= preferences.get("ambiguity_margin", 3.5) / 100
            and not forced
        ):
            reasons.append("Multiple releases are similarly compatible.")
        changes = []
        for match in best["mapping"]:
            row = local[match["local"]]
            candidate = tracks[match["release_track"]]
            protected = set(json.loads(row["protected_tags"])) | preserve
            patch = {
                key: values
                for key, values in musicbrainz_tag_patch(
                    candidate["tags"], protected
                ).items()
                if row["tags"].get(key) != values
            }
            conflict = proposal_conflict(row, patch)
            changes.append(
                {
                    "id": row["id"],
                    "path": row["path"],
                    "patch": tags(patch),
                    "before": {key: row["tags"].get(key) for key in patch},
                    "recording": candidate["recording"],
                    "release_track": candidate.get("track"),
                    "confidence": match["score"],
                    "evidence": match["evidence"],
                    "conflict": bool(conflict),
                }
            )
        if preferences.get("tag_scripts") or artist_rules:
            processed = copy.deepcopy(changes)
            try:
                self.apply_album_pipeline(
                    job, local, processed, preferences, artist_rules
                )
            except (ValueError, Problem) as exc:
                reasons.append(f"Could not finish album tagging: {exc}")
            else:
                changes = processed
        conflict_count = sum(change["conflict"] for change in changes)
        matching_reasons = list(reasons)
        if conflict_count:
            reasons.append(
                f"{conflict_count} file(s) have conflicting drafts, unavailable media, or local-only policy."
            )
        return ("attention" if reasons else "ready"), data | {
            "release": selected,
            "other_versions": [
                details | {"confidence": fit["compatibility"]}
                for details, fit, _ in ranked[1:]
            ],
            "files": [
                {key: row[key] for key in ("id", "revision", "edit_revision")}
                for row in rows
            ],
            "changes": changes,
            "summary": {
                key: best[key]
                for key in (
                    "compatibility",
                    "unmatched",
                    "coverage",
                    "missing",
                    "additional_copies",
                    "ambiguous",
                )
            }
            | {
                "matched": len(best["mapping"]),
                "conflicting": conflict_count,
                "fields": sum(len(change["patch"]) for change in changes),
            },
            "reasons": reasons,
            "matching_reasons": matching_reasons,
            "evidence": best["reasons"],
        }

    def apply_album_pipeline(self, job, local, changes, preferences, artist_rules):
        source = {row["id"]: row for row in local}
        scripts = preferences.get("tag_scripts", [])
        if not scripts and not artist_rules:
            return
        contexts = []
        for change in changes:
            row = source[change["id"]]
            metadata = row["tags"] | change["patch"]
            contexts.append(row | {"tags": dump(metadata), "patch": None})
        if scripts and contexts:
            results = self.evaluate_scripts(job, "\n".join(scripts), contexts)
        else:
            results = [{"patch": {}} for _ in contexts]
        for change, result, context in zip(changes, results, contexts):
            row = source[change["id"]]
            protected = set(json.loads(row["protected_tags"])) | set(
                preferences["preserve_tags"]
            )
            values = json.loads(context["tags"])
            values.update(tags(result["patch"]))
            for field, identifier in (
                ("artist", "musicbrainz_artistid"),
                ("albumartist", "musicbrainz_albumartistid"),
            ):
                names, mbids = values.get(field) or [], values.get(identifier) or []
                if len(names) == len(mbids) and names:
                    values[field] = [
                        artist_rules[mbid]["preferred"]
                        if mbid in artist_rules and name == artist_rules[mbid]["source"]
                        else name
                        for name, mbid in zip(names, mbids)
                    ]
            patch = {
                field: proposed
                for field, proposed in values.items()
                if field not in protected and row["tags"].get(field) != proposed
            }
            change["conflict"] = proposal_conflict(row, patch)
            change["patch"] = tags(patch)
            change["before"] = {field: row["tags"].get(field) for field in patch}

    def album_operation(self, job, payload):
        """Apply an operation independently to each selected album."""
        from .albums import proposal
        from .http import Handler

        operation = payload["operation"]
        settings = payload["settings"]
        workspace = payload["workspace"]
        outcomes = []
        combined_changes = []
        pref = {}
        upload_digest = None
        if operation == "upload":
            try:
                upload_digest = self.worker.media.save_upload(
                    base64.b64decode(settings["upload"], validate=True)
                )
            except ValueError:
                raise ValueError("Choose a valid JPEG or PNG front cover.") from None
        refreshed_releases = set()
        if operation in {"refresh", "audit"}:
            with self.worker.store.connect() as db:
                pref = {
                    row["key"]: json.loads(row["value"])
                    for row in db.execute("SELECT key,value FROM album_preferences")
                }
        albums = (
            payload["albums"][:1]
            if operation == "artist" and settings.get("whole_artist")
            else payload["albums"]
        )
        for album in albums:
            self.worker.checkpoint(job)
            try:
                with self.worker.store.connect() as db:
                    rows = album_members(db, album)
                    saved = proposal(db, workspace, album)
                    policy = db.execute(
                        "SELECT local_only FROM album_policy WHERE album=?", (album,)
                    ).fetchone()
                local_only = (policy and policy["local_only"]) or all(
                    row["local_only"] for row in rows
                )
                if local_only and operation in {
                    "refresh",
                    "identify",
                    "audit",
                    "artwork",
                }:
                    raise ValueError("This album is managed locally.")
                files = [row["id"] for row in rows]
                release = self.album_release(rows, saved)
                if operation == "refresh":
                    if release and release not in refreshed_releases:
                        with self.worker.store.connect(write=True) as db:
                            forget_release(db, release)
                        refreshed_releases.add(release)
                    status, result = self.lookup_album(
                        job, album, {"release": release, "preferences": pref}
                    )
                    status = self.save_album_proposal(
                        job, workspace, album, status, result
                    )
                    if status == "attention":
                        raise ValueError(" ".join(result["reasons"]))
                    result = {"fields": result["summary"]["fields"]}
                elif operation == "audit":
                    rows = [row for row in rows if not row["local_only"]]
                    local_ids = {
                        key
                        for file in audit_release_ids(rows)["files"]
                        for key in file["ids"]
                    }
                    verified = set()
                    for mbid in sorted(local_ids | ({release} if release else set()))[
                        :8
                    ]:
                        try:
                            detail = self.release(job, mbid)
                            if detail.get("id") == mbid:
                                verified.add(mbid)
                        except ValueError:
                            continue
                    result = self.audit_release(
                        job, rows, release, verified, preferences=pref
                    )
                    with self.worker.store.connect(write=True) as db:
                        db.execute(
                            "INSERT OR REPLACE INTO album_audits VALUES (?,?,?)",
                            (workspace, album, dump(result)),
                        )
                elif operation == "identify":
                    row = next(
                        (
                            row
                            for row in rows
                            if not row["local_only"] and row["state"] == "available"
                        ),
                        None,
                    )
                    if row is None:
                        raise ValueError("No available files for fingerprinting.")
                    self.fingerprint(job, row)
                    result = self.album_operation_progress(job)
                    if not result.get("candidates"):
                        raise ValueError("AcoustID returned no candidate recordings.")
                    if result.get("candidates"):
                        release_candidates = []
                        for candidate in result["candidates"][:2]:
                            recording = self.musicbrainz(
                                job,
                                "/recording/" + candidate["id"],
                                {"inc": "releases"},
                            )
                            release_candidates.extend(
                                item["id"]
                                for item in recording.get("releases", [])[:4]
                                if MBID.fullmatch(item.get("id", ""))
                            )
                        if release_candidates:
                            outcome, data = self.lookup_album(
                                job, album, {"candidate_releases": release_candidates}
                            )
                            outcome = self.save_album_proposal(
                                job, workspace, album, outcome, data
                            )
                            if outcome == "attention":
                                raise ValueError(" ".join(data["reasons"]))
                elif operation in {"artwork", "upload"}:
                    if operation == "upload":
                        result = {
                            "covers": [
                                {
                                    "digest": upload_digest,
                                    "label": "Uploaded front cover",
                                }
                            ]
                        }
                    else:
                        if not release:
                            raise ValueError(
                                "Choose a MusicBrainz release before retrieving its artwork."
                            )
                        self.cover_search(job, {"release": release})
                        result = self.album_operation_progress(job)
                        if not result.get("covers"):
                            raise ValueError("No approved cover artwork was found.")
                        result["covers"].sort(
                            key=lambda cover: "front" not in cover["label"].casefold()
                        )
                    result["files"] = [
                        {key: row[key] for key in ("id", "revision", "edit_revision")}
                        for row in rows
                        if row["path"].lower().endswith((".flac", ".mp3"))
                    ]
                elif operation == "artist":
                    with self.worker.store.connect() as db:
                        result = {
                            "script_changes": Handler.artist_normalisation(
                                db, settings | {"files": files}
                            )
                        }
                    if settings.get("remember") and settings.get("mbid"):
                        result["artist_rule"] = {
                            key: settings[key]
                            for key in ("mbid", "source", "preferred")
                        }
                    combined_changes.extend(result["script_changes"])
                else:
                    method = self.scripts if operation == "scripts" else self.naming
                    method(
                        job,
                        {
                            "files": files,
                            "script": settings["script"],
                            "move": bool(settings.get("move")),
                            "defer_plan": True,
                        },
                    )
                    result = self.album_operation_progress(job)
                    if operation == "scripts":
                        combined_changes.extend(result.get("script_changes", []))
                outcomes.append({"album": album, "state": "done", "result": result})
            except (ValueError, Problem) as exc:
                outcomes.append(
                    {"album": album, "state": "attention", "reason": str(exc)}
                )
            self.worker.checkpoint(
                job,
                {
                    "albums": outcomes,
                    "processed": len(outcomes),
                    "script_changes": combined_changes,
                },
            )
        if operation == "naming":
            self.complete_album_naming(job, outcomes)
        return (
            "partial"
            if any(item["state"] == "attention" for item in outcomes)
            else "done"
        )

    def complete_album_naming(self, job, outcomes):
        from collections import Counter

        changes = [
            change
            for album in outcomes
            if album["state"] == "done"
            for change in album["result"].get("naming_changes", [])
        ]
        destinations = Counter(
            (change["root"], change["destination"].casefold())
            for change in changes
            if not change["conflict"]
        )
        for change in changes:
            if (
                not change["conflict"]
                and destinations[(change["root"], change["destination"].casefold())] > 1
            ):
                change.update(
                    conflict=True, error="Several files would use the same destination."
                )
        valid = [change for change in changes if not change["conflict"]]
        plan = None
        if valid:
            plan = uid()
            with self.worker.store.connect(write=True) as db:
                db.execute(
                    "INSERT INTO plans(id,created,changes) VALUES (?,?,?)",
                    (plan, time.time(), dump(valid)),
                )
        self.worker.checkpoint(
            job,
            {
                "albums": outcomes,
                "processed": len(outcomes),
                "plan": plan,
                "naming_changes": changes,
            },
        )

    def album_operation_progress(self, job):
        with self.worker.store.connect() as db:
            return json.loads(
                db.execute("SELECT progress FROM jobs WHERE id=?", (job,)).fetchone()[0]
            )

    @staticmethod
    def album_release(rows, saved):
        if saved and saved["state"] in {"ready", "accepted"}:
            match = saved["data"].get("release")
            if match:
                return match["id"]
        releases = {
            value(json.loads(row["tags"]), "musicbrainz_albumid") for row in rows
        } - {""}
        return (
            next(iter(releases))
            if len(releases) == 1 and MBID.fullmatch(next(iter(releases)))
            else None
        )

    def contextual_lookup(self, job, rows, *, album_context=False):
        groups = {}
        for row in rows:
            key = row["group_id"] if row["album"] else row["id"]
            groups.setdefault(key or row["id"], []).append(row)
        if len(groups) > 10:
            raise ValueError(
                "Select tracks from up to 10 release or track contexts per lookup."
            )
        results = []
        for members in groups.values():
            first = members[0]
            is_release = (album_context or len(members) > 1) and bool(first["album"])
            entity = "release" if is_release else "recording"
            title = (
                first["album"]
                if is_release
                else first["title"] or Path(first["path"]).stem
            )
            artist = (
                (first["albumartist"] or first["artist"])
                if is_release
                else first["artist"]
            )
            search = build_lucene_query({entity: title, "artist": artist})
            response = self.musicbrainz(
                job, f"/{entity}", {"query": search, "limit": "20"}
            )
            for item in response.get(entity + "s", [])[:20]:
                results.append(
                    summary(item, entity)
                    | {
                        "selection": [member["id"] for member in members],
                        "context": title,
                    }
                )
        return {"candidates": results, "selection": [row["id"] for row in rows]}

    def cluster(self, payload, rows):
        folders = {}
        for row in rows:
            folder = Path(row["path"]).parent
            if re.fullmatch(
                r"(?:cd|disc|disk)[ _.-]*[0-9]+", folder.name, re.IGNORECASE
            ):
                folder = folder.parent
            folders.setdefault((row["root"], folder), []).append(
                SimpleNamespace(
                    filename=row["path"],
                    metadata=cached_metadata(row),
                    parent_item=None,
                    state=None,
                    id=row["id"],
                )
            )
        groups = [
            group for files in folders.values() for group in Cluster.cluster(files)
        ]
        with self.worker.store.connect(write=True) as db:
            if not db.execute(
                "UPDATE workspaces SET revision=revision+1 WHERE id=? AND revision=?",
                (payload["workspace"], payload["revision"]),
            ).rowcount:
                raise ValueError(
                    "Workspace changed while clustering. Reload and retry."
                )
            for group in groups:
                cluster_id = uid()
                label = f"{group.title} · {group.artist}"[:100]
                db.execute(
                    "INSERT INTO clusters(id,workspace,title,artist) VALUES (?,?,?,?)",
                    (cluster_id, payload["workspace"], label, group.artist),
                )
                for member in group.files:
                    db.execute(
                        "UPDATE items SET cluster=?,cluster_id=? WHERE workspace=? AND file=?",
                        (label, cluster_id, payload["workspace"], member.id),
                    )
            db.execute(
                "DELETE FROM clusters WHERE workspace=? AND NOT EXISTS "
                "(SELECT 1 FROM items WHERE items.cluster_id=clusters.id)",
                (payload["workspace"],),
            )


def summary(item, entity):
    artist = "".join(
        entry.get("name", "") + entry.get("joinphrase", "")
        for entry in item.get("artist-credit", [])
    )
    if not artist:
        artist = ", ".join(entry.get("name", "") for entry in item.get("artists", []))
    return {
        "id": item["id"],
        "entity": entity,
        "title": item.get("title", item.get("name", "")),
        "artist": artist,
        "date": item.get("date"),
        "country": item.get("country"),
        "count": item.get("track-count")
        or sum(medium.get("track-count", 0) for medium in item.get("media") or [])
        or None,
        "format": " + ".join(
            medium["format"]
            for medium in item.get("media") or []
            if medium.get("format")
        ),
        "score": item.get("score"),
        "label": ", ".join(
            (entry.get("label") or {}).get("name") or ""
            for entry in item.get("label-info") or []
        ),
        "catalogue": ", ".join(
            entry.get("catalog-number") or "" for entry in item.get("label-info") or []
        ),
        "description": item.get("disambiguation", ""),
    }


def recording_candidate(response):
    metadata = build_recording(response)
    return {
        "recording": response["id"],
        "tags": visible_tags(metadata),
        "duration": metadata.length,
    }


def release_countries(release):
    return set(countries_from_node(release)) | (
        {release["country"]} if release.get("country") else set()
    )


def is_front(cover):
    return bool(cover.get("front")) or "front" in cover["label"].casefold()


def preferred_release_country(release, preferences):
    countries = release_countries(release)
    return next(
        (country.upper() for country in preferences if country.upper() in countries),
        release.get("country"),
    )


def release_cache_range(release_id):
    """Bounds of every cached response for a release, whatever was included."""
    prefix = dump([f"/release/{release_id}"])[:-1] + ","
    return prefix, prefix + "\uffff"


def forget_release(db, release_id):
    db.execute(
        "DELETE FROM provider_cache WHERE key>=? AND key<?",
        release_cache_range(release_id),
    )


def release_tracks(response, preferred_countries=()):
    country = preferred_release_country(response, preferred_countries)
    result = []
    for node, metadata in build_release(response):
        if country:
            metadata["releasecountry"] = country
        result.append(
            {
                "recording": node["recording"]["id"],
                "track": node["id"],
                "tags": visible_tags(metadata),
                "duration": metadata.length,
            }
        )
    return result
