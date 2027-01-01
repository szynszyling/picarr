<img src="picarr/static/icon.svg" width="72" alt="">

# Picarr

Tag your music library from your phone or computer. Picarr is a self-hosted web app that runs on the server where your music lives, built on [MusicBrainz Picard](https://picard.musicbrainz.org/).

Picarr is an independent project, not affiliated with or endorsed by MetaBrainz. The tagging itself is Picard's work: see [Credits](#credits-and-licence).

<p>
  <img src="docs/screenshots/library.png" width="195" alt="Library grouped by artist">
  <img src="docs/screenshots/album.png" width="195" alt="One album with its tracks">
  <img src="docs/screenshots/review.png" width="195" alt="Reviewing changes before writing them">
  <img src="docs/screenshots/workspace.png" width="195" alt="Workspace with albums to tag">
</p>

> [!IMPORTANT]
> Picarr writes to your audio files. It shows every change for review first and verifies each write, but keep a backup of your music. To try it without any risk, mount your library read-only.

On a computer it opens as a window laid out like Picard's:

<img src="docs/screenshots/desktop.png" width="800" alt="Desktop window with a file browser, unmatched and matched albums, and a table of original and new tags">

## What it does

- **Browse** a large library by album, artist, track or folder. It is indexed once and stays indexed across restarts. Search accepts Japanese readings in kana and romaji.
- **Match** whole albums against MusicBrainz, by tags, disc ID from a rip log, ISRC, or sound (AcoustID).
- **Edit** one track or a whole album. Edits stay as drafts until you review and commit them. Tag writes can be rolled back; changes to embedded artwork cannot.
- **Cover art** from the Cover Art Archive, from links on a release, or your own upload.
- **Rename and move** files with Picard naming scripts, and run Picard tagging scripts.
- **Picard's options**, including translation, genres, release preferences and option profiles. [PICARD-PARITY.md](PICARD-PARITY.md) lists what is and isn't there.

## Install

You need Linux with Docker and Docker Compose. It is tested on x86-64.

```bash
git clone --recurse-submodules https://github.com/szynszyling/picarr.git
cd picarr
cp .env.example .env
mkdir -p data/state data/config data/artwork
python3 -c 'import secrets; print(secrets.token_urlsafe(24))' > data/password
chmod 600 data/password
```

Picard is a git submodule, so `--recurse-submodules` matters: GitHub's ZIP download does not include it. If you cloned without it, run `git submodule update --init`.

Edit `.env`. At least set:

| Setting | Value |
| --- | --- |
| `PICARR_MUSIC_PATH` | Your music folder on this machine |
| `PICARR_UID`, `PICARR_GID` | The user that owns those files (`id` prints yours). Run the commands above as that user |
| `PICARR_CONTACT` | Your email or a web page. MusicBrainz requires it for lookups |
| `PICARR_HOST` | This server's LAN address, to reach Picarr from a phone |

Then start it:

```bash
docker compose up -d --build --wait
```

Open `http://<PICARR_HOST>:8080` and sign in as `picarr` with the password in `data/password`. Go to **Activity** and press **Scan**.

## Using it

### On a phone

1. In **Library**, select albums and press **Lookup**. Matches land in the **Workspace**.
2. Open **Needs attention** for anything Picarr wasn't sure about, and check the proposed release.
3. Press **Review** to see every tag before and after, then **Commit**.

On an album, **More** holds the rest: play, identify by sound, scripts, cover art, rollback and moving files to the trash. Settings are behind the dot in the top corner, under **Full preferences**.

### On a computer

A browser window at least 1000 pixels wide shows the desktop layout.

1. Double-click albums, artists or folders in the file browser on the left to add them. Dragging works too.
2. Select albums under **Unmatched** and press **Lookup**, or drag them to **Albums**.
3. The table at the bottom shows original and new values. Double-click a new value to change it.
4. Press **Save** to review every change, then **Commit**.

Right-click for more, and see **Help → Keyboard shortcuts** for Picard's keys. **View → Use phone layout** switches back.

Files moved to the trash go into a `.picarr-trash` folder at the top of the library. Picarr never erases them; **Activity → Trash** restores them.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `PICARR_MUSIC_PATH` | required | Music folder on the host |
| `PICARR_ROOTS` | none | JSON map of library names to folders inside the container |
| `PICARR_MUSIC_READONLY` | `false` | Index and preview without changing any file |
| `PICARR_CONTACT` | empty | Contact sent to MusicBrainz. Lookups are off without it |
| `PICARR_ACOUSTID_KEY` | empty | AcoustID application key, for identification by sound |
| `PICARR_HOST`, `PICARR_HOST_PORT` | `127.0.0.1`, `8080` | Address and port to publish on |
| `PICARR_UID`, `PICARR_GID` | `1000` | User the container runs as |
| `PICARR_ALLOWED_HOSTS` | empty | Extra hostnames, only when running without a password |
| `PICARR_STATE`, `PICARR_CONFIG_DIR`, `PICARR_ARTWORK_DIR`, `PICARR_PASSWORD_PATH` | under `./data` | Where the index, Picard settings, artwork and password live |
| `TZ` | `UTC` | Time zone for dates |

For several music folders, add one volume per folder in `compose.music.example.yaml` and list each in `PICARR_ROOTS`. Keep the index on local disk, not on a network share.

## Security

Picarr is meant for a trusted network. To reach it from elsewhere, use a VPN or a reverse proxy with TLS: on its own it speaks plain HTTP. See [SECURITY.md](SECURITY.md).

## Back up and upgrade

**Activity → Access and backup** downloads a copy of the index, which holds your drafts, workspaces and history. The same from the server:

```bash
mkdir -p backups
python3 -m picarr.backup --source data/state/picarr.sqlite3 backups/picarr.sqlite3
```

Also keep `data/config` and `data/artwork`. This does not back up your music.

To upgrade, back up first, then:

```bash
git pull
git submodule update
docker compose up -d --build --wait
```

To go back, stop Picarr, put the backup in an empty state folder as `picarr.sqlite3`, point `PICARR_STATE` at it and start the older version. Restoring the index does not undo changes already written to music files.

## Formats

Tag reading and writing is tested for MP3, FLAC, AAC, AC-3, E-AC-3, AIFF, Monkey's Audio, ASF/WMA/WMV, DSF, M4A/M4V, OptimFROG, Ogg Vorbis, Ogg Theora, Opus, Speex, TAK, TTA, WAV and WavPack. Other formats follow what Picard supports. MIDI files are listed but not written.

Files with more than one hard link are not written to. Moves stay within one library folder and filesystem, and never overwrite.

## Without Docker, and development

See [CONTRIBUTING.md](CONTRIBUTING.md).

## Credits and licence

Picarr is built on [MusicBrainz Picard](https://picard.musicbrainz.org/), created by the Picard developers and the [MetaBrainz Foundation](https://metabrainz.org/), and uses its format handlers, MusicBrainz client, scripting and metadata comparison. Picard is included unmodified as a submodule. [CREDITS.md](CREDITS.md) lists all components.

Picarr's source is [GPL-2.0-or-later](LICENSE). Builds that include PyQt6 and pykakasi, such as the Docker image, are distributed under GPL-3.0.
