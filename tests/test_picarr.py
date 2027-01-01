# SPDX-License-Identifier: GPL-2.0-or-later
import base64
import contextlib
import copy
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import pytest
from mutagen.flac import FLAC, Picture
from mutagen.id3 import ID3, TIT2

PROJECT = Path(__file__).resolve().parents[1]
FIXTURES = PROJECT / "picard" / "test" / "data"
TERMINAL = {"done", "partial", "failed", "cancelled", "interrupted"}


def eventually(function):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        result = function()
        if result:
            return result
        time.sleep(0.06)
    raise AssertionError("Timed out waiting for Picarr")


class Service:
    def __init__(self, path):
        self.home = path
        self.root = path / "music"
        self.root.mkdir()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.process = None

    def request(self, route, method="GET", body=None, status=200, origin=True):
        headers = {}
        if body is not None:
            headers = {"Content-Type": "application/json"}
            if origin:
                headers["X-Picarr-Request"] = "1"
        request = Request(
            f"http://127.0.0.1:{self.port}/api/v1/{route}",
            method=method,
            headers=headers,
            data=json.dumps(body).encode() if body is not None else None,
        )
        try:
            response = urlopen(request, timeout=3)
        except HTTPError as exc:
            response = exc
        with response:
            result = json.load(response)
            assert response.status == status, result
            return result

    def start(self, crash_after_replace=False, bootstrap=None):
        env = os.environ | {
            "PICARR_DATA": str(self.home / "state"),
            "PICARR_ROOTS": json.dumps({"test": str(self.root)}),
            "PYTHONPATH": str(PROJECT / "picard"),
            "XDG_CACHE_HOME": str(self.home / "cache"),
            "QT_QPA_PLATFORM": "offscreen",
        }
        launcher = ["-m", "picarr"]
        if crash_after_replace:
            launcher = [
                "-c",
                """
import os
from picarr.__main__ import main

original = os.replace

def crash_after_replace(source, destination, **kwargs):
    original(source, destination, **kwargs)
    if str(source).startswith(".picarr-") and str(destination).endswith(".flac"):
        os._exit(77)

os.replace = crash_after_replace
main()
""",
            ]
        if bootstrap:
            launcher = ["-c", bootstrap]
        self.process = subprocess.Popen(
            [sys.executable, *launcher, "--port", str(self.port)],
            cwd=PROJECT,
            env=env,
        )

        def ready():
            with contextlib.suppress(URLError):
                return self.request("health")
            assert self.process.poll() is None

        eventually(ready)

    def stop(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            self.process.wait(timeout=10)

    def job(self, route, body):
        job = self.request(route, "POST", body, 202)["job"]

        def finished():
            result = self.request("jobs/" + job)
            return result if result["state"] in TERMINAL else None

        return eventually(finished)

    def edit(self, row, patch, status=200):
        return self.request(
            f"files/{row['id']}/edits",
            "PATCH",
            {
                "revision": row["revision"],
                "edit_revision": row["edit_revision"],
                "patch": patch,
            },
            status,
        )

    def scan(self):
        return self.job("scans", {"roots": ["test"]})

    def files(self):
        return self.request("library/files")["items"]


@pytest.fixture
def service(tmp_path):
    instance = Service(tmp_path)
    for name in ("test.mp3", "test.flac"):
        shutil.copyfile(FIXTURES / name, instance.root / ("日本語-" + name))
    flac = FLAC(instance.root / "日本語-test.flac")
    flac["custom_test"] = ["第一", "第二"]
    art = Picture()
    art.data = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP436AAAAQhAaBNvzKQAAAAAElFTkSuQmCC"
    )
    art.type = 3
    art.mime = "image/png"
    art.width = art.height = 1
    flac.add_picture(art)
    flac.save()
    instance.start()
    try:
        yield instance
    finally:
        instance.stop()


def test_index_workspace_restart_and_verified_commit(service):
    scan = service.scan()
    assert scan["progress"]["read"] == 2, scan
    assert service.scan()["progress"]["skipped"] == 2
    files = service.files()
    assert len(files) == 2
    flac_row = next(file for file in files if file["path"].endswith(".flac"))
    with urlopen(
        f"http://127.0.0.1:{service.port}/api/v1/artwork/{flac_row['art']}", timeout=3
    ) as image:
        assert image.headers.get_content_type() == "image/jpeg"
        assert image.read().startswith(b"\xff\xd8")
    service.request(
        "workspaces/default/items",
        "POST",
        {
            "files": [file["id"] for file in files],
            "action": "add",
            "revision": 0,
        },
    )
    service.request(
        "workspaces/default/items",
        "POST",
        {
            "files": [file["id"] for file in files],
            "action": "cluster",
            "cluster": "日本語",
            "revision": 1,
        },
    )
    before = {path.name: path.read_bytes() for path in service.root.iterdir()}
    for file in files:
        row = service.request("files/" + file["id"])
        service.edit(row, {"title": ["予告編"]})
        assert (
            service.edit(row, {"title": ["Stale"]}, 409)["error"]["code"]
            == "stale_revision"
        )
    assert before == {path.name: path.read_bytes() for path in service.root.iterdir()}
    service.stop()
    offline = service.root.with_name("offline")
    service.root.rename(offline)
    service.start()
    assert [file["id"] for file in service.files()] == [file["id"] for file in files]
    items = service.request("workspaces/default/items")["items"]
    assert all(item["cluster"] == "日本語" and item["dirty"] for item in items)
    scan = service.scan()
    assert scan["state"] == "partial" and scan["progress"]["missing"] == 0
    assert scan["progress"]["root_errors"][0]["code"] == "root_unavailable"
    offline.rename(service.root)
    service.stop()
    service.start()
    plan = service.request(
        "changes/preview", "POST", {"files": [file["id"] for file in files]}
    )
    assert all(
        change["patch"] == {"title": ["予告編"]} and not change["conflict"]
        for change in plan["changes"]
    )
    payload = {"plan": plan["plan"], "key": "commit-fixture"}
    committed = service.job("changes/commit", payload)
    assert committed["state"] == "done", committed
    assert committed["progress"] == {"written": 2, "failed": 0}
    assert (
        service.request("changes/commit", "POST", payload, 202)["job"]
        == committed["id"]
    )
    assert FLAC(service.root / "日本語-test.flac")["custom_test"] == ["第一", "第二"]
    assert FLAC(service.root / "日本語-test.flac")["title"] == ["予告編"]
    assert FLAC(service.root / "日本語-test.flac").pictures[0].type == 3
    assert ID3(service.root / "日本語-test.mp3")["TIT2"].text == ["予告編"]
    assert not any(file["dirty"] for file in service.files())


def test_changed_file_conflict_missing_and_hardlink(service):
    service.scan()
    indexed = {file["path"]: file["id"] for file in service.files()}
    mp3 = service.root / "日本語-test.mp3"
    flac = service.root / "日本語-test.flac"
    row = service.request("files/" + indexed[mp3.name])
    service.edit(row, {"title": ["draft"]})
    metadata = ID3(mp3)
    metadata.add(TIT2(encoding=3, text=["External"]))
    metadata.save(mp3)
    os.link(flac, service.root / "second-copy.flac")
    scanned = service.scan()["progress"]
    assert scanned["read"] == 3
    row = service.request("files/" + indexed[mp3.name])
    assert row["base"] != row["revision"] and row["tags"]["title"] == ["External"]
    flac_row = service.request("files/" + indexed[flac.name])
    service.edit(flac_row, {"title": ["draft"]})
    plan = service.request(
        "changes/preview", "POST", {"files": [row["id"], flac_row["id"]]}
    )
    job = service.job("changes/commit", {"plan": plan["plan"], "key": "mixed-errors"})
    assert job["progress"] == {"written": 0, "failed": 2}, job
    assert service.request("files/" + flac_row["id"])["patch"] == {"title": ["draft"]}
    mp3.unlink()
    assert service.scan()["progress"]["missing"] == 1
    assert service.request("files/" + row["id"])["state"] == "missing"


def test_invalid_requests_and_symlink_are_ignored(service):
    outside = service.home / "outside.flac"
    shutil.copyfile(FIXTURES / "test.flac", outside)
    (service.root / "escape.flac").symlink_to(outside)
    assert service.scan()["progress"]["read"] == 2
    assert all(row["path"] != "escape.flac" for row in service.files())
    assert (
        service.request("scans", "POST", {"roots": ["../"]}, 400)["error"]["code"]
        == "invalid_request"
    )
    assert (
        service.request("scans", "POST", {}, 403, origin=False)["error"]["code"]
        == "origin"
    )
    service.request("scans", "POST", [], 400)
    service.request("scans", "POST", {"unexpected": "x" * 270_000}, 413)


def test_running_job_marked_interrupted_after_kill(service):
    with sqlite3.connect(service.home / "state" / "picarr.sqlite3") as db:
        db.execute("""INSERT INTO jobs(id,kind,state,payload,created,updated)
                   VALUES ('interrupted-fixture','scan','running','{}',0,0)""")
    service.process.kill()
    service.process.wait(timeout=10)
    service.start()
    result = service.request("jobs/interrupted-fixture")
    assert result["state"] == "interrupted"


def test_musicbrainz_search_and_multidisc_match_survive_restart(service, monkeypatch):
    release = json.loads((FIXTURES / "ws_data" / "release_multidisc.json").read_text())
    alternate = copy.deepcopy(release)
    alternate["id"] = "90000000-0000-0000-0000-000000000001"
    alternate["country"] = "JP"
    release["country"] = "US"

    def credit(name, artist_id):
        return [
            {
                "name": name,
                "joinphrase": "",
                "artist": {"id": artist_id, "name": name, "sort-name": name},
            }
        ]

    alternate["artist-credit"] = credit(
        "Various Artists", "89ad4ac3-39f7-470e-963a-56509c546377"
    )
    for number, (medium, artist) in enumerate(
        zip(alternate["media"], ("Fixture Band", "Fixture Duo")), start=1
    ):
        track = medium["tracks"][0]
        track["title"] = "Repeated Title"
        track["artist-credit"] = credit(
            artist, f"90000000-0000-0000-0000-{number + 1:012d}"
        )
    requests = []

    class MusicBrainz(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            requests.append((self.path, self.headers["User-Agent"]))
            if len(requests) == 1:
                self.send_response(429)
                self.send_header("Retry-After", "1")
                self.end_headers()
                return
            if self.path.startswith("/ws/2/release?"):
                response = {
                    "releases": [
                        {
                            "id": edition["id"],
                            "title": edition["title"],
                            "country": edition["country"],
                            "score": 100,
                        }
                        for edition in (release, alternate)
                    ]
                }
            elif self.path.startswith("/ws/2/release/" + release["id"] + "?"):
                response = release
            elif self.path.startswith("/ws/2/release/" + alternate["id"] + "?"):
                response = alternate
            else:
                self.send_error(502)
                return
            body = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), MusicBrainz) as provider:
        owner = threading.Thread(target=provider.serve_forever)
        owner.start()
        try:
            service.stop()
            config = service.home / "state" / "config" / "picard.ini"
            with config.open("a") as out:
                out.write(
                    f"\n[setting]\nserver_host=127.0.0.1\nserver_port={provider.server_port}\n"
                )
            monkeypatch.setenv("PICARR_CONTACT", "fixture@example.test")
            service.start()
            assert service.scan()["state"] == "done"
            file, unmatched = [item["id"] for item in service.files()]
            service.request(
                "workspaces/default/items",
                "POST",
                {"files": [file, unmatched], "action": "add", "revision": 0},
            )
            service.edit(
                service.request("files/" + file), {"title": ["My draft title"]}
            )
            search = service.job(
                "matches",
                {
                    "action": "search",
                    "entity": "release",
                    "query": "edition",
                    "files": [file],
                },
            )
            assert search["state"] == "done", search
            first, edition = search["progress"]["candidates"]
            assert first["country"] == "US" and edition["country"] == "JP"
            assert edition["id"] == alternate["id"]
            job = service.job(
                "matches",
                {
                    "action": "release",
                    "mbid": edition["id"],
                    "files": [file, unmatched],
                },
            )
            assert job["state"] == "done", job
            track_index = next(
                i
                for i, t in enumerate(job["progress"]["tracks"])
                if t["tags"]["discnumber"] == ["2"]
            )
            track = job["progress"]["tracks"][track_index]
            duplicates = [
                candidate
                for candidate in job["progress"]["tracks"]
                if candidate["tags"]["title"] == ["Repeated Title"]
            ]
            assert [candidate["tags"]["artist"] for candidate in duplicates] == [
                ["Fixture Band"],
                ["Fixture Duo"],
            ]
            assert track == duplicates[1]
            assert track["tags"]["albumartist"] == ["Various Artists"]
            selection = {
                "job": job["id"],
                "file": file,
                "track": track_index,
                "workspace": "default",
            }
            preview = service.request("matches/preview", "POST", selection)
            assert preview == {
                "conflicts": [
                    {
                        "tag": "title",
                        "draft": ["My draft title"],
                        "match": ["Repeated Title"],
                    }
                ],
                "preserve_allowed": True,
            }
            assert (
                service.request("matches/select", "POST", selection, 409)["error"][
                    "code"
                ]
                == "draft_conflict"
            )
            match = service.request(
                "matches/select", "POST", selection | {"draft_resolution": "preserve"}
            )
            assert service.request("files/" + file)["patch"]["title"] == [
                "My draft title"
            ]
            assert match["recording"] == track["recording"]
            assert (
                len(requests) == 3
                and requests[0][1] == "Picarr/0.1 (fixture@example.test)"
            )
            outage = service.job(
                "matches",
                {
                    "action": "release",
                    "mbid": "90000000-0000-0000-0000-000000000009",
                    "files": [file, unmatched],
                },
            )
            assert outage["state"] == "failed" and outage["retryable"]
            assert service.request("files/" + unmatched)["patch"] == {}
            service.stop()
            service.start()
            assert (
                service.request("workspaces/default/items?match=matched")["items"][0][
                    "assignment"
                ]
                == track["recording"]
            )
            assert (
                service.request("workspaces/default/items?match=matched")["items"][0][
                    "assignment"
                ]
                == track["recording"]
            )
            assert [
                item["id"]
                for item in service.request("workspaces/default/items?match=unmatched")[
                    "items"
                ]
            ] == [unmatched]

            assert service.request("files/" + file)["patch"]["musicbrainz_albumid"] == [
                edition["id"]
            ]
            assert service.request("files/" + file)["patch"]["discnumber"] == ["2"]
        finally:
            provider.shutdown()
            owner.join()


