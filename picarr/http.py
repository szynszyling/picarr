# SPDX-License-Identifier: GPL-2.0-or-later
import base64
import contextlib
import hmac
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import mutagen
from mutagen.flac import Picture
from picard.const import (
    RELEASE_FORMATS,
    RELEASE_PRIMARY_GROUPS,
    RELEASE_SECONDARY_GROUPS,
    RELEASE_STATUS,
)
from picard.const.countries import RELEASE_COUNTRIES
from picard.script.parser import ScriptParser

from . import filenames, picard_options, profiles, trash
from .albums import (
    accept_proposal,
    album_members,
    album_selection,
    proposal,
    proposal_conflict,
)
from .backup import backup
from .media import directory, opened
from .musicbrainz_links import release_seed
from .settings import preferences as configured_preferences
from .store import Problem, Store, dump, normalize, tags_writable, uid

LOGGER = logging.getLogger(__name__)

STATIC = Path(__file__).with_name("static")
ID = re.compile(r"[0-9a-f]{32}")
# What browsers can be asked to play
AUDIO_TYPES = {
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".m4a": "audio/mp4",
    ".m4b": "audio/mp4",
    ".mp4": "audio/mp4",
    ".aac": "audio/aac",
    ".wav": "audio/wav",
}
TAG = re.compile(r"[^\x00-\x1f\x7f=~]{1,100}")
DIGEST = re.compile(r"[0-9a-f]{64}")
MBID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


# Drafts whose most recent commit did not write them.
ALBUM_UNSAVED = """
    (SELECT COUNT(*) FROM files AS draft WHERE draft.group_id=albums.id
    AND (draft.patch IS NOT NULL OR draft.art_patch IS NOT NULL)
    AND (SELECT job_items.state FROM job_items JOIN jobs ON jobs.id=job_items.job
        WHERE job_items.file=draft.id AND jobs.kind='commit'
        ORDER BY jobs.created DESC LIMIT 1) != 'written')
"""


# Use readings saved by the worker, deriving them only for rows not yet covered.
SEARCH = (
    "picarr_search_matches({0}.search,?,"
    "(SELECT readings FROM search_readings WHERE search={0}.search))"
)


# Disc and track numbers, from the indexed tags; "4/12" counts as 4
DISC = "CAST(json_extract(files.tags,'$.discnumber[0]') AS INTEGER)"
TRACK = "CAST(json_extract(files.tags,'$.tracknumber[0]') AS INTEGER)"

# Compare the current indexed tags with the saved proposal, even after a commit.
ALBUM_LOOKUP_ENABLED = """
    NOT EXISTS (SELECT 1 FROM album_policy WHERE album=albums.id AND local_only=1)
"""
ALBUM_TAG_DIFF = """
    EXISTS (
        SELECT 1
        FROM album_proposals AS match
        WHERE match.workspace={workspace} AND match.album=albums.id
        AND match.state IN ('ready','accepted')
        AND EXISTS (
            SELECT 1 FROM json_each(match.data, '$.changes') AS change
            JOIN files AS file ON file.id=json_extract(change.value,'$.id')
            JOIN json_each(change.value, '$.patch') AS proposed
            WHERE file.group_id=albums.id AND file.state!='missing' AND file.local_only=0
            AND proposed.value IS NOT (
                SELECT tag.value FROM json_each(file.tags) AS tag WHERE tag.key=proposed.key
            )
        )
    )
"""
ALBUM_COVER_DIFF = """
    EXISTS (
        SELECT 1
        FROM album_proposals AS match
        LEFT JOIN album_audits AS audit ON audit.album=match.album AND audit.workspace=match.workspace
        WHERE match.workspace={workspace} AND match.album=albums.id
        AND match.state IN ('ready','accepted')
        AND EXISTS (
            SELECT 1
            FROM json_each(COALESCE(audit.data,json_extract(match.data,'$.audit')), '$.covers.files') AS cover
            JOIN files AS file ON file.id=json_extract(cover.value,'$.file')
            WHERE file.group_id=albums.id AND file.state!='missing' AND file.local_only=0
            AND json_extract(cover.value,'$.state')='different'
            AND file.art=json_extract(cover.value,'$.embedded')
        )
    )
"""
ALBUM_MUSICBRAINZ_DIFF = (
    f"({ALBUM_LOOKUP_ENABLED} AND ({ALBUM_TAG_DIFF} OR {ALBUM_COVER_DIFF}))"
)


def require(condition, message):
    if not condition:
        raise Problem(400, "invalid_request", message)


def ids(value, *, limit=100):
    require(
        isinstance(value, list) and 0 < len(value) <= limit,
        f"Select between 1 and {limit} files.",
    )
    require(
        all(isinstance(item, str) and ID.fullmatch(item) for item in value),
        "Invalid file ID.",
    )
    return list(dict.fromkeys(value))


def album_files(db, album):
    require(
        isinstance(album, str) and DIGEST.fullmatch(album), "Select an indexed album."
    )
    rows = db.execute(
        "SELECT id FROM files WHERE group_id=? AND state!='missing' ORDER BY id LIMIT 501",
        (album,),
    ).fetchall()
    require(0 < len(rows) <= 500, "Select an album of up to 500 indexed tracks.")
    return {row["id"] for row in rows}


def edit_files(db, data):
    if "album" not in data:
        return ids(data.get("files"))
    members = album_files(db, data["album"])
    if "files" not in data:
        return sorted(members)
    selected = ids(data["files"], limit=500)
    require(
        set(selected).issubset(members),
        "The album membership changed. Inspect it again.",
    )
    return selected


def tags(value):
    require(
        isinstance(value, dict) and len(value) <= 500, "Expected up to 500 tag edits."
    )
    for key, values in value.items():
        require(TAG.fullmatch(key) and key == key.strip().lower(), "Invalid tag name.")
        if values is not None:
            require(
                isinstance(values, list) and 0 < len(values) <= 500,
                "Use a value list or null to remove a tag.",
            )
            require(
                all(
                    isinstance(v, str) and 0 < len(v) <= 4096 and "\x00" not in v
                    for v in values
                ),
                "Invalid tag value.",
            )
    return value


def musicbrainz_tag_patch(source, protected):
    patch = {}
    for key, values in source.items():
        if key in protected:
            continue
        populated = [value[:4096] for value in values or [] if value.strip()][:500]
        if populated and TAG.fullmatch(key):
            patch[key] = populated
    return patch


IMAGE_MAGIC = (
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF8", "image/gif"),
)


