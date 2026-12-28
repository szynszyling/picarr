# SPDX-License-Identifier: GPL-2.0-or-later
import argparse
import fcntl
import json
import logging
import os
import signal
import threading
from pathlib import Path

from .http import Server
from .media import Media
from .store import Store
from .worker import Worker

LOGGER = logging.getLogger(__name__)


def main():
    parser = argparse.ArgumentParser(description="Picarr music library")
    parser.add_argument("--bind", default=os.environ.get("PICARR_BIND", "127.0.0.1"))
    parser.add_argument(
        "--port", type=int, default=int(os.environ.get("PICARR_PORT", "8080"))
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    os.umask(0o077)
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    state = Path(os.environ.get("PICARR_DATA", "./data")).absolute()
    config = Path(os.environ.get("PICARR_CONFIG", str(state / "config"))).absolute()
    artwork = Path(os.environ.get("PICARR_ARTWORK", str(state / "artwork"))).absolute()
    for location in (state, artwork, config):
        location.mkdir(parents=True, exist_ok=True)
    roots = {}
    for key, value in json.loads(os.environ.get("PICARR_ROOTS", "{}")).items():
        path = Path(value)
        if not path.is_absolute() or path == Path("/") or ".." in path.parts:
            parser.error("Configure explicit absolute music root paths.")
        if any(
            path == other or path in other.parents or other in path.parents
            for other in (state, config, artwork, *(Path(p) for _, p in roots.values()))
        ):
            parser.error(
                "Music roots cannot overlap each other or the data directories."
            )
        roots[key] = (key, str(path))

    def secret(name):
        filename = os.environ.get(name + "_FILE")
        return (
            Path(filename).read_text().strip() if filename else os.environ.get(name, "")
        )

    password = secret("PICARR_PASSWORD")
    allow_lan_demo = os.environ.get("PICARR_ALLOW_UNAUTHENTICATED_LAN") == "1"
    if (
        args.bind not in {"127.0.0.1", "::1", "localhost"}
        and not password
        and not allow_lan_demo
    ):
        parser.error(
            "Set a password for a non-loopback listener, or explicitly enable an unauthenticated LAN demo."
        )
    with (state / "owner.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        store = Store(state / "picarr.sqlite3")
        media = Media(config / "picard.ini", artwork)
        stopped = threading.Event()
        worker = Worker(store, media, roots, stopped)
        allowed_hosts = os.environ.get("PICARR_ALLOWED_HOSTS", "").split(",")
        server = Server(
            (args.bind, args.port),
            store,
            roots,
            artwork,
            password,
            [host.strip().lower() for host in allowed_hosts if host.strip()],
        )
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stopped.set())
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        LOGGER.info("Picarr listening on %s:%s", *server.server_address)
        try:
            while not stopped.is_set():
                media.tagger.processEvents()
                if not worker.step():
                    stopped.wait(0.1)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
            media.tagger.run_cleanup()
            store.close()


if __name__ == "__main__":
    main()