def test_reconcile_after_process_exits_between_replace_and_finalize(service):
    service.scan()
    file = next(item for item in service.files() if item["path"].endswith(".flac"))
    row = service.request("files/" + file["id"])
    service.edit(row, {"title": ["Recovery fixture"]})
    service.stop()
    service.start(crash_after_replace=True)
    service.scan()
    plan = service.request("changes/preview", "POST", {"files": [file["id"]]})["plan"]
    job = service.request(
        "changes/commit", "POST", {"plan": plan, "key": "crash-fixture"}, 202
    )["job"]
    assert service.process.wait(timeout=10) == 77
    on_disk = service.root / file["path"]
    assert FLAC(on_disk)["title"] == ["Recovery fixture"]
    inode = on_disk.stat().st_ino
    service.start()
    assert service.request("jobs/" + job)["state"] == "interrupted"
    assert service.request("files/" + file["id"])["patch"] == {
        "title": ["Recovery fixture"]
    }
    reconciled = service.job("changes/reconcile", {})
    assert reconciled["state"] == "done", reconciled
    assert service.request("files/" + file["id"])["patch"] == {}
    assert service.request("files/" + file["id"])["tags"]["title"] == [
        "Recovery fixture"
    ]
    assert on_disk.stat().st_ino == inode


def test_script_preview_delivers_large_request_to_slow_starting_runner(monkeypatch):
    from types import SimpleNamespace

    from picarr import providers

    popen = subprocess.Popen

    def slow_runner(command, **kwargs):
        return popen(
            [
                command[0],
                "-c",
                (
                    "import json,sys,time; time.sleep(.45); data=json.load(sys.stdin); "
                    "print(json.dumps({'results':[{'tracks':len(data['items'])}]}))"
                ),
            ],
            **kwargs,
        )

    monkeypatch.setattr(providers.subprocess, "Popen", slow_runner)
    monkeypatch.setattr(providers, "SCRIPT_WALL_SECONDS", 3)
    provider = providers.Providers(
        SimpleNamespace(media=SimpleNamespace(tagger=None), checkpoint=lambda job: None)
    )
    row = {"tags": json.dumps({"comment": ["x" * 2048]}), "patch": None, "duration": 0}
    assert provider.evaluate_scripts("job", "$delete(comment)", [row] * 100) == [
        {"tracks": 100}
    ]


def test_bulk_inspection_respects_drafts_and_detects_stale_rows(service):
    service.scan()
    files = [item["id"] for item in service.files()]
    first = service.request("files/" + files[0])
    service.edit(first, {"genre": ["Jazz", "Fusion"]})
    snapshot = service.request(
        "edits/inspect", "POST", {"files": files, "tag": "genre"}
    )
    assert {"values": ["Jazz", "Fusion"], "count": 1} in snapshot["groups"]
    assert sum(group["count"] for group in snapshot["groups"]) == 2

    updated = service.request("files/" + files[0])
    service.edit(updated, {"genre": ["Ambient"]})
    result = service.request(
        "edits/batch", "POST", {"files": snapshot["files"], "patch": {"genre": ["Pop"]}}
    )
    assert result["items"][0]["error"] == "stale_revision"
    assert result["items"][1]["saved"]
    assert service.request("files/" + files[0])["patch"]["genre"] == ["Ambient"]
    assert service.request("files/" + files[1])["patch"]["genre"] == ["Pop"]


def test_script_preview_staging_and_collision_checked_move(service):
    service.scan()
    file = next(item for item in service.files() if item["path"].endswith(".flac"))
    source = service.root / file["path"]
    original = source.read_bytes()
    preview = service.job(
        "scripts/preview", {"script": "$set(genre,試験)", "files": [file["id"]]}
    )
    assert preview["state"] == "done", preview
    assert preview["progress"]["script_changes"][0]["patch"] == {"genre": ["試験"]}
    assert source.read_bytes() == original
    service.request("scripts/stage", "POST", {"job": preview["id"]})
    row = service.request("files/" + file["id"])
    assert row["patch"] == {"genre": ["試験"]}
    service.request(
        "files/" + file["id"] + "/edits",
        "PATCH",
        {
            "discard": True,
            "revision": row["revision"],
            "edit_revision": row["edit_revision"],
        },
    )
    invalid = service.job(
        "naming/preview", {"script": "../escape", "files": [file["id"]], "move": True}
    )
    assert invalid["progress"]["plan"] is None
    target_dir = service.root / "Existing"
    target_dir.mkdir()
    target = target_dir / "新しい名前.flac"
    request = {"script": "Existing/新しい名前", "files": [file["id"]], "move": True}
    preview = service.job("naming/preview", request)
    assert preview["progress"]["plan"], preview
    target.write_bytes(b"collision")
    result = service.job(
        "changes/commit",
        {"plan": preview["progress"]["plan"], "key": "collision-fixture"},
    )
    assert result["progress"] == {"written": 0, "failed": 1}
    assert target.read_bytes() == b"collision" and source.read_bytes() == original
    target.unlink()
    preview = service.job("naming/preview", request)
    result = service.job(
        "changes/commit", {"plan": preview["progress"]["plan"], "key": "move-fixture"}
    )
    assert result["state"] == "done", result
    assert target.read_bytes() == original and not source.exists()
    assert service.scan()["progress"]["skipped"] == 2
    assert service.request("files/" + file["id"])["path"] == "Existing/新しい名前.flac"


def test_front_artwork_upload_is_reviewed_and_preserves_back_cover(service):
    path = service.root / "日本語-test.flac"
    flac = FLAC(path)
    existing = flac.pictures[0]
    back = Picture(existing.write())
    back.type = 4
    flac.add_picture(back)
    flac.save()
    service.scan()
    file = next(item for item in service.files() if item["path"].endswith(".flac"))
    row = service.request("files/" + file["id"])
    assert {tuple(image["types"]) for image in row["embedded_artwork"]} == {
        ("front",),
        ("back",),
    }
    service.stop()
    service.start()
    assert (
        service.request("files/" + file["id"])["embedded_artwork"]
        == row["embedded_artwork"]
    )
    draft = service.job(
        "files/" + file["id"] + "/artwork",
        {
            "data": base64.b64encode(existing.data).decode(),
            "revision": row["revision"],
            "edit_revision": row["edit_revision"],
        },
    )
    assert draft["state"] == "done", draft
    assert [picture.mime for picture in FLAC(path).pictures] == [
        "image/png",
        "image/png",
    ]
    preview = service.request("changes/preview", "POST", {"files": [file["id"]]})
    assert preview["changes"][0]["artwork"] == draft["progress"]["artwork"]
    result = service.job(
        "changes/commit", {"plan": preview["plan"], "key": "artwork-fixture"}
    )
    assert result["state"] == "done", result
    pictures = {picture.type: picture for picture in FLAC(path).pictures}
    assert pictures[3].mime == "image/jpeg"
    assert pictures[4].data == back.data
    inventory = service.request("files/" + file["id"])["embedded_artwork"]
    assert {image["types"][0]: image["mime"] for image in inventory} == {
        "front": "image/jpeg",
        "back": "image/png",
    }


def test_online_backup_contains_committed_wal_state(service):
    service.scan()
    backup_path = service.home / "backup.sqlite3"
    source = service.home / "state" / "picarr.sqlite3"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "picarr.backup",
            "--source",
            str(source),
            str(backup_path),
        ],
        cwd=PROJECT,
        check=True,
    )
    with sqlite3.connect(backup_path) as db:
        db.create_function(
            "picarr_normalize", 1, lambda value: value.casefold(), deterministic=True
        )
        assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert db.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 2
        assert db.execute("PRAGMA user_version").fetchone()[0] == 12


def test_tag_rollback_requires_review_and_detects_conflicts(service):
    service.scan()
    file = next(item for item in service.files() if item["path"].endswith(".flac"))
    row = service.request("files/" + file["id"])
    path = service.root / row["path"]
    original = FLAC(path)["title"]
    service.edit(row, {"title": ["Committed value"]})
    plan = service.request("changes/preview", "POST", {"files": [file["id"]]})["plan"]
    commit = service.job("changes/commit", {"plan": plan, "key": "original-commit"})
    assert commit["state"] == "done", commit
    rollback = service.request(
        "changes/rollback", "POST", {"job": commit["id"], "file": file["id"]}
    )
    assert rollback["changes"][0]["patch"]["title"] == original
    assert FLAC(path)["title"] == ["Committed value"]
    result = service.job(
        "changes/commit", {"plan": rollback["plan"], "key": "rollback-commit"}
    )
    assert result["state"] == "done", result
    assert FLAC(path)["title"] == original
    service.request(
        "changes/rollback", "POST", {"job": commit["id"], "file": file["id"]}, 409
    )


def test_fingerprint_lookup_is_opt_in_and_only_sends_fingerprint(service, monkeypatch):
    service.scan()
    file = service.files()[0]["id"]
    result = service.job("matches", {"action": "fingerprint", "files": [file]})
    assert result["state"] == "failed" and "API key" in result["error"]
    service.stop()
    monkeypatch.setenv("PICARR_ACOUSTID_KEY", "fixture-key")
    service.start(
        bootstrap="""
import json
import subprocess
from picarr.__main__ import main
from picarr import providers
from picard.config import get_config

real_run = subprocess.run
def run(args, **kwargs):
    if args[0] != "fpcalc":
        return real_run(args, **kwargs)
    assert args[:4] == ["fpcalc", "-json", "-length", "120"]
    assert args[-1].startswith("/proc/self/fd/")
    assert kwargs["pass_fds"]
    return subprocess.CompletedProcess(args, 0, json.dumps({"duration": 120, "fingerprint": "fixture"}).encode(), b"")

class LocalAcoustID:
    def __init__(self, _webservice):
        pass
    def query_acoustid(self, callback, **params):
        assert params == {"duration": "120", "fingerprint": "fixture", "meta": "recordings"}
        assert get_config().setting["acoustid_apikey"] == "fixture-key"
        callback({"results": [{"score": 0.94, "recordings": [
            {"id": "00000000-0000-0000-0000-000000000001", "title": "Fixture recording"}]}]}, None, None)

providers.subprocess.run = run
providers.AcoustIdAPIHelper = LocalAcoustID
main()
"""
    )
    matched = service.job("matches", {"action": "fingerprint", "files": [file]})
    assert matched["state"] == "done", matched
    assert matched["progress"]["candidates"][0]["title"] == "Fixture recording"
    assert matched["progress"]["selection"] == [file]
    assert "fixture-key" not in json.dumps(matched)


def test_move_reconciliation_keeps_stable_identity_after_process_exit(service):
    service.scan()
    file = next(item for item in service.files() if item["path"].endswith(".flac"))
    service.stop()
    service.start(
        bootstrap="""
import os
from picarr.__main__ import main
from picarr import worker
original = worker.rename_exclusive

def crash_after_move(*args):
    original(*args)
    os._exit(78)

worker.rename_exclusive = crash_after_move
main()
"""
    )
    plan = service.job(
        "naming/preview", {"script": "Moved fixture", "files": [file["id"]]}
    )["progress"]["plan"]
    job = service.request(
        "changes/commit", "POST", {"plan": plan, "key": "crash-move"}, 202
    )["job"]
    assert service.process.wait(timeout=10) == 78
    service.start()
    assert service.request("jobs/" + job)["state"] == "interrupted"
    blocked = service.scan()
    assert blocked["state"] == "partial"
    assert blocked["progress"]["root_errors"][0]["code"] == "rename_recovery_required"
    assert service.job("changes/reconcile", {})["state"] == "done"
    assert service.request("files/" + file["id"])["path"] == "Moved fixture.flac"
    assert len(service.files()) == 2


def test_startup_does_not_read_audio_or_walk_a_music_root(service):
    service.scan()
    service.stop()
    service.start(
        bootstrap="""
from picarr.__main__ import main
from picarr import media, worker

def unexpected(*_args, **_kwargs):
    raise AssertionError("Startup touched music media")

worker.directory = unexpected
media.Media.load = unexpected
main()
"""
    )
    assert len(service.files()) == 2


@pytest.mark.parametrize("preflight", [True, False])
def test_full_disk_preparation_keeps_original_and_draft(service, preflight):
    service.scan()
    file = next(item for item in service.files() if item["path"].endswith(".mp3"))
    row = service.request("files/" + file["id"])
    path = service.root / row["path"]
    original = path.read_bytes()
    service.edit(row, {"title": ["Keep this draft"]})
    service.stop()
    service.start(
        bootstrap=f"""
import errno
from types import SimpleNamespace
from picarr.__main__ import main
from picarr import media

def full_disk(*_args, **_kwargs):
    if {preflight!r}:
        raise AssertionError("Free-space check should prevent the copy")
    raise OSError(errno.ENOSPC, "Fixture disk is full")

if {preflight!r}:
    media.os.fstatvfs = lambda fd: SimpleNamespace(f_bavail=0, f_frsize=4096)
media.shutil.copyfileobj = full_disk
main()
"""
    )
    preview = service.request("changes/preview", "POST", {"files": [file["id"]]})
    job = service.job(
        "changes/commit", {"plan": preview["plan"], "key": "disk-full-fixture"}
    )
    assert job["progress"] == {"written": 0, "failed": 1}
    assert "disk space" in job["items"][0]["error"]
    assert path.read_bytes() == original
    assert service.request("files/" + file["id"])["patch"] == {
        "title": ["Keep this draft"]
    }
    assert not list(service.root.glob(".picarr-*"))


def test_artist_browse_and_add_album_to_workspace(service):
    for path in service.root.glob("*.flac"):
        file = FLAC(path)
        file["album"] = ["日本語のアルバム"]
        file["artist"] = ["試験アーティスト"]
        file.save()
    service.scan()
    artists = service.request("library/artists")["items"]
    assert {"artist": "試験アーティスト", "count": 1} in artists
    albums = service.request("library/albums?sort=artist")["items"]
    album = next(item for item in albums if item["title"] == "日本語のアルバム")
    reply = service.request(
        "workspaces/default/items",
        "POST",
        {
            "action": "add_album",
            "album": album["id"],
            "revision": 0,
        },
    )
    assert reply["count"] == 1
    assert (
        service.request("workspaces/default/items")["items"][0]["album"]
        == album["title"]
    )


