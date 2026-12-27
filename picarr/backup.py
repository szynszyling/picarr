# SPDX-License-Identifier: GPL-2.0-or-later
"""Make a consistent, verified SQLite backup without pausing Picarr."""

import argparse
import contextlib
import os
import sqlite3
import tempfile
from pathlib import Path

from .store import normalize


def backup(source, destination):
    source = source.resolve(strict=True)
    if destination.exists():
        raise FileExistsError(destination)
    descriptor, name = tempfile.mkstemp(
        prefix=".picarr-backup-", dir=destination.parent
    )
    os.close(descriptor)
    temporary = Path(name)
    try:
        with (
            contextlib.closing(
                sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)
            ) as live,
            contextlib.closing(sqlite3.connect(temporary)) as copy,
        ):
            copy.create_function("picarr_normalize", 1, normalize, deterministic=True)
            live.backup(copy, pages=128, sleep=0.1)
            if copy.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("The backup did not pass SQLite's consistency check.")
        with temporary.open("rb") as file:
            os.fsync(file.fileno())
        os.link(temporary, destination)
        parent = os.open(destination.parent, os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        temporary.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument(
        "--source",
        type=Path,
        default=Path(os.environ.get("PICARR_DATA", "./data")) / "picarr.sqlite3",
    )
    args = parser.parse_args()
    try:
        backup(args.source, args.destination)
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f"Backup failed: {exc}\n")


if __name__ == "__main__":
    main()