def front_picture(audio):
    """The front cover of a mutagen file, else its first picture, else ``None``."""
    if audio is None:
        return None
    pictures = list(getattr(audio, "pictures", []))
    tags = audio.tags
    if tags is not None:
        if hasattr(tags, "getall"):  # ID3
            pictures += tags.getall("APIC")
        elif "covr" in tags:  # MP4
            return bytes(tags["covr"][0])
        elif "metadata_block_picture" in tags:  # Ogg
            pictures += [
                Picture(base64.b64decode(value))
                for value in tags["metadata_block_picture"]
            ]
    front = next((item for item in pictures if item.type == 3), None)
    chosen = front or next(iter(pictures), None)
    return chosen.data if chosen else None


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, store, roots, artwork, password, allowed_hosts=()):
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        self.store = store
        self.roots = roots
        self.artwork = artwork
        self.password = password.encode()
        self.allowed_hosts = {"localhost", *allowed_hosts}
        parser = ScriptParser()
        parser.load_functions()
        self.script_reference = [
            {
                "name": name,
                "signature": function.signature or "$" + name,
                "description": list(function.documentation_paragraphs),
                "notes": list(function.notes),
                "warnings": list(function.warnings),
            }
            for name, function in sorted(parser.functions.items())
        ]
        self.backup_slot = threading.Lock()
        self.slots = threading.BoundedSemaphore(24)
        super().__init__(address, Handler)

    def verify_request(self, request, client_address):
        request.settimeout(8)
        return self.slots.acquire(blocking=False)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class Handler(BaseHTTPRequestHandler):
    server_version = "Picarr/1"
    sys_version = ""

    def log_message(self, *_):
        pass

    def reply(
        self, value, status=200, mime="application/json; charset=utf-8", headers=None
    ):
        data = value if isinstance(value, bytes) else dump(value).encode()
        self.reply_headers(status, mime, len(data), headers)
        self.wfile.write(data)

    def reply_headers(self, status, mime, length, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src-attr 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'self' https://musicbrainz.org",
        )
        for key, item in (headers or {}).items():
            self.send_header(key, item)
        self.end_headers()

    @contextlib.contextmanager
    def library_file(self, file_id):
        """Open an indexed file for reading, staying inside its music root."""
        with self.server.store.connect() as db:
            row = self.server.store.file(db, file_id)
        parts = Path(row["path"]).parts
        try:
            root = self.server.roots[row["root"]][1]
            with (
                directory(root, parts[:-1], row["root_identity"]) as parent,
                opened(parent, parts[-1]) as (fd, info),
            ):
                yield row, fd, info
        except (KeyError, OSError, ValueError):
            raise Problem(
                404, "unavailable", "The file is not available right now."
            ) from None

    def file_info(self, file_id):
        with self.library_file(file_id) as (row, fd, info):
            details = {
                "name": Path(row["path"]).name,
                "size": info.st_size,
                "modified": info.st_mtime,
                "playable": Path(row["path"]).suffix.lower() in AUDIO_TYPES,
            }
            with os.fdopen(os.dup(fd), "rb") as stream:
                try:
                    audio = mutagen.File(stream)
                except mutagen.MutagenError:
                    audio = None
        if audio is not None:
            details["format"] = type(audio).__name__
            for key, attribute in (
                ("length", "length"),
                ("bitrate", "bitrate"),
                ("sample_rate", "sample_rate"),
                ("channels", "channels"),
                ("bits_per_sample", "bits_per_sample"),
            ):
                if value := getattr(audio.info, attribute, None):
                    details[key] = value
        return details

    def trashed(self, db):
        items = []
        for root, identity in db.execute("SELECT id,identity FROM roots").fetchall():
            if root not in self.server.roots:
                continue
            label, path = self.server.roots[root]
            try:
                found = trash.entries(path, identity)
            except (OSError, ValueError):
                continue
            items += [
                {"root": root, "label": label, "entry": entry, "path": original}
                for entry, original in found
            ]
        return items

    def send_cover(self, file_id):
        """Send the embedded front picture at full size."""
        with self.library_file(file_id) as (_, fd, _), os.fdopen(os.dup(fd), "rb") as f:
            try:
                data = front_picture(mutagen.File(f))
            except (mutagen.MutagenError, ValueError, IndexError, KeyError):
                data = None
        # Only hand the browser image types it cannot mistake for a document.
        mime = next(
            (mime for magic, mime in IMAGE_MAGIC if data and data.startswith(magic)),
            None,
        )
        if not mime:
            raise Problem(404, "no_cover", "This file has no viewable cover.")
        self.reply(data, mime=mime)

    def stream_audio(self, file_id):
        """Send a file for playback, honouring a single byte range for seeking."""
        with self.library_file(file_id) as (row, fd, info):
            mime = AUDIO_TYPES.get(Path(row["path"]).suffix.lower())
            if not mime:
                raise Problem(415, "unplayable", "Browsers cannot play this format.")
            size, start, end, status = info.st_size, 0, info.st_size - 1, 200
            wanted = re.fullmatch(
                r"bytes=([0-9]{0,15})-([0-9]{0,15})", self.headers.get("Range", "")
            )
            if wanted and any(wanted.groups()):
                first, last = wanted.groups()
                if first:
                    start = int(first)
                    end = min(int(last), end) if last else end
                else:
                    start = max(0, size - int(last))
                status = 206
                if start > end:
                    self.reply_headers(
                        416, mime, 0, {"Content-Range": f"bytes */{size}"}
                    )
                    return
            headers = {"Accept-Ranges": "bytes"}
            if status == 206:
                headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            self.reply_headers(status, mime, end - start + 1, headers)
            position = start
            while position <= end:
                chunk = os.pread(fd, min(262144, end - position + 1), position)
                if not chunk:
                    break
                self.wfile.write(chunk)
                position += len(chunk)

    def tags_from_filenames(self, db, data):
        """Preview, or stage as drafts, tags read from each file's path."""
        store = self.server.store
        expression = data.get("format")
        underscores, apply = data.get("replace_underscores"), data.get("apply")
        require(
            isinstance(expression, str)
            and 0 < len(expression) <= 200
            and type(underscores) is bool
            and type(apply) is bool,
            "Enter a file name format.",
        )
        try:
            compiled = filenames.compile_format(expression)
        except ValueError as exc:
            raise Problem(400, "invalid_format", str(exc)) from None
        items, staged = [], 0
        for file_id in ids(data.get("files"), limit=500):
            row = store.file(db, file_id)
            found = filenames.match(
                compiled, row["path"], replace_underscores=underscores
            )
            current = json.loads(row["tags"]) | json.loads(row["patch"] or "{}")
            protected = set(json.loads(row["protected_tags"]))
            patch = {
                key: values
                for key, values in found.items()
                if key not in protected and current.get(key) != values
            }
            item = {"id": file_id, "path": row["path"], "matched": bool(found)}
            if apply and patch:
                try:
                    store.edit(
                        db, row, tags(patch), row["revision"], row["edit_revision"]
                    )
                    staged += 1
                except Problem as exc:
                    item["error"] = str(exc)
            items.append(item | {"patch": patch})
        return {"items": items, "staged": staged}

    def download_backup(self):
        if not self.server.password:
            raise Problem(
                403,
                "backup_requires_auth",
                "Enable authentication or use the host backup command.",
            )
        if self.headers.get("Sec-Fetch-Site") not in {None, "same-origin", "none"}:
            raise Problem(
                403, "bad_origin", "Open Picarr directly to download a backup."
            )
        if not self.server.backup_slot.acquire(blocking=False):
            raise Problem(
                409, "backup_running", "A database backup is already in progress."
            )
        try:
            with tempfile.TemporaryDirectory(dir=self.server.store.path.parent) as temp:
                snapshot = Path(temp) / "picarr.sqlite3"
                backup(self.server.store.path, snapshot)
                with snapshot.open("rb") as stream:
                    self.reply_headers(
                        200,
                        "application/vnd.sqlite3",
                        snapshot.stat().st_size,
                        {
                            "Content-Disposition": 'attachment; filename="picarr.sqlite3"'
                        },
                    )
                    shutil.copyfileobj(stream, self.wfile, length=65536)
        finally:
            self.server.backup_slot.release()

    def authenticate(self):
        if not self.server.password:
            return
        try:
            kind, credentials = self.headers.get("Authorization", "").split()
            user, supplied = base64.b64decode(credentials, validate=True).split(b":", 1)
            valid = (
                kind.lower() == "basic"
                and user == b"picarr"
                and hmac.compare_digest(supplied, self.server.password)
            )
        except ValueError:
            valid = False
        if not valid:
            raise Problem(401, "unauthorized", "Sign in to Picarr.")

    def check_host(self):
        # Without a password, a DNS-rebound website would otherwise be same-origin.
        # IP literals cannot be rebound; names must be expected.
        if self.server.password:
            return
        try:
            host = urlsplit("//" + self.headers.get("Host", "")).hostname or ""
            if host not in self.server.allowed_hosts:
                ipaddress.ip_address(host)
        except ValueError:
            raise Problem(
                403, "host", "Add this hostname to PICARR_ALLOWED_HOSTS."
            ) from None

    def body(self):
        if (
            self.headers.get("X-Picarr-Request") != "1"
            or self.headers.get("Sec-Fetch-Site") == "cross-site"
        ):
            raise Problem(403, "origin", "A same-origin Picarr request is required.")
        origin = self.headers.get("Origin")
        if origin and urlsplit(origin).netloc != self.headers.get("Host"):
            raise Problem(403, "origin", "Origin does not match this service.")
        if self.headers.get_content_type() != "application/json" or self.headers.get(
            "Transfer-Encoding"
        ):
            raise Problem(
                415, "media_type", "Send an application/json body with Content-Length."
            )
        length = self.headers.get("Content-Length", "")
        require(re.fullmatch(r"[0-9]{1,10}", length), "Invalid Content-Length.")
        if int(length) > 262144:
            raise Problem(413, "body_too_large", "Request exceeds 256 KiB.")
        value = json.loads(self.rfile.read(int(length)).decode("utf-8"))
        require(isinstance(value, dict), "Expected a JSON object.")
        return value

    def handle_route(self):
        try:
            parts = urlsplit(self.path)
            if parts.path == "/api/v1/health" and self.command == "GET":
                with self.server.store.connect() as db:
                    db.execute("SELECT id FROM roots LIMIT 1").fetchone()
                self.reply({"status": "ready", "schema": 12})
                return
            self.check_host()
            self.authenticate()
            if self.command == "GET" and re.fullmatch(
                r"/fonts/[a-z0-9-]+\.woff2", parts.path
            ):
                asset = STATIC / parts.path.lstrip("/")
                if asset.is_file():
                    self.reply(asset.read_bytes(), mime="font/woff2")
                    return
            if self.command == "GET" and re.fullmatch(
                r"/picard-icons/[a-z0-9-]+\.png", parts.path
            ):
                asset = STATIC / parts.path.lstrip("/")
                if asset.is_file():
                    self.reply(asset.read_bytes(), mime="image/png")
                    return
            if self.command == "GET" and parts.path in {
                "/",
                "/app.js",
                "/style.css",
                "/desktop.js",
                "/desktop.css",
                "/icon.svg",
                "/icon.png",
            }:
                filename, mime = {
                    "/": ("index.html", "text/html"),
                    "/app.js": ("app.js", "text/javascript"),
                    "/style.css": ("style.css", "text/css"),
                    "/desktop.js": ("desktop.js", "text/javascript"),
                    "/desktop.css": ("desktop.css", "text/css"),
                    "/icon.svg": ("icon.svg", "image/svg+xml"),
                    "/icon.png": ("icon.png", "image/png"),
                }[parts.path]
                self.reply(
                    (STATIC / filename).read_bytes(), mime=mime + "; charset=utf-8"
                )
                return
            if not parts.path.startswith("/api/v1/"):
                raise Problem(404, "not_found", "Route not found.")
            route = parts.path[len("/api/v1/") :].split("/")
            if self.command == "GET":
                if route == ["backup"]:
                    self.download_backup()
                    return
                if (
                    route[0] == "artwork"
                    and len(route) == 2
                    and DIGEST.fullmatch(route[1])
                ):
                    path = self.server.artwork / f"{route[1]}.jpg"
                    if path.is_file():
                        self.reply(path.read_bytes(), mime="image/jpeg")
                        return
                query = parse_qs(parts.query, max_num_fields=16)
                if len(route) == 3 and route[0] == "files" and ID.fullmatch(route[1]):
                    if route[2] == "audio":
                        self.stream_audio(route[1])
                        return
                    if route[2] == "cover":
                        self.send_cover(route[1])
                        return
                    if route[2] == "info":
                        self.reply(self.file_info(route[1]))
                        return
                if (
                    len(route) == 3
                    and route[0] == "workspaces"
                    and route[2] == "native"
                ):
                    from .native_session import export_session

                    root, prefix = (
                        query.get("root", [""])[0],
                        query.get("prefix", [""])[0],
                    )
                    with self.server.store.connect() as db:
                        rows = db.execute(
                            "SELECT files.path,files.tags,files.patch,items.cluster,items.assignment,items.native_location "
                            "FROM items JOIN files ON files.id=items.file "
                            "WHERE items.workspace=? AND files.root=? ORDER BY files.id LIMIT 501",
                            (route[1], root),
                        ).fetchall()
                    require(len(rows) <= 500, "Export is limited to 500 items.")
                    self.reply(
                        export_session(rows, self.server.roots, root, prefix),
                        mime="application/gzip",
                        headers={
                            "Content-Disposition": 'attachment; filename="picarr-workspace.mbps.gz"'
                        },
                    )
                    return
                self.reply(self.read(route, query))
            else:
                result, status = self.write(route, self.body())
                self.reply(result, status)
        except Problem as exc:
            header = (
                {"WWW-Authenticate": 'Basic realm="Picarr", charset="UTF-8"'}
                if exc.status == 401
                else None
            )
            self.reply(
                {"error": {"code": exc.code, "message": str(exc)}},
                exc.status,
                headers=header,
            )
        except (ValueError, RecursionError):
            self.reply(
                {"error": {"code": "invalid_request", "message": "Malformed request."}},
                400,
            )
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return
        except Exception:
            LOGGER.exception("Request failed")
            self.reply(
                {
                    "error": {
                        "code": "internal",
                        "message": "Request failed. See service logs.",
                    }
                },
                500,
            )

    do_GET = do_POST = do_PATCH = do_DELETE = handle_route

    def read(self, route, query):
        cursor = query.get("after", [""])[0]
        require(
            not cursor or ID.fullmatch(cursor) or DIGEST.fullmatch(cursor),
            "Invalid page cursor.",
        )
        q = normalize(query.get("q", [""])[0]).strip()
        require(len(q) <= 140, "Search exceeds 140 characters.")
        conditions = {
            "": "1",
            "modified": "patch IS NOT NULL OR art_patch IS NOT NULL",
            "errors": "files.state='error'",
            "unmatched": "matched=0",
            "offline": "roots.state='offline' OR files.state='missing'",
            "missing_tags": "files.state='available' AND (title='' OR artist='' OR album='')",
            "missing_art": "files.state='available' AND art IS NULL",
            "missing_ids": "files.state='available' AND matched=0",
            "duplicate_candidates": (
                "files.state='available' AND title!='' AND artist!='' AND EXISTS "
                "(SELECT 1 FROM files other WHERE other.id!=files.id AND other.state='available' "
                "AND other.artist=files.artist AND other.title=files.title "
                "AND other.album=files.album AND abs(other.duration-files.duration)<=1000)"
            ),
            # One grouped pass; a correlated subquery rescans common album names per row.
            "inconsistent_album_artists": (
                "files.state='available' AND album!='' AND "
                "(files.root,album,picarr_folder(path)) IN "
                "(SELECT root,album,picarr_folder(path) FROM files "
                "WHERE state='available' AND album!='' GROUP BY 1,2,3 "
                "HAVING MIN(albumartist)!=MAX(albumartist))"
            ),
        }
        with self.server.store.connect() as db:
            if route == ["settings"]:
                import os

                return {
                    "preferences": configured_preferences(db),
                    "musicbrainz_configured": bool(os.environ.get("PICARR_CONTACT")),
                    "acoustid_configured": bool(
                        os.environ.get("PICARR_ACOUSTID_KEY_FILE")
                        or os.environ.get("PICARR_ACOUSTID_KEY")
                    ),
                    "password_required": bool(self.server.password),
                    "artist_rules": [
                        json.loads(row["value"])
                        for row in db.execute(
                            "SELECT value FROM album_preferences WHERE key LIKE 'artist:%' ORDER BY key"
                        )
                    ],
                }
            if route == ["settings", "picard"]:
                return {"pages": picard_options.catalogue(db)}
            if route == ["settings", "profiles"]:
                return {"profiles": profiles.names(db)}
            if route == ["trash"]:
                return {"items": self.trashed(db)}
            if len(route) == 3 and route[0] == "albums" and route[2] == "seed":
                require(
                    DIGEST.fullmatch(route[1]) or ID.fullmatch(route[1]),
                    "Unknown album.",
                )
                rows = album_members(db, route[1])
                for row in rows:
                    for key in ("tags", "patch"):
                        row[key] = json.loads(row[key] or "{}")
                return {"fields": release_seed(rows)}
            if len(route) == 2 and route[0] == "cached-release-tracks":
                from .providers import release_cache_range, release_tracks

                require(MBID.fullmatch(route[1]), "Enter a MusicBrainz release ID.")
                cached = db.execute(
                    "SELECT body FROM provider_cache WHERE key>=? AND key<? "
                    "AND expires>? ORDER BY expires DESC LIMIT 1",
                    (*release_cache_range(route[1]), time.time()),
                ).fetchone()
                return {
                    "tracks": release_tracks(
                        json.loads(cached["body"]),
                        configured_preferences(db).get("countries", []),
                    )
                    if cached
                    else None
                }
            if route == ["release-preference-options"]:
                return {
                    "countries": RELEASE_COUNTRIES,
                    "formats": RELEASE_FORMATS,
                    "types": RELEASE_PRIMARY_GROUPS | RELEASE_SECONDARY_GROUPS,
                    "statuses": RELEASE_STATUS,
                }
            if route == ["album-preferences"]:
                return {
                    row["key"]: json.loads(row["value"])
                    for row in db.execute("SELECT key,value FROM album_preferences")
                }
            if len(route) == 2 and route[0] == "album-workspaces":
                workspace = route[1]
                rows = db.execute(
                    "SELECT albums.id,albums.title,albums.artist,albums.art,albums.count,"
                    "album_workspace.selected,album_proposals.state,album_proposals.job,"
                    "COALESCE(album_policy.local_only,0) AS local_only,"
                    + ALBUM_TAG_DIFF.format(workspace="album_workspace.workspace")
                    + " AS tag_diff,"
                    + ALBUM_COVER_DIFF.format(workspace="album_workspace.workspace")
                    + " AS cover_diff,"
                    "(SELECT COUNT(*) FROM files WHERE group_id=albums.id AND "
                    "(patch IS NOT NULL OR art_patch IS NOT NULL)) AS drafts,"
                    + ALBUM_UNSAVED
                    + " AS unsaved "
                    "FROM album_workspace JOIN albums ON albums.id=album_workspace.album "
                    "LEFT JOIN album_proposals ON album_proposals.workspace=album_workspace.workspace "
                    "AND album_proposals.album=albums.id LEFT JOIN album_policy ON album_policy.album=albums.id "
                    "WHERE album_workspace.workspace=? ORDER BY picarr_normalize(albums.artist),picarr_normalize(albums.title),albums.id",
                    (workspace,),
                )
                items = [dict(row) for row in rows]
                for item in items:
                    cover_diff = item.pop("cover_diff")
                    if item["local_only"]:
                        item["tag_diff"] = 0
                    item["musicbrainz_diff"] = (
                        0 if item["local_only"] else item["tag_diff"] or cover_diff
                    )
                return {"items": items}
            if len(route) == 3 and route[0] == "album-audits":
                row = db.execute(
                    "SELECT data FROM album_audits WHERE workspace=? AND album=?",
                    (route[1], route[2]),
                ).fetchone()
                return {"audit": json.loads(row["data"]) if row else None}
            if len(route) == 3 and route[0] == "album-proposals":
                result = proposal(db, route[1], route[2])
                saved_audit = db.execute(
                    "SELECT data FROM album_audits WHERE workspace=? AND album=?",
                    (route[1], route[2]),
                ).fetchone()
                if saved_audit and result:
                    result["data"]["audit"] = json.loads(saved_audit["data"])
                if result:
                    return result
                raise Problem(
                    404, "album_proposal", "There is no lookup proposal for this album."
                )
            if route == ["scripts", "functions"]:
                return self.server.script_reference
            if route == ["scripts"]:
                return [
                    dict(row)
                    for row in db.execute(
                        "SELECT name,source,move FROM scripts ORDER BY name"
                    )
                ]
            if route == ["access"]:
                return {"password_required": bool(self.server.password)}
            if route == ["roots"]:
                return [
                    dict(row)
                    for row in db.execute(
                        "SELECT id,label,state,scanned,scan_paused FROM roots ORDER BY label"
                    )
                ]
            if route == ["library", "counts"]:
                drafts = db.execute(
                    "SELECT COUNT(*) FROM files WHERE state!='missing' "
                    "AND (patch IS NOT NULL OR art_patch IS NOT NULL) "
                    "AND group_id IN (SELECT album FROM album_workspace WHERE workspace=?)",
                    (query.get("workspace", [""])[0],),
                ).fetchone()[0]
                return {
                    "tracks": db.execute(
                        "SELECT COUNT(*) FROM files WHERE state!='missing'"
                    ).fetchone()[0],
                    "drafts": drafts,
                }
            if route == ["library", "albums"]:
                sort = query.get("sort", ["title"])[0]
                require(sort in {"title", "artist"}, "Invalid album sort.")
                expression = f"picarr_normalize({sort})"
                artist = query.get("artist", [""])[0]
                if query.get("all") == ["1"]:
                    flag = query.get("status", [""])[0]
                    require(
                        flag in conditions or flag == "accepted",
                        "Invalid album status filter.",
                    )
                    draft_count = (
                        "(SELECT COUNT(*) FROM files WHERE group_id=albums.id AND "
                        + "("
                        + conditions["modified"]
                        + ")) AS drafts"
                    )
                    match_draft = (
                        "EXISTS (SELECT 1 FROM album_proposals WHERE album=albums.id "
                        "AND workspace=? AND state='ready')"
                    )
                    accepted_match = (
                        "EXISTS (SELECT 1 FROM album_proposals WHERE album=albums.id "
                        "AND workspace=? AND state='accepted')"
                    )
                    workspace = query.get("workspace", ["default"])[0]
                    params = [workspace, workspace, workspace, workspace, q]
                    if artist:
                        params.append(artist)
                    qualified = ""
                    if flag == "accepted":
                        qualified = " AND " + accepted_match
                        params.append(workspace)
                    elif flag:
                        qualified = (
                            " AND (EXISTS (SELECT 1 FROM files JOIN roots ON roots.id=files.root "
                            "WHERE group_id=albums.id AND (" + conditions[flag] + "))"
                        )
                        if flag == "modified":
                            qualified += " OR " + match_draft
                            params.append(workspace)
                        qualified += ")"
                        if flag == "modified":
                            qualified += " AND NOT " + accepted_match
                            params.append(workspace)
                    rows = db.execute(
                        f"SELECT id,title,artist,count,art,{draft_count},{match_draft} AS match_draft,{accepted_match} AS match_accepted,"
                        + ALBUM_MUSICBRAINZ_DIFF.format(workspace="?")
                        + " AS musicbrainz_diff "
                        "FROM albums WHERE "
                        + SEARCH.format("albums")
                        + (" AND artist=?" if artist else "")
                        + qualified
                        + f" ORDER BY {expression},id",
                        params,
                    )
                    return {"items": [dict(row) for row in rows], "after": None}
                previous = db.execute(
                    f"SELECT {expression} FROM albums WHERE id=?", (cursor,)
                ).fetchone()
                if cursor and previous is None:
                    raise Problem(
                        409,
                        "stale_page",
                        "The album page changed. Return to the first page.",
                    )
                return self.page(
                    db,
                    f"SELECT id,title,artist,count,art FROM albums WHERE ({expression},id)>(?,?) AND "
                    + SEARCH.format("albums")
                    + (" AND artist=?" if artist else "")
                    + f" ORDER BY {expression},id LIMIT 41",
                    (previous[0] if previous else "", cursor, q, artist)
                    if artist
                    else (previous[0] if previous else "", cursor, q),
                )
            if route == ["library", "artists"]:
                after = query.get("artist_after", [""])[0]
                require(len(after) <= 4096, "Invalid artist cursor.")
                all_artists = query.get("all") == ["1"]
                rows = [
                    dict(row)
                    for row in db.execute(
                        "SELECT artist,COUNT(*) AS count FROM files WHERE artist>? AND state!='missing' "
                        "AND picarr_search_matches(picarr_normalize(artist),?) GROUP BY artist ORDER BY artist"
                        + ("" if all_artists else " LIMIT 41"),
                        (after, q),
                    )
                ]
                return {
                    "items": rows if all_artists else rows[:40],
                    "after": rows[39]["artist"]
                    if not all_artists and len(rows) > 40
                    else None,
                }
            if route == ["library", "folders"]:
                after = query.get("folder_after", [""])[0]
                require(len(after) <= 4096, "Invalid folder cursor.")
                rows = db.execute(
                    "SELECT picarr_folder(path) AS folder,COUNT(*) AS count FROM files "
                    "WHERE state!='missing' AND picarr_folder(path)>? "
                    "AND picarr_search_matches(picarr_normalize(picarr_folder(path)),?) "
                    "GROUP BY folder ORDER BY folder LIMIT 41",
                    (after, q),
                ).fetchall()
                return {
                    "items": [dict(row) for row in rows[:40]],
                    "after": rows[39]["folder"] if len(rows) > 40 else None,
                }
            workspace = (
                route[1]
                if len(route) == 3 and route[0] == "workspaces" and route[2] == "items"
                else None
            )
            if route == ["library", "files"] or workspace:
                album = query.get("album", [""])[0]
                artist = query.get("artist", [""])[0]
                folder = query.get("folder", [""])[0]
                require(len(folder) <= 4096, "Invalid folder.")
                flag = query.get("status", [""])[0]
                require(flag in conditions, "Invalid status filter.")
                if workspace:
                    marker = query.get("match", [""])[0]
                    require(
                        marker in {"", "matched", "unmatched"},
                        "Invalid workspace match filter.",
                    )
                    match_expression = "(items.assignment IS NOT NULL OR matched=1)"
                    return self.page(
                        db,
                        f"""SELECT files.id,title,artist,album,art,path,group_id,local_only,items.selected,cluster,cluster_id,assignment,files.matched,
                                     (patch IS NOT NULL OR art_patch IS NOT NULL) AS dirty,files.state,roots.state AS root_state
                                     FROM items JOIN files ON files.id=items.file JOIN roots ON roots.id=files.root
                                     WHERE workspace=? AND files.id>? AND {SEARCH.format("files")}"""
                        + (f" AND {match_expression}=?" if marker else "")
                        + " ORDER BY files.id LIMIT 41",
                        (workspace, cursor, q, int(marker == "matched"))
                        if marker
                        else (workspace, cursor, q),
                    )
                sort = query.get("sort", [""])[0]
                require(sort in {"", "title", "artist"}, "Invalid track sort.")
                expression = f"picarr_normalize(files.{sort})" if sort else None
                if expression and cursor:
                    previous = db.execute(
                        f"SELECT {expression} FROM files WHERE id=?", (cursor,)
                    ).fetchone()
                    if previous is None:
                        raise Problem(
                            409,
                            "stale_page",
                            "The track page changed. Return to the first page.",
                        )
                else:
                    previous = None
                boundary = (
                    f"({expression},files.id)>(?,?)" if expression else "files.id>?"
                )
                order = f"{expression},files.id" if expression else "files.id"
                start = (
                    (previous[0] if previous else "", cursor)
                    if expression
                    else (cursor,)
                )
                # A whole album or folder reads in disc and track order, like its sleeve
                if (album or folder) and query.get("all") == ["1"]:
                    order = f"{DISC},{TRACK},files.path,files.id"
                sql = (
                    f"""SELECT files.id,title,artist,album,art,path,group_id,local_only,files.state,roots.state AS root_state,
                                 {DISC} AS disc,{TRACK} AS track,files.duration,
                                 files.matched, (patch IS NOT NULL OR art_patch IS NOT NULL) AS dirty FROM files JOIN roots ON roots.id=files.root
                                 WHERE """
                    + boundary
                    + " AND "
                    + SEARCH.format("files")
                    + " AND "
                    + "("
                    + conditions[flag]
                    + ")"
                    + (" AND group_id=?" if album else "")
                    + (" AND artist=?" if artist else "")
                    + (" AND picarr_folder(path)=?" if folder else "")
                    + f" ORDER BY {order}"
                )
                args = (
                    *start,
                    q,
                    *([album] if album else []),
                    *([artist] if artist else []),
                    *([folder] if folder else []),
                )
                if query.get("all") == ["1"]:
                    return {
                        "items": [dict(row) for row in db.execute(sql, args)],
                        "after": None,
                    }
                return self.page(db, sql + " LIMIT 41", args)
            if len(route) == 2 and route[0] == "files":
                row = self.server.store.file(db, route[1])
                for key in ("tags", "patch"):
                    row[key] = json.loads(row[key] or "{}")
                row["protected_tags"] = json.loads(row["protected_tags"])
                if row["embedded_artwork"] is not None:
                    row["embedded_artwork"] = json.loads(row["embedded_artwork"])
                row.pop("stamp")
                row.pop("root_identity")
                row["capabilities"] = {"tags": tags_writable(row["path"])}
                return row
            if len(route) == 3 and route[0] == "workspaces" and route[2] == "clusters":
                return [
                    dict(row)
                    for row in db.execute(
                        "SELECT clusters.id,clusters.title,clusters.artist,COUNT(items.file) AS count "
                        "FROM clusters JOIN items ON items.cluster_id=clusters.id WHERE clusters.workspace=? "
                        "GROUP BY clusters.id ORDER BY clusters.title,clusters.id LIMIT 500",
                        (route[1],),
                    )
                ]
            if route == ["workspaces"]:
                return [
                    dict(row)
                    for row in db.execute(
                        "SELECT workspaces.*, (SELECT COUNT(*) FROM items WHERE workspace=workspaces.id) AS count "
                        "FROM workspaces ORDER BY name,id LIMIT 100"
                    )
                ]
            if len(route) == 3 and route[0] == "workspaces" and route[2] == "export":
                workspace = db.execute(
                    "SELECT * FROM workspaces WHERE id=?", (route[1],)
                ).fetchone()
                if not workspace:
                    raise Problem(404, "missing_workspace", "Workspace not found.")
                rows = db.execute(
                    """SELECT file,selected,cluster,assignment,patch,base FROM items JOIN files
                                  ON files.id=items.file WHERE workspace=? LIMIT 501""",
                    (route[1],),
                ).fetchall()
                require(len(rows) <= 500, "Export is limited to 500 items.")
                return {
                    "format": 1,
                    "name": workspace["name"],
                    "items": [dict(row) for row in rows],
                }
            if route in (["jobs"], ["jobs", "history"]):
                boundary = None
                if cursor:
                    boundary = db.execute(
                        "SELECT created,id FROM jobs WHERE id=?", (cursor,)
                    ).fetchone()
                    if boundary is None:
                        raise Problem(
                            409, "stale_page", "Return to the latest operations."
                        )
                rows = db.execute(
                    "SELECT id,kind,state,progress,error,created,updated,"
                    "CASE WHEN kind='matches' THEN payload ELSE '{}' END AS payload FROM jobs "
                    + ("WHERE (created,id)<(?,?) " if boundary else "")
                    + "ORDER BY created DESC,id DESC LIMIT 26",
                    tuple(boundary) if boundary else (),
                ).fetchall()
                items = [self.job(row, summary=True) for row in rows[:25]]
                if route == ["jobs"]:
                    return items
                return {
                    "items": items,
                    "after": rows[24]["id"] if len(rows) > 25 else None,
                }
            if len(route) == 2 and route[0] == "jobs":
                row = db.execute(
                    "SELECT id,kind,state,progress,error,created,updated,CASE WHEN kind='matches' THEN payload ELSE '{}' END AS payload FROM jobs WHERE id=?",
                    (route[1],),
                ).fetchone()
                if row:
                    result = self.job(row)
                    rows = db.execute(
                        # Failures come first so that large jobs do not bury them.
                        "SELECT job_items.file,job_items.state,job_items.error,files.path "
                        "FROM job_items LEFT JOIN files ON files.id=job_items.file "
                        "WHERE job=? AND (job_items.state='written',job_items.file)>"
                        "(COALESCE((SELECT state='written' FROM job_items "
                        "WHERE job=? AND file=?),-1),?) "
                        "ORDER BY job_items.state='written',job_items.file LIMIT 101",
                        (route[1], route[1], cursor, cursor),
                    ).fetchall()
                    result["items"] = [dict(item) for item in rows[:100]]
                    result["items_after"] = (
                        rows[99]["file"] if len(rows) > 100 else None
                    )
                    return result
        raise Problem(404, "not_found", "Route or resource not found.")

    @staticmethod
    def page(db, sql, args):
        rows = [dict(row) for row in db.execute(sql, args)]
        return {"items": rows[:40], "after": rows[39]["id"] if len(rows) > 40 else None}

    @staticmethod
    def job(row, summary=False):
        result = dict(row)
        payload = json.loads(result.pop("payload"))
        result["retryable"] = Handler.can_retry(
            result["kind"], result["state"], payload
        )
        result["progress"] = json.loads(result["progress"])
        if summary:
            result["progress"] = {
                key: value
                for key, value in result["progress"].items()
                if type(value) is int
            }
        return result

    @staticmethod
    def can_retry(kind, state, payload):
        return state in {"failed", "partial", "interrupted", "cancelled"} and (
            kind
            in {
                "scan",
                "cover_search",
                "scripts",
                "naming",
                "album_lookup",
                "album_operation",
            }
            or kind == "matches"
            and payload.get("action")
            in {"search", "lookup", "release", "recording", "fingerprint"}
        )

    def retry_job(self, db, job):
        saved = db.execute(
            "SELECT kind,state,payload FROM jobs WHERE id=?", (job,)
        ).fetchone()
        if saved is None:
            raise Problem(404, "not_found", "Job not found.")
        payload = json.loads(saved["payload"])
        if not self.can_retry(saved["kind"], saved["state"], payload):
            raise Problem(
                409, "not_retryable", "This operation cannot be retried from history."
            )
        if saved["kind"] == "scan":
            paused = {
                row["id"]
                for row in db.execute("SELECT id FROM roots WHERE scan_paused=1")
            }
            if any(
                root in paused or root not in self.server.roots
                for root in payload["roots"]
            ):
                raise Problem(
                    409,
                    "root_unavailable",
                    "Resume indexing or restore the scan root before retrying.",
                )
        if db.execute(
            "SELECT 1 FROM jobs WHERE kind=? AND payload=? AND state IN ('queued','running')",
            (saved["kind"], saved["payload"]),
        ).fetchone():
            raise Problem(409, "duplicate_job", "An equivalent job is already active.")
        if saved["kind"] == "album_lookup":
            payload["albums"] = [
                row["album"]
                for row in db.execute(
                    "SELECT album FROM album_proposals WHERE job=? AND state='attention'",
                    (job,),
                )
            ]
            require(payload["albums"], "No remaining albums to retry.")
        new_job = self.server.store.enqueue(db, saved["kind"], payload)
        if saved["kind"] == "album_lookup":
            db.execute(
                "UPDATE album_proposals SET state='queued',job=?,data='{}' WHERE job=? AND state='attention'",
                (new_job, job),
            )
        return {"job": new_job}

    def write(self, route, data):
        store = self.server.store
        with store.connect(
            write=route not in (["edits", "inspect"], ["matches", "preview"])
        ) as db:
            if self.command == "POST":
                if route == ["settings"]:
                    limits = {
                        "minimum_compatibility": (70, 100),
                        "minimum_track_compatibility": (60, 100),
                        "ambiguity_margin": (0, 15),
                        "cover_tolerance": (1, 25),
                        "request_timeout": (10, 60),
                    }
                    require(
                        bool(data)
                        and set(data)
                        <= (
                            set(limits)
                            | {
                                "preserve_tags",
                                "cover_resolution",
                                "id3_tag_version",
                                "windows_names",
                                "ascii_names",
                            }
                        ),
                        "Unknown settings field.",
                    )
                    for key, value in data.items():
                        if key == "cover_resolution":
                            require(
                                isinstance(value, str)
                                and value in {"250", "500", "1200", "original"},
                                "Choose an available cover resolution.",
                            )
                        elif key == "id3_tag_version":
                            require(
                                isinstance(value, str) and value in {"2.3", "2.4"},
                                "Choose ID3v2.3 or ID3v2.4.",
                            )
                        elif key in {"windows_names", "ascii_names"}:
                            require(type(value) is bool, "Expected a filename setting.")
                        elif key == "preserve_tags":
                            require(
                                isinstance(value, list)
                                and len(value) <= 100
                                and all(
                                    isinstance(item, str)
                                    and TAG.fullmatch(item)
                                    and item == item.strip().lower()
                                    for item in value
                                ),
                                "Use up to 100 lowercase tag names.",
                            )
                            value = list(dict.fromkeys(value))
                        else:
                            low, high = limits[key]
                            require(
                                type(value) in {int, float} and low <= value <= high,
                                f"Use a value between {low} and {high} for {key}.",
                            )
                        db.execute(
                            "INSERT OR REPLACE INTO album_preferences VALUES (?,?)",
                            (key, dump(value)),
                        )
                    return {"preferences": configured_preferences(db)}, 200
                if route == ["settings", "picard"]:
                    picard_options.save(db, data)
                    return {"pages": picard_options.catalogue(db)}, 200
                if route == ["settings", "artist-rule"]:
                    mbid = data.get("mbid")
                    require(
                        isinstance(mbid, str) and MBID.fullmatch(mbid),
                        "Enter an artist MusicBrainz ID.",
                    )
                    key = "artist:" + mbid
                    if data.get("remove") is True:
                        db.execute("DELETE FROM album_preferences WHERE key=?", (key,))
                    else:
                        source, preferred = data.get("source"), data.get("preferred")
                        require(
                            all(
                                isinstance(value, str) and 0 < len(value) <= 4096
                                for value in (source, preferred)
                            )
                            and source != preferred,
                            "Enter different existing and preferred artist names.",
                        )
                        db.execute(
                            "INSERT OR REPLACE INTO album_preferences VALUES (?,?)",
                            (
                                key,
                                dump(
                                    {
                                        "mbid": mbid,
                                        "source": source,
                                        "preferred": preferred,
                                    }
                                ),
                            ),
                        )
                    return {"saved": True}, 200
                if len(route) == 3 and route[0] == "album-workspaces":
                    workspace, action = route[1:]
                    require(
                        db.execute(
                            "SELECT 1 FROM workspaces WHERE id=?", (workspace,)
                        ).fetchone(),
                        "Workspace not found.",
                    )
                    albums = album_selection(data)
                    for album in albums:
                        require(
                            db.execute(
                                "SELECT 1 FROM albums WHERE id=?", (album,)
                            ).fetchone(),
                            "Album is no longer indexed.",
                        )
                    if action == "remove":
                        db.executemany(
                            "DELETE FROM album_workspace WHERE workspace=? AND album=?",
                            ((workspace, album) for album in albums),
                        )
                        return {"count": len(albums)}, 200
                    if action == "policy":
                        local = data.get("local_only")
                        require(type(local) is bool, "Expected local-only state.")
                        db.executemany(
                            "INSERT INTO album_policy VALUES (?,?) ON CONFLICT(album) DO UPDATE SET local_only=excluded.local_only",
                            ((album, local) for album in albums),
                        )
                        return {"count": len(albums)}, 200
                    if action in {"add", "select", "deselect", "lookup", "operation"}:
                        db.executemany(
                            "INSERT INTO album_workspace VALUES (?,?,?) ON CONFLICT(workspace,album)"
                            " DO UPDATE SET selected=excluded.selected",
                            (
                                (workspace, album, action != "deselect")
                                for album in albums
                            ),
                        )
                    if action in {"add", "select", "deselect"}:
                        return {"count": len(albums)}, 200
                    if action == "lookup":
                        release = data.get("release")
                        require(
                            release is None
                            or len(albums) == 1
                            and isinstance(release, str)
                            and MBID.fullmatch(release),
                            "Select an edition for one album.",
                        )
                        preferences = {
                            row["key"]: json.loads(row["value"])
                            for row in db.execute(
                                "SELECT key,value FROM album_preferences"
                            )
                        }
                        preferences["tag_scripts"] = [
                            row["source"]
                            for name in preferences.get("scripts", [])
                            if (
                                row := db.execute(
                                    "SELECT source FROM scripts WHERE name=?", (name,)
                                ).fetchone()
                            )
                        ]
                        job = store.enqueue(
                            db,
                            "album_lookup",
                            {
                                "workspace": workspace,
                                "albums": albums,
                                "release": release,
                                "preferences": preferences,
                            },
                        )
                        db.executemany(
                            "INSERT INTO album_proposals VALUES (?,?,?,'queued','{}') "
                            "ON CONFLICT(workspace,album) DO UPDATE SET job=excluded.job,state='queued',data='{}'",
                            ((workspace, album, job) for album in albums),
                        )
                        return {"job": job}, 202
                    if action == "accept":
                        counts = {"accepted": [], "attention": []}
                        for album in albums:
                            saved = proposal(db, workspace, album)
                            if not saved or saved["state"] != "ready":
                                continue
                            db.execute("SAVEPOINT accept_album")
                            try:
                                accept_proposal(db, workspace, album, saved)
                            except Problem as exc:
                                db.execute("ROLLBACK TO accept_album")
                                details = saved["data"] | {"reasons": [exc.message]}
                                db.execute(
                                    "UPDATE album_proposals SET state='attention',data=? WHERE workspace=? AND album=?",
                                    (dump(details), workspace, album),
                                )
                                counts["attention"].append(album)
                            else:
                                counts["accepted"].append(album)
                            finally:
                                db.execute("RELEASE accept_album")
                        return counts, 200
                    if action == "operation":
                        operation = data.get("operation")
                        require(
                            operation
                            in {
                                "identify",
                                "refresh",
                                "audit",
                                "scripts",
                                "naming",
                                "artist",
                                "artwork",
                                "upload",
                            },
                            "Select an album operation.",
                        )
                        settings = {
                            key: data.get(key)
                            for key in (
                                "script",
                                "move",
                                "source",
                                "preferred",
                                "mbid",
                                "confirm_local",
                                "remember",
                                "whole_artist",
                                "upload",
                            )
                        }
                        if operation in {"scripts", "naming"}:
                            require(
                                isinstance(settings["script"], str)
                                and 0 < len(settings["script"]) <= 1000,
                                "Enter a Picard script.",
                            )
                        if operation == "upload":
                            require(
                                isinstance(settings["upload"], str)
                                and 0 < len(settings["upload"]) <= 235000,
                                "Choose a JPEG or PNG smaller than 172 KiB.",
                            )
                        return {
                            "job": store.enqueue(
                                db,
                                "album_operation",
                                {
                                    "workspace": workspace,
                                    "albums": albums,
                                    "operation": operation,
                                    "settings": settings,
                                },
                            )
                        }, 202
                if len(route) == 3 and route[0] == "album-proposal-fields":
                    workspace, album = route[1:]
                    saved = proposal(db, workspace, album)
                    require(
                        saved and saved["state"] in {"ready", "attention"},
                        "Lookup proposal is unavailable.",
                    )
                    require(
                        data.get("job") == saved["job"],
                        "The proposal changed. Reopen review.",
                    )
                    field = data.get("field")
                    action = data.get("action")
                    require(
                        isinstance(field, str)
                        and action in {"edit", "ignore", "protect"},
                        "Select a field decision.",
                    )
                    tags({field: None})
                    result = saved["data"]
                    if action == "edit":
                        require(
                            field not in configured_preferences(db)["preserve_tags"],
                            "This field is protected.",
                        )
                    album_wide = data.get("album_wide") is True
                    changes = result.get("changes", [])
                    if album_wide:
                        changes = [
                            item
                            for item in changes
                            if action == "edit" or field in item["patch"]
                        ]
                    else:
                        file_id = ids([data.get("file")])[0]
                        changes = [
                            item
                            for item in changes
                            if item["id"] == file_id and field in item["patch"]
                        ]
                    require(changes, "That field is outside this proposal.")
                    for change in changes:
                        file_id = change["id"]
                        snapshot = next(
                            item for item in result["files"] if item["id"] == file_id
                        )
                        row = store.file(db, file_id)
                        require(
                            row["group_id"] == album
                            and all(
                                row[key] == snapshot[key]
                                for key in ("revision", "edit_revision")
                            ),
                            "File changed. Run Lookup again.",
                        )
                        if action == "edit":
                            require(
                                field not in json.loads(row["protected_tags"]),
                                "This field is protected.",
                            )
                            change["before"].setdefault(
                                field, json.loads(row["tags"]).get(field)
                            )
                            change["patch"][field] = tags({field: data.get("value")})[
                                field
                            ]
                        else:
                            change["patch"].pop(field, None)
                            change["before"].pop(field, None)
                        if action == "protect":
                            protected = sorted(
                                set(json.loads(row["protected_tags"])) | {field}
                            )
                            if field in json.loads(row["patch"] or "{}"):
                                store.edit(
                                    db,
                                    row,
                                    {field: json.loads(row["tags"]).get(field)},
                                    row["revision"],
                                    row["edit_revision"],
                                )
                            db.execute(
                                "UPDATE files SET protected_tags=?,edit_revision=edit_revision+1 WHERE id=?",
                                (dump(protected), file_id),
                            )
                            snapshot["edit_revision"] = store.file(db, file_id)[
                                "edit_revision"
                            ]
                        change["conflict"] = proposal_conflict(
                            store.file(db, file_id), change["patch"]
                        )
                    conflicts = sum(
                        bool(item["conflict"]) for item in result["changes"]
                    )
                    result["summary"]["conflicting"] = conflicts
                    result["summary"]["fields"] = sum(
                        len(item["patch"]) for item in result["changes"]
                    )
                    result["reasons"] = list(result.get("matching_reasons", []))
                    if conflicts:
                        result["reasons"].append(
                            f"{conflicts} file(s) have conflicting drafts, unavailable media, or local-only policy."
                        )
                    db.execute(
                        "UPDATE album_proposals SET data=?,state=? WHERE workspace=? AND album=?",
                        (
                            dump(result),
                            "attention" if result["reasons"] else "ready",
                            workspace,
                            album,
                        ),
                    )
                    return {"updated": True}, 200
                if route == ["album-operations", "stage"]:
                    job = data.get("job")
                    require(
                        isinstance(job, str) and ID.fullmatch(job),
                        "Select an album operation.",
                    )
                    saved = db.execute(
                        "SELECT progress FROM jobs WHERE id=? AND kind='album_operation' AND state IN ('done','partial')",
                        (job,),
                    ).fetchone()
                    require(
                        saved is not None, "Wait for the album operation to finish."
                    )
                    staged, failures = 0, []
                    for item in json.loads(saved["progress"])["albums"]:
                        if item["state"] != "done":
                            continue
                        result = item["result"]
                        db.execute("SAVEPOINT album_stage")
                        count = 0
                        try:
                            for change in result.get("script_changes", []):
                                if change["patch"]:
                                    row = Store.file(db, change["id"])
                                    store.edit(
                                        db,
                                        row,
                                        change["patch"],
                                        change["revision"],
                                        change["edit_revision"],
                                    )
                                    count += 1
                            if rule := result.get("artist_rule"):
                                db.execute(
                                    "INSERT OR REPLACE INTO album_preferences VALUES (?,?)",
                                    ("artist:" + rule["mbid"], dump(rule)),
                                )
                            if result.get("covers"):
                                for change in result["files"]:
                                    row = Store.file(db, change["id"])
                                    if row["art_patch"]:
                                        raise Problem(
                                            409,
                                            "artwork_draft",
                                            "An artwork draft already exists.",
                                        )
                                    store.edit(
                                        db,
                                        row,
                                        {},
                                        change["revision"],
                                        change["edit_revision"],
                                        artwork=result["covers"][0]["digest"],
                                    )
                                    count += 1
                        except Problem as exc:
                            db.execute("ROLLBACK TO album_stage")
                            failures.append(
                                {"album": item["album"], "message": exc.message}
                            )
                        else:
                            staged += count
                        finally:
                            db.execute("RELEASE album_stage")
                    return {"staged": staged, "failures": failures}, 200
                if route == ["album-preferences"]:
                    keys = ("countries", "formats", "statuses", "types", "discouraged")
                    for key in keys:
                        if key in {"types", "discouraged"} and key not in data:
                            continue
                        values = data.get(key)
                        require(
                            isinstance(values, list)
                            and len(values) <= 10
                            and all(
                                isinstance(item, str) and 0 < len(item) <= 50
                                for item in values
                            ),
                            "Enter up to 10 release preferences per category.",
                        )
                        db.execute(
                            "INSERT OR REPLACE INTO album_preferences VALUES (?,?)",
                            (key, dump(values)),
                        )
                    scripts = data.get("scripts", [])
                    require(
                        isinstance(scripts, list)
                        and len(scripts) <= 10
                        and all(
                            isinstance(name, str)
                            and db.execute(
                                "SELECT 1 FROM scripts WHERE name=?", (name,)
                            ).fetchone()
                            for name in scripts
                        ),
                        "Choose up to 10 saved tagging presets in run order.",
                    )
                    db.execute(
                        "INSERT OR REPLACE INTO album_preferences VALUES ('scripts',?)",
                        (dump(scripts),),
                    )
                    return {"saved": True}, 200
                if route == ["edits", "inspect"]:
                    return self.inspect_edits(db, data), 200
                if len(route) == 2 and route[0] == "roots":
                    root, paused = unquote(route[1]), data.get("scan_paused")
                    require(
                        root in self.server.roots and type(paused) is bool,
                        "Select a configured root and indexing preference.",
                    )
                    if (
                        paused
                        and db.execute(
                            "SELECT 1 FROM jobs JOIN json_each(jobs.payload,'$.roots') AS job_root "
                            "WHERE kind='scan' AND state IN ('queued','running') AND job_root.value=? LIMIT 1",
                            (root,),
                        ).fetchone()
                    ):
                        raise Problem(
                            409,
                            "active_scan",
                            "Cancel or finish the active scan before pausing this root.",
                        )
                    db.execute(
                        "UPDATE roots SET scan_paused=? WHERE id=?", (int(paused), root)
                    )
                    return {"scan_paused": paused}, 200
                if route == ["scans"]:
                    paused = {
                        row["id"]
                        for row in db.execute(
                            "SELECT id FROM roots WHERE scan_paused=1"
                        )
                    }
                    roots = data.get(
                        "roots",
                        [root for root in self.server.roots if root not in paused],
                    )
                    force = data.get("force", False)
                    require(
                        isinstance(roots, list)
                        and len(roots) <= 32
                        and roots
                        and all(
                            isinstance(root, str) and root in self.server.roots
                            for root in roots
                        ),
                        "Select configured roots.",
                    )
                    require(type(force) is bool, "Invalid scan mode.")
                    if any(root in paused for root in roots):
                        raise Problem(
                            409,
                            "scan_paused",
                            "Resume indexing before scanning this root.",
                        )
                    return {
                        "job": store.enqueue(
                            db,
                            "scan",
                            {"roots": list(dict.fromkeys(roots)), "force": force},
                        )
                    }, 202
                if route == ["changes", "reconcile"]:
                    return {"job": store.enqueue(db, "reconcile", {})}, 202
                if route == ["changes", "preview"]:
                    changes = []
                    if "albums" in data:
                        file_ids = list(
                            dict.fromkeys(
                                row["id"]
                                for album in album_selection(data)
                                for row in album_members(db, album)
                            )
                        )
                        require(
                            len(file_ids) <= 10000,
                            "Review up to 10,000 files in one operation.",
                        )
                    else:
                        file_ids = edit_files(db, data)
                    for file_id in file_ids:
                        row = store.file(db, file_id)
                        if row["patch"] or row["art_patch"]:
                            patch = json.loads(row["patch"] or "{}")
                            observed = json.loads(row["tags"])
                            changes.append(
                                {
                                    "id": file_id,
                                    "album": row["group_id"],
                                    "path": row["path"],
                                    "artwork": row["art_patch"],
                                    "prior_artwork": row["art"],
                                    "patch": patch,
                                    "before": {key: observed.get(key) for key in patch},
                                    "revision": row["revision"],
                                    "edit_revision": row["edit_revision"],
                                    "conflict": row["base"] != row["revision"]
                                    or row["state"] != "available"
                                    or row["root_state"] in {"disabled", "offline"},
                                }
                            )
                    require(changes, "No selected files have pending changes.")
                    plan = uid()
                    db.execute(
                        "DELETE FROM plans WHERE job IS NULL AND created<?",
                        (time.time() - 86400,),
                    )
                    db.execute(
                        "INSERT INTO plans(id,created,changes) VALUES (?,?,?)",
                        (plan, time.time(), dump(changes)),
                    )
                    return {"plan": plan, "changes": changes}, 200
                if route in (["changes", "rollback"], ["changes", "album-rollback"]):
                    previous_job = data.get("job")
                    if route[-1] == "album-rollback":
                        albums = album_selection(data)
                        file_ids = [
                            row["id"]
                            for album in albums
                            for row in album_members(db, album)
                        ]
                        if not previous_job:
                            placeholders = ",".join("?" for _ in albums)
                            found = db.execute(
                                "SELECT job FROM journal JOIN jobs ON jobs.id=journal.job JOIN files ON files.id=journal.file "
                                f"WHERE journal.state='verified' AND group_id IN ({placeholders}) "
                                "ORDER BY jobs.created DESC LIMIT 1",
                                albums,
                            ).fetchone()
                            previous_job = found["job"] if found else None
                    else:
                        file_ids = ids([data.get("file")])
                    require(
                        isinstance(previous_job, str) and ID.fullmatch(previous_job),
                        "Select a completed write.",
                    )
                    changes = []
                    for file_id in file_ids:
                        if (
                            route[-1] == "album-rollback"
                            and not db.execute(
                                "SELECT 1 FROM journal WHERE job=? AND file=? AND state='verified'",
                                (previous_job, file_id),
                            ).fetchone()
                        ):
                            continue
                        changes.append(self.rollback_change(db, previous_job, file_id))
                    require(
                        changes,
                        "No verified writes for these albums in the selected job.",
                    )
                    plan = uid()
                    db.execute(
                        "INSERT INTO plans(id,created,changes) VALUES (?,?,?)",
                        (plan, time.time(), dump(changes)),
                    )
                    return {"plan": plan, "changes": changes}, 200
                if route == ["changes", "commit"]:
                    plan, key = data.get("plan"), data.get("key")
                    require(
                        isinstance(plan, str)
                        and ID.fullmatch(plan)
                        and isinstance(key, str)
                        and 8 <= len(key) <= 100,
                        "A reviewed plan and idempotency key are required.",
                    )
                    row = db.execute(
                        "SELECT * FROM plans WHERE id=?", (plan,)
                    ).fetchone()
                    if not row:
                        raise Problem(404, "missing_plan", "Review the changes again.")
                    if row["job"]:
                        if row["idem"] != key:
                            raise Problem(
                                409,
                                "committed_plan",
                                "This plan has already been submitted.",
                            )
                        return {"job": row["job"]}, 202
                    if (
                        row["created"] < time.time() - 86400
                        or db.execute(
                            "SELECT 1 FROM plans WHERE idem=?", (key,)
                        ).fetchone()
                    ):
                        raise Problem(
                            409,
                            "stale_plan",
                            "Review the changes and submit a fresh plan.",
                        )
                    changes = json.loads(row["changes"])
                    job = store.enqueue(db, "commit", {"changes": changes})
                    db.execute(
                        "UPDATE plans SET job=?,idem=? WHERE id=?", (job, key, plan)
                    )
                    return {"job": job}, 202
                if len(route) == 3 and route[0] == "jobs" and route[2] == "retry":
                    return self.retry_job(db, route[1]), 202
                if len(route) == 3 and route[0] == "jobs" and route[2] == "cancel":
                    db.execute(
                        """UPDATE jobs SET cancel=1,state=CASE state WHEN 'queued' THEN 'cancelled'
                               ELSE state END,updated=? WHERE id=? AND state IN ('queued','running')""",
                        (time.time(), route[1]),
                    )
                    db.execute(
                        "UPDATE album_proposals SET state='attention',data=? WHERE state='queued' AND job=? "
                        "AND EXISTS (SELECT 1 FROM jobs WHERE id=? AND state='cancelled')",
                        (
                            dump(
                                {"reasons": ["Lookup was cancelled. Retry this album."]}
                            ),
                            route[1],
                            route[1],
                        ),
                    )
                    return {"accepted": True}, 200
                if route == ["settings", "profiles"]:
                    action, name = data.get("action"), data.get("name")
                    require(
                        action in ("save", "apply", "delete")
                        and isinstance(name, str)
                        and 0 < len(name.strip()) <= 40
                        and name.isprintable(),
                        "Name the profile with up to 40 characters.",
                    )
                    getattr(profiles, action)(db, name.strip())
                    return {"profiles": profiles.names(db)}, 200
                if route == ["files", "trash"]:
                    files = data.get("files")
                    require(
                        isinstance(files, list)
                        and 0 < len(files) <= 500
                        and all(
                            isinstance(item, str) and ID.fullmatch(item)
                            for item in files
                        ),
                        "Select up to 500 files.",
                    )
                    return {
                        "job": store.enqueue(
                            db, "trash", {"files": list(dict.fromkeys(files))}
                        )
                    }, 202
                if route == ["trash", "restore"]:
                    items = data.get("items")
                    require(
                        isinstance(items, list)
                        and 0 < len(items) <= 500
                        and all(
                            isinstance(item, dict)
                            and item.get("root") in self.server.roots
                            and isinstance(item.get("entry"), str)
                            for item in items
                        ),
                        "Select files in the trash.",
                    )
                    return {"job": store.enqueue(db, "restore", {"items": items})}, 202
                if route == ["edits", "from-filenames"]:
                    return self.tags_from_filenames(db, data), 200
                if route == ["edits", "batch"]:
                    patch = tags(data.get("patch"))
                    entries = data.get("files")
                    require(
                        isinstance(entries, list)
                        and 0 < len(entries) <= (500 if "album" in data else 100)
                        and all(isinstance(entry, dict) for entry in entries),
                        "Expected file revisions.",
                    )
                    if "album" in data:
                        members = album_files(db, data["album"])
                        snapshot = ids(
                            [entry.get("id") for entry in entries], limit=500
                        )
                        if set(snapshot) != members or len(snapshot) != len(entries):
                            raise Problem(
                                409,
                                "album_changed",
                                "The album membership changed. Inspect it again.",
                            )
                    result = []
                    for entry in entries:
                        try:
                            file_id = ids([entry.get("id")])[0]
                            require(
                                type(entry.get("revision")) is int
                                and type(entry.get("edit_revision")) is int,
                                "Expected current revisions.",
                            )
                            store.edit(
                                db,
                                store.file(db, file_id),
                                patch,
                                entry.get("revision"),
                                entry.get("edit_revision"),
                            )
                            result.append({"id": file_id, "saved": True})
                        except Problem as exc:
                            result.append(
                                {
                                    "id": entry.get("id"),
                                    "error": exc.code,
                                    "message": str(exc),
                                }
                            )
                    return {"items": result}, 200
                if route == ["workspaces", "native"]:
                    from .native_session import import_session

                    return import_session(db, self.server.roots, data), 201
                if route == ["workspaces"] or route == ["workspaces", "import"]:
                    name = data.get("name")
                    require(
                        isinstance(name, str) and 0 < len(name.strip()) <= 80,
                        "Enter a workspace name.",
                    )
                    require(
                        db.execute("SELECT COUNT(*) FROM workspaces").fetchone()[0]
                        < 100,
                        "Workspace limit reached.",
                    )
                    workspace = uid()
                    db.execute(
                        "INSERT INTO workspaces(id,name) VALUES (?,?)",
                        (workspace, name),
                    )
                    if len(route) == 2:
                        self.import_items(db, workspace, data)
                    return {"id": workspace}, 201
                if len(route) == 3 and route[0] == "workspaces" and route[2] == "items":
                    return self.workspace_action(db, route[1], data), 200
                if route in (["artwork", "search"], ["artwork", "preview"]):
                    release = data.get("release")
                    require(
                        isinstance(release, str) and MBID.fullmatch(release),
                        "Enter a MusicBrainz release ID.",
                    )
                    payload = {"release": release}
                    if route == ["artwork", "search"]:
                        file = store.file(db, ids([data.get("file")])[0])
                        payload.update(
                            id=file["id"],
                            revision=file["revision"],
                            edit_revision=file["edit_revision"],
                        )
                    return {"job": store.enqueue(db, "cover_search", payload)}, 202
                if route == ["artwork", "select"]:
                    job, digest = data.get("job"), data.get("digest")
                    require(
                        isinstance(job, str)
                        and ID.fullmatch(job)
                        and isinstance(digest, str)
                        and DIGEST.fullmatch(digest),
                        "Select an artwork candidate.",
                    )
                    saved = db.execute(
                        "SELECT progress FROM jobs WHERE id=? AND kind='cover_search' AND state='done'",
                        (job,),
                    ).fetchone()
                    require(saved is not None, "A completed cover search is required.")
                    result = json.loads(saved["progress"])
                    require(
                        any(item["digest"] == digest for item in result["covers"]),
                        "Artwork candidate not found.",
                    )
                    version = result["file"]
                    require(
                        "id" in version,
                        "Open the tag editor to stage artwork for a track.",
                    )
                    row = store.file(db, version["id"])
                    store.edit(
                        db,
                        row,
                        {},
                        version["revision"],
                        version["edit_revision"],
                        artwork=digest,
                    )
                    return {"id": row["id"]}, 200
                if (
                    len(route) == 4
                    and route[0] == "files"
                    and route[2:] == ["artwork", "remove"]
                ):
                    row = store.file(db, route[1])
                    revision, edit_revision = (
                        data.get("revision"),
                        data.get("edit_revision"),
                    )
                    require(
                        row["path"].lower().endswith((".mp3", ".flac"))
                        and type(revision) is int
                        and type(edit_revision) is int,
                        "Cover removal requires MP3 or FLAC and current file revisions.",
                    )
                    store.edit(db, row, {}, revision, edit_revision, artwork="remove")
                    return {"staged": True}, 200
                if len(route) == 3 and route[0] == "files" and route[2] == "artwork":
                    file = store.file(db, route[1])
                    content = data.get("data")
                    require(
                        isinstance(content, str)
                        and 0 < len(content) <= 235_000
                        and type(data.get("revision")) is int
                        and type(data.get("edit_revision")) is int,
                        "Choose a JPEG or PNG smaller than 172 KiB.",
                    )
                    return {
                        "job": store.enqueue(
                            db,
                            "artwork",
                            {
                                "id": file["id"],
                                "data": content,
                                "revision": data["revision"],
                                "edit_revision": data["edit_revision"],
                            },
                        )
                    }, 202
                if route == ["naming", "preview"]:
                    script, move = data.get("script"), data.get("move", False)
                    require(
                        isinstance(script, str)
                        and 0 < len(script) <= 1000
                        and type(move) is bool,
                        "Enter a Picard naming script and move preference.",
                    )
                    return {
                        "job": store.enqueue(
                            db,
                            "naming",
                            {
                                "script": script,
                                "move": move,
                                "files": ids(data.get("files")),
                            },
                        )
                    }, 202
                if route == ["scripts"]:
                    name, source, move = (
                        data.get("name"),
                        data.get("source"),
                        data.get("move", False),
                    )
                    require(
                        isinstance(name, str)
                        and 0 < len(name.strip()) <= 80
                        and isinstance(source, str)
                        and 0 < len(source.strip()) <= 1000
                        and type(move) is bool,
                        "Enter a preset name and a Picard script.",
                    )
                    require(
                        db.execute("SELECT COUNT(*) FROM scripts").fetchone()[0] < 100,
                        "The script preset limit has been reached.",
                    )
                    if not db.execute(
                        "INSERT OR IGNORE INTO scripts VALUES (?,?,?)",
                        (name.strip(), source, int(move)),
                    ).rowcount:
                        raise Problem(
                            409,
                            "duplicate_script",
                            "A preset with that name already exists.",
                        )
                    return {"name": name.strip()}, 201
                if route == ["scripts", "preview"]:
                    script = data.get("script")
                    require(
                        isinstance(script, str) and 0 < len(script) <= 1000,
                        "Enter a Picard script.",
                    )
                    return {
                        "job": store.enqueue(
                            db,
                            "scripts",
                            {"script": script, "files": ids(data.get("files"))},
                        )
                    }, 202
                if route == ["scripts", "stage"]:
                    job = data.get("job")
                    require(
                        isinstance(job, str) and ID.fullmatch(job),
                        "Select a script preview job.",
                    )
                    saved = db.execute(
                        "SELECT progress FROM jobs WHERE id=? AND kind='scripts' AND state='done'",
                        (job,),
                    ).fetchone()
                    require(
                        saved is not None, "A completed script preview is required."
                    )
                    changes = json.loads(saved["progress"])["script_changes"]
                    for change in changes:
                        if change["patch"]:
                            store.edit(
                                db,
                                store.file(db, change["id"]),
                                change["patch"],
                                change["revision"],
                                change["edit_revision"],
                            )
                    return {
                        "staged": sum(bool(change["patch"]) for change in changes)
                    }, 200
                if route in (
                    ["artists", "normalise", "preview"],
                    ["artists", "normalise", "stage"],
                ):
                    changes = self.artist_normalisation(db, data)
                    if route[-1] == "stage":
                        require(
                            data.get("preview") == changes,
                            "The selected tags changed. Preview the rule again.",
                        )
                        for change in changes:
                            row = store.file(db, change["id"])
                            store.edit(
                                db,
                                row,
                                change["patch"],
                                change["revision"],
                                change["edit_revision"],
                            )
                    return {"changes": changes}, 200
                if route == ["matches"]:
                    from .providers import enqueue_request

                    return {"job": enqueue_request(db, data)}, 202
                if route in (["matches", "select"], ["matches", "preview"]):
                    return self.select_match(
                        db, data, preview=route[1] == "preview"
                    ), 200
            if (
                self.command == "PATCH"
                and len(route) == 3
                and route[0] == "files"
                and route[2] == "policy"
            ):
                row = store.file(db, route[1])
                require(
                    type(data.get("edit_revision")) is int,
                    "Expected current edit revision.",
                )
                if data["edit_revision"] != row["edit_revision"]:
                    raise Problem(
                        409, "stale_revision", "Reload this file before editing."
                    )
                protected = set(json.loads(row["protected_tags"]))
                local_only = bool(row["local_only"])
                if "local_only" in data:
                    require(
                        type(data["local_only"]) is bool, "Expected local-only state."
                    )
                    local_only = data["local_only"]
                else:
                    tag = data.get("tag")
                    require(
                        isinstance(tag, str) and type(data.get("protect")) is bool,
                        "Expected tag policy.",
                    )
                    tags({tag: None})
                    if data["protect"]:
                        if tag in json.loads(row["patch"] or "{}"):
                            store.edit(
                                db,
                                row,
                                {tag: json.loads(row["tags"]).get(tag)},
                                row["revision"],
                                row["edit_revision"],
                            )
                        protected.add(tag)
                    else:
                        protected.discard(tag)
                db.execute(
                    "UPDATE files SET protected_tags=?,local_only=?,edit_revision=edit_revision+1 WHERE id=?",
                    (dump(sorted(protected)), local_only, row["id"]),
                )
                return {
                    "protected_tags": sorted(protected),
                    "local_only": local_only,
                }, 200
            if (
                self.command == "PATCH"
                and len(route) == 3
                and route[0] == "files"
                and route[2] == "edits"
            ):
                row = store.file(db, route[1])
                discard = data.get("discard", False)
                rebase = data.get("rebase", False)
                require(
                    type(discard) is bool
                    and type(rebase) is bool
                    and not (discard and rebase)
                    and type(data.get("revision")) is int
                    and type(data.get("edit_revision")) is int,
                    "Expected current revisions.",
                )
                store.edit(
                    db,
                    row,
                    {} if discard else tags(data.get("patch")),
                    data["revision"],
                    data["edit_revision"],
                    discard,
                    rebase=rebase,
                )
                return {"edit_revision": row["edit_revision"] + 1}, 200
        raise Problem(404, "not_found", "Route not found.")

    @staticmethod
    def rollback_change(db, previous_job, file_id):
        before = db.execute(
            "SELECT before,change,prepared FROM journal WHERE job=? AND file=? AND state='verified'",
            (previous_job, file_id),
        ).fetchone()
        require(before is not None, "There is no verified write to roll back.")
        original = json.loads(before["before"])
        previous = json.loads(before["change"])
        row = Store.file(db, file_id)
        if previous.get("artwork"):
            raise Problem(
                409,
                "artwork_rollback",
                "This write changed embedded artwork and requires a media backup.",
            )
        if (
            row["patch"]
            or row["art_patch"]
            or row["revision"] != original["revision"] + 1
            or row["path"] != previous.get("destination", original["path"])
            or json.loads(row["stamp"])[:4] != json.loads(before["prepared"])[:4]
        ):
            raise Problem(
                409,
                "stale_rollback",
                "The file has changed since that write or has a pending draft.",
            )
        observed = json.loads(row["tags"])
        original_tags = json.loads(original["tags"])
        patch = {key: original_tags.get(key) for key in previous.get("patch", {})}
        change = {
            "id": file_id,
            "path": row["path"],
            "patch": patch,
            "rollback": previous_job,
            "before": {key: observed.get(key) for key in patch},
            "revision": row["revision"],
            "edit_revision": row["edit_revision"],
            "conflict": row["state"] != "available",
        }
        if previous.get("destination"):
            change["destination"] = original["path"]
        return change

    @staticmethod
    def inspect_edits(db, data):
        key = data.get("tag")
        if key is not None:
            require(isinstance(key, str), "Enter a tag name.")
            tags({key: None})
        matrix = data.get("matrix") is True
        names = set()
        groups = {}
        files = []
        for file in edit_files(db, data):
            row = Store.file(db, file)
            draft = json.loads(row["patch"] or "{}")
            observed = json.loads(row["tags"])
            if key is None:
                names.update(
                    field
                    for field in observed.keys() | draft.keys()
                    if TAG.fullmatch(field) and field == field.strip().lower()
                )
            else:
                values = draft[key] if key in draft else observed.get(key)
                encoded = dump(values)
                if encoded not in groups:
                    groups[encoded] = {"values": values, "count": 0}
                groups[encoded]["count"] += 1
            files.append(
                {
                    field: row[field]
                    for field in ("id", "revision", "edit_revision", "path")
                }
                | ({"original": observed, "draft": draft} if matrix else {})
            )
        if key is None:
            return {
                "tags": sorted(names, key=lambda field: (field.casefold(), field)),
                "files": files,
            }
        return {"tag": key, "groups": list(groups.values()), "files": files}

    @staticmethod
    def select_match(db, data, *, preview=False):
        job_id, index, workspace = (
            data.get("job"),
            data.get("track"),
            data.get("workspace"),
        )
        file_id = ids([data.get("file")])[0]
        require(
            isinstance(job_id, str)
            and ID.fullmatch(job_id)
            and type(index) is int
            and isinstance(workspace, str),
            "Invalid match selection.",
        )
        job = db.execute(
            "SELECT progress FROM jobs WHERE id=? AND kind='matches' AND state='done'",
            (job_id,),
        ).fetchone()
        require(job is not None, "Lookup result is unavailable.")
        response = json.loads(job["progress"])
        candidate = next(
            (item for item in response.get("files", []) if item["id"] == file_id), None
        )
        tracks = response.get("tracks", [])
        require(
            candidate is not None and 0 <= index < len(tracks),
            "Select a track for a file in this result.",
        )
        track = tracks[index]
        require(
            db.execute("SELECT 1 FROM workspaces WHERE id=?", (workspace,)).fetchone(),
            "Workspace not found.",
        )
        from .providers import file_lookup_enabled

        row = Store.file(db, file_id)
        require(file_lookup_enabled(db, row), "This file is managed locally.")
        if (row["revision"], row["edit_revision"]) != (
            candidate["revision"],
            candidate["edit_revision"],
        ):
            raise Problem(
                409,
                "stale_revision",
                "The file or draft changed. Look up the track again.",
            )
        protected = set(json.loads(row["protected_tags"])) | set(
            configured_preferences(db)["preserve_tags"]
        )
        patch = tags(musicbrainz_tag_patch(track["tags"], protected))
        draft = json.loads(row["patch"] or "{}")
        conflicts = [
            {"tag": key, "draft": draft[key], "match": value}
            for key, value in patch.items()
            if key in draft and draft[key] != value
        ]
        preserve_allowed = not any(
            item["tag"].startswith("musicbrainz_") for item in conflicts
        )
        if preview:
            return {"conflicts": conflicts, "preserve_allowed": preserve_allowed}
        resolution = data.get("draft_resolution")
        require(
            resolution in (None, "preserve", "replace"), "Select a draft resolution."
        )
        if conflicts and (
            resolution is None or resolution == "preserve" and not preserve_allowed
        ):
            raise Problem(
                409,
                "draft_conflict",
                "Review existing draft values before staging this match.",
            )
        if resolution == "preserve":
            for item in conflicts:
                del patch[item["tag"]]
        Store.edit(db, row, patch, candidate["revision"], candidate["edit_revision"])
        db.execute(
            """INSERT INTO items(workspace,file,assignment,native_location) VALUES (?,?,?,?)
                   ON CONFLICT(workspace,file) DO UPDATE SET assignment=excluded.assignment,
                       native_location=excluded.native_location""",
            (
                workspace,
                file_id,
                track["recording"],
                dump(
                    {
                        "type": "track",
                        "recording_id": track["recording"],
                        "album_id": track["tags"]["musicbrainz_albumid"][0],
                    }
                    if track["tags"].get("musicbrainz_albumid")
                    else {"type": "nat", "recording_id": track["recording"]}
                ),
            ),
        )
        db.execute("UPDATE workspaces SET revision=revision+1 WHERE id=?", (workspace,))
        return {"recording": track["recording"]}

    @staticmethod
    def artist_normalisation(db, data):
        file_ids = ids(data.get("files"), limit=500)
        source, preferred, mbid = (
            data.get(key) for key in ("source", "preferred", "mbid")
        )
        require(
            all(
                isinstance(value, str) and 0 < len(value) <= 4096
                for value in (source, preferred)
            )
            and source != preferred,
            "Enter different existing and preferred artist names.",
        )
        require(
            isinstance(mbid, str) and (not mbid or MBID.fullmatch(mbid)),
            "Enter a MusicBrainz artist ID or confirm an explicit local selection.",
        )
        require(
            bool(mbid) or data.get("confirm_local") is True,
            "Confirm that the selected local credits identify the same artist.",
        )
        if data.get("whole_artist"):
            require(
                bool(mbid),
                "Use a MusicBrainz artist ID to normalise across the library.",
            )
            file_ids = [
                row["id"]
                for row in db.execute(
                    "SELECT id FROM files WHERE state='available' AND ("
                    "EXISTS (SELECT 1 FROM json_each(files.tags,'$.musicbrainz_artistid') WHERE value=?) OR "
                    "EXISTS (SELECT 1 FROM json_each(files.tags,'$.musicbrainz_albumartistid') WHERE value=?)) "
                    "ORDER BY id LIMIT 10001",
                    (mbid, mbid),
                )
            ]
            require(
                len(file_ids) <= 10000, "Select albums to normalise in smaller batches."
            )
        changes = []
        for file_id in file_ids:
            row = Store.file(db, file_id)
            metadata = json.loads(row["tags"]) | json.loads(row["patch"] or "{}")
            protected = set(json.loads(row["protected_tags"]))
            patch, before = {}, {}
            for tag, identity in (
                ("artist", "musicbrainz_artistid"),
                ("albumartist", "musicbrainz_albumartistid"),
            ):
                values = metadata.get(tag) or []
                identities = metadata.get(identity) or []
                if (
                    tag in protected
                    or (mbid and len(identities) != len(values))
                    or (not mbid and identities)
                ):
                    continue
                replacement = [
                    preferred
                    if name == source and (not mbid or identities[index] == mbid)
                    else name
                    for index, name in enumerate(values)
                ]
                if replacement != values:
                    patch[tag] = replacement
                    before[tag] = values
            if patch:
                changes.append(
                    {
                        "id": file_id,
                        "path": row["path"],
                        "patch": patch,
                        "before": before,
                        "revision": row["revision"],
                        "edit_revision": row["edit_revision"],
                    }
                )
        return changes

    @staticmethod
    def workspace_action(db, workspace, data):
        revision = data.get("revision")
        require(type(revision) is int, "Expected current workspace revision.")
        if not db.execute(
            "UPDATE workspaces SET revision=revision+1 WHERE id=? AND revision=?",
            (workspace, revision),
        ).rowcount:
            raise Problem(409, "stale_workspace", "Reload the workspace and try again.")
        action = data.get("action", "add")
        if action == "add_album":
            album = data.get("album")
            require(
                isinstance(album, str) and DIGEST.fullmatch(album),
                "Select an indexed album.",
            )
            count = db.execute(
                "SELECT COUNT(*) FROM files WHERE group_id=? AND state!='missing'",
                (album,),
            ).fetchone()[0]
            require(
                0 < count <= 500,
                "Add an album of up to 500 tracks, or select individual tracks.",
            )
            db.execute(
                "INSERT OR IGNORE INTO items(workspace,file) "
                "SELECT ?,id FROM files WHERE group_id=? AND state!='missing'",
                (workspace, album),
            )
            db.execute(
                "INSERT OR IGNORE INTO album_workspace VALUES (?,?,1)",
                (workspace, album),
            )
            return {"revision": revision + 1, "count": count}
        cluster = cluster_id = None
        if action == "cluster":
            cluster_id = data.get("cluster_id")
            if cluster_id:
                require(
                    isinstance(cluster_id, str) and ID.fullmatch(cluster_id),
                    "Invalid cluster ID.",
                )
                target = db.execute(
                    "SELECT title FROM clusters WHERE workspace=? AND id=?",
                    (workspace, cluster_id),
                ).fetchone()
                require(target is not None, "Select a cluster from this workspace.")
                cluster = target["title"]
            else:
                cluster = data.get("cluster")
                require(
                    isinstance(cluster, str) and 0 < len(cluster.strip()) <= 100,
                    "Enter a cluster name.",
                )
                cluster_id = uid()
                db.execute(
                    "INSERT INTO clusters(id,workspace,title) VALUES (?,?,?)",
                    (cluster_id, workspace, cluster),
                )
        files = ids(data.get("files"), limit=5000 if action == "add" else 100)
        if action in {
            "add",
            "remove",
            "select",
            "deselect",
            "cluster",
            "uncluster",
            "assign",
        }:
            for file_id in files:
                row = db.execute(
                    "SELECT id FROM files WHERE id=?", (file_id,)
                ).fetchone()
                require(row is not None, "A selected file is missing from the index.")
                if action == "add":
                    db.execute(
                        "INSERT OR IGNORE INTO items(workspace,file) VALUES (?,?)",
                        (workspace, file_id),
                    )
                    db.execute(
                        "INSERT OR IGNORE INTO album_workspace(workspace,album,selected) "
                        "SELECT ?,group_id,1 FROM files WHERE id=? AND group_id IS NOT NULL",
                        (workspace, file_id),
                    )
                elif action == "remove":
                    db.execute(
                        "DELETE FROM items WHERE workspace=? AND file=?",
                        (workspace, file_id),
                    )
                else:
                    field, value = ("selected", int(action == "select"))
                    if action in {"cluster", "uncluster"}:
                        field, value = "cluster", cluster
                        db.execute(
                            "UPDATE items SET cluster_id=? WHERE workspace=? AND file=?",
                            (cluster_id, workspace, file_id),
                        )
                    elif action == "assign":
                        value = data.get("assignment")
                        require(
                            isinstance(value, str) and MBID.fullmatch(value),
                            "Invalid recording ID.",
                        )
                        field = "assignment"
                    db.execute(
                        f"UPDATE items SET {field}=? WHERE workspace=? AND file=?",
                        (value, workspace, file_id),
                    )
                    if action == "uncluster":
                        db.execute(
                            "UPDATE items SET native_location=NULL WHERE workspace=? AND file=? "
                            "AND json_extract(native_location,'$.type')='cluster'",
                            (workspace, file_id),
                        )
                    elif action == "assign":
                        db.execute(
                            "UPDATE items SET native_location=NULL WHERE workspace=? AND file=?",
                            (workspace, file_id),
                        )
        else:
            require(False, "Unknown workspace action.")
        if action in {"cluster", "uncluster", "remove"}:
            db.execute(
                "DELETE FROM clusters WHERE workspace=? AND NOT EXISTS "
                "(SELECT 1 FROM items WHERE items.cluster_id=clusters.id)",
                (workspace,),
            )
        return {"revision": revision + 1}

    @staticmethod
    def import_items(db, workspace, data):
        entries = data.get("items")
        require(
            type(data.get("format")) is int
            and data["format"] == 1
            and isinstance(entries, list)
            and len(entries) <= 500,
            "Invalid Picarr workspace export.",
        )
        for entry in entries:
            require(isinstance(entry, dict), "Invalid item.")
            file_id = ids([entry.get("file")])[0]
            row = db.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
            require(row is not None, "Export references a file outside this index.")
            cluster, assignment = entry.get("cluster"), entry.get("assignment")
            require(
                cluster is None or isinstance(cluster, str) and len(cluster) <= 100,
                "Invalid cluster.",
            )
            require(
                assignment is None
                or isinstance(assignment, str)
                and MBID.fullmatch(assignment),
                "Invalid assignment.",
            )
            cluster_id = Store.import_cluster(db, workspace, cluster)
            db.execute(
                "INSERT OR IGNORE INTO items(workspace,file,selected,cluster,assignment,cluster_id) VALUES (?,?,?,?,?,?)",
                (
                    workspace,
                    file_id,
                    int(bool(entry.get("selected"))),
                    cluster,
                    assignment,
                    cluster_id,
                ),
            )