def test_app_icons_and_desktop_window_are_served(service):
    for name, kind in (
        ("icon.svg", "image/svg+xml"),
        ("icon.png", "image/png"),
        ("desktop.js", "text/javascript"),
        ("desktop.css", "text/css"),
        ("picard-icons/track-audio.png", "image/png"),
    ):
        with urlopen(f"http://127.0.0.1:{service.port}/{name}", timeout=3) as response:
            assert response.headers.get_content_type() == kind
            assert response.read()


def test_album_lists_in_track_order_and_counts_workspace_drafts(service):
    # names and titles sort against the sleeve: disc and track numbers must win
    for name, title, disc, number in (
        ("a", "Alpha", "2", "1"),
        ("b", "Bravo", "1", "10/12"),
        ("c", "Charlie", "1", "2"),
    ):
        shutil.copyfile(FIXTURES / "test.flac", service.root / f"{name}.flac")
        file = FLAC(service.root / f"{name}.flac")
        file.update(album=["Order"], artist=["Sleeve"], albumartist=["Sleeve"])
        file.update(title=[title], discnumber=[disc], tracknumber=[number])
        file.save()
    service.scan()
    albums = service.request("library/albums")["items"]
    album = next(item["id"] for item in albums if item["title"] == "Order")
    rows = service.request(f"library/files?album={album}&all=1")["items"]
    assert [row["title"] for row in rows] == ["Charlie", "Bravo", "Alpha"]
    assert [(row["disc"], row["track"]) for row in rows] == [(1, 2), (1, 10), (2, 1)]
    assert all(row["duration"] > 0 for row in rows)  # the desktop Length column

    service.edit(service.request(f"files/{rows[0]['id']}"), {"title": ["Draft"]})
    assert service.request("library/counts?workspace=default")["drafts"] == 0
    service.request("album-workspaces/default/add", "POST", {"albums": [album]})
    assert service.request("library/counts?workspace=default")["drafts"] == 1


@pytest.mark.parametrize(
    "extension",
    [
        "aac",
        "ac3",
        "aiff",
        "ape",
        "asf",
        "dsf",
        "eac3",
        "m4a",
        "m4v",
        "ofr",
        "ofs",
        "ogg",
        "ogv",
        "opus",
        "spx",
        "tak",
        "tta",
        "wav",
        "wma",
        "wmv",
        "wv",
    ],
)
def test_additional_picard_format_title_roundtrip(service, extension):
    target = service.root / f"another.{extension}"
    shutil.copyfile(FIXTURES / f"test.{extension}", target)
    service.scan()
    summary = next(item for item in service.files() if item["path"] == target.name)
    row = service.request("files/" + summary["id"])
    assert row["state"] == "available"
    service.edit(row, {"title": ["Picarr 日本語"]})
    plan = service.request("changes/preview", "POST", {"files": [row["id"]]})["plan"]
    job = service.job("changes/commit", {"plan": plan, "key": "extra-format"})
    assert job["state"] == "done", job
    assert service.scan()["progress"]["skipped"] == 3
    assert service.request("files/" + row["id"])["tags"]["title"] == ["Picarr 日本語"]


def test_native_session_roundtrip_maps_indexed_paths_and_stages_deltas(service):
    import gzip

    from picard.session.session_loader import SessionFileReader

    service.scan()
    flac = next(item for item in service.files() if item["path"].endswith(".flac"))
    release = "00000000-0000-0000-0000-000000000001"
    recording = "00000000-0000-0000-0000-000000000002"
    session = {
        "version": 1,
        "options": {"rename_files": True, "enable_tag_saving": True},
        "items": [
            {
                "file_path": "/desktop/library/" + flac["path"],
                "location": {
                    "type": "track",
                    "album_id": release,
                    "recording_id": recording,
                },
                "metadata": {"tags": {"title": ["日本語の差分"], "custom_test": []}},
            },
            {"file_path": "/desktop/library/not-indexed.flac"},
        ],
        "album_overrides": {release: {"genre": ["Jazz"]}},
    }
    encoded = base64.b64encode(
        gzip.compress(json.dumps(session, ensure_ascii=False).encode())
    ).decode()
    before = (service.root / flac["path"]).read_bytes()
    imported = service.request(
        "workspaces/native",
        "POST",
        {
            "name": "Picard fixture",
            "root": "test",
            "prefix": "/desktop/library",
            "data": encoded,
        },
        201,
    )
    assert imported["imported"] == 1 and imported["missing"] == ["not-indexed.flac"]
    draft = service.request("files/" + flac["id"])["patch"]
    assert draft == {"title": ["日本語の差分"], "genre": ["Jazz"], "custom_test": None}
    assert (service.root / flac["path"]).read_bytes() == before
    service.stop()
    service.start()
    target = service.home / "export.mbps.gz"
    with urlopen(
        f"http://127.0.0.1:{service.port}/api/v1/workspaces/{imported['id']}/native"
        "?root=test&prefix=%2Fdesktop%2Flibrary",
        timeout=3,
    ) as response:
        target.write_bytes(response.read())
    item = SessionFileReader().read(target)["items"][0]
    assert item["file_path"] == "/desktop/library/" + flac["path"]
    assert (
        item["location"]["recording_id"] == recording
        and item["location"]["album_id"] == release
    )
    assert item["metadata"]["tags"]["custom_test"] == []
    session["items"][0]["file_path"] = "/desktop/library/../escape.flac"
    invalid = base64.b64encode(json.dumps(session).encode()).decode()
    service.request(
        "workspaces/native",
        "POST",
        {
            "name": "Escape fixture",
            "root": "test",
            "prefix": "/desktop/library",
            "data": invalid,
        },
        400,
    )


def test_cover_archive_candidates_stage_only_when_selected(service, monkeypatch):
    service.scan()
    flac = next(item for item in service.files() if item["path"].endswith(".flac"))
    before = (service.root / flac["path"]).read_bytes()
    service.stop()
    monkeypatch.setenv("PICARR_CONTACT", "fixture@example.test")
    service.start(
        bootstrap="""
import base64
from picarr.__main__ import main
from picarr import cover_archive

def manifest(_release, _contact):
    return [{"url": "https://archive.org/cover.jpg", "label": "Front fixture"}]

def fetch(url, limit, types, contact):
    assert url.startswith("https://archive.org/") and "image/png" in types
    return base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP436AAAAQhAaBNvzKQAAAAAElFTkSuQmCC"
    )

cover_archive.manifest = manifest
cover_archive.fetch = fetch
main()
"""
    )
    job = service.job(
        "artwork/search",
        {"file": flac["id"], "release": "00000000-0000-0000-0000-000000000001"},
    )
    assert job["state"] == "done", job
    cover = job["progress"]["covers"][0]
    preview = service.job(
        "artwork/preview", {"release": "00000000-0000-0000-0000-000000000001"}
    )
    assert preview["state"] == "done"
    assert preview["progress"]["covers"] == [cover]
    assert "id" not in preview["progress"]["file"]
    service.request(
        "artwork/select", "POST", {"job": preview["id"], "digest": cover["digest"]}, 400
    )
    assert cover["label"] == "Front fixture"
    assert service.request("files/" + flac["id"])["art_patch"] is None
    service.request(
        "artwork/select", "POST", {"job": job["id"], "digest": cover["digest"]}
    )
    assert service.request("files/" + flac["id"])["art_patch"] == cover["digest"]
    assert (service.root / flac["path"]).read_bytes() == before


def test_reviewed_moves_create_folders_and_allow_case_change_on_ext4(service):
    service.scan()
    file = next(item for item in service.files() if item["path"].endswith(".flac"))
    plan = service.job(
        "naming/preview",
        {
            "script": "New folder/Second/fixture",
            "move": True,
            "files": [file["id"]],
        },
    )["progress"]
    assert plan["naming_changes"][0]["directories"] == [
        "New folder",
        "New folder/Second",
    ]
    assert not (service.root / "New folder").exists()
    job = service.job("changes/commit", {"plan": plan["plan"], "key": "new-folders"})
    assert job["state"] == "done", job
    assert (service.root / "New folder/Second/fixture.flac").is_file()
    plan = service.job("naming/preview", {"script": "FIXTURE", "files": [file["id"]]})[
        "progress"
    ]
    assert plan["naming_changes"][0]["case_only"]
    job = service.job("changes/commit", {"plan": plan["plan"], "key": "case-only"})
    assert job["state"] == "done", job
    assert (service.root / "New folder/Second/FIXTURE.flac").is_file()


def test_explicit_front_cover_removal_preserves_back_cover(service):
    path = service.root / "日本語-test.flac"
    flac = FLAC(path)
    back = Picture(flac.pictures[0].write())
    back.type = 4
    flac.add_picture(back)
    flac.save()
    service.scan()
    file = next(item for item in service.files() if item["path"] == path.name)
    row = service.request("files/" + file["id"])
    service.request(
        "files/" + file["id"] + "/artwork/remove",
        "POST",
        {
            "revision": row["revision"],
            "edit_revision": row["edit_revision"],
        },
    )
    plan = service.request("changes/preview", "POST", {"files": [file["id"]]})
    assert plan["changes"][0]["artwork"] == "remove"
    assert len(FLAC(path).pictures) == 2
    job = service.job("changes/commit", {"plan": plan["plan"], "key": "cover-removal"})
    assert job["state"] == "done", job
    assert [(picture.type, picture.data) for picture in FLAC(path).pictures] == [
        (4, back.data)
    ]


def test_midi_index_has_read_only_tag_capability(service):
    shutil.copyfile(FIXTURES / "test.mid", service.root / "fixture.mid")
    assert service.scan()["state"] == "done"
    summary = next(item for item in service.files() if item["path"] == "fixture.mid")
    row = service.request("files/" + summary["id"])
    assert row["capabilities"]["tags"] is False
    assert (
        service.edit(row, {"title": ["Unavailable"]}, 409)["error"]["code"]
        == "read_only_format"
    )


def test_cancelled_scan_preserves_rows_not_reached(service):
    service.scan()
    previous = {row["path"]: row["id"] for row in service.files()}
    victim = service.root / "日本語-test.mp3"
    victim.unlink()
    service.stop()
    service.start(
        bootstrap="""
import time
from picarr.__main__ import main
from picarr import worker

original = worker.enumerate_audio
def delayed(*args, **kwargs):
    yield from original(*args, **kwargs)
    time.sleep(0.9)

worker.enumerate_audio = delayed
main()
"""
    )
    job = service.request("scans", "POST", {"roots": ["test"]}, 202)["job"]

    def running():
        return service.request("jobs/" + job)["state"] == "running"

    eventually(running)
    service.request("jobs/" + job + "/cancel", "POST", {})
    eventually(lambda: service.request("jobs/" + job)["state"] == "cancelled")
    assert service.request("files/" + previous[victim.name])["state"] == "available"


def test_scan_reports_bad_audio_in_job_details(service):
    (service.root / "unreadable.flac").write_bytes(b"not a FLAC")
    result = service.scan()
    assert result["state"] == "partial"
    assert result["progress"]["read"] == 2
    assert result["progress"]["failed"] == 1
    assert len(result["items"]) == 1
    assert result["items"][0]["path"] == "unreadable.flac"
    assert result["items"][0]["error"]


def test_script_presets_survive_restart_and_require_preview(service):
    preset = {"name": "Japanese title", "source": "$set(title,東京)", "move": False}
    service.request("scripts", "POST", preset, 201)
    service.request("scripts", "POST", preset, 409)
    service.stop()
    service.start()
    saved = service.request("scripts")[0]
    assert saved == (preset | {"move": 0})
    service.scan()
    file = service.files()[0]["id"]
    assert service.request("files/" + file)["patch"] == {}
    job = service.job("scripts/preview", {"script": saved["source"], "files": [file]})
    assert job["state"] == "done"
    assert job["progress"]["script_changes"][0]["patch"]["title"] == ["東京"]
    assert service.request("files/" + file)["patch"] == {}


def test_pause_root_persists_without_removing_cached_files(service):
    assert service.scan()["state"] == "done"
    service.request("roots/test", "POST", {"scan_paused": True})
    service.stop()
    service.start()
    assert service.request("roots")[0]["scan_paused"]
    assert len(service.files()) == 2
    assert (
        service.request("scans", "POST", {"roots": ["test"]}, 409)["error"]["code"]
        == "scan_paused"
    )
    service.request("roots/test", "POST", {"scan_paused": False})
    assert service.scan()["progress"]["skipped"] == 2


def test_browser_backup_requires_password_mode_and_authentication(service, monkeypatch):
    service.scan()
    service.request("backup", status=403)
    service.stop()
    monkeypatch.setenv("PICARR_PASSWORD", "backup-test-password")
    service.start()
    service.request("backup", status=401)
    credentials = base64.b64encode(b"picarr:backup-test-password").decode()
    request = Request(
        f"http://127.0.0.1:{service.port}/api/v1/backup",
        headers={"Authorization": "Basic " + credentials},
    )
    snapshot = service.home / "browser.sqlite3"
    with urlopen(request, timeout=5) as response:
        assert response.headers["Cache-Control"] == "no-store"
        assert (
            response.headers["Content-Disposition"]
            == 'attachment; filename="picarr.sqlite3"'
        )
        snapshot.write_bytes(response.read())
    with sqlite3.connect(snapshot) as db:
        assert db.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 2


def test_retry_partial_scan_respects_paused_root_and_keeps_history(service):
    damaged = service.root / "bad.flac"
    damaged.write_bytes(b"bad")
    original = service.scan()
    assert original["state"] == "partial" and original["retryable"]
    service.request("roots/test", "POST", {"scan_paused": True})
    route = "jobs/" + original["id"] + "/retry"
    service.request(route, "POST", {}, 409)
    service.request("roots/test", "POST", {"scan_paused": False})
    damaged.unlink()
    retried = service.job(route, {})
    assert retried["id"] != original["id"]
    assert retried["state"] == "done"
    assert retried["progress"]["skipped"] == 2
    assert service.request("jobs/" + original["id"])["state"] == "partial"


def test_interrupted_commit_cannot_be_retried_from_history(service):
    with sqlite3.connect(service.home / "state" / "picarr.sqlite3") as db:
        db.execute(
            "INSERT INTO jobs(id,kind,state,payload,created,updated) VALUES "
            "('fixture-commit','commit','interrupted','{}',0,0)"
        )
    assert not service.request("jobs/fixture-commit")["retryable"]
    assert (
        service.request("jobs/fixture-commit/retry", "POST", {}, 409)["error"]["code"]
        == "not_retryable"
    )


