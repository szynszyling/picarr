# Picarr — Codex implementation goal

## Goal

Build and deliver **Picarr**, a self-hosted, mobile-first music tagging and persistent library management application for large existing music collections. Use the existing MusicBrainz Picard source as the preferred tagging engine and reference for behaviour. Build an original web interface with a ListenBrainz-inspired visual language, not a remote desktop, nor a pixel-identical recreation of either product.

The primary differentiator is durable library and editing state: once music has been indexed, restarting Picarr, restarting its container, closing a browser or switching devices must not force a full filesystem traversal, audio metadata reread, or loss of uncommitted editing decisions.

Deliver a working, tested Docker deployment, not just scaffolding or a design document. Continue from the existing implementation. Do not start over unless a demonstrated technical blocker requires it.

## 1. Repository discovery and constraints

Project context supplied by the owner:
- Project root: `/home/szynszyl/docker/picarr`; upstream Picard checkout: `picard/` relative to the project root. Resolve the real paths before editing.
- Reported existing work: `picard/webapi/` has server, app and serializer modules; a real-file add → edit → save smoke test reportedly passed.
- Original plan references `picard/workspace.py`, `picard/session/`, `picard/cli/headless.py`, `HeadlessTagger`, and `.mbps.gz` sessions.
- Target: Linux/Docker, large NAS-hosted music libraries, phone and desktop browsers, including Japanese metadata and multi-disc albums.
- Preserve the existing development workflow and Compose configuration where practical.

Treat these as reported facts, not verified repository state. First inspect Git status/history, existing files, current headless entry points, dependency requirements, upstream licence and notices, tests, Docker configuration and already implemented endpoints. Record which assumptions are true, false or unresolved. Do not overwrite unrelated changes or reset branches.

Use Picard's established format handling, metadata representation, clustering/matching, scripts, cover-art and fingerprinting mechanisms where practical. Prefer a narrow adapter over rewriting reliable tagging logic. Do not assume the core is Qt-free, thread-safe or that its session format restores without touching audio files. Verify at the actual checked-out commit. Record the upstream commit and comply with the applicable licence, source redistribution and attribution obligations. Preserve notices; do not imply this is an official MetaBrainz product.

Keep the current lightweight Python HTTP server and static HTML/CSS/JS if proven sufficient. Adopt a new framework or worker infrastructure only with a documented need. No mandatory external database, Redis, Node build chain, cloud service or AI provider for the MVP. Avoid new dependencies unless they solve a concrete issue.

## 2. Definition of done

Picarr is done for its first stable release when:
1. A user can configure one or more music roots, scan them once, browse and search indexed tracks/albums, and restart without re-reading unchanged audio tags or traversing all music directories at boot.
2. Pending edits, cluster membership, candidate selections, release matches, saved workspaces and interrupted operation status survive restarts.
3. Users can cluster/uncluster tracks, match releases manually or through MusicBrainz lookup, identify individual tracks with AcoustID where configured, select editions, edit multi-value tags and apply a reviewed batch of changes to disk.
4. Save operations are explicit, safe, auditable and report failures individually. No background scan, lookup, script preview or suggestion writes to the library.
5. The browser remains responsive on a mobile device with a large collection; lists use bounded queries, artwork thumbnails and lightweight incremental updates.
6. Docker deployment persists all state independently of the container image; a new install starts cleanly; an upgrade migrates the database; a rollback/backup procedure is documented.
7. Automated tests demonstrate the above, including process restart/crash recovery, external file modifications, failed writes and malformed requests. Preserve existing upstream tests.

Do not claim full Picard feature parity until each feature has an explicit supported/partial/unsupported status and representative tests.

## 3. Architecture

```text
Original responsive browser UI
   | same-origin HTTP / JSON, paginated reads, job updates
Web API (request validation, auth boundary, errors)
   |                         |
SQLite read service          Command/job queue
   |                         |
Durable state + media cache   Picard adapter (single owner of core state)
                             |
              Picard metadata, matching, scripts, format I/O
                             |
                     Configured music roots
```

