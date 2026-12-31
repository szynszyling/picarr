# SPDX-License-Identifier: GPL-2.0-or-later
import base64
import contextlib
import errno
import json
import logging
import os
import re
import time
from pathlib import Path

from . import picard_options, sidecars, trash
from .albums import (
    album_identity,
    indexed_album_key,
    reconcile_exact_proposals,
    reconcile_verified_editions,
    refresh_album,
)
from .japanese_search import stored_readings
from .media import (
    DIR,
    directory,
    image_identity,
    opened,
    rename_exclusive,
    safe_relative,
    stamp,
)
from .providers import Providers
from .store import Problem, dump, normalize, uid

LOGGER = logging.getLogger(__name__)


class Cancelled(Exception):
    pass


def printable(path):
    return os.fsencode(path).decode("utf-8", "backslashreplace")


def ignore_filter():
    """Picard's "ignored files" options as a test on (name, relative path)."""
    from picard.config import get_config

    setting = get_config().setting
    hidden = setting["ignore_hidden_files"]
    pattern = setting["ignore_regex"]
    matcher = re.compile(pattern) if pattern else None
    return lambda name, path: (
        (hidden and name.startswith(".")) or bool(matcher and matcher.search(path))
    )


def enumerate_audio(fd, extensions, skipped, prefix="", ignored=None):
    """Yield audio files, collecting (code, path) for entries that cannot be indexed."""
    with os.scandir(fd) as entries:
        for entry in entries:
            path = prefix + entry.name
            if path == trash.TRASH:
                continue
            if ignored and ignored(entry.name, path):
                continue
            try:
                entry.name.encode("utf-8")
            except UnicodeEncodeError:
                if entry.is_dir(follow_symlinks=False) or (
                    Path(entry.name).suffix.lower() in extensions
                ):
                    skipped.append(("invalid_filename", path))
                continue
            if entry.is_dir(follow_symlinks=False):
                try:
                    child = os.open(entry.name, DIR, dir_fd=fd)
                except PermissionError:
                    skipped.append(("folder_permission", path + "/"))
                    continue
                try:
                    yield from enumerate_audio(
                        child, extensions, skipped, path + "/", ignored
                    )
                finally:
                    os.close(child)
            elif (
                entry.is_file(follow_symlinks=False)
                and Path(entry.name).suffix.lower() in extensions
            ):
                yield fd, entry.name, path