def test_job_history_cursor_is_stable_across_new_jobs(service):
    with sqlite3.connect(service.home / "state" / "picarr.sqlite3") as db:
        db.executemany(
            "INSERT INTO jobs(id,kind,state,payload,created,updated) VALUES (?,'scan','failed','{}',1,1)",
            [(f"{index:032x}",) for index in range(31)],
        )
    newest = service.request("jobs/history")
    assert len(newest["items"]) == 25
    assert newest["after"] == newest["items"][-1]["id"]
    with sqlite3.connect(service.home / "state" / "picarr.sqlite3") as db:
        db.execute(
            "INSERT INTO jobs(id,kind,state,payload,created,updated) VALUES ('new','scan','done','{}',2,2)"
        )
    older = service.request("jobs/history?after=" + newest["after"])
    assert [row["id"] for row in newest["items"] + older["items"]] == [
        f"{index:032x}" for index in reversed(range(31))
    ]
    assert older["after"] is None
    assert len(service.request("jobs")) == 25


def test_match_suggestions_show_tied_scores_and_limited_evidence():
    from picard.metadata import Metadata

    from picarr.providers import suggest_tracks

    observed = Metadata({"title": ["Duplicate"]})
    candidates = [
        Metadata({"title": ["Duplicate"], "artist": [artist]})
        for artist in ("First", "Second")
    ]
    suggestions, notices = suggest_tracks(observed, candidates)
    assert [suggestion["index"] for suggestion in suggestions] == [0, 1]
    assert [suggestion["score"] for suggestion in suggestions] == [1, 1]
    assert suggestions[0]["signals"] == {"title": "same"}
    assert notices[0].startswith("Ambiguous match")
    assert notices[1].startswith("Limited evidence")


def test_script_reference_matches_registered_functions(service):
    reference = {item["name"]: item for item in service.request("scripts/functions")}
    assert reference["set"]["signature"].startswith("$set(")
    assert reference["set"]["description"]
    service.scan()
    job = service.job(
        "scripts/preview",
        {"files": [service.files()[0]["id"]], "script": "$picarr_fixture_unknown()"},
    )
    assert job["state"] == "failed"
    assert "picarr_fixture_unknown" in job["error"]
    assert "picarr_fixture_unknown" not in reference


@pytest.mark.parametrize("during_prepare", [False, True])
def test_external_edit_after_review_preserves_disk_and_draft(service, during_prepare):
    service.scan()
    summary = next(item for item in service.files() if item["path"].endswith(".flac"))
    file_id = summary["id"]
    path = service.root / summary["path"]
    service.edit(service.request("files/" + file_id), {"title": ["Picarr draft"]})
    plan = service.request("changes/preview", "POST", {"files": [file_id]})
    if during_prepare:
        service.stop()
        service.start(
            bootstrap="""
from picarr.__main__ import main
from picarr.media import Media
from mutagen.flac import FLAC

original = Media.prepare
def edit_after_copy(self, source, *args):
    result = original(self, source, *args)
    audio = FLAC(f"/proc/self/fd/{source}")
    audio["title"] = ["External title"]
    audio.save()
    return result

Media.prepare = edit_after_copy
main()
"""
        )
    else:
        audio = FLAC(path)
        audio["title"] = ["External title"]
        audio.save()
    result = service.job(
        "changes/commit", {"plan": plan["plan"], "key": "external-edit"}
    )
    assert result["progress"] == {"written": 0, "failed": 1}
    expected = "changed during preparation" if during_prepare else "changed on disk"
    assert expected in result["items"][0]["error"]
    assert FLAC(path)["title"] == ["External title"]
    assert not list(service.root.glob(".picarr-*"))
    assert service.scan()["progress"]["read"] == 1
    current = service.request("files/" + file_id)
    assert current["tags"]["title"] == ["External title"]
    assert current["patch"]["title"] == ["Picarr draft"]
    assert current["base"] != current["revision"]
    fresh = service.request("changes/preview", "POST", {"files": [file_id]})
    assert fresh["changes"][0]["conflict"]
    rebase = {
        "patch": {},
        "rebase": True,
        "revision": current["revision"],
        "edit_revision": current["edit_revision"],
    }
    service.request(
        "files/" + file_id + "/edits",
        "PATCH",
        rebase | {"revision": current["revision"] - 1},
        409,
    )
    service.request("files/" + file_id + "/edits", "PATCH", rebase)
    assert FLAC(path)["title"] == ["External title"]
    reviewed = service.request("changes/preview", "POST", {"files": [file_id]})
    change = reviewed["changes"][0]
    assert not change["conflict"]
    assert change["before"]["title"] == ["External title"]
    if during_prepare:
        service.stop()
        service.start()
    result = service.job(
        "changes/commit", {"plan": reviewed["plan"], "key": "rebased-edit"}
    )
    assert result["state"] == "done"
    assert FLAC(path)["title"] == ["Picarr draft"]


def test_job_file_results_page_past_first_hundred(service):
    with sqlite3.connect(service.home / "state" / "picarr.sqlite3") as db:
        db.execute(
            "INSERT INTO jobs(id,kind,state,payload,created,updated) VALUES "
            "('large-scan','scan','partial','{}',0,0)"
        )
        db.executemany(
            "INSERT INTO job_items VALUES ('large-scan',?,'failed',?)",
            [(f"{index:032x}", f"Failure {index}") for index in range(107)],
        )
    first = service.request("jobs/large-scan")
    assert len(first["items"]) == 100
    second = service.request("jobs/large-scan?after=" + first["items_after"])
    assert [row["error"] for row in first["items"] + second["items"]] == [
        f"Failure {index}" for index in range(107)
    ]
    assert second["items_after"] is None


def test_album_bulk_edit_spans_pages_and_requires_unchanged_membership(service):
    album = "a" * 64
    with sqlite3.connect(service.home / "state" / "picarr.sqlite3") as db:
        db.create_function("picarr_normalize", 1, str.casefold, deterministic=True)
        db.executemany(
            "INSERT INTO files(id,root,path,state,group_id) VALUES (?,'test',?,'available',?)",
            [(f"{index:032x}", f"{index}.flac", album) for index in range(101)],
        )
        db.execute(
            "UPDATE files SET tags=?,patch=? WHERE path='100.flac'",
            ('{"genre":["Rock"],"title":["Album track"]}', '{"customtag":["Draft"]}'),
        )
    discovered = service.request("edits/inspect", "POST", {"album": album})
    assert discovered["tags"] == ["customtag", "genre", "title"]
    assert len(discovered["files"]) == 101
    file_id = next(
        item["id"] for item in discovered["files"] if item["path"] == "0.flac"
    )
    assert service.request("edits/inspect", "POST", {"files": [file_id]})["tags"] == []
    with sqlite3.connect(service.home / "state" / "picarr.sqlite3") as db:
        db.execute("UPDATE files SET patch=NULL WHERE path='100.flac'")
    inspected = service.request(
        "edits/inspect", "POST", {"album": album, "tag": "albumartist"}
    )
    assert inspected["groups"] == [{"values": None, "count": 101}]
    change = {
        "album": album,
        "files": inspected["files"],
        "patch": {"albumartist": ["Compilation"]},
    }
    service.request(
        "edits/batch", "POST", change | {"files": inspected["files"][:-1]}, 409
    )
    assert service.request("files/" + inspected["files"][0]["id"])["patch"] == {}
    staged = service.request("edits/batch", "POST", change)
    assert len(staged["items"]) == 101 and all(
        item["saved"] for item in staged["items"]
    )
    plan = service.request(
        "changes/preview",
        "POST",
        {"album": album, "files": [item["id"] for item in staged["items"]]},
    )
    assert len(plan["changes"]) == 101
    assert all(
        item["patch"] == {"albumartist": ["Compilation"]} for item in plan["changes"]
    )


def test_picard_clustering_and_unclustering_preserve_media(service):
    paths = sorted(service.root.glob("*.flac"))
    extra = service.root / "コンピレーション.flac"
    shutil.copyfile(paths[0], extra)
    paths.append(extra)
    for index, path in enumerate(paths):
        file = FLAC(path)
        file["album"] = ["共同アルバム"]
        file["albumartist"] = ["Various Artists"]
        file["artist"] = [f"Fixture artist {index}"]
        file.save()
    original = {path: path.read_bytes() for path in paths}
    service.scan()
    ids = [row["id"] for row in service.files() if row["path"].endswith(".flac")]
    service.request(
        "workspaces/default/items",
        "POST",
        {"files": ids, "action": "add", "revision": 0},
    )
    result = service.job(
        "matches",
        {"action": "cluster", "files": ids, "workspace": "default", "revision": 1},
    )
    assert result["state"] == "done", result
    clustered = service.request("workspaces/default/items")["items"]
    assert {row["cluster"] for row in clustered} == {"共同アルバム · Various Artists"}
    clusters = service.request("workspaces/default/clusters")
    assert len(clusters) == 1
    assert clusters[0]["count"] == len(ids)
    assert {row["cluster_id"] for row in clustered} == {clusters[0]["id"]}
    service.request(
        "workspaces/default/items",
        "POST",
        {"files": ids, "action": "uncluster", "revision": 2},
    )
    assert all(
        row["cluster"] is None
        for row in service.request("workspaces/default/items")["items"]
    )
    assert {path: path.read_bytes() for path in paths} == original


def test_slow_script_preview_releases_queue(service):
    service.scan()
    file = service.files()[0]["id"]
    service.stop()
    service.start(
        bootstrap="""
import sys
from picarr.__main__ import main
from picarr import providers

original = providers.subprocess.Popen
def slow_runner(args, **kwargs):
    if args[-1] == "picarr.script_runner":
        args = [sys.executable, "-c", "import time; time.sleep(60)"]
    return original(args, **kwargs)

providers.SCRIPT_WALL_SECONDS = 0.3
providers.subprocess.Popen = slow_runner
main()
"""
    )
    for route in ("scripts/preview", "naming/preview"):
        job = service.job(route, {"script": "%title%", "files": [file]})
        assert job["state"] == "failed"
        assert "deadline" in job["error"]
    assert service.scan()["state"] == "done"
    assert service.request("files/" + file)["patch"] == {}


def test_folder_scope_and_tag_policy_survive_restart(service):
    folder = service.root / "日本語"
    folder.mkdir()
    original = service.root / "日本語-test.flac"
    original.rename(folder / original.name)
    service.scan()

    folders = service.request("library/folders")["items"]
    assert folders == [{"folder": ".", "count": 1}, {"folder": "日本語", "count": 1}]
    row = service.request("library/files?folder=%E6%97%A5%E6%9C%AC%E8%AA%9E")["items"][
        0
    ]
    route = "files/" + row["id"]
    row = service.request(route)
    service.edit(row, {"title": ["Draft title"]})
    row = service.request(route)
    service.request(
        route + "/policy",
        "PATCH",
        {"tag": "title", "protect": True, "edit_revision": row["edit_revision"]},
    )
    row = service.request(route)
    assert "title" not in row["patch"]
    service.request(
        route + "/policy",
        "PATCH",
        {"local_only": True, "edit_revision": row["edit_revision"]},
    )

    service.stop()
    service.start()
    row = service.request(route)
    assert row["protected_tags"] == ["title"]
    assert row["local_only"]
    service.edit(row, {"title": ["Protected"]}, status=409)
    service.edit(row, {"artist": ["Manual artist"]})
    service.request(
        "matches", "POST", {"action": "lookup", "files": [row["id"]]}, status=400
    )


def test_artist_normalisation_previews_scoped_credits(service):
    path = service.root / "日本語-test.flac"
    media = FLAC(path)
    media["artist"] = ["日本語", "Another Credit"]
    media["albumartist"] = ["日本語"]
    media.save()
    service.scan()
    listed = next(item for item in service.files() if item["path"] == path.name)
    row = service.request("files/" + listed["id"])
    files = [row["id"]]
    request = {"files": files, "source": "日本語", "preferred": "Nihongo", "mbid": ""}
    service.request("artists/normalise/preview", "POST", request, status=400)
    request["confirm_local"] = True
    result = service.request("artists/normalise/preview", "POST", request)
    assert len(result["changes"]) == 1
    assert result["changes"][0]["patch"] == {
        "artist": ["Nihongo", "Another Credit"],
        "albumartist": ["Nihongo"],
    }
    assert FLAC(path)["artist"] == ["日本語", "Another Credit"]
    service.request(
        "artists/normalise/stage", "POST", request | {"preview": result["changes"]}
    )
    row = service.request("files/" + row["id"])
    assert row["patch"] == result["changes"][0]["patch"]
    assert FLAC(path)["artist"] == ["日本語", "Another Credit"]


@pytest.mark.parametrize(
    ("route", "queries", "field", "expected"),
    [
        ("artists", ("naitomea", "ないとめあ", "ナイトメア"), "artist", "ナイトメア"),
        ("albums", ("tokyo", "とうきょう", "トウキョウ", "東京"), "title", "東京"),
        ("files", ("utagoe", "うたごえ", "ウタゴエ", "歌声"), "title", "歌声"),
    ],
)
def test_library_search_matches_japanese_readings(
    service, route, queries, field, expected
):
    from urllib.parse import urlencode

    path = service.root / "日本語-test.flac"
    media = FLAC(path)
    media["artist"] = ["ナイトメア"]
    media["album"] = ["東京"]
    media["title"] = ["歌声"]
    media.save()
    service.scan()
    for query in queries:
        result = service.request(f"library/{route}?" + urlencode({"q": query}))
        assert any(row[field] == expected for row in result["items"]), query


def test_release_preference_options_and_order_round_trip(service):
    options = service.request("release-preference-options")
    assert options["countries"]["XW"] == "[Worldwide]"
    assert options["countries"]["JP"] == "Japan"
    assert options["formats"]["Digital Media"] == "Digital Media"
    assert "Album" in options["types"]
    assert "Soundtrack" in options["types"]
    preferences = {
        "countries": ["XW", "JP"],
        "formats": ["Digital Media", "CD"],
        "types": ["Album", "Soundtrack"],
        "statuses": ["Official"],
        "scripts": [],
    }
    service.request("album-preferences", "POST", preferences)
    saved = service.request("album-preferences")
    assert {key: saved[key] for key in preferences} == preferences


