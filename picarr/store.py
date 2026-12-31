# SPDX-License-Identifier: GPL-2.0-or-later
import contextlib
import json
import sqlite3
import time
import unicodedata
import uuid


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def uid():
    return uuid.uuid4().hex


from .japanese_search import matches as search_matches


def normalize(value):
    return unicodedata.normalize("NFKC", value).casefold()


def tags_writable(path):
    return not path.lower().endswith((".mid", ".kar"))


SCHEMA = """
CREATE TABLE roots(id TEXT PRIMARY KEY, label TEXT NOT NULL, state TEXT DEFAULT 'unknown',
    scanned REAL, identity TEXT);
CREATE TABLE files(
    id TEXT PRIMARY KEY, root TEXT NOT NULL REFERENCES roots, path TEXT NOT NULL,
    stamp TEXT, generation TEXT, state TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
    tags TEXT NOT NULL DEFAULT '{}', art TEXT, duration INTEGER, title TEXT NOT NULL DEFAULT '',
    artist TEXT NOT NULL DEFAULT '', album TEXT NOT NULL DEFAULT '', albumartist TEXT NOT NULL DEFAULT '',
    group_id TEXT, search TEXT NOT NULL DEFAULT '', matched INTEGER NOT NULL DEFAULT 0,
    edit_revision INTEGER NOT NULL DEFAULT 0, patch TEXT, base INTEGER,
    UNIQUE(root,path)
);
CREATE INDEX files_root_generation ON files(root,generation);
CREATE INDEX files_group ON files(group_id,id);
CREATE TABLE albums(id TEXT PRIMARY KEY, title TEXT NOT NULL, artist TEXT NOT NULL,
    search TEXT NOT NULL, count INTEGER NOT NULL, art TEXT);
CREATE TABLE workspaces(id TEXT PRIMARY KEY, name TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0);
INSERT INTO workspaces(id,name) VALUES ('default','Workspace');
CREATE TABLE items(workspace TEXT REFERENCES workspaces, file TEXT REFERENCES files,
    selected INTEGER NOT NULL DEFAULT 1, cluster TEXT, assignment TEXT,
    PRIMARY KEY(workspace,file));
CREATE TABLE jobs(id TEXT PRIMARY KEY, kind TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
    payload TEXT NOT NULL, progress TEXT NOT NULL DEFAULT '{}', error TEXT, cancel INTEGER DEFAULT 0,
    created REAL NOT NULL, updated REAL NOT NULL);
CREATE INDEX jobs_state_created ON jobs(state,created);
CREATE TABLE job_items(job TEXT REFERENCES jobs, file TEXT NOT NULL, state TEXT NOT NULL,
    error TEXT, PRIMARY KEY(job,file));
CREATE TABLE plans(id TEXT PRIMARY KEY, created REAL NOT NULL, changes TEXT NOT NULL,
    job TEXT REFERENCES jobs, idem TEXT UNIQUE);
CREATE TABLE journal(job TEXT REFERENCES jobs, file TEXT REFERENCES files, state TEXT NOT NULL,
    before TEXT NOT NULL, change TEXT NOT NULL, temporary TEXT, prepared TEXT,
    PRIMARY KEY(job,file));
CREATE INDEX journal_state ON journal(state);
CREATE TABLE provider_cache(key TEXT PRIMARY KEY, body TEXT NOT NULL, expires REAL NOT NULL);
PRAGMA user_version=1;
"""


# Additive objects that older releases ignore, so they need no schema version.
EXTRAS = """
CREATE TABLE IF NOT EXISTS search_readings(search TEXT PRIMARY KEY, readings TEXT NOT NULL)
    WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS job_items_file ON job_items(file);
CREATE INDEX IF NOT EXISTS files_same_track ON files(artist,title,album);
CREATE INDEX IF NOT EXISTS files_title_sort ON files(picarr_normalize(title),id);
CREATE INDEX IF NOT EXISTS files_artist_sort ON files(picarr_normalize(artist),id);
"""


