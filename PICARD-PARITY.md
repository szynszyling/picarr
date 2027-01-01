# Picard parity

What MusicBrainz Picard does, and where Picarr stands. Picarr is a phone-first
web app working on a server library, so parity means the same results first.
On a wide screen it also has a window laid out like Picard's: menus, toolbar,
file browser, unmatched and matched panes, tag table and cover box. It has no
Cluster button, because files are already grouped into albums when indexed.

**Done** works as in Picard. **Partial** works with the limit given. **To do** is
planned. **Not planned** was decided against. **Needs account** depends on a MusicBrainz login, which Picarr does not
have yet. **Not applicable** belongs to a desktop program.

## Options

| Picard page | Status | Notes |
| --- | --- | --- |
| Metadata: translation, standardisation, punctuation, special names | Partial | The non-album track name is to do |
| Metadata: release and track relationships | Done | |
| Genres | Partial | "Only my genres" needs an account |
| Ratings | Needs account | |
| Preferred releases | Done | Ordered countries, formats, types and statuses, plus discouraged types |
| Tags: saving, timestamps, clearing, preserved and removed tags | Done | |
| Tags: ID3, AAC, AC3, WAVE | Done | |
| Cover art: embedding and cover files | Done | |
| Cover art: providers, image types, processing | Partial | Cover Art Archive (release, then release group) and cover links on the release. Local image files as a source, image types and resizing are to do |
| File naming and moving | Done | Naming scripts with preview and reviewed moves. Extra files follow once the last audio file has left |
| Filename compatibility | Done | |
| Matching | Partial | Picarr scores whole albums with its own thresholds in place of Picard's |
| Lookup | Partial | Automatic analysis and clustering of new files are to do |
| Fingerprinting | Partial | Key comes from the environment. Saving fingerprints to tags is to do |
| CD lookup | Partial | From rip logs (EAC, XLD, whipper, cyanrip, dBpoweramp) or a pasted disc ID; a server has no drive |
| Scripting | Partial | Ordered tagging presets and naming scripts |
| Advanced: ignored files | Done | |
| Option profiles | Partial | Named copies of all settings to switch between; Picard's layered overrides are not copied |
| Network | Partial | Server, port and timeout. Proxy is to do |
| Audio player | Partial | Plays a track or a whole album in the browser; no scrobbling |
| Plugins | Not planned | Running third-party code on the server is a risk with no current need |
| Interface, colours, toolbar, sessions, maintenance, updates | Not applicable | Picarr has its own theme, density and database backup |

## Actions

| Picard action | Status | Notes |
| --- | --- | --- |
| Add files and folders | Done | Configured library roots are indexed |
| Cluster | Done | |
| Lookup and scan (AcoustID) | Done | |
| Search for albums and tracks | Done | |
| Other release versions | Done | Every edition of the release group, from the match review |
| Edit tags, review differences | Done | |
| Save | Done | Verified writes with rollback |
| Refresh release | Done | |
| Remove from workspace | Done | |
| Delete files (trash) | Done | Moves to `.picarr-trash` in the same music folder; restore from Activity |
| Open in browser | Done | MusicBrainz links on each track's Info tab |
| File information | Done | |
| Tags from file names | Done | Preview, then drafts |
| Look up by disc ID | Done | Paste it into Search, or use "Look up from rip log" on an album |
| Look up by ISRC | Done | Paste an ISRC into Search |
| Show cover art in full | Done | Tap the cover on a track |
| Generate fingerprints | Partial | Part of the AcoustID scan |
| Submit AcoustIDs and ISRCs | Needs account | |
| Submit cluster as release | Done | Opens a pre-filled MusicBrainz form to check and submit |
| Submit file as recording | Done | From the track's Info tab, when it has no recording ID |
| Collections | Needs account | |
| Play | Done | Formats the browser can decode |
| Log and history | Partial | Activity lists jobs and failures |