def test_album_compatibility_distinguishes_discs_and_stable_local_identity():
    from picarr.album_match import compare_album
    from picarr.albums import album_key

    album = {
        "id": "test",
        "title": "夜の音楽",
        "artist": "Various Artists",
        "country": "JP",
    }
    tracks = [
        {
            "tags": {
                "title": ["同じ曲"],
                "artist": [artist],
                "tracknumber": ["1"],
                "discnumber": [str(disc)],
            },
            "duration": length,
        }
        for disc, artist, length in [(1, "Artist A", 90000), (2, "Artist B", 125000)]
    ]
    local = [
        {
            "tags": track["tags"]
            | {"album": [album["title"]], "albumartist": [album["artist"]]},
            "duration": track["duration"],
        }
        for track in reversed(tracks)
    ]
    matched = compare_album(local, album, tracks, {"countries": ["JP"]})
    assert [item["release_track"] for item in matched["mapping"]] == [1, 0]
    assert matched["ambiguous"] == 0
    assert matched["compatibility"] > 0.95
    worldwide = compare_album(
        local, album | {"country": "XW"}, tracks, {"countries": ["XW", "JP"]}
    )
    japanese = compare_album(local, album, tracks, {"countries": ["XW", "JP"]})
    assert worldwide["compatibility"] == japanese["compatibility"]
    assert worldwide["ranking_score"] > japanese["ranking_score"]
    partial = compare_album(local[:1], album, tracks, {})
    assert partial["unmatched"] == 0 and partial["missing"] == 1
    assert partial["compatibility"] > 0.85
    ambiguous = compare_album(local, album, [tracks[0], tracks[0]], {})
    assert ambiguous["ambiguous"] or ambiguous["unmatched"]
    assert album_key(
        "root", "Album/CD 1/01.flac", {"album": ["夜の音楽"], "artist": ["A"]}
    ) == album_key(
        "root", "Album/Disc 2/01.flac", {"album": ["夜の音楽"], "artist": ["B"]}
    )
    assert album_key(
        "root", "Other/CD 1/01.flac", {"album": ["夜の音楽"]}
    ) != album_key("root", "Album/CD 1/01.flac", {"album": ["夜の音楽"]})


def test_batch_album_lookup_acceptance_and_commit_keep_album_id(service):
    release = json.loads((FIXTURES / "ws_data" / "release_multidisc.json").read_text())
    release["title"] = "夜の音楽"
    release["country"] = "HK"
    release["release-events"] = [
        {"area": {"iso-3166-1-codes": [country]}} for country in ("HK", "JP")
    ]
    release["label-info"] = [{"label": None, "catalog-number": "FIXTURE-01"}]
    release["artist-credit"] = [
        {
            "name": "Various Artists",
            "artist": {
                "name": "Various Artists",
                "sort-name": "Various Artists",
                "id": "89ad4ac3-39f7-470e-963a-56509c546377",
            },
        }
    ]
    service.stop()
    source = service.root / "日本語-test.flac"
    for index, medium in enumerate(release["media"], 1):
        medium["tracks"] = medium["tracks"][:1]
        medium["track-count"] = 1
        track = medium["tracks"][0]
        track["artist-credit"] = release["artist-credit"]
        track["recording"]["artist-credit"] = release["artist-credit"]
        if index == 2:
            track["title"] = "別の曲"
        folder = service.root / "Compilation" / ("Disc " + str(index))
        folder.mkdir(parents=True)
        path = folder / "01.flac"
        shutil.copyfile(source, path)
        media = FLAC(path)
        track["length"] = round(media.info.length * 1000)
        track["recording"]["length"] = track["length"]
        media["title"] = track["title"]
        media["album"] = release["title"]
        media["albumartist"] = "Various Artists"
        media["artist"] = ["Artist A" if index == 1 else "Artist B"]
        media["composer"] = "Local Composer"
        media["tracknumber"] = "1"
        media["discnumber"] = str(index)
        media.save()
    folder = service.root / "Other copy"
    folder.mkdir()
    other = folder / "01.flac"
    shutil.copyfile(source, other)
    media = FLAC(other)
    media["album"] = "A local release without a match"
    media["title"] = "Different title"
    media.save()
    service.start(
        bootstrap=f"""
from picarr.providers import Providers
from picarr.__main__ import main
release = {release!r}
empty = release | {{'id': '90000000-0000-0000-0000-000000000002', 'media': []}}
def musicbrainz(self, job, route, query):
    if route == '/release':
        if 'local release' in query['query'].lower():
            return {{'releases': []}}
        return {{'releases': [empty, release | {{'track-count': 2}}]}}
    if route == '/release/' + empty['id']:
        return empty
    if route != '/release/' + release["id"]:
        raise ValueError('Metadata provider temporarily unavailable (HTTP 503). Retry later.')
    return release
Providers.musicbrainz = musicbrainz
main()
"""
    )
    service.scan()
    service.request(
        "album-preferences",
        "POST",
        {"countries": ["US", "JP"], "formats": [], "statuses": []},
    )
    albums = service.request("library/albums?all=1")["items"]
    good = next(album for album in albums if album["title"] == "夜の音楽")
    missing = next(album for album in albums if album["title"].startswith("A local"))
    assert good["count"] == 2
    files = service.request("library/files?all=1&album=" + good["id"])["items"]
    row = service.request("files/" + files[0]["id"])
    service.request(
        "files/" + row["id"] + "/policy",
        "PATCH",
        {"tag": "artist", "protect": True, "edit_revision": row["edit_revision"]},
    )
    selection = {"albums": [missing["id"], good["id"]]}
    batch = service.job("album-workspaces/default/lookup", selection)
    assert batch["state"] == "partial", batch
    assert batch["progress"]["ready"] == batch["progress"]["attention"] == 1
    proposal = service.request("album-proposals/default/" + good["id"])
    assert proposal["data"]["summary"]["matched"] == 2
    assert all(
        "composer" not in change["patch"] for change in proposal["data"]["changes"]
    )
    assert proposal["data"]["release"]["catalogue"] == "FIXTURE-01"
    assert proposal["data"]["release"]["country"] == "JP"
    assert all(
        change["patch"]["releasecountry"] == ["JP"]
        for change in proposal["data"]["changes"]
    )
    matrix = service.request(
        "edits/inspect", "POST", {"album": good["id"], "matrix": True}
    )
    assert len({tuple(file["original"]["title"]) for file in matrix["files"]}) == 2
    assert all("draft" in file for file in matrix["files"])
    route = "album-proposal-fields/default/" + good["id"]
    edit = {"job": proposal["job"], "album_wide": True, "field": "genre"}
    service.request(route, "POST", edit | {"action": "edit", "value": ["Soundtrack"]})
    updated = service.request("album-proposals/default/" + good["id"])
    assert all(
        change["patch"]["genre"] == ["Soundtrack"]
        for change in updated["data"]["changes"]
    )
    service.request(route, "POST", edit | {"action": "ignore"})
    from picarr.store import dump

    cached_route = "cached-release-tracks/" + release["id"]
    assert service.request(cached_route) == {"tracks": None}
    with sqlite3.connect(service.home / "state" / "picarr.sqlite3") as db:
        db.execute(
            "INSERT INTO provider_cache VALUES (?, ?, ?)",
            (
                dump(["/release/" + release["id"], {"inc": "recordings"}]),
                dump(release),
                time.time() + 60,
            ),
        )
    compared = service.request(cached_route)["tracks"]
    assert len(compared) == 2
    assert compared[0]["tags"]["releasecountry"] == ["JP"]
    assert compared[1]["tags"]["title"] == ["別の曲"]
    outage = service.job(
        "album-workspaces/default/lookup",
        {"albums": [missing["id"]], "release": "90000000-0000-0000-0000-000000000001"},
    )
    assert outage["state"] == "partial"
    failure = service.request("album-proposals/default/" + missing["id"])
    assert "HTTP 503" in failure["data"]["reasons"][0]
    protected = next(
        change for change in proposal["data"]["changes"] if change["id"] == row["id"]
    )
    assert "artist" not in protected["patch"]
    assert not service.request("files/" + row["id"])["patch"]
    service.stop()
    service.start()
    accepted = service.request("album-workspaces/default/accept", "POST", selection)
    assert accepted["accepted"] == [good["id"]]
    preview = service.request("changes/preview", "POST", selection)
    assert len(preview["changes"]) == 2
    result = service.job(
        "changes/commit", {"plan": preview["plan"], "key": "album-batch"}
    )
    assert result["state"] == "done", result
    after = service.request("library/files?all=1&album=" + good["id"])["items"]
    assert {item["id"] for item in after} == {item["id"] for item in files}


def test_lookup_splits_verified_editions_in_one_folder_and_rescan_keeps_them(service):
    release = json.loads((FIXTURES / "ws_data" / "release_multidisc.json").read_text())
    release["media"] = release["media"][:1]
    medium = release["media"][0]
    medium["tracks"] = medium["tracks"][:1]
    medium["track-count"] = 1
    second = copy.deepcopy(release)
    second["id"] = "90000000-0000-0000-0000-000000000001"
    second["media"][0]["tracks"][0]["id"] = "90000000-0000-0000-0000-000000000002"
    fixture = service.root / "日本語-test.flac"
    folder = service.root / "Shared edition folder"
    folder.mkdir()
    for index, edition in enumerate((release, second)):
        path = folder / f"{index}.flac"
        shutil.copyfile(fixture, path)
        media = FLAC(path)
        track = edition["media"][0]["tracks"][0]
        media["album"] = edition["title"]
        media["title"] = track["title"]
        media["musicbrainz_albumid"] = edition["id"]
        media["musicbrainz_trackid"] = track["id"]
        media["musicbrainz_recordingid"] = track["recording"]["id"]
        media.save()
    service.stop()
    service.start(
        bootstrap=f"""
from picarr.providers import Providers
from picarr.__main__ import main
releases = {{{release["id"]!r}: {release!r}, {second["id"]!r}: {second!r}}}
def musicbrainz(self, job, route, query):
    if route == '/release':
        return {{'releases': list(releases.values())}}
    return releases[route.split('/')[-1]]
Providers.musicbrainz = musicbrainz
Providers.front_cover_reference = lambda *args: None
main()
"""
    )
    service.scan()
    previous = next(
        album
        for album in service.request("library/albums?all=1")["items"]
        if album["count"] == 2
    )
    batch = service.job("album-workspaces/default/lookup", {"albums": [previous["id"]]})
    assert batch["progress"]["processed"] == 2, batch
    workspace = service.request("album-workspaces/default")["items"]
    assert len(workspace) == 2 and all(album["count"] == 1 for album in workspace)
    assert previous["id"] in {album["id"] for album in workspace}
    assert {
        service.request("album-proposals/default/" + album["id"])["data"]["release"][
            "id"
        ]
        for album in workspace
    } == {release["id"], second["id"]}
    service.job("scans", {"roots": ["test"], "force": True})
    rescanned = service.request("album-workspaces/default")["items"]
    assert {album["id"]: album["count"] for album in rescanned} == {
        album["id"]: 1 for album in workspace
    }


def test_one_lookup_and_commit_for_one_hundred_albums(service):
    service.stop()
    release = json.loads((FIXTURES / "ws_data" / "release_multidisc.json").read_text())
    release["artist-credit"] = [
        {
            "name": "Fixture Artist",
            "artist": {
                "name": "Fixture Artist",
                "sort-name": "Fixture Artist",
                "id": "90000000-0000-0000-0000-0000000000aa",
            },
        }
    ]
    release["media"] = release["media"][:1]
    medium = release["media"][0]
    medium["tracks"] = medium["tracks"][:1]
    medium["track-count"] = 1
    match = medium["tracks"][0]
    match["artist-credit"] = release["artist-credit"]
    match["recording"]["artist-credit"] = release["artist-credit"]
    fixture = service.root / "日本語-test.flac"
    for index in range(100):
        folder = service.root / f"Copy {index:03d}"
        folder.mkdir()
        target = folder / "01.flac"
        shutil.copyfile(fixture, target)
        audio = FLAC(target)
        match["length"] = round(audio.info.length * 1000)
        match["recording"]["length"] = match["length"]
        audio["title"] = match["title"]
        audio["album"] = release["title"]
        audio["albumartist"] = release["artist-credit"][0]["name"]
        audio["artist"] = (
            release["artist-credit"][0]["name"] if index else "Guest artist"
        )
        audio["tracknumber"] = "1"
        audio["discnumber"] = "1"
        audio.save()
    service.start(
        bootstrap=f"""
from picarr.providers import Providers
from picarr.__main__ import main
release = {release!r}
Providers.musicbrainz = lambda self, job, route, query: (
    {{'releases': [release | {{'track-count': 1}}]}} if route == '/release' else release
)
main()
"""
    )
    service.scan()
    albums = [
        item["id"]
        for item in service.request("library/albums?all=1")["items"]
        if item["title"] == release["title"]
    ]
    assert len(albums) == 100
    selection = {"albums": albums}
    batch = service.job("album-workspaces/default/lookup", selection)
    assert batch["progress"]["accepted"] == 99, batch
    assert batch["progress"]["ready"] == 1
    workspace = service.request("album-workspaces/default")["items"]
    assert len(workspace) == 100
    draft = next(item for item in workspace if item["state"] == "ready")
    draft_album = next(
        item
        for item in service.request("library/albums?all=1&status=modified")["items"]
        if item["id"] == draft["id"]
    )
    assert draft_album["match_draft"] and draft_album["drafts"] == 0
    drafts = service.request("library/albums?all=1&status=modified")["items"]
    assert {item["id"] for item in drafts} == {draft["id"]}
    accepted_albums = service.request("library/albums?all=1&status=accepted")["items"]
    assert len(accepted_albums) == 99 and all(
        item["match_accepted"] for item in accepted_albums
    )
    assert all(item["musicbrainz_diff"] for item in accepted_albums)
    assert draft_album["musicbrainz_diff"]
    assert all(item["musicbrainz_diff"] and item["tag_diff"] for item in workspace)
    accepted = next(item for item in workspace if item["state"] == "accepted")
    policy = {"albums": [accepted["id"]], "local_only": True}
    service.request("album-workspaces/default/policy", "POST", policy)
    local_workspace = next(
        item
        for item in service.request("album-workspaces/default")["items"]
        if item["id"] == accepted["id"]
    )
    assert local_workspace["local_only"]
    assert not local_workspace["tag_diff"] and not local_workspace["musicbrainz_diff"]
    local_library = next(
        item
        for item in service.request("library/albums?all=1")["items"]
        if item["id"] == accepted["id"]
    )
    assert not local_library["musicbrainz_diff"]
    local_audit = service.job(
        "album-workspaces/default/operation",
        {"albums": [accepted["id"]], "operation": "audit"},
    )
    assert local_audit["state"] == "partial"
    assert "managed locally" in json.dumps(local_audit["progress"])
    service.request(
        "album-workspaces/default/policy", "POST", policy | {"local_only": False}
    )
    # Represent a previously saved proposal from before the exact-match policy.
    service.stop()
    with sqlite3.connect(service.home / "state" / "picarr.sqlite3") as db:
        db.execute(
            "UPDATE album_proposals SET data=json_set(data,'$.summary.compatibility',1) "
            "WHERE workspace='default' AND album=?",
            (draft["id"],),
        )
    service.start()
    assert (
        service.request("album-proposals/default/" + draft["id"])["state"] == "accepted"
    )
    assert not service.request("library/albums?all=1&status=modified")["items"]
    plan = service.request("changes/preview", "POST", selection)
    assert len(plan["changes"]) == 100
    result = service.job(
        "changes/commit", {"plan": plan["plan"], "key": "hundred-albums"}
    )
    assert result["state"] == "done", result
    assert result["progress"]["written"] == 100
    after = service.request("library/albums?all=1&status=accepted")["items"]
    assert len(after) == 100 and not any(item["musicbrainz_diff"] for item in after)
    after_workspace = service.request("album-workspaces/default")["items"]
    assert not any(item["tag_diff"] for item in after_workspace)