### Engine ownership and concurrency
- Run a long-lived Picard runtime as the authority for live tagging objects. If Qt is required, initialise the compatible headless event loop on its owning thread; prove this inside the container.
- HTTP workers must not call or mutate thread-bound Picard objects directly. Submit commands via the core's supported event/dispatch primitive; produce immutable DTOs or database snapshots on the owning side. Never serialise a live mutating object from an arbitrary HTTP thread.
- Bound the work queue and all expensive operations. Tag reads, fingerprinting and filesystem enumeration must not block HTTP or the UI. Reuse existing core worker pools if compatible; avoid competing pools and unbounded per-file futures.
- One active write operation per affected file; coordinate operations touching an entire release or destination directory. Do not allow scanning to overwrite pending state.
- HTTP long operations return a persistent job ID promptly. No blocking on network metadata providers. Progress is meaningful (enumerated/read/matched/written/failed/skipped); allow cooperative cancellation and preserve partial results.
- Prefer job polling by version/cursor for MVP, with backoff and page visibility awareness. SSE is optional when polling is measured to be insufficient. Never continuously send the entire library or workspace.
- Keep one writer process for SQLite and one core owner in the MVP. Document single-user ownership and multiple browser tabs; add optimistic revision checks rather than silently accepting conflicting edits.

## 4. Persistence is the foundation, not a later feature

### Sources of truth

There are three distinct states:
- **Observed disk state:** the last successfully read tags and file identity, cached in SQLite.
- **Intended edits:** user edits, chosen matches, scripts and pending path decisions, durably stored independently of observed tags.
- **Live engine state:** transient Picard objects hydrated on demand from the index and edit/workspace records.

Maintain a SQLite-backed session/workspace model independent of whether upstream session exports require reopening files. Use Picard's `.mbps.gz` format for compatible import/export or optional snapshots only where verified. It must not be required for normal restart recovery. Do not maintain two competing authoritative session stores.

### Suggested schema (adapt to actual engine and migration needs)

| Entity | Purpose / essential fields |
|---|---|
| roots | stable root ID, configured path, availability, last successful scan |
| files | opaque ID, root ID, relative path, size, mtime_ns, last seen generation, optional dev/inode, availability, format, duration, observed revision |
| file_metadata | file ID, complete format-neutral tag payload including unknown and multi-value tags, art references, read status |
| library_albums | derived grouping, sortable normalised fields, track count, optional known release MBID; not keyed solely by MBID |
| workspaces / workspace_items | persistent working sets, selection, cluster membership, ordering, assigned release/track IDs |
| matches | local file ID, candidate/selected release and recording IDs, scores, provenance, match status |
| pending_edits | file ID, base observed revision, tag patch and removals, artwork/path changes, edit revision, status |
| jobs / job_items | type, state, timestamps, attempts, structured progress, error, affected file IDs, recovery checkpoint |
| write_journal | operation ID, original and planned paths, expected version, before/after metadata, operation state and verification outcome |
| scan_runs | root ID, generation, completion status, counters, cursor/checkpoint where practical |
| artwork | content hash, source, MIME, size, thumbnail locations, references |
| provider_cache | provider/request keys, response metadata, expiry and retry state |

Use schema migrations, foreign keys, uniqueness for (root_id, relative_path), indexes for sorting/searching and job lookups, short transactions, bounded batches and a busy timeout. Use WAL where supported by the database's filesystem. Store the database on local persistent storage, not a remote filesystem without verified SQLite locking semantics. Provide a consistent SQLite backup method (not a naive copy of the live .db alone).

Do not flatten tags into just artist/title/album. Preserve disc metadata, album artist vs artist, release and recording MBIDs, replay gain, embedded artwork types, custom tags and whatever the core supports. Normalised fields are search indexes, not replacements for raw metadata. Use Unicode-safe paths, display, normalisation and deterministic sorting without altering original tag values.

