# SpotiDrome

A self-hosted bridge between Spotify / YouTube Music playlists and a [Navidrome](https://www.navidrome.org/) server. SpotiDrome downloads tracks as FLAC via `yt-dlp`, tags them, and rsyncs them straight into your Navidrome music library — keeping playlists in sync on a schedule.

## Screenshots

![The SpotiDrome dashboard: Spotify playlists on the left, download jobs on the right with a Normalize Volume run in progress](docs/screenshots/dashboard.png)

<p>
  <img src="docs/screenshots/playlist.png" alt="A Spotify playlist opened in SpotiDrome, with Download All and Sync to Navidrome" width="63%">
  <img src="docs/screenshots/maintenance.png" alt="Settings: YouTube cookies and the Library Maintenance tools, each with a weekly automatic run switch" width="35%">
</p>

## Features

- **Spotify playlist sync** — authenticate with Spotify, browse your playlists, download any of them as FLAC.
- **Multi-provider matching** — each track is searched against YouTube Music's own "Songs" catalog first (so podcasts/episodes/reactions can never be picked, since YouTube Music itself excludes them from that category), then YouTube Music's "Videos" category, then a plain YouTube search, then SoundCloud — falling through providers until a candidate's title, artist, and duration all plausibly match. Nothing is ever taken as "result #1" on blind faith.
- **YouTube Music support** — paste a track, album, or playlist URL directly.
- **Automatic Navidrome sync** — after each download, triggers a library scan and creates/updates a matching playlist in Navidrome via the Subsonic API.
- **Scheduled auto-sync** — tracked playlists re-sync automatically on a daily or interval schedule, downloading only new tracks.
- **Automatic tag correction** — if a downloaded track's album tag comes back empty or generic ("Unknown Album", or the playlist's own name), SpotiDrome looks up the real album via `yt-dlp` and re-files the track before it ever reaches Navidrome.
- **Real genre tags** — YouTube's embedded metadata labels every music upload's genre as generic "Music"; SpotiDrome looks up the artist's actual genre (e.g. "Metal", "Synthwave") via the Spotify catalog and tags the file with that instead.
- **Failed Downloads page** — a dedicated page listing every track that couldn't be matched or downloaded automatically, with its failure reason. Paste a direct YouTube/YouTube Music/SoundCloud link for any of them to download it manually — it's tagged, filed, and synced to Navidrome exactly like a normal download.
- **Dead-link detection** — a background job periodically checks whether each track's source YouTube video still resolves, and flags any that don't (never auto-deletes).
- **Duplicate cleanup** — a background sweep finds files that trace back to the exact same source video (via an embedded comment tag) and removes the smaller duplicate, then lets Navidrome's own scanner reconcile the change.
- **Permanent track ignore list** — mark a track (e.g. one that's region- or age-restricted and can't be fetched) to be skipped on all future syncs instead of showing up as a repeated failure.
- **Sync health dashboard** — a panel showing last-sync status per tracked playlist, dead-link counts, and duplicate-sweep results.
- **Library cleanup tools** — scan Navidrome for duplicate or overly long tracks and remove them.
- **Discover Weekly / Daily Discovery** — playlists of songs that aren't in your library yet, made from what you play most (YouTube Music radio for those songs, plus optionally your ListenBrainz Weekly Exploration). They live in a separate Navidrome library, and only the songs you star or play stay. See [Discover](#discover).
- **Several users** — everyone with an account on your Navidrome logs in with it, connects their own Spotify account and gets their synced playlists in their own Navidrome account. Non-admins only see their own playlists and jobs. See [Access & API keys](#access--api-keys).

## Architecture

- `backend/` — a single-process Flask app (`app.py`) running under gunicorn. All background work (downloads, scheduled sync, dead-link checks, duplicate sweeps) runs as daemon threads inside the same process; state is persisted as flat JSON files.
- `frontend/` — a static single-page UI (vanilla HTML/JS) served by nginx, which proxies `/api/*` to the backend.
- Navidrome itself is **not** part of this stack — SpotiDrome connects to an existing Navidrome instance over SSH (for file transfer) and the Subsonic API (for library/playlist management).

## Setup

1. Copy `.env.example` to `.env` and fill in:
   - `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET` / `SPOTIFY_REDIRECT_URI` — from a [Spotify Developer app](https://developer.spotify.com/dashboard).
   - `NAVIDROME_URL` / `NAVIDROME_USER` / `NAVIDROME_PASSWORD` — your Navidrome instance's admin credentials.
   - `SSH_HOST` / `SSH_USER` / `SSH_PORT` / `SSH_MUSIC_PATH` — SSH access to the machine hosting Navidrome's music folder, so downloaded files can be rsynced over. That machine needs `python3` and `rsync`. The Library Maintenance tools read and write tags there with mutagen; SpotiDrome copies its own copy to `~/.cache/spotidrome/py` on that machine the first time, so you don't have to install it. The Library Maintenance tools read the whole library in one go; on a very big or slow library (a NAS share, for example) raise `REMOTE_SCAN_TIMEOUT` (seconds, default 3600) in `.env`.
2. Place an SSH private key (`id_rsa`) authorized on the Navidrome host at `~/.ssh/id_rsa` on the machine running SpotiDrome — it's bind-mounted into the backend container and also doubles as the persistent storage location for the app's runtime state (tracked playlists, job history, schedule config, etc.).
3. Start it with the prebuilt images:
   ```bash
   docker compose pull && docker compose up -d
   ```
   (or build them yourself from this checkout: `docker compose up -d --build`)
4. Open `http://<host>:8080`, log in with your Navidrome account, authenticate with Spotify, and start tracking playlists.

## Updating

Prebuilt images for `linux/amd64` and `linux/arm64` are published to GitHub Container Registry by `.github/workflows/docker-images.yml`:

| Image | |
|---|---|
| `ghcr.io/lun-astra/spotidrome-backend` | Flask API + download pipeline |
| `ghcr.io/lun-astra/spotidrome-frontend` | nginx + web UI |

- `:latest` is rebuilt on every push to `main` **and every week** from scratch, so security fixes in the base images and the newest yt-dlp / ytmusicapi (YouTube breaks old versions regularly) arrive even when the code hasn't changed.
- `:<version>` / `:<major>.<minor>` exist for release tags (`v1.2.3`) if you'd rather pin; change the tag in `docker-compose.yml`.

To update, from the folder with `docker-compose.yml`:
```bash
docker compose pull && docker compose up -d
```
**Settings → SpotiDrome → Check for updates** tells you whether a newer version is out (and what changed), and **Update now** installs it: it pulls the code (when the folder is a git checkout without changes of its own) and the newest images, restarts SpotiDrome and reloads the page. That's done by the small `updater` service in `docker-compose.yml`. It's the only container with the Docker socket and has no network port; the backend (which can be reachable from the internet) only asks it for an update through a file in `~/.ssh/` (see `updater/updater.sh`). Updates only start that way, from an admin's login. If you'd rather not give any container the Docker socket, remove the `updater` service; the button then shows the command above instead. Your settings and state are untouched: they live in `.env` and `~/.ssh/` on the host, not in the images. To update automatically, run that on a schedule (cron) or use [Watchtower](https://containrrr.dev/watchtower/); [Diun](https://crazymax.dev/diun/) only notifies.

The images contain no configuration or secrets: `.env`, the SSH key and all runtime state are mounted at runtime (see `.dockerignore`).

## Discover

Spotify doesn't give apps its Discover Weekly, Daily Mixes or recommendations anymore, so SpotiDrome makes its own (Settings → Discover, per user). It's **off until you switch it on**, because it downloads songs and adds a library to your Navidrome.

**Before you switch it on:** Navidrome has to be **0.58 or newer** (the first version with more than one library), and the account in SpotiDrome's Navidrome settings (`NAVIDROME_USER`) has to be an **admin**, so it can add the Discover library.

**Where the songs go** is worked out by itself the first time, and then stays put:

- **Navidrome runs on the host** (its library is `SSH_MUSIC_PATH`): `/opt/navidrome/discover`.
- **Navidrome runs in Docker or Podman** on the SSH host: SpotiDrome looks up the container that has your music folder and uses a `discover` folder inside its data folder (the `/data` mount, which is always read-write) - no extra mount needed. For example `/srv/navidrome/data/discover` on the host, `/data/discover` for Navidrome. The SSH user needs to be allowed to run `docker` (root or the `docker` group).
- **To choose it yourself** (or when the above can't work, e.g. Navidrome on another machine than the music share), set both in `.env` and mount the folder into Navidrome read-write:
  ```sh
  DISCOVER_MUSIC_PATH=/srv/music-discover    # on the Navidrome host (over SSH)
  DISCOVER_NAVIDROME_PATH=/discover          # as Navidrome sees it (inside its container)
  ```

Your existing library is left alone: Discover never picks songs you already have, only ever deletes files inside its own folder, and the only thing it adds to your library is songs you chose to keep. If something's wrong (old Navidrome, no admin, a folder Navidrome can't see), Settings → Discover says what.


- **Picking:** seed songs are drawn from what you play most in Navidrome (recently played ones count extra for the daily mix). YouTube Music's radio for each seed gives related songs; songs found from several seeds score higher, artists you don't have yet get a small bonus, and there are at most 2 songs per artist (1 in the daily mix). Anything already in the library, on the ignore list or picked before is skipped. Fill in your ListenBrainz username to also get its *Weekly Exploration* picks.
- **Where they go:** a separate folder on the Navidrome host (see above, one subfolder per user), which SpotiDrome adds to Navidrome as its own **Discover** library. The songs are in the playlists *Discover Weekly* and *Daily Discovery*. Admins see every library, so in other Navidrome clients (Symfonium, Feishin, …) pick the main library to keep these songs out of your albums and artists; LunaDrome does that by itself.
- **What stays:** when a mix is made again, the songs from last time are judged:
  - starred, rated 4-5 stars or played 2+ times all the way through → moved into the library (stars and ratings carry over) and added to the playlist *Discover: kept*
  - rated 1 star, or **Not for me** in LunaDrome → deleted right away (checked every 5 minutes)
  - everything else → deleted
- **When:** weekly on the chosen day, daily every day, at the chosen hour; *Make now* makes one straight away. Every user switches their own mixes on in Settings.
- **API:** `GET /discover`, `POST /discover/config`, `POST /discover/run` (`{"mix": "weekly"|"daily"}`), `POST /discover/feedback` (`{"song_id", "action": "keep"|"unkeep"|"reject"}`). LunaDrome keys may call all but `/discover/config`.

## Access & API keys

SpotiDrome can be exposed to the internet: every API route is deny-by-default in `backend/app.py` (`_require_auth`).

- **Web UI:** log in with an account on the destination Navidrome (`NAVIDROME_URL`); the credentials are checked by Navidrome's own `/auth/login`. You get an `HttpOnly`, `SameSite=Lax` session cookie (`Secure` behind https) valid for 30 days. Changes made with that cookie (anything but GET) must also carry `X-SD-Web: 1`, which the pages' shared `auth.js` adds - so another site (even a sibling subdomain, which counts as the same site for cookies) can't make your browser act for you. Log out from Settings → Access. 10 failed logins within 10 minutes lock password login for everyone for 10 minutes; existing sessions and API keys keep working.
- **API keys (apps like LunaDrome):** create one in Settings → Access → API keys. The key (`sdk_…`) is shown **once**; only its SHA-256 hash is stored (`~/.ssh/api_keys.json`). Send it as `Authorization: Bearer <key>` (or `X-API-Key: <key>`). Revoke it there at any time. Each key has a scope:
  - **LunaDrome:** `GET /session`, `GET /search`, `GET /search/album/<browseId>`, `POST /ytmusic/info`, `POST /ytmusic/download`, `GET /jobs`, `GET /jobs/<id>`, `POST /jobs/<id>/skip|cancel`, `GET /ytdlp/version`. Anything else is `403`.
  - **Full access:** everything the web UI can do, except managing API keys (that always needs a web login).
- **Several users:** every Navidrome user can log in. Each connects their **own Spotify account** (through the one Spotify app) and gets their synced playlists in **their own Navidrome account**; auto-sync reads each tracked playlist with its owner's Spotify login. Navidrome **admins** can do everything; other users only see their own Spotify/YouTube Music playlists, tracked playlists and jobs (`USER_ROUTES` in `backend/app.py`). The account in `NAVIDROME_USER` / the Navidrome settings keeps the original Spotify login and tracked playlists.
  - At login SpotiDrome keeps a Subsonic token (`md5(password + salt)` + salt, not the password) per user in `~/.ssh/user_credentials.json` (mode 600), so auto-sync can update their playlists later. Spotify logins are in `~/.ssh/spotify_tokens/`; a user can switch account in Settings → Access.
  - **Switching user:** Settings → Access → **Log out**, then log in with the other Navidrome account. The login is per browser, so two people can use SpotiDrome at the same time (or one person in a second browser/private window).
  - **All users are active at once:** auto-sync keeps every user's tracked playlists in sync whether or not they're logged in. Downloads from all users share one job queue and run one after another; admins see every job, other users only their own.
  - A Spotify app in **Development mode** only works for accounts its owner adds under **User Management** in the Spotify Developer Dashboard - add each user's Spotify e-mail there. Others get a clear message after connecting.
- `GET /session` tells a client who it is (`logged_in`, `via: session|api_key`, `scope`) - handy as a connection test for an API key.
- The backend port (`5000`) is bound to `127.0.0.1` only; everything goes through the frontend's `/api/` proxy. Put a TLS reverse proxy in front of port `8080` for internet access (it should send `X-Forwarded-Proto: https`):
  - Proxy **everything** (one `location /`) to `http://<host>:8080`, and keep the path unchanged: no separate `location /api/` pointing at `:5000` (not reachable from the LAN), and no `proxy_pass http://<host>:8080/;` with a trailing slash inside `location /api/` (that strips `/api`, so API calls get the web page back).
  - Symptom of either: the page loads but shows a red "Can't reach the SpotiDrome API" bar (HTTP 403/502 or 200 with HTML).

## Notes

- Runtime state (tracked playlists, job history, dead-link/duplicate reports, schedule config) lives under `~/.ssh/` on the host, not in this repository.
- **Albums are recognised by ID, not only by name.** Spotify downloads store the Spotify album ID (`SPOTIFY_ALBUM_ID`) and the track's ISRC in the tags. A new track whose album ID is already in the library joins that album under the library's existing name, folder and album artist, even after the album was renamed on Spotify. *Fill in Track Numbers* also adds album IDs to existing tracks it can match.
- **Album names stay consistent with the library.** Streaming services rename and re-spell releases over time (e.g. `X, Vol. 5 (Music from ...)` later becoming `Songs Part Five`, or `Rwby` vs `RWBY`). Before a download picks its album, SpotiDrome reuses an existing album folder whose name only differs in upper/lower case, and applies rename rules from `~/.ssh/album_aliases.json`:
  ```json
  {"Songs Part Five": {"album": "My Album, Vol. 5", "folder": "My Album, Vol. 5", "only_artist": ["Some Artist"]}}
  ```
  Keys are source album names (case-insensitive); `folder` is only needed when an existing folder's name differs from the album tag; `only_artist` limits the rule to tracks whose (album) artist contains one of the names. Renaming happens in the job log as `🏷 Album: … → …`.
- **Library Maintenance** (Settings): each action has a manual button plus an optional weekly automatic run, one per day, all off by default: Mon *Fill in Track Numbers* (adds official track/disc numbers to tracks without them: Spotify, else the YT Music album of the source video; exact album + title matches only, never overwrites), Tue *Relabel Genres*, Wed *Normalize Volume*, Thu *Fix Broken Entries*, Fri *Consolidate Editions* (completes albums split across Deluxe/Remastered editions, and copies a song you got from its single into the full album it is on; copies, never moves), Sat *Mismatched Tracks* scan. Scheduled runs start after 04:00 UTC (after the default auto-sync) and wait while another job is running. Failed Downloads and Long Tracks stay manual (review pages). Switches are stored in `~/.ssh/maintenance_schedule.json`.
- Spotify downloads are tagged with Spotify's track and disc numbers, so albums play in order. (Tracks from plain YouTube playlists carry no album position, except LunaDrome's whole-album downloads.)
- **LunaDrome integration** ("Download via SpotiDrome" in the LunaDrome player): LunaDrome talks to the same `/api` the web UI uses (`http://<host>:8080/api`). `GET /search?q=` returns YouTube Music songs + albums and plain YouTube videos (Jamidrome's ranking: real releases first); `GET /search/album/<browseId>` returns an album's tracks and the playlist URL to download. Downloads go through `POST /ytmusic/download` with `sync_playlist: false, track_for_sync: false` (library only: no Navidrome playlist, no auto-sync entry), optionally `album` (album name hint) and `job_label`; for a whole album also `complete_album: true` + `album_artist` (every track goes into that album's folder even if it exists elsewhere, e.g. as a single - only a copy already in that folder is skipped - tagged with one album artist and track numbers); progress via `GET /jobs/<id>`. LunaDrome authenticates with an API key (see **Access & API keys**).