def test_local_album_batch_scripts_and_rollback(service):
    path = service.root / "日本語-test.flac"
    audio = FLAC(path)
    audio["album"] = "Local fixture"
    audio["title"] = "Original title"
    audio.save()
    service.scan()
    album = next(
        item["id"]
        for item in service.request("library/albums?all=1")["items"]
        if item["title"] == "Local fixture"
    )
    selection = {"albums": [album]}
    service.request(
        "album-workspaces/default/policy", "POST", selection | {"local_only": True}
    )
    lookup = service.job("album-workspaces/default/lookup", selection)
    assert lookup["progress"]["local"] == 1
    script = service.job(
        "album-workspaces/default/operation",
        selection
        | {
            "operation": "scripts",
            "script": "$set(title,Scripted title)",
        },
    )
    assert script["state"] == "done", script
    assert FLAC(path)["title"] == ["Original title"]
    assert (
        service.request("album-operations/stage", "POST", {"job": script["id"]})[
            "staged"
        ]
        == 1
    )
    plan = service.request("changes/preview", "POST", selection)
    write = service.job(
        "changes/commit", {"plan": plan["plan"], "key": "local-album-script"}
    )
    assert write["state"] == "done", write
    assert FLAC(path)["title"] == ["Scripted title"]
    rollback = service.request(
        "changes/album-rollback", "POST", selection | {"job": write["id"]}
    )
    reverse = service.job(
        "changes/commit", {"plan": rollback["plan"], "key": "local-album-rollback"}
    )
    assert reverse["state"] == "done", reverse
    assert FLAC(path)["title"] == ["Original title"]


def test_release_id_cover_audit_uses_preferred_resolution(service):
    from PyQt6.QtGui import QImage

    release_id = "90000000-0000-0000-0000-000000000001"
    image = QImage(800, 800, QImage.Format.Format_RGB32)
    image.fill(0xFFFF0020)
    artwork = service.home / "front.png"
    assert image.save(str(artwork), "PNG")
    path = service.root / "日本語-test.flac"
    media = FLAC(path)
    media["album"] = "Artwork audit"
    media["musicbrainz_albumid"] = release_id
    media.clear_pictures()
    picture = Picture()
    picture.type = 3
    picture.mime = "image/png"
    picture.width = picture.height = 800
    picture.data = artwork.read_bytes()
    media.add_picture(picture)
    media.save()
    service.stop()
    service.start(
        bootstrap=f"""
import os
from pathlib import Path
from picarr import cover_archive
from picarr.providers import Providers
from picarr.__main__ import main
os.environ['PICARR_CONTACT'] = 'fixture@example.test'
Providers.musicbrainz = lambda self,job,route,query: {{'id': {release_id!r}}}
def manifest(release, contact, resolution='500'):
    assert resolution == '250', resolution
    return [{{'url':'https://coverartarchive.org/fixture', 'label':'Front', 'front':True}}]
cover_archive.manifest = manifest
cover_archive.fetch = lambda *args: Path({str(artwork)!r}).read_bytes()
main()
"""
    )
    service.scan()
    service.request("settings", "POST", {"cover_resolution": "240"}, status=400)
    saved = service.request("settings", "POST", {"cover_resolution": "250"})
    assert saved["preferences"]["cover_resolution"] == "250"
    assert service.request("settings")["preferences"]["cover_resolution"] == "250"
    album = next(
        item
        for item in service.request("library/albums?all=1")["items"]
        if item["title"] == "Artwork audit"
    )
    job = service.job(
        "album-workspaces/default/operation",
        {"albums": [album["id"]], "operation": "audit"},
    )
    assert job["state"] == "done", job
    audit = service.request("album-audits/default/" + album["id"])["audit"]
    assert audit["release_ids"]["expected"] == release_id
    assert audit["release_ids"]["counts"] == {"verified": 1}
    assert audit["covers"]["counts"] == {"similar": 1}
    digest = audit["covers"]["reference"]
    staged_image = QImage(
        str(service.home / "state" / "artwork" / "uploads" / (digest + ".jpg"))
    )
    assert staged_image.width() == 250
    files = service.request("library/files?all=1&album=" + album["id"])["items"]
    assert not files[0]["dirty"]


def test_album_mapping_accepts_multiple_files_with_the_same_verified_release_track():
    from picarr.album_match import compare_album

    release = {"id": "release", "title": "Album", "artist": "Artist"}
    track = {
        "tags": {
            "title": ["Song"],
            "musicbrainz_trackid": ["track"],
            "musicbrainz_recordingid": ["recording"],
            "tracknumber": ["1"],
        },
        "duration": 180_000,
    }
    local = {
        "tags": track["tags"]
        | {
            "musicbrainz_albumid": ["release"],
            "album": ["Album"],
            "albumartist": ["Artist"],
        },
        "duration": 180_000,
    }
    duplicate = local | {"duration": 180_010}
    result = compare_album([local, duplicate], release, [track], {})
    assert [item["release_track"] for item in result["mapping"]] == [0, 0]
    assert result["missing"] == result["unmatched"] == 0
    assert result["additional_copies"] == 1
    assert result["compatibility"] == 1
    incomplete = compare_album(
        [local, duplicate],
        release,
        [
            track,
            track
            | {
                "tags": track["tags"] | {"musicbrainz_trackid": ["track-two"]},
            },
        ],
        {},
    )
    assert incomplete["missing"] == 1
    assert incomplete["compatibility"] < 1
    without_track_id = local | {
        "tags": {
            key: v for key, v in local["tags"].items() if key != "musicbrainz_trackid"
        }
    }
    unresolved = compare_album(
        [local, without_track_id, without_track_id],
        release,
        [
            track,
            track
            | {
                "tags": track["tags"] | {"musicbrainz_trackid": ["track-two"]},
            },
        ],
        {},
    )
    assert unresolved["unmatched"] == 1


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_unreadable_folder_is_reported_and_does_not_hide_files(service):
    folder = service.root / "locked"
    folder.mkdir()
    shutil.copyfile(FIXTURES / "test.mp3", folder / "inside.mp3")
    service.scan()
    shutil.copyfile(FIXTURES / "test.mp3", service.root / "new.mp3")
    folder.chmod(0)
    try:
        result = service.scan()
        assert result["state"] == "partial", result
        assert result["progress"]["read"] == 1
        assert result["progress"]["missing"] == 0
        assert result["progress"]["root_errors"][0]["code"] == "folder_permission"
        states = {row["path"]: row["state"] for row in service.files()}
        assert states["locked/inside.mp3"] == "available"
        assert service.request("roots")[0]["state"] == "available"
    finally:
        folder.chmod(0o755)


def test_non_utf8_filename_is_skipped_without_aborting_the_scan(service):
    shutil.copyfile(FIXTURES / "test.mp3", os.fsencode(service.root) + b"/caf\xe9.mp3")
    result = service.scan()
    assert result["state"] == "partial", result
    assert result["progress"]["read"] == 2
    assert result["progress"]["root_errors"][0]["code"] == "invalid_filename"
    assert "caf\\xe9.mp3" in result["progress"]["root_errors"][0]["message"]


def test_passwordless_service_rejects_unexpected_hostnames(service):
    url = f"http://127.0.0.1:{service.port}/api/v1/roots"
    for host, status in (
        ("attacker.example", 403),
        ("attacker.example:8080", 403),
        ("localhost:8080", 200),
        ("192.168.1.20:8080", 200),
        ("[::1]:8080", 200),
    ):
        try:
            response = urlopen(Request(url, headers={"Host": host}), timeout=3)
        except HTTPError as exc:
            response = exc
        with response:
            assert response.status == status, host


def test_search_readings_are_saved_while_idle(service):
    path = service.root / "日本語-test.mp3"
    tags = ID3(path)
    tags.add(TIT2(encoding=3, text=["ナイトメア"]))
    tags.save()
    service.scan()

    def saved():
        database = service.home / "state" / "picarr.sqlite3"
        with contextlib.closing(sqlite3.connect(database)) as db:
            return db.execute(
                "SELECT COUNT(*) FROM search_readings WHERE readings LIKE '%naitomea%'"
            ).fetchone()[0]

    eventually(saved)
    assert len(service.request("library/files?q=naitomea")["items"]) == 1


def vorbis_file(service, name, **tags):
    path = service.root / name
    shutil.copyfile(FIXTURES / "test.flac", path)
    audio = FLAC(path)
    for key, value in tags.items():
        audio[key] = [value]
    audio.save()
    return path


def stage_and_commit(service, patches):
    service.scan()
    files = {row["path"]: row["id"] for row in service.files()}
    for name, patch in patches.items():
        service.edit(service.request("files/" + files[name]), patch)
    ids = [files[name] for name in patches]
    plan = service.request("changes/preview", "POST", {"files": ids})["plan"]
    key = f"commit-{time.monotonic_ns()}"
    return service.job("changes/commit", {"plan": plan, "key": key})


def test_text_rating_is_left_in_place_when_saving(service):
    path = vorbis_file(service, "clean.flac", rating="Clean")
    result = stage_and_commit(service, {"clean.flac": {"title": ["Saved"]}})
    assert result["progress"] == {"written": 1, "failed": 0}, result
    assert FLAC(path)["title"] == ["Saved"]
    assert FLAC(path)["rating"] == ["Clean"]


@pytest.mark.parametrize(
    "lyrics",
    [{"lyrics": "歌詞", "unsyncedlyrics": "歌詞"}, {"unsyncedlyrics": "歌詞"}],
    ids=["both-fields", "unsynced-only"],
)
def test_unedited_lyrics_fields_are_not_rewritten(service, lyrics):
    path = vorbis_file(service, "words.flac", **lyrics)
    result = stage_and_commit(service, {"words.flac": {"title": ["Saved"]}})
    assert result["progress"] == {"written": 1, "failed": 0}, result
    saved = FLAC(path)
    assert saved["title"] == ["Saved"]
    assert {
        key: saved[key] for key in ("lyrics", "unsyncedlyrics") if key in saved
    } == {key: [value] for key, value in lyrics.items()}


@pytest.mark.parametrize("edited", [["新しい"], None], ids=["replace", "remove"])
def test_edited_lyrics_leave_one_field(service, edited):
    path = vorbis_file(service, "words.flac", lyrics="古い", unsyncedlyrics="古い")
    result = stage_and_commit(service, {"words.flac": {"lyrics": edited}})
    assert result["progress"] == {"written": 1, "failed": 0}, result
    saved = FLAC(path)
    assert "unsyncedlyrics" not in saved
    assert saved.get("lyrics") == edited


def test_workspace_counts_drafts_that_were_not_saved(service):
    folder = service.root / "album"
    folder.mkdir()
    for path in [path for path in service.root.iterdir() if path.is_file()]:
        path.rename(folder / path.name)
    service.scan()
    files = sorted(service.files(), key=lambda row: row["path"])
    album = files[0]["group_id"]
    ids = [row["id"] for row in files if row["group_id"] == album]
    service.request(
        "workspaces/default/items",
        "POST",
        {"action": "add_album", "album": album, "revision": 0},
    )

    def unsaved():
        items = service.request("album-workspaces/default")["items"]
        return next(item["unsaved"] for item in items if item["id"] == album)

    for file_id in ids:
        service.edit(service.request("files/" + file_id), {"title": ["Later"]})
    assert unsaved() == 0
    locked = service.root / files[0]["path"]  # one of the two tracks
    locked.chmod(0o444)
    plan = service.request("changes/preview", "POST", {"files": ids})["plan"]
    result = service.job("changes/commit", {"plan": plan, "key": "locked-commit"})
    assert result["progress"]["failed"] == 1, result
    assert result["items"][0]["state"] == "failed"
    assert unsaved() == 1
    locked.chmod(0o644)
    service.scan()
    row = service.request("files/" + files[0]["id"])
    service.request(
        "files/" + row["id"] + "/edits",
        "PATCH",
        {
            "revision": row["revision"],
            "edit_revision": row["edit_revision"],
            "patch": {},
            "rebase": True,
        },
    )
    plan = service.request("changes/preview", "POST", {"files": [row["id"]]})["plan"]
    service.job("changes/commit", {"plan": plan, "key": "unlocked-commit"})
    assert unsaved() == 0


def test_read_only_folder_is_named_in_the_save_error(service):
    service.stop()
    service.start(
        bootstrap="""
import errno
from picarr.__main__ import main
from picarr.media import Media

def read_only(*args, **kwargs):
    raise OSError(errno.EROFS, "Read-only file system")

Media.prepare = read_only
main()
"""
    )
    service.scan()
    row = service.request("files/" + service.files()[0]["id"])
    service.edit(row, {"title": ["Nowhere"]})
    plan = service.request("changes/preview", "POST", {"files": [row["id"]]})["plan"]
    result = service.job("changes/commit", {"plan": plan, "key": "read-only-commit"})
    assert "read-only" in result["items"][0]["error"], result