class Worker:
    def __init__(self, store, media, roots, stopped):
        self.store = store
        self.media = media
        self.roots = roots
        self.stopped = stopped
        self.providers = Providers(self)
        self.readings_cursor = ("files", 0)
        from picard.config import get_config

        naming = get_config().setting
        with store.connect(write=True) as db:
            db.executemany(
                "INSERT OR IGNORE INTO album_preferences VALUES (?,?)",
                [
                    (name, dump(bool(naming[key])))
                    for name, key in (
                        ("windows_names", "windows_compatibility"),
                        ("ascii_names", "ascii_filenames"),
                    )
                ],
            )
            db.execute(
                "UPDATE jobs SET state='interrupted',updated=? WHERE state='running'",
                (time.time(),),
            )
            db.execute(
                "UPDATE album_proposals SET state='attention',data=? WHERE state='queued' "
                "AND job IN (SELECT id FROM jobs WHERE state='interrupted')",
                (dump({"reasons": ["Lookup was interrupted. Retry this album."]}),),
            )
            db.execute("UPDATE roots SET state='disabled' WHERE state != 'disabled'")
            for root, (label, _) in roots.items():
                db.execute(
                    "INSERT INTO roots(id,label) VALUES (?,?) ON CONFLICT(id) DO UPDATE "
                    "SET label=excluded.label,state='unknown'",
                    (root, label),
                )
            reconcile_verified_editions(db)
            reconcile_exact_proposals(db)

    def checkpoint(self, job, progress=None):
        self.media.tagger.processEvents()
        with self.store.connect(write=progress is not None) as db:
            if progress is not None:
                db.execute(
                    "UPDATE jobs SET progress=?,updated=? WHERE id=?",
                    (dump(progress), time.time(), job),
                )
            if (
                self.stopped.is_set()
                or db.execute("SELECT cancel FROM jobs WHERE id=?", (job,)).fetchone()[
                    0
                ]
            ):
                raise Cancelled

    def step(self):
        with self.store.connect() as db:
            picard_options.apply(db)
            row = db.execute(
                "SELECT * FROM jobs WHERE state='queued' ORDER BY created LIMIT 1"
            ).fetchone()
        if row is None:
            return self.index_readings()
        self.readings_cursor = ("files", 0)
        with self.store.connect(write=True) as db:
            if not db.execute(
                "UPDATE jobs SET state='running',updated=? WHERE id=? AND state='queued'",
                (time.time(), row["id"]),
            ).rowcount:
                return True
        state, error = "done", None
        try:
            owner = (
                self.providers
                if row["kind"]
                in {
                    "matches",
                    "scripts",
                    "naming",
                    "cover_search",
                    "album_lookup",
                    "album_operation",
                }
                else self
            )
            state = (
                getattr(owner, row["kind"])(row["id"], json.loads(row["payload"]))
                or "done"
            )
        except Cancelled:
            state = "interrupted" if self.stopped.is_set() else "cancelled"
        except Exception as exc:
            LOGGER.exception("Job %s failed", row["id"])
            state, error = (
                "failed",
                str(exc)
                if isinstance(exc, ValueError)
                else "Operation failed. See service logs.",
            )
        with self.store.connect(write=True) as db:
            db.execute(
                "UPDATE jobs SET state=?,error=?,updated=? WHERE id=?",
                (state, error, time.time(), row["id"]),
            )
            if row["kind"] == "album_lookup":
                db.execute(
                    "UPDATE album_proposals SET state='attention',data=? WHERE job=? AND state='queued'",
                    (
                        dump(
                            {
                                "reasons": [
                                    error or "Lookup did not finish. Retry this album."
                                ]
                            }
                        ),
                        row["id"],
                    ),
                )
        return True

    def index_readings(self, limit=100):
        """Precompute a batch of search readings while the queue is idle."""
        if self.readings_cursor is None:
            return False
        table, after = self.readings_cursor
        with self.store.connect() as db:
            batch = db.execute(
                f"SELECT rowid,search,EXISTS (SELECT 1 FROM search_readings AS saved "
                f"WHERE saved.search={table}.search) AS saved "
                f"FROM {table} WHERE rowid>? ORDER BY rowid LIMIT ?",
                (after, limit),
            ).fetchall()
        rows = [
            (row["search"], stored_readings(row["search"]))
            for row in batch
            if not row["saved"]
        ]
        if rows:
            with self.store.connect(write=True) as db:
                db.executemany(
                    "INSERT OR IGNORE INTO search_readings VALUES (?,?)", rows
                )
        if batch:
            self.readings_cursor = (table, batch[-1]["rowid"])
        elif table == "files":
            self.readings_cursor = ("albums", 0)
        else:
            with self.store.connect(write=True) as db:
                db.execute(
                    "DELETE FROM search_readings WHERE search NOT IN "
                    "(SELECT search FROM files UNION SELECT search FROM albums)"
                )
            self.readings_cursor = None
        return True

    def observe(
        self, db, row, file_stamp, metadata, generation=None, *, keep_album=False
    ):
        tags, art = self.media.snapshot(metadata)
        values = [
            tags.get(key, [""])[0]
            for key in ("title", "artist", "album", "albumartist")
        ]
        key = indexed_album_key(db, row["root"], row["path"], tags)
        if keep_album and row["group_id"]:
            group = row["group_id"]
            if key:
                db.execute(
                    "INSERT OR IGNORE INTO album_keys VALUES (?,?)", (key, group)
                )
        else:
            group = album_identity(db, key)
        db.execute(
            """UPDATE files SET stamp=?,generation=COALESCE(?,generation), state='available',
                   revision=revision+?, tags=?,art=?,embedded_artwork=?,duration=?,title=?,artist=?,album=?,albumartist=?,
                   group_id=?,search=?,matched=? WHERE id=?""",
            (
                file_stamp,
                generation,
                int(row["stamp"] != file_stamp or json.loads(row["tags"]) != tags),
                dump(tags),
                art,
                dump(
                    [
                        {
                            "types": list(image.types),
                            "front": image.is_front_image(),
                            "mime": image.mimetype,
                            "description": image.comment,
                        }
                        for image in metadata.images
                    ]
                ),
                metadata.length,
                *values,
                group,
                normalize(" ".join([row["path"], *values])),
                int("musicbrainz_recordingid" in tags),
                row["id"],
            ),
        )
        return row["group_id"], group

    def scan(self, job, payload):
        progress = {"enumerated": 0, "read": 0, "skipped": 0, "failed": 0, "missing": 0}
        root_errors = []
        progress["root_errors"] = root_errors
        for root in payload["roots"]:
            self.checkpoint(job)
            if root not in self.roots:
                progress["failed"] += 1
                root_errors.append(
                    {
                        "root": root,
                        "code": "root_removed",
                        "message": "Restore the configured root before retrying.",
                    }
                )
                continue
            label, path = self.roots[root]
            generation = uid()
            try:
                with directory(path) as root_fd:
                    stat = os.fstat(root_fd)
                    identity = dump([stat.st_dev, stat.st_ino])
                    with self.store.connect() as db:
                        recovery = db.execute(
                            "SELECT 1 FROM journal JOIN files ON files.id=journal.file WHERE files.root=? "
                            "AND journal.state IN ('intent','prepared','uncertain') "
                            "AND json_extract(journal.change,'$.destination') IS NOT NULL",
                            (root,),
                        ).fetchone()
                        if recovery:
                            progress["failed"] += 1
                            root_errors.append(
                                {
                                    "root": label,
                                    "code": "rename_recovery_required",
                                    "message": "Reconcile the interrupted rename before scanning.",
                                }
                            )
                            continue
                        previous = db.execute(
                            "SELECT identity FROM roots WHERE id=?", (root,)
                        ).fetchone()[0]
                    if previous and previous != identity:
                        raise ValueError(
                            f"{label} points to a different directory or mount."
                        )
                    with self.store.connect() as db:
                        known = {}
                        if not payload["force"]:
                            known = {
                                row["path"]: (row["id"], row["stamp"])
                                for row in db.execute(
                                    "SELECT id,path,stamp FROM files "
                                    "WHERE root=? AND state='available'",
                                    (root,),
                                )
                            }
                    skipped = []
                    unchanged = []
                    for parent, name, relative in enumerate_audio(
                        root_fd,
                        self.media.extensions,
                        skipped,
                        ignored=ignore_filter(),
                    ):
                        if self.stopped.is_set():
                            raise Cancelled
                        progress["enumerated"] += 1
                        row = known.get(relative)
                        if row and self.unchanged(parent, name, row[1]):
                            unchanged.append((generation, row[0]))
                            progress["skipped"] += 1
                        else:
                            self.scan_file(
                                job,
                                root,
                                parent,
                                name,
                                relative,
                                generation,
                                payload["force"],
                                progress,
                            )
                        if progress["enumerated"] % 20 == 0:
                            self.mark_seen(unchanged)
                            self.checkpoint(job, progress)
                    self.mark_seen(unchanged)
                    for code, relative in skipped:
                        progress["failed"] += 1
                        if len(root_errors) < 100:
                            reason = (
                                "Check read permissions on this folder"
                                if code == "folder_permission"
                                else "Rename this entry to valid UTF-8"
                            )
                            root_errors.append(
                                {
                                    "root": label,
                                    "code": code,
                                    "message": f"{reason}: {printable(relative)}",
                                }
                            )
                    self.checkpoint(job, progress)
                    with directory(path) as current:
                        current_info = os.fstat(current)
                        if (current_info.st_dev, current_info.st_ino) != (
                            stat.st_dev,
                            stat.st_ino,
                        ):
                            raise ValueError(f"{label} changed during enumeration.")
                    with self.store.connect(write=True) as db:
                        # Files in an unreadable folder are unknown, not missing.
                        for code, prefix in skipped:
                            if code == "folder_permission":
                                db.execute(
                                    "UPDATE files SET generation=? "
                                    "WHERE root=? AND substr(path,1,?)=?",
                                    (generation, root, len(prefix), prefix),
                                )
                        condition = (
                            "root=? AND generation IS NOT ? AND state!='missing'"
                        )
                        groups = db.execute(
                            f"SELECT DISTINCT group_id FROM files WHERE {condition}",
                            (root, generation),
                        ).fetchall()
                        progress["missing"] += db.execute(
                            f"UPDATE files SET state='missing' WHERE {condition}",
                            (root, generation),
                        ).rowcount
                        for group in groups:
                            refresh_album(db, group[0])
                        db.execute(
                            "UPDATE roots SET state='available',scanned=?,identity=? WHERE id=?",
                            (time.time(), identity, root),
                        )
            except (OSError, ValueError) as exc:
                LOGGER.warning("Root %s unavailable: %s", root, exc)
                progress["failed"] += 1
                if isinstance(exc, ValueError):
                    code, reason = (
                        "root_changed",
                        "Check that the original directory or mount is still present.",
                    )
                elif isinstance(exc, PermissionError):
                    code, reason = (
                        "root_permission",
                        "Check read and directory traversal permissions.",
                    )
                else:
                    code, reason = (
                        "root_unavailable",
                        "Check the configured directory and whether its mount is connected.",
                    )
                root_errors.append({"root": label, "code": code, "message": reason})
                with self.store.connect(write=True) as db:
                    db.execute("UPDATE roots SET state='offline' WHERE id=?", (root,))
        if not root_errors:
            progress.pop("root_errors")
        self.checkpoint(job, progress)
        return "partial" if progress["failed"] else "done"

    @staticmethod
    def unchanged(parent, name, known_stamp):
        try:
            with opened(parent, name) as (_, info):
                return stamp(info) == known_stamp
        except (OSError, ValueError):
            return False  # scan_file reports the failure

    def mark_seen(self, unchanged):
        if unchanged:
            with self.store.connect(write=True) as db:
                db.executemany("UPDATE files SET generation=? WHERE id=?", unchanged)
            unchanged.clear()

    def scan_file(self, job, root, parent, name, relative, generation, force, progress):
        with self.store.connect() as db:
            row = db.execute(
                "SELECT * FROM files WHERE root=? AND path=?", (root, relative)
            ).fetchone()
        file_id = row["id"] if row else uid()
        metadata = None
        try:
            with opened(parent, name) as (fd, info):
                current = stamp(info)
                if (
                    force
                    or not row
                    or row["stamp"] != current
                    or row["state"] == "error"
                ):
                    _, metadata = self.media.load(fd, name)
                    if stamp(os.fstat(fd)) != current:
                        raise ValueError("File changed during read")
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning(
                "Indexed file %s could not be read: %s", file_id, type(exc).__name__
            )
            progress["failed"] += 1
            state = "error"
        else:
            state = "available"
            progress["read" if metadata is not None else "skipped"] += 1
        with self.store.connect(write=True) as db:
            db.execute(
                "INSERT INTO files(id,root,path,generation,state,search) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(root,path) DO UPDATE SET generation=excluded.generation,state=excluded.state",
                (file_id, root, relative, generation, state, normalize(relative)),
            )
            if state == "error":
                db.execute(
                    "INSERT INTO job_items(job,file,state,error) VALUES (?,?,?,?)",
                    (
                        job,
                        file_id,
                        "failed",
                        "Audio tags could not be read. Check the file and rescan.",
                    ),
                )
            if metadata is not None and state == "available":
                groups = self.observe(
                    db,
                    dict(row) if row else self.store.file(db, file_id),
                    current,
                    metadata,
                )
            else:
                groups = (row["group_id"],) if row and row["state"] == "missing" else ()
            for group in set(groups):
                refresh_album(db, group)

    def commit(self, job, payload):
        progress = {"written": 0, "failed": 0}
        for change in payload["changes"]:
            self.checkpoint(job, progress)
            file_id = change["id"]
            try:
                if change.get("destination"):
                    self.move_file(job, change)
                else:
                    self.write_file(job, change)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Write %s/%s failed: %s", job, file_id, exc)
                progress["failed"] += 1
                error = (
                    str(exc)
                    if isinstance(exc, (ValueError, PermissionError))
                    else "File I/O failed."
                )
                if isinstance(exc, OSError) and exc.errno in {
                    errno.ENOSPC,
                    errno.EDQUOT,
                }:
                    error = "Not enough disk space or quota for a verified replacement."
                elif isinstance(exc, OSError) and exc.errno == errno.EROFS:
                    error = "The music folder is read-only. Nothing was changed."
                with self.store.connect(write=True) as db:
                    db.execute(
                        "INSERT OR REPLACE INTO job_items VALUES (?,?,?,?)",
                        (job, file_id, "failed", error),
                    )
            else:
                progress["written"] += 1
        self.checkpoint(job, progress)
        return "partial" if progress["failed"] else "done"

    def artwork(self, job, payload):
        encoded = payload["data"]
        try:
            upload = base64.b64decode(encoded, validate=True)
        except ValueError:
            raise ValueError("Artwork upload is malformed.") from None
        digest = self.media.save_upload(upload)
        with self.store.connect(write=True) as db:
            row = self.store.file(db, payload["id"])
            try:
                self.store.edit(
                    db,
                    row,
                    {},
                    payload["revision"],
                    payload["edit_revision"],
                    artwork=digest,
                )
            except Problem as exc:
                raise ValueError(str(exc)) from None
        self.checkpoint(job, {"artwork": digest})

    def check_move(self, row, destination):
        if (
            row["patch"]
            or row["art_patch"]
            or row["state"] != "available"
            or row["root_state"] in {"disabled", "offline"}
        ):
            raise ValueError(
                "Resolve pending tags and ensure the source is available before renaming."
            )
        source = Path(row["path"])
        if source.suffix != destination.suffix:
            raise ValueError("Changing the audio extension is unsupported.")
        root = self.roots[row["root"]][1]
        with (
            directory(root, source.parts[:-1], row["root_identity"]) as parent,
            opened(parent, source.name) as (_, info),
        ):
            if (
                stamp(info) != row["stamp"]
                or info.st_nlink != 1
                or info.st_uid != os.geteuid()
            ):
                raise ValueError("File changed or has unsafe ownership or hardlinks.")
            if not os.access(".", os.W_OK | os.X_OK, dir_fd=parent):
                raise ValueError("The source directory is not writable.")
        target_parts = destination.parts[:-1]
        missing = []
        for depth in range(len(target_parts), -1, -1):
            try:
                with directory(
                    root, target_parts[:depth], row["root_identity"]
                ) as parent:
                    if info.st_dev != os.fstat(parent).st_dev:
                        raise ValueError("Cross-filesystem moves are unsupported.")
                    if not os.access(".", os.W_OK | os.X_OK, dir_fd=parent):
                        raise ValueError("The destination directory is not writable.")
                    if depth == len(target_parts):
                        with contextlib.suppress(FileNotFoundError):
                            os.stat(
                                destination.name, dir_fd=parent, follow_symlinks=False
                            )
                            raise ValueError("Destination already exists.")
                break
            except FileNotFoundError:
                if depth == 0:
                    raise
                missing.insert(0, Path(*target_parts[:depth]).as_posix())
        with self.store.connect() as db:
            if db.execute(
                "SELECT 1 FROM files WHERE root=? AND path=?",
                (row["root"], str(destination)),
            ).fetchone():
                raise ValueError("Destination belongs to another indexed file.")
        return missing

    def move_file(self, job, change):
        destination = safe_relative(change["destination"])
        with self.store.connect(write=True) as db:
            row = self.store.file(db, change["id"])
            if (row["revision"], row["edit_revision"]) != (
                change["revision"],
                change["edit_revision"],
            ):
                raise ValueError("File changed after the naming preview.")
            if db.execute(
                "SELECT 1 FROM journal WHERE file=? AND state IN ('intent','prepared','uncertain')",
                (row["id"],),
            ).fetchone():
                raise ValueError("A prior write requires reconciliation.")
            db.execute(
                "INSERT INTO journal(job,file,state,before,change,prepared) VALUES (?,?,?,?,?,?)",
                (job, row["id"], "intent", dump(row), dump(change), row["stamp"]),
            )
        moved = False
        source = Path(row["path"])
        root = self.roots[row["root"]][1]
        try:
            missing = self.check_move(row, destination)
            if not set(missing).issubset(change.get("directories", [])):
                raise ValueError(
                    "Destination folders changed after review. Preview naming again."
                )
            with (
                directory(root, source.parts[:-1], row["root_identity"]) as parent,
                directory(
                    root, destination.parts[:-1], row["root_identity"], create=missing
                ) as target,
                opened(parent, source.name) as (fd, info),
            ):
                if stamp(info) != row["stamp"]:
                    raise ValueError("File changed after the naming preview.")
                try:
                    rename_exclusive(parent, source.name, target, destination.name)
                except OSError as exc:
                    if exc.errno == errno.EEXIST:
                        raise ValueError("Destination already exists.") from exc
                    raise
                moved = True
                os.fsync(parent)
                os.fsync(target)
                with opened(target, destination.name) as (_, found):
                    if (found.st_dev, found.st_ino) != (info.st_dev, info.st_ino):
                        raise ValueError("Destination identity changed during rename.")
                _, metadata = self.media.load(fd, destination.name)
                self.finalize(job, row, stamp(found), metadata, destination)
            try:
                sidecars.after_move(
                    root,
                    row["root_identity"],
                    source,
                    destination,
                    self.media.extensions,
                )
            except OSError:
                LOGGER.warning("Additional files were not moved", exc_info=True)
        except Exception:
            with self.store.connect(write=True) as db:
                db.execute(
                    "UPDATE journal SET state=? WHERE job=? AND file=?",
                    ("uncertain" if moved else "failed", job, row["id"]),
                )
            raise

    def reconcile_move(self, entry, row, destination):
        source = Path(row["path"])
        root = self.roots[row["root"]][1]
        with directory(root, source.parts[:-1], row["root_identity"]) as parent:
            try:
                with opened(parent, source.name) as (_, info):
                    if stamp(info) != row["stamp"]:
                        raise ValueError("Rename source changed.")
            except FileNotFoundError:
                pass
            else:
                with self.store.connect(write=True) as db:
                    db.execute(
                        "UPDATE journal SET state='aborted' WHERE job=? AND file=?",
                        (entry["job"], row["id"]),
                    )
                return
        with (
            directory(root, destination.parts[:-1], row["root_identity"]) as parent,
            opened(parent, destination.name) as (fd, info),
        ):
            current = stamp(info)
            if json.loads(current)[:4] != json.loads(row["stamp"])[:4]:
                raise ValueError("Rename destination identity changed.")
            _, metadata = self.media.load(fd, destination.name)
            self.finalize(entry["job"], row, current, metadata, destination)

    def write_file(self, job, change):
        from picard.config import get_config

        if not get_config().setting["enable_tag_saving"]:
            raise ValueError(
                "Writing tags is turned off in Preferences. Nothing was changed."
            )
        file_id = change["id"]
        temporary = ".picarr-" + uid()
        with self.store.connect(write=True) as db:
            row = self.store.file(db, file_id)
            if (row["revision"], row["edit_revision"]) != (
                change["revision"],
                change["edit_revision"],
            ):
                raise ValueError("File or draft changed after review.")
            if (
                (not change.get("rollback") and row["base"] != row["revision"])
                or row["state"] != "available"
                or row["root_state"] in {"disabled", "offline"}
            ):
                raise ValueError(
                    "File is unavailable or changed externally. Scan and review again."
                )
            if db.execute(
                "SELECT 1 FROM journal WHERE file=? AND state IN ('intent','prepared','uncertain')",
                (file_id,),
            ).fetchone():
                raise ValueError("A prior write requires reconciliation.")
            db.execute(
                "INSERT INTO journal(job,file,state,before,change,temporary) VALUES (?,?,?,?,?,?)",
                (job, file_id, "intent", dump(row), dump(change), temporary),
            )
        parts = Path(row["path"]).parts
        replaced = False
        try:
            with (
                directory(
                    self.roots[row["root"]][1], parts[:-1], row["root_identity"]
                ) as parent,
                opened(parent, parts[-1]) as (fd, info),
            ):
                if stamp(info) != row["stamp"]:
                    raise ValueError("File changed on disk after indexing.")
                try:
                    prepared, metadata, images = self.media.prepare(
                        fd,
                        parent,
                        temporary,
                        parts[-1],
                        change["patch"],
                        change.get("artwork"),
                    )
                    with self.store.connect(write=True) as db:
                        db.execute(
                            "UPDATE journal SET state='prepared',prepared=?,change=? WHERE job=? AND file=?",
                            (
                                prepared,
                                dump(change | {"images": image_identity(metadata)}),
                                job,
                                file_id,
                            ),
                        )
                    with opened(parent, parts[-1]) as (_, now):
                        if stamp(now) != row["stamp"]:
                            raise ValueError("File changed during preparation.")
                    os.replace(
                        temporary, parts[-1], src_dir_fd=parent, dst_dir_fd=parent
                    )
                    replaced = True
                    os.fsync(parent)
                    with opened(parent, parts[-1]) as (_, final):
                        final_stamp = stamp(final)
                        if json.loads(final_stamp)[:4] != json.loads(prepared)[:4]:
                            raise ValueError("File changed during replacement.")
                    self.finalize(job, row, final_stamp, metadata)
                    # Cover files follow the verified save. Failing to write one
                    # does not undo the tags.
                    try:
                        sidecars.write_covers(parent, images, metadata, info.st_mode)
                    except OSError:
                        LOGGER.warning("Cover file not written", exc_info=True)
                finally:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(temporary, dir_fd=parent)
        except Exception:
            with self.store.connect(write=True) as db:
                db.execute(
                    "UPDATE journal SET state=? WHERE job=? AND file=?",
                    ("uncertain" if replaced else "failed", job, file_id),
                )
            raise

    def finalize(self, job, row, final_stamp, metadata, destination=None):
        with self.store.connect(write=True) as db:
            if destination is not None:
                db.execute(
                    "UPDATE files SET path=? WHERE id=?", (str(destination), row["id"])
                )
                row = row | {"path": str(destination)}
            groups = self.observe(db, row, final_stamp, metadata, keep_album=True)
            for group in set(groups):
                refresh_album(db, group)
            db.execute(
                "UPDATE files SET patch=NULL,art_patch=NULL,base=NULL,edit_revision=edit_revision+1 WHERE id=?",
                (row["id"],),
            )
            db.execute(
                "UPDATE journal SET state='verified' WHERE job=? AND file=?",
                (job, row["id"]),
            )
            db.execute(
                "INSERT OR REPLACE INTO job_items VALUES (?,?,?,NULL)",
                (job, row["id"], "written"),
            )

    def trash(self, job, payload):
        """Move files to their root's trash folder and drop them from the index."""
        batch = time.strftime("%Y%m%d-%H%M%S-") + job[:8]
        progress = {"trashed": 0, "failed": 0}
        for file_id in payload["files"]:
            self.checkpoint(job, progress)
            try:
                with self.store.connect() as db:
                    row = self.store.file(db, file_id)
                    if db.execute(
                        "SELECT 1 FROM journal WHERE file=? AND state IN ('intent','prepared','uncertain')",
                        (file_id,),
                    ).fetchone():
                        raise ValueError("Reconcile the interrupted write first.")
                trash.move(
                    self.roots[row["root"]][1],
                    row["root_identity"],
                    row["path"],
                    batch,
                )
            except (OSError, ValueError, KeyError, Problem) as exc:
                progress["failed"] += 1
                reason = str(exc) if isinstance(exc, ValueError) else ""
                with self.store.connect(write=True) as db:
                    db.execute(
                        "INSERT OR REPLACE INTO job_items VALUES (?,?,?,?)",
                        (
                            job,
                            file_id,
                            "failed",
                            reason
                            or "The file could not be moved. Is the root writable?",
                        ),
                    )
                continue
            progress["trashed"] += 1
            with self.store.connect(write=True) as db:
                self.forget_file(db, row)
        self.checkpoint(job, progress)
        return "partial" if progress["failed"] else "done"

    def forget_file(self, db, row):
        db.execute(
            "UPDATE workspaces SET revision=revision+1 "
            "WHERE id IN (SELECT workspace FROM items WHERE file=?)",
            (row["id"],),
        )
        db.execute("DELETE FROM items WHERE file=?", (row["id"],))
        # Rows with history stay, so earlier writes can still be explained.
        if db.execute("SELECT 1 FROM journal WHERE file=?", (row["id"],)).fetchone():
            db.execute(
                "UPDATE files SET state='missing',patch=NULL,art_patch=NULL WHERE id=?",
                (row["id"],),
            )
        else:
            db.execute("DELETE FROM files WHERE id=?", (row["id"],))
        refresh_album(db, row["group_id"])

    def restore(self, job, payload):
        failed = 0
        for item in payload["items"]:
            self.checkpoint(job)
            try:
                with self.store.connect() as db:
                    identity = db.execute(
                        "SELECT identity FROM roots WHERE id=?", (item["root"],)
                    ).fetchone()[0]
                trash.restore(self.roots[item["root"]][1], identity, item["entry"])
            except (OSError, ValueError, KeyError, TypeError):
                failed += 1
        if failed == len(payload["items"]):
            raise ValueError(
                "Nothing could be restored. A file may already exist at the old path."
            )
        roots = sorted({item["root"] for item in payload["items"]} & set(self.roots))
        self.scan(job, {"roots": roots, "force": False})
        return "partial" if failed else "done"

    def reconcile(self, job, _payload):
        with self.store.connect() as db:
            entries = db.execute(
                "SELECT * FROM journal WHERE state IN ('intent','prepared','uncertain')"
            ).fetchall()
        failures = 0
        for entry in entries:
            self.checkpoint(job)
            row = json.loads(entry["before"])
            parts = Path(row["path"]).parts
            try:
                change = json.loads(entry["change"])
                if change.get("destination"):
                    self.reconcile_move(
                        entry, row, safe_relative(change["destination"])
                    )
                    continue
                with (
                    directory(
                        self.roots[row["root"]][1], parts[:-1], row["root_identity"]
                    ) as parent,
                    opened(parent, parts[-1]) as (fd, info),
                ):
                    current = stamp(info)
                    if current == row["stamp"]:
                        with contextlib.suppress(FileNotFoundError):
                            os.unlink(entry["temporary"], dir_fd=parent)
                        with self.store.connect(write=True) as db:
                            db.execute(
                                "UPDATE journal SET state='aborted' WHERE job=? AND file=?",
                                (entry["job"], row["id"]),
                            )
                    elif (
                        entry["prepared"]
                        and json.loads(current)[:4] == json.loads(entry["prepared"])[:4]
                    ):
                        _, metadata = self.media.load(fd, parts[-1])
                        expected = (
                            json.loads(row["tags"])
                            | json.loads(entry["change"])["patch"]
                        )
                        tags, _ = self.media.snapshot(metadata)
                        if tags != {
                            key: value
                            for key, value in expected.items()
                            if value is not None
                        }:
                            raise ValueError(
                                "Recovered tags differ from the write plan."
                            )
                        if (
                            "images" in change
                            and image_identity(metadata) != change["images"]
                        ):
                            raise ValueError(
                                "Recovered artwork differs from the write plan."
                            )
                        self.finalize(entry["job"], row, current, metadata)
                    else:
                        raise ValueError(
                            "File identity changed outside the reviewed write."
                        )
            except (OSError, KeyError, ValueError):
                failures += 1
                with self.store.connect(write=True) as db:
                    db.execute(
                        "INSERT OR REPLACE INTO job_items VALUES (?,?,?,?)",
                        (
                            job,
                            row["id"],
                            "uncertain",
                            "Cannot reconcile file identity. Original journal retained.",
                        ),
                    )
        return "partial" if failures else "done"