### Scan behaviour and restart contract

Initial scan:
- Enumerate only authorised roots, filter supported formats using actual engine support, read tags in bounded batches.
- Persist completed batches and individual failures. Keep artwork extraction lazy or rate-limited; do not hash every audio file unnecessarily.
- Distinguish files that were not scanned, unreadable files and genuinely missing files.

Normal startup:
- Open/migrate database, restore workspace/edit state, recover jobs, serve previously indexed rows.
- No synchronous root traversal, no full tag reread, no automatic re-fingerprinting of unchanged tracks. Do not instantiate every Picard file at once.
- Hydrate only the working items needed for a requested operation. Test whether engine hydration opens audio files and bound it; if unavoidable, disclose and implement the narrowest safe adapter.

Manual or optional scheduled incremental scan:
- Enumerate the requested roots; compare size and nanosecond mtime plus available identity hints. Read tags only for new/changed files. Handle unreliable NAS timestamps via an explicit force refresh and fingerprint/identity checks where justified.
- A directory enumeration is still a scan; never promise zero filesystem work for detecting external changes. Optional filesystem watching supplements reconciliation, not replaces it, particularly on network mounts.
- Do not interpret an unavailable mount or interrupted scan as deletions. Only mark absent files after a successful complete reconciliation of an available root; preserve pending edits and show offline/missing status.
- External renames can use reliable identity hints, but do not conflate distinct copies solely because they share an MBID or fingerprint. Picarr-managed renames update paths against stable IDs.
- External changes to a file with pending edits produce a conflict rather than silently discarding edits.

## 5. Safe editing, renaming and recovery

Separate preview, review and commit. All mutations to music files must be explicit, including embedded images, file naming, scripts, moves and sidecars. Removing a file from a workspace is not deleting it from disk.

- Use the existing Picard tag-writing implementation when validated. Test representative formats on fixtures/copies, never the owner's actual library in automated tests.
- Persist a write intent before touching media; revalidate root availability, file existence, permissions, original revision and destination. Claim each operation durably.
- Default to preserving unspecified/custom tags and artwork. Expose deliberate removals and any format-specific limitations in the preview.
- File naming scripts need a dry-run preview showing source and destination, invalid characters, collisions, case-only renames and permissions. Reject traversal/escape, overwrite by default disabled, account for cross-filesystem operations. No arbitrary code execution by script.
- Treat hardlinked files, symlinks, network-mounted files and external modifications as distinct safety cases. Warn or block where safe semantics cannot be assured. Do not silently break hardlinks or mutate linked copies.
- Prefer safe replace/temporary-file methods where supported and reasonable; do not claim atomicity across filesystems or multi-file operations. Ensure sufficient free space and preserve metadata/permissions where appropriate.
- Retain the original metadata and recovery information, verify tag writes by reading back affected files, update the index only after successful verification, and leave unsuccessful edits pending. Never automatically repeat an ambiguous interrupted write; reconcile observed disk state and journal first.
- Show a partial-success result with per-file errors. Offer undo of pending changes; for already committed changes provide an explicit, conflict-checked metadata/path rollback where feasible. Do not promise complete byte-exact rollback without a tested backup mechanism.

## 6. API contract

Keep existing routes temporarily if the current UI/tests rely on them; use a versioned API or documented migration. Design below is the desired contract, not mandatory names.