def test_picard_options_round_trip_and_validation(service):
    pages = service.request("settings/picard")["pages"]
    items = {
        item["name"]: item
        for page in pages
        for group in page["groups"]
        for item in group["items"]
    }
    assert items["release_ars"]["value"] is True
    assert items["standardize_artist_names"]["value"] == "variations"
    changes = {"use_genres": True, "max_genres": 3, "translation_locales": ["ja"]}
    saved = service.request("settings/picard", "POST", changes)["pages"]
    assert [
        item["value"]
        for page in saved
        for group in page["groups"]
        for item in group["items"]
        if item["name"] in changes
    ] == [["ja"], True, 3]
    for invalid in (
        {"max_genres": 0},
        {"use_genres": "yes"},
        {"ignore_regex": "("},
        {"server_host": "http://example.org"},
        {"unknown": 1},
        {},
    ):
        service.request("settings/picard", "POST", invalid, status=400)
    service.stop()
    service.start()
    reset = service.request("settings/picard", "POST", {"max_genres": None})["pages"]
    assert [
        item["value"]
        for page in reset
        for group in page["groups"]
        for item in group["items"]
        if item["name"] in {"use_genres", "max_genres"}
    ] == [True, 5]
    assert "picard:use_genres" not in service.request("settings")["preferences"]


def test_scan_and_save_options_are_honoured(service):
    (service.root / ".hidden").mkdir()
    shutil.copyfile(FIXTURES / "test.flac", service.root / ".hidden" / "a.flac")
    (service.root / "Skip me").mkdir()
    shutil.copyfile(FIXTURES / "test.flac", service.root / "Skip me" / "b.flac")
    service.request(
        "settings/picard",
        "POST",
        {"ignore_hidden_files": True, "ignore_regex": "^Skip me/"},
    )
    assert service.scan()["progress"]["read"] == 2
    path = service.root / "日本語-test.flac"
    os.utime(path, ns=(1_000_000_000_000_000_000, 1_000_000_000_000_000_000))
    service.scan()
    listed = next(item for item in service.files() if item["path"] == path.name)
    row = service.request("files/" + listed["id"])

    def commit(key):
        plan = service.request("changes/preview", "POST", {"files": [row["id"]]})
        return service.job("changes/commit", {"plan": plan["plan"], "key": key})

    service.request("settings/picard", "POST", {"enable_tag_saving": False})
    service.edit(row, {"title": ["Blocked"]})
    blocked = commit("options-blocked-1")
    assert blocked["progress"] == {"written": 0, "failed": 1}, blocked
    assert path.stat().st_mtime_ns == 1_000_000_000_000_000_000
    service.request(
        "settings/picard",
        "POST",
        {"enable_tag_saving": True, "preserve_timestamps": True},
    )
    saved = commit("options-allowed-1")
    assert saved["progress"] == {"written": 1, "failed": 0}, saved
    assert FLAC(path)["title"] == ["Blocked"]
    assert path.stat().st_mtime_ns == 1_000_000_000_000_000_000


@pytest.mark.parametrize("version", ["2.3", "2.4"])
def test_rich_musicbrainz_tags_survive_every_id3_version(service, version):
    service.request("settings", "POST", {"id3_tag_version": version})
    service.scan()
    listed = next(item for item in service.files() if item["path"].endswith(".mp3"))
    row = service.request("files/" + listed["id"])
    patch = {
        "artists": ["First", "Second"],
        "artist": ["First feat. Second"],
        "musicbrainz_artistid": ["a", "b"],
        "isrc": ["JPXX01234567", "JPXX01234568"],
        "originaldate": ["2021-09-15"],
        "originalyear": ["2021"],
        "date": ["2021-09-15"],
        "genre": ["J-Pop", "Rock"],
        "composer": ["One", "Two"],
        "lyricist": ["Three"],
        "producer": ["Four", "Five"],
        "performer:drums (drum set)": ["Six"],
        "writer": ["Seven", "Eight"],
        "tracknumber": ["1"],
        "totaltracks": ["9"],
        "discnumber": ["1"],
        "totaldiscs": ["2"],
        "releasetype": ["album", "compilation"],
    }
    service.edit(row, patch)
    plan = service.request("changes/preview", "POST", {"files": [row["id"]]})
    done = service.job(
        "changes/commit", {"plan": plan["plan"], "key": "rich-tags-" + version}
    )
    failures = service.request(f"jobs/{done['id']}")["items"]
    assert done["progress"] == {"written": 1, "failed": 0}, failures


def test_metadata_options_shape_musicbrainz_tags(service):
    service.stop()
    artist = {
        "id": "90000000-0000-0000-0000-0000000000aa",
        "name": "米津玄師",
        "sort-name": "Yonezu, Kenshi",
        "aliases": [
            {
                "name": "Kenshi Yonezu",
                "sort-name": "Yonezu, Kenshi",
                "locale": "en",
                "primary": True,
                "type": "Artist name",
            }
        ],
        "genres": [{"name": "j-pop", "count": 4}],
    }
    credit = [{"name": "米津玄師", "joinphrase": "", "artist": artist}]
    composer = {
        "type": "composer",
        "target-type": "artist",
        "direction": "backward",
        "attributes": [],
        "artist": {"id": "90000000-0000-0000-0000-0000000000bb", "name": "Writer"}
        | {"sort-name": "Writer"},
    }
    recording = {
        "id": "90000000-0000-0000-0000-0000000000cc",
        "title": "Song",
        "artist-credit": credit,
        "isrcs": ["JPXX01234567"],
    }
    release = {
        "id": "90000000-0000-0000-0000-0000000000dd",
        "title": "Album",
        "artist-credit": credit,
        "release-group": {
            "id": "90000000-0000-0000-0000-0000000000ee",
            "title": "Album",
            "primary-type": "Album",
            "first-release-date": "2020-08-05",
            "artist-credit": credit,
            "genres": [{"name": "rock", "count": 5}, {"name": "pop", "count": 1}],
        },
        "media": [
            {
                "position": 1,
                "format": "CD",
                "track-count": 1,
                "tracks": [
                    {
                        "id": "90000000-0000-0000-0000-0000000000ff",
                        "position": 1,
                        "number": "1",
                        "title": "Song",
                        "artist-credit": credit,
                        "recording": recording,
                    }
                ],
            }
        ],
    }
    service.start(
        bootstrap=f"""
from picarr.providers import Providers
from picarr.__main__ import main
release = {release!r}
relation = {composer!r}
def provider(self, job, route, query):
    if route == "/recording":
        return {{"recording-count": 1, "recordings": [
            {{"id": release["media"][0]["tracks"][0]["recording"]["id"],
              "relations": [relation]}}]}}
    return release
Providers.musicbrainz = provider
main()
"""
    )

    def proposed():
        done = service.job("matches", {"action": "release", "mbid": release["id"]})
        assert done["state"] == "done", done
        return done["progress"]["tracks"][0]["tags"]

    plain = proposed()
    assert plain["artist"] == ["米津玄師"]
    assert plain["isrc"] == ["JPXX01234567"]
    assert plain["releasetype"] == ["album"]
    assert plain["originaldate"] == ["2020-08-05"]
    assert "genre" not in plain and "composer" not in plain
    service.request(
        "settings/picard",
        "POST",
        {
            "translate_artist_names": True,
            "use_genres": True,
            "min_genre_usage": 50,
            "join_genres": "; ",
            "track_ars": True,
        },
    )
    rich = proposed()
    assert rich["artist"] == ["Kenshi Yonezu"]
    assert rich["genre"] == ["Rock"]
    assert rich["composer"] == ["Writer"]


def test_cover_files_and_moves_follow_picard_options(service):
    service.scan()
    listed = next(item for item in service.files() if item["path"].endswith(".flac"))
    row = service.request("files/" + listed["id"])
    service.request(
        "settings/picard",
        "POST",
        {
            "save_images_to_files": True,
            "cover_image_filename": "%album% front",
            "move_additional_files": True,
            "move_additional_files_pattern": "*.png *.log",
        },
    )
    for invalid in ("../cover", "a/b", "$rreplace(x,y,z)", " . "):
        service.request(
            "settings/picard", "POST", {"cover_image_filename": invalid}, status=400
        )
    folder = service.root / "Old"
    folder.mkdir()
    for name in ("日本語-test.flac", "日本語-test.mp3"):
        (service.root / name).rename(folder / name)
    (folder / "rip.log").write_text("log")
    (folder / "keep.txt").write_text("text")
    service.scan()
    rows = {
        item["path"]: item for item in service.files() if item["state"] == "available"
    }
    row = service.request("files/" + rows["Old/日本語-test.flac"]["id"])
    service.edit(row, {"album": ["My/Album"]})
    plan = service.request("changes/preview", "POST", {"files": [row["id"]]})
    saved = service.job(
        "changes/commit", {"plan": plan["plan"], "key": "cover-files-1"}
    )
    assert saved["progress"] == {"written": 1, "failed": 0}, saved
    cover = folder / "My_Album front.png"
    assert cover.read_bytes() == FLAC(folder / "日本語-test.flac").pictures[0].data

    def move(path, script, key):
        current = next(item for item in service.files() if item["path"] == path)
        named = service.job(
            "naming/preview", {"script": script, "move": True, "files": [current["id"]]}
        )
        assert named["state"] == "done", named
        done = service.job(
            "changes/commit", {"plan": named["progress"]["plan"], "key": key}
        )
        assert done["progress"] == {"written": 1, "failed": 0}, done

    move("Old/日本語-test.flac", "New/one", "cover-move-1")
    # Another audio file is still in the folder, so nothing else moves yet.
    assert cover.exists() and (folder / "rip.log").exists()
    move("Old/日本語-test.mp3", "New/two", "cover-move-2")
    assert sorted(path.name for path in (service.root / "New").iterdir()) == [
        "My_Album front.png",
        "one.flac",
        "rip.log",
        "two.mp3",
    ]
    # The folder still holds a file the pattern does not match.
    assert [path.name for path in folder.iterdir()] == ["keep.txt"]
    (folder / "keep.txt").unlink()
    move("New/one.flac", "Deeper/er/one", "cover-move-3")
    move("New/two.mp3", "Deeper/er/two", "cover-move-4")
    assert not (service.root / "New").exists()


@pytest.mark.parametrize("embed", [True, False])
def test_embedding_options_keep_saves_verified(service, embed):
    service.scan()
    listed = next(item for item in service.files() if item["path"].endswith(".flac"))
    path = service.root / listed["path"]
    audio = FLAC(path)
    back = Picture()
    back.data = audio.pictures[0].data + b"back"
    back.type, back.mime, back.width, back.height = 4, "image/png", 1, 1
    audio.add_picture(back)
    audio.save()
    original = [picture.data for picture in FLAC(path).pictures]
    service.request(
        "settings/picard",
        "POST",
        {"save_images_to_tags": embed, "embed_only_one_front_image": True},
    )
    service.scan()
    row = service.request("files/" + listed["id"])
    service.edit(row, {"title": ["Embedding"]})
    plan = service.request("changes/preview", "POST", {"files": [row["id"]]})
    saved = service.job(
        "changes/commit", {"plan": plan["plan"], "key": f"embedding-{int(embed)}"}
    )
    assert saved["progress"] == {"written": 1, "failed": 0}, saved
    pictures = [picture.data for picture in FLAC(path).pictures]
    # Embedding only the front drops the back cover; not embedding changes none.
    assert pictures == (original[:1] if embed else original)


def test_playback_ranges_and_file_information(service):
    service.scan()
    listed = next(item for item in service.files() if item["path"].endswith(".flac"))
    content = (service.root / listed["path"]).read_bytes()
    info = service.request(f"files/{listed['id']}/info")
    assert info["format"] == "FLAC" and info["playable"]
    assert info["size"] == len(content) and info["sample_rate"] == 44100
    url = f"http://127.0.0.1:{service.port}/api/v1/files/{listed['id']}/audio"

    def fetch(range_header=None):
        headers = {"Range": range_header} if range_header else {}
        try:
            with urlopen(Request(url, headers=headers), timeout=3) as response:
                return response.status, response.headers, response.read()
        except HTTPError as exc:
            return exc.code, exc.headers, exc.read()

    status, headers, body = fetch()
    assert (status, body) == (200, content)
    assert headers["Content-Type"] == "audio/flac"
    for wanted, expected in (
        ("bytes=10-19", content[10:20]),
        ("bytes=100-", content[100:]),
        ("bytes=-7", content[-7:]),
    ):
        status, headers, body = fetch(wanted)
        assert (status, body) == (206, expected), wanted
    assert fetch(f"bytes={len(content)}-")[0] == 416
    cover = f"http://127.0.0.1:{service.port}/api/v1/files/{listed['id']}/cover"
    with urlopen(cover, timeout=3) as response:
        assert response.headers["Content-Type"] == "image/png"
        assert response.read() == FLAC(service.root / listed["path"]).pictures[0].data
    # A file swapped for a link must not lead outside the library.
    path = service.root / listed["path"]
    path.unlink()
    path.symlink_to("/etc/hostname")
    assert fetch()[0] == 404


def test_tags_from_file_names_preview_and_stage(service):
    folder = service.root / "Some_Artist" / "Album"
    folder.mkdir(parents=True)
    shutil.copyfile(FIXTURES / "test.flac", folder / "07 - A_Song.flac")
    service.scan()
    target = next(
        item for item in service.files() if item["path"].endswith("Song.flac")
    )
    other = next(item for item in service.files() if item["id"] != target["id"])
    body = {
        "files": [target["id"], other["id"]],
        "format": "%artist%/%album%/%tracknumber% - %title%",
        "replace_underscores": True,
        "apply": False,
    }
    preview = service.request("edits/from-filenames", "POST", body)
    assert preview["staged"] == 0
    assert preview["items"][0]["patch"] == {
        "artist": ["Some Artist"],
        "album": ["Album"],
        "tracknumber": ["7"],
        "title": ["A Song"],
    }
    assert preview["items"][1] == {
        "id": other["id"],
        "path": other["path"],
        "matched": False,
        "patch": {},
    }
    assert service.request("files/" + target["id"])["patch"] == {}
    for invalid in ("plain", "%title%%artist%", "%a% %b% %c% %d% %e% %f% %g%", ""):
        service.request(
            "edits/from-filenames", "POST", body | {"format": invalid}, status=400
        )
    staged = service.request("edits/from-filenames", "POST", body | {"apply": True})
    assert staged["staged"] == 1
    assert service.request("files/" + target["id"])["patch"]["title"] == ["A Song"]
    assert FLAC(folder / "07 - A_Song.flac").get("title") != ["A Song"]


