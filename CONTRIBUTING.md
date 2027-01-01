# Contributing

Bug reports and pull requests are welcome. For anything large, open an issue first.

## Set up

Picarr needs Linux and Python 3.10 or later.

```bash
git clone --recurse-submodules https://github.com/szynszyling/picarr.git
cd picarr
python3 -m venv .venv
.venv/bin/pip install --require-hashes -r picard/requirements.txt -r picarr/requirements-search.txt
.venv/bin/pip install pytest==9.2.0 ruff==0.17.8
```

Install `libdiscid` and `fpcalc` (Debian: `libdiscid0 libchromaprint-tools`) for disc ID and fingerprint features.

To run it against throwaway copies of Picard's test files:

```bash
demo="$(mktemp -d)"
mkdir "$demo/music"
cp picard/test/data/test.{mp3,flac} "$demo/music/"
PICARR_DATA="$demo/state" XDG_CACHE_HOME="$demo/cache" \
PICARR_ROOTS="{\"Test library\":\"$demo/music\"}" \
PYTHONPATH=picard .venv/bin/python -m picarr
```

Then open <http://127.0.0.1:8080> and scan the library from **Activity**.

## Before sending a change

```bash
PYTHONPATH=picard QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests
.venv/bin/ruff check picarr tests
.venv/bin/ruff format --check picarr tests
node --check picarr/static/app.js
node --check picarr/static/desktop.js
```

- Tests must only write to temporary copies, and must not call real online services.
- Leave the `picard/` submodule unmodified.
- The interface is plain JavaScript with no build step. The first line of `picarr/static/style.css` is prebuilt Tailwind, so only classes already in it work; put new styles at the end of the file.
- The interface is designed for phones first.

## Benchmarks

`PYTHONPATH=. .venv/bin/python tests/benchmark_index.py` times the index, and `PYTHONPATH=picard .venv/bin/python tests/benchmark_audio.py` times a scan.

## Licence

Contributions are accepted under GPL-2.0-or-later, the licence of the project.