| Method | Route | Meaning |
|---|---|---|
| GET | /api/v1/health | process readiness and database/core status |
| GET | /api/v1/roots | configured root IDs, availability |
| GET | /api/v1/library/albums | paginated, searchable, sortable album summaries |
| GET | /api/v1/library/files | paginated file summaries with filters |
| GET | /api/v1/files/{id} | observed tags, pending edits, revision, capabilities |
| GET | /api/v1/workspaces/{id} | bounded workspace summary (paginate members separately) |
| POST | /api/v1/scans | root IDs, scan mode; enqueue |
| POST | /api/v1/workspaces/{id}/items | add indexed file/album IDs to a working set |
| DELETE | /api/v1/workspaces/{id}/items/{id} | remove from workspace only |
| POST | /api/v1/clusters | selection + cluster/uncluster/move action |
| POST | /api/v1/matches | selection + lookup/fingerprint/manual MBID action |
| GET | /api/v1/musicbrainz/search | constrained provider search |
| PATCH | /api/v1/files/{id}/edits | tag patch with expected edit/observed revision |
| POST | /api/v1/edits/batch | batch patch with per-file validation |
| POST | /api/v1/changes/preview | exact tag and path diff, warnings, revision-bound plan ID |
| POST | /api/v1/changes/commit | explicit plan ID and idempotency key; enqueue |
| GET | /api/v1/jobs/{id} | durable status/progress/errors |
| POST | /api/v1/jobs/{id}/cancel | cooperative cancellation |
| GET | /api/v1/artwork/{hash} | bounded validated thumbnail, cache headers |
| POST | /api/v1/workspaces/import | validated workspace/session import |
| GET | /api/v1/workspaces/{id}/export | authorised session export |

Use opaque, stable database IDs rather than absolute paths as external file identity. List responses include a bounded page/cursor and total or approximate count where cheap. Never put full album art base64 or full metadata for every file into list JSON. Use structured errors with stable codes, field issues and useful messages; distinguish validation, missing/offline, conflict, unavailable provider and internal error. Log diagnostic details server-side without leaking secrets or raw paths to unauthorised clients.

## 7. Metadata matching and provider integration

- Release and recording IDs have different meanings. Handle alternate editions, release groups, multi-disc positions, hidden/bonus tracks, compilations, artist credits, unknown artists, non-album tracks and ambiguous matches.
- Start with Picard's actual lookup, matching and clustering behaviour. Test parity against representative fixtures instead of estimating similarity independently.
- Manual release selection by MBID and search; present candidates with relevant edition fields, track counts, country/date, label/catalogue where available, and confidence/reasoning. Show unmatched and ambiguous files; never auto-commit low-confidence matches.
- AcoustID identification is opt-in/configured, uses fingerprinting and handles provider failures. Do not send full audio to external services as a substitute for fingerprints. Securely store API credentials and redact them.
- Use provider-specific throttling, bounded concurrency, caching, meaningful service identification, timeouts, Retry-After/backoff, and documented provider policies at the implementation time. Reuse core functionality rather than creating duplicate clients.
- Cache validated artwork thumbnails by hash; constrain size, dimensions, content type and source. If fetching remote artwork, prevent arbitrary URL fetches and redirects into private networks.
- Run tagging/naming scripts first as preview; expose supported functions and actionable errors. Preserve unknown metadata unless the user requests removal.

## 8. Frontend — ListenBrainz-inspired, distinctly Picarr

Design for real library administration, not a landing page. Use ListenBrainz as inspiration for approachable, music-centric visual hierarchy: warm orange accents, clear typography, neutral backgrounds, strong text contrast, compact list presentation and prominent album artwork. Create original layout, branding, icons and visual details. Do not copy its exact interface or assets. No giant gradients, gratuitous cards, decorative counters or filler copy. Provide light and dark themes with shared design tokens, system preference, visible focus states and accessible status labels (not colour alone).

