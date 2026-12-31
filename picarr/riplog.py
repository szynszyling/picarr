# SPDX-License-Identifier: GPL-2.0-or-later
"""Disc IDs from the rip logs beside an album, read with Picard's parsers.

Picard looks a CD up from the drive or from an EAC, XLD, whipper, cyanrip,
dBpoweramp or SCSI TOC log. A server has no drive, so this covers the logs.
"""

import contextlib
import os
from pathlib import Path

import discid
from picard.disc.cyanriplog import toc_from_file as cyanrip
from picard.disc.dbpoweramplog import toc_from_file as dbpoweramp
from picard.disc.eaclog import toc_from_file as eac
from picard.disc.scsitoc import toc_from_file as scsitoc
from picard.disc.whipperlog import toc_from_file as whipper

from .media import directory, opened

READERS = (eac, whipper, cyanrip, dbpoweramp, scsitoc)
MAXIMUM = 2_000_000


def disc_from_log(path):
    """The disc described by one log file, or ``None``."""
    for reader in READERS:
        # Each parser rejects foreign logs in its own way.
        with contextlib.suppress(Exception):
            first, last, sectors, *offsets = reader(Path(path))
            return discid.put(first, last, sectors, offsets)
    return None


def discs(root, identity, folder, limit=10):
    """Distinct discs found in the ``*.log`` files of one folder, given as parts."""
    found = {}
    with directory(root, folder, identity) as parent:
        names = sorted(
            name for name in os.listdir(parent) if name.lower().endswith(".log")
        )
        for name in names[:limit]:
            try:
                with opened(parent, name) as (fd, info):
                    if info.st_size > MAXIMUM:
                        continue
                    disc = disc_from_log(f"/proc/self/fd/{fd}")
            except (OSError, ValueError):
                continue
            if disc:
                found[disc.id] = disc
    return list(found.values())