class Problem(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


class Store:
    def __init__(self, path):
        self.path = path
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                db.executescript("BEGIN IMMEDIATE;" + SCHEMA + "COMMIT;")
                version = 1
            if version == 1:
                db.executescript(
                    "BEGIN IMMEDIATE; ALTER TABLE files ADD COLUMN art_patch TEXT; "
                    "PRAGMA user_version=2; COMMIT;"
                )
                version = 2
            if version == 2:
                db.executescript("""
                    BEGIN IMMEDIATE;
                    CREATE INDEX albums_title_sort ON albums(picarr_normalize(title), id);
                    CREATE INDEX albums_artist_sort ON albums(picarr_normalize(artist), id);
                    CREATE INDEX files_artist_browse ON files(artist, id);
                    PRAGMA user_version=3;
                    COMMIT;
                """)
                version = 3
            if version == 3:
                db.executescript(
                    "BEGIN IMMEDIATE; ALTER TABLE items ADD COLUMN native_location TEXT; "
                    "PRAGMA user_version=4; COMMIT;"
                )
                version = 4
            if version == 4:
                db.executescript("""
                    BEGIN IMMEDIATE;
                    CREATE TABLE scripts(name TEXT PRIMARY KEY, source TEXT NOT NULL, move INTEGER NOT NULL);
                    PRAGMA user_version=5;
                    COMMIT;
                """)
                version = 5
            if version == 5:
                db.executescript(
                    "BEGIN IMMEDIATE; ALTER TABLE roots ADD COLUMN scan_paused INTEGER NOT NULL DEFAULT 0; "
                    "PRAGMA user_version=6; COMMIT;"
                )
                version = 6
            if version == 6:
                db.executescript(
                    "BEGIN IMMEDIATE; CREATE INDEX jobs_history ON jobs(created DESC,id DESC); "
                    "PRAGMA user_version=7; COMMIT;"
                )
                version = 7
            if version == 7:
                db.executescript(
                    "BEGIN IMMEDIATE; ALTER TABLE files ADD COLUMN embedded_artwork TEXT; "
                    "PRAGMA user_version=8; COMMIT;"
                )
                version = 8
            if version == 8:
                db.executescript("""
                    BEGIN IMMEDIATE;
                    ALTER TABLE files ADD COLUMN protected_tags TEXT NOT NULL DEFAULT '[]';
                    ALTER TABLE files ADD COLUMN local_only INTEGER NOT NULL DEFAULT 0;
                    PRAGMA user_version=9;
                    COMMIT;
                """)
                version = 9
            if version == 9:
                db.executescript("""
                    BEGIN IMMEDIATE;
                    CREATE TABLE clusters(
                        id TEXT PRIMARY KEY, workspace TEXT NOT NULL REFERENCES workspaces(id),
                        title TEXT NOT NULL, artist TEXT NOT NULL DEFAULT ''
                    );
                    ALTER TABLE items ADD COLUMN cluster_id TEXT REFERENCES clusters(id);
                    CREATE INDEX clusters_workspace ON clusters(workspace,id);
                    CREATE INDEX items_cluster ON items(cluster_id);
                    INSERT INTO clusters(id,workspace,title)
                        SELECT lower(hex(randomblob(16))),workspace,cluster FROM items
                        WHERE cluster IS NOT NULL GROUP BY workspace,cluster;
                    UPDATE items SET cluster_id=(SELECT id FROM clusters
                        WHERE clusters.workspace=items.workspace AND clusters.title=items.cluster)
                        WHERE cluster IS NOT NULL;
                    PRAGMA user_version=10;
                    COMMIT;
                """)
                version = 10
            if version == 10:
                from .albums import migrate_album_index

                db.executescript("""
                    BEGIN IMMEDIATE;
                    CREATE TABLE album_keys(identity TEXT PRIMARY KEY, album TEXT NOT NULL);
                    CREATE TABLE album_workspace(
                        workspace TEXT NOT NULL REFERENCES workspaces(id),
                        album TEXT NOT NULL, selected INTEGER NOT NULL DEFAULT 1,
                        PRIMARY KEY(workspace,album)
                    );
                    CREATE TABLE album_proposals(
                        workspace TEXT NOT NULL REFERENCES workspaces(id),
                        album TEXT NOT NULL, job TEXT NOT NULL REFERENCES jobs(id),
                        state TEXT NOT NULL, data TEXT NOT NULL,
                        PRIMARY KEY(workspace,album)
                    );
                    CREATE TABLE album_preferences(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    CREATE TABLE album_policy(album TEXT PRIMARY KEY, local_only INTEGER NOT NULL DEFAULT 0);
                """)
                migrate_album_index(db)
                db.execute("PRAGMA user_version=11")
                version = 11
            if version == 11:
                db.executescript("""
                    BEGIN IMMEDIATE;
                    CREATE TABLE album_audits(
                        workspace TEXT NOT NULL REFERENCES workspaces(id),
                        album TEXT NOT NULL,
                        data TEXT NOT NULL,
                        PRIMARY KEY(workspace,album)
                    );
                    PRAGMA user_version=12;
                    COMMIT;
                """)
            elif version != 12:
                raise RuntimeError(f"Unsupported index schema {version}")
        with self.connect() as db:
            db.executescript(EXTRAS)
        # Closing the last WAL connection forces a checkpoint. Keep one open so
        # the short-lived connections below stay cheap.
        self._keeper = sqlite3.connect(path, check_same_thread=False)
        self._keeper.execute("PRAGMA user_version").fetchone()

    def close(self):
        self._keeper.close()

    @contextlib.contextmanager
    def connect(self, write=False):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.create_function("picarr_normalize", 1, normalize, deterministic=True)
        db.create_function(
            "picarr_search_matches", -1, search_matches, deterministic=True
        )
        db.create_function(
            "picarr_folder",
            1,
            lambda path: path.rpartition("/")[0] or ".",
            deterministic=True,
        )
        db.execute("PRAGMA foreign_keys=ON")
        with contextlib.closing(db), db:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def import_cluster(db, workspace, title):
        if not title:
            return None
        row = db.execute(
            "SELECT id FROM clusters WHERE workspace=? AND title=?",
            (workspace, title),
        ).fetchone()
        if row:
            return row["id"]
        cluster_id = uid()
        db.execute(
            "INSERT INTO clusters(id,workspace,title) VALUES (?,?,?)",
            (cluster_id, workspace, title),
        )
        return cluster_id

    @staticmethod
    def enqueue(db, kind, payload):
        if (
            db.execute(
                "SELECT COUNT(*) FROM jobs WHERE state IN ('queued','running')"
            ).fetchone()[0]
            >= 32
        ):
            raise Problem(429, "queue_full", "The operation queue is full.")
        now = time.time()
        job = uid()
        db.execute(
            "INSERT INTO jobs(id,kind,payload,created,updated) VALUES (?,?,?,?,?)",
            (job, kind, dump(payload), now, now),
        )
        return job

    @staticmethod
    def file(db, file_id):
        row = db.execute(
            "SELECT files.*,roots.state AS root_state,roots.identity AS root_identity FROM files JOIN roots "
            "ON roots.id=files.root WHERE files.id=?",
            (file_id,),
        ).fetchone()
        if row is None:
            raise Problem(404, "missing_file", "Indexed file not found.")
        return dict(row)

    @staticmethod
    def edit(
        db,
        row,
        patch,
        revision,
        edit_revision,
        discard=False,
        artwork=None,
        *,
        rebase=False,
    ):
        locked = sorted(set(patch) & set(json.loads(row["protected_tags"])))
        if locked:
            raise Problem(
                409,
                "protected_tags",
                "Unlock protected tags first: " + ", ".join(locked),
            )
        if (patch or artwork) and not tags_writable(row["path"]):
            raise Problem(
                409,
                "read_only_format",
                "Picard can read this format but cannot write its tags.",
            )
        if (revision, edit_revision) != (row["revision"], row["edit_revision"]):
            raise Problem(409, "stale_revision", "Reload this file before editing.")
        if db.execute(
            "SELECT 1 FROM journal WHERE file=? AND state IN ('intent','prepared','uncertain')",
            (row["id"],),
        ).fetchone():
            raise Problem(
                409, "write_pending", "Resolve the outstanding write before editing."
            )
        stale = (row["patch"] or row["art_patch"]) and row["base"] != row["revision"]
        if rebase and (
            not stale
            or row["state"] != "available"
            or row["root_state"] in {"disabled", "offline"}
        ):
            raise Problem(
                409,
                "cannot_rebase",
                "Rebase requires an available file and a stale draft.",
            )
        art_patch = artwork or row["art_patch"]
        if discard:
            art_patch = None
            base = None
            pending = None
        else:
            if stale and not rebase:
                raise Problem(
                    409,
                    "external_change",
                    "Review the current tags and rebase or discard the old draft first.",
                )
            pending = json.loads(row["patch"] or "{}")
            pending.update(patch)
            observed = json.loads(row["tags"])
            pending = {
                key: value
                for key, value in pending.items()
                if observed.get(key) != value
            }
            base = row["revision"] if pending or art_patch else None
        db.execute(
            "UPDATE files SET patch=?, art_patch=?, base=?, edit_revision=edit_revision+1 WHERE id=?",
            (dump(pending) if pending else None, art_patch, base, row["id"]),
        )
