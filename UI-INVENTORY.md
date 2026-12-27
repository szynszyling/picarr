# Picarr UI inventory for the redesign

Use this document to check that the new templates cover the full workflow. The screen names describe where features live today. The templates can regroup controls or change their presentation.

## App shell

- Primary destinations for **Library**, **Workspace**, **Search**, and **Activity** with a clear active state. Desktop keyboard shortcuts currently use Alt+Shift+1–4.
- Picarr identity and a route back to the library. Screen heading and a back or close action for editors, imports, and reviews.
- Theme control with **System**, **Light**, and **Dark**.
- Connection status for connecting, connected, offline browser, and unreachable service. View-loading indicator, inline errors, and **Retry loading**.
- Status messages for operations that finish away from the current view, especially staged drafts and queued jobs.
- Password prompt or sign-in when required by the deployment. The LAN demo currently opens without a password.

## Library

| Area | Controls and content |
| --- | --- |
| Browse | **Albums**, **Artists**, and **Tracks**. Search input, submit, and a way to clear the query. Album sort by title or album artist. |
| Track filters | **All tracks**, **Drafts**, **Unmatched**, **Read errors**, and **Offline or missing**. Keep the chosen filters across a reload in the same tab. |
| Active scope | Show a named release or artist when drilled in. Provide direct exits to **All tracks** and to the relevant parent view. Make a track-status label within a release say **All tracks in this release** or equivalent. |
| Album row | Cover or fallback, album title, artist, track count, and **Open**. |
| Artist row | Artist name, track count, and **Open**. |
| Track row | Cover or fallback, title or filename, artist, album, relevant draft or availability labels, selection checkbox, and **Edit**. |
| Track selection | Selected count, **Select page**, and **Add to workspace**. Indicate the destination workspace and distinguish the page selection from the full album. |
| Release actions | **Edit whole album** and **Add album to workspace**, which apply across pages. |
| Paging and feedback | **First page**, **Next page**, loading, empty library, no search results, and read errors. Point an empty library to scanning in Activity. |

The screenshot that prompted this redesign showed one track because an album scope was active. **Browse all tracks** should clear that scope in one action.

## Workspace

- Workspace picker, **New workspace** with a name input, and JSON **Import** and **Export**.
- Matched and unmatched sections with a filter for **All workspace tracks**, **Matched**, and **Unmatched**.
- Track rows with artwork, metadata, cluster and match labels, draft or availability status, selection checkbox, and **Edit**.
- Selected-on-this-page count, persistent selection, and **First page** and **Next page** controls.
- Selection actions for **Review**, **Bulk edit**, **Lookup album**, **Identify track** with AcoustID, **Scripts**, **Cluster**, **Move to cluster** with a cluster name input, **Uncluster**, and **Remove from workspace**.
- Empty workspace and empty filter states. Make clear that removing a track here leaves the media file on disk.
- Desktop space for tracks alongside controls. On narrow screens, keep selection and review actions within reach.

### Workspace and Picard session interchange

- JSON file picker, **Import workspace**, feedback, and **Back**. Keep JSON export discoverable from Workspace.
- Native Picard session import and export screen with indexed root selector, desktop path prefix, imported workspace name, and a session file picker for `.mbps.gz` or supported YAML.
- **Import Picard session**, **Export Picard session**, and **Back**. Report imported tracks, missing indexed files, preserved draft conflicts, and invalid input.

## Single-track editor

- Track title and path, current and proposed tag values, and the current artwork or proposed replacement.
- Editable multi-value fields, one value per line in the current app. Include title, artist, album, album artist, track and disc positions where present, and existing custom fields.
- **Add tag** with a tag-name input. Clearing a value stages removal. Distinguish a removal from an unchanged or unset field.
- **Stage draft**, **Review**, and **Discard draft**. A staged draft and a committed file should have distinct states.
- External-change conflict state with scanned values and draft values. Offer **Keep draft against current tags** and **Discard draft**. Require a fresh review after carrying the draft forward.
- Read-only format and unavailable-file states. Show the applicable editing and write limits.

### Artwork controls

