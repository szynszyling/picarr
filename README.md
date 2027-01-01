# Picarr

Picarr is a mobile-first web application for indexing and tagging a music library. It is built on [MusicBrainz Picard](https://picard.musicbrainz.org/), created by the Picard developers and the [MetaBrainz Foundation](https://metabrainz.org/), and uses Picard's headless runtime, format handlers, MusicBrainz client and metadata comparison. Picarr has its own interface and is an independent project, not affiliated with or endorsed by MetaBrainz. See [CREDITS.md](CREDITS.md).

## Get the code

Picard is a git submodule, so clone with `--recurse-submodules`. A plain clone or a ZIP download leaves `picard/` empty and the app will not run.

```bash
git clone --recurse-submodules https://github.com/szynszyling/picarr.git
cd picarr
```

If you already cloned without it, run `git submodule update --init`.

## Run locally with a disposable library

Picarr needs Linux and Python 3.10 or later. From the project directory, install the pinned dependencies:

```bash
python3 -m venv .venv
.venv/bin/pip install --require-hashes -r picard/requirements.txt -r picarr/requirements-search.txt
```

Then start Picarr against copies of two test files:

```bash
demo="$(mktemp -d)"
mkdir "$demo/music"
cp picard/test/data/test.{mp3,flac} "$demo/music/"
PICARR_DATA="$demo/state" \
XDG_CACHE_HOME="$demo/cache" \
PICARR_ROOTS="{\"Test library\":\"$demo/music\"}" \
PYTHONPATH=picard .venv/bin/python -m picarr
```

Open [Picarr locally](http://127.0.0.1:8080). In **Activity**, scan **Test library**. In **Library**, open an album or switch to **Tracks**, select tracks and add them to a workspace. Edit a track, stage a draft, then reload to see it again. Choose **Review** to see the before and after values. **Commit** writes to the fixture copies and reports results in **Activity**. Enter one value per line in the editor. Clearing a field stages its removal.

To test MusicBrainz, add `PICARR_CONTACT` with an administrator email or contact URL to the launch environment. Select workspace tracks and choose **Lookup album**, or open **Search** to find an edition or enter its MBID. Use **Preview covers** to compare release artwork, then inspect the edition, choose a track for each file and stage the match. Picarr shows similarity suggestions, the metadata signals behind scored choices, and warnings for close scores or limited evidence. Track selection is explicit. If candidate tags overlap an existing draft, Picarr shows both values and asks which to keep. Conflicting MusicBrainz IDs must be replaced to stage the new match. The Picard client handles provider throttling and Picarr caches successful results for 24 hours. [MusicBrainz API rate limiting](https://musicbrainz.org/doc/MusicBrainz_API/Rate_Limiting)

`PICARR_ROOTS` maps stable root labels to explicit absolute directories. Keep roots and data directories separate. Stop and start the process with the same data directory and root configuration to reuse the index. Use **Pause indexing** and **Resume indexing** in **Activity** to control scans for a configured root. Pausing preserves cached tracks. Use **Scan** to reconcile external changes and **Force refresh** when timestamps are unreliable. Open **Activity → Details** on a partial scan to find the paths of unreadable files. The same report explains root-level problems such as an unavailable mount or an interrupted rename. Use **More file results** to page through larger reports.

To edit a full album of up to 500 tracks, open it in **Library** and choose **Edit whole album**. For other shared edits, select tracks in **Workspace** and open **Bulk edit**. Inspect a tag to see the current or staged values grouped by count. Choose **Stage replacement** or **Stage removal**, then review the resulting drafts before committing.

On desktop, **Workspace** places its controls alongside the matched and unmatched track lists. Use **Alt+Shift+1–4** to navigate between Library, Workspace, Search and Activity.
Library and workspace filters are restored when the same browser tab reloads.
The connection indicator distinguishes an offline browser from an unreachable service. After a load error, use **Retry loading** to reload the current view.

## What survives a restart

SQLite stores the observed tags and file identities, workspaces, selections, clusters, pending patches, selected recording IDs and job history. Normal startup opens the index without enumerating music directories or loading audio tags. The HTTP service reads SQLite while a single owner runs Picard and processes queued media operations. Interrupted jobs stay visible in Activity. Use **Older operations** and **Newer operations** to browse the saved history. **Retry** creates a fresh job for eligible scans, lookups, and previews. A retried scan uses the existing index to skip unchanged audio. An interrupted write can be examined with **Reconcile interrupted writes**. Reconciliation checks the recorded file identities and tags before accepting a completed replacement.

Commits recheck the reviewed revisions and file identity. They copy the audio to a temporary file beside the original, let Picard write the temporary copy, verify the tags and embedded images, then replace the original. Files that fail validation keep their drafts. After rescanning an externally changed file, compare the current tags with the draft and use **Keep draft against current tags** before requesting a fresh review. Writes require an owner-writable regular file with one hardlink. Picarr checks available space before making the temporary copy and reports storage or quota failures per file. Picarr expects an administrator-controlled music directory and a single process.

## Verification

```bash
.venv/bin/pip install pytest ruff
PYTHONPATH=picard QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests
(cd picard && QT_QPA_PLATFORM=offscreen ../.venv/bin/python -m pytest -q \
  test/test_metadata.py test/test_clustering.py test/test_cluster_lookup.py test/formats)
.venv/bin/ruff check picarr tests
.venv/bin/ruff format --check picarr tests
node --check picarr/static/app.js
```

The tests copy upstream fixtures into temporary roots. MusicBrainz tests use a local HTTP fixture. Chromium smoke testing used a 390 px touch viewport and a 1440 px desktop viewport, including Japanese metadata, draft reload, commit and workspace persistence across browser contexts.

## Album-first workflow

1. In **Library → Albums**, select albums individually or use **Select all**. **Lookup** adds them to the active workspace and queues a batch.
2. **Workspace** opens in Albums. **Needs attention** lists exceptions. Below the albums with differing tags, **Not matched yet** and **No differences** hold the rest, so every album in the workspace stays visible. Expand an album for individual files, or open **Review match** for the selected release and its track evidence. **Other versions** exposes considered editions and an explicit manual fallback.
3. **Review selected** shows ready matches, existing drafts, and exceptions. **Accept ready albums and review writes** stages the selected compatible proposals. Commit applies the reviewed file changes. Local-only albums can instead use **Edit album** and **Album actions**.
4. **Album actions** supports metadata refresh, AcoustID, tagging and naming previews, artist normalisation, and cover retrieval or upload. Filename moves use a separate reviewed plan after pending tags are committed. **Review rollback** previews reversible changes from the latest applicable write.

Album lookup ranks a bounded set of release candidates with one-to-one assignment, comparing titles, credits, durations, disc and track positions, identifiers, and release preferences. Incomplete albums can match when enough local evidence agrees. AcoustID checks a representative available file from each album and supplies release candidates for the same album scorer. On-disk tags are untouched until Commit. Embedded artwork rollback still requires a media backup.

The schema 11 migration groups existing indexed files without touching the media. Workspaces persist their album selection and proposal snapshots. An exception in one album leaves other albums in the batch available for acceptance. The 100-album acceptance test uses fixture releases and disposable media. The LAN example can keep the music volume read-only while lookup, staging, and review run.

### Release ID, cover checks, and settings

Every album lookup records which embedded MusicBrainz release IDs were verified, missing, invalid, or different from the selected edition. It compares indexed artwork with the edition's approved front cover when one is available. These checks are visible in album match review and can be run again from **Album actions → Check release IDs and covers**. Cover comparison reports visual similarity and can differ for cropped, edited, or alternate artwork. Comparison does not stage artwork.

Open the connection indicator and choose **Full preferences**. Under **Cover art**, choose **250 px**, **500 px**, **1200 px**, or **Original**. The preferred size applies to both cover checks and artwork retrieval. If the archive lacks that size, Picarr uses an available size and applies its normal image safety limits. The default is **500 px**. Provider credentials and service access are configured in the deployment environment.

## Matching, scripts and artwork

Library search accepts Japanese dictionary readings in hiragana, katakana, and romaji alongside the original text. For example, `naitomea` and `ないとめあ` find `ナイトメア`. Unusual readings of names may work best with the original spelling.

The tag editor lists cached embedded image types, formats and descriptions. For files indexed before schema 8, use **Force refresh** to populate the inventory.

- **Workspace → Identify track** sends a Chromaprint fingerprint for one selected file to AcoustID. Install `fpcalc` for local runs. The image includes it. Configure `PICARR_ACOUSTID_KEY_FILE` or `PICARR_ACOUSTID_KEY` explicitly. For Compose, mount the key file as an additional secret and point the environment variable at the in-container secret path. Search and lookup still require `PICARR_CONTACT`. [AcoustID web service](https://acoustid.org/webservice)
- **Workspace → Scripts** runs Picard tagging or filename scripts as jobs. Use the script function reference to browse signatures and notes from the running Picard version. Save named presets in the script editor to reuse them across sessions. Tag changes can be staged from the completed job. Filename previews preserve the original extension and can move a file within the same root and filesystem. Review lists new folders and flags case-only renames, which require a case-sensitive filesystem. Path traversal, symlink traversal, overwrite and cross-filesystem moves are blocked. Reconcile an interrupted rename before rescanning its root.
- **Edit tags → Front cover** stages a JPEG or PNG of up to 172 KiB and eight megapixels. Picarr displays a thumbnail and verifies the replacement and remaining images after writing. Use **Find release covers** to browse approved JPEG or PNG candidates from Cover Art Archive, or stage front-cover removal for MP3 and FLAC. Replacements are JPEG, scaled to at most 1200 px on their longest side.
- **Activity → Details → Review rollback** creates a fresh review for a verified tag write or move. It rechecks file identity and edit revisions and refuses to overwrite a destination. Restore changes involving embedded artwork from your media backup.
- **Album → More → Move files to trash** renames files into a `.picarr-trash` folder at the top of their music root. **Activity → Trash** restores them. Picarr never erases them, so delete that folder on the server to free the space. A read-only root refuses the move.
- **Album → More → Look up from rip log** reads EAC, XLD, whipper, cyanrip or dBpoweramp logs beside the files and asks MusicBrainz for that disc. Search also accepts a pasted ISRC or disc ID.
- **Workspace → Export / Import** round-trips Picarr worksets in the same index, including clusters and assignments. Use **Picard session** to import or export native `.mbps.gz` files for one indexed root per operation. Map the source path prefix used by Picard to the indexed root. Imports stage visible tag deltas and preserve existing drafts when they conflict. Tag and artwork drafts live in the index. Keep a database backup when migrating hosts.

## Docker Compose

The [Dockerfile](Dockerfile) pins the base image and uses Picard's hash-locked Python dependencies. Run these commands from the project directory for a fresh fixture deployment. Use a project name and port that are free on your host.

```bash
umask 077
mkdir -p data/{state,config,artwork,music}
cp picard/test/data/test.{mp3,flac} data/music/
python3 -c 'import secrets; print(secrets.token_urlsafe(24))' > data/password
PICARR_UID="$(id -u)" PICARR_GID="$(id -g)" PICARR_HOST_PORT=8081 \
PICARR_MUSIC_PATH=./data/music PICARR_ROOTS='{"Test library":"/music"}' \
docker compose -f compose.yaml -f compose.music.example.yaml up -d --build --wait
```

Open [Picarr on the host](http://127.0.0.1:8081) and sign in as `picarr` with the password in `data/password`. Set `TZ` and `PICARR_HOST` in your Compose environment as needed. For several roots, add an explicit bind mount per root and map each stable label to its container path in `PICARR_ROOTS`. Use a read-only bind for roots where the service should only index. Keep SQLite on local storage with reliable locking, and keep the data, config, artwork and music directories distinct.

Without a password, Picarr answers only requests addressed to `localhost` or an IP address. To use a hostname in that mode, list it in `PICARR_ALLOWED_HOSTS` (comma-separated).

For private LAN demo access, the [LAN demo override](compose.lan-demo.example.yaml) disables the password and requires an explicit opt-in inside the service. Add the file to the Compose command and set `PICARR_HOST` to the intended LAN address. Use disposable fixtures for this mode. For ordinary remote access, keep authentication enabled and terminate TLS in a reverse proxy or use a VPN. With SWAG on a shared Docker network, proxy to `http://picarr:8080` and preserve the original `Host` header. Keep any published backend port on loopback so clients reach SWAG rather than the backend directly.

### Back up, upgrade and restore

In a password-protected deployment, **Activity → Access and backup** downloads a verified SQLite snapshot. The host command below also works for password-free deployments.

Run the following command using the same project and Compose files used to launch the service. The snapshot is consistent with live WAL transactions and the backup tool refuses to overwrite an existing destination.

```bash
mkdir -p backups
python3 -m picarr.backup --source data/state/picarr.sqlite3 backups/picarr-before-upgrade.sqlite3
```

Keep a copy of the config directory, the artwork directory including `uploads/`, and any secret files alongside the database snapshot. The database backup contains library and workset data. Keep audio backups independently.

Before upgrading, save the current source or image tag and create a database snapshot. Build and start the new image with the same mounts. Picarr migrates its index during startup and refuses unsupported future schema versions. Verify **Activity**, the library and pending drafts before using the upgraded writer.

For rollback, stop Picarr and use an empty replacement state directory owned by the service user. Copy the pre-upgrade snapshot to `picarr.sqlite3` in that directory and point `PICARR_STATE` at it. Use the matching application version, config, artwork, and root mounts. Keep the upgraded state directory intact until verification succeeds. Restoring the index cannot undo media writes made after the snapshot. Scan to reconcile any such disk changes.

## Capability matrix

| Capability | Status |
| --- | --- |
| MP3, FLAC tag reads and verified writes | Tested with fixture copies, including multi-value and unknown tags |
| AAC, AC-3, E-AC-3, AIFF, Monkey’s Audio, ASF/WMA/WMV, DSF, M4A/M4V, OptimFROG, Ogg Vorbis, Ogg Theora, Opus, Speex, TAK, TTA, WAV, WavPack | Verified Japanese title round trips on each available fixture. Other extensions use the Picard registry. MIDI and karaoke MIDI are index-only |
| MusicBrainz edition and recording matching | Fixture-tested, including multi-disc compilations, alternate editions, duplicate titles, explicitly unmatched files and a provider outage |
| AcoustID | Optional and fixture-tested with simulated Chromaprint and provider responses |
| Embedded art | Front-cover upload, selection from Cover Art Archive or a release's cover links, and front-cover removal for MP3 and FLAC. Remote candidate workflows use mocked responses in tests |
| Naming and moves | Same root and filesystem. Reviewed folder creation and case-only renames on case-sensitive storage verified |
| Workspace import/export | Picarr JSON plus native Picard sessions for indexed files. Desktop-only settings, uncoupled album entries, and embedded provider caches stay outside the workspace projection |
| Picard options and features | Tracked item by item in [PICARD-PARITY.md](PICARD-PARITY.md) |

A Qt-inspired aesthetic is a future design direction. The current mobile-first web interface is unchanged in that respect.

## Source and attribution

See [CREDITS.md](CREDITS.md). The upstream checkout is MusicBrainz Picard at commit `61277272438e28b230a73f899e6f3777503e9c81`. The Picarr entry point is `python -m picarr`. Picarr's Python source is GPL-2.0-or-later ([LICENSE](LICENSE)). Keep the upstream notices and the corresponding source with redistributed builds. [Picard licence](picard/COPYING.txt) · [Picard contributors](picard/AUTHORS.txt)

## Benchmarks

Run `PYTHONPATH=. .venv/bin/python tests/benchmark_index.py` for the index-only benchmark. On an Intel Core i5-7500 with Linux 6.12 and local ext4, a synthetic 10k-row index reopened in 0.4 ms. Median first page and search-miss times were 0.11 ms and 2.14 ms. At 100k rows, reopening took 0.4 ms and the two queries took 0.11 ms and 22.23 ms. The 40-row first-page JSON was about 7.7 KB. These measurements cover the SQLite track query and Python serialization, excluding network and browser time. A separate Chromium check at 390 CSS pixels browsed the 100k-track fixture in 40-track pages, found the final track by search, and rendered tag text containing HTML literally.

Run `PYTHONPATH=picard .venv/bin/python tests/benchmark_audio.py` for the audio scan benchmark. Separately, 200 disposable MP3 and FLAC fixture copies totaling 0.93 MB took 499 ms to index and 378 ms to rescan, including job polling. The incremental scan skipped all 200 audio tag reads. Readiness after a restart took 365 ms, and the service peaked at about 79 MiB resident memory. These small files and local storage do not model throughput on a NAS.

## Milestone record

- **M0** — Inspected the existing Picard checkout and retained its API prototype and upstream sources. Disposable legacy writes reached ID3 frames. The legacy HTTP path reported a Qt thread-affinity warning, which informed the single-owner design.
- **M1–M2** — Verified cached startup, persistence across restart, unavailable mounts, stale drafts, explicit tag writes, disk-full failure, idempotency, external changes between review and commit or during copy preparation, and reconciliation after process exit between a media operation and its SQLite update.
- **M3–M4** — Exercised mobile and desktop workflows in Chromium. Tested MusicBrainz with a local provider, AcoustID with simulated responses, scripts, artwork preservation and replacement, and collision-safe renames with fixtures.
- **M5** — Built and started the container, verified password enforcement in a fresh Compose instance, migrated the LAN demo from schema 1 to 3, and verified a restart and an independent restore of an edited workspace. The LAN demo uses the explicit password-free override. Benchmarks above use local storage and disposable fixtures.

### Session and artwork verification

The mobile Chromium check exercised native Picard import, review of an imported draft, and download of the resulting session. The integration suite reads the exported file back through Picard’s own session reader. It checks Cover Art Archive candidate staging with mocked provider responses, the MusicBrainz client’s retry after HTTP 429, and the additional format fixtures. The LAN demo upgraded from schema 3 to 4 after a consistent pre-upgrade backup.

## Release audit

| Definition-of-done requirement | Evidence |
| --- | --- |
| Indexed browse and searches after startup | The disposable restart fixtures replace traversal and tag loading with failing stubs. The large-index benchmark and Chromium check exercise bounded paging separately. |
| Durable workspaces and drafts | The restart fixtures check staged edits, selected recordings, saved scripts, and interrupted job status. The native session round-trip uses Picard's own loader. |
| Clustering, matching and reviewed editing | The automatic clustering test checks compilation grouping and uncluster without media changes. MusicBrainz and AcoustID fixtures verify lookup, release selection, and partial matches. Album editing tests inspect and stage changes across 101 tracks. |
| Explicit, recoverable writes | Fixtures cover idempotent commit, per-file failures, external edits around preparation, process exit after replacement or rename, reconciliation, and conflict-checked rollback. |
| Mobile and large-library behavior | Chromium checks cover mobile paging and literal rendering of tag text, tablet filter persistence, desktop layout and shortcuts, and connection recovery. |
| Reproducible deployment | A fresh Compose instance, authentication, restart, schema upgrades and a restored workspace were verified using disposable data. Follow the documented backup and restore commands for state recovery. |

Script and filename previews run in a disposable Picard process using cached metadata. Picarr enforces a 15-second wall-clock deadline, CPU and memory limits, and bounded output. The slow-evaluator fixture verifies that both types of preview fail with an actionable error and the queue continues processing scans.

The schema 8 release check also verified a fresh password-protected Compose instance, indexing both fixture files, and reopening an independent database backup in a replacement state directory. A fresh Chromium run verified the mobile scan-to-commit flow and desktop persistence.

Final schema 8 verification reported 59 Picarr integration tests passing. The targeted upstream rerun reported 1,932 passed, 63 skipped and 11,005 subtests passed. Ruff and the JavaScript syntax check passed. All media writes in verification used disposable fixtures.
