# SPDX-License-Identifier: GPL-2.0-or-later
"""A reversible trash folder inside each music root.

Picard moves deleted files to the desktop trash. A server has none, so files are
renamed into ``.picarr-trash`` on the same filesystem, keeping their relative
path. Nothing here deletes audio.
"""

import os
from pathlib import Path

from .media import directory, opened, rename_exclusive

TRASH = ".picarr-trash"


def _prefixes(parts):
    return {"/".join(parts[:end]) for end in range(1, len(parts) + 1)}


def _rename(root, identity, source_parts, target_parts, name):
    """Rename one regular file between folders of a root, never overwriting."""
    with directory(root, source_parts, identity) as source:
        with opened(source, name):
            pass
        with directory(
            root, target_parts, identity, _prefixes(target_parts)
        ) as destination:
            rename_exclusive(source, name, destination, name)
            os.fsync(destination)
            os.fsync(source)


def move(root, identity, relative, batch):
    *folders, name = Path(relative).parts
    _rename(root, identity, tuple(folders), (TRASH, batch, *folders), name)


def restore(root, identity, entry):
    """Put a trashed file back where it was; ``entry`` is ``batch/original/path``."""
    parts = entry.split("/")
    if len(parts) < 2:
        raise ValueError("Unknown trash entry.")
    batch, *folders, name = parts
    _rename(root, identity, (TRASH, batch, *folders), tuple(folders), name)
    # Remove the folders this left empty inside the trash.
    emptied = (batch, *folders)
    for depth in range(len(emptied), 0, -1):
        try:
            with directory(root, (TRASH, *emptied[: depth - 1]), identity) as parent:
                os.rmdir(emptied[depth - 1], dir_fd=parent)
        except OSError:
            break


def entries(root, identity, limit=500):
    """``(entry, original path)`` pairs, newest batch first."""
    found = []
    try:
        with directory(root, (TRASH,), identity) as fd:
            for folder, _, files, _ in os.fwalk(".", dir_fd=fd):
                for name in files:
                    entry = Path(folder, name).as_posix()
                    if "/" in entry:
                        found.append((entry, entry.partition("/")[2]))
    except FileNotFoundError:
        return []
    return sorted(found, reverse=True)[:limit]