### Screen model
- **Library:** searchable artists, albums and tracks; compact cover-led rows, index status, quick filters (unmatched, modified, errors, offline). Browse hundreds of thousands of records through server-side paging or virtualised lists.
- **Workspace:** selected working set and clusters, matched/unmatched sections, persistent selection, bulk actions. On desktop use a multi-pane layout unique to Picarr; on mobile use views and stacked navigation rather than shrinking desktop columns.
- **Match / Search:** search by artist, release, recording or MBID; compare candidate editions, track mapping, cover art and conflicts; confirm selected match.
- **Editor:** current vs proposed tag values, multi-value controls, mixed-value handling in bulk selection, tag removals and cover-art selection. Mobile full-height sheet or dedicated editor; do not trap long forms in a tiny modal.
- **Review:** exact metadata/path differences, conflicts, warnings and affected files. Explicit commit; persistent draft badge; clear results.
- **Activity / Settings:** scan and matching jobs, resumable history, errors, roots, naming scripts, access settings, backups/export. No full rescan on page reload.

### Interaction details
- Mobile bottom navigation: Library, Workspace, Search, Activity; context-aware sticky selection/Review action that respects safe areas. Desktop sidebar/toolbar with keyboard shortcuts.
- Minimum 44 CSS-pixel primary touch targets; no hover-only functions, no mandatory drag-and-drop or gesture-only operations. Accessible menus and keyboard alternatives for moving tracks.
- Restore working state after browser reconnect; reconcile client changes using revisions. Show truthful online/offline and job progress, loading placeholders, empty/error states. Preserve filters where useful.
- Use thumbnails with lazy loading and stable dimensions; avoid fetching every image simultaneously. Prefer native scrolling and responsive rows. Render and test on narrow phone widths (360–430 CSS px), tablet and desktop. Test Japanese characters and long release names.
- Optional installable PWA later; do not cache authenticated API responses or private library images indiscriminately on shared devices.

## 9. Deployment and security

- Container runs with a non-root UID/GID where practical and writes to explicitly mounted music roots only. Use separate persistent paths for config, database, thumbnails, and optional session exports. Set configurable UID/GID, timezone and bind address in Compose/documentation. Never mount the entire host filesystem or Docker socket.
- Explicitly constrain roots through canonical path resolution and containment, including symlinks, destination paths and race conditions. Deny path traversal and arbitrary file reads/writes. Do not trust browser-supplied absolute paths or encoded traversal. Define and test supported symlink policy.
- Same-origin frontend/API by default: do not set wildcard CORS. Add request size limits, method and content-type checks, origin/CSRF protection for state changes (especially when using cookie authentication), and safe escaping of tags from untrusted files/providers.
- Private LAN/VPN or authenticated reverse-proxy deployment is the default. Do not expose unauthenticated write endpoints to the public internet. If relying on external auth, document the trust boundary and enforce that the unauthenticated backend cannot be reached directly by untrusted clients. Bind locally or to the intended private network; document SWAG-compatible reverse proxy/TLS configuration as appropriate.
- Protect metadata provider credentials and session exports; store secrets in protected config/environment, not browser JavaScript or Git. Apply restricted file permissions and redact sensitive logs.
- Health/readiness checks, graceful shutdown, controlled migration failure, backup/restore and upgrade docs. A service restart must not lose state. No automatic rewriting of the music library on startup.

## 10. Execution order and acceptance gates

Work incrementally; preserve existing tested functionality. Keep a short progress record in the repo with current milestone, verification commands/results, known limitations and next work. Update documentation as the implementation evolves.

### M0 — Establish baseline
- Inspect actual project and upstream code/licence, Git state and existing API. Run relevant existing tests and reproduce the reported fixture-based smoke test.
- Decide adapter/event-loop boundary and document actual paths. Verify headless container startup and safe dispatch from HTTP workers.
- Gate: repeatable clean fixture test, no live-library modifications; list observed existing code and blockers.

### M1 — Durable index and workspace (highest priority)
- Add migrations, roots, file index and complete metadata caching; persistent workspaces, candidates/edits and durable scan jobs. Implement initial and incremental scans, root health and startup recovery.
- Gate: after initial scan, edit several files in a workspace, restart process/container, and observe identical cached library and pending state. Instrument audio opens/tag reads and traversal to prove zero unchanged audio rereads and no full-root traversal at startup. Modify/add/remove fixtures externally; run incremental scan and confirm only necessary reads, correct conflicts and missing state. Simulate an unavailable root.

