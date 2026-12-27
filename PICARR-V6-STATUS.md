# Picarr v6 implementation status

[Picarr_Mobile_UI_v6_Codex_Annotated.html](Picarr_Mobile_UI_v6_Codex_Annotated.html) is the source for the live mobile layout and the numbered acceptance criteria. The live frontend uses its Darkly styling, four-tab navigation, artwork and icons, compact workspace selection bar, and editor tabs. Its sample data and `.design-preview-only` controls are excluded. The build serves CSS, fonts, and JavaScript locally.

| Section | Working implementation | Remaining acceptance criteria |
|---|---|---|
| 01. Library | Incremental root scans, stable file IDs, indexed tags and artwork, album/artist/track/folder browsing, cursor pagination, draft, unmatched, read-error, offline, and health filters | Larger-library performance and diagnostic fixture coverage |
| 02. Workspaces | Named persistent workspaces, revision checks, stable album scopes, grouping by release, status, folder, and cluster | Expandable groups with full-workspace coverage and counts |
| 03. Clustering | Folder-aware Picard clustering, persistent cluster IDs, movement into existing or new clusters, and uncluster | Dedicated whole-cluster merge and split controls |
| 04. Lookup | Query and MBID search, contextual recording or release lookup, explicit candidate selection, caching, and retryable jobs | Broader ambiguity tests for multiple unrelated selections |
| 05. Identification | Separate opt-in Chromaprint/AcoustID job with cached results and independent recording selection | Complete cancellation and restart acceptance coverage for fingerprint jobs |
| 06. Release selection | Search result edition details and explicit inspect and map | Release-group alternatives, preferences, and mapping retention across editions |
| 07. Mapping | Release track list, manual choices, match evidence, and draft conflict review | Persisted release-track assignment, unassignment, missing and extra coverage, and duplicate acknowledgement |
| 08. Local-only | Reversible per-file designation, suppression in contextual lookup and identification, manual editing and safe commits | End-to-end offline acceptance run |
| 09. Metadata | Multi-value drafts, custom fields, artwork, persistent per-field protection and unlock, provider and script protection | Full provenance and composition of provider, script, normalisation, and manual values |
| 10. Normalisation | Explicit selection or artist-ID scoped exact replacement with before/after preview and protected-field handling | Persist reusable rules and apply them in the automated pipeline |
| 11. Bulk | Visible-page selection, workspace long press, compact contextual actions, grouped values, replacement and removal | Range and full-scope selection, append, copy, remove value, and find/replace previews |
| 12. Scripts and preferences | Picard interpreter, server presets, bounded tag and filename dry runs, local theme and density preferences | Ordered script manager, full applicable preference configuration, and combined precedence pipeline |
| 13. Commit | Revision-bound preview, verified writes, per-file failures, and retry-safe server plans | Explicit selection of the non-conflicting subset in the review UI |
| 14. File organisation | Filename previews, rename/move checks, collision and hardlink rejection | Explicit hardlink handling policy and full UI acceptance |
| 15. Activity | Durable jobs, scan controls, cancellation, retry, history, and individual outcomes | Complete workspace attribution across job types |
| 16. Recovery | Reconcile interrupted writes and preview supported per-file tag rollback | Broader recovery retention and artwork/path coverage |
| 17. Deployment | Compose service, data volumes, configurable roots, read-only support, and optional Basic authentication | Production deployment verification for this revision |
| 18. Responsive UI | Supplied mobile layout and four tabs, Japanese fonts, and on-phone sheets and the annotated compact workspace interaction | Desktop sidebar/split/inspector and full v6 acceptance coverage |

The supplied HTML is kept intact for visual comparison. Application data must be driven through the server bindings. Tests write only to disposable audio roots.
