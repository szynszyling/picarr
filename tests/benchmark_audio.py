# SPDX-License-Identifier: GPL-2.0-or-later
"""Measure a small fixture scan using the integration test service."""

import argparse
import shutil
import tempfile
import time
from pathlib import Path

from test_picarr import FIXTURES, Service


def benchmark(pairs):
    with tempfile.TemporaryDirectory() as temporary:
        service = Service(Path(temporary))
        for index in range(pairs):
            for suffix in ("flac", "mp3"):
                shutil.copyfile(
                    FIXTURES / f"test.{suffix}", service.root / f"{index}.{suffix}"
                )
        print(
            "Combined fixture bytes",
            sum(path.stat().st_size for path in service.root.iterdir()),
        )
        try:
            start = time.perf_counter()
            service.start()
            print(
                "Startup readiness milliseconds",
                round((time.perf_counter() - start) * 1000, 1),
            )
            for mode in ("Initial scan", "Incremental scan"):
                start = time.perf_counter()
                scan = service.scan()
                print(
                    mode,
                    round((time.perf_counter() - start) * 1000, 1),
                    scan["progress"],
                )
            status = (
                Path(f"/proc/{service.process.pid}/status").read_text().splitlines()
            )
            print(next(line for line in status if line.startswith("VmHWM:")))
            service.stop()
            start = time.perf_counter()
            service.start()
            print(
                "Restart readiness milliseconds",
                round((time.perf_counter() - start) * 1000, 1),
            )
        finally:
            service.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pairs", type=int, default=100)
    args = parser.parse_args()
    benchmark(args.pairs)