def test_cover_search_falls_back_to_the_release_group(service):
    service.stop()
    image = service.root.parent / "group.png"
    image.write_bytes(
        base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP436AAAAQhAaBNvzKQAAAAAElFTkSuQmCC"
        )
    )
    service.start(
        bootstrap=f"""
import os
from pathlib import Path
os.environ["PICARR_CONTACT"] = "test@example.invalid"
from picarr import cover_archive
from picarr.providers import Providers
from picarr.__main__ import main
def manifest(release, contact, resolution="500", *, entity="release"):
    if entity != "release-group":
        return []
    return [{{"url": "https://coverartarchive.org/x", "label": "Front", "front": True}}]
cover_archive.manifest = manifest
cover_archive.fetch = lambda *args: Path({str(image)!r}).read_bytes()
Providers.musicbrainz = lambda self, job, route, query: {{
    "release-group": {{"id": "90000000-0000-0000-0000-000000000002"}}
}}
main()
"""
    )
    done = service.job(
        "artwork/preview", {"release": "90000000-0000-0000-0000-000000000001"}
    )
    assert done["state"] == "done", done
    assert [item["label"] for item in done["progress"]["covers"]] == [
        "Front (release group)"
    ]


def test_identifier_search_and_release_seed(service):
    service.stop()
    service.start(
        bootstrap="""
from picarr.providers import Providers
from picarr.__main__ import main
def provider(self, job, route, query):
    if route == "/isrc/JPAB02000001":
        return {"recordings": [{"id": "90000000-0000-0000-0000-000000000001",
                                "title": "Found by ISRC"}]}
    if route.startswith("/discid/"):
        return {"releases": [{"id": "90000000-0000-0000-0000-000000000002",
                              "title": "Found by disc"}]}
    return {"releases": []}
Providers.musicbrainz = provider
main()
"""
    )
    audio = FLAC(service.root / "日本語-test.flac")
    audio["album"], audio["title"], audio["date"] = "Seed Album", "One", "2001-02-03"
    audio.save()
    service.scan()
    for query, entity, title in (
        ("jp-ab0-20-00001", "recording", "Found by ISRC"),
        ("lwHl8fGzJyLXQR33ug60E8jhf4k-", "release", "Found by disc"),
    ):
        done = service.job(
            "matches", {"action": "search", "entity": "release", "query": query}
        )
        assert [
            (item["entity"], item["title"]) for item in done["progress"]["candidates"]
        ] == [(entity, title)]
    album = next(
        item
        for item in service.request("library/albums?all=1")["items"]
        if item["title"] == "Seed Album"
    )
    fields = service.request(f"albums/{album['id']}/seed")["fields"]
    assert fields["name"] == album["title"]
    assert fields["mediums.0.track.0.name"] == "One"
    assert fields["events.0.date.month"] == "02"
    assert int(fields["mediums.0.track.0.length"]) > 0


def test_all_editions_of_a_release_group(service):
    service.stop()
    service.start(
        bootstrap="""
from picarr.providers import Providers
from picarr.__main__ import main
def provider(self, job, route, query):
    assert route == "/release" and query["release-group"].endswith("9"), query
    return {"release-count": 2, "releases": [
        {"id": "90000000-0000-0000-0000-000000000002", "title": "Later",
         "date": "2010", "media": [{"format": "CD", "track-count": 9},
                                   {"format": "DVD", "track-count": 3}]},
        {"id": "90000000-0000-0000-0000-000000000001", "title": "First",
         "date": "2001-05-01", "country": "JP"},
    ]}
Providers.musicbrainz = provider
main()
"""
    )
    done = service.job(
        "matches",
        {"action": "versions", "mbid": "90000000-0000-0000-0000-000000000009"},
    )
    assert done["state"] == "done", done
    assert done["progress"]["total"] == 2
    first, later = done["progress"]["versions"]
    assert (first["title"], first["country"]) == ("First", "JP")
    assert (later["format"], later["count"]) == ("CD + DVD", 12)


def test_trash_and_restore(service):
    service.scan()
    listed = service.request("library/files")["items"][0]
    original = service.root / listed["path"]
    content = original.read_bytes()
    done = service.job("files/trash", {"files": [listed["id"]]})
    assert done["state"] == "done", done
    assert not original.exists()
    assert listed["id"] not in [
        item["id"] for item in service.request("library/files")["items"]
    ]
    (item,) = service.request("trash")["items"]
    assert item["path"] == listed["path"]
    assert (service.root / ".picarr-trash" / item["entry"]).read_bytes() == content
    # A rescan must not index what is in the trash.
    service.scan()
    assert all(
        ".picarr-trash" not in entry["path"]
        for entry in service.request("library/files")["items"]
    )

    done = service.job("trash/restore", {"items": [item]})
    assert done["state"] == "done", done
    assert original.read_bytes() == content
    assert service.request("trash")["items"] == []
    assert listed["path"] in [
        e["path"] for e in service.request("library/files")["items"]
    ]


def test_trash_never_overwrites_or_leaves_the_root(service):
    service.scan()
    listed = service.request("library/files")["items"][0]
    original = service.root / listed["path"]
    service.job("files/trash", {"files": [listed["id"]]})
    (item,) = service.request("trash")["items"]
    original.write_bytes(b"something newer")
    done = service.job("trash/restore", {"items": [item]})
    assert done["state"] == "failed", done
    assert original.read_bytes() == b"something newer"
    escape = item | {"entry": "x/../../outside.flac"}
    assert service.job("trash/restore", {"items": [escape]})["state"] == "failed"


def test_multiple_choice_and_character_options(service):
    audio = FLAC(service.root / "日本語-test.flac")
    audio["title"] = "Who: me?"
    audio.save()
    service.scan()

    def options():
        return {
            item["name"]: item
            for page in service.request("settings/picard")["pages"]
            for group in page["groups"]
            for item in group["items"]
        }

    before = options()
    assert before["script_exceptions"]["value"] == []
    table = before["win_compat_replacements"]["value"]
    assert table["?"] == "_"
    service.request(
        "settings/picard",
        "POST",
        {
            "script_exceptions": ["LATIN", "HANGUL"],
            "disable_date_sanitization_formats": ["vorbis"],
            "win_compat_replacements": table | {"?": "", ":": "-"},
        },
    )
    after = options()
    assert after["script_exceptions"]["value"] == ["LATIN", "HANGUL"]
    assert after["win_compat_replacements"]["value"][":"] == "-"
    for bad in (
        {"script_exceptions": ["KLINGON"]},
        {"win_compat_replacements": table | {"?": "/"}},
        {"win_compat_replacements": table | {"?": ":"}},
        {"win_compat_replacements": {"?": "_"}},
    ):
        service.request("settings/picard", "POST", bad, status=400)
    # The character table reaches naming scripts.
    listed = next(
        item
        for item in service.request("library/files")["items"]
        if item["path"] == "日本語-test.flac"
    )
    preview = service.job(
        "naming/preview",
        {"script": "%title%", "files": [listed["id"]], "move": True},
    )
    assert preview["state"] == "done", preview
    assert "Who- me" in json.dumps(preview["progress"])


def test_discouraged_release_types_rank_lower(service):
    from picarr.album_match import compare_album

    release = {"id": "r", "title": "Album", "artist": "Artist", "types": ["Live"]}
    track = {"tags": {"title": ["Song"]}, "duration": 180_000}
    local = [{"tags": {"title": ["Song"], "album": ["Album"]}, "duration": 180_000}]
    plain = compare_album(local, release, [track], {})
    avoided = compare_album(local, release, [track], {"discouraged": ["live"]})
    assert avoided["ranking_score"] < plain["ranking_score"]
    assert avoided["compatibility"] == plain["compatibility"]
    assert "A release type you discourage" in avoided["reasons"]

    service.request(
        "album-preferences",
        "POST",
        {
            "countries": [],
            "formats": [],
            "statuses": [],
            "types": [],
            "discouraged": ["Live"],
        },
    )
    assert service.request("album-preferences")["discouraged"] == ["Live"]


def test_lookup_from_a_rip_log(service):
    service.stop()
    service.start(
        bootstrap="""
from picarr.providers import Providers
from picarr.__main__ import main
def provider(self, job, route, query):
    assert route.startswith("/discid/") and query["toc"].startswith("1 2 "), query
    return {"releases": [{"id": "90000000-0000-0000-0000-000000000001",
                          "title": "From the log"}]}
Providers.musicbrainz = provider
main()
"""
    )
    folder = service.root / "Ripped"
    folder.mkdir()
    audio = next(service.root.glob("*.flac"))
    (folder / "01.flac").write_bytes(audio.read_bytes())
    (folder / "rip.log").write_text(
        "Exact Audio Copy V1.0\n\nTOC of the extracted CD\n\n"
        "     Track |   Start  |  Length  | Start sector | End sector\n"
        "    ---------------------------------------------------------\n"
        "        1  |  0:00.00 |  4:00.00 |         0    |    17999\n"
        "        2  |  4:00.00 |  3:00.00 |     18000    |    31499\n\n"
    )
    service.scan()
    listed = next(
        item
        for item in service.request("library/files")["items"]
        if item["path"] == "Ripped/01.flac"
    )
    done = service.job("matches", {"action": "cdlog", "files": [listed["id"]]})
    assert done["state"] == "done", done
    assert [item["title"] for item in done["progress"]["candidates"]] == [
        "From the log"
    ]

    (folder / "rip.log").write_text("not a rip log\n")
    done = service.job("matches", {"action": "cdlog", "files": [listed["id"]]})
    assert done["state"] == "failed" and "rip log" in done["error"], done


def test_option_profiles(service):
    def option(name):
        return next(
            item["value"]
            for page in service.request("settings/picard")["pages"]
            for group in page["groups"]
            for item in group["items"]
            if item["name"] == name
        )

    def profile(action, name, status=200):
        return service.request(
            "settings/profiles", "POST", {"action": action, "name": name}, status
        )

    assert profile("save", "Plain")["profiles"] == ["Plain"]
    service.request("settings/picard", "POST", {"max_genres": 2})
    service.request("settings", "POST", {"minimum_compatibility": 90})
    profile("save", "Strict")

    profile("apply", "Plain")
    assert option("max_genres") != 2
    preferences = service.request("settings")["preferences"]
    assert preferences["minimum_compatibility"] == 79
    assert "profile:Strict" not in preferences
    profile("apply", "Strict")
    assert option("max_genres") == 2
    assert service.request("settings")["preferences"]["minimum_compatibility"] == 90

    assert profile("delete", "Plain")["profiles"] == ["Strict"]
    profile("apply", "Plain", status=404)
    profile("save", " ", status=400)


def test_cover_links_come_between_release_and_release_group(service):
    service.stop()
    image = service.root.parent / "linked.png"
    image.write_bytes(
        base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP436AAAAQhAaBNvzKQAAAAAElFTkSuQmCC"
        )
    )
    service.start(
        bootstrap=f"""
import os
from pathlib import Path
os.environ["PICARR_CONTACT"] = "test@example.invalid"
from picarr import cover_archive
from picarr.providers import Providers
from picarr.__main__ import main
def image(url, *args):
    if "broken" in url:
        raise ValueError("no")
    return Path({str(image)!r}).read_bytes()
def manifest(release, contact, resolution="500", *, entity="release"):
    if entity == "release":
        return [{{"url": "https://archive.org/back", "label": "Back", "front": False}}]
    return [{{"url": "https://archive.org/group", "label": "Front", "front": True}}]
def provider(self, job, route, query):
    assert "url-rels" in query["inc"], query
    host = "broken.example" if route.endswith("2") else "shop.example"
    return {{
        "release-group": {{"id": "90000000-0000-0000-0000-000000000009"}},
        "relations": [
            {{"target-type": "url", "type": "discography entry",
              "url": {{"resource": "https://other.example/page"}}}},
            {{"target-type": "url", "type": "cover art link",
              "url": {{"resource": "http://" + host + "/cover.jpg"}}}},
        ],
    }}
cover_archive.manifest = manifest
cover_archive.fetch = image
cover_archive.fetch_linked = image
Providers.musicbrainz = provider
main()
"""
    )

    def covers(release):
        done = service.job("artwork/preview", {"release": release})
        assert done["state"] == "done", done
        return [
            (item["label"], item.get("source")) for item in done["progress"]["covers"]
        ]

    assert covers("90000000-0000-0000-0000-000000000001") == [
        ("Back", None),
        ("Front", "Linked from shop.example"),
    ]
    # A link that fails to download leaves the release group as the fallback.
    assert covers("90000000-0000-0000-0000-000000000002") == [
        ("Back", None),
        ("Front (release group)", None),
    ]


def test_linked_covers_stay_private_and_public(monkeypatch):
    from picarr import cover_archive

    assert (
        cover_archive.linked_covers(
            {
                "relations": [
                    {
                        "target-type": "url",
                        "type": "has_cover_art_at",
                        "url": {"resource": "file:///etc/passwd"},
                    }
                ]
            }
        )
        == []
    )
    with pytest.raises(ValueError, match="no public address"):
        cover_archive.fetch_linked(
            "https://127.0.0.1/cover.jpg", 100, {"image/jpeg"}, "me@example.invalid"
        )

    sent = {}

    class Connection:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, method, path, headers):
            sent.update(headers)
            raise OSError("stop here")

        def close(self):
            pass

    monkeypatch.setattr(cover_archive.http.client, "HTTPSConnection", Connection)
    monkeypatch.setattr(
        cover_archive.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(None, None, None, None, ("93.184.215.14", 443))],
    )
    with pytest.raises(OSError):
        cover_archive.fetch_linked(
            "https://shop.example/c.jpg", 100, {"image/jpeg"}, "me@example.invalid"
        )
    assert sent["User-Agent"] == "Picarr/0.1"
    # The ordinary archive requests still refuse unknown hosts.
    with pytest.raises(ValueError, match="unsupported image location"):
        cover_archive.fetch(
            "https://shop.example/c.jpg", 100, {"image/jpeg"}, "me@example.invalid"
        )