### M2 — Safe API and tagging lifecycle
- Harden existing API, adapter, revision checks, previews, commits, partial failures, journal reconciliation and no-overwrite rename safeguards. Add pagination and durable job endpoints.
- Gate: read and write disposable MP3/FLAC fixtures and additional supported formats as verified; preserve unspecified/custom tags, verify save and index update. Crash between intent/write/verification; restart and recover safely. Reject root escapes and concurrent stale edits.

### M3 — Mobile-first product vertical slice
- Implement shared design tokens, library browsing/search, workspace, metadata editor, review and job status. Use original ListenBrainz-inspired styling.
- Gate: mobile and desktop users can scan → select album → edit → preview → commit → confirm persisted result. Reload during jobs and edits. Test keyboard/touch, dark/light, accessibility, Japanese/long metadata and paging. No full-workspace polling.

### M4 — Matching and feature parity
- Complete clustering, MusicBrainz search/release lookup, track mapping, AcoustID, cover art, tagging/naming scripts, session import/export as feasible, album-level editing.
- Gate: fixtures cover multi-disc, compilation, alternate releases, partial/unmatched files, duplicate titles, provider rate limits/outages and path collisions. Use deterministic mocked provider responses in CI; optional controlled live smoke tests. Maintain capability matrix and document remaining gaps.

### M5 — Large-library reliability and release
- Test 10k and 100k or more synthetic index rows; benchmark initial indexing on a bounded representative fixture library separately from index-only browsing. Measure startup readiness, query times, memory, browser payload sizes, job throughput and scan reuse; report hardware and fixture details. No fabricated performance targets/results.
- Tune indexes, pagination, batching, worker limits and caches. Verify backup/restore, upgrades, auth boundary, container restart, browser reconnect and crash recovery.
- Gate: working Docker Compose deployment and reproducible setup/test commands, documented supported formats/features and known limitations; all critical regression tests pass. No unrelated destructive changes.

## 11. Test matrix and operating rules for Codex

Required regression cases beyond existing upstream suite:
- Cached browse after restart despite music mount being unavailable; index remains intact.
- Dirty edits and assignments survive restart; concurrent clients receive conflicts.
- Scan does not mistakenly mark files missing after network outage or cancellation.
- Unknown/multi-value tags, artwork, Japanese UTF-8 filenames, multi-disc and duplicated titles.
- Explicit save only; permission/disk-full errors leave recoverable state and truthful job status.
- Traversal, symlink escape, unauthorised request, oversized/invalid input, XSS in imported tags.
- Interrupted writes and renames, name collisions, stale revisions and replayed commits.
- Large lists use bounded payloads; thumbnail and provider failure do not make main UI unusable.

Use the project's existing test runner and fixtures. Add tests alongside changes. Use temporary directories and test-only music copies for all automated writes; avoid expensive full-library tests against the owner's NAS. Inspect diffs, lint where available, run targeted regressions each milestone and broader checks before completion. Do not disable tests to make the build pass. Do not claim tests were run if they were not.

Do not perform destructive migrations, wipe persisted volumes, alter upstream history or overwrite the user's uncommitted work. Do not introduce paid dependencies or send the owner's library to external services beyond explicitly enabled standard metadata/fingerprint lookups. Stay within the repository and existing workflow. If a necessary architectural choice, licensing constraint or destructive action is unresolved, document it and ask before proceeding; otherwise make ordinary reversible implementation decisions independently.

## 12. Start here

Resume from the reported existing Phase 1 implementation. Do not regenerate the project or begin with visual polish. Verify the current backend, implement the durable index and workspace/edit persistence first, then deliver a complete vertical slice with the mobile UI and safe save workflow. Follow the gates above until the goal is satisfied.

At the end, report implemented features, exact test results, benchmark measurements, how to start/upgrade the service, remaining limitations, and the next recommended improvement.