- **Embedded artwork** inventory with image types, MIME formats, and descriptions where known. Include no-images and inventory-needs-refresh states.
- JPEG/PNG file picker, **Stage front cover**, and **Stage front cover removal** where supported.
- MusicBrainz release ID input and **Find release covers**. Show approved artwork candidates with thumbnails and labels, loading, no results, and provider errors.
- **Stage front cover** for a selected candidate. Clearly label existing, proposed, and removed artwork.

## Bulk and whole-album editor

- Scope and track count, bulk tag-name input, and **Inspect tag**.
- Current values grouped by count. Show mixed values and unset values explicitly.
- Multi-value replacement field, **Stage replacement**, **Stage removal**, and **Back**.
- Partial or stale-change feedback with the affected paths. After album-wide staging, expose **Review album changes**.
- Keep visible whether the action targets selected workspace tracks or every indexed track in an album.

## Search and match

- MusicBrainz query field, entity selector for releases, recordings, or artists, and **Search**. Allow direct release or recording lookup by MBID.
- Results with distinguishing metadata where available, including artist, date, country, track count, label, and catalogue information. Provide **Inspect** or a MusicBrainz link as applicable.
- **Preview covers** for release results and the mapping view, with thumbnail gallery and provider feedback.
- Mapping view showing the local track and path, disc and track positions, candidate title, artist, duration, similarity score, and supporting evidence. Flag ambiguity and limited evidence.
- Per-file track selector and **Stage metadata match**. Leave an explicit unchosen state.
- Conflict panel showing draft and candidate values side by side. Provide **Keep draft values and stage match** where allowed, **Replace draft values and stage match**, and **Cancel**. Explain when conflicting MusicBrainz identifiers prevent keeping the draft values.
- Loading, empty, unconfigured provider, and service failure states. Results should remain inspectable independently of writing tags.

## Scripts

- Script textarea, **Allow moves within the same root**, **Preview tag script**, **Preview filename script**, and **Back**.
- Saved-script picker, preset name input, and **Save as preset**, with duplicate-name and validation feedback.
- Expandable function reference with load action, search input, signatures, descriptions, notes, and warnings.
- Tag preview showing affected files, exact before and after values, returned text, and **Stage script changes**.
- Filename preview showing original and proposed locations, new folders, case-only changes, path failures, and collisions. Provide **Review valid renames**.
- Pending, cancelled, failed, timed-out, and no-change preview states.

## Review and commit

- File count, per-file path, current and proposed tag values, explicit removals, artwork comparison, destination paths and new directories, conflicts, and warnings.
- Explicit **Commit [count] files** and **Back**. Explain that commit writes media and that a batch can succeed for some files and fail for others.
- Job handoff to Activity, with written and failed files clearly identified. Leave unsuccessful drafts visible.
- **Review rollback** for eligible completed writes. Reuse the review screen to show the reverse change before committing it.

## Activity, roots, access, and backup

- Configured music-root rows showing label, availability, scan state, and last scan. **Scan**, **Force refresh**, **Pause indexing**, and **Resume indexing** where applicable.
- Access-mode display. **Download database backup** for password-protected deployments, with the host backup route documented for password-free deployments. Root paths and access mode are currently deployment settings.
- Operation history with job type, state, progress counts, and **Details**. Include **Cancel** for active jobs and **Retry** for eligible interrupted, failed, or partial jobs.
- **Older operations** and **Newer operations** for history. **More file results** and **Previous file results** for large per-file reports.
- Job details with individual failures, root-level diagnostics, and the relevant artwork, script, rename, or rollback actions.
- **Reconcile interrupted writes** for jobs that may have touched media. Keep it distinct from retrying a scan or preview.

## Template acceptance checklist

- Every action above has a reachable home on phone, tablet, and desktop. Include layouts for long release names, Japanese text, missing artwork, empty views, loading states, and partial failures.
- Scope, selection count, draft status, and write intent are understandable without relying on color. Provide descriptive form labels, visible keyboard focus, and comfortable touch targets.
- Browse and selection, preview and staging, and writing are distinct steps. Cover previews, searches, scans, and script previews can all run without changing the music files.
- Validate the complete flow from browsing to selecting, editing, reviewing, and committing against disposable files before rollout.
