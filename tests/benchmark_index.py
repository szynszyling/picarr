# SPDX-License-Identifier: GPL-2.0-or-later
"""Measure a synthetic index separately from audio tag reads."""

import argparse
import json
import platform
import resource
import statistics
import tempfile
import time
from pathlib import Path

from picarr.store import Store, dump


def benchmark(count):
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "index.sqlite3"
        start = time.perf_counter()
        store = Store(path)
        with store.connect(write=True) as db:
            db.execute("INSERT INTO roots(id,label) VALUES ('fixture','Fixture')")
            db.executemany(
                """INSERT INTO files(id,root,path,state,title,artist,album,search,group_id)
                   VALUES (?,'fixture',?,'available',?,'Artist',?,?,?)""",
                (
                    (
                        f"{i:032x}",
                        f"album-{i // 12}/track-{i}.flac",
                        f"Track {i}",
                        f"Album {i // 12}",
                        f"track {i} artist album {i // 12}",
                        f"{i // 12:064x}",
                    )
                    for i in range(count)
                ),
            )
            db.execute("""INSERT INTO albums(id,title,artist,search,count)
                       SELECT group_id,album,artist,lower(album || ' ' || artist),count(*)
                       FROM files GROUP BY group_id""")
        index_ms = (time.perf_counter() - start) * 1000
        start = time.perf_counter()
        store = Store(path)
        reopen_ms = (time.perf_counter() - start) * 1000
        result = {
            "rows": count,
            "seed_ms": round(index_ms, 1),
            "reopen_ms": round(reopen_ms, 1),
        }
        with store.connect() as db:
            for label, query in {
                "first_page": "",
                "selective": f"track {count - 1}",
                "miss": "absent",
            }.items():
                times = []
                for _ in range(10):
                    start = time.perf_counter()
                    rows = [
                        dict(row)
                        for row in db.execute(
                            """SELECT files.id,title,artist,album,art,path,files.state,roots.state AS root_state,
                           (patch IS NOT NULL OR art_patch IS NOT NULL) AS dirty
                           FROM files JOIN roots ON roots.id=files.root
                           WHERE files.id>? AND instr(search,?) ORDER BY files.id LIMIT 41""",
                            ("", query),
                        )
                    ]
                    times.append((time.perf_counter() - start) * 1000)
                result[label] = {
                    "median_ms": round(statistics.median(times), 2),
                    "page_bytes": len(dump(rows[:40]).encode()),
                }
        result["peak_rss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("rows", type=int, nargs="*", default=[10_000, 100_000])
    args = parser.parse_args()
    print(
        json.dumps(
            {
                "platform": platform.platform(),
                "results": [benchmark(n) for n in args.rows],
            },
            indent=2,
        )
    )
