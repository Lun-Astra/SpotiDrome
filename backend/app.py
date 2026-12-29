import os, json, threading, time, re, subprocess, shutil, signal, sys, shlex, difflib, uuid, base64, hashlib, secrets, random
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FutureTimeoutError
import requests as http
from flask import Flask, jsonify, request, Response, g
from flask_cors import CORS
import spotipy
from spotipy.oauth2 import SpotifyOAuth
import mutagen
from mutagen.flac import FLAC
from mutagen.id3 import ID3, TIT2, TPE1, TPE2, TALB, TCON, COMM, TRCK, TPOS, TXXX, TSRC, error as ID3Error
from ytmusicapi import YTMusic
from ytmusicapi.navigation import nav, SINGLE_COLUMN_TAB, SECTION_LIST

app = Flask(__name__)
CORS(app)

DOWNLOAD_DIR          = "/downloads"

def _pot_args_for_client(player_client):
    return ["--extractor-args", "youtubepot-bgutilhttp:base_url=http://bgutil-pot:4416",
            "--extractor-args", f"youtube:player_client={player_client}",
            "--remote-components", "ejs:github"]

YTDLP_POT_ARGS        = _pot_args_for_client("mweb")
# Sources (YouTube Music, YouTube, SoundCloud) are mastered at wildly
# different loudness levels, so tracks land in the library at wildly
# different volumes. Every download gets normalized to a single target
# loudness on the way to FLAC via ffmpeg's loudnorm filter, single-pass
# (no separate measure step, since that would mean downloading/decoding
# the audio twice per track). -16 LUFS / -1.5dB true peak / 11 LU range
# are the commonly recommended values for music (vs. -23 LUFS for broadcast).
LOUDNORM_FILTER        = "loudnorm=I=-16:TP=-1.5:LRA=11"
SPOTIFY_CLIENT_ID     = os.environ.get("SPOTIFY_CLIENT_ID", "")
SPOTIFY_CLIENT_SECRET = os.environ.get("SPOTIFY_CLIENT_SECRET", "")
SPOTIFY_REDIRECT_URI  = os.environ.get("SPOTIFY_REDIRECT_URI", "http://localhost:8080/callback")
NAVIDROME_CONFIG_FILE = "/root/.ssh/navidrome_config.json"
SOURCE_NAVIDROME_CONFIG_FILE = "/root/.ssh/source_navidrome_config.json"  # a *different* person's Navidrome, browsed as a download source
SSH_CONFIG_FILE       = "/root/.ssh/ssh_config.json"
TRACKED_FILE          = "/root/.ssh/tracked_playlists.json"
SCHEDULE_CONFIG_FILE  = "/root/.ssh/schedule_config.json"
JOBS_FILE             = "/root/.ssh/jobs.json"
DEAD_LINKS_FILE       = "/root/.ssh/dead_links.json"
IGNORED_TRACKS_FILE   = "/root/.ssh/ignored_tracks.json"
DUPLICATE_REPORT_FILE = "/root/.ssh/duplicate_report.json"
TITLE_DUPLICATE_REPORT_FILE = "/root/.ssh/title_duplicate_report.json"
MAX_TITLE_DEDUPE_PER_RUN = 150  # safety cap — see scan_and_dedupe_by_title
SYNC_HEALTH_FILE      = "/root/.ssh/sync_health.json"
FAILED_TRACKS_FILE    = "/root/.ssh/failed_tracks.json"
LONG_TRACK_WHITELIST_FILE = "/root/.ssh/long_track_whitelist.json"
LONG_TRACK_THRESHOLD_SEC  = 15 * 60  # 15 minutes

# ─── Access control (web login sessions + API keys) ────────────────────────
# SpotiDrome is reachable from the internet, so every route is deny-by-default:
# a request needs either a web session (cookie, from logging in with an
# account on the destination Navidrome) or an API key (for apps like
# LunaDrome). Only the login endpoint and the "who am I" check are public.
# Keys and session tokens are stored as SHA-256 hashes, never in the clear.
#
# Several people can use one SpotiDrome (GitHub #10): every Navidrome user
# logs in with their own account, connects their own Spotify account (all
# through the one Spotify app) and gets their synced playlists in their own
# Navidrome account. Navidrome admins can do everything; other users only
# what USER_ROUTES allows - their own Spotify playlists, YouTube Music
# playlists and their own jobs. The account SpotiDrome itself is configured
# with (navidrome_config.json) keeps the original Spotify login and the
# tracked playlists that have no owner.
SESSIONS_FILE    = "/root/.ssh/web_sessions.json"
API_KEYS_FILE    = "/root/.ssh/api_keys.json"
# Per user: a Subsonic token (md5(password + salt)) + salt - enough to update
# their playlists later (auto-sync) without keeping the password itself.
USER_CREDENTIALS_FILE = "/root/.ssh/user_credentials.json"
SPOTIFY_TOKENS_DIR    = "/root/.ssh/spotify_tokens"
DEFAULT_SPOTIFY_CACHE = "/root/.ssh/.spotify_cache"
SESSION_COOKIE   = "sd_session"
SESSION_TTL_SEC  = 30 * 24 * 3600
LAST_SEEN_WRITE_SEC = 300   # don't rewrite the store on every single request

# What an API key may call, per scope. "lunadrome" is what LunaDrome needs:
# search, album lookup, YT Music downloads and following its jobs, and replacing
# a wrong song with a link picked in the app (/track/flag-wrong) - it can't
# change settings, delete other tracks or mint keys. "full" is everything the web
# UI can do except managing API keys (that always needs a real login).
API_KEY_SCOPES = {
    "lunadrome": {
        ("GET", "/session"),
        ("GET", "/search"),
        ("GET", "/search/album/<browse_id>"),
        ("GET", "/search/artist"),
        ("POST", "/ytmusic/info"),
        ("POST", "/ytmusic/download"),
        ("GET", "/jobs"),
        ("GET", "/jobs/<job_id>"),
        ("POST", "/jobs/<job_id>/skip"),
        ("POST", "/jobs/<job_id>/cancel"),
        ("GET", "/ytdlp/version"),
        ("GET", "/discover"),
        ("POST", "/discover/run"),
        ("POST", "/discover/feedback"),
        ("POST", "/track/flag-wrong"),
        ("GET", "/search/lyrics"),
    },
    "full": None,  # None = every route
}
PUBLIC_ROUTES = {("POST", "/session/login"), ("GET", "/session"), ("POST", "/session/logout")}
# What a Navidrome user who isn't an admin may call (see the top of this section).
USER_ROUTES = {
    ("GET", "/auth/status"),
    ("GET", "/auth/callback"),
    ("POST", "/auth/disconnect"),
    ("GET", "/playlists"),
    ("GET", "/playlist/<playlist_id>/tracks"),
    ("GET", "/tracked"),
    ("DELETE", "/tracked/<playlist_id>"),
    ("POST", "/download"),
    ("POST", "/ytmusic/info"),
    ("POST", "/ytmusic/download"),
    ("GET", "/jobs"),
    ("GET", "/jobs/<job_id>"),
    ("POST", "/jobs/<job_id>/skip"),
    ("POST", "/jobs/<job_id>/cancel"),
    ("GET", "/discover"),
    ("POST", "/discover/config"),
    ("POST", "/discover/run"),
    ("POST", "/discover/feedback"),
}
SESSION_ONLY_ROUTES = {("GET", "/api-keys"), ("POST", "/api-keys"), ("DELETE", "/api-keys/<key_id>")}

# Password guessing is limited globally (not per client, so it can't be
# dodged by spreading guesses over many IPs): 10 wrong logins within 10
# minutes lock password login for 10 minutes. Existing sessions and API keys
# keep working during a lockout.
LOGIN_MAX_FAILURES = 10
LOGIN_FAILURE_WINDOW_SEC = 600
LOGIN_LOCKOUT_SEC = 600

_auth_lock = threading.Lock()
_login_failures = []
_login_locked_until = 0.0


def _hash_secret(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


def _load_auth_store(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


def _save_auth_store(path, data):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def _request_is_https():
    return request.is_secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https"


def _session_from_request():
    """Returns (token_hash, session dict) for a live session cookie, else (None, None)."""
    token = request.cookies.get(SESSION_COOKIE, "")
    if not token:
        return None, None
    h = _hash_secret(token)
    now = time.time()
    with _auth_lock:
        sessions = _load_auth_store(SESSIONS_FILE)
        s = sessions.get(h)
        if not s or s.get("expires_at", 0) <= now:
            return None, None
        if now - s.get("last_seen_at", 0) > LAST_SEEN_WRITE_SEC:
            s["last_seen_at"] = now
            _save_auth_store(SESSIONS_FILE, sessions)
    return h, s


def _api_key_from_request():
    """Returns the key record for a valid API key header, else None."""
    auth = request.headers.get("Authorization", "")
    key = auth[7:].strip() if auth[:7].lower() == "bearer " else request.headers.get("X-API-Key", "").strip()
    if not key:
        return None
    h = _hash_secret(key)
    now = time.time()
    with _auth_lock:
        keys = _load_auth_store(API_KEYS_FILE)
        for k in keys.values():
            if secrets.compare_digest(k.get("hash", ""), h):
                if now - (k.get("last_used_at") or 0) > LAST_SEEN_WRITE_SEC:
                    k["last_used_at"] = now
                    _save_auth_store(API_KEYS_FILE, keys)
                return k
    return None


def _identify():
    """Who is making this request: a dict describing the session or key, or None."""
    _h, s = _session_from_request()
    if s:
        # Sessions from before multi-user logins were all admins.
        return {"via": "session", "user": s["user"], "scope": "full", "admin": s.get("admin", True)}
    k = _api_key_from_request()
    if k:
        return {"via": "api_key", "key_id": k["id"], "key_name": k["name"], "scope": k["scope"], "admin": True}
    return None


def current_user():
    """The Navidrome user of this request's web login; None for an API key (which
    acts as SpotiDrome's own account) or outside a request (auto-sync)."""
    try:
        who = g.get("who")
    except RuntimeError:   # not in a request
        return None
    return who["user"] if who and who["via"] == "session" else None


def is_admin():
    try:
        who = g.get("who")
    except RuntimeError:
        return True
    return bool(who and who.get("admin"))


@app.before_request
def _require_auth():
    if request.method == "OPTIONS":   # CORS preflight carries no credentials
        return None
    rule = request.url_rule.rule if request.url_rule else None
    if rule is None:                  # unknown URL - let Flask answer 404
        return None
    route = (request.method, rule)
    if route in PUBLIC_ROUTES:
        return None
    who = _identify()
    if not who:
        return jsonify({"error": "Login required", "login_required": True}), 401
    g.who = who
    if not who["admin"] and route not in USER_ROUTES:
        return jsonify({"error": "Only Navidrome admins can do this"}), 403
    # A logged-in browser sends its cookie on any request to this site - also
    # ones another page (e.g. a sibling subdomain of the same domain, which SameSite
    # treats as the same site) makes it send. So a change made with the cookie
    # must also carry the header our own pages add (auth.js); another origin
    # can't add a custom header without a CORS preflight, which fails for
    # credentialed requests here.
    if who["via"] == "session" and request.method not in ("GET", "HEAD") \
            and request.headers.get("X-SD-Web") != "1":
        return jsonify({"error": "Missing X-SD-Web header"}), 403
    if route in SESSION_ONLY_ROUTES and who["via"] != "session":
        return jsonify({"error": "Managing API keys needs a web login, not an API key"}), 403
    allowed = API_KEY_SCOPES.get(who["scope"])
    if who["via"] == "api_key" and allowed is not None and route not in allowed:
        return jsonify({"error": f"This API key's scope ({who['scope']}) doesn't allow "
                                 f"{request.method} {rule}"}), 403
    return None


def _navidrome_login(username, password):
    """Checks the credentials against the destination Navidrome's own login - any
    user of that Navidrome may log in. Returns (ok, error, info) with info =
    {"user": the name as Navidrome spells it, "admin": bool}."""
    cfg = load_nd_config()
    if not cfg:
        return False, "Navidrome isn't configured on the server", None
    try:
        r = http.post(f"{cfg['url']}/auth/login", json={"username": username, "password": password}, timeout=15)
    except Exception:
        return False, "Couldn't reach Navidrome to check the login", None
    if r.status_code != 200:
        return False, "Wrong username or password", None
    d = r.json()
    return True, None, {"user": d.get("username") or username, "admin": bool(d.get("isAdmin"))}


@app.route("/session", methods=["GET"])
def session_get():
    who = _identify()
    if not who:
        return jsonify({"logged_in": False})
    return jsonify({"logged_in": True, **who,
                    "own_spotify": who["via"] == "session" and not is_default_user(who["user"])})


@app.route("/session/login", methods=["POST"])
def session_login():
    global _login_locked_until
    data = request.json or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    if not username or not password:
        return jsonify({"error": "Username and password required"}), 400
    with _auth_lock:
        if time.time() < _login_locked_until:
            return jsonify({"error": "Too many failed logins - try again in a few minutes"}), 429
    ok, err, info = _navidrome_login(username, password)
    if not ok:
        now = time.time()
        with _auth_lock:
            _login_failures[:] = [t for t in _login_failures if now - t < LOGIN_FAILURE_WINDOW_SEC] + [now]
            if len(_login_failures) >= LOGIN_MAX_FAILURES:
                _login_locked_until = now + LOGIN_LOCKOUT_SEC
                _login_failures.clear()
                print(f"[auth] {LOGIN_MAX_FAILURES} failed logins in {LOGIN_FAILURE_WINDOW_SEC}s - "
                      f"password login locked for {LOGIN_LOCKOUT_SEC}s", file=sys.stderr, flush=True)
        time.sleep(1)
        return jsonify({"error": err}), 403
    username = info["user"]
    save_user_credentials(username, password)
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _auth_lock:
        sessions = _load_auth_store(SESSIONS_FILE)
        sessions = {h: s for h, s in sessions.items() if s.get("expires_at", 0) > now}
        sessions[_hash_secret(token)] = {"user": username, "admin": info["admin"], "created_at": now,
                                         "last_seen_at": now, "expires_at": now + SESSION_TTL_SEC}
        _save_auth_store(SESSIONS_FILE, sessions)
    resp = jsonify({"logged_in": True, "user": username, "admin": info["admin"]})
    resp.set_cookie(SESSION_COOKIE, token, max_age=SESSION_TTL_SEC, httponly=True,
                    secure=_request_is_https(), samesite="Lax", path="/")
    return resp


@app.route("/session/logout", methods=["POST"])
def session_logout():
    h, _s = _session_from_request()
    if h:
        with _auth_lock:
            sessions = _load_auth_store(SESSIONS_FILE)
            sessions.pop(h, None)
            _save_auth_store(SESSIONS_FILE, sessions)
    resp = jsonify({"logged_in": False})
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


def _public_key_record(k):
    return {f: k.get(f) for f in ("id", "name", "scope", "prefix", "created_at", "created_by", "last_used_at")}


@app.route("/api-keys", methods=["GET"])
def api_keys_list():
    keys = _load_auth_store(API_KEYS_FILE)
    return jsonify(sorted((_public_key_record(k) for k in keys.values()),
                          key=lambda k: k.get("created_at") or 0, reverse=True))


@app.route("/api-keys", methods=["POST"])
def api_keys_create():
    data = request.json or {}
    name = (data.get("name") or "").strip()[:60]
    scope = data.get("scope") or "lunadrome"
    if not name:
        return jsonify({"error": "Give the key a name (e.g. \"LunaDrome on my PC\")"}), 400
    if scope not in API_KEY_SCOPES:
        return jsonify({"error": f"Unknown scope - use one of: {', '.join(API_KEY_SCOPES)}"}), 400
    key = "sdk_" + secrets.token_urlsafe(32)
    now = time.time()
    record = {"id": uuid.uuid4().hex[:12], "name": name, "scope": scope, "prefix": key[:10],
              "hash": _hash_secret(key), "created_at": now, "created_by": _identify()["user"],
              "last_used_at": None}
    with _auth_lock:
        keys = _load_auth_store(API_KEYS_FILE)
        keys[record["id"]] = record
        _save_auth_store(API_KEYS_FILE, keys)
    # The only time the full key is ever returned - only its hash is stored.
    return jsonify({**_public_key_record(record), "key": key}), 201


@app.route("/api-keys/<key_id>", methods=["DELETE"])
def api_keys_revoke(key_id):
    with _auth_lock:
        keys = _load_auth_store(API_KEYS_FILE)
        if key_id not in keys:
            return jsonify({"error": "No such key"}), 404
        keys.pop(key_id)
        _save_auth_store(API_KEYS_FILE, keys)
    return jsonify({"ok": True})

jobs = {}
job_lock = threading.Lock()
nd_playlist_lock = threading.Lock()

def save_jobs():
    """Write atomically (temp file + rename) so a crash or a concurrent
    reader can never observe a half-written file — that torn read is
    exactly what used to make load_jobs() (see below) fall back to an
    empty dict, which a subsequent save would then happily make permanent."""
    try:
        tmp_path = f"{JOBS_FILE}.tmp"
        with open(tmp_path, "w") as f:
            json.dump(jobs, f)
        os.replace(tmp_path, JOBS_FILE)
    except Exception as e:
        print(f"[jobs] Failed to save {JOBS_FILE}: {e}", file=sys.stderr)

def load_jobs():
    """Only reset to an empty dict when the file genuinely doesn't exist
    yet (first run). If it exists but fails to read/parse, that's a real
    problem — corruption, a torn read, whatever — and silently treating it
    as "no jobs" is how a single bad read used to turn into permanent data
    loss the moment anything next called save_jobs(). Keep whatever's
    already in memory instead and log loudly."""
    global jobs
    if not os.path.exists(JOBS_FILE):
        jobs = {}
        return
    try:
        with open(JOBS_FILE) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError(f"expected a JSON object, got {type(data).__name__}")
        jobs = data
    except Exception as e:
        print(f"[jobs] Failed to load {JOBS_FILE}, keeping in-memory state "
              f"({len(jobs)} job(s)) rather than wiping it: {e}", file=sys.stderr)

load_jobs()

def _mark_stale_jobs_interrupted():
    """A job left in a non-terminal status ('running' / 'scanning' /
    'uploading') on disk always means its worker thread died with the
    previous process (container restart, crash) — nothing resumes it, so
    without this it looks like a live job forever in the UI (and the /jobs
    list endpoint re-saving it on every poll just keeps that stale
    'running' state alive on disk too). Close it out honestly on startup
    instead of leaving a ghost job that never finishes."""
    changed = False
    for job in jobs.values():
        if job.get("status") in ("running", "scanning", "uploading"):
            job["status"] = "done"
            job["current_track"] = None
            job.setdefault("log", []).append(
                "⚠ Interrupted by a server restart — re-run this if it didn't finish")
            changed = True
    if changed:
        save_jobs()

_mark_stale_jobs_interrupted()

ACTIVE_JOB_STATES = ("pending", "running", "scanning", "uploading")
JOB_KEEP_DAYS = 14
JOB_KEEP_MAX = 40

def _job_ms(job_id):
    """Every job id ends in its start time in ms (job_<ms>, auto_<ms>, ...)."""
    tail = str(job_id).rsplit("_", 1)[-1]
    return int(tail) if tail.isdigit() else 0

def prune_jobs():
    """The history used to grow forever (700+ jobs, a 33 MB jobs.json that every
    save rewrote). Keep running jobs, and of the finished ones the newest
    JOB_KEEP_MAX from the last JOB_KEEP_DAYS days. Call with job_lock held
    (or before any worker thread exists). Returns how many were removed."""
    cutoff = (time.time() - JOB_KEEP_DAYS * 86400) * 1000
    finished = sorted((k for k, j in jobs.items() if j.get("status") not in ACTIVE_JOB_STATES),
                      key=_job_ms, reverse=True)
    drop = [k for i, k in enumerate(finished) if i >= JOB_KEEP_MAX or _job_ms(k) < cutoff]
    for k in drop:
        jobs.pop(k, None)
    return len(drop)

if prune_jobs():
    save_jobs()

# ─── Tracked playlists ────────────────────────────────────────────────────────

def load_tracked():
    try:
        with open(TRACKED_FILE) as f:
            return json.load(f)
    except Exception:
        return {}

def save_tracked(data):
    with open(TRACKED_FILE, "w") as f:
        json.dump(data, f, indent=2)

def yt_playlist_id(url):
    return f"yt_{re.sub(r'[^a-zA-Z0-9]', '_', url)[:60]}"

# ─── Permanently ignored tracks ─────────────────────────────────────────────

def track_ignore_key(artist, title):
    return f"{(artist or '').strip().lower()}|{(title or '').strip().lower()}"

def load_ignored_tracks():
    try:
        with open(IGNORED_TRACKS_FILE) as f:
            return json.load(f)
    except Exception:
        return {}

def save_ignored_tracks(data):
    with open(IGNORED_TRACKS_FILE, "w") as f:
        json.dump(data, f, indent=2)

def is_track_ignored(artist, title):
    return track_ignore_key(artist, title) in load_ignored_tracks()

# ─── Long-track whitelist ───────────────────────────────────────────────────
# Separate from the permanent-ignore list above: whitelisting a track just
# hides it from the /library/long-tracks report (it's a legitimately long
# track, e.g. a DJ mix or a live medley) — it does NOT stop it from being
# (re)downloaded. Removing a long track is the opposite: it deletes the file
# and *also* adds it to the permanent-ignore list so it's never fetched again.

def load_long_track_whitelist():
    try:
        with open(LONG_TRACK_WHITELIST_FILE) as f:
            return json.load(f)
    except Exception:
        return {}

def save_long_track_whitelist(data):
    with open(LONG_TRACK_WHITELIST_FILE, "w") as f:
        json.dump(data, f, indent=2)

# ─── Failed downloads (manual-retry queue) ──────────────────────────────────

failed_tracks_lock = threading.Lock()

def load_failed_tracks():
    try:
        with open(FAILED_TRACKS_FILE) as f:
            return json.load(f)
    except Exception:
        return {}

def save_failed_tracks(data):
    with open(FAILED_TRACKS_FILE, "w") as f:
        json.dump(data, f, indent=2)

def record_failed_track(track, playlist_id, playlist_name, reason):
    """Remember a track that failed every download attempt, so it can be
    listed on the Failed Downloads page and retried later with a manually
    supplied link. Keyed the same way as the permanent-ignore list, so a
    later successful download or an explicit ignore both naturally
    supersede it."""
    key = track_ignore_key(track.get("artist"), track.get("name"))
    with failed_tracks_lock:
        data = load_failed_tracks()
        data[key] = {
            "artist": track.get("artist"),
            "name": track.get("name"),
            "album": track.get("album"),
            "album_artist": track.get("album_artist"),
            "duration_ms": track.get("duration_ms", 0),
            "explicit": track.get("explicit"),
            "spotify_album_id": track.get("spotify_album_id"),
            "playlist_id": playlist_id,
            "playlist_name": playlist_name,
            "reason": reason,
            "last_attempt": datetime.utcnow().isoformat(),
        }
        save_failed_tracks(data)

def clear_failed_track(artist, name):
    key = track_ignore_key(artist, name)
    with failed_tracks_lock:
        data = load_failed_tracks()
        if key in data:
            del data[key]
            save_failed_tracks(data)

def track_playlist(playlist_id, playlist_name, tracks, owner=None):
    data = load_tracked()
    entry = {
        "id": playlist_id,
        "name": playlist_name,
        "tracks": tracks,
        "last_synced": datetime.utcnow().isoformat(),
    }
    if not is_default_user(owner):
        entry["owner"] = owner
    data[tracked_key(playlist_id, owner)] = entry
    save_tracked(data)

# ─── SSH config ───────────────────────────────────────────────────────────────

def load_ssh_config():
    host = os.environ.get("SSH_HOST", "")
    user = os.environ.get("SSH_USER", "")
    port = os.environ.get("SSH_PORT", "22")
    path = os.environ.get("SSH_MUSIC_PATH", "/opt/navidrome/music")
    if host and user:
        return {"host": host, "user": user, "port": int(port), "music_path": path}
    try:
        with open(SSH_CONFIG_FILE) as f:
            return json.load(f)
    except Exception:
        return None

def save_ssh_config(host, user, port, music_path):
    with open(SSH_CONFIG_FILE, "w") as f:
        json.dump({"host": host, "user": user, "port": int(port), "music_path": music_path}, f)

def ssh_key_exists():
    return os.path.exists("/root/.ssh/id_rsa")

def generate_ssh_key():
    if not ssh_key_exists():
        subprocess.run(["ssh-keygen", "-t", "rsa", "-b", "4096", "-N", "", "-f", "/root/.ssh/id_rsa"],
                       capture_output=True)

def get_public_key():
    generate_ssh_key()
    try:
        with open("/root/.ssh/id_rsa.pub") as f:
            return f.read().strip()
    except Exception:
        return None

def test_ssh(cfg):
    cmd = ["ssh", "-i", "/root/.ssh/id_rsa",
           "-p", str(cfg["port"]),
           "-o", "StrictHostKeyChecking=no",
           "-o", "ConnectTimeout=8",
           "-o", "BatchMode=yes",
           f"{cfg['user']}@{cfg['host']}", "echo ok"]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    return result.returncode == 0, result.stderr.strip()

def get_remote_files(remote_dir, cfg):
    """Get list of all files in a remote directory in one SSH call."""
    try:
        cmd = ["ssh", "-i", "/root/.ssh/id_rsa",
               "-p", str(cfg["port"]),
               "-o", "StrictHostKeyChecking=no",
               "-o", "BatchMode=yes",
               "-o", "ConnectTimeout=5",
               f"{cfg['user']}@{cfg['host']}",
               f"ls '{remote_dir}' 2>/dev/null || echo ''"]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return set(result.stdout.strip().split("\n")) if result.stdout.strip() else set()
    except Exception:
        return set()

def get_all_remote_files(cfg):
    """Get ALL filenames (basenames only) across entire music library in one
    SSH call — this is the source of truth every download worker's dedup
    check (_remote_duplicate_exists) runs against, so a failure here is
    silently catastrophic: an empty return makes EVERY track in the run
    look like it's missing, triggering a full redundant redownload of the
    whole library. 30s used to be the timeout; _VERIFY_SCAN_SCRIPT's
    comparable whole-library walk elsewhere in this file already needed
    180s of headroom on a small (low-CPU/low-RAM, swapping) Navidrome
    host, so 30s was thin margin even though a `find` over a few thousand
    files measured well under a second when the host was idle — under any
    real contention (a concurrent rsync batch, Navidrome's own scan) 30s
    isn't a safe bet. Widened to match, and logs loudly on failure instead
    of quietly returning an empty set with no trace anywhere but a
    swallowed exception."""
    try:
        cmd = ["ssh", "-i", "/root/.ssh/id_rsa",
               "-p", str(cfg["port"]),
               "-o", "StrictHostKeyChecking=no",
               "-o", "BatchMode=yes",
               "-o", "ConnectTimeout=5",
               f"{cfg['user']}@{cfg['host']}",
               f"find '{cfg['music_path']}' -name '*.flac' -printf '%f\n' 2>/dev/null"]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        return set(result.stdout.strip().split("\n")) if result.stdout.strip() else set()
    except Exception as e:
        print(f"[dedup] get_all_remote_files failed — every track this run will look "
              f"'missing' and may be redownloaded: {e}", file=sys.stderr)
        return set()

def rsync_to_remote(local_dir, cfg, job_id=None, to_root=True):
    """Returns True/False — deliberately never raises. This used to let a
    subprocess.TimeoutExpired (or any other subprocess failure) propagate
    straight out of subprocess.run() uncaught. Nothing up the call chain
    catches that: batch_upload_and_cleanup -> download_worker/
    ytmusic_download_worker -> auto_sync_worker's per-playlist loop has no
    try/except either, so an exception here used to silently kill the
    entire nightly auto-sync thread mid-run — the playlist being rsynced
    stayed stuck at status 'uploading' forever (nothing ever set it to
    'done'), and every tracked playlist after it in that run never got
    its turn at all, with no error surfaced anywhere except a Python
    traceback in the container's stderr nobody was looking at. On an
    underpowered Navidrome host (little CPU/RAM, swapping under load)
    a big batch rsync taking longer than the
    600s timeout below is a completely realistic way to trigger this, and
    is exactly what happened in practice (auto-sync stuck on "rsyncing"
    — the stuck job's own next-restart cleanup
    mislabeled it as interrupted by a server restart, when the real cause
    was this uncaught timeout hours earlier)."""
    def log(msg):
        if job_id:
            with job_lock:
                jobs[job_id]["log"].append(msg)
    dest = f"{cfg['user']}@{cfg['host']}:{cfg['music_path']}/"
    folder_name = os.path.basename(local_dir)
    target = dest if to_root else f"{dest}{folder_name}/"
    cmd = ["rsync", "-av",
           "-e", f"ssh -i /root/.ssh/id_rsa -p {cfg['port']} -o StrictHostKeyChecking=no -o BatchMode=yes",
           local_dir + "/",
           target]
    log(f"📤 Rsyncing {folder_name} to {cfg['host']}…")
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        log("✗ Rsync timed out after 10 min — the Navidrome host may be overloaded, try again later")
        return False
    except Exception as e:
        log(f"✗ Rsync failed to run: {e}")
        return False
    if result.returncode == 0:
        log("✓ Rsync complete")
        return True
    else:
        log(f"✗ Rsync failed: {result.stderr[-300:]}")
        return False

# ─── Navidrome helpers ────────────────────────────────────────────────────────

def load_nd_config():
    env_url  = os.environ.get("NAVIDROME_URL", "")
    env_user = os.environ.get("NAVIDROME_USER", "")
    env_pass = os.environ.get("NAVIDROME_PASSWORD", "")
    if env_url and env_user and env_pass:
        return {"url": env_url.rstrip("/"), "user": env_user, "password": env_pass}
    try:
        with open(NAVIDROME_CONFIG_FILE) as f:
            return json.load(f)
    except Exception:
        return None

def save_nd_config(url, user, password):
    with open(NAVIDROME_CONFIG_FILE, "w") as f:
        json.dump({"url": url.rstrip("/"), "user": user, "password": password}, f)

# ─── Users (several Navidrome users on one SpotiDrome, GitHub #10) ─────────────

_user_creds_lock = threading.Lock()

def is_default_user(user):
    """No user, or the account SpotiDrome itself is configured with: that one keeps
    the original Spotify login, Navidrome connection and unowned tracked playlists."""
    if not user:
        return True
    cfg = load_nd_config()
    return bool(cfg) and user.lower() == cfg["user"].lower()

def save_user_credentials(user, password):
    """At login: what's needed to update this user's own Navidrome playlists later."""
    if is_default_user(user):
        return
    salt = secrets.token_hex(8)
    rec = {"user": user, "token": hashlib.md5((password + salt).encode()).hexdigest(), "salt": salt}
    with _user_creds_lock:
        try:
            with open(USER_CREDENTIALS_FILE) as f:
                data = json.load(f)
        except Exception:
            data = {}
        data[user.lower()] = rec
        fd = os.open(USER_CREDENTIALS_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)

def nd_user_config(user, cfg=None):
    """Navidrome connection acting as `user` (for their own playlists). Raises when
    SpotiDrome has no login for them - their playlist mustn't land in another account."""
    cfg = cfg or load_nd_config()
    if not cfg or is_default_user(user):
        return cfg
    try:
        with open(USER_CREDENTIALS_FILE) as f:
            rec = json.load(f).get(user.lower())
    except Exception:
        rec = None
    if not rec:
        raise ValueError(f"No Navidrome login stored for {user} - they have to log in to SpotiDrome once more")
    return {"url": cfg["url"], "user": rec["user"], "token": rec["token"], "salt": rec["salt"]}

def tracked_key(playlist_id, owner):
    """Key in tracked_playlists.json: the playlist id for SpotiDrome's own account
    (as it always was), "<user>:<id>" for anyone else - two people can track the same playlist."""
    return playlist_id if is_default_user(owner) else f"{owner.lower()}:{playlist_id}"

def tracked_owner(info):
    return info.get("owner") or (load_nd_config() or {}).get("user")

def owns(record_owner, user):
    """Whether `user` (current_user()) may see a job / tracked playlist with this owner."""
    if is_default_user(user):
        return is_default_user(record_owner)
    return bool(record_owner) and record_owner.lower() == user.lower()

# ─── Source Navidrome (someone else's server, browsed/pulled from) ─────────
# Distinct from NAVIDROME_CONFIG_FILE above, which is always *this* app's
# own sync destination. This is a second, independent Subsonic connection —
# typically another self-hosted Navidrome — used only to
# browse its library and pull tracks from it into the destination above.
# Same {url, user, password} shape, reuses nd_subsonic() by passing this
# config in explicitly.

def load_source_nd_config():
    try:
        with open(SOURCE_NAVIDROME_CONFIG_FILE) as f:
            return json.load(f)
    except Exception:
        return None

def save_source_nd_config(url, user, password):
    with open(SOURCE_NAVIDROME_CONFIG_FILE, "w") as f:
        json.dump({"url": url.rstrip("/"), "user": user, "password": password}, f)

def nd_subsonic(action, cfg=None, **params):
    if cfg is None:
        cfg = load_nd_config()
    if not cfg:
        raise ValueError("Navidrome not configured")
    defaults = {"u": cfg["user"], "v": "1.16.1", "c": "spotidrome", "f": "json"}
    if cfg.get("token"):   # a user's stored login (nd_user_config)
        defaults.update(t=cfg["token"], s=cfg["salt"])
    else:
        defaults["p"] = cfg["password"]
    defaults.update(params)
    resp = http.get(f"{cfg['url']}/rest/{action}", params=defaults, timeout=30)
    resp.raise_for_status()
    data = resp.json().get("subsonic-response", {})
    if data.get("status") != "ok":
        raise ValueError(f"Subsonic error: {data.get('error', {}).get('message', 'unknown')}")
    return data

_nd_tokens = {}   # (url, user, password) -> (token, time it was fetched)
_nd_tokens_lock = threading.Lock()

def nd_get_token(cfg, fresh=False):
    """Get a JWT token from Navidrome REST API. Reused for 10 minutes: logging in
    for every call made a paged listing (missing files, every song's path) hit
    Navidrome's login limit (a few per 20 s) and fail with 429 half-way."""
    key = (cfg["url"], cfg["user"], cfg["password"])
    with _nd_tokens_lock:
        cached = _nd_tokens.get(key)
        if cached and not fresh and time.time() - cached[1] < 600:
            return cached[0]
    try:
        resp = http.post(f"{cfg['url']}/auth/login",
                        json={"username": cfg["user"], "password": cfg["password"]},
                        timeout=15)
        resp.raise_for_status()
        token = resp.json().get("token")
    except Exception as e:
        print(f"[nd_auth] Failed to get token: {e}", file=sys.stderr)
        return None
    if token:
        with _nd_tokens_lock:
            _nd_tokens[key] = (token, time.time())
    return token

def nd_trigger_scan(cfg=None, full=False):
    if cfg is None:
        cfg = load_nd_config()
    try:
        resp = http.put(f"{cfg['url']}/api/scanner/trigger",
                        auth=(cfg["user"], cfg["password"]), timeout=15,
                        params={"fullScan": "true"} if full else {})
        resp.raise_for_status()
        return True, "Library scan triggered" + (" (full)" if full else "")
    except Exception as e1:
        try:
            nd_subsonic("startScan", cfg=cfg, fullScan="true" if full else "false")
            return True, "Library scan triggered (subsonic)" + (" full" if full else "")
        except Exception as e2:
            return False, f"Scan failed: {e1} | {e2}"

def nd_wait_for_scan(cfg, timeout=300):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            data = nd_subsonic("getScanStatus", cfg=cfg)
            if not data.get("scanStatus", {}).get("scanning", True):
                return True
        except Exception:
            pass
        time.sleep(4)
    return False

def nd_search_songs(query, cfg):
    try:
        data = nd_subsonic("search3", cfg=cfg, query=query, songCount=5, albumCount=0, artistCount=0)
        return data.get("searchResult3", {}).get("song", [])
    except Exception:
        return []

def nd_get_or_create_playlist(name, cfg):
    with nd_playlist_lock:
        last_err = None
        for attempt in range(3):
            try:
                data = nd_subsonic("getPlaylists", cfg=cfg)
                for pl in data.get("playlists", {}).get("playlist", []):
                    # getPlaylists also lists other users' public playlists, which
                    # this account can't change: only its own count.
                    if pl["name"].lower() == name.lower() and \
                            (pl.get("owner") or cfg["user"]).lower() == cfg["user"].lower():
                        return pl["id"], False
                last_err = None
                break
            except Exception as e:
                last_err = e
                time.sleep(2)
        if last_err is not None:
            raise ValueError(f"Could not list Navidrome playlists: {last_err}")
        data = nd_subsonic("createPlaylist", cfg=cfg, name=name)
        return data.get("playlist", {}).get("id"), True

def nd_sync_playlist(playlist_name, tracks, cfg, job_id=None):
    def log(msg):
        if job_id:
            with job_lock:
                jobs[job_id]["log"].append(msg)
    # The playlist goes into the Navidrome account of whoever started the job.
    owner = jobs.get(job_id, {}).get("owner") if job_id else None
    cfg = nd_user_config(owner, cfg)
    log("🔍 Matching tracks in Navidrome…")
    song_ids, not_found = [], []
    for t in tracks:
        songs = nd_search_songs(f"{t['artist']} {t['name']}", cfg)
        matched = None
        t_name = t["name"].lower()
        t_artist = t["artist"].lower().split(",")[0].strip()
        for s in songs:
            if (t_name in s.get("title","").lower() or s.get("title","").lower() in t_name) and \
               (t_artist in s.get("artist","").lower() or s.get("artist","").lower() in t_artist):
                matched = s; break
        if not matched and songs:
            matched = songs[0]
        if matched:
            song_ids.append(matched["id"])
        else:
            not_found.append(f"{t['artist']} - {t['name']}")
    if not song_ids:
        log("⚠ No tracks found in Navidrome yet")
        return 0, len(tracks)
    pl_id, created = nd_get_or_create_playlist(playlist_name, cfg)
    existing = nd_subsonic("getPlaylist", cfg=cfg, id=pl_id)
    existing_ids = {e["id"] for e in existing.get("playlist", {}).get("entry", [])}
    new_ids = [sid for sid in dict.fromkeys(song_ids) if sid not in existing_ids]
    for i in range(0, len(new_ids), 50):
        batch = new_ids[i:i+50]
        nd_subsonic("updatePlaylist", cfg=cfg, playlistId=pl_id, songIdToAdd=batch)
    log(f"✅ {'Created' if created else 'Updated'} playlist '{playlist_name}' — {len(new_ids)} new track(s), {len(song_ids)} matched total")
    if not_found:
        log(f"⚠ {len(not_found)} track(s) not matched")
    return len(song_ids), len(not_found)

def batch_upload_and_cleanup(local_dir, ssh_cfg, nd_cfg, playlist_name, batch_tracks, job_id,
                             sync_playlist=True):
    """Rsync current downloads to Navidrome, trigger scan, sync playlist (unless
    sync_playlist=False), delete local files."""
    if not os.path.exists(local_dir):
        return
    files = []
    for root, dirs, fnames in os.walk(local_dir):
        for f in fnames:
            if f.endswith('.flac'):
                files.append(os.path.join(root, f))
    if not files:
        return
    with job_lock:
        jobs[job_id]["log"].append(f"📦 Batch uploading {len(files)} files…")
    rsync_ok = rsync_to_remote(local_dir, ssh_cfg, job_id)
    if rsync_ok:
        for f in files:
            try:
                os.remove(f)
            except Exception:
                pass
        with job_lock:
            jobs[job_id]["log"].append("🗑 Batch local files deleted")
        if nd_cfg:
            ok, msg = nd_trigger_scan(nd_cfg)
            with job_lock:
                jobs[job_id]["log"].append(f"🔄 {msg}")
            if ok:
                nd_wait_for_scan(nd_cfg, timeout=120)
            if sync_playlist:
                try:
                    nd_sync_playlist(playlist_name, batch_tracks, nd_cfg, job_id)
                except Exception as e:
                    with job_lock:
                        jobs[job_id]["log"].append(f"⚠ Batch playlist sync error: {e}")

# ─── Spotify ──────────────────────────────────────────────────────────────────

def spotify_oauth(user=None):
    """The one Spotify app, with the token of `user`'s own Spotify account. SpotiDrome's
    own account (and everything not about someone's playlists: covers, genres, track
    numbers) uses the original login."""
    if is_default_user(user):
        cache = DEFAULT_SPOTIFY_CACHE
    else:
        os.makedirs(SPOTIFY_TOKENS_DIR, mode=0o700, exist_ok=True)
        cache = os.path.join(SPOTIFY_TOKENS_DIR, hashlib.sha256(user.lower().encode()).hexdigest()[:24] + ".json")
    return SpotifyOAuth(
        client_id=SPOTIFY_CLIENT_ID, client_secret=SPOTIFY_CLIENT_SECRET,
        redirect_uri=SPOTIFY_REDIRECT_URI,
        scope="playlist-read-private playlist-read-collaborative user-library-read",
        cache_path=cache, open_browser=False,
        # Otherwise Spotify silently reuses whoever is logged in to Spotify in that browser.
        show_dialog=not is_default_user(user))

def get_sp(no_retry=False, user=None):
    """no_retry: raise on a 429 instead of sleeping. spotipy otherwise honours
    Retry-After, which after heavy use can be hours - long jobs (Fill in Track
    Numbers) then sat on one album all afternoon.
    user: whose Spotify account (their playlists); None = SpotiDrome's own."""
    auth = spotify_oauth(user)
    try:
        # spotipy refreshes an expired token in here already, so a revoked login
        # (invalid_grant) or a network error raised from this line and every page
        # load got a 500 on /auth/status: the web UI then stayed empty.
        token = auth.get_cached_token()
    except Exception as e:
        print(f"[spotify] Token refresh failed: {e}", file=sys.stderr)
        return None, auth.get_authorize_url()
    if not token:
        return None, auth.get_authorize_url()
    if auth.is_token_expired(token):
        try:
            token = auth.refresh_access_token(token["refresh_token"])
        except Exception as e:
            # A transient hiccup here (network blip, momentary 5xx from
            # Spotify) used to propagate as an unhandled exception straight
            # out of every route that calls get_sp() unguarded — surfacing
            # as a raw 500 to the frontend instead of a normal "please
            # reconnect" state. Treat it the same as "not authenticated".
            print(f"[spotify] Token refresh failed: {e}", file=sys.stderr)
            return None, auth.get_authorize_url()
    if no_retry:
        return spotipy.Spotify(auth=token["access_token"], retries=0, status_retries=0), None
    return spotipy.Spotify(auth=token["access_token"]), None

# Spotify's February 2026 Web API changes for apps in Development mode: /playlists/{id}/tracks
# became /playlists/{id}/items, a playlist's "tracks" field became "items" and each entry's
# "track" became "item". Apps made since 11 Feb 2026 only have the new forms; older apps
# (still) answer both - so the new form is asked for first, the old one as the fallback.
# New apps can also only read the songs of playlists the user owns or collaborates on.

class PlaylistNotReadable(Exception):
    pass


def _playlist_items_page(sp, playlist_id, offset, limit=100):
    errors = []
    for path in ("items", "tracks"):
        try:
            return sp._get(f"playlists/{playlist_id}/{path}", limit=limit, offset=offset, additional_types="track")
        except spotipy.SpotifyException as e:
            if e.http_status == 429:
                raise
            errors.append(e)
    if any(e.http_status in (401, 403, 404) for e in errors):
        raise PlaylistNotReadable(
            "Spotify didn't share this playlist's songs. Spotify apps in Development mode made after "
            "11 Feb 2026 can only read playlists you own or collaborate on - save a copy of it in "
            "Spotify (… → Add to other playlist → New playlist) and sync that one.")
    raise errors[-1]


def playlist_track_count(p):
    return ((p.get("items") or p.get("tracks") or {}).get("total")) or 0


def fetch_playlist_tracks(sp, playlist_id):
    tracks, offset = [], 0
    while True:
        batch = _playlist_items_page(sp, playlist_id, offset)
        for item in batch["items"]:
            t = item.get("item") or item.get("track")
            if not t or t.get("is_local") or t.get("type", "track") != "track": continue
            tracks.append({"id": t["id"], "name": t["name"],
                           "artist": ", ".join(a["name"] for a in t["artists"] if a.get("name")),
                           "album": t["album"]["name"],
                           "album_artist": ", ".join(a["name"] for a in t["album"]["artists"] if a.get("name")),
                           "track_number": t.get("track_number"),
                           "spotify_album_id": t["album"].get("id"),
                           "isrc": (t.get("external_ids") or {}).get("isrc"),
                           "disc_number": t.get("disc_number"),
                           "duration_ms": t["duration_ms"],
                           "explicit": t.get("explicit"),
                           "image": t["album"]["images"][0]["url"] if t["album"].get("images") else None})
        if not batch["next"]: break
        offset += 100
    return tracks

# ─── Core download helpers ────────────────────────────────────────────────────

def sanitize(name):
    return re.sub(r'[\\/*?:"<>|]', "_", name)

# ─── Album naming consistency ─────────────────────────────────────────────────
# Streaming services rename and re-spell releases over time - e.g. a
# soundtrack series first published as "X, Vol. 5 (Music from ...)" and
# later retitled "Songs Part Five", or the same album spelled "Rwby" in one
# source and "RWBY" in another. Downloads just copied whatever name the
# source had at that moment, so one album could end up split across several
# names (and folders) in the library. canonical_album() picks the name a new
# track's album gets, consistent with what the library already has.
ALBUM_ALIASES_FILE = "/root/.ssh/album_aliases.json"


def get_remote_album_dirs(cfg):
    """Names of the top-level album folders in the music library (one SSH call)."""
    try:
        cmd = ["ssh", "-i", "/root/.ssh/id_rsa", "-p", str(cfg["port"]),
               "-o", "StrictHostKeyChecking=no", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
               f"{cfg['user']}@{cfg['host']}",
               f"find '{cfg['music_path']}' -mindepth 1 -maxdepth 1 -type d -printf '%f\\n' 2>/dev/null"]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        return {line for line in result.stdout.splitlines() if line.strip()}
    except Exception as e:
        print(f"[albums] listing album folders failed: {e}", file=sys.stderr)
        return set()


def load_album_naming(ssh_cfg):
    """What canonical_album() needs, loaded once per download run: the rename
    rules from ALBUM_ALIASES_FILE and the library's existing album folders.

    album_aliases.json maps a source album name (case-insensitive) to the name
    it should get in this library, either as a plain string or as
      {"album": "<album tag>", "folder": "<existing folder, if its name differs>",
       "only_artist": "<only when the (album) artist contains this>" (or a list)}"""
    try:
        with open(ALBUM_ALIASES_FILE) as f:
            aliases = {k.strip().lower(): v for k, v in json.load(f).items()}
    except FileNotFoundError:
        aliases = {}
    except Exception as e:
        print(f"[albums] {ALBUM_ALIASES_FILE} unreadable, ignoring it: {e}", file=sys.stderr)
        aliases = {}
    folders = get_remote_album_dirs(ssh_cfg) if ssh_cfg else set()
    return {"aliases": aliases, "folders": {f.lower(): f for f in folders}}


# Edition endings that name another release of the *same* album, for Consolidate
# Editions and the dedupe sweeps' sibling-edition exemption. "(Live)",
# "(Acoustic)", "(Remixes)" and the like are left alone - those are different music.
_EDITION_KEYWORD = r"(?:super\s+)?deluxe|bonus|expanded|anniversary|remaster(?:ed)?|reissue"
_EDITION_NAMED = (r"(?:special|collector'?s|legacy|platinum|tour|complete|limited|standard|"
                  r"international|japan(?:ese)?)\s+(?:edition|version)")
_EDITION_TAIL_RE = re.compile(
    r"\s*(?:"
    rf"[\(\[][^\)\]]*\b(?:{_EDITION_KEYWORD}|{_EDITION_NAMED})\b[^\)\]]*[\)\]]"   # (Bonus Edition), [2011 Remaster]
    rf"|\s[-–—:]\s[^-–—:]*\b(?:{_EDITION_KEYWORD}|{_EDITION_NAMED})\b[^-–—:]*"      # - 20th Anniversary Edition
    r"|\s+\d+(?:st|nd|rd|th)\s+anniversary(?:\s+(?:edition|version))?"             # 20th Anniversary Edition
    rf"|\s+(?:{_EDITION_KEYWORD})(?:\s+(?:edition|version))?"                        # Deluxe Edition
    r")\s*$", re.I)


def edition_base(album):
    """ "Meteora (Bonus Edition)" / "Meteora - 20th Anniversary Edition" -> "Meteora"."""
    name = (album or "").strip()
    while True:
        shorter = _EDITION_TAIL_RE.sub("", name).strip()
        if not shorter or shorter == name:
            return name
        name = shorter


def canonical_album(album, naming, artist=None):
    """(album tag, folder name) for a new track's album:
    1. a matching rename rule from album_aliases.json wins;
    2. else an existing album folder whose name only differs in upper/lower
       case is reused, with that spelling as the album tag too;
    3. else the name as given (folder = the sanitized name)."""
    album = (album or "").strip() or "Unknown Album"
    if not naming:
        return album, sanitize(album)
    rule = naming["aliases"].get(album.lower())
    if isinstance(rule, str):
        rule = {"album": rule}
    if rule and rule.get("album"):
        only = rule.get("only_artist") or []
        only = [only] if isinstance(only, str) else only
        if not only or any(o.strip().lower() in (artist or "").lower() for o in only):
            return rule["album"], rule.get("folder") or sanitize(rule["album"])
    existing = naming["folders"].get(sanitize(album).lower())
    if existing and existing != sanitize(album):
        # Only borrow the folder's spelling as the tag when sanitizing didn't
        # change the name (a folder can't hold characters like ':' or '/').
        return (existing if sanitize(album) == album else album), existing
    return album, sanitize(album)


_ALBUM_ID_INDEX_SCRIPT = r"""
import os, json, sys
from mutagen.flac import FLAC
root = sys.argv[1]; out = {}
for dp, dn, fn in os.walk(root):
    for f in fn:
        if not f.lower().endswith(".flac"): continue
        try:
            t = FLAC(os.path.join(dp, f)); aid = (t.get("spotify_album_id") or [""])[0]
            if aid and aid not in out:
                out[aid] = [(t.get("album") or [""])[0], (t.get("albumartist") or [""])[0], os.path.relpath(dp, root)]
        except Exception:
            pass
json.dump(out, sys.stdout)
"""


def library_album_for_spotify_id(album_id, naming, ssh_cfg):
    """(album tag, album artist, folder) the library already uses for this
    Spotify album ID, else None. Albums get renamed on Spotify over time
    ("RWBY, Vol. 1 (Music from ...)" became "Songs Part One"), but the ID
    stays, so a new track of a renamed album still joins the album the
    library already has - no rename rule needed. One remote scan per run,
    only when a track actually carries an ID."""
    if not album_id or not naming or not ssh_cfg:
        return None
    if "spotify_ids" not in naming:
        try:
            cmd = _ssh_cmd(ssh_cfg, f"{_remote_python(ssh_cfg)} -c {shlex.quote(_ALBUM_ID_INDEX_SCRIPT)} {shlex.quote(ssh_cfg['music_path'])}")
            r = _run_remote_scan(cmd, timeout=REMOTE_SCAN_TIMEOUT)
            naming["spotify_ids"] = json.loads(r.stdout or "{}") if r.returncode == 0 else {}
        except Exception as e:
            print(f"[albums] album-ID index failed: {e}", file=sys.stderr)
            naming["spotify_ids"] = {}
    hit = naming["spotify_ids"].get(album_id)
    return tuple(hit) if hit and hit[0] else None


def _artist_names(s):
    return {n.strip().lower() for n in re.split(r",|&|;| x | and ", s or "") if n.strip()}


def library_album_artist(album, artist, naming):
    """The album artist the library already uses for `album`, if a new track by
    `artist` belongs to it - else None (the caller keeps its own value).

    Navidrome groups an album by name *and* album artist, so a new track whose
    album artist differs from the rest of its album splits it off. That happens
    when YouTube playlist downloads fall back to the per-track artist (which
    varies on soundtracks: "Lyn" vs "Lyn, <studio>"), or when Spotify changes an
    album's credited artists later. Only reused when the artists overlap (or the
    library's album is a Various Artists / "... Sound Team" compilation), so two
    different albums that just share a name stay apart. Cached per run."""
    if not naming or not album or album.strip().lower() in BAD_ALBUM_VALUES:
        return None
    cache = naming.setdefault("album_artists", {})
    key = album.strip().lower()
    if key not in cache:
        try:
            found = nd_subsonic("search3", query=album, albumCount=20, songCount=0, artistCount=0)
            # Biggest first: when an album is already split, the main entry
            # (not the stray fragment) is the one to join.
            matches = sorted((a for a in found.get("searchResult3", {}).get("album", [])
                              if (a.get("name") or "").strip().lower() == key),
                             key=lambda a: a.get("songCount") or 0, reverse=True)
            cache[key] = [a.get("artist") or "" for a in matches]
        except Exception:
            cache[key] = []
    for existing in cache[key]:
        low = existing.strip().lower()
        if low == "various artists" or low.endswith("sound team") or _artist_names(existing) & _artist_names(artist):
            return existing
    return None

def primary_artist(artist):
    """First name in a comma-joined multi-artist string, for search queries."""
    return artist.split(",")[0].strip()

# Artist names with ", " in them, which split_artists() keeps whole. Also inlined in
# _SPLIT_ARTISTS_SCRIPT (it runs on the Navidrome host) - keep both in step.
COMMA_ARTISTS = ["Tyler, The Creator", "Earth, Wind & Fire", "Crosby, Stills, Nash & Young",
                 "Crosby, Stills & Nash", "Emerson, Lake & Palmer", "Blood, Sweat & Tears",
                 "Peter, Paul and Mary", "Now, Now", "Me, Myself and I", "Love, Death & Robots",
                 "Fear, and Loathing in Las Vegas"]

def split_artists(artist, extra_whole=()):
    """'Jeff Williams, Casey Lee Williams' -> ['Jeff Williams', 'Casey Lee Williams']: the
    separate artists of a comma-joined credit (how Spotify's artist lists are stored here).
    Navidrome doesn't split on commas (it would break "Tyler, The Creator"), so without
    this a duet becomes one combined artist; written as the multi-valued ARTISTS tag, the
    readable "A, B" artist tag stays as it is. Known comma names stay whole."""
    parts = [p.strip() for p in (artist or "").split(", ") if p.strip()]
    whole = {n.lower() for n in COMMA_ARTISTS} | {n.lower() for n in extra_whole}
    out, i = [], 0
    while i < len(parts):
        for j in range(len(parts), i + 1, -1):   # longest known name first
            if ", ".join(parts[i:j]).lower() in whole:
                out.append(", ".join(parts[i:j])); i = j; break
        else:
            out.append(parts[i]); i += 1
    return list(dict.fromkeys(out))

_genre_cache = {}
_genre_cache_lock = threading.Lock()

# Spotify's artist genre data is real but inconsistently populated — plenty
# of legitimate, popular artists just have an empty genres list, regardless
# of how well-known they are. When that happens, fall back to checking a
# matching YouTube Music upload's own video tags for one that IS a genre
# name — uploaders/labels do sometimes tag their videos with a genre as a
# standalone keyword (e.g. Billie Eilish's official upload is tagged
# "Alternative"). This only matches a *whole* tag exactly, never a substring
# of a longer phrase — freeform tags/descriptions routinely contain ordinary
# English words like "house" or "soul" with nothing to do with genre (e.g.
# a Netflix tie-in tag mentioning "The Fall Of The House Of Usher"), and a
# naive substring search on those is a false-positive machine.
YT_GENRE_KEYWORDS = {
    "drum and bass", "drum n bass", "dnb", "death metal", "black metal",
    "thrash metal", "heavy metal", "nu metal", "metalcore", "deathcore",
    "hard rock", "soft rock", "hip hop", "hip-hop", "r&b", "rnb", "k-pop",
    "j-pop", "new age", "synthwave", "lo-fi", "lofi", "drill", "grime",
    "rock", "pop", "metal", "rap", "soul", "jazz", "blues", "country",
    "folk", "classical", "electronic", "house", "techno", "trance",
    "dubstep", "reggae", "ska", "punk", "indie", "alternative", "grunge",
    "emo", "funk", "disco", "gospel", "ambient", "edm", "garage", "opera",
    "latin", "soundtrack",
}

# yt-dlp's --add-metadata embeds a bunch of the source video's own fields
# automatically, and one it happily writes straight into the GENRE tag is
# YouTube's own video *category* — "Music", "People & Blogs", "Gaming",
# etc. That's a completely different, much coarser classification than a
# music genre (every music video on the platform is generically "Music"),
# and it isn't produced by lookup_genre()/YT_GENRE_KEYWORDS above at all —
# it's already sitting in the file the moment yt-dlp finishes downloading
# it, before any of this app's own genre logic ever runs. Both fix_tags()
# and the genre-relabel job explicitly clear it out on sight (rather than
# just never fixing it further, which is all they used to do whenever a
# real genre couldn't be found to replace it with), since it's never a
# genre a track should keep no matter how confident the source is.
YT_VIDEO_CATEGORIES = {
    "film & animation", "autos & vehicles", "music", "pets & animals",
    "sports", "short movies", "travel & events", "gaming", "videoblogging",
    "people & blogs", "comedy", "entertainment", "news & politics",
    "howto & style", "education", "science & technology",
    "nonprofits & activism", "movies", "anime/animation", "action/adventure",
    "classics", "documentary", "drama", "family", "foreign", "horror",
    "sci-fi/fantasy", "thriller", "shorts", "shows", "trailers",
}

def lookup_genre_from_youtube(artist):
    """Best-effort fallback genre source when Spotify has nothing for this
    artist: search YouTube Music for them and check whether any of the top
    few results has a video tag that IS a genre name. Much noisier than
    Spotify's own genre taxonomy — most official uploads don't self-tag
    with genre at all — so this often comes up empty too; that's expected,
    not a bug."""
    key = primary_artist(artist).strip()
    if not key:
        return None
    cmd = ["yt-dlp", "--dump-json", "--no-playlist",
           "--default-search", "https://music.youtube.com/search?q=",
           f"ytsearch3:{key}"]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
        if result.returncode != 0 or not result.stdout.strip():
            return None
    except Exception:
        return None

    for line in result.stdout.strip().split("\n"):
        if not line.strip():
            continue
        try:
            info = json.loads(line)
        except Exception:
            continue
        for tag in (info.get("tags") or []):
            normalized = re.sub(r"[^a-z0-9&\- ]", "", tag.lower()).strip()
            if normalized in YT_GENRE_KEYWORDS:
                return normalized.title()
    return None

def _artist_name_key(name):
    return re.sub(r"[^\w]", "", (name or "").lower())

def lookup_genre(artist, youtube=True):
    """Look up a real, specific genre (e.g. 'Metal', 'Nu Metal', 'Synthwave')
    for an artist — Spotify's catalog first, falling back to YouTube's tags
    when Spotify has nothing — since yt-dlp's embedded YouTube metadata on
    its own just labels every music upload's genre as generic 'Music'.
    Cached per artist name for the life of the process — most playlists hit
    the same artist many times over. Returns None if neither source has
    anything usable.

    Fetches a fresh Spotify client via get_sp() on every call rather than
    taking one as a parameter: a Spotify access token is only valid for
    about an hour, and a long-running job (a big library relabel can run
    for tens of minutes to hours) that grabbed sp once at the start would
    otherwise start silently 401ing partway through — miscounting artists
    Spotify genuinely does have data for as "no genre match". get_sp() is
    cheap when the cached token isn't expired (just a local file read), so
    calling it per-lookup costs nothing in the common case.

    Only an artist with the same name counts: Spotify's search returns the
    closest thing it has ("Korn" -> "Artist Ko Ensemble"), whose genres would
    be wrong. youtube=False skips the (noisy) YouTube fallback."""
    if not artist:
        return None
    key = primary_artist(artist).lower()
    if not key:
        return None
    cache_key = (key, youtube)
    with _genre_cache_lock:
        if cache_key in _genre_cache:
            return _genre_cache[cache_key]
    genre = None
    try:
        sp, _ = get_sp()
    except Exception:
        sp = None
    if sp:
        try:
            result = sp.search(q=f"artist:{key}", type="artist", limit=5)
            items = result.get("artists", {}).get("items", [])
            match = next((a for a in items if _artist_name_key(a.get("name")) == _artist_name_key(key)), None)
            if match:
                genres = match.get("genres") or []
                if genres:
                    genre = genres[0].title()
        except Exception as e:
            print(f"[genre] Spotify lookup failed for {artist!r}: {e}", file=sys.stderr)
    if not genre and youtube:
        try:
            genre = lookup_genre_from_youtube(artist)
        except Exception as e:
            print(f"[genre] YouTube fallback lookup failed for {artist!r}: {e}", file=sys.stderr)
    with _genre_cache_lock:
        _genre_cache[cache_key] = genre
    return genre

def fix_tags(filepath, title, artist, album, album_artist=None, source_url=None, genre=None,
             track_number=None, disc_number=None, spotify_album_id=None, isrc=None):
    album_artist = album_artist or artist
    try:
        if filepath.endswith('.flac'):
            tags = FLAC(filepath)
            tags["title"] = [title]
            tags["artist"] = [artist]
            tags["album"] = [album]
            tags["albumartist"] = [album_artist]
            # Each artist separately for Navidrome (see split_artists); single ones need none.
            for key, value in (("artists", artist), ("albumartists", album_artist)):
                names = split_artists(value)
                if len(names) > 1:
                    tags[key] = names
                elif key in tags:
                    del tags[key]
            if track_number:
                tags["tracknumber"] = [str(track_number)]
            if disc_number:
                tags["discnumber"] = [str(disc_number)]
            if spotify_album_id:
                tags["spotify_album_id"] = [spotify_album_id]
            if isrc:
                tags["isrc"] = [isrc]
            if source_url:
                tags["comment"] = [source_url]
            if genre:
                tags["genre"] = [genre]
            elif (tags.get("genre") or [""])[0].strip().lower() in YT_VIDEO_CATEGORIES:
                # No real genre to set, but whatever's already there is a
                # raw YouTube video category (yt-dlp's own auto-embedded
                # metadata, not a music genre at all) — clear it rather
                # than silently keep it just because nothing better was found.
                del tags["genre"]
            tags.save()
        else:
            try:
                tags = ID3(filepath)
            except ID3Error:
                tags = ID3()
            tags["TIT2"] = TIT2(encoding=3, text=title)
            tags["TPE1"] = TPE1(encoding=3, text=artist)
            tags["TALB"] = TALB(encoding=3, text=album)
            tags["TPE2"] = TPE2(encoding=3, text=album_artist)
            for desc, value in (("ARTISTS", artist), ("ALBUMARTISTS", album_artist)):
                names = split_artists(value)
                if len(names) > 1:
                    tags[f"TXXX:{desc}"] = TXXX(encoding=3, desc=desc, text=names)
                else:
                    tags.delall(f"TXXX:{desc}")
            if track_number:
                tags["TRCK"] = TRCK(encoding=3, text=str(track_number))
            if disc_number:
                tags["TPOS"] = TPOS(encoding=3, text=str(disc_number))
            if spotify_album_id:
                tags["TXXX:SPOTIFY_ALBUM_ID"] = TXXX(encoding=3, desc="SPOTIFY_ALBUM_ID", text=spotify_album_id)
            if isrc:
                tags["TSRC"] = TSRC(encoding=3, text=isrc)
            if source_url:
                tags["COMM"] = COMM(encoding=3, lang="eng", desc="", text=source_url)
            if genre:
                tags["TCON"] = TCON(encoding=3, text=genre)
            elif str(tags.get("TCON", "")).strip().lower() in YT_VIDEO_CATEGORIES:
                del tags["TCON"]
            tags.save(filepath)
    except Exception as e:
        print(f"Tag fix failed for {filepath}: {e}")
    try:
        _fix_downloaded_cover(filepath, spotify_album_id, album, album_artist)
    except Exception as e:
        print(f"[album-art] cover fix failed for {filepath}: {e}", file=sys.stderr)


def _fix_downloaded_cover(filepath, spotify_album_id=None, album=None, album_artist=None):
    """A new download's cover: the official one (_official_cover_url: Spotify by album ID, a
    Spotify album search, YouTube Music's album artwork), else the YouTube thumbnail yt-dlp
    embedded with its flat bars trimmed off (see Fix Album Art)."""
    mime, data = None, None
    url = _official_cover_url(album, album_artist, spotify_album_id)
    if url:
        try:
            mime, data = _download_cover(url)
        except Exception as e:
            print(f"[album-art] cover download failed for {album}: {e}", file=sys.stderr)
    is_flac = filepath.endswith('.flac')
    tags = FLAC(filepath) if is_flac else ID3(filepath)
    if not data:
        pics = tags.pictures if is_flac else tags.getall("APIC")
        data = _trim_thumbnail_to_cover(pics[0].data) if pics else None
        mime = "image/jpeg"
    if not data:
        return
    if is_flac:
        from mutagen.flac import Picture
        tags.clear_pictures()
        pic = Picture(); pic.data = data; pic.type = 3; pic.mime = mime
        tags.add_picture(pic)
        tags.save()
    else:
        from mutagen.id3 import APIC
        tags.delall("APIC")
        tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=data))
        tags.save(filepath)

def _finished_local_download(album_dir, filename):
    """True when this track already finished downloading into album_dir (its .flac is there).
    Anything else starting with the same name is left over from an attempt that timed out or
    failed - a half-downloaded .mp4/.webm/.part, the thumbnail - and used to count as "Already
    local", so the track was never downloaded again and never reached Navidrome. Those
    leftovers are deleted here so the next download starts clean."""
    finished = os.path.join(album_dir, f"{filename}.flac")
    if os.path.isfile(finished) and os.path.getsize(finished) > 0:
        return True
    for f in os.listdir(album_dir):
        if f.startswith(filename + "."):
            try:
                os.remove(os.path.join(album_dir, f))
            except OSError:
                pass
    return False

def extract_resolved_url(stdout):
    """Pull the last printed URL line out of yt-dlp's --print output."""
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if line.startswith("http://") or line.startswith("https://"):
            return line
    return None

# ─── Track matching (multi-provider search) ──────────────────────────────────
# Order matters: YouTube Music's own "songs" category is queried first because
# it is YouTube's *own* classification of a result as an actual released track —
# podcasts, episodes, reactions, etc. simply cannot appear there, unlike a plain
# YouTube search or a generic ytsearch against music.youtube.com's search page
# (the old approach), which mixes every content type together and relied on
# fragile title-text heuristics to sort music from everything else.

NOT_MUSIC_KEYWORDS = (
    "podcast", "episode", "interview", "reaction", "react to", "review",
    "breakdown", "explained", "documentary", "trailer", "teaser",
    "behind the scenes", "tier list", "top 10", "top ten", "compilation",
    "let's play", "gameplay", "unboxing", "vlog", "asmr", "full episode",
    # also episodes/streams that slipped through before (SpotiDrome #4); like every
    # keyword here it only rejects when the requested title doesn't contain it itself
    "walkthrough", "playthrough", "livestream", "live stream", "vod", "season ",
    "ep. ", "1 hour", "10 hours", "hour loop", "full album", "full ost", "all songs",
)

# Versions of a song that are not the song itself (SpotiDrome #4: an instrumental,
# live or sped-up upload was saved as the normal track, or the other way round).
# A marker present in only one of the two titles means it's a different version.
_VERSION_MARKER_RE = re.compile(
    r"\b(instrumental|inst|karaoke|off vocal|acapella|a cappella|acoustic|remix|live|sped up|"
    r"speed up|slowed|reverb(?:ed)?|nightcore|cover|8 ?bit|piano ver(?:sion)?|orchestral|"
    r"extended|demo)\b")


def _version_markers(title):
    t = re.sub(r"[^\w\s]", " ", (title or "").lower())
    found = {m.group(1) for m in _VERSION_MARKER_RE.finditer(re.sub(r"\s+", " ", t))}
    return {"sped up" if m == "speed up" else "reverb" if m.startswith("reverb") else
            "instrumental" if m == "inst" else m for m in found}

YTMUSIC_OFFICIAL_VIDEO_TYPES = {"MUSIC_VIDEO_TYPE_ATV", "MUSIC_VIDEO_TYPE_OMV"}

_ytmusic_client = None
_ytmusic_disabled = False
# gunicorn runs this as one process with many threads (see Dockerfile:
# --workers 1 --threads 16), so this client — and whatever HTTP session
# ytmusicapi keeps internally — is genuinely shared across every concurrent
# job (a manual sync and the nightly auto-sync, a retry, etc. can all be
# mid-download at once). Unsynchronized concurrent use of a shared
# session/native-extension object like this is a known way to segfault the
# whole process outright rather than raise an ordinary, catchable Python
# exception — confirmed as the actual cause of repeated crashes in
# Jamidrome (which shares this exact pattern, but with a background thread
# hitting it continuously, making the race far more likely to land) — see
# its _ytmusic_lock. Held around both construction and every actual call.
_ytmusic_lock = threading.Lock()

class _TimeoutSession(http.Session):
    """requests session for ytmusicapi with a default timeout. ytmusicapi never
    passes one, so during a DNS/network outage (seen 2026-09-25: dockerd failing
    to reach the upstream resolver) every call could block its thread forever -
    the ThreadPoolExecutor timeouts around the calls only stop *waiting*, the
    worker threads stay stuck and pile up."""
    def request(self, *args, **kwargs):
        kwargs.setdefault("timeout", 15)
        return super().request(*args, **kwargs)

def _get_ytmusic():
    """Lazily construct a shared YTMusic client. If construction ever fails
    (e.g. no network at startup), disable it for the rest of the process
    instead of retrying on every single track."""
    global _ytmusic_client, _ytmusic_disabled
    if _ytmusic_disabled:
        return None
    with _ytmusic_lock:
        if _ytmusic_client is None:
            try:
                _ytmusic_client = YTMusic(requests_session=_TimeoutSession())
            except Exception as e:
                print(f"[ytmusic] init failed, disabling YT Music search: {e}", file=sys.stderr)
                _ytmusic_disabled = True
                return None
        return _ytmusic_client

def _normalize_title(s):
    s = (s or "").lower()
    s = re.sub(r"\(feat\.?[^)]*\)|\[feat\.?[^\]]*\]", "", s)
    s = re.sub(r"\((remaster(ed)?[^)]*|official[^)]*|lyric[^)]*|audio)\)", "", s)
    s = re.sub(r"[^\w\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s

def _title_ok(candidate_title, expected_title):
    cand_n = _normalize_title(candidate_title)
    exp_n = _normalize_title(expected_title)
    if not exp_n or not cand_n:
        return False
    if _version_markers(candidate_title) != _version_markers(expected_title):
        return False   # e.g. "Song (Instrumental)" is not "Song"
    if exp_n in cand_n:
        return True
    if difflib.SequenceMatcher(None, cand_n, exp_n).ratio() >= 0.72:
        return True
    words = [w for w in exp_n.split() if len(w) > 2]
    return bool(words) and sum(1 for w in words if w in cand_n) / len(words) >= 0.6

def _artist_ok(candidate_names, expected_artist):
    """candidate_names: list of strings that might contain the artist name
    (channel/uploader name, and/or the candidate title itself, since plain
    YouTube uploads often encode the artist only in the title)."""
    expected_tokens = [t.strip().lower() for t in
                        re.split(r",|&|/| x | vs\.? | feat\.?| featuring ", expected_artist or "")
                        if t.strip()]
    if not expected_tokens:
        return True
    haystack = " | ".join(re.sub(r"\s*-\s*topic$", "", (n or "").lower()) for n in candidate_names)
    for tok in expected_tokens:
        if tok in haystack:
            return True
        for part in haystack.split(" | "):
            if part and difflib.SequenceMatcher(None, tok, part).ratio() >= 0.8:
                return True
    return False

# ─── "Is this already in the library?" dedup check ─────────────────────────
# Every filename in this library is written as sanitize(f"{artist} - {name}")
# (see download_worker/ytmusic_download_worker below, and the manual-retry/
# flag-wrong paths). The dedup check used to just be a plain case-sensitive
# `any(f.startswith(filename) for f in remote_files_flat)` against that exact
# string — brittle to any artist-credit formatting difference between
# sources: Spotify's playlist_tracks() joins EVERY credited artist with ", "
# (e.g. "Missy Elliott, Timbaland"), while a raw YouTube playlist import only
# ever has the uploader/channel name (typically just the primary artist,
# e.g. "Missy Elliott"), and manual URL-paste retries can differ again. A
# track saved via one path and later encountered via another silently failed
# the exact match and got redownloaded from scratch — confirmed real cause
# of a large playlist sync redownloading things already in the library.
# Fixed by reusing the same _title_ok/_artist_ok fuzzy
# matchers already trusted elsewhere in this file, indexed by normalized
# title first so a per-track check stays cheap (O(1) bucket lookup) instead
# of rescanning the whole remote file list per track — important given the
# whole point here is to stop syncs from taking forever, not add more work.

def _index_remote_files_by_title(remote_filenames):
    """{normalized_title: [(artist_guess, title_guess, raw_filename), ...]}
    — parses each 'Artist - Title.ext' filename by splitting on the FIRST
    ' - ' (the exact inverse of how it was joined), so an artist or title
    that itself legitimately contains ' - ' still splits correctly."""
    index = {}
    for f in remote_filenames:
        stem = re.sub(r"\.[A-Za-z0-9]{2,5}$", "", f)  # strip the extension
        if " - " not in stem:
            continue
        artist_guess, title_guess = stem.split(" - ", 1)
        index.setdefault(_normalize_title(title_guess), []).append((artist_guess, title_guess, f))
    return index

def _remote_duplicate_exists(track, remote_title_index):
    """track: a dict with 'name' and 'artist' keys (same shape used
    throughout download_worker/ytmusic_download_worker)."""
    for artist_guess, title_guess, _f in remote_title_index.get(_normalize_title(track["name"]), []):
        if _title_ok(title_guess, track["name"]) and _artist_ok([artist_guess], track["artist"]):
            return True
    return False

def _looks_like_non_music(candidate_title, expected_title):
    cand_l = (candidate_title or "").lower()
    exp_l = (expected_title or "").lower()
    return any(kw in cand_l and kw not in exp_l for kw in NOT_MUSIC_KEYWORDS)

def _duration_close(candidate_sec, expected_sec, pct=0.15, floor=15):
    if not expected_sec:
        return True  # nothing to compare against — don't penalize
    if not candidate_sec:
        return False  # we DO have an expected duration; an unknown one is not "close enough"
    return abs(candidate_sec - expected_sec) <= max(floor, expected_sec * pct)

# Manual retries and pasted-URL imports bypass the scored multi-provider
# matcher entirely (the whole point is the user hands us an exact URL), so
# nothing there ever ran _looks_like_non_music or a duration check against
# it. In practice that let things like a full "let's play" episode get saved
# and tagged as a 2-minute game OST track (confirmed: several game-soundtrack
# tracks turned out to be 20-30min commentary videos this way). This
# is the safety net for both of those paths, applied *after* download so it
# can inspect the file yt-dlp actually produced instead of trusting the URL.
#
# It also runs (with an expected_artist) after every candidate download in
# the normal scored-matcher path (download_worker) — belt and suspenders on
# top of _artist_ok's pre-download channel-name check, since that only sees
# the channel/uploader name, not the richer "artist" field yt-dlp's own
# --add-metadata pulls from the video itself. Confirmed necessary: several
# tracks of one album turned out to be a completely different artist's
# same-titled song (the downloaded file's own TAG:artist named the other
# artist) - a title collision _title_ok alone can't catch.
DURATION_MISMATCH_RATIO = 2.5
DURATION_MISMATCH_FLOOR_SEC = 45

def _downloaded_file_looks_wrong(flac_path, expected_title, expected_duration_ms=0, expected_artist=None):
    """Sanity-check a just-downloaded FLAC against what it was supposed to
    be. Returns a human-readable reason string if it looks wrong, else None.
    Must be called BEFORE fix_tags() overwrites the file's own tags — this
    reads yt-dlp's originally-embedded title/description/artist to see what
    the source video actually was."""
    try:
        tags = FLAC(flac_path)
    except Exception:
        return None  # can't inspect it; don't block on our own failure to read it

    actual_sec = tags.info.length if tags.info else 0
    if expected_duration_ms:
        expected_sec = expected_duration_ms / 1000
        if (actual_sec > expected_sec * DURATION_MISMATCH_RATIO
                and actual_sec - expected_sec > DURATION_MISMATCH_FLOOR_SEC):
            return (f"downloaded audio is {actual_sec/60:.1f} min long but "
                    f"'{expected_title}' should be about {expected_sec/60:.1f} min — "
                    f"this is very likely the wrong video (e.g. a full soundtrack, "
                    f"let's play/walkthrough, or extended mix), not the actual track")

    raw_title = (tags.get("title") or [""])[0]
    raw_desc = (tags.get("synopsis") or tags.get("description") or [""])[0]
    if _looks_like_non_music(f"{raw_title} {raw_desc}", expected_title):
        return (f"the source video's own title/description looks like non-music "
                f"content (podcast, let's play, walkthrough episode, etc.), not "
                f"'{expected_title}'")

    # yt-dlp's --add-metadata embeds the video's own "artist" field (distinct
    # from uploader/channel) whenever the source actually has one — reliably
    # true for official music uploads. When it's present and it flatly
    # doesn't match who this was supposed to be by, a title collision with a
    # different artist's same-named song is the near-certain explanation.
    # Absent/empty is not evidence of anything (plenty of legitimate uploads
    # carry no artist tag at all) — only a confident mismatch rejects.
    raw_artist = (tags.get("artist") or [""])[0].strip()
    if raw_artist and expected_artist and not _artist_ok([raw_artist], expected_artist):
        return (f"the source video's own artist tag is '{raw_artist}', not "
                f"'{expected_artist}' — almost certainly a different artist's "
                f"same-titled song, not '{expected_title}'")
    return None

def _embedded_artist_tag(flac_path):
    """Read a just-downloaded FLAC's own --add-metadata-embedded artist tag
    — same field _downloaded_file_looks_wrong() reads, before fix_tags()
    overwrites it. Used by the raw YouTube playlist/album/video import path
    (ytmusic_download_worker), where the only 'artist' available at
    --flat-playlist listing time is the channel/uploader name (with an
    " - Topic" suffix stripped) — a guess that's flatly wrong whenever the
    uploading Topic channel isn't named after the actual performer (found
    in production: 8 tracks across unrelated albums/genres all tagged
    artist "Release", because YouTube's Content ID system had grouped them
    under a Topic channel literally named "Release" rather than the real
    performer — confirmed via a full yt-dlp resolve, e.g. the Metal Gear
    Rising Revengeance track came back with the real artist tag "Free
    Dominguez, Logan Mader/Jamie Christopherson"). yt-dlp's full resolution
    at actual download time routinely surfaces that real artist credit even
    when the flat listing never had it — strictly better ground truth than
    a channel name once it's available, so prefer it when non-empty."""
    try:
        tags = FLAC(flac_path)
    except Exception:
        return None
    raw = (tags.get("artist") or [""])[0].strip()
    return raw or None

_CENSORED_WORDS = re.compile(r"\b(clean|censored|radio\s+edit|edited|family\s+friendly)\b", re.I)

def _explicit_bonus(entry_explicit, title, expected_title, expected_explicit):
    """Issue #8: the version Spotify has, not a censored one. Spotify says whether its track
    is explicit; without that (YouTube sources, manual retries) the original, uncensored
    version is preferred. A "Clean"/"Radio Edit" title that the wanted song doesn't have
    counts as censored even where YouTube gives no explicit flag."""
    if _CENSORED_WORDS.search(title or "") and not _CENSORED_WORDS.search(expected_title or ""):
        return 0.0 if expected_explicit is False else -0.3
    if entry_explicit is None:
        return 0.0
    want = expected_explicit is not False
    return 0.3 if entry_explicit == want else 0.0

def _score_ytmusic_entry(entry, expected_title, expected_artist, expected_duration_sec, expected_explicit=None):
    title = entry.get("title") or ""
    artists = [a.get("name", "") for a in (entry.get("artists") or [])]
    duration_sec = entry.get("duration_seconds") or 0
    if _looks_like_non_music(title, expected_title):
        return None
    if not _title_ok(title, expected_title):
        return None
    if not _artist_ok(artists, expected_artist):
        return None
    if not _duration_close(duration_sec, expected_duration_sec):
        return None
    score = difflib.SequenceMatcher(None, _normalize_title(title), _normalize_title(expected_title)).ratio()
    if entry.get("videoType") in YTMUSIC_OFFICIAL_VIDEO_TYPES:
        score += 0.15
    return score + _explicit_bonus(entry.get("isExplicit"), title, expected_title, expected_explicit)

def _score_generic_entry(entry, expected_title, expected_artist, expected_duration_sec, expected_explicit=None):
    title = entry.get("title") or ""
    channel = entry.get("channel") or entry.get("uploader") or ""
    duration_sec = entry.get("duration") or 0
    if _looks_like_non_music(title, expected_title):
        return None
    if not _title_ok(title, expected_title):
        return None
    if not _artist_ok([channel, title], expected_artist):
        return None
    if not _duration_close(duration_sec, expected_duration_sec):
        return None
    return (difflib.SequenceMatcher(None, _normalize_title(title), _normalize_title(expected_title)).ratio()
            + _explicit_bonus(None, title, expected_title, expected_explicit))

def _search_ytmusic(query, filter_type, expected_title, expected_artist, expected_duration_sec,
                     limit=8, timeout=15, expected_explicit=None):
    ytm = _get_ytmusic()
    if not ytm:
        return None
    executor = ThreadPoolExecutor(max_workers=1)
    try:
        with _ytmusic_lock:  # serialize against every other caller of ytm — see _ytmusic_lock above
            future = executor.submit(ytm.search, query, filter=filter_type, limit=limit)
            results = future.result(timeout=timeout)
    except Exception:
        return None
    finally:
        executor.shutdown(wait=False)

    best, best_score = None, 0.0
    for entry in results or []:
        score = _score_ytmusic_entry(entry, expected_title, expected_artist, expected_duration_sec, expected_explicit)
        if score is not None and score > best_score:
            best, best_score = entry, score
    return best

def _search_yt_dlp(search_term, expected_title, expected_artist, expected_duration_sec, timeout=20, expected_explicit=None):
    pot_args = YTDLP_POT_ARGS if search_term.startswith("ytsearch") else []
    cmd = ["yt-dlp", "--dump-json", "--flat-playlist", "--no-playlist"] + pot_args + [search_term]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None
    if result.returncode != 0 or not result.stdout.strip():
        return None

    best, best_score = None, 0.0
    for line in result.stdout.strip().split("\n"):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except Exception:
            continue
        score = _score_generic_entry(entry, expected_title, expected_artist, expected_duration_sec, expected_explicit)
        if score is not None and score > best_score:
            url = entry.get("webpage_url") or entry.get("url")
            best, best_score = {"url": url, "title": entry.get("title")}, score
    return best

def iter_track_candidates(track):
    """Yield (url, matched_title, provider_label) candidates across
    providers, in order: YouTube Music songs, YouTube Music videos, plain
    YouTube, SoundCloud. Each provider is only queried once the caller keeps
    asking for more — i.e. once the previous candidate's *download* (not
    just its search match) has failed — so the common case (first candidate
    downloads fine) pays no extra search cost. Each candidate is still
    scored independently on title similarity, artist match, and duration
    closeness before being yielded; nothing is ever taken blindly."""
    expected_title = track.get("name") or ""
    expected_artist = track.get("artist") or ""
    expected_duration_sec = (track.get("duration_ms") or 0) / 1000
    # Spotify's own flag (None when the track didn't come from Spotify): see _explicit_bonus.
    explicit = track.get("explicit")
    artist_for_query = primary_artist(expected_artist)
    query = f"{artist_for_query} {expected_title}".strip()

    # A track picked straight from YouTube Music (Discover) already knows its song.
    if track.get("video_id"):
        yield f"https://music.youtube.com/watch?v={track['video_id']}", expected_title, "YouTube Music"

    best = _search_ytmusic(query, "songs", expected_title, expected_artist, expected_duration_sec, expected_explicit=explicit)
    if best:
        yield f"https://music.youtube.com/watch?v={best['videoId']}", best.get("title"), "YouTube Music"

    best = _search_ytmusic(query, "videos", expected_title, expected_artist, expected_duration_sec, expected_explicit=explicit)
    if best:
        yield f"https://music.youtube.com/watch?v={best['videoId']}", best.get("title"), "YouTube Music (video)"

    best = _search_yt_dlp(f"ytsearch8:{query} audio", expected_title, expected_artist, expected_duration_sec, expected_explicit=explicit)
    if best:
        yield best["url"], best["title"], "YouTube"

    best = _search_yt_dlp(f"scsearch8:{query}", expected_title, expected_artist, expected_duration_sec, expected_explicit=explicit)
    if best:
        yield best["url"], best["title"], "SoundCloud"

BAD_ALBUM_VALUES = {"", "unknown album"}

def lookup_real_album(url, timeout=15):
    """Ask yt-dlp for the real album/release of a track, without downloading it."""
    if not url:
        return None
    try:
        cmd = ["yt-dlp", "--dump-json", "--no-playlist", "--skip-download",
               "--socket-timeout", "10", url]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if result.returncode != 0 or not result.stdout.strip():
            return None
        info = json.loads(result.stdout.strip().split("\n")[0])
        album = (info.get("album") or info.get("release") or "").strip()
        return album or None
    except Exception:
        return None

def lookup_album_via_ytm_songs(title, artist, duration_sec=None):
    """A music video has no album of its own, so yt-dlp finds none. Look the same song up in
    YouTube Music's "Songs" catalog and take its album - only if title, artist and length all
    match, so a cover or another version doesn't hand us the wrong album."""
    if not title or not artist:
        return None
    for r in (_ytm_call("search", f"{artist} {title}", filter="songs", limit=5) or [])[:5]:
        album = ((r.get("album") or {}).get("name") or "").strip()
        names = [a.get("name", "") for a in r.get("artists") or []]
        if not album or not _title_ok(r.get("title", ""), title) or not _artist_ok(names, artist):
            continue
        if duration_sec and not _duration_close(r.get("duration_seconds"), duration_sec, pct=0.05, floor=8):
            continue
        return album
    return None

_VIDEO_TITLE_SUFFIX = re.compile(
    r"\s*[\(\[](official\s+(music\s+|lyric\s+)?(video|audio|visualizer)|music\s+video|official|hd|hq|4k)[\)\]]\s*$",
    re.I)

def clean_video_title(title, artist):
    """"Radiohead - Creep (Official Video)" by Radiohead -> "Creep". Only strips an
    "Artist - " prefix when it really is this artist, so "A - B" song titles stay intact."""
    t = (title or "").strip()
    for _ in range(2):
        t = _VIDEO_TITLE_SUFFIX.sub("", t).strip()
    a = (artist or "").strip()
    m = re.match(r"^(.+?)\s+[-–—]\s+(.+)$", t)
    if a and m and m.group(1).strip().lower() == a.lower():
        t = m.group(2).strip()
    return t or (title or "").strip()

def maybe_correct_album(flac_path, title, artist, album, playlist_name, source_url, local_dir, album_artist=None,
                        naming=None):
    """If album looks like a placeholder (empty/'Unknown Album'/the playlist name
    itself), look up the real album via yt-dlp and move the file into the
    corrected album folder. Returns (album, flac_path), updated if corrected."""
    normalized = (album or "").strip().lower()
    if normalized not in BAD_ALBUM_VALUES and normalized != (playlist_name or "").strip().lower():
        return album, flac_path
    real_album = lookup_real_album(source_url)
    if not real_album:
        try:
            duration = mutagen.File(flac_path).info.length
        except Exception:
            duration = None
        real_album = lookup_album_via_ytm_songs(title, artist, duration)
    if not real_album or real_album.strip().lower() == normalized:
        return album, flac_path
    real_album, real_folder = canonical_album(real_album, naming, album_artist or artist)
    try:
        new_album_dir = os.path.join(local_dir, real_folder)
        os.makedirs(new_album_dir, exist_ok=True)
        new_path = os.path.join(new_album_dir, os.path.basename(flac_path))
        if os.path.abspath(new_path) != os.path.abspath(flac_path):
            shutil.move(flac_path, new_path)
        fix_tags(new_path, title, artist, real_album, album_artist=album_artist, source_url=source_url)
        return real_album, new_path
    except Exception as e:
        print(f"Album correction failed for {flac_path}: {e}")
        return album, flac_path

def reap_zombies():
    try:
        while True:
            pid, _ = os.waitpid(-1, os.WNOHANG)
            if pid == 0:
                break
    except ChildProcessError:
        pass

def _extract_yt_dlp_error(stderr):
    """Pull the most useful single-line reason out of yt-dlp's stderr — the
    last 'ERROR:' line if there is one (that's yt-dlp's own summary of why it
    gave up), else the last non-empty line of output. Returns None if stderr
    is empty."""
    if not stderr:
        return None
    lines = [l.strip() for l in stderr.splitlines() if l.strip()]
    if not lines:
        return None
    error_lines = [l for l in lines if l.startswith("ERROR:")]
    reason = error_lines[-1] if error_lines else lines[-1]
    reason = re.sub(r"^ERROR:\s*", "", reason)
    return reason[:200]

def run_yt_dlp(cmd, job_id, label, timeout=30):
    """
    Run a yt-dlp command with:
    - nice 15 so gunicorn stays responsive
    - Hard wall-clock deadline
    - Skip flag support
    - Full process group kill on timeout/skip
    Returns (returncode, killed_reason, stdout, stderr) where killed_reason is None on success
    """
    # New session + low priority without preexec_fn: running Python code in the
    # forked child (what preexec_fn does) can deadlock in this multi-threaded
    # gunicorn worker, per the subprocess docs. start_new_session does the
    # setsid() in C before exec, and `nice` is applied by the nice binary.
    proc = subprocess.Popen(["nice", "-n", "15"] + list(cmd), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True)
    deadline = time.time() + timeout
    killed_reason = None

    while proc.poll() is None:
        # Check skip flag
        with job_lock:
            skip = jobs[job_id].get("skip_current", False)
        if skip:
            killed_reason = "skipped"
            with job_lock:
                jobs[job_id]["skip_current"] = False
            break
        # Check deadline
        if time.time() > deadline:
            killed_reason = "timeout"
            break
        time.sleep(0.3)

    if killed_reason:
        try:
            # Never signal our own group (gunicorn itself) - only the child's session.
            pgid = os.getpgid(proc.pid)
            if pgid == os.getpgrp():
                raise ProcessLookupError("child still in gunicorn's process group")
            os.killpg(pgid, signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        proc.wait()
        reap_zombies()
        return None, killed_reason, "", ""

    # Process finished naturally
    try:
        stdout, stderr = proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        return None, "timeout", "", ""

    reap_zombies()
    decode = lambda b: b.decode("utf-8", "replace") if isinstance(b, bytes) else (b or "")
    return proc.returncode, None, decode(stdout), decode(stderr)

def _download_via_yt_dlp(video_url, out_template, job_id, label, use_cookies, player_client=None):
    """Run the actual -x flac download for one candidate URL. PO-token
    extractor args are YouTube-specific and meaningless (harmlessly ignored)
    for other extractors, but are gated to YouTube URLs for clarity; cookies
    are opt-in per attempt so callers can retry the same URL without them.
    player_client overrides the default 'mweb' client (see the android-client
    fallback in download_worker for why that's ever needed)."""
    is_youtube_url = "youtube.com" in video_url or "youtu.be" in video_url
    if is_youtube_url:
        pot_args = _pot_args_for_client(player_client) if player_client else YTDLP_POT_ARGS
    else:
        pot_args = []
    cookies_args = ["--cookies", COOKIES_FILE] if (use_cookies and os.path.exists(COOKIES_FILE)) else []
    cmd = ["yt-dlp",
           "-x", "--audio-format", "flac", "--audio-quality", "0",
           "--postprocessor-args", f"ExtractAudio:-af {LOUDNORM_FILTER}",
           "--add-metadata", "--embed-thumbnail", "--output", out_template,
           "--no-playlist",
           "--retries", "1", "--fragment-retries", "1", "--extractor-retries", "1",
           "--concurrent-fragments", "1", "--socket-timeout", "10",
           "--sleep-interval", "2", "--max-sleep-interval", "4",
           "--no-progress", "--print", "before_dl:%(webpage_url)s",
           ] + pot_args + cookies_args + [video_url]
    return run_yt_dlp(cmd, job_id, label, timeout=30)

# ─── Spotify download worker ──────────────────────────────────────────────────

def download_worker(job_id, tracks, playlist_name, playlist_id=None, sync_navidrome=True,
                    music_path=None, record_failures=True):
    """music_path: upload somewhere other than the library (Discover's own folder);
    the library still counts for "already on Navidrome". record_failures=False
    keeps the tracks that couldn't be found off the Failed Downloads page."""
    with job_lock:
        jobs[job_id]["status"] = "running"

    ssh_cfg = load_ssh_config()
    library_cfg = ssh_cfg
    if ssh_cfg and music_path:
        ssh_cfg = {**ssh_cfg, "music_path": music_path}
    nd_cfg = load_nd_config()
    local_dir = os.path.join(DOWNLOAD_DIR, sanitize(playlist_name))
    os.makedirs(local_dir, exist_ok=True)

    all_synced_tracks = []
    newly_downloaded = []

    # Get ALL remote files once at start (global dedup across all playlists)
    remote_dir = f"{ssh_cfg['music_path']}/{sanitize(playlist_name)}" if ssh_cfg else ""
    remote_files = get_remote_files(remote_dir, ssh_cfg) if ssh_cfg else set()
    remote_files_flat = get_all_remote_files(ssh_cfg) if ssh_cfg else set()
    if music_path and library_cfg:
        remote_files_flat |= get_all_remote_files(library_cfg)
    remote_title_index = _index_remote_files_by_title(remote_files_flat)
    naming = load_album_naming(ssh_cfg)
    # Downloads wait in DOWNLOAD_DIR until a batch goes up, and that can be RAM (a tmpfs
    # /tmp). Discover uploads every few songs and scans once at the end of its run.
    upload_every = 5 if music_path else 50
    batch_nd_cfg = None if music_path else nd_cfg

    for i, track in enumerate(tracks):
        with job_lock:
            jobs[job_id]["current"] = i + 1
            jobs[job_id]["current_track"] = f"{track['artist']} - {track['name']}"

        if is_track_ignored(track['artist'], track['name']):
            with job_lock:
                jobs[job_id]["log"].append(f"🚫 Permanently ignored: {track['artist']} - {track['name']}")
            continue

        filename = sanitize(f"{track['artist']} - {track['name']}")
        source_album = track['album']
        by_id = library_album_for_spotify_id(track.get('spotify_album_id'), naming, ssh_cfg)
        if by_id:
            # The index stores [album tag, album artist, folder].
            track['album'], existing_aa, album_folder = by_id
            track['album_artist'] = existing_aa or track.get('album_artist')
        else:
            track['album'], album_folder = canonical_album(
                source_album, naming, track.get('album_artist') or track['artist'])
            track['album_artist'] = library_album_artist(
                track['album'], f"{track['artist']}, {track.get('album_artist') or ''}", naming) or track.get('album_artist')
        album_dir = os.path.join(local_dir, album_folder)
        os.makedirs(album_dir, exist_ok=True)
        out_template = os.path.join(album_dir, f"{filename}.%(ext)s")

        # Check remote globally (any folder) — fuzzy match, see
        # _remote_duplicate_exists' docstring for why this isn't a plain
        # exact filename check.
        if _remote_duplicate_exists(track, remote_title_index):
            with job_lock:
                jobs[job_id]["log"].append(f"⏭ Already on Navidrome: {track['artist']} - {track['name']}")
            all_synced_tracks.append(track)
            continue

        # Check local
        if _finished_local_download(album_dir, filename):
            with job_lock:
                jobs[job_id]["log"].append(f"⏭ Already local: {track['artist']} - {track['name']}")
            newly_downloaded.append(track)
            all_synced_tracks.append(track)
            if len(newly_downloaded) % upload_every == 0 and ssh_cfg:
                batch_upload_and_cleanup(local_dir, ssh_cfg, batch_nd_cfg, playlist_name, list(all_synced_tracks), job_id)
                newly_downloaded.clear()
            continue

        # Check skip flag before starting
        with job_lock:
            skip = jobs[job_id].get("skip_current", False)
            if skip:
                jobs[job_id]["skip_current"] = False
                jobs[job_id]["log"].append(f"⏭ Manually skipped: {track['artist']} - {track['name']}")
                jobs[job_id]["failed"] += 1
        if skip:
            continue

        label = f"{track['artist']} - {track['name']}"
        attempts_tried = []
        last_reason = None
        outcome = None  # "success" | "skipped" | None (exhausted)

        for video_url, _matched_title, provider in iter_track_candidates(track):
            attempts_tried.append(provider)
            is_youtube_url = "youtube.com" in video_url or "youtu.be" in video_url
            use_cookies = is_youtube_url and os.path.exists(COOKIES_FILE)

            rc, killed, stdout, stderr = _download_via_yt_dlp(
                video_url, out_template, job_id, label, use_cookies=use_cookies)

            # A stale/mismatched cookies.txt causing an outright 403 is a known
            # failure mode — retry the same candidate once without cookies
            # before giving up on it.
            if use_cookies and killed is None and rc != 0 and "403" in (stderr or ""):
                with job_lock:
                    jobs[job_id]["log"].append(f"↻ Retrying without cookies after 403: {label}")
                rc, killed, stdout, stderr = _download_via_yt_dlp(
                    video_url, out_template, job_id, label, use_cookies=False)

            # YouTube's mweb client is increasingly hit with a probabilistic 403
            # on the actual media fetch, independent of cookies, as part of its
            # ongoing anti-bot enforcement — same video, same everything, just
            # fails sometimes. Last resort before giving up on this candidate:
            # retry via the android client, which reliably routes around it —
            # at the cost of a real quality drop (legacy itag 18, ~96kbps AAC)
            # since android's proper adaptive audio streams are themselves
            # currently blocked by a separate YouTube-side SABR restriction.
            used_android_fallback = False
            if is_youtube_url and killed is None and rc != 0 and "403" in (stderr or ""):
                used_android_fallback = True
                with job_lock:
                    jobs[job_id]["log"].append(f"↻ Retrying via android client (lower quality) after repeated 403: {label}")
                rc, killed, stdout, stderr = _download_via_yt_dlp(
                    video_url, out_template, job_id, label, use_cookies=False, player_client="android")

            if killed == "skipped":
                outcome = "skipped"
                break
            if killed == "timeout":
                last_reason = f"timeout after 30s via {provider}"
                continue
            if rc == 0:
                flac_path = out_template.replace('.%(ext)s', '.flac')
                if not os.path.exists(flac_path):
                    last_reason = f"file missing after download, via {provider}"
                    continue
                wrong_reason = _downloaded_file_looks_wrong(
                    flac_path, track['name'], track.get('duration_ms', 0), expected_artist=track['artist'])
                if wrong_reason:
                    try:
                        os.remove(flac_path)
                    except Exception:
                        pass
                    with job_lock:
                        jobs[job_id]["log"].append(f"✗ Rejected via {provider} ({wrong_reason}): {label}")
                    last_reason = f"rejected via {provider} ({wrong_reason})"
                    continue
                source_url = extract_resolved_url(stdout)
                track["source_url"] = source_url
                genre = track.get("genre") or lookup_genre(track['artist'])
                if source_album and source_album != track['album']:
                    with job_lock:
                        jobs[job_id]["log"].append(
                            f"🏷 Album: {source_album} → {track['album']} (as it's named in the library)")
                fix_tags(flac_path, track['name'], track['artist'], track['album'],
                         album_artist=track.get('album_artist'), source_url=source_url, genre=genre,
                         track_number=track.get('track_number'), disc_number=track.get('disc_number'),
                         spotify_album_id=track.get('spotify_album_id'), isrc=track.get('isrc'))
                new_album, flac_path = maybe_correct_album(
                    flac_path, track['name'], track['artist'], track['album'],
                    playlist_name, source_url, local_dir, album_artist=track.get('album_artist'),
                    naming=naming)
                if new_album != track['album']:
                    with job_lock:
                        jobs[job_id]["log"].append(f"🏷 Corrected album: {track['album']} → {new_album}")
                    track['album'] = new_album
                newly_downloaded.append(track)
                all_synced_tracks.append(track)
                clear_failed_track(track['artist'], track['name'])
                quality_note = " ⚠ lower quality (android fallback)" if used_android_fallback else ""
                with job_lock:
                    jobs[job_id]["log"].append(f"✓ Downloaded via {provider}{quality_note}: {label}")
                    jobs[job_id]["downloaded"] += 1
                if len(newly_downloaded) % upload_every == 0 and ssh_cfg:
                    batch_upload_and_cleanup(local_dir, ssh_cfg, batch_nd_cfg, playlist_name, list(all_synced_tracks), job_id)
                    newly_downloaded.clear()
                outcome = "success"
                break
            else:
                last_reason = f"{_extract_yt_dlp_error(stderr) or f'yt-dlp exited with code {rc}'}, via {provider}"
                continue

        if outcome == "skipped":
            with job_lock:
                jobs[job_id]["log"].append(f"⏭ Manually skipped: {label}")
                jobs[job_id]["failed"] += 1
        elif outcome != "success":
            if not attempts_tried:
                reason = "no confident match found on any provider (tried YouTube Music, YouTube, SoundCloud)"
            else:
                reason = f"failed after {len(attempts_tried)} source(s) tried [{', '.join(attempts_tried)}] — {last_reason}"
            if record_failures:
                record_failed_track(track, playlist_id, playlist_name, reason)
            with job_lock:
                if not attempts_tried:
                    jobs[job_id]["log"].append(f"✗ No confident match found (tried YouTube Music, YouTube, SoundCloud): {label}")
                else:
                    jobs[job_id]["log"].append(
                        f"✗ Failed after {len(attempts_tried)} source(s) tried "
                        f"[{', '.join(attempts_tried)}] — last error: {last_reason}: {label}")
                jobs[job_id]["failed"] += 1

    if playlist_id and all_synced_tracks:
        track_playlist(playlist_id, playlist_name, tracks, owner=jobs[job_id].get("owner"))
        print(f"[track] Saved Spotify playlist: {playlist_name} ({playlist_id})", file=sys.stderr)
    elif not playlist_id:
        print(f"[track] No playlist_id provided for {playlist_name}", file=sys.stderr)
    elif not all_synced_tracks:
        print(f"[track] all_synced_tracks empty for {playlist_name}", file=sys.stderr)

    # Final rsync for remaining files
    if newly_downloaded and ssh_cfg:
        with job_lock:
            jobs[job_id]["status"] = "uploading"
            jobs[job_id]["current_track"] = f"Uploading remaining tracks…"
        rsync_ok = rsync_to_remote(local_dir, ssh_cfg, job_id)
        if rsync_ok:
            try:
                shutil.rmtree(local_dir)
                with job_lock:
                    jobs[job_id]["log"].append("🗑 Local temp files deleted")
            except Exception as e:
                with job_lock:
                    jobs[job_id]["log"].append(f"⚠ Cleanup failed: {e}")
    elif not newly_downloaded:
        with job_lock:
            jobs[job_id]["log"].append("ℹ All tracks already on Navidrome")

    # Final Navidrome scan + playlist sync
    if sync_navidrome and nd_cfg and all_synced_tracks:
        with job_lock:
            jobs[job_id]["status"] = "scanning"
            jobs[job_id]["current_track"] = "Triggering Navidrome library scan…"
        ok, msg = nd_trigger_scan(nd_cfg)
        with job_lock:
            jobs[job_id]["log"].append(f"🔄 {msg}")
        if ok:
            with job_lock:
                jobs[job_id]["current_track"] = "Waiting for scan to finish…"
            nd_wait_for_scan(nd_cfg, timeout=300)
        with job_lock:
            jobs[job_id]["current_track"] = "Syncing playlist in Navidrome…"
        try:
            added, missing = nd_sync_playlist(playlist_name, all_synced_tracks, nd_cfg, job_id)
            with job_lock:
                jobs[job_id]["nd_synced"] = added
                jobs[job_id]["nd_missing"] = missing
        except Exception as e:
            with job_lock:
                jobs[job_id]["log"].append(f"⚠ Playlist sync error: {e}")

    with job_lock:
        jobs[job_id]["status"] = "done"
        jobs[job_id]["current_track"] = None
        downloaded_n, failed_n, total_n = jobs[job_id]["downloaded"], jobs[job_id]["failed"], jobs[job_id]["total"]
        save_jobs()
    record_sync_health(playlist_id, downloaded_n, failed_n, total_n)

# ─── YouTube Music worker ─────────────────────────────────────────────────────

def ytmusic_get_info(url):
    cmd = ["yt-dlp", "--dump-json", "--flat-playlist",
           "--no-playlist" if "watch?v=" in url and "list=" not in url else "--yes-playlist",
           url]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise ValueError(f"yt-dlp error: {result.stderr[-300:]}")
    entries = []
    for line in result.stdout.strip().split("\n"):
        if not line.strip():
            continue
        try:
            entries.append(json.loads(line))
        except Exception:
            pass
    return entries

def ytmusic_download_worker(job_id, url, playlist_name, is_playlist=False,
                            sync_playlist=True, track_for_sync=True, album_hint=None,
                            complete_album=False, album_artist_hint=None):
    # complete_album / album_artist_hint: see album_mode below - a whole album into
    # one folder, tagged with one album artist + track numbers.
    # sync_playlist / track_for_sync: LunaDrome's "Download via SpotiDrome" sends
    # False for both — it only wants the songs/album in the library, not a
    # Navidrome playlist named after the download or an auto-sync entry.
    # album_hint: the album name when the caller already knows it (a YT Music
    # album picked in LunaDrome), used instead of "Unknown Album" when the flat
    # listing doesn't say.
    with job_lock:
        jobs[job_id]["status"] = "running"

    ssh_cfg = load_ssh_config()
    nd_cfg = load_nd_config()
    local_dir = os.path.join(DOWNLOAD_DIR, sanitize(playlist_name))
    os.makedirs(local_dir, exist_ok=True)

    with job_lock:
        jobs[job_id]["current_track"] = "Fetching track list from YouTube Music…"
    try:
        entries = ytmusic_get_info(url)
    except Exception as e:
        with job_lock:
            jobs[job_id]["log"].append(f"✗ Failed to fetch info: {e}")
            jobs[job_id]["status"] = "done"
            jobs[job_id]["current_track"] = None
        if is_playlist and track_for_sync:
            record_sync_health(yt_playlist_id(url), 0, 0, 0, status="failed")
        return

    with job_lock:
        jobs[job_id]["total"] = len(entries)
        jobs[job_id]["log"].append(f"ℹ Found {len(entries)} track(s)")

    downloaded_tracks = []
    yt_track_list = []

    # complete_album (LunaDrome album downloads): the album should end up whole in
    # its own album folder. Only a copy already *in that folder* counts as a
    # duplicate - a track that exists elsewhere (a single, a compilation) still
    # gets downloaded into the album. So an album that's partly in the library
    # gets its missing tracks added; one that isn't gets created with all of them.
    album_mode = bool(complete_album and album_hint)
    naming = load_album_naming(ssh_cfg)
    if album_mode:
        # e.g. LunaDrome asks for YT Music's "Songs Part Five": land in (and
        # dedupe against) the album the library already has under another name.
        album_hint, album_hint_folder = canonical_album(album_hint, naming, album_artist_hint)

    if album_mode and ssh_cfg:
        album_remote_dir = f"{ssh_cfg['music_path']}/{album_hint_folder}"
        remote_title_index = _index_remote_files_by_title(get_remote_files(album_remote_dir, ssh_cfg))
    else:
        # Get ALL remote files once (global dedup across all playlists)
        remote_files_flat = get_all_remote_files(ssh_cfg) if ssh_cfg else set()
        remote_title_index = _index_remote_files_by_title(remote_files_flat)

    for i, entry in enumerate(entries):
        track_id = entry.get("id") or entry.get("url", "")
        title = entry.get("title", "Unknown Title")
        artist = entry.get("uploader") or entry.get("channel") or entry.get("artist") or "Unknown Artist"
        artist = re.sub(r" - Topic$", "", artist)
        if not album_mode:
            title = clean_video_title(title, artist)
        if album_mode:
            # every track in the one album folder, under one album name
            album, album_folder = album_hint, album_hint_folder
        else:
            album, album_folder = canonical_album(
                entry.get("album") or entry.get("release") or album_hint or "Unknown Album", naming, artist)
        track_url = f"https://www.youtube.com/watch?v={track_id}" if not track_id.startswith("http") else track_id

        with job_lock:
            jobs[job_id]["current"] = i + 1
            jobs[job_id]["current_track"] = f"{artist} - {title}"

        if is_track_ignored(artist, title):
            with job_lock:
                jobs[job_id]["log"].append(f"🚫 Permanently ignored: {artist} - {title}")
            continue

        # A pasted single track URL is an explicit, deliberate choice — nothing
        # to second-guess it against. A pasted *playlist/album* URL is swept in
        # wholesale with no per-entry review, though, and playlists like game-OST
        # "full soundtrack" rips are commonly interleaved with unrelated content
        # (let's plays, trailers, etc.) by whoever uploaded them — so filter
        # those the same way the Spotify path's matcher does.
        # (not for a LunaDrome album: an official YT Music album is curated, and a real
        # track can be called "Review" or "Episode 1")
        if is_playlist and not album_mode and any(kw in title.lower() for kw in NOT_MUSIC_KEYWORDS):
            with job_lock:
                jobs[job_id]["log"].append(f"🚫 Skipped (looks like non-music content): {artist} - {title}")
            continue

        filename = sanitize(f"{artist} - {title}")
        album_dir = os.path.join(local_dir, album_folder)
        os.makedirs(album_dir, exist_ok=True)
        out_template = os.path.join(album_dir, f"{filename}.%(ext)s")
        t = {"id": track_id, "name": title, "artist": artist, "album": album, "duration_ms": 0, "image": None, "source_url": track_url}

        # Check remote globally (any folder) — fuzzy match, see
        # _remote_duplicate_exists' docstring for why this isn't a plain
        # exact filename check.
        if _remote_duplicate_exists(t, remote_title_index):
            with job_lock:
                jobs[job_id]["log"].append(
                    f"⏭ Already in this album: {artist} - {title}" if album_mode
                    else f"⏭ Already on Navidrome: {artist} - {title}")
            downloaded_tracks.append(t)
            yt_track_list.append(t)
            continue

        # Check local
        if _finished_local_download(album_dir, filename):
            with job_lock:
                jobs[job_id]["log"].append(f"⏭ Already local: {artist} - {title}")
            downloaded_tracks.append(t)
            yt_track_list.append(t)
            if len(downloaded_tracks) % 50 == 0 and ssh_cfg:
                batch_upload_and_cleanup(local_dir, ssh_cfg, nd_cfg, playlist_name, list(downloaded_tracks), job_id,
                                         sync_playlist=sync_playlist)
            continue

        # Check skip flag
        with job_lock:
            skip = jobs[job_id].get("skip_current", False)
            if skip:
                jobs[job_id]["skip_current"] = False
                jobs[job_id]["log"].append(f"⏭ Manually skipped: {artist} - {title}")
                jobs[job_id]["failed"] += 1
        if skip:
            continue

        def _yt_music_download_cmd(use_cookies, player_client=None):
            cookies_args = ["--cookies", COOKIES_FILE] if (use_cookies and os.path.exists(COOKIES_FILE)) else []
            pot_args = _pot_args_for_client(player_client) if player_client else YTDLP_POT_ARGS
            return ["yt-dlp",
                    "-x", "--audio-format", "flac", "--audio-quality", "0",
                    "--add-metadata", "--embed-thumbnail",
                    "--output", out_template,
                    "--no-playlist" if not is_playlist else "--yes-playlist",
                    "--retries", "1", "--fragment-retries", "1", "--extractor-retries", "1",
                    "--concurrent-fragments", "1", "--socket-timeout", "10",
                    "--sleep-interval", "2", "--max-sleep-interval", "4",
                    "--no-progress",
                    ] + pot_args + cookies_args + [track_url]

        used_cookies = os.path.exists(COOKIES_FILE)
        rc, killed, _stdout, stderr = run_yt_dlp(
            _yt_music_download_cmd(used_cookies), job_id, f"{artist} - {title}", timeout=30)

        # A stale/mismatched cookies.txt causing an outright 403 is a known
        # failure mode — retry once without cookies before giving up.
        if used_cookies and killed is None and rc != 0 and "403" in (stderr or ""):
            with job_lock:
                jobs[job_id]["log"].append(f"↻ Retrying without cookies after 403: {artist} - {title}")
            rc, killed, _stdout, stderr = run_yt_dlp(
                _yt_music_download_cmd(False), job_id, f"{artist} - {title}", timeout=30)

        # Same probabilistic mweb 403 as the Spotify path — last resort before
        # giving up, retry via the android client (lower audio quality, but
        # far more likely to succeed; see download_worker for the full story).
        used_android_fallback = False
        if killed is None and rc != 0 and "403" in (stderr or ""):
            used_android_fallback = True
            with job_lock:
                jobs[job_id]["log"].append(f"↻ Retrying via android client (lower quality) after repeated 403: {artist} - {title}")
            rc, killed, _stdout, stderr = run_yt_dlp(
                _yt_music_download_cmd(False, player_client="android"), job_id, f"{artist} - {title}", timeout=30)

        failed_track_stub = {"artist": artist, "name": title, "album": album,
                              "album_artist": None, "duration_ms": 0}
        failed_playlist_id = yt_playlist_id(url) if is_playlist else None

        if killed == "skipped":
            with job_lock:
                jobs[job_id]["log"].append(f"⏭ Manually skipped: {artist} - {title}")
                jobs[job_id]["failed"] += 1
        elif killed == "timeout":
            record_failed_track(failed_track_stub, failed_playlist_id, playlist_name, "timeout after 30s")
            with job_lock:
                jobs[job_id]["log"].append(f"✗ Timeout (30s): {artist} - {title}")
                jobs[job_id]["failed"] += 1
        elif rc == 0:
            flac_path = out_template.replace(".%(ext)s", ".flac")
            if not os.path.exists(flac_path):
                record_failed_track(failed_track_stub, failed_playlist_id, playlist_name, "file missing after download")
                with job_lock:
                    jobs[job_id]["log"].append(f"✗ Failed (file missing after download): {artist} - {title}")
                    jobs[job_id]["failed"] += 1
                continue
            if is_playlist and not album_mode:
                wrong_reason = _downloaded_file_looks_wrong(flac_path, title)
                if wrong_reason:
                    try:
                        os.remove(flac_path)
                    except Exception:
                        pass
                    record_failed_track(failed_track_stub, failed_playlist_id, playlist_name,
                                         f"looks like non-music content ({wrong_reason})")
                    with job_lock:
                        jobs[job_id]["log"].append(f"✗ Rejected ({wrong_reason}): {artist} - {title}")
                        jobs[job_id]["failed"] += 1
                    continue
            # The "artist" computed above is only ever the channel/uploader
            # name at --flat-playlist listing time (see the top of this
            # loop) — a guess that's flatly wrong whenever that channel
            # isn't named after the real performer. The actual download
            # just did a full yt-dlp resolve, which often surfaces a real
            # artist credit the flat listing never had — prefer it now,
            # before fix_tags() overwrites the file's own tag with whatever
            # we pass it. See _embedded_artist_tag()'s docstring for the
            # "Release" mistagging this was found from.
            better_artist = _embedded_artist_tag(flac_path)
            if better_artist and better_artist != artist:
                with job_lock:
                    jobs[job_id]["log"].append(
                        f"🏷 Corrected artist: '{artist}' → '{better_artist}' (from the source's own metadata)")
                artist = better_artist
                t["artist"] = artist
            if album_mode:
                # One album artist for every track (a featured artist on one track
                # would otherwise split it off into its own album in Navidrome), the
                # album's genre, and the track number from the album's order.
                album_artist = (library_album_artist(album, f"{artist}, {album_artist_hint or ''}", naming)
                                or album_artist_hint or artist)
                genre = lookup_genre(album_artist)
                fix_tags(flac_path, title, artist, album, album_artist=album_artist,
                         source_url=track_url, genre=genre, track_number=i + 1)
                new_album = album  # the album is known - no correction guessing
            else:
                genre = lookup_genre(artist)
                album_artist = library_album_artist(album, artist, naming)   # None -> the track artist
                fix_tags(flac_path, title, artist, album, album_artist=album_artist, source_url=track_url, genre=genre)
                new_album, flac_path = maybe_correct_album(
                    flac_path, title, artist, album, playlist_name, track_url, local_dir,
                    album_artist=album_artist, naming=naming)
            if new_album != album:
                with job_lock:
                    jobs[job_id]["log"].append(f"🏷 Corrected album: {album} → {new_album}")
                album = new_album
                t["album"] = new_album
            downloaded_tracks.append(t)
            yt_track_list.append(t)
            clear_failed_track(artist, title)
            quality_note = " ⚠ lower quality (android fallback)" if used_android_fallback else ""
            with job_lock:
                jobs[job_id]["log"].append(f"✓ Downloaded{quality_note}: {artist} - {title}")
                jobs[job_id]["downloaded"] += 1
            if len(downloaded_tracks) % 50 == 0 and ssh_cfg:
                batch_upload_and_cleanup(local_dir, ssh_cfg, nd_cfg, playlist_name, list(downloaded_tracks), job_id,
                                         sync_playlist=sync_playlist)
        else:
            reason = _extract_yt_dlp_error(stderr) or f"yt-dlp exited with code {rc}"
            record_failed_track(failed_track_stub, failed_playlist_id, playlist_name, reason)
            with job_lock:
                jobs[job_id]["log"].append(f"✗ Failed ({reason}): {artist} - {title}")
                jobs[job_id]["failed"] += 1

    if is_playlist and yt_track_list and track_for_sync:
        url_id = yt_playlist_id(url)
        owner = jobs[job_id].get("owner")
        data = load_tracked()
        data[tracked_key(url_id, owner)] = {
            "id": url_id,
            "name": playlist_name,
            "url": url,
            "tracks": yt_track_list,
            "last_synced": datetime.utcnow().isoformat(),
            **({} if is_default_user(owner) else {"owner": owner}),
        }
        save_tracked(data)
        with job_lock:
            jobs[job_id]["log"].append(f"📌 Tracked for auto-sync")

    # Final rsync
    remaining = []
    if os.path.exists(local_dir):
        for _r, _d, _f in os.walk(local_dir):
            remaining.extend(x for x in _f if x.endswith('.flac'))
    if remaining and ssh_cfg:
        with job_lock:
            jobs[job_id]["status"] = "uploading"
            jobs[job_id]["current_track"] = f"Uploading remaining tracks…"
        rsync_ok = rsync_to_remote(local_dir, ssh_cfg, job_id)
        if rsync_ok:
            try:
                shutil.rmtree(local_dir)
                with job_lock:
                    jobs[job_id]["log"].append("🗑 Local temp files deleted")
            except Exception as e:
                with job_lock:
                    jobs[job_id]["log"].append(f"⚠ Cleanup failed: {e}")
    elif not remaining:
        pass

    # Final Navidrome scan + playlist sync
    if nd_cfg and downloaded_tracks:
        with job_lock:
            jobs[job_id]["status"] = "scanning"
            jobs[job_id]["current_track"] = "Triggering Navidrome library scan…"
        ok, msg = nd_trigger_scan(nd_cfg)
        with job_lock:
            jobs[job_id]["log"].append(f"🔄 {msg}")
        if ok:
            with job_lock:
                jobs[job_id]["current_track"] = "Waiting for scan to finish…"
            nd_wait_for_scan(nd_cfg, timeout=300)
        if sync_playlist:
            with job_lock:
                jobs[job_id]["current_track"] = "Syncing playlist in Navidrome…"
            try:
                added, missing = nd_sync_playlist(playlist_name, downloaded_tracks, nd_cfg, job_id)
                with job_lock:
                    jobs[job_id]["nd_synced"] = added
                    jobs[job_id]["nd_missing"] = missing
            except Exception as e:
                with job_lock:
                    jobs[job_id]["log"].append(f"⚠ Playlist sync error: {e}")

    with job_lock:
        jobs[job_id]["status"] = "done"
        jobs[job_id]["current_track"] = None
        downloaded_n, failed_n, total_n = jobs[job_id]["downloaded"], jobs[job_id]["failed"], jobs[job_id]["total"]
        save_jobs()
    if is_playlist and track_for_sync:
        record_sync_health(yt_playlist_id(url), downloaded_n, failed_n, total_n)

# ─── Auto-sync scheduler ──────────────────────────────────────────────────────

def auto_sync_worker():
    print("[auto-sync] Starting nightly sync…")
    tracked = load_tracked()
    if not tracked:
        print("[auto-sync] No tracked playlists to sync.")
    else:
        # Each user's Spotify playlists are read with their own Spotify login.
        sp_by_owner = {}
        def sp_for(owner):
            key = (owner or "").lower()
            if key not in sp_by_owner:
                try:
                    sp_by_owner[key], _ = get_sp(user=owner)
                except Exception as e:
                    print(f"[auto-sync] Spotify auth failed for {owner}, skipping their Spotify playlists: {e}")
                    sp_by_owner[key] = None
            return sp_by_owner[key]

        for key, info in tracked.items():
            playlist_id = info.get("id") or key
            owner = info.get("owner")   # None = SpotiDrome's own account
            playlist_name = info["name"]
            print(f"[auto-sync] Syncing: {playlist_name}")
            job_id = f"auto_{int(time.time()*1000)}"

            # Each playlist's whole download+sync is wrapped here on purpose.
            # This loop used to have no try/except at all — an uncaught
            # exception anywhere down the call chain (confirmed cause: a
            # slow rsync exceeding rsync_to_remote's 600s timeout, entirely
            # plausible on an underpowered Navidrome host under
            # load) would kill this whole background thread right then and
            # there. That left the in-progress job stuck in a non-terminal
            # status forever (nothing downstream ever set it to "done"),
            # and — worse — silently skipped every tracked playlist that
            # hadn't had its turn yet that night, with no record of it
            # anywhere but a traceback in the container's stderr (GitHub
            # issue: "Auto Sync staying stuck on RSyncing"). One playlist's
            # failure must never take the rest of the night down with it.
            try:
                # YouTube playlist (id starts with yt_)
                if playlist_id.startswith("yt_"):
                    # Reconstruct original URL from stored tracks
                    url = info.get("url")
                    if not url:
                        print(f"[auto-sync] No URL stored for {playlist_name}, skipping.")
                        continue
                    with job_lock:
                        jobs[job_id] = {"id": job_id, "playlist": f"[Auto] {playlist_name}",
                                        "status": "pending", "total": 0, "current": 0,
                                        "downloaded": 0, "failed": 0, "nd_synced": None,
                                        "nd_missing": None, "current_track": None, "log": [],
                                        "owner": owner}
                    ytmusic_download_worker(job_id, url, playlist_name, is_playlist=True)
                else:
                    # Spotify playlist
                    sp = sp_for(owner)
                    if not sp:
                        print(f"[auto-sync] Spotify not connected for {owner or 'SpotiDrome'}, skipping {playlist_name}.")
                        continue
                    try:
                        tracks = fetch_playlist_tracks(sp, playlist_id)
                    except Exception as e:
                        print(f"[auto-sync] Failed to fetch tracks for {playlist_name}: {e}")
                        if isinstance(e, PlaylistNotReadable):
                            # Shown in the jobs list, or it would just silently never sync.
                            with job_lock:
                                jobs[job_id] = {"id": job_id, "playlist": f"[Auto] {playlist_name}",
                                                "status": "done", "total": 0, "current": 0,
                                                "downloaded": 0, "failed": 0, "nd_synced": None,
                                                "nd_missing": None, "current_track": None,
                                                "log": [f"✗ {e}"], "owner": owner}
                                save_jobs()
                        continue
                    with job_lock:
                        jobs[job_id] = {"id": job_id, "playlist": f"[Auto] {playlist_name}",
                                        "status": "pending", "total": len(tracks), "current": 0,
                                        "downloaded": 0, "failed": 0, "nd_synced": None,
                                        "nd_missing": None, "current_track": None, "log": [],
                                        "owner": owner}
                    download_worker(job_id, tracks, playlist_name, playlist_id=playlist_id, sync_navidrome=True)
            except Exception as e:
                print(f"[auto-sync] {playlist_name} failed unexpectedly, moving on to the rest of tonight's playlists: {e}",
                      file=sys.stderr)
                with job_lock:
                    if job_id in jobs and jobs[job_id].get("status") not in ("done",):
                        jobs[job_id]["log"].append(f"✗ Sync failed unexpectedly: {e}")
                        jobs[job_id]["status"] = "done"
                        jobs[job_id]["current_track"] = None
                    save_jobs()

            time.sleep(5)

    print("[auto-sync] Running nightly title/artist duplicate sweep…")
    try:
        scan_and_dedupe_by_title(load_ssh_config(), load_nd_config())
    except Exception as e:
        print(f"[auto-sync] Title duplicate sweep failed: {e}", file=sys.stderr)

    print("[auto-sync] Nightly sync complete.")

def load_schedule_config():
    try:
        with open(SCHEDULE_CONFIG_FILE) as f:
            return json.load(f)
    except Exception:
        return {"enabled": True, "mode": "time", "hour": 3, "interval_hours": 24}

def save_schedule_config(cfg):
    with open(SCHEDULE_CONFIG_FILE, "w") as f:
        json.dump(cfg, f, indent=2)

def seconds_until_next_run(cfg):
    from datetime import timedelta
    now = datetime.utcnow()
    if cfg.get("mode") == "interval":
        hours = int(cfg.get("interval_hours", 24))
        return hours * 3600
    else:
        hour = int(cfg.get("hour", 3))
        target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if now >= target:
            target += timedelta(days=1)
        return (target - now).total_seconds()

def scheduler_loop():
    while True:
        cfg = load_schedule_config()
        if not cfg.get("enabled", True):
            print("[scheduler] Auto-sync disabled, checking again in 60s")
            time.sleep(60)
            continue
        wait_seconds = seconds_until_next_run(cfg)
        print(f"[scheduler] Next auto-sync in {wait_seconds/3600:.1f} hours")
        time.sleep(wait_seconds)
        cfg = load_schedule_config()
        if cfg.get("enabled", True):
            threading.Thread(target=auto_sync_worker, daemon=True).start()

threading.Thread(target=scheduler_loop, daemon=True).start()

# ─── Dead-link detection (flag only, never auto-deletes) ──────────────────────

def load_dead_links():
    try:
        with open(DEAD_LINKS_FILE) as f:
            return json.load(f)
    except Exception:
        return {}

def save_dead_links(data):
    with open(DEAD_LINKS_FILE, "w") as f:
        json.dump(data, f, indent=2)

def _url_is_dead(url):
    try:
        cmd = ["yt-dlp", "--skip-download", "--simulate", "--socket-timeout", "10",
               "-q", "--no-warnings", url]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        return result.returncode != 0
    except Exception:
        return True

def check_dead_links():
    print("[dead-link] Starting dead-link check…")
    tracked = load_tracked()
    report = {}
    for playlist_id, info in tracked.items():
        dead = []
        for t in info.get("tracks", []):
            url = t.get("source_url")
            if not url:
                continue
            if _url_is_dead(url):
                dead.append({
                    "track_id": t.get("id"), "name": t.get("name"),
                    "artist": t.get("artist"), "url": url,
                    "checked_at": datetime.utcnow().isoformat(),
                })
            time.sleep(2)
        if dead:
            report[playlist_id] = dead
    save_dead_links(report)
    total = sum(len(v) for v in report.values())
    print(f"[dead-link] Done — {total} dead link(s) across {len(report)} playlist(s)")

def dead_link_loop():
    time.sleep(300)  # let the app settle after startup before the first pass
    while True:
        try:
            check_dead_links()
        except Exception as e:
            print(f"[dead-link] Error: {e}", file=sys.stderr)
        time.sleep(7 * 24 * 3600)

threading.Thread(target=dead_link_loop, daemon=True).start()

# ─── Duplicate sweep (remote, exact video-id match, auto-delete) ──────────────

def load_duplicate_report():
    try:
        with open(DUPLICATE_REPORT_FILE) as f:
            return json.load(f)
    except Exception:
        return {"last_run": None, "removed": [], "error": None}

def save_duplicate_report(data):
    with open(DUPLICATE_REPORT_FILE, "w") as f:
        json.dump(data, f, indent=2)

_DEDUPE_REMOTE_SCRIPT = r'''
import json, os, re, sys
from mutagen.flac import FLAC

MUSIC = sys.argv[1]
VIDEO_ID_RE = re.compile(r"(?:v=|youtu\.be/)([\w-]{11})")

groups = {}
for root, dirs, files in os.walk(MUSIC):
    for f in files:
        if not f.endswith(".flac"):
            continue
        p = os.path.join(root, f)
        try:
            tags = FLAC(p)
            comment = tags.get("comment", [""])[0]
            m = VIDEO_ID_RE.search(comment)
            if not m:
                continue
            vid = m.group(1)
            groups.setdefault(vid, []).append({"path": p, "size": os.path.getsize(p)})
        except Exception:
            pass

dupes = {vid: files for vid, files in groups.items() if len(files) > 1}
print(json.dumps(dupes))
'''

def _album_folder_name(path):
    return os.path.basename(os.path.dirname(path))

def _is_edition_sibling_pair(path_a, path_b):
    """True when path_a/path_b sit in two different album folders that are
    the same release under Consolidate Editions' own definition (e.g.
    "Lover Of A Ghost" vs "Lover Of A Ghost (Deluxe Version)") — i.e. two
    genuinely different releases that deliberately share a track, not an
    accidental duplicate. Both dedupe sweeps below delete the smaller/
    non-kept file of a matched pair; without this exemption they silently
    undo Consolidate Editions' whole point the very next time they run,
    which is exactly what happened to a real album (2026-08-27) — this
    reuses the same base-name-after-stripping-edition-suffix logic
    Consolidate Editions itself uses to decide what counts as a sibling,
    defined further down as _edition_base_name (forward reference — fine
    at call time, both are top-level functions in the same module)."""
    folder_a, folder_b = _album_folder_name(path_a), _album_folder_name(path_b)
    if folder_a == folder_b:
        return False  # same album folder — an ordinary duplicate, not this case
    base_a, base_b = _edition_base_name(folder_a), _edition_base_name(folder_b)
    if base_a and base_a.lower() == base_b.lower():
        return True
    # A single next to the full album Consolidate Editions copied its song
    # into (#13): one of the two folders is named after the song itself.
    # Files are named "Artist - Title.ext", so the title is after the first " - ".
    stem = os.path.splitext(os.path.basename(path_a))[0]
    title = _single_title_key(stem.split(" - ", 1)[1]) if " - " in stem else ""
    return bool(title) and title in (_single_album_key(folder_a), _single_album_key(folder_b))

def scan_and_dedupe_remote(ssh_cfg, nd_cfg):
    """Find files sharing the same source YouTube video ID (from the comment tag)
    and delete all but the largest. File deletion only — never touches the
    Navidrome sqlite DB directly; a scan afterward lets Navidrome's own scanner
    reconcile its index."""
    if not ssh_cfg:
        report = {"last_run": datetime.utcnow().isoformat(), "removed": [], "error": "SSH not configured"}
        save_duplicate_report(report)
        return report

    cmd = ["ssh", "-i", "/root/.ssh/id_rsa", "-p", str(ssh_cfg["port"]),
           "-o", "StrictHostKeyChecking=no", "-o", "BatchMode=yes",
           f"{ssh_cfg['user']}@{ssh_cfg['host']}",
           f"{_remote_python(ssh_cfg)} -c {shlex.quote(_DEDUPE_REMOTE_SCRIPT)} {shlex.quote(ssh_cfg['music_path'])}"]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=REMOTE_SCAN_TIMEOUT)
        if result.returncode != 0:
            report = {"last_run": datetime.utcnow().isoformat(), "removed": [], "error": result.stderr[-300:]}
            save_duplicate_report(report)
            return report
        groups = json.loads(result.stdout.strip() or "{}")
    except Exception as e:
        report = {"last_run": datetime.utcnow().isoformat(), "removed": [], "error": str(e)}
        save_duplicate_report(report)
        return report

    removed = []
    for vid, files in groups.items():
        files.sort(key=lambda f: f["size"], reverse=True)
        keep = files[0]
        for f in files[1:]:
            if _is_edition_sibling_pair(keep["path"], f["path"]):
                continue  # deliberately duplicated across sibling editions — leave both
            rm_cmd = ["ssh", "-i", "/root/.ssh/id_rsa", "-p", str(ssh_cfg["port"]),
                      "-o", "StrictHostKeyChecking=no", "-o", "BatchMode=yes",
                      f"{ssh_cfg['user']}@{ssh_cfg['host']}",
                      f"rm -f -- {repr(f['path'])}"]
            rm_result = subprocess.run(rm_cmd, capture_output=True, text=True, timeout=15)
            if rm_result.returncode == 0:
                removed.append({"path": f["path"], "size": f["size"], "video_id": vid})

    if removed and nd_cfg:
        # A full scan alone isn't enough here — this Navidrome only ever
        # flags a vanished file's row as missing=1, it doesn't delete it
        # (that's why /cleanup/delete above resorts to a direct SQL DELETE
        # too). Reuse that same proven approach: find every row whose file
        # is actually gone and delete the row outright, which is what
        # actually clears the "husk" left behind by the rm above.
        try:
            prune_orphaned_navidrome_entries(ssh_cfg, nd_cfg)
        except Exception as e:
            print(f"[dedupe] Orphan prune after delete failed: {e}", file=sys.stderr)

    report = {"last_run": datetime.utcnow().isoformat(), "removed": removed, "error": None}
    save_duplicate_report(report)
    print(f"[dedupe] Removed {len(removed)} duplicate file(s)")
    return report

def duplicate_scan_loop():
    time.sleep(3600)  # offset from dead_link_loop's initial delay
    while True:
        try:
            scan_and_dedupe_remote(load_ssh_config(), load_nd_config())
        except Exception as e:
            print(f"[dedupe] Error: {e}", file=sys.stderr)
        time.sleep(7 * 24 * 3600)

threading.Thread(target=duplicate_scan_loop, daemon=True).start()

# ─── Title/artist duplicate sweep (nightly, part of the 3am auto-sync) ────────
# The dedupe above only catches files that share the exact same *source
# video* (via the embedded comment tag) — it can't see two files of the
# same song that came from two different YouTube uploads (e.g. one synced
# normally through a playlist, one requested through Jamidrome from a
# different video of the same track). This sweep instead reads every
# file's own TITLE/ARTIST tags, groups by normalized title, and within
# each group clusters by fuzzy artist similarity — catching duplicates
# regardless of which video they were sourced from.

def load_title_duplicate_report():
    try:
        with open(TITLE_DUPLICATE_REPORT_FILE) as f:
            data = json.load(f)
            data.setdefault("history", [])
            return data
    except Exception:
        return {"last_run": None, "removed": [], "error": None, "history": []}

def save_title_duplicate_report(data):
    with open(TITLE_DUPLICATE_REPORT_FILE, "w") as f:
        json.dump(data, f, indent=2)

def _artist_somewhat_matches(a, b, threshold=0.85):
    """Deliberately strict — this gates an *unattended* nightly delete, so a
    false positive here means silently losing a real, distinct song. A raw
    substring check (dropped from an earlier version) let short/generic
    artist names match all sorts of unrelated collaborators; this now only
    accepts a whole-word match (every word of the shorter name appears as a
    whole word in the longer one) or a high overall similarity ratio."""
    a_n = re.sub(r"[^\w\s]", " ", (a or "").lower()).strip()
    b_n = re.sub(r"[^\w\s]", " ", (b or "").lower()).strip()
    a_n = re.sub(r"\s+", " ", a_n)
    b_n = re.sub(r"\s+", " ", b_n)
    if not a_n or not b_n:
        return False
    if a_n == b_n:
        return True
    a_words, b_words = set(a_n.split()), set(b_n.split())
    shorter, longer = (a_words, b_words) if len(a_words) <= len(b_words) else (b_words, a_words)
    if shorter and shorter.issubset(longer):
        return True
    return difflib.SequenceMatcher(None, a_n, b_n).ratio() >= threshold

def _duration_somewhat_matches(a, b, tolerance_sec=12, tolerance_pct=0.1):
    """Extra corroborating signal for the title/artist dedupe sweep — two
    files can share a normalized title and a plausible artist match while
    still being genuinely different recordings (a short intro/reprise with
    the same name as the full track, a different edit, etc.). Missing
    duration data (0 or absent, e.g. an old scan before this field existed)
    never blocks a match on its own — it just means duration adds nothing
    for that pair."""
    if not a or not b:
        return True
    diff = abs(a - b)
    return diff <= tolerance_sec or diff <= max(a, b) * tolerance_pct

_TITLE_DEDUPE_SCAN_SCRIPT = r'''
import json, os, sys
import mutagen
from mutagen.flac import FLAC
from mutagen.id3 import ID3, error as ID3Error

MUSIC = sys.argv[1]
out = []
for root, dirs, files in os.walk(MUSIC):
    for f in files:
        p = os.path.join(root, f)
        try:
            if f.endswith(".flac"):
                tags = FLAC(p)
                title = (tags.get("title") or [""])[0]
                artist = (tags.get("artist") or [""])[0]
            elif f.endswith(".mp3"):
                tags = ID3(p)
                title = str(tags.get("TIT2", ""))
                artist = str(tags.get("TPE1", ""))
            else:
                continue
            size = os.path.getsize(p)
            try:
                duration = mutagen.File(p).info.length
            except Exception:
                duration = 0
        except Exception:
            continue
        if title and artist:
            out.append({"path": p, "title": title, "artist": artist, "size": size, "duration": duration})
print(json.dumps(out))
'''

def scan_and_dedupe_by_title(ssh_cfg, nd_cfg):
    """Removes the smaller file(s) from each title+artist(+duration)
    duplicate cluster found across the whole library, then adds each
    removed track's own artist/title to the permanent ignore list — same
    as a user manually marking it ignored — so a future playlist sync or
    jam request doesn't just re-download the very duplicate just removed.

    2026-08-22: after this ran unattended for a couple of nights, a
    library audit found real, distinct songs among the removed tracks
    (the artist-match threshold was too loose) *and* every one of those
    deletions left an orphaned Navidrome entry behind (a "husk" — a
    library row pointing at a file that no longer exists), because the
    scan triggered after deleting was a regular scan rather than a full
    one — and it turns out even a full scan only flags a vanished file's
    row as missing=1 here rather than deleting it. Both are fixed below:
    the artist match is stricter and now corroborated by duration, and
    the post-delete cleanup directly prunes the now-orphaned row(s)
    instead of counting on any scan to do it."""
    prior = load_title_duplicate_report()
    history = prior.get("history", [])

    if not ssh_cfg:
        report = {"last_run": datetime.utcnow().isoformat(), "removed": [], "error": "SSH not configured", "history": history}
        save_title_duplicate_report(report)
        return report

    cmd = ["ssh", "-i", "/root/.ssh/id_rsa", "-p", str(ssh_cfg["port"]),
           "-o", "StrictHostKeyChecking=no", "-o", "BatchMode=yes",
           f"{ssh_cfg['user']}@{ssh_cfg['host']}",
           f"{_remote_python(ssh_cfg)} -c {shlex.quote(_TITLE_DEDUPE_SCAN_SCRIPT)} {shlex.quote(ssh_cfg['music_path'])}"]
    try:
        result = _run_remote_scan(cmd, timeout=REMOTE_SCAN_TIMEOUT)
        if result.returncode != 0:
            report = {"last_run": datetime.utcnow().isoformat(), "removed": [], "error": result.stderr[-300:], "history": history}
            save_title_duplicate_report(report)
            return report
        files = json.loads(result.stdout.strip() or "[]")
    except Exception as e:
        report = {"last_run": datetime.utcnow().isoformat(), "removed": [], "error": str(e), "history": history}
        save_title_duplicate_report(report)
        return report

    by_title = {}
    for f in files:
        key = _normalize_title(f["title"])
        if key:
            by_title.setdefault(key, []).append(f)

    # Build the full removal plan before touching anything — this runs
    # unattended every night with no human review, so a safety cap on how
    # much a single run can ever remove matters more here than in a
    # manually-triggered sweep. A few dozen is a perfectly normal first-run
    # backlog (two download tools writing into the same library will
    # accumulate some overlap); anything far beyond that in one night is
    # more likely a bug than a real duplicate wave, and should stop for a
    # human to look rather than silently mass-delete.
    plan = []
    for group in by_title.values():
        if len(group) < 2:
            continue
        # Cluster within this title group by fuzzy artist match *and*
        # duration — same title with a different artist, or a
        # suspiciously different length, is never merged. Same title +
        # plausible artist alone isn't enough; two of the three
        # (title/artist/duration) agreeing loosely is how the last round
        # of this let real, distinct songs get merged and deleted.
        clusters = []
        for f in group:
            for cluster in clusters:
                anchor = cluster[0]
                if (_artist_somewhat_matches(f["artist"], anchor["artist"]) and
                        _duration_somewhat_matches(f.get("duration", 0), anchor.get("duration", 0))):
                    cluster.append(f)
                    break
            else:
                clusters.append([f])

        for cluster in clusters:
            if len(cluster) < 2:
                continue
            cluster.sort(key=lambda x: x["size"], reverse=True)
            keep, dupes = cluster[0], cluster[1:]
            for d in dupes:
                if _is_edition_sibling_pair(keep["path"], d["path"]):
                    continue  # deliberately duplicated across sibling editions — leave both
                plan.append((keep, d))

    if len(plan) > MAX_TITLE_DEDUPE_PER_RUN:
        report = {"last_run": datetime.utcnow().isoformat(), "removed": [],
                   "error": f"Safety cap hit: {len(plan)} would be removed in one run "
                            f"(max {MAX_TITLE_DEDUPE_PER_RUN}) — skipped entirely for a human to check first.",
                   "history": history}
        save_title_duplicate_report(report)
        print(f"[title-dedupe] {report['error']}", file=sys.stderr)
        return report

    removed = []
    for keep, d in plan:
        rm_cmd = ["ssh", "-i", "/root/.ssh/id_rsa", "-p", str(ssh_cfg["port"]),
                  "-o", "StrictHostKeyChecking=no", "-o", "BatchMode=yes",
                  f"{ssh_cfg['user']}@{ssh_cfg['host']}",
                  f"rm -f -- {shlex.quote(d['path'])}"]
        rm_result = subprocess.run(rm_cmd, capture_output=True, text=True, timeout=15)
        if rm_result.returncode != 0:
            continue
        entry = {"path": d["path"], "size": d["size"], "title": d["title"],
                 "artist": d["artist"], "kept": keep["path"], "removed_at": datetime.utcnow().isoformat()}
        removed.append(entry)
        history.append(entry)
        key = track_ignore_key(d["artist"], d["title"])
        ignored = load_ignored_tracks()
        ignored[key] = {"artist": d["artist"], "title": d["title"],
                         "added_at": datetime.utcnow().isoformat(),
                         "reason": f"Auto-removed as a duplicate of {keep['path']}"}
        save_ignored_tracks(ignored)

    if removed and nd_cfg:
        # A full scan alone doesn't do it — this Navidrome only flags a
        # vanished file's row as missing=1 rather than deleting it (same
        # reason /cleanup/delete above resorts to a direct SQL DELETE).
        # Reuse that proven approach: find every row whose file is
        # actually gone and delete the row outright.
        try:
            prune_orphaned_navidrome_entries(ssh_cfg, nd_cfg)
        except Exception as e:
            print(f"[title-dedupe] Orphan prune after delete failed: {e}", file=sys.stderr)

    report = {"last_run": datetime.utcnow().isoformat(), "removed": removed, "error": None, "history": history}
    save_title_duplicate_report(report)
    print(f"[title-dedupe] Removed {len(removed)} duplicate(s) by title/artist/duration match, added to ignore list")
    return report

# ─── Genre relabeling (retag existing library in place) ────────────────────
# Runs entirely on the Navidrome host over SSH, the same way the dedupe sweep
# above does — no file is ever transferred, moved, or re-downloaded. Only the
# GENRE/TCON tag of files that need it gets rewritten in place; everything
# else about the library (paths, playlists, other tags, the audio itself)
# is untouched.

_GENRE_SCAN_REMOTE_SCRIPT = r'''
import json, os, sys
from mutagen.flac import FLAC
from mutagen.id3 import ID3, error as ID3Error

MUSIC = sys.argv[1]
out = []
for root, dirs, files in os.walk(MUSIC):
    for f in files:
        p = os.path.join(root, f)
        try:
            if f.endswith(".flac"):
                tags = FLAC(p)
                artist = (tags.get("artist") or [""])[0]
                genre = (tags.get("genre") or [""])[0]
            elif f.endswith(".mp3"):
                tags = ID3(p)
                artist = str(tags.get("TPE1", ""))
                genre = str(tags.get("TCON", ""))
            else:
                continue
        except Exception:
            continue
        out.append({"path": p, "artist": artist, "genre": genre})
print(json.dumps(out))
'''

_GENRE_APPLY_REMOTE_SCRIPT = r'''
import json, sys
from mutagen.flac import FLAC
from mutagen.id3 import ID3, TCON, error as ID3Error

updates = json.load(sys.stdin)
updated, failed = 0, []
for item in updates:
    p, genre = item["path"], item["genre"]
    try:
        if p.endswith(".flac"):
            tags = FLAC(p)
            if genre:
                tags["genre"] = [genre]
            elif "genre" in tags:
                del tags["genre"]
            tags.save()
        elif p.endswith(".mp3"):
            try:
                tags = ID3(p)
            except ID3Error:
                tags = ID3()
            if genre:
                tags["TCON"] = TCON(encoding=3, text=genre)
            elif "TCON" in tags:
                del tags["TCON"]
            tags.save(p)
        else:
            continue
        updated += 1
    except Exception:
        failed.append(p)
print(json.dumps({"updated": updated, "failed": failed}))
'''

def _ssh_cmd(ssh_cfg, remote_command):
    return ["ssh", "-i", "/root/.ssh/id_rsa", "-p", str(ssh_cfg["port"]),
            "-o", "StrictHostKeyChecking=no", "-o", "BatchMode=yes",
            f"{ssh_cfg['user']}@{ssh_cfg['host']}", remote_command]

# The remote scripts below import mutagen on the Navidrome host. Instead of asking
# everyone to install it there (newer Debian/Ubuntu also block a plain `pip install`),
# the backend copies its own mutagen - pure Python - to ~/.cache/spotidrome/py on the
# host, once per mutagen version, and runs the scripts with that on PYTHONPATH.
_REMOTE_PY_DIR = ".cache/spotidrome/py"
_REMOTE_MUTAGEN_RETRY_SEC = 600
_remote_mutagen_state = {}   # (user, host, port) -> True, or the time of the last failed copy
_remote_mutagen_lock = threading.Lock()

def _ensure_remote_mutagen(ssh_cfg):
    import mutagen
    version = mutagen.version_string
    marker = f'"$HOME/{_REMOTE_PY_DIR}/mutagen/.spotidrome-version"'
    r = subprocess.run(_ssh_cmd(ssh_cfg, f"cat {marker} 2>/dev/null"),
                       capture_output=True, text=True, timeout=30)
    if r.returncode == 0 and r.stdout.strip() == version:
        return True
    site = os.path.dirname(os.path.dirname(mutagen.__file__))
    pack = subprocess.Popen(["tar", "-C", site, "--exclude=__pycache__", "-cf", "-", "mutagen"],
                            stdout=subprocess.PIPE)
    unpack = (f'rm -rf "$HOME/{_REMOTE_PY_DIR}/mutagen" && mkdir -p "$HOME/{_REMOTE_PY_DIR}" && '
              f'tar -C "$HOME/{_REMOTE_PY_DIR}" -xf - && echo {shlex.quote(version)} > {marker}')
    try:
        r = subprocess.run(_ssh_cmd(ssh_cfg, unpack), stdin=pack.stdout,
                           capture_output=True, text=True, timeout=120)
    finally:
        pack.stdout.close()
        pack.wait()
    if r.returncode != 0:
        print(f"[remote-python] copying mutagen {version} to the Navidrome host failed: "
              f"{r.stderr[-300:]}", file=sys.stderr)
        return False
    print(f"[remote-python] copied mutagen {version} to ~/{_REMOTE_PY_DIR} on the Navidrome host",
          file=sys.stderr)
    return True

def _remote_python(ssh_cfg):
    """The python3 command for the remote scripts, with our mutagen on its path. Falls back to
    the host's plain python3 (and its own mutagen, if any) when the copy can't be made."""
    key = (ssh_cfg["user"], ssh_cfg["host"], str(ssh_cfg["port"]))
    with _remote_mutagen_lock:
        state = _remote_mutagen_state.get(key)
        if state is not True and (state is None or time.time() - state > _REMOTE_MUTAGEN_RETRY_SEC):
            try:
                ok = _ensure_remote_mutagen(ssh_cfg)
            except Exception as e:
                print(f"[remote-python] mutagen copy error: {e}", file=sys.stderr)
                ok = False
            _remote_mutagen_state[key] = True if ok else time.time()
        ready = _remote_mutagen_state[key] is True
    return f'env PYTHONPATH="$HOME/{_REMOTE_PY_DIR}" python3' if ready else "python3"

# Limit for the remote scripts that walk the whole music library (tag scans,
# dedupe, track numbers...). Their run time grows with the library and with the
# storage (a NAS share is far slower than a local disk), so a fixed few minutes
# failed on big libraries. Override with REMOTE_SCAN_TIMEOUT (seconds) in .env.
REMOTE_SCAN_TIMEOUT = int(os.environ.get("REMOTE_SCAN_TIMEOUT") or 3600)


def _scan_error(e):
    """A readable reason for a failed library scan: a timeout otherwise shows the
    whole multi-line remote script in the job log."""
    if isinstance(e, subprocess.TimeoutExpired):
        return (f"the scan took longer than {REMOTE_SCAN_TIMEOUT // 60} min. For a big or slow "
                f"library (e.g. on a NAS), raise REMOTE_SCAN_TIMEOUT (seconds) in .env")
    return str(e)


def _run_remote_scan(cmd, timeout=180, retries=1, retry_delay=5, **run_kwargs):
    """subprocess.run() wrapper for the remote "python3 -c <scan script>"
    SSH calls (genre scan, title-dedupe scan, orphan scan, verify scan) —
    retries once on failure before giving up. Added after a one-off, never
    reproduced 'ModuleNotFoundError: No module named mutagen' failure on
    the Navidrome host — nothing on that host's package/apt/dpkg logs showed any actual
    change around the failure time, so the working theory is a transient
    hiccup (a small host swapping under load) rather than a real, lasting
    environment break. A single retry costs nothing when the scan already
    succeeds, and turns a one-off blip into a non-event instead of a
    failed job someone has to notice and manually re-run."""
    last_result = None
    for attempt in range(retries + 1):
        last_result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **run_kwargs)
        if last_result.returncode == 0:
            return last_result
        if attempt < retries:
            print(f"[remote-scan] attempt {attempt + 1} failed (rc={last_result.returncode}), "
                  f"retrying in {retry_delay}s: {last_result.stderr[-300:]}", file=sys.stderr)
            time.sleep(retry_delay)
    return last_result

# ─── Orphaned Navidrome entries ("husks") ──────────────────────────────────
# A file deleted straight off disk (by either dedupe sweep above, or by hand)
# leaves Navidrome's own database row behind unless a *full* scan runs
# afterward — both sweeps now do that going forward, but this cleans up
# whatever was already left behind by a run from before that fix, or by
# anything else that ever removed a file without triggering one.
_ORPHAN_SCAN_REMOTE_SCRIPT = r'''
import sys
music = sys.argv[1]
for line in sys.stdin:
    line = line.rstrip("\n")
    if not line:
        continue
    id_, path = line.split("\x01", 1)
    full = path if path.startswith("/") else f"{music}/{path}"
    import os
    if not os.path.isfile(full):
        print(id_)
'''

def _nd_real_paths(ssh_cfg, ids=None):
    """{media_file id: the file's full path on the SSH host}. Since Navidrome 0.58
    a path is relative to its own library's folder, and SpotiDrome's Discover
    library isn't under SSH_MUSIC_PATH: reading every path as relative to
    SSH_MUSIC_PATH made the orphan prune (Fix Broken Entries, and the start of
    Consolidate Editions) delete every Discover song from Navidrome's database,
    which emptied Discover Weekly (#11). The main library keeps SSH_MUSIC_PATH,
    also when Navidrome runs in a container and sees it under another name.
    Read through Navidrome's own API, not with sqlite3 on navidrome.db: even a
    read-only second process on the database (WAL mode: readers write to the
    -shm file too) corrupted it every night when it lives on a NAS (#12)."""
    nd_cfg = load_nd_config()
    if not nd_cfg:
        raise RuntimeError("Navidrome isn't set up")
    try:
        libraries = _nd_native("GET", "library", nd_cfg) or []
    except http.HTTPError as e:
        # Only "no such API" (before 0.58: one library) may fall back. Any other
        # failure has to stop here: without the Discover library's folder its
        # songs would look missing, and the prune would delete them (#11).
        if e.response is None or e.response.status_code != 404:
            raise
        libraries = []
    roots = {str(l["id"]): (l.get("name"), (l.get("path") or "").rstrip("/")) for l in libraries}
    songs = []
    if ids is not None:
        ids = list(ids)
        for i in range(0, len(ids), 100):
            batch = ids[i:i + 100]
            songs += _nd_native("GET", "song", nd_cfg,
                                params=[("id", x) for x in batch] + [("_start", 0), ("_end", len(batch))]) or []
    else:
        start = 0
        while True:
            page = _nd_native("GET", "song", nd_cfg, params={"_start": start, "_end": start + 500}) or []
            songs += page
            if len(page) < 500:
                break
            start += 500
    files = [(s["id"], str(s.get("libraryId", "")), s.get("path") or "") for s in songs if s.get("id")]
    host_roots = {}
    for lib_id, (name, nd_path) in roots.items():
        if name == DISCOVER_LIBRARY_NAME:
            host, discover_nd = discover_paths()
            if nd_path == discover_nd.rstrip("/"):
                host_roots[lib_id] = host.rstrip("/")
    music = ssh_cfg["music_path"].rstrip("/")
    return {id_: path if path.startswith("/") else f"{host_roots.get(lib_id, music)}/{path}"
            for id_, lib_id, path in files}

def _nd_main_library(nd_cfg):
    """search3 arguments that keep a whole-library listing to the main library
    once SpotiDrome's Discover library exists (its songs aren't the user's yet)."""
    try:
        folders = nd_subsonic("getMusicFolders", cfg=nd_cfg).get("musicFolders", {}).get("musicFolder", [])
    except Exception:
        return {}
    if not any(f.get("name") == DISCOVER_LIBRARY_NAME for f in folders):
        return {}
    main = next((f for f in folders if f.get("name") != DISCOVER_LIBRARY_NAME), None)
    return {"musicFolderId": main["id"]} if main else {}

def find_orphaned_navidrome_entries(ssh_cfg):
    """Returns [{'id':..., 'path':...}] for every media_file row whose file
    no longer exists on disk. Read-only — deletes nothing."""
    rows = _nd_real_paths(ssh_cfg)
    # Full paths, so the remote script's SSH_MUSIC_PATH fallback isn't used.
    listing = "".join(f"{id_}\x01{path}\n" for id_, path in rows.items())
    filter_cmd = _ssh_cmd(ssh_cfg,
        f"{_remote_python(ssh_cfg)} -c {shlex.quote(_ORPHAN_SCAN_REMOTE_SCRIPT)} {shlex.quote(ssh_cfg['music_path'])}")
    result = subprocess.run(filter_cmd, input=listing, capture_output=True, text=True, timeout=REMOTE_SCAN_TIMEOUT)
    if result.returncode != 0:
        raise RuntimeError(result.stderr[-300:] or "orphan filter failed")
    missing_ids = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    return [{"id": i, "path": rows.get(i, "")} for i in missing_ids]

def _nd_delete_missing(nd_cfg, ids=None, paths=None, scan=True):
    """Removes the rows of files that are gone from disk through Navidrome's own
    API (DELETE /api/missing, Navidrome 0.55+) instead of writing to
    navidrome.db with the host's sqlite3 while Navidrome runs. Those direct
    writes corrupted the database every night for a user whose Navidrome data
    lives on a NAS (a second process writing the same SQLite file next to
    Navidrome, with a different SQLite build), and they broke scans here before
    (the album datetime index, see prune_orphaned_navidrome_entries).
    A full scan first marks the vanished files missing; then only the given ids
    (or files whose path ends with one of the given paths) are removed, or every
    missing file when neither is given. Returns how many were removed."""
    if scan:
        ok, _msg = nd_trigger_scan(nd_cfg, full=True)
        if ok:
            nd_wait_for_scan(nd_cfg, timeout=300)
    missing, start = [], 0
    while True:
        page = _nd_native("GET", "missing", nd_cfg, params={"_start": start, "_end": start + 500}) or []
        missing += page
        if len(page) < 500:
            break
        start += 500
    wanted_ids = set(ids) if ids is not None else None
    wanted_paths = [p.rstrip("/") for p in paths] if paths is not None else None
    def wanted(m):
        if wanted_ids is None and wanted_paths is None:
            return True
        if wanted_ids is not None and m.get("id") in wanted_ids:
            return True
        rel = (m.get("path") or "").lstrip("/")
        return bool(wanted_paths and rel and any(p == rel or p.endswith("/" + rel) for p in wanted_paths))
    gone = [m["id"] for m in missing if m.get("id") and wanted(m)]
    for i in range(0, len(gone), 100):
        _nd_native("DELETE", "missing", nd_cfg, params=[("id", g) for g in gone[i:i + 100]])
    return len(gone)

def prune_orphaned_navidrome_entries(ssh_cfg, nd_cfg):
    orphans = find_orphaned_navidrome_entries(ssh_cfg)
    pruned_files = 0
    file_error = None
    if orphans and nd_cfg:
        try:
            pruned_files = _nd_delete_missing(nd_cfg, ids=[o["id"] for o in orphans])
        except Exception as e:
            file_error = f"Navidrome couldn't remove the missing files: {e}"

    # Albums left without songs are purged by Navidrome itself during its scan
    # (0.61, verified on a throwaway library), so nothing is done to them here.
    # They used to be counted with the host's sqlite3 CLI before and after that
    # scan; even that read-only second process on navidrome.db is unsafe (#12),
    # and a direct `DELETE FROM album` once broke every scan for a month: the
    # CLI's SQLite rounds datetime() index keys differently from Navidrome's.
    pruned_albums, album_error = 0, None
    if pruned_files and nd_cfg:
        ok, _msg = nd_trigger_scan(nd_cfg, full=True)
        if ok:
            nd_wait_for_scan(nd_cfg, timeout=300)

    return {"pruned": pruned_files, "entries": orphans, "pruned_albums": pruned_albums,
            "error": file_error or album_error}

def _navidrome_has_close_match(title, artist, nd_cfg):
    """True if Navidrome already has a song that's plausibly this same
    title+artist, under whatever tags it actually has (which can differ
    from the exact string being searched for — that's precisely how the
    title/artist dedupe sweep above found it as a "duplicate" in the
    first place). Used by the dedupe-undo recovery below so it doesn't
    just re-download a fresh copy of something that already has a
    surviving copy under slightly different tags."""
    queries = {_normalize_title(title), f"{primary_artist(artist)} {title}", title}
    seen_ids, candidates = set(), []
    for q in queries:
        if not q.strip():
            continue
        try:
            data = nd_subsonic("search3", cfg=nd_cfg, query=q, songCount=25, albumCount=0, artistCount=0)
        except Exception:
            continue
        for s in data.get("searchResult3", {}).get("song", []):
            if s.get("id") not in seen_ids:
                seen_ids.add(s.get("id"))
                candidates.append(s)
    for s in candidates:
        if _title_ok(s.get("title", ""), title) and _artist_ok([s.get("artist", "")], artist):
            return True
    return False

def genre_relabel_worker(job_id):
    with job_lock:
        jobs[job_id]["status"] = "running"

    ssh_cfg = load_ssh_config()
    nd_cfg = load_nd_config()
    if not ssh_cfg:
        with job_lock:
            jobs[job_id]["log"].append("✗ SSH not configured")
            jobs[job_id]["status"] = "done"
        return
    try:
        sp, _ = get_sp()
    except Exception:
        sp = None
    if not sp:
        with job_lock:
            jobs[job_id]["log"].append("✗ Spotify not authenticated — can't look up genres")
            jobs[job_id]["status"] = "done"
        return

    with job_lock:
        jobs[job_id]["current_track"] = "Scanning library on the Navidrome host…"
    scan_cmd = _ssh_cmd(ssh_cfg, f"{_remote_python(ssh_cfg)} -c {shlex.quote(_GENRE_SCAN_REMOTE_SCRIPT)} "
                                  f"{shlex.quote(ssh_cfg['music_path'])}")
    try:
        result = _run_remote_scan(scan_cmd, timeout=REMOTE_SCAN_TIMEOUT)
        if result.returncode != 0:
            raise ValueError(result.stderr[-500:])
        files = json.loads(result.stdout.strip() or "[]")
    except Exception as e:
        with job_lock:
            jobs[job_id]["log"].append(f"✗ Failed to scan library: {_scan_error(e)}")
            jobs[job_id]["status"] = "done"
        return

    with job_lock:
        jobs[job_id]["total"] = len(files)
        jobs[job_id]["log"].append(f"ℹ Scanned {len(files)} file(s) on the Navidrome host")

    # Group by artist — each unique artist only hits the Spotify lookup once
    # regardless of how many of their tracks are in the library.
    by_artist = {}
    for f in files:
        by_artist.setdefault(f["artist"], []).append(f)

    updates, processed, already_correct, no_genre_found, cleared_junk = [], 0, 0, 0, 0
    for artist, group in by_artist.items():
        with job_lock:
            if jobs[job_id].get("cancel_requested"):
                jobs[job_id]["log"].append(f"🛑 Cancelled ({processed}/{len(files)} scanned)")
                jobs[job_id]["status"] = "done"
                jobs[job_id]["current_track"] = None
                save_jobs()
                return
        processed += len(group)
        with job_lock:
            jobs[job_id]["current"] = processed
            jobs[job_id]["current_track"] = f"Looking up genre for {artist or '(unknown artist)'}…"
            skip = jobs[job_id].get("skip_current", False)
            if skip:
                jobs[job_id]["skip_current"] = False
        if skip:
            with job_lock:
                jobs[job_id]["log"].append(f"⏭ Skipped: {artist or '(unknown artist)'}")
            continue

        new_genre = lookup_genre(artist)
        if not new_genre:
            # No real genre to set, but still worth a pass: yt-dlp's own
            # auto-embedded metadata writes YouTube's raw video *category*
            # ("Music", "People & Blogs", "Gaming"...) straight into the
            # genre tag at download time, and that's never actually a
            # music genre — clear it on sight even with nothing to
            # replace it with, rather than leaving it looking like a real
            # (wrong) answer forever just because nothing better turned up.
            for f in group:
                if (f.get("genre") or "").strip().lower() in YT_VIDEO_CATEGORIES:
                    updates.append({"path": f["path"], "genre": ""})
                    cleared_junk += 1
            no_genre_found += len(group) - sum(1 for f in group if (f.get("genre") or "").strip().lower() in YT_VIDEO_CATEGORIES)
            continue
        for f in group:
            if (f.get("genre") or "").strip().lower() == new_genre.lower():
                already_correct += 1
                continue
            updates.append({"path": f["path"], "genre": new_genre})

    with job_lock:
        jobs[job_id]["log"].append(
            f"ℹ {len(updates)} file(s) need a genre update ({cleared_junk} just clearing a YouTube "
            f"category that was never a real genre), {already_correct} already correct, "
            f"{no_genre_found} had no genre match on Spotify or YouTube")

    applied, failed = 0, 0
    if updates:
        with job_lock:
            jobs[job_id]["current_track"] = f"Writing {len(updates)} genre tag(s) on the Navidrome host…"
        BATCH = 200
        for i in range(0, len(updates), BATCH):
            with job_lock:
                if jobs[job_id].get("cancel_requested"):
                    jobs[job_id]["log"].append(f"🛑 Cancelled ({applied}/{len(updates)} tag(s) written)")
                    jobs[job_id]["status"] = "done"
                    jobs[job_id]["current_track"] = None
                    save_jobs()
                    return
            batch = updates[i:i + BATCH]
            apply_cmd = _ssh_cmd(ssh_cfg, f"{_remote_python(ssh_cfg)} -c {shlex.quote(_GENRE_APPLY_REMOTE_SCRIPT)}")
            try:
                result = subprocess.run(apply_cmd, input=json.dumps(batch),
                                         capture_output=True, text=True, timeout=120)
                if result.returncode != 0:
                    raise ValueError(result.stderr[-500:])
                summary = json.loads(result.stdout.strip() or "{}")
                applied += summary.get("updated", 0)
                failed += len(summary.get("failed", []))
            except Exception as e:
                failed += len(batch)
                with job_lock:
                    jobs[job_id]["log"].append(f"✗ Batch write failed ({len(batch)} file(s)): {e}")
                continue
            with job_lock:
                jobs[job_id]["current"] = min(len(files), i + BATCH)
                jobs[job_id]["downloaded"] = applied
                jobs[job_id]["failed"] = failed
                jobs[job_id]["log"].append(f"🏷 Retagged {applied}/{len(updates)} so far…")

    with job_lock:
        jobs[job_id]["log"].append(f"✅ Done: {applied} genre tag(s) updated, {failed} failed")

    if applied and nd_cfg:
        with job_lock:
            jobs[job_id]["status"] = "scanning"
            jobs[job_id]["current_track"] = "Triggering Navidrome library scan…"
        ok, msg = nd_trigger_scan(nd_cfg)
        with job_lock:
            jobs[job_id]["log"].append(f"🔄 {msg}")
        if ok:
            nd_wait_for_scan(nd_cfg, timeout=300)

    with job_lock:
        jobs[job_id]["current"] = len(files)  # apply-phase batching only tracks len(updates), not the full scan total
        jobs[job_id]["status"] = "done"
        jobs[job_id]["current_track"] = None
        save_jobs()

# ─── Volume normalization (existing library) ───────────────────────────────
# New downloads are already normalized on the way in (see LOUDNORM_FILTER /
# _download_via_yt_dlp), but that does nothing for tracks that were
# downloaded before that existed. This sweeps the whole library and only
# touches files whose measured loudness actually falls outside the target,
# re-encoding those in place while preserving every tag and embedded
# picture exactly as they were.
#
# 2026-08-27: this used to run entirely over SSH on the Navidrome host —
# one Python process per file, doing both the measure and encode ffmpeg
# passes remotely. Very slow in practice, and the reason turned out to be
# the Navidrome host itself: a single-core, low-RAM box, so
# thousands of files' worth of CPU-bound ffmpeg work was always going to run at
# whatever a single core allows, one file after another, no matter how the
# code was written. This container has 2 cores and isn't also trying to
# stay responsive for live streaming at the same time — so the actual
# audio work (both ffmpeg passes) now happens HERE instead, with 2 files
# in flight at once to actually use both cores. Only a small download-then-
# upload trip goes over SSH per file now, not the CPU-bound part.
_LOUDNORM_TARGET_I = float(re.search(r"I=(-?[\d.]+)", LOUDNORM_FILTER).group(1))
_LOUDNORM_TOLERANCE_LU = 1.0  # skip files already within 1 LU of the target
NORMALIZE_TMP_DIR = os.path.join(DOWNLOAD_DIR, "_normalize_tmp")
NORMALIZE_WORKERS = 2  # matches this container's own CPU limit (see docker-compose.yml) —
                       # the Navidrome host has only 1 core, which was the actual bottleneck


# Prefix for the local ffmpeg calls below - this container also serves live
# web/stream requests while up to NORMALIZE_WORKERS of these run, so the
# CPU-bound encode work shouldn't get to starve it. (A `nice` prefix rather
# than preexec_fn=os.nice: preexec_fn can deadlock in a multi-threaded process.)
_NICE = ["nice", "-n", "10"]


# Remembers which files were already checked, by (size, mtime) as the Navidrome host's `find`
# reports them, so a later run skips unchanged files without downloading them again.
NORMALIZE_STATE_FILE = "/root/.ssh/volume_normalize_state.json"


def _load_normalize_state():
    try:
        with open(NORMALIZE_STATE_FILE) as f:
            state = json.load(f)
    except Exception:
        return {}
    # A different target or tolerance means every earlier "within target" verdict is stale.
    if state.get("target_i") != _LOUDNORM_TARGET_I or state.get("tolerance") != _LOUDNORM_TOLERANCE_LU:
        return {}
    return state.get("files", {})


def _save_normalize_state(files):
    tmp = NORMALIZE_STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"target_i": _LOUDNORM_TARGET_I, "tolerance": _LOUDNORM_TOLERANCE_LU, "files": files}, f)
    os.replace(tmp, NORMALIZE_STATE_FILE)


def _measure_integrated_loudness(local_path):
    """Integrated loudness (LUFS) via ffmpeg's ebur128 filter - about 7x faster than a loudnorm
    analysis pass (which also computes true peak by upsampling to 192 kHz) and within 0.1 LU of
    its input_i. Enough to decide whether a file needs normalizing at all; only those get the
    full loudnorm pass. Returns None if it couldn't be measured."""
    cmd = ["ffmpeg", "-nostats", "-i", local_path, "-af", "ebur128=framelog=quiet", "-vn", "-f", "null", "-"]
    r = subprocess.run(_NICE + cmd, capture_output=True, text=True, errors="replace", timeout=180)
    values = re.findall(r"^\s*I:\s*(-?[\d.]+|-inf) LUFS", r.stderr, re.M)
    if not values:
        return None
    try:
        return float(values[-1])
    except ValueError:
        return None


def _measure_loudness(local_path):
    cmd = ["ffmpeg", "-i", local_path, "-af", LOUDNORM_FILTER + ":print_format=json",
           "-vn", "-f", "null", "-"]
    r = subprocess.run(_NICE + cmd, capture_output=True, text=True, errors="replace", timeout=180)
    start = r.stderr.rfind("{")
    end = r.stderr.find("}", start) if start != -1 else -1
    if start == -1 or end == -1:
        return None
    try:
        return json.loads(r.stderr[start:end + 1])
    except Exception:
        return None


def _normalize_one_file_local(ssh_cfg, rel_path, stat=None):
    """Downloads one file, measures it, and — only if it's actually
    outside the target — re-encodes it locally and uploads just the
    result, finishing with the exact same safety properties the old
    remote-only version had: a same-directory temp file on the Navidrome
    side (so the final swap is an atomic same-filesystem rename, not a
    cross-filesystem copy), permissions explicitly copied from the
    original file rather than left at whatever a fresh file defaults to
    (see the ~74%-of-the-library-unplayable incident this app already had
    from getting exactly that wrong), and the original never touched
    unless a full, verified replacement is ready. Returns a result dict
    shaped like {"action": "normalized"|"skipped"|"failed", ...}; "stat" is the
    file's (size, mtime) afterwards, for NORMALIZE_STATE_FILE."""
    remote_path = f"{ssh_cfg['music_path']}/{rel_path}"
    ext = os.path.splitext(rel_path)[1].lower()
    if ext not in (".flac", ".mp3"):
        return {"action": "skipped", "reason": "unsupported format", "rel_path": rel_path}

    os.makedirs(NORMALIZE_TMP_DIR, exist_ok=True)
    local_in = os.path.join(NORMALIZE_TMP_DIR, f"{uuid.uuid4().hex}{ext}")
    local_out = None
    try:
        scp_down = ["scp", "-i", "/root/.ssh/id_rsa", "-P", str(ssh_cfg["port"]),
                    "-o", "StrictHostKeyChecking=no", "-o", "BatchMode=yes",
                    f"{ssh_cfg['user']}@{ssh_cfg['host']}:{remote_path}", local_in]
        r = subprocess.run(scp_down, capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            return {"action": "failed", "reason": f"download failed: {r.stderr[-200:]}", "rel_path": rel_path}

        # Most of the library is already within target, so decide with the fast measurement
        # and only run the slow loudnorm analysis for files that really get re-encoded.
        quick_i = _measure_integrated_loudness(local_in)
        if quick_i is None:
            return {"action": "failed", "reason": "loudness measurement failed", "rel_path": rel_path}
        # ebur128 reports -70 LUFS (its gate) or -inf for silence - nothing to normalize.
        if quick_i <= -69 or abs(quick_i - _LOUDNORM_TARGET_I) <= _LOUDNORM_TOLERANCE_LU:
            return {"action": "skipped", "lufs": quick_i, "rel_path": rel_path, "stat": stat}

        summary = _measure_loudness(local_in)
        if summary is None:
            return {"action": "failed", "reason": "loudness measurement failed", "rel_path": rel_path}
        try:
            input_i = float(summary.get("input_i", "0"))
        except Exception:
            input_i = 0.0
        if input_i == float("-inf") or abs(input_i - _LOUDNORM_TARGET_I) <= _LOUDNORM_TOLERANCE_LU:
            return {"action": "skipped", "lufs": input_i, "rel_path": rel_path, "stat": stat}

        if ext == ".flac":
            orig = FLAC(local_in)
            pictures, vc = orig.pictures, (dict(orig.tags) if orig.tags else {})
            codec_args = ["-c:a", "flac"]
        else:
            try:
                orig_id3 = ID3(local_in)
            except Exception:
                orig_id3 = None
            codec_args = ["-c:a", "libmp3lame", "-q:a", "0"]

        local_out = os.path.join(NORMALIZE_TMP_DIR, f"{uuid.uuid4().hex}_out{ext}")
        # True 2-pass loudnorm — feeds the measurement just taken back into
        # the actual render. The previous remote-only version measured
        # first but then ran a plain single-pass encode that re-measured
        # from scratch internally anyway, discarding the earlier pass
        # entirely; this is a real accuracy improvement that costs nothing
        # extra, since the measurement already happened above regardless.
        render_filter = (
            f"{LOUDNORM_FILTER}:measured_I={summary.get('input_i')}:"
            f"measured_TP={summary.get('input_tp')}:measured_LRA={summary.get('input_lra')}:"
            f"measured_thresh={summary.get('input_thresh')}:"
            f"offset={summary.get('target_offset', 0)}:linear=true"
        )
        cmd = (["ffmpeg", "-y", "-i", local_in, "-af", render_filter, "-map_metadata", "-1", "-vn"]
               + codec_args + [local_out])
        r = subprocess.run(_NICE + cmd, capture_output=True, text=True, errors="replace", timeout=280)
        if r.returncode != 0:
            return {"action": "failed", "reason": r.stderr[-300:], "rel_path": rel_path}

        if ext == ".flac":
            new_tags = FLAC(local_out)
            for k, v in vc.items():
                new_tags[k] = v
            for pic in pictures:
                new_tags.add_picture(pic)
            new_tags.save()
        elif orig_id3 is not None:
            orig_id3.save(local_out)

        remote_tmp = f"{remote_path}.normalizing.tmp"
        scp_up = ["scp", "-i", "/root/.ssh/id_rsa", "-P", str(ssh_cfg["port"]),
                  "-o", "StrictHostKeyChecking=no", "-o", "BatchMode=yes",
                  local_out, f"{ssh_cfg['user']}@{ssh_cfg['host']}:{remote_tmp}"]
        r = subprocess.run(scp_up, capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            return {"action": "failed", "reason": f"upload failed: {r.stderr[-200:]}", "rel_path": rel_path}

        swap_script = ("import os; "
                        f"p={remote_path!r}; t={remote_tmp!r}; "
                        "os.chmod(t, os.stat(p).st_mode); os.replace(t, p); "
                        "st = os.stat(p); print(st.st_size, int(st.st_mtime))")
        swap_cmd = _ssh_cmd(ssh_cfg, f"{_remote_python(ssh_cfg)} -c {shlex.quote(swap_script)}")
        r = subprocess.run(swap_cmd, capture_output=True, text=True, timeout=20)
        if r.returncode != 0:
            subprocess.run(_ssh_cmd(ssh_cfg, f"rm -f -- {shlex.quote(remote_tmp)}"),
                            capture_output=True, timeout=10)
            return {"action": "failed", "reason": f"remote swap failed: {r.stderr[-200:]}", "rel_path": rel_path}

        try:
            size, mtime = r.stdout.split()[-2:]
            new_stat = [int(size), int(mtime)]
        except Exception:
            new_stat = None  # just gets checked again next run
        return {"action": "normalized", "lufs_before": input_i, "rel_path": rel_path, "stat": new_stat}
    except Exception as e:
        return {"action": "failed", "reason": str(e)[:200], "rel_path": rel_path}
    finally:
        for f in (local_in, local_out):
            if f and os.path.exists(f):
                try:
                    os.remove(f)
                except Exception:
                    pass

def volume_normalize_worker(job_id):
    with job_lock:
        jobs[job_id]["status"] = "running"

    ssh_cfg = load_ssh_config()
    nd_cfg = load_nd_config()
    if not ssh_cfg:
        with job_lock:
            jobs[job_id]["log"].append("✗ SSH not configured")
            jobs[job_id]["status"] = "done"
        return

    # Clears out anything left behind by a previous run that crashed or got
    # killed mid-file — normal runs always clean up their own temp files.
    shutil.rmtree(NORMALIZE_TMP_DIR, ignore_errors=True)

    with job_lock:
        jobs[job_id]["current_track"] = "Listing library files on the Navidrome host…"
    list_cmd = _ssh_cmd(ssh_cfg,
        f"find {shlex.quote(ssh_cfg['music_path'])} "
        f"\\( -iname '*.flac' -o -iname '*.mp3' \\) -type f -printf '%s\\t%T@\\t%P\\n'")
    try:
        result = subprocess.run(list_cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            raise ValueError(result.stderr[-500:])
        listing = {}
        for line in result.stdout.splitlines():
            parts = line.split("\t", 2)
            if len(parts) == 3 and parts[2].strip():
                listing[parts[2]] = [int(parts[0]), int(float(parts[1]))]
    except Exception as e:
        with job_lock:
            jobs[job_id]["log"].append(f"✗ Failed to list library: {e}")
            jobs[job_id]["status"] = "done"
        return

    # Unchanged since they were last checked (or normalized): skipped without downloading.
    checked = {p: st for p, st in _load_normalize_state().items() if listing.get(p) == st}
    rel_paths = [p for p in listing if p not in checked]
    unchanged = len(checked)

    with job_lock:
        jobs[job_id]["total"] = len(rel_paths)
        jobs[job_id]["log"].append(
            f"ℹ Found {len(listing)} file(s) on the Navidrome host; {unchanged} unchanged since the "
            f"last check are skipped, {len(rel_paths)} to check")

    normalized = failed = skipped = 0
    completed = 0
    # All tasks submitted up front — ThreadPoolExecutor's own internal queue
    # bounds how many actually run at once (NORMALIZE_WORKERS, matching this
    # container's CPU limit), so there's no need to hand-manage a submission
    # window. "Skip" cancels whatever's still queued (not-yet-started) rather
    # than one specific file — the at-most-NORMALIZE_WORKERS already running
    # just finish naturally; there's no single "current file" to interrupt
    # once several run concurrently.
    with ThreadPoolExecutor(max_workers=NORMALIZE_WORKERS) as executor:
        future_to_path = {executor.submit(_normalize_one_file_local, ssh_cfg, rel_path, listing[rel_path]): rel_path
                           for rel_path in rel_paths}
        for future in as_completed(future_to_path):
            rel_path = future_to_path[future]
            completed += 1

            with job_lock:
                stop = jobs[job_id].get("skip_current", False)
                if stop:
                    jobs[job_id]["skip_current"] = False
            if stop:
                for f in future_to_path:
                    f.cancel()
                with job_lock:
                    jobs[job_id]["log"].append("⏭ Stopping — letting in-progress files finish, cancelling the rest")

            try:
                evt = future.result()
            except Exception as e:
                evt = {"action": "failed", "reason": str(e)[:200]}
            action = evt.get("action")
            if action in ("normalized", "skipped") and evt.get("stat"):
                checked[rel_path] = evt["stat"]
            if completed % 100 == 0:
                try:
                    _save_normalize_state(checked)
                except Exception as e:
                    print(f"[normalize] saving state failed: {e}", file=sys.stderr)

            if action == "normalized":
                normalized += 1
                lb = evt.get("lufs_before")
                lb_str = f"{lb:.1f} LUFS" if isinstance(lb, (int, float)) else "?"
                with job_lock:
                    jobs[job_id]["log"].append(f"🔊 Normalized: {rel_path} ({lb_str} → {_LOUDNORM_TARGET_I:.0f} LUFS)")
            elif action == "skipped":
                skipped += 1
            else:
                failed += 1
                with job_lock:
                    jobs[job_id]["log"].append(f"✗ Failed: {rel_path} — {evt.get('reason', 'unknown error')}")

            with job_lock:
                jobs[job_id]["current"] = completed
                jobs[job_id]["current_track"] = rel_path
                jobs[job_id]["downloaded"] = normalized
                jobs[job_id]["failed"] = failed

    try:
        _save_normalize_state(checked)
    except Exception as e:
        print(f"[normalize] saving state failed: {e}", file=sys.stderr)

    with job_lock:
        jobs[job_id]["log"].append(
            f"✅ Done: {normalized} normalized, {skipped} already within target/skipped, {failed} failed"
            f" ({unchanged} unchanged since the last check)")

    if normalized and nd_cfg:
        with job_lock:
            jobs[job_id]["status"] = "scanning"
            jobs[job_id]["current_track"] = "Triggering Navidrome library scan…"
        ok, msg = nd_trigger_scan(nd_cfg)
        with job_lock:
            jobs[job_id]["log"].append(f"🔄 {msg}")
        if ok:
            nd_wait_for_scan(nd_cfg, timeout=300)

    with job_lock:
        jobs[job_id]["status"] = "done"
        jobs[job_id]["current_track"] = None
        save_jobs()

# ─── Sync health ────────────────────────────────────────────────────────────

def load_sync_health():
    try:
        with open(SYNC_HEALTH_FILE) as f:
            return json.load(f)
    except Exception:
        return {}

def save_sync_health(data):
    with open(SYNC_HEALTH_FILE, "w") as f:
        json.dump(data, f, indent=2)

def record_sync_health(playlist_id, downloaded, failed, total, status=None):
    if not playlist_id:
        return
    if status is None:
        status = "ok" if failed == 0 else ("partial" if downloaded > 0 else "failed")
    data = load_sync_health()
    data[playlist_id] = {
        "last_status": status, "downloaded": downloaded, "failed": failed,
        "total": total, "updated_at": datetime.utcnow().isoformat(),
    }
    save_sync_health(data)

# ─── Routes ───────────────────────────────────────────────────────────────────

@app.route("/auth/callback")
def callback():
    code = request.args.get("code")
    if not code:
        return jsonify({"error": "No code"}), 400
    # Stored for the SpotiDrome user who is logged in in this browser.
    spotify_oauth(current_user()).get_access_token(code, check_cache=False)
    return jsonify({"status": "ok"})

@app.route("/auth/status")
def auth_status():
    user = current_user()
    sp, url = get_sp(user=user)
    if sp:
        try:
            me = sp.me()
        except spotipy.SpotifyException as e:
            # Development-mode apps only work for accounts the app's owner added
            # under User Management in the Spotify dashboard.
            msg = str(e.msg or e)
            if e.http_status == 403:
                msg = ("Spotify refused this account. The SpotiDrome admin has to add your Spotify "
                       "e-mail address to the Spotify app (Developer Dashboard > User Management) first.")
            return jsonify({"authenticated": False, "error": msg,
                            "auth_url": spotify_oauth(user).get_authorize_url()})
        return jsonify({"authenticated": True, "user": me["display_name"],
                        "image": me["images"][0]["url"] if me.get("images") else None})
    return jsonify({"authenticated": False, "auth_url": url})

@app.route("/auth/disconnect", methods=["POST"])
def auth_disconnect():
    """Forget this user's Spotify login (to connect another account)."""
    user = current_user()
    if is_default_user(user):
        return jsonify({"error": "SpotiDrome's own Spotify login can't be disconnected here"}), 400
    try:
        os.remove(spotify_oauth(user).cache_handler.cache_path)
    except FileNotFoundError:
        pass
    return jsonify({"status": "ok"})

@app.route("/navidrome/config", methods=["GET"])
def nd_get_config():
    cfg = load_nd_config()
    if cfg:
        return jsonify({"configured": True, "url": cfg["url"], "user": cfg["user"]})
    return jsonify({"configured": False})

@app.route("/navidrome/config", methods=["POST"])
def nd_set_config():
    data = request.json
    url, user, password = data.get("url","").strip(), data.get("user","").strip(), data.get("password","").strip()
    if not url or not user or not password:
        return jsonify({"error": "url, user and password required"}), 400
    try:
        nd_subsonic("ping", cfg={"url": url.rstrip("/"), "user": user, "password": password})
    except Exception as e:
        return jsonify({"error": f"Connection failed: {e}"}), 400
    save_nd_config(url, user, password)
    return jsonify({"status": "ok"})

# ─── Source Navidrome routes (browse + pull from someone else's server) ────

@app.route("/source-navidrome/config", methods=["GET"])
def source_nd_get_config():
    cfg = load_source_nd_config()
    if cfg:
        return jsonify({"configured": True, "url": cfg["url"], "user": cfg["user"]})
    return jsonify({"configured": False})

@app.route("/source-navidrome/config", methods=["POST"])
def source_nd_set_config():
    data = request.json or {}
    url, user, password = data.get("url","").strip(), data.get("user","").strip(), data.get("password","").strip()
    if not url or not user or not password:
        return jsonify({"error": "url, user and password required"}), 400
    try:
        nd_subsonic("ping", cfg={"url": url.rstrip("/"), "user": user, "password": password})
    except Exception as e:
        return jsonify({"error": f"Connection failed: {e}"}), 400
    save_source_nd_config(url, user, password)
    return jsonify({"status": "ok"})

@app.route("/source-navidrome/config", methods=["DELETE"])
def source_nd_delete_config():
    try:
        os.remove(SOURCE_NAVIDROME_CONFIG_FILE)
    except FileNotFoundError:
        pass
    return jsonify({"status": "ok"})

@app.route("/source-navidrome/cover/<cover_id>")
def source_nd_cover(cover_id):
    """Proxies cover art through our own backend rather than handing the
    frontend a direct <img src> URL with the source server's credentials
    embedded in it — those would otherwise go out over the wire (and into
    browser history/referrers) on every page load."""
    cfg = load_source_nd_config()
    if not cfg:
        return "", 404
    try:
        resp = http.get(f"{cfg['url']}/rest/getCoverArt", params={
            "id": cover_id, "u": cfg["user"], "p": cfg["password"], "v": "1.16.1", "c": "spotidrome"
        }, timeout=15)
        resp.raise_for_status()
        return Response(resp.content, mimetype=resp.headers.get("Content-Type", "image/jpeg"))
    except Exception:
        return "", 404

@app.route("/source-navidrome/albums", methods=["GET"])
def source_nd_albums():
    """Every album on the source server, alphabetical — paginates through
    the whole thing server-side (same idiom as cleanup_scan's song
    pagination) so the frontend gets one complete list in a single call."""
    cfg = load_source_nd_config()
    if not cfg:
        return jsonify({"error": "Not connected to a source Navidrome"}), 400
    try:
        albums = []
        offset = 0
        while True:
            data = nd_subsonic("getAlbumList2", cfg=cfg, type="alphabeticalByName", size=500, offset=offset)
            page = data.get("albumList2", {}).get("album", [])
            if not page:
                break
            albums.extend(page)
            if len(page) < 500:
                break
            offset += 500
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    return jsonify([{
        "id": a.get("id"), "name": a.get("name") or a.get("title", ""),
        "artist": a.get("artist", ""), "year": a.get("year"),
        "songCount": a.get("songCount", 0),
        "image": f"/source-navidrome/cover/{a['coverArt']}" if a.get("coverArt") else None,
    } for a in albums])

@app.route("/source-navidrome/albums/<album_id>/tracks", methods=["GET"])
def source_nd_album_tracks(album_id):
    cfg = load_source_nd_config()
    if not cfg:
        return jsonify({"error": "Not connected to a source Navidrome"}), 400
    try:
        data = nd_subsonic("getAlbum", cfg=cfg, id=album_id)
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    album = data.get("album", {})
    songs = album.get("song", [])
    return jsonify([{
        "id": s.get("id"), "name": s.get("title", ""), "artist": s.get("artist", ""),
        "album": s.get("album") or album.get("name", ""),
        "album_artist": album.get("artist") or s.get("artist", ""),
        "duration_ms": int((s.get("duration") or 0) * 1000),
        "track_number": s.get("track"), "suffix": s.get("suffix") or "flac",
        "image": f"/source-navidrome/cover/{s['coverArt']}" if s.get("coverArt") else None,
    } for s in songs])

def source_nd_download_worker(job_id, album_name, tracks, sync_navidrome):
    """Pulls each track's actual audio file straight from the source
    Navidrome (Subsonic 'download' — the original file, not a transcode)
    and rsyncs it into our own Navidrome exactly like a normal download
    batch. Deliberately does NOT touch any tags — unlike the YouTube path,
    these came from someone's real, presumably-already-correct library, so
    there's no fix_tags()/genre lookup step here, just a straight copy."""
    with job_lock:
        jobs[job_id]["status"] = "running"

    src_cfg = load_source_nd_config()
    ssh_cfg = load_ssh_config()
    nd_cfg = load_nd_config()
    if not src_cfg:
        with job_lock:
            jobs[job_id]["log"].append("✗ Not connected to a source Navidrome")
            jobs[job_id]["status"] = "done"
        return

    local_dir = os.path.join(DOWNLOAD_DIR, sanitize(album_name))
    os.makedirs(local_dir, exist_ok=True)
    downloaded_tracks = []

    for i, t in enumerate(tracks):
        with job_lock:
            if jobs[job_id].get("cancel_requested"):
                jobs[job_id]["log"].append(f"🛑 Cancelled ({i}/{len(tracks)})")
                jobs[job_id]["status"] = "done"
                jobs[job_id]["current_track"] = None
                save_jobs()
                return
            jobs[job_id]["current"] = i + 1
            jobs[job_id]["current_track"] = f"{t.get('artist','')} - {t.get('name','')}"

        song_id = t.get("id")
        label = f"{t.get('artist','')} - {t.get('name','')}"
        if not song_id:
            with job_lock:
                jobs[job_id]["log"].append(f"✗ Skipped (no source id): {label}")
                jobs[job_id]["failed"] += 1
            continue

        ext = (t.get("suffix") or "flac").lower()
        album = t.get("album") or album_name
        album_dir = os.path.join(local_dir, sanitize(album))
        os.makedirs(album_dir, exist_ok=True)
        out_path = os.path.join(album_dir, f"{sanitize(label)}.{ext}")

        try:
            resp = http.get(f"{src_cfg['url']}/rest/download", params={
                "id": song_id, "u": src_cfg["user"], "p": src_cfg["password"],
                "v": "1.16.1", "c": "spotidrome"}, timeout=60, stream=True)
            resp.raise_for_status()
            with open(out_path, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=256 * 1024):
                    fh.write(chunk)
        except Exception as e:
            try:
                os.remove(out_path)
            except Exception:
                pass
            with job_lock:
                jobs[job_id]["log"].append(f"✗ Failed to pull {label}: {e}")
                jobs[job_id]["failed"] += 1
            continue

        downloaded_tracks.append(t)
        with job_lock:
            jobs[job_id]["log"].append(f"✓ Pulled: {label}")
            jobs[job_id]["downloaded"] += 1

    if downloaded_tracks and ssh_cfg:
        rsync_ok = rsync_to_remote(local_dir, ssh_cfg, job_id)
        if rsync_ok:
            shutil.rmtree(local_dir, ignore_errors=True)
            if nd_cfg:
                ok, msg = nd_trigger_scan(nd_cfg)
                with job_lock:
                    jobs[job_id]["log"].append(f"🔄 {msg}")
                if ok:
                    nd_wait_for_scan(nd_cfg, timeout=300)
                if sync_navidrome:
                    synced, missing = nd_sync_playlist(album_name, downloaded_tracks, nd_cfg, job_id)
                    with job_lock:
                        jobs[job_id]["nd_synced"] = synced
                        jobs[job_id]["nd_missing"] = missing

    with job_lock:
        jobs[job_id]["status"] = "done"
        jobs[job_id]["current_track"] = None
        save_jobs()

@app.route("/source-navidrome/download", methods=["POST"])
def source_nd_download():
    data = request.json or {}
    album_name = (data.get("album_name") or "Unknown Album").strip()
    tracks = data.get("tracks", [])
    sync_navidrome = data.get("sync_navidrome", True)
    if not tracks:
        return jsonify({"error": "No tracks provided"}), 400
    if not load_source_nd_config():
        return jsonify({"error": "Not connected to a source Navidrome"}), 400

    job_id = f"src_nd_{int(time.time()*1000)}"
    with job_lock:
        jobs[job_id] = {"id": job_id, "playlist": f"[Navidrome] {album_name}", "status": "pending",
                        "total": len(tracks), "current": 0, "downloaded": 0, "failed": 0,
                        "nd_synced": None, "nd_missing": None, "current_track": None, "log": []}
    threading.Thread(target=source_nd_download_worker,
                     args=(job_id, album_name, tracks, sync_navidrome), daemon=True).start()
    return jsonify({"job_id": job_id})

@app.route("/ssh/config", methods=["GET"])
def ssh_get_config():
    cfg = load_ssh_config()
    pub = get_public_key()
    if cfg:
        return jsonify({"configured": True, "host": cfg["host"], "user": cfg["user"],
                        "port": cfg["port"], "music_path": cfg["music_path"], "public_key": pub})
    return jsonify({"configured": False, "public_key": pub})

@app.route("/ssh/config", methods=["POST"])
def ssh_set_config():
    data = request.json
    host = data.get("host","").strip()
    user = data.get("user","").strip()
    port = int(data.get("port", 22))
    music_path = data.get("music_path", "/opt/navidrome/music").strip()
    if not host or not user:
        return jsonify({"error": "host and user required"}), 400
    generate_ssh_key()
    cfg = {"host": host, "user": user, "port": port, "music_path": music_path}
    ok, err = test_ssh(cfg)
    if not ok:
        return jsonify({"error": f"SSH connection failed: {err}"}), 400
    save_ssh_config(host, user, port, music_path)
    return jsonify({"status": "ok"})

@app.route("/playlists")
def playlists():
    user = current_user()
    sp, url = get_sp(user=user)
    if not sp:
        return jsonify({"error": "Not authenticated", "auth_url": url}), 401
    results, offset = [], 0
    while True:
        batch = sp.current_user_playlists(limit=50, offset=offset)
        results.extend(batch["items"])
        if not batch["next"]: break
        offset += 50
    tracked = load_tracked()
    return jsonify([{"id": p["id"], "name": p["name"], "tracks": playlist_track_count(p),
                     "image": p["images"][0]["url"] if p.get("images") else None,
                     "owner": p["owner"]["display_name"],
                     "tracked": tracked_key(p["id"], user) in tracked} for p in results])

@app.route("/playlist/<playlist_id>/tracks")
def playlist_tracks(playlist_id):
    sp, url = get_sp(user=current_user())
    if not sp:
        return jsonify({"error": "Not authenticated"}), 401
    try:
        return jsonify(fetch_playlist_tracks(sp, playlist_id))
    except PlaylistNotReadable as e:
        return jsonify({"error": str(e)}), 403

@app.route("/tracked")
def get_tracked():
    """Your own tracked playlists, keyed like tracked_playlists.json (that key is
    what DELETE /tracked/<key> takes)."""
    user = current_user()
    return jsonify({k: {**v, "key": k} for k, v in load_tracked().items() if owns(tracked_owner(v), user)})

@app.route("/tracked/<playlist_id>", methods=["DELETE"])
def remove_tracked(playlist_id):
    data = load_tracked()
    info = data.get(playlist_id)
    if info is not None and not owns(tracked_owner(info), current_user()):
        return jsonify({"error": "Not your playlist"}), 403
    data.pop(playlist_id, None)
    save_tracked(data)
    return jsonify({"status": "ok"})

@app.route("/download", methods=["POST"])
def start_download():
    data = request.json
    playlist_name = data.get("playlist_name", "Unknown Playlist")
    playlist_id   = data.get("playlist_id")
    tracks        = data.get("tracks", [])
    sync          = data.get("sync_navidrome", True)
    if not tracks:
        return jsonify({"error": "No tracks provided"}), 400
    job_id = f"job_{int(time.time()*1000)}"
    with job_lock:
        jobs[job_id] = {"id": job_id, "playlist": playlist_name, "status": "pending",
                        "total": len(tracks), "current": 0, "downloaded": 0, "failed": 0,
                        "nd_synced": None, "nd_missing": None, "current_track": None, "log": [],
                        "owner": current_user()}
    threading.Thread(target=download_worker,
                     args=(job_id, tracks, playlist_name, playlist_id, sync), daemon=True).start()
    return jsonify({"job_id": job_id})

@app.route("/jobs")
def list_jobs():
    """Polled by the UI every few seconds, so keep it cheap: the full job
    history (every log line of every job) is many MB, and dumping it to disk
    and to JSON on each poll — while holding job_lock, which the download
    threads need too — pinned the CPU and starved running downloads. The UI
    only shows the last 25 log lines, so send those plus the total count;
    /jobs/<id> still returns a whole job."""
    # Admins see every job (the library ones too); other users their own.
    admin, user = is_admin(), current_user()
    with job_lock:
        if prune_jobs():
            save_jobs()
        summary = [{**job, "log": job.get("log", [])[-25:],
                    "log_count": len(job.get("log", []))}
                   for job in jobs.values() if admin or owns(job.get("owner"), user)]
    return jsonify(summary)

@app.route("/jobs/clear", methods=["POST"])
def clear_finished_jobs():
    """Removes finished jobs from the history (admins: all of them; others: their own)."""
    admin, user = is_admin(), current_user()
    with job_lock:
        drop = [k for k, j in jobs.items() if j.get("status") not in ACTIVE_JOB_STATES
                and (admin or owns(j.get("owner"), user))]
        for k in drop:
            jobs.pop(k, None)
        save_jobs()
    return jsonify({"status": "ok", "removed": len(drop)})

def _visible_job(job_id):
    with job_lock:
        job = jobs.get(job_id)
    if job and not is_admin() and not owns(job.get("owner"), current_user()):
        return None
    return job

@app.route("/jobs/<job_id>")
def get_job(job_id):
    job = _visible_job(job_id)
    if not job:
        return jsonify({"error": "Not found"}), 404
    return jsonify(job)

@app.route("/jobs/<job_id>/skip", methods=["POST"])
def skip_track(job_id):
    job = _visible_job(job_id)
    if not job:
        return jsonify({"error": "Not found"}), 404
    with job_lock:
        jobs[job_id]["skip_current"] = True
    return jsonify({"status": "ok"})

@app.route("/jobs/<job_id>/cancel", methods=["POST"])
def cancel_job(job_id):
    if not _visible_job(job_id):
        return jsonify({"error": "Not found"}), 404
    with job_lock:
        job = jobs.get(job_id)
        if not job:
            return jsonify({"error": "Not found"}), 404
        if job.get("status") == "done":
            return jsonify({"status": "already done"})
        job["cancel_requested"] = True
    return jsonify({"status": "ok"})

@app.route("/schedule", methods=["GET"])
def get_schedule():
    cfg = load_schedule_config()
    from datetime import timedelta
    now = datetime.utcnow()
    if cfg.get("enabled", True):
        secs = seconds_until_next_run(cfg)
        next_run = (now + timedelta(seconds=secs)).strftime("%Y-%m-%d %H:%M UTC")
    else:
        next_run = None
    return jsonify({**cfg, "next_run": next_run})

@app.route("/schedule", methods=["POST"])
def set_schedule():
    data = request.json
    cfg = {
        "enabled": bool(data.get("enabled", True)),
        "mode": data.get("mode", "time"),
        "hour": int(data.get("hour", 3)),
        "interval_hours": int(data.get("interval_hours", 24)),
    }
    save_schedule_config(cfg)
    return jsonify({"status": "ok", **cfg})

@app.route("/schedule/run", methods=["POST"])
def run_now():
    threading.Thread(target=auto_sync_worker, daemon=True).start()
    return jsonify({"status": "started"})

@app.route("/ytmusic/info", methods=["POST"])
def ytmusic_info():
    url = request.json.get("url", "").strip()
    if not url:
        return jsonify({"error": "No URL provided"}), 400
    try:
        cmd = ["yt-dlp", "--dump-single-json", "--flat-playlist", url]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if result.returncode != 0:
            return jsonify({"error": result.stderr[-200:]}), 400
        info = json.loads(result.stdout)
        is_playlist = info.get("_type") in ("playlist", "multi_video")
        entries = info.get("entries", [info])
        return jsonify({
            "title": info.get("title", "Unknown"),
            "uploader": info.get("uploader") or info.get("channel", ""),
            "is_playlist": is_playlist,
            "track_count": len(entries),
            "thumbnail": info.get("thumbnail") or (entries[0].get("thumbnail") if entries else None),
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 400

@app.route("/ytmusic/download", methods=["POST"])
def ytmusic_download():
    data = request.json
    url = data.get("url", "").strip()
    playlist_name = data.get("playlist_name", "YouTube Music")
    is_playlist = data.get("is_playlist", False)
    # Optional (LunaDrome): library-only downloads - no Navidrome playlist, no
    # auto-sync entry - plus a known album name and a readable job label.
    sync_playlist = bool(data.get("sync_playlist", True))
    track_for_sync = bool(data.get("track_for_sync", True))
    album_hint = (data.get("album") or "").strip() or None
    album_artist_hint = (data.get("album_artist") or "").strip() or None
    # A whole album into one album folder (see ytmusic_download_worker's album_mode).
    complete_album = bool(data.get("complete_album", False))
    label = (data.get("job_label") or "").strip() or f"[YT] {playlist_name}"
    if not url:
        return jsonify({"error": "No URL provided"}), 400
    job_id = f"yt_{int(time.time()*1000)}"
    with job_lock:
        jobs[job_id] = {"id": job_id, "playlist": label, "status": "pending",
                        "total": 0, "current": 0, "downloaded": 0, "failed": 0,
                        "nd_synced": None, "nd_missing": None, "current_track": None, "log": [],
                        "owner": current_user()}
    threading.Thread(target=ytmusic_download_worker,
                     args=(job_id, url, playlist_name, is_playlist),
                     kwargs={"sync_playlist": sync_playlist, "track_for_sync": track_for_sync,
                             "album_hint": album_hint, "complete_album": complete_album,
                             "album_artist_hint": album_artist_hint},
                     daemon=True).start()
    return jsonify({"job_id": job_id})


# ─── Search (LunaDrome "Download via SpotiDrome") ─────────────────────────────
# Interactive search for LunaDrome: YouTube Music songs + albums, then plain
# YouTube videos for covers/live versions. Ranking mirrors Jamidrome's search:
# YT Music's own "songs" category first (real releases, not reuploads/lyric
# videos), plain YouTube only filling in what's left, deduped.

def _yt_thumb(video_id):
    return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"

def _best_thumbnail(thumbnails):
    thumbs = thumbnails or []
    return thumbs[-1].get("url") if thumbs else None

# LunaDrome's searches get their own YTMusic client (own HTTP session, own
# lock): on the shared one they queued behind every running download's
# lookups, which made a search take many seconds while a sync was going.
_search_ytmusic_client = None
_search_ytmusic_lock = threading.Lock()

def _get_search_ytmusic():
    global _search_ytmusic_client
    if _ytmusic_disabled:
        return None
    if _search_ytmusic_client is None:
        try:
            _search_ytmusic_client = YTMusic(requests_session=_TimeoutSession())
        except Exception as e:
            print(f"[search] ytmusic init failed: {e}", file=sys.stderr)
            return None
    return _search_ytmusic_client

def _ytm_call(fn, *args, timeout=12, **kwargs):
    """Run one ytmusicapi call (LunaDrome search) under the search client's
    lock with a hard timeout (ytmusicapi's HTTP calls have none of their own).
    None on any failure."""
    executor = ThreadPoolExecutor(max_workers=1)
    try:
        with _search_ytmusic_lock:  # one call at a time per client — see _ytmusic_lock above
            ytm = _get_search_ytmusic()
            if not ytm:
                return None
            return executor.submit(getattr(ytm, fn), *args, **kwargs).result(timeout=timeout)
    except Exception as e:
        print(f"[search] ytmusic {fn} failed: {e}", file=sys.stderr)
        return None
    finally:
        executor.shutdown(wait=False)

def _search_words(s):
    return {w for w in re.split(r"[^\w]+", (s or "").lower()) if len(w) > 2}

def lunadrome_search_songs(query, limit):
    results = _ytm_call("search", query, filter="songs", limit=limit) or []
    query_words = _search_words(query)
    out = []
    for r in results:
        video_id = r.get("videoId")
        if not video_id:
            continue
        artists = ", ".join(a.get("name", "") for a in (r.get("artists") or []) if a.get("name"))
        title = r.get("title") or "Unknown title"
        # YT Music matches loosely ("linkin park faint" also returns Numb): the
        # part of the query that isn't the artist's name has to relate to the
        # title - unless the query was just an artist name.
        leftover = query_words - _search_words(artists)
        if leftover and not (leftover & _search_words(title)):
            continue
        out.append({
            "video_id": video_id,
            "title": title,
            "artist": artists or "Unknown artist",
            "album": (r.get("album") or {}).get("name"),
            "duration": r.get("duration_seconds"),
            "thumbnail": _yt_thumb(video_id),
            "url": f"https://music.youtube.com/watch?v={video_id}",
            "kind": "song",
        })
    return out[:limit]

def lunadrome_search_videos(query, limit, exclude_ids):
    cmd = (["yt-dlp", "--dump-json", "--flat-playlist", "--no-playlist"] + YTDLP_POT_ARGS +
           [f"ytsearch{limit}:{query}"])
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
    except (subprocess.TimeoutExpired, OSError):
        return []
    if result.returncode != 0:
        return []
    out = []
    for line in result.stdout.strip().split("\n"):
        try:
            e = json.loads(line) if line.strip() else None
        except Exception:
            e = None
        if not e or not e.get("id") or e.get("id") in exclude_ids:
            continue
        out.append({
            "video_id": e["id"],
            "title": e.get("title") or "Unknown title",
            "artist": re.sub(r" - Topic$", "", e.get("channel") or e.get("uploader") or "Unknown artist"),
            "album": None,
            "duration": e.get("duration"),
            "thumbnail": _best_thumbnail(e.get("thumbnails")) or _yt_thumb(e["id"]),
            "url": e.get("webpage_url") or f"https://www.youtube.com/watch?v={e['id']}",
            "kind": "video",
        })
    return out

def lunadrome_search_albums(query, limit):
    results = _ytm_call("search", query, filter="albums", limit=limit) or []
    out = []
    for r in results:
        browse_id = r.get("browseId")
        if not browse_id:
            continue
        artists = ", ".join(a.get("name", "") for a in (r.get("artists") or []) if a.get("name"))
        out.append({
            "browse_id": browse_id,
            "title": r.get("title") or "Unknown album",
            "artist": artists or "Unknown artist",
            "year": r.get("year"),
            "type": r.get("type") or "Album",
            "thumbnail": _best_thumbnail(r.get("thumbnails")),
        })
    return out[:limit]

# Search results for a few minutes: LunaDrome's live search and the Songs /
# Albums tabs ask for the same query again.
_search_cache = {}
_search_cache_lock = threading.Lock()
SEARCH_CACHE_SECONDS = 600

def _cached(key, compute):
    now = time.time()
    with _search_cache_lock:
        hit = _search_cache.get(key)
        if hit and now - hit[0] < SEARCH_CACHE_SECONDS:
            return hit[1]
    value = compute()
    with _search_cache_lock:
        if len(_search_cache) > 500:
            _search_cache.clear()
        _search_cache[key] = (now, value)
    return value

def _lunadrome_search(q, limit):
    # The plain-YouTube search is a yt-dlp process (the slowest part): run it
    # alongside the two YT Music calls instead of after them.
    executor = ThreadPoolExecutor(max_workers=1)
    try:
        videos_future = executor.submit(lunadrome_search_videos, q, limit, set())
        songs = lunadrome_search_songs(q, limit)
        albums = lunadrome_search_albums(q, max(4, limit))   # the Albums tab is a grid; half the limit (6) was too few
        song_ids = {s["video_id"] for s in songs}
        videos = [v for v in videos_future.result() if v["video_id"] not in song_ids]
    finally:
        executor.shutdown(wait=False)
    return {"songs": songs, "albums": albums, "videos": videos}

@app.route("/search")
def lunadrome_search():
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"songs": [], "albums": [], "videos": []})
    limit = max(1, min(int(request.args.get("limit", 12)), 30))
    result = _cached(("search", q.lower(), limit), lambda: _lunadrome_search(q, limit))
    if not (result["songs"] or result["albums"] or result["videos"]):
        with _search_cache_lock:   # probably a hiccup: don't keep an empty answer around
            _search_cache.pop(("search", q.lower(), limit), None)
    return jsonify(result)

def _lunadrome_artist_albums(name):
    """Every album, EP and single YT Music lists for the artist called `name`
    (the best artist match whose name is the same), newest first."""
    wanted = _normalize_title(name)
    artists = _ytm_call("search", name, filter="artists", limit=5) or []
    channel_id = next((a["browseId"] for a in artists
                       if a.get("browseId") and _normalize_title(a.get("artist")) == wanted), None)
    if not channel_id:
        # Small artists (a YouTube channel with a few videos) are missing from the
        # artists-only search, but the plain search still names them.
        for r in _ytm_call("search", name, limit=10) or []:
            candidates = [{"name": r.get("artist"), "id": r.get("browseId")}] if r.get("resultType") == "artist" else []
            candidates += r.get("artists") or []
            channel_id = next((c["id"] for c in candidates
                               if c.get("id") and _normalize_title(c.get("name")) == wanted), None)
            if channel_id:
                break
    if not channel_id:
        return None
    artist = _ytm_call("get_artist", channel_id, timeout=15)
    if not artist:
        # ytmusicapi can't read a channel page without releases (other header).
        return _channel_videos(channel_id, name)
    out, seen = [], set()
    for section, default_type in (("albums", "Album"), ("singles", "Single")):
        part = artist.get(section) or {}
        results = part.get("results") or []
        # The artist page only shows the first ~10; the "More" list has all of them.
        if part.get("browseId") and part.get("params"):
            results = _ytm_call("get_artist_albums", part["browseId"], part["params"], timeout=15) or results
        for r in results:
            browse_id = r.get("browseId")
            if not browse_id or browse_id in seen:
                continue
            seen.add(browse_id)
            out.append({
                "browse_id": browse_id,
                "title": r.get("title") or "Unknown album",
                "artist": artist.get("name") or name,
                "year": r.get("year"),
                "type": r.get("type") or default_type,
                "thumbnail": _best_thumbnail(r.get("thumbnails")),
            })
    out.sort(key=lambda a: str(a.get("year") or ""), reverse=True)
    if not out:
        return _channel_videos(channel_id, artist.get("name") or name)
    return {"artist": artist.get("name") or name, "browse_id": channel_id, "albums": out}

def _channel_videos(channel_id, name):
    """For an artist without albums or singles on YT Music: the videos on
    their channel page, as single-track items (type "Video", with video_id)."""
    page = _ytm_call("_send_request", "browse", {"browseId": channel_id}, timeout=15)
    if not page:
        return None
    try:
        rows = nav(page, SINGLE_COLUMN_TAB + SECTION_LIST)
    except Exception:
        return None
    out = []
    for row in rows:
        shelf = row.get("musicCarouselShelfRenderer")
        title = nav(shelf, ["header", "musicCarouselShelfBasicHeaderRenderer", "title", "runs", 0, "text"], True) if shelf else None
        if title != "Videos":
            continue
        for item in shelf.get("contents") or []:
            r = item.get("musicTwoRowItemRenderer") or {}
            video_id = nav(r, ["navigationEndpoint", "watchEndpoint", "videoId"], True)
            if not video_id:
                continue
            out.append({
                "browse_id": "",
                "video_id": video_id,
                "url": f"https://music.youtube.com/watch?v={video_id}",
                "title": nav(r, ["title", "runs", 0, "text"], True) or "Unknown video",
                "artist": name,
                "year": None,
                "type": "Video",
                "thumbnail": _best_thumbnail(nav(r, ["thumbnailRenderer", "musicThumbnailRenderer", "thumbnail", "thumbnails"], True)),
            })
    return {"artist": name, "browse_id": channel_id, "albums": out}

@app.route("/search/artist")
def lunadrome_search_artist():
    name = request.args.get("name", "").strip()
    if not name:
        return jsonify({"error": "name is required"}), 400
    result = _cached(("artist", name.lower()), lambda: _lunadrome_artist_albums(name))
    if result is None:
        with _search_cache_lock:
            _search_cache.pop(("artist", name.lower()), None)
        return jsonify({"artist": name, "albums": []})
    return jsonify(result)

@app.route("/search/album/<browse_id>")
def lunadrome_search_album(browse_id):
    album = _ytm_call("get_album", browse_id, timeout=15)
    if not album:
        return jsonify({"error": "Album not found"}), 404
    playlist_id = album.get("audioPlaylistId")
    artists = ", ".join(a.get("name", "") for a in (album.get("artists") or []) if a.get("name"))
    tracks = []
    for t in album.get("tracks") or []:
        tracks.append({
            "video_id": t.get("videoId"),
            "title": t.get("title") or "Unknown title",
            "artist": ", ".join(a.get("name", "") for a in (t.get("artists") or []) if a.get("name")) or artists,
            "duration": t.get("duration_seconds"),
            "track_number": t.get("trackNumber"),
        })
    return jsonify({
        "browse_id": browse_id,
        "title": album.get("title") or "Unknown album",
        "artist": artists or "Unknown artist",
        "year": album.get("year"),
        "thumbnail": _best_thumbnail(album.get("thumbnails")),
        "track_count": album.get("trackCount") or len(tracks),
        # What /ytmusic/download takes (is_playlist=true) to fetch the album.
        "url": f"https://music.youtube.com/playlist?list={playlist_id}" if playlist_id else None,
        "tracks": tracks,
    })

@app.route("/library/retag-genres", methods=["POST"])
def retag_genres():
    """Relabel genre tags across the whole existing library in place — scans
    and rewrites files directly on the Navidrome host over SSH, never
    re-downloading or otherwise touching anything but the genre tag."""
    ssh_cfg = load_ssh_config()
    if not ssh_cfg:
        return jsonify({"error": "SSH not configured"}), 400
    try:
        sp, url = get_sp()
    except Exception:
        sp, url = None, None
    if not sp:
        return jsonify({"error": "Spotify not authenticated", "auth_url": url}), 401

    job_id = f"genre_relabel_{int(time.time()*1000)}"
    with job_lock:
        jobs[job_id] = {"id": job_id, "playlist": "[Genre Relabel] Library", "status": "pending",
                        "total": 0, "current": 0, "downloaded": 0, "failed": 0,
                        "nd_synced": None, "nd_missing": None, "current_track": None, "log": []}
    threading.Thread(target=genre_relabel_worker, args=(job_id,), daemon=True).start()
    return jsonify({"job_id": job_id})

@app.route("/library/normalize-volume", methods=["POST"])
def normalize_volume():
    """Normalize loudness across the whole existing library in place —
    measures each file's integrated loudness on the Navidrome host over SSH
    and re-encodes (preserving every tag and embedded picture) only the
    files that fall outside the same target new downloads already use."""
    ssh_cfg = load_ssh_config()
    if not ssh_cfg:
        return jsonify({"error": "SSH not configured"}), 400

    job_id = f"volume_normalize_{int(time.time()*1000)}"
    with job_lock:
        jobs[job_id] = {"id": job_id, "playlist": "[Volume Normalize] Library", "status": "pending",
                        "total": 0, "current": 0, "downloaded": 0, "failed": 0,
                        "nd_synced": None, "nd_missing": None, "current_track": None, "log": []}
    threading.Thread(target=volume_normalize_worker, args=(job_id,), daemon=True).start()
    return jsonify({"job_id": job_id})

@app.route("/library/redownload-removed", methods=["POST"])
def redownload_removed():
    """One-off recovery for the too-aggressive dedupe sweep: un-ignores
    every track currently blocked because of it, and re-downloads whichever
    of them don't already have a plausible live copy somewhere in Navidrome
    under different tags (most of them do — it was usually just the entry
    that went missing, not the song itself). Safe to call again later; a
    clean ignore list just reports nothing to do."""
    ssh_cfg = load_ssh_config()
    nd_cfg = load_nd_config()
    if not ssh_cfg:
        return jsonify({"error": "SSH not configured"}), 400

    ignored = load_ignored_tracks()
    auto = [(k, v) for k, v in ignored.items() if str(v.get("reason", "")).startswith("Auto-removed")]
    if not auto:
        return jsonify({"queued": 0, "skipped": 0, "message": "Nothing to redownload"})

    to_fetch, skipped = [], []
    for i, (key, v) in enumerate(auto):
        artist, title = v["artist"], v["title"]
        if nd_cfg and _navidrome_has_close_match(title, artist, nd_cfg):
            skipped.append({"artist": artist, "title": title})
        else:
            to_fetch.append({"id": f"recovered_{i}", "name": title, "artist": artist,
                              "album": "", "album_artist": artist, "duration_ms": 0, "image": None})
        del ignored[key]
    save_ignored_tracks(ignored)

    if not to_fetch:
        return jsonify({"queued": 0, "skipped": len(skipped), "skipped_list": skipped,
                         "message": "Every removed track already has a live match in Navidrome — nothing to redownload."})

    job_id = f"recover_dedupe_{int(time.time()*1000)}"
    with job_lock:
        jobs[job_id] = {"id": job_id, "playlist": "[Recovered] Dedupe Undo", "status": "pending",
                        "total": 0, "current": 0, "downloaded": 0, "failed": 0,
                        "nd_synced": None, "nd_missing": None, "current_track": None, "log": []}
    threading.Thread(target=download_worker, args=(job_id, to_fetch, "Recovered Dedupe Undo", None, True),
                     daemon=True).start()
    return jsonify({"job_id": job_id, "queued": len(to_fetch), "skipped": len(skipped), "skipped_list": skipped})

@app.route("/library/orphans", methods=["GET"])
def library_orphans():
    """Read-only: list Navidrome library entries whose backing file no
    longer exists on disk (a "husk" left behind by a file deletion that
    wasn't followed by a full library scan)."""
    ssh_cfg = load_ssh_config()
    if not ssh_cfg:
        return jsonify({"error": "SSH not configured"}), 400
    try:
        orphans = find_orphaned_navidrome_entries(ssh_cfg)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    return jsonify({"count": len(orphans), "entries": orphans})

@app.route("/library/orphans/prune", methods=["POST"])
def library_orphans_prune():
    """Deletes the Navidrome database rows found by /library/orphans (never
    touches disk — those files are already gone) and triggers a full scan
    to reconcile. Safe to call repeatedly; a clean library just reports 0."""
    ssh_cfg = load_ssh_config()
    if not ssh_cfg:
        return jsonify({"error": "SSH not configured"}), 400
    nd_cfg = load_nd_config()
    try:
        result = prune_orphaned_navidrome_entries(ssh_cfg, nd_cfg)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    if result.get("error"):
        return jsonify(result), 500
    return jsonify(result)


# ─── Edition consolidation (deluxe/remaster/etc. split across albums) ──────
# Spotify keeps a track's own "canonical album" pointed at whatever release
# it was originally on, even once a Deluxe/Remaster/Anniversary edition
# containing a copy of that same track exists too — so syncing a playlist
# faithfully tags each track by ITS OWN canonical album, which is accurate
# per-track but leaves something like a 22-track "Deluxe Version" release
# looking like a 7-track album in the library (just the tracks that only
# exist on the deluxe edition), with the other 15 sitting under the
# original release's name instead — never wrong exactly, just never
# assembled into the complete thing the way Spotify's own UI shows it.
# This scans the whole library for exactly that pattern (same artist, same
# base album name, more than one edition suffix in use) and completes
# EVERY edition actually present, copying a track in from a sibling
# edition wherever needed — never moving or deleting, since a Deluxe
# edition existing doesn't make the original release stop being a real,
# separate thing worth having intact too (2026-08-27: an earlier version
# of this moved tracks into just the single most-complete edition, which
# silently deleted the original release entirely once nothing was left
# under its name — fixed after exactly that happened to a real library).

def _edition_base_name(album):
    # edition_base() (next to canonical_album) also knows "(Bonus Edition)",
    # "- 20th Anniversary Edition" and unbracketed "... Deluxe Edition", which
    # the old suffix list here missed, so e.g. Meteora was never consolidated.
    return edition_base(album)

def find_edition_families(albums):
    """albums: [{'artist':..., 'name':...}, ...] (as returned by Navidrome).
    Returns {(artist, base_name): {raw_album_name, ...}} for every group
    where the same artist has more than one differently-named album
    sharing a base name once a trailing edition suffix is stripped —
    i.e. an actual candidate, not just every album in the library."""
    groups = {}
    for a in albums:
        artist, name = (a.get("artist") or "").strip(), (a.get("name") or "").strip()
        if not artist or not name:
            continue
        base = _edition_base_name(name)
        if not base:
            continue
        key = (artist, base)
        groups.setdefault(key, set()).add(name)
    return {k: v for k, v in groups.items() if len(v) > 1}

# A song first downloaded from its single (Spotify tags it with the single's
# own album, e.g. "Numb") sits in its own little album next to the full one
# ("Meteora"), so the full album misses it. Consolidate Editions treats such a
# single as one more edition of the album it's on, so the album gets its own
# copy of the song (issue #13). Same rule as editions: copy, never move.
SINGLE_MAX_TRACKS = 3
_SINGLE_TAIL_RE = re.compile(r"\s*(?:[-–—]\s*(?:single|ep)|[\(\[](?:single|ep)[\)\]])\s*$", re.I)
_SINGLE_VERSION_RE = re.compile(r"\s*(?:[-–—]\s*single\s+version|[\(\[]single\s+version[\)\]])\s*$", re.I)

def _single_title_key(title):
    """Title as a single and its album both spell it: no "(feat. …)",
    "(Single Version)" or punctuation. "(Remix)", "(Live)", "(Acoustic)",
    "(Sped Up)" and such stay in, so those never match the album song."""
    return _normalize_title(_SINGLE_VERSION_RE.sub("", (title or "").strip()))

def _single_album_key(album):
    """ "Numb - Single" / "Numb (Deluxe)" -> the key of the song it's named after."""
    return _single_title_key(edition_base(_SINGLE_TAIL_RE.sub("", (album or "").strip())))

def find_singles(albums, songs):
    """[(album, [its songs])] for every library album that looks like a single:
    at most SINGLE_MAX_TRACKS songs, one of them named like the album itself.
    That second rule keeps out a full album of which only a few songs were
    downloaded (unless its title song is one of them, which is harmless: it is
    then only grouped with an album that really has the same song)."""
    by_album = {}
    for s in songs:
        by_album.setdefault(s.get("albumId"), []).append(s)
    singles = []
    for a in albums:
        tracks = by_album.get(a.get("id"), [])
        if not tracks or max(len(tracks), a.get("songCount") or 0) > SINGLE_MAX_TRACKS:
            continue
        key = _single_album_key(a.get("name"))
        if key and any(_single_title_key(t.get("title")) == key for t in tracks):
            singles.append((a, tracks))
    return singles

def _single_on_tracklist(single_songs, tracklist):
    """The single's song that is also on tracklist ([{'title', 'duration_sec'}]):
    the same title (see _single_title_key) and about the same length, since a
    radio edit or an album intro makes it a different recording. None if not."""
    for s in single_songs:
        key = _single_title_key(s.get("title"))
        for t in tracklist:
            if key and _single_title_key(t["title"]) == key and \
                    _duration_close(s.get("duration") or 0, t["duration_sec"]):
                return s
    return None

_NOT_A_HOME_ALBUM_RE = re.compile(
    r"\b(?:greatest\s+hits|best\s+of|the\s+best|collection|anthology|compilation|essentials?|"
    r"remix(?:es|ed)?|mixes|\d{4}\s*[-–—]\s*\d{4})\b", re.I)

def add_singles_to_families(families, singles, albums, songs, spotify_tracklist=None):
    """Puts each single into the edition family of every full album by the
    same album artist that has its song: on the album in the library, else on
    the album's Spotify tracklist (spotify_tracklist(artist, name) -> tracklist
    or None; that covers the album copy never having been downloaded).
    Changes families in place; returns [(artist, single name, album name)]."""
    single_ids = {a.get("id") for a, _ in singles}
    songs_by_album = {}
    for s in songs:
        songs_by_album.setdefault(s.get("albumId"), []).append(s)
    albums_by_artist = {}
    for a in albums:
        if a.get("id") not in single_ids:
            albums_by_artist.setdefault((a.get("artist") or "").strip(), []).append(a)

    matches = []
    for single, tracks in singles:
        artist, single_name = (single.get("artist") or "").strip(), (single.get("name") or "").strip()
        if not artist or not single_name:
            continue
        for album in albums_by_artist.get(artist, []):
            album_name = (album.get("name") or "").strip()
            if not album_name or album_name.lower() == single_name.lower():
                continue
            # Best-ofs, remix releases and an EP named after the same song
            # ("Bills" vs "Bills - EP") aren't the album the song belongs to.
            if _NOT_A_HOME_ALBUM_RE.search(album_name) or \
                    _single_album_key(album_name) == _single_album_key(single_name):
                continue
            in_library = [{"title": s.get("title"), "duration_sec": s.get("duration") or 0}
                          for s in songs_by_album.get(album.get("id"), [])]
            if not _single_on_tracklist(tracks, in_library):
                tracklist = spotify_tracklist(artist, album_name) if spotify_tracklist else None
                if not tracklist or not _single_on_tracklist(tracks, tracklist):
                    continue
            family = families.setdefault((artist, _edition_base_name(album_name)), {album_name})
            family.add(single_name)
            matches.append((artist, single_name, album_name))
    return matches

# A split caused by an *inconsistent album-artist tag* looks identical to a
# genuine multi-edition split in Navidrome's UI, but has nothing to do with
# edition suffixes — it's the same physical release, same folder, same
# "album" tag, just one or a few tracks carrying a different (or missing)
# ALBUMARTIST than the rest. Confirmed root cause of "some tracks of an
# album don't join the rest of it": a track's
# ALBUMARTIST tag was either never set (legacy download, predates fix_tags'
# `album_artist or artist` fallback) or, ironically, set *by a manual
# /failed/retry fix* that didn't pass through the album's real album_artist
# and fell back to that one track's own (collab) artist string instead.
#
# Empirically (checked directly against the live Navidrome library, not
# just inferred): an empty/missing ALBUMARTIST is harmless — Navidrome
# quietly folds it into whatever real value the rest of the folder has, no
# split. Two or more *different non-empty* values is what actually splits
# it. So detection only cares about distinct non-blank values, and the fix
# is conservative — realign the minority to the majority only when there's
# a real majority (>=3 tracks, >=60%) to anchor it on; a near-even split
# (often a genuine Various-Artists-style compilation, or two tracks with no
# way to tell which is "right") is left alone rather than guessed at.
_ALBUMARTIST_SCAN_REMOTE_SCRIPT = r'''
import json, os, sys
from mutagen.flac import FLAC
from mutagen.id3 import ID3

root = sys.argv[1]
out = {}
for entry in os.scandir(root):
    if not entry.is_dir():
        continue
    files_by_artist = {}
    for fn in os.listdir(entry.path):
        low = fn.lower()
        if not (low.endswith(".flac") or low.endswith(".mp3")):
            continue
        path = os.path.join(entry.path, fn)
        try:
            if low.endswith(".flac"):
                aa = (FLAC(path).get("albumartist") or [""])[0].strip()
            else:
                aa = str(ID3(path).get("TPE2", "")).strip()
        except Exception:
            continue
        if aa:
            files_by_artist.setdefault(aa, []).append(path)
    if len(files_by_artist) > 1:
        out[entry.name] = files_by_artist
print(json.dumps(out))
'''

_REALIGN_ALBUMARTIST_REMOTE_SCRIPT = r'''
import json, sys
from mutagen.flac import FLAC
from mutagen.id3 import ID3, TPE2, error as ID3Error

fixes = json.loads(sys.argv[1])
results = []
for m in fixes:
    path = m["path"]
    try:
        if path.lower().endswith(".flac"):
            tags = FLAC(path)
            tags["albumartist"] = [m["album_artist"]]
            tags.save()
        elif path.lower().endswith(".mp3"):
            try:
                tags = ID3(path)
            except ID3Error:
                tags = ID3()
            tags["TPE2"] = TPE2(encoding=3, text=m["album_artist"])
            tags.save(path)
        else:
            results.append({"path": path, "ok": False, "error": "unsupported format"})
            continue
        results.append({"path": path, "ok": True})
    except Exception as e:
        results.append({"path": path, "ok": False, "error": str(e)[:200]})
print(json.dumps(results))
'''

ALBUMARTIST_SPLIT_MIN_TRACKS = 3
ALBUMARTIST_SPLIT_MIN_RATIO = 0.6

def scan_albumartist_splits(ssh_cfg):
    """Runs _ALBUMARTIST_SCAN_REMOTE_SCRIPT over the whole library in one
    SSH round-trip. Returns {folder_name: {artist: [paths]}} for every
    folder with 2+ distinct non-blank ALBUMARTIST values."""
    cmd = _ssh_cmd(ssh_cfg, f"{_remote_python(ssh_cfg)} -c {shlex.quote(_ALBUMARTIST_SCAN_REMOTE_SCRIPT)} "
                             f"{shlex.quote(ssh_cfg['music_path'])}")
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=REMOTE_SCAN_TIMEOUT)
    if result.returncode != 0 or not result.stdout.strip():
        return {}
    try:
        return json.loads(result.stdout)
    except Exception:
        return {}

def find_albumartist_split_fixes(scan_result):
    """scan_result: output of scan_albumartist_splits. Returns
    {folder: {"winner": str, "paths": [path, ...]}} — only for folders with
    a confident majority worth realigning the minority to (see thresholds
    above); a near-even split is intentionally left out, not guessed at."""
    fixes = {}
    for folder, files_by_artist in scan_result.items():
        total = sum(len(paths) for paths in files_by_artist.values())
        winner, winner_paths = max(files_by_artist.items(), key=lambda kv: len(kv[1]))
        winner_n = len(winner_paths)
        if winner_n < ALBUMARTIST_SPLIT_MIN_TRACKS or winner_n / total < ALBUMARTIST_SPLIT_MIN_RATIO:
            continue
        outlier_paths = [p for artist, paths in files_by_artist.items()
                          if artist != winner for p in paths]
        if outlier_paths:
            fixes[folder] = {"winner": winner, "paths": outlier_paths}
    return fixes

def apply_albumartist_split_fixes(ssh_cfg, fixes):
    """fixes: output of find_albumartist_split_fixes. Retags every outlier
    file's ALBUMARTIST to its folder's winning value. Returns (ok_count,
    error_count)."""
    batch = [{"path": p, "album_artist": info["winner"]}
              for info in fixes.values() for p in info["paths"]]
    if not batch:
        return 0, 0
    cmd = _ssh_cmd(ssh_cfg, f"{_remote_python(ssh_cfg)} -c {shlex.quote(_REALIGN_ALBUMARTIST_REMOTE_SCRIPT)} "
                             f"{shlex.quote(json.dumps(batch))}")
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    try:
        outcomes = json.loads(result.stdout.strip())
    except Exception:
        return 0, len(batch)
    ok = sum(1 for o in outcomes if o.get("ok"))
    return ok, len(outcomes) - ok

def _find_spotify_edition_tracklist(sp, artist, edition_name):
    """Looks up the real Spotify tracklist for THIS SPECIFIC edition name
    (not 'whichever edition is biggest' — every edition that's actually
    present in the library is a real, distinct release in its own right
    and deserves to be its own complete album, exactly as it exists on
    Spotify; a 'Deluxe' edition existing doesn't make the original
    release stop being a real thing worth having intact too). Returns
    (canonical_name, tracklist, cover_url) using Spotify's own name for
    the match (capitalization/punctuation can differ slightly from the
    library's tag) — None, None, None if nothing confidently matches.
    cover_url is this specific edition's own official artwork — every
    downloaded track only ever carries its individual source video's
    thumbnail as embedded art, never a real album cover, so without this
    Navidrome just shows whichever track it happens to scan first to
    represent the whole album (and two sibling editions can easily end
    up showing the exact same track's thumbnail as a result)."""
    try:
        result = sp.search(q=f'artist:"{artist}" album:"{edition_name}"', type="album", limit=5)
        candidates = result.get("albums", {}).get("items", [])
        if not candidates:
            result = sp.search(q=f"{artist} {edition_name}", type="album", limit=5)
            candidates = result.get("albums", {}).get("items", [])
        def score(c):
            return difflib.SequenceMatcher(None, c.get("name", "").lower(), edition_name.lower()).ratio()
        candidates = [c for c in candidates if score(c) >= 0.85]
        if not candidates:
            return None, None, None
        best = max(candidates, key=score)
        tracks = sp.album_tracks(best["id"])["items"]
        images = sorted(best.get("images") or [], key=lambda im: im.get("width") or 0, reverse=True)
        cover_url = images[0]["url"] if images else None
        return (best["name"],
                [{"title": t["name"], "duration_sec": t["duration_ms"] / 1000,
                  "track_number": t.get("track_number"), "disc_number": t.get("disc_number")} for t in tracks],
                cover_url)
    except Exception as e:
        print(f"[editions] Spotify lookup failed for {artist} / {edition_name}: {e}", file=sys.stderr)
        return None, None, None

_APPLY_COVER_ART_REMOTE_SCRIPT = r'''
import base64, json, os, sys
from mutagen.flac import FLAC, Picture
from mutagen.id3 import ID3, APIC, error as ID3Error

folder, mime = sys.argv[1], sys.argv[2]
img_data = base64.b64decode(sys.stdin.read())

updated, failed = 0, []
for fn in os.listdir(folder):
    p = os.path.join(folder, fn)
    ext = os.path.splitext(fn)[1].lower()
    try:
        if ext == ".flac":
            tags = FLAC(p)
            tags.clear_pictures()
            pic = Picture()
            pic.data = img_data
            pic.type = 3  # front cover
            pic.mime = mime
            tags.add_picture(pic)
            tags.save()
            updated += 1
        elif ext == ".mp3":
            try:
                tags = ID3(p)
            except ID3Error:
                tags = ID3()
            tags.delall("APIC")
            tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=img_data))
            tags.save(p)
            updated += 1
    except Exception as e:
        failed.append({"file": fn, "error": str(e)[:150]})
print(json.dumps({"updated": updated, "failed": failed}))
'''

def _apply_cover_art(ssh_cfg, album_folder_name, cover_url):
    """Downloads cover_url (this container has internet access; the
    Navidrome host doesn't necessarily) and embeds it as the front-cover
    picture on every track in album_folder_name, replacing whatever
    per-track art is already there. Returns (updated_count, [errors])."""
    if not cover_url:
        return 0, ["no cover art available from Spotify for this edition"]
    try:
        resp = http.get(cover_url, timeout=15)
        resp.raise_for_status()
        img_data = resp.content
        mime = (resp.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip() or "image/jpeg"
    except Exception as e:
        return 0, [f"cover art download failed: {e}"]

    folder_path = f"{ssh_cfg['music_path']}/{sanitize(album_folder_name)}"
    cmd = _ssh_cmd(ssh_cfg, f"{_remote_python(ssh_cfg)} -c {shlex.quote(_APPLY_COVER_ART_REMOTE_SCRIPT)} "
                             f"{shlex.quote(folder_path)} {shlex.quote(mime)}")
    try:
        result = subprocess.run(cmd, input=base64.b64encode(img_data).decode(),
                                 capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            return 0, [result.stderr[-300:]]
        outcome = json.loads(result.stdout.strip() or "{}")
        return outcome.get("updated", 0), outcome.get("failed", [])
    except Exception as e:
        return 0, [str(e)]

def consolidate_editions_worker(job_id):
    with job_lock:
        jobs[job_id]["status"] = "running"

    ssh_cfg = load_ssh_config()
    nd_cfg = load_nd_config()
    if not ssh_cfg or not nd_cfg:
        with job_lock:
            jobs[job_id]["log"].append("✗ SSH and/or Navidrome not configured")
            jobs[job_id]["status"] = "done"
        return
    sp, auth_url = get_sp()
    if not sp:
        with job_lock:
            jobs[job_id]["log"].append("✗ Spotify not authenticated — can't tell which edition is the complete one")
            jobs[job_id]["status"] = "done"
        return

    with job_lock:
        jobs[job_id]["current_track"] = "Clearing stale album entries first…"
    try:
        prune_result = prune_orphaned_navidrome_entries(ssh_cfg, nd_cfg)
        if prune_result.get("pruned_albums") or prune_result.get("pruned"):
            with job_lock:
                jobs[job_id]["log"].append(
                    f"🧹 Cleared {prune_result.get('pruned_albums', 0)} stale album entries "
                    f"and {prune_result.get('pruned', 0)} stale track entries first — these would "
                    f"have muddied the picture below otherwise")
    except Exception as e:
        print(f"[editions] Pre-scan prune failed: {e}", file=sys.stderr)

    with job_lock:
        jobs[job_id]["current_track"] = "Fetching the library from Navidrome…"
    main_library = _nd_main_library(nd_cfg)   # Discover's songs aren't editions to complete
    all_songs, all_albums, offset = [], [], 0
    while True:
        data = nd_subsonic("search3", cfg=nd_cfg, query="", songCount=500, songOffset=offset,
                            albumCount=500, albumOffset=offset, artistCount=0, **main_library)
        result = data.get("searchResult3", {})
        songs, albums = result.get("song", []), result.get("album", [])
        if not songs and not albums:
            break
        all_songs.extend(songs)
        all_albums.extend(albums)
        if len(songs) < 500 and len(albums) < 500:
            break
        offset += 500

    # Each Spotify lookup once per run: the singles check and the editions
    # below often ask for the same album.
    spotify_lookups = {}
    def spotify_edition(artist, name):
        if (artist, name) not in spotify_lookups:
            spotify_lookups[(artist, name)] = _find_spotify_edition_tracklist(sp, artist, name)
        return spotify_lookups[(artist, name)]

    families = find_edition_families(all_albums)
    split_editions = len(families)
    singles = find_singles(all_albums, all_songs)
    single_matches = []
    if singles:
        with job_lock:
            jobs[job_id]["current_track"] = f"Checking {len(singles)} single(s) against the full albums…"
        single_matches = add_singles_to_families(families, singles, all_albums, all_songs,
                                                 lambda artist, name: spotify_edition(artist, name)[1])
    with job_lock:
        jobs[job_id]["total"] = len(families)
        jobs[job_id]["log"].append(
            f"ℹ Found {len(all_albums)} album(s), {split_editions} look like a split edition, "
            f"{len(single_matches)} single(s) belong on a full album")
        for artist, single_name, album_name in single_matches:
            jobs[job_id]["log"].append(f"💿 {artist} — single \"{single_name}\" is on \"{album_name}\"")

    if not families:
        with job_lock:
            jobs[job_id]["log"].append("✅ Nothing looks split across editions — library already consolidated")
            jobs[job_id]["status"] = "done"
            save_jobs()
        return

    songs_by_artist, songs_by_album = {}, {}
    for s in all_songs:
        songs_by_artist.setdefault((s.get("artist") or "").strip(), []).append(s)
        songs_by_album.setdefault(s.get("albumId"), []).append(s)
    album_ids = {}
    for a in all_albums:
        album_ids.setdefault(((a.get("artist") or "").strip(), (a.get("name") or "").strip()), []).append(a.get("id"))

    consolidated_total = missing_total = unresolved = 0
    touched_any = False
    for i, ((artist, base), raw_names) in enumerate(sorted(families.items())):
        with job_lock:
            jobs[job_id]["current"] = i + 1
            jobs[job_id]["current_track"] = f"{artist} — {base}"
            skip = jobs[job_id].get("skip_current", False)
            if skip:
                jobs[job_id]["skip_current"] = False
        if skip:
            with job_lock:
                jobs[job_id]["log"].append(f"⏭ Skipped: {artist} — {base}")
            continue

        # The family is keyed by album artist; a single's song is often credited
        # "Artist, Guest", so the family's own albums' songs count as well.
        candidates = list(songs_by_artist.get(artist, []))
        seen = {s.get("id") for s in candidates}
        candidates += [s for name in raw_names for album_id in album_ids.get((artist, name), [])
                       for s in songs_by_album.get(album_id, []) if s.get("id") not in seen]
        # Every edition actually present in the library is a real,
        # separate release worth having complete in its own right — a
        # Deluxe edition existing doesn't make the original release stop
        # being a real thing. So this completes EACH edition found here,
        # copying a track in from a sibling edition when needed rather
        # than moving it — the original never loses tracks just because
        # they're also needed somewhere else.
        for edition_name in sorted(raw_names):
            canonical_name, tracklist, cover_url = spotify_edition(artist, edition_name)
            if not tracklist:
                with job_lock:
                    jobs[job_id]["log"].append(f"? {artist} — {edition_name}: no confident Spotify match, leaving as-is")
                unresolved += 1
                continue

            copies, missing, renumber = [], [], []
            for track in tracklist:
                # Already sitting correctly under this edition? Nothing to do,
                # unless it carries another track number (a copy from its
                # single made before #14 kept the single's "1").
                present = next((s for s in candidates
                                if s.get("album") == canonical_name and _title_ok(s.get("title", ""), track["title"])), None)
                if present:
                    # Same length too: two songs on one album can share a title.
                    if (track.get("track_number") and present.get("track") != track["track_number"]
                            and _duration_close(present.get("duration") or 0, track["duration_sec"])):
                        renumber.append({"song": present, "track": track})
                    continue
                # Otherwise, a copy under some sibling edition that can be
                # copied in — duration has to agree too, since two
                # different tracks can share a title.
                source = next((s for s in candidates
                               if s.get("album") != canonical_name
                               and _title_ok(s.get("title", ""), track["title"])
                               and _duration_close(s.get("duration") or 0, track["duration_sec"])), None)
                if source:
                    copies.append({"song": source, "title": track["title"], "track": track})
                else:
                    missing.append(track["title"])

            if not copies and not missing and not renumber:
                with job_lock:
                    jobs[job_id]["log"].append(f"✓ {artist} — {canonical_name}: already complete")

            if copies or renumber:
                ids = [c["song"]["id"] for c in copies + renumber]
                real_paths = _nd_real_paths(ssh_cfg, ids)

                new_dir = f"{ssh_cfg['music_path']}/{sanitize(canonical_name)}"
                batch = []
                for c in copies + renumber:
                    real_path = real_paths.get(c["song"]["id"])
                    if not real_path:
                        continue
                    old_full = real_path if real_path.startswith("/") else f"{ssh_cfg['music_path']}/{real_path}"
                    batch.append({"old": old_full, "new_dir": new_dir, "new_album": canonical_name,
                                  "track": c["track"].get("track_number"), "disc": c["track"].get("disc_number"),
                                  "renumber": c in renumber})

                if batch:
                    script_cmd = _ssh_cmd(ssh_cfg,
                        f"{_remote_python(ssh_cfg)} -c {shlex.quote(_CONSOLIDATE_REMOTE_SCRIPT)} {shlex.quote(json.dumps(batch))}")
                    result = subprocess.run(script_cmd, capture_output=True, text=True, timeout=120)
                    try:
                        outcomes = json.loads(result.stdout.strip())
                    except Exception:
                        outcomes = []
                    ok_count = sum(1 for o in outcomes if o.get("ok") and not o.get("renumbered"))
                    renumbered = sum(1 for o in outcomes if o.get("renumbered"))
                    consolidated_total += ok_count
                    touched_any = touched_any or ok_count > 0 or renumbered > 0
                    with job_lock:
                        if copies:
                            jobs[job_id]["log"].append(
                                f"🔀 {artist} — {canonical_name}: copied {ok_count}/{len(copies)} track(s) in "
                                f"from elsewhere in the library (originals left in place)")
                        if renumber:
                            jobs[job_id]["log"].append(
                                f"🔢 {artist} — {canonical_name}: fixed the track number of {renumbered}/{len(renumber)} song(s)")

            if missing:
                missing_total += len(missing)
                with job_lock:
                    jobs[job_id]["log"].append(
                        f"⚠ {artist} — {canonical_name}: {len(missing)} track(s) not found anywhere in the "
                        f"library at all (needs a fresh download, not just a retag): {', '.join(missing[:5])}"
                        f"{'…' if len(missing) > 5 else ''}")

            # Every downloaded track only ever carries its own individual
            # source video's thumbnail as embedded art, never a real album
            # cover — so this runs regardless of whether the edition needed
            # any tracks copied in, fixing wrong/inconsistent art even on
            # an edition that was already complete.
            art_updated, art_errors = _apply_cover_art(ssh_cfg, canonical_name, cover_url)
            if art_updated:
                touched_any = True
                with job_lock:
                    jobs[job_id]["log"].append(
                        f"🖼 {artist} — {canonical_name}: set the correct cover art on {art_updated} track(s)")
            elif art_errors:
                with job_lock:
                    jobs[job_id]["log"].append(
                        f"⚠ {artist} — {canonical_name}: couldn't set cover art ({art_errors[0]})")

            with job_lock:
                jobs[job_id]["downloaded"] = consolidated_total
                jobs[job_id]["failed"] = missing_total

    if touched_any:
        with job_lock:
            jobs[job_id]["current_track"] = "Cleaning up now-orphaned entries and rescanning…"
        try:
            prune_orphaned_navidrome_entries(ssh_cfg, nd_cfg)
        except Exception as e:
            with job_lock:
                jobs[job_id]["log"].append(f"⚠ Orphan cleanup failed: {e}")

    with job_lock:
        jobs[job_id]["log"].append(
            f"✅ Done: {consolidated_total} track(s) consolidated, {missing_total} missing entirely, "
            f"{unresolved} famil{'y' if unresolved == 1 else 'ies'} had no confident Spotify match")
        jobs[job_id]["status"] = "done"
        jobs[job_id]["current_track"] = None
        save_jobs()

_CONSOLIDATE_REMOTE_SCRIPT = r'''
import json, os, shutil, sys
from mutagen.flac import FLAC
from mutagen.id3 import ID3, TALB, TRCK, TPOS, error as ID3Error

# COPY, never move or retag in place — the source file (and whichever
# edition it already belongs to) is left completely untouched. A track
# needed on more than one real edition genuinely exists on both, exactly
# as it does on Spotify itself; consolidating one edition must never come
# at the cost of another edition losing a track it's also supposed to have.
#
# The copy takes the album's own track/disc number (#14: a song copied in from
# its single kept the single's "1" and sorted to the top of the album). An
# entry with "renumber" is a song already on this album with the wrong number:
# only that file's numbers change, in place.
def set_numbers(path, ext, m):
    track, disc = m.get("track"), m.get("disc")
    if not track:
        return
    if ext == ".flac":
        tags = FLAC(path)
        tags["tracknumber"] = [str(track)]
        if disc:
            tags["discnumber"] = [str(disc)]
        tags.save()
    else:
        try:
            tags = ID3(path)
        except ID3Error:
            tags = ID3()
        tags["TRCK"] = TRCK(encoding=3, text=str(track))
        if disc:
            tags["TPOS"] = TPOS(encoding=3, text=str(disc))
        tags.save(path)

copies = json.loads(sys.argv[1])
results = []
for m in copies:
    old = m["old"]
    try:
        ext = os.path.splitext(old)[1].lower()
        if ext not in (".flac", ".mp3"):
            results.append({"old": old, "ok": False, "error": "unsupported format"})
            continue
        if m.get("renumber"):
            set_numbers(old, ext, m)
            results.append({"old": old, "ok": True, "renumbered": True})
            continue
        os.makedirs(m["new_dir"], exist_ok=True)
        new_path = os.path.join(m["new_dir"], os.path.basename(old))
        if os.path.abspath(old) == os.path.abspath(new_path):
            results.append({"old": old, "ok": False, "error": "source and destination are the same file"})
            continue
        # copy2 preserves permission bits from the source (unlike a fresh
        # write, which would pick up whatever this process's own umask
        # defaults to) — the exact same lesson already learned the hard
        # way with tempfile.mkstemp() defaulting to 0600 elsewhere in this
        # app; the source here is already correctly-permissioned, so this
        # carries that forward rather than risking a fresh default.
        shutil.copy2(old, new_path)
        if ext == ".flac":
            tags = FLAC(new_path)
            tags["album"] = [m["new_album"]]
            tags.save()
        else:
            try:
                tags = ID3(new_path)
            except ID3Error:
                tags = ID3()
            tags["TALB"] = TALB(encoding=3, text=m["new_album"])
            tags.save(new_path)
        set_numbers(new_path, ext, m)
        results.append({"old": old, "new": new_path, "ok": True})
    except Exception as e:
        results.append({"old": old, "ok": False, "error": str(e)[:200]})
print(json.dumps(results))
'''


@app.route("/library/consolidate-editions", methods=["POST"])
def library_consolidate_editions():
    ssh_cfg = load_ssh_config()
    if not ssh_cfg:
        return jsonify({"error": "SSH not configured"}), 400
    try:
        sp, url = get_sp()
    except Exception:
        sp, url = None, None
    if not sp:
        return jsonify({"error": "Spotify not authenticated", "auth_url": url}), 401

    job_id = f"consolidate_editions_{int(time.time()*1000)}"
    with job_lock:
        jobs[job_id] = {"id": job_id, "playlist": "[Consolidate Editions] Library", "status": "pending",
                        "total": 0, "current": 0, "downloaded": 0, "failed": 0,
                        "nd_synced": None, "nd_missing": None, "current_track": None, "log": []}
    threading.Thread(target=consolidate_editions_worker, args=(job_id,), daemon=True).start()
    return jsonify({"job_id": job_id})


# ─── Cleanup routes ───────────────────────────────────────────────────────────

@app.route("/cleanup/scan", methods=["GET"])
def cleanup_scan():
    """Find duplicate tracks and tracks longer than 10 minutes in Navidrome."""
    cfg = load_nd_config()
    if not cfg:
        return jsonify({"error": "Navidrome not configured"}), 400

    ssh_cfg = load_ssh_config()

    try:
        # Get all songs via subsonic - paginate
        all_songs = []
        offset = 0
        main_library = _nd_main_library(cfg)   # not the Discover picks
        while True:
            data = nd_subsonic("search3", cfg=cfg,
                               query="", songCount=500, songOffset=offset,
                               albumCount=0, artistCount=0, **main_library)
            songs = data.get("searchResult3", {}).get("song", [])
            if not songs:
                break
            all_songs.extend(songs)
            if len(songs) < 500:
                break
            offset += 500

        # Find duplicates (same title + artist)
        seen = {}
        duplicates = []
        for s in all_songs:
            key = f"{s.get('title','').lower().strip()}|{s.get('artist','').lower().strip()}"
            if key in seen:
                # Keep the one with higher bitrate/size, mark other as duplicate
                existing = seen[key]
                existing_br = existing.get("bitRate", 0) or 0
                new_br = s.get("bitRate", 0) or 0
                if new_br >= existing_br:
                    duplicates.append({
                        "id": existing["id"],
                        "title": existing.get("title",""),
                        "artist": existing.get("artist",""),
                        "album": existing.get("album",""),
                        "duration": existing.get("duration", 0),
                        "bitRate": existing.get("bitRate", 0),
                        "path": existing.get("path",""),
                        "reason": "duplicate",
                        "kept_bitrate": new_br,
                    })
                    seen[key] = s
                else:
                    duplicates.append({
                        "id": s["id"],
                        "title": s.get("title",""),
                        "artist": s.get("artist",""),
                        "album": s.get("album",""),
                        "duration": s.get("duration", 0),
                        "bitRate": s.get("bitRate", 0),
                        "path": s.get("path",""),
                        "reason": "duplicate",
                        "kept_bitrate": existing_br,
                    })
            else:
                seen[key] = s

        # Find long tracks (> 10 minutes = 600 seconds)
        long_tracks = []
        for s in all_songs:
            duration = s.get("duration", 0) or 0
            if duration > 600:
                long_tracks.append({
                    "id": s["id"],
                    "title": s.get("title",""),
                    "artist": s.get("artist",""),
                    "album": s.get("album",""),
                    "duration": duration,
                    "bitRate": s.get("bitRate", 0),
                    "path": s.get("path",""),
                    "reason": "long",
                })

        return jsonify({
            "total_scanned": len(all_songs),
            "duplicates": duplicates,
            "long_tracks": long_tracks,
        })

    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _delete_tracks_from_navidrome(track_ids, ssh_cfg, cfg, delete_files=True):
    """Delete tracks from Navidrome's DB and (optionally) the underlying
    files on the remote host — the real DELETE FROM media_file, not just a
    file removal that Navidrome would otherwise re-flag as merely
    'missing' on its next scan (see find_orphaned_navidrome_entries),
    which is what leaves a blank/ghost entry behind instead of removing
    the track outright.

    2026-08-26: this used to resolve each file's path via the Subsonic
    getSong API's own 'path' field — which turned out to sometimes be a
    virtual/display path (artist/album/title-derived) rather than the
    literal filesystem path Navidrome actually indexed the file at (the
    exact same lesson learned the hard way with a permission-denied bug
    around the same time — see find_orphaned_navidrome_entries). Worse,
    the delete used `rm -f`, which exits 0 even when the target doesn't
    exist — so a wrong path meant the real file was silently never
    touched while the response still reported success. Now reads the
    real path straight from the media_file table (one batched SQL
    query, like find_orphaned_navidrome_entries does) instead of
    trusting the API's convenience field.

    Shared by /cleanup/delete and /library/long-tracks/remove — returns
    (deleted_paths, failed_reasons)."""
    deleted = []
    failed = []

    if delete_files and ssh_cfg:
        real_paths = _nd_real_paths(ssh_cfg, track_ids)
        print(f"[cleanup] real paths from DB: {real_paths}", file=sys.stderr)

        for tid in track_ids:
            path = real_paths.get(tid)
            if not path:
                failed.append(f"{tid}: no path found in Navidrome's DB")
                continue
            full_path = path if path.startswith("/") else f"{ssh_cfg['music_path']}/{path}"
            # Confirm the file actually exists before claiming success —
            # rm -f exits 0 either way, which is exactly what let this
            # silently no-op before.
            check_cmd = _ssh_cmd(ssh_cfg, f"test -f {shlex.quote(full_path)} && echo yes || echo no")
            exists = subprocess.run(check_cmd, capture_output=True, text=True, timeout=10).stdout.strip() == "yes"
            if not exists:
                failed.append(f"{path}: file not found at {full_path}")
                continue
            rm_cmd = _ssh_cmd(ssh_cfg, f"rm -f -- {shlex.quote(full_path)}")
            result = subprocess.run(rm_cmd, capture_output=True, text=True, timeout=15)
            print(f"[cleanup] rm '{full_path}' -> rc={result.returncode} err={result.stderr}", file=sys.stderr)
            if result.returncode == 0:
                deleted.append(path)
            else:
                failed.append(f"{path}: {result.stderr}")

    print(f"[cleanup] Deleting {len(track_ids)} tracks, delete_files={delete_files}", file=sys.stderr)

    # A full scan marks the deleted files missing, then Navidrome removes those
    # rows itself (never a direct write to navidrome.db, see _nd_delete_missing).
    if track_ids:
        try:
            removed = _nd_delete_missing(cfg, ids=track_ids)
            print(f"[cleanup] Navidrome removed {removed} missing row(s)", file=sys.stderr)
        except Exception as e:
            print(f"[cleanup] Navidrome missing-file delete failed: {e}", file=sys.stderr)

    return deleted, failed


@app.route("/cleanup/delete", methods=["POST"])
def cleanup_delete():
    """Delete tracks from Navidrome and optionally from disk."""
    data = request.json
    track_ids = data.get("track_ids", [])
    delete_files = data.get("delete_files", True)

    if not track_ids:
        return jsonify({"error": "No track IDs provided"}), 400

    cfg = load_nd_config()
    ssh_cfg = load_ssh_config()

    if not cfg:
        return jsonify({"error": "Navidrome not configured"}), 400

    deleted, failed = _delete_tracks_from_navidrome(track_ids, ssh_cfg, cfg, delete_files)

    return jsonify({
        "deleted_files": len(deleted),
        "failed": len(failed),
        "failed_list": failed[:10],
    })


@app.route("/library/long-tracks", methods=["GET"])
def library_long_tracks():
    """Scan the whole Navidrome library for tracks longer than
    LONG_TRACK_THRESHOLD_SEC (15 min) — these are usually a Let's Play
    episode, a full album/OST rip, or a DJ mix that slipped past the
    download-time sanity checks (see spotidrome-wrong-track-bugs) — PLUS
    tracks Navidrome lists at exactly 0:00. A real audio file is never
    genuinely zero-length; a 0 duration means Navidrome's own scanner
    failed to read the file's duration at all (a truncated/corrupt
    download, or a tag it couldn't parse), which is just as worth a look
    as an implausibly long one — same review page, same whitelist/remove
    actions, just a different "reason" this file got flagged. Skips
    anything already whitelisted."""
    cfg = load_nd_config()
    if not cfg:
        return jsonify({"error": "Navidrome not configured"}), 400

    whitelist = load_long_track_whitelist()

    try:
        all_songs = []
        offset = 0
        main_library = _nd_main_library(cfg)   # not the Discover picks
        while True:
            data = nd_subsonic("search3", cfg=cfg,
                               query="", songCount=500, songOffset=offset,
                               albumCount=0, artistCount=0, **main_library)
            songs = data.get("searchResult3", {}).get("song", [])
            if not songs:
                break
            all_songs.extend(songs)
            if len(songs) < 500:
                break
            offset += 500

        long_tracks = []
        for s in all_songs:
            duration = s.get("duration", 0) or 0
            if duration == 0:
                reason = "zero_duration"
            elif duration > LONG_TRACK_THRESHOLD_SEC:
                reason = "long"
            else:
                continue
            if track_ignore_key(s.get("artist"), s.get("title")) in whitelist:
                continue
            long_tracks.append({
                "id": s["id"],
                "title": s.get("title", ""),
                "artist": s.get("artist", ""),
                "album": s.get("album", ""),
                "album_artist": s.get("albumArtist") or s.get("artist", ""),
                "duration": duration,
                "reason": reason,
                "bitRate": s.get("bitRate", 0),
                "path": s.get("path", ""),
            })
        # Longest first, then zero-duration entries grouped at the end.
        long_tracks.sort(key=lambda t: t["duration"], reverse=True)

        return jsonify({
            "total_scanned": len(all_songs),
            "threshold_sec": LONG_TRACK_THRESHOLD_SEC,
            "long_tracks": long_tracks,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/library/long-tracks/whitelist", methods=["POST"])
def library_long_tracks_whitelist():
    """Mark a track as a legitimately long one — it stops showing up in
    /library/long-tracks but is otherwise left completely alone (still
    playable, still re-downloadable, nothing deleted or blocked)."""
    data = request.json or {}
    artist, title = data.get("artist", ""), data.get("title", "")
    if not artist or not title:
        return jsonify({"error": "artist and title required"}), 400
    key = track_ignore_key(artist, title)
    whitelist = load_long_track_whitelist()
    whitelist[key] = {"artist": artist, "title": title, "added_at": datetime.utcnow().isoformat()}
    save_long_track_whitelist(whitelist)
    return jsonify({"status": "ok"})


@app.route("/library/long-tracks/remove", methods=["POST"])
def library_long_tracks_remove():
    """Delete a long track from Navidrome entirely — file on disk plus its
    media_file row, so no blank/ghost entry is left behind (same delete
    path as /cleanup/delete) — and add it to the permanent-ignore list so
    it's never re-downloaded by a future sync or manual retry."""
    data = request.json or {}
    track_id = data.get("id", "")
    artist, title = data.get("artist", ""), data.get("title", "")
    if not track_id or not artist or not title:
        return jsonify({"error": "id, artist and title required"}), 400

    cfg = load_nd_config()
    ssh_cfg = load_ssh_config()
    if not cfg:
        return jsonify({"error": "Navidrome not configured"}), 400

    deleted, failed = _delete_tracks_from_navidrome([track_id], ssh_cfg, cfg, delete_files=True)

    key = track_ignore_key(artist, title)
    ignored = load_ignored_tracks()
    ignored[key] = {
        "artist": artist, "title": title,
        "added_at": datetime.utcnow().isoformat(),
        "reason": "Removed via /library/long-tracks (over 15 min, or listed at 0:00)",
    }
    save_ignored_tracks(ignored)

    return jsonify({
        "status": "ok",
        "deleted_files": len(deleted),
        "failed": failed,
    })


# ─── Track match verification ──────────────────────────────────────────────
# fix_tags() overwrites a downloaded file's own title/artist tags with the
# *expected* metadata right after download — so once a wrong match slips
# through (see spotidrome-wrong-track-bugs), the library file itself no
# longer carries any trace of what it actually is. The one surviving clue
# is the "comment" tag, which fix_tags() sets to the actual source URL. This
# re-resolves that URL via yt-dlp and diffs the *real* video's title/artist
# against the library tag — the same checks _downloaded_file_looks_wrong()
# already runs at download time, just run again after the fact so it also
# catches tracks that were downloaded before that safety net existed.

TRACK_VERIFY_STATE_FILE       = "/root/.ssh/track_verify_state.json"
TRACK_MISMATCH_REPORT_FILE    = "/root/.ssh/track_mismatch_report.json"
TRACK_MISMATCH_WHITELIST_FILE = "/root/.ssh/track_mismatch_whitelist.json"
# Each check is a real yt-dlp network round-trip (a few seconds each) —
# capped per run for the same reason scan_and_dedupe_by_title caps itself
# (MAX_TITLE_DEDUPE_PER_RUN): keep one run's wall-clock predictable rather
# than one job blocking on the entire library. Re-run to keep going —
# already-verified tracks are cached and skipped on the next run.
MAX_VERIFY_CHECKS_PER_RUN = 300
# Bump this whenever _verify_track_against_source's rules change. The cache
# below is keyed on (path, comment) alone, which only tells you the *file*
# hasn't changed — not that it was checked with today's logic. Without this,
# a rule fix (like the channel/uploader false-positive fix below) would
# silently keep serving verdicts computed under the old, wrong rules for
# every track already cached, since its file and comment URL didn't change.
TRACK_VERIFY_LOGIC_VERSION = 3  # v3: an unresolvable lookup used to get silently cached as "ok" forever — now it isn't cached at all, see verify_tracks_worker

def load_track_verify_state():
    try:
        with open(TRACK_VERIFY_STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}

def save_track_verify_state(data):
    with open(TRACK_VERIFY_STATE_FILE, "w") as f:
        json.dump(data, f, indent=2)

def load_track_mismatch_report():
    try:
        with open(TRACK_MISMATCH_REPORT_FILE) as f:
            return json.load(f)
    except Exception:
        return {"last_run": None, "total_tracks": 0, "checked_this_run": 0,
                 "still_unverified": 0, "mismatches": []}

def save_track_mismatch_report(data):
    with open(TRACK_MISMATCH_REPORT_FILE, "w") as f:
        json.dump(data, f, indent=2)

def load_track_mismatch_whitelist():
    try:
        with open(TRACK_MISMATCH_WHITELIST_FILE) as f:
            return json.load(f)
    except Exception:
        return {}

def save_track_mismatch_whitelist(data):
    with open(TRACK_MISMATCH_WHITELIST_FILE, "w") as f:
        json.dump(data, f, indent=2)

# One SSH round-trip reads every track's tags at once — same idiom as
# _GENRE_SCAN_REMOTE_SCRIPT / _TITLE_DEDUPE_SCAN_SCRIPT, just pulling
# "comment" (the source URL) and album_artist as well.
_VERIFY_SCAN_SCRIPT = r'''
import json, os, sys
import mutagen
from mutagen.flac import FLAC
from mutagen.id3 import ID3, error as ID3Error

MUSIC = sys.argv[1]
out = []
for root, dirs, files in os.walk(MUSIC):
    for f in files:
        p = os.path.join(root, f)
        try:
            if f.endswith(".flac"):
                tags = FLAC(p)
                title = (tags.get("title") or [""])[0]
                artist = (tags.get("artist") or [""])[0]
                album_artist = (tags.get("albumartist") or [""])[0]
                comment = (tags.get("comment") or [""])[0]
                duration = tags.info.length if tags.info else 0
            elif f.endswith(".mp3"):
                tags = ID3(p)
                title = str(tags.get("TIT2", ""))
                artist = str(tags.get("TPE1", ""))
                album_artist = str(tags.get("TPE2", ""))
                comm = tags.getall("COMM")
                comment = str(comm[0]) if comm else ""
                duration = mutagen.File(p).info.length
            else:
                continue
        except Exception:
            continue
        if title and artist:
            out.append({"path": p, "title": title, "artist": artist,
                        "album_artist": album_artist, "comment": comment,
                        "duration": duration or 0,
                        "album": os.path.basename(os.path.dirname(p))})
print(json.dumps(out))
'''

def _lookup_source_identity(url, timeout=20):
    """Ask yt-dlp what a source URL actually is (title/artist/description),
    without downloading it — mirrors lookup_real_album()'s pattern."""
    if not url:
        return None
    try:
        cmd = ["yt-dlp", "--dump-json", "--no-playlist", "--skip-download",
               "--socket-timeout", "10", url]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if result.returncode != 0 or not result.stdout.strip():
            return None
        return json.loads(result.stdout.strip().split("\n")[0])
    except Exception:
        return None

def _verify_track_against_source(title, artist, comment_url):
    """Returns (status, reason). status is 'ok' (verified, no mismatch),
    'mismatch' (verified, and it's wrong — reason set), or 'unresolvable'
    (has a source URL but couldn't resolve it right now — dead link,
    network hiccup, rate limit, etc.). Callers must NOT cache
    'unresolvable' as a permanent verdict, unlike the other two — a
    transient failure today says nothing about whether it'd resolve fine
    on a later run, and caching it as settled would silently stop this
    track from ever being re-checked.

    Deliberately mirrors _downloaded_file_looks_wrong()'s exact signals —
    not looser ones — just fed freshly-refetched source metadata instead of
    the originally-embedded tags fix_tags() already overwrote on disk. In
    particular: only yt-dlp's own dedicated 'artist' field counts as ground
    truth for the artist check, same as that function only trusts the
    file's --add-metadata-embedded artist tag — NOT a channel/uploader
    name, which is an upload *account*, not a performer credit, and falling
    back to it produced real false positives in testing (a legitimate,
    correctly-tagged song re-uploaded by some unrelated compilation/fan
    channel still isn't 'by' that channel). Absent is not evidence of
    anything either way — only a confident mismatch rejects."""
    info = _lookup_source_identity(comment_url)
    if not info:
        return "unresolvable", None

    real_title = info.get("track") or info.get("title") or ""
    real_artist = (info.get("artist") or "").strip()
    real_desc = info.get("description") or ""

    if _looks_like_non_music(f"{real_title} {real_desc}", title):
        return "mismatch", (f"the source video's own title/description looks like non-music content "
                             f"(podcast, let's play, walkthrough, full compilation, etc.), not '{title}'")
    if real_artist and not _artist_ok([real_artist], artist):
        return "mismatch", (f"the source video's own artist tag is '{real_artist}', not '{artist}' — "
                             f"almost certainly a different artist's same-titled song")
    return "ok", None

def verify_tracks_worker(job_id):
    with job_lock:
        jobs[job_id]["status"] = "running"

    ssh_cfg = load_ssh_config()
    if not ssh_cfg:
        with job_lock:
            jobs[job_id]["log"].append("✗ SSH not configured")
            jobs[job_id]["status"] = "done"
        return

    with job_lock:
        jobs[job_id]["current_track"] = "Reading tags for every track on the Navidrome host…"
    scan_cmd = _ssh_cmd(ssh_cfg, f"{_remote_python(ssh_cfg)} -c {shlex.quote(_VERIFY_SCAN_SCRIPT)} {shlex.quote(ssh_cfg['music_path'])}")
    try:
        result = _run_remote_scan(scan_cmd, timeout=REMOTE_SCAN_TIMEOUT)
        if result.returncode != 0:
            raise ValueError(result.stderr[-500:])
        files = json.loads(result.stdout.strip() or "[]")
    except Exception as e:
        with job_lock:
            jobs[job_id]["log"].append(f"✗ Failed to scan library: {_scan_error(e)}")
            jobs[job_id]["status"] = "done"
        return

    whitelist = load_track_mismatch_whitelist()
    state = load_track_verify_state()

    with job_lock:
        jobs[job_id]["total"] = len(files)
        jobs[job_id]["log"].append(f"📚 {len(files)} track(s) on disk — verifying each against its recorded source…")

    mismatches = []
    checked_this_run = 0
    still_unverified = 0

    for i, f in enumerate(files):
        with job_lock:
            if jobs[job_id].get("cancel_requested"):
                jobs[job_id]["log"].append(f"🛑 Cancelled ({i}/{len(files)} scanned)")
                jobs[job_id]["status"] = "done"
                jobs[job_id]["current_track"] = None
                save_jobs()
                return
            jobs[job_id]["current"] = i + 1
            jobs[job_id]["current_track"] = f"{f['artist']} - {f['title']}"

        if track_ignore_key(f["artist"], f["title"]) in whitelist:
            continue

        cached = state.get(f["path"])
        if (cached and cached.get("comment") == f.get("comment")
                and cached.get("logic_version") == TRACK_VERIFY_LOGIC_VERSION):
            # Already checked this exact file against this exact source
            # under today's rules — nothing has changed since, so don't
            # spend another yt-dlp round-trip re-confirming the same answer.
            if cached.get("verdict") == "mismatch" and cached.get("entry"):
                mismatches.append(cached["entry"])
            continue

        if not f.get("comment"):
            # No source URL recorded at all (e.g. the Subspace Sequence
            # case) — nothing to check, and that's a stable fact about the
            # file, not a network call, so it's free: cache it and move on
            # without touching this run's yt-dlp-call budget.
            state[f["path"]] = {"comment": None, "verdict": "ok",
                                 "logic_version": TRACK_VERIFY_LOGIC_VERSION,
                                 "checked_at": datetime.utcnow().isoformat()}
            continue

        if checked_this_run >= MAX_VERIFY_CHECKS_PER_RUN:
            still_unverified += 1
            continue

        status, reason = _verify_track_against_source(f["title"], f["artist"], f["comment"])
        checked_this_run += 1

        if status == "unresolvable":
            # Don't cache — a dead/rate-limited/flaky lookup today doesn't
            # mean anything about tomorrow, and caching it as settled would
            # silently stop this track from ever being re-checked.
            continue
        elif status == "mismatch":
            entry = {
                "path": f["path"], "title": f["title"], "artist": f["artist"],
                "album": f["album"], "album_artist": f.get("album_artist") or f["artist"],
                "duration_ms": int((f.get("duration") or 0) * 1000),
                "comment": f.get("comment"), "reason": reason,
            }
            state[f["path"]] = {"comment": f.get("comment"), "verdict": "mismatch", "entry": entry,
                                 "logic_version": TRACK_VERIFY_LOGIC_VERSION,
                                 "checked_at": datetime.utcnow().isoformat()}
            mismatches.append(entry)
            with job_lock:
                jobs[job_id]["log"].append(f"⚠ {f['artist']} - {f['title']}: {reason}")
        else:  # ok
            state[f["path"]] = {"comment": f.get("comment"), "verdict": "ok",
                                 "logic_version": TRACK_VERIFY_LOGIC_VERSION,
                                 "checked_at": datetime.utcnow().isoformat()}

        if checked_this_run % 20 == 0:
            save_track_verify_state(state)  # checkpoint periodically so a crash mid-run doesn't lose progress

    save_track_verify_state(state)
    save_track_mismatch_report({
        "last_run": datetime.utcnow().isoformat(),
        "total_tracks": len(files),
        "checked_this_run": checked_this_run,
        "still_unverified": still_unverified,
        "mismatches": mismatches,
    })

    with job_lock:
        jobs[job_id]["status"] = "done"
        jobs[job_id]["current_track"] = None
        jobs[job_id]["downloaded"] = len(mismatches)
        msg = f"✅ Verified {checked_this_run} track(s) this run — {len(mismatches)} mismatch(es) on record."
        if still_unverified:
            msg += f" {still_unverified} track(s) still unchecked — run again to continue."
        jobs[job_id]["log"].append(msg)

def _sql_quote(s):
    """Escape a value for embedding as a SQLite string literal (doubling
    embedded single quotes) — unlike the Navidrome-generated ids used
    elsewhere in this file, a raw filesystem path can legitimately contain
    a quote (e.g. \"King Bowser's Might\"), so it can't be interpolated
    unescaped into SQL text."""
    return "'" + str(s).replace("'", "''") + "'"

def _delete_track_by_path(path, ssh_cfg, cfg):
    """Delete one track from Navidrome by its literal on-disk path — used
    where a raw filesystem/tag scan already found the exact file (so there's
    no Subsonic song id to key off, unlike _delete_tracks_from_navidrome).
    Same file-then-DB-row delete plus full rescan."""
    if not ssh_cfg:
        return False, "SSH not configured"
    check_cmd = _ssh_cmd(ssh_cfg, f"test -f {shlex.quote(path)} && echo yes || echo no")
    exists = subprocess.run(check_cmd, capture_output=True, text=True, timeout=10).stdout.strip() == "yes"
    if exists:
        rm_cmd = _ssh_cmd(ssh_cfg, f"rm -f -- {shlex.quote(path)}")
        result = subprocess.run(rm_cmd, capture_output=True, text=True, timeout=15)
        if result.returncode != 0:
            return False, f"rm failed: {result.stderr.strip()}"
    if cfg:
        try:
            _nd_delete_missing(cfg, paths=[path])
        except Exception as e:
            return False, f"Navidrome couldn't remove the missing file: {e}"
    return True, None

@app.route("/library/verify-tracks", methods=["POST"])
def library_verify_tracks():
    """Kick off a background scan that re-checks every track's tags against
    its own recorded source (see the section comment above)."""
    ssh_cfg = load_ssh_config()
    if not ssh_cfg:
        return jsonify({"error": "SSH not configured"}), 400
    job_id = f"verify_tracks_{int(time.time()*1000)}"
    with job_lock:
        jobs[job_id] = {"id": job_id, "playlist": "[Verify] Library", "status": "pending",
                        "total": 0, "current": 0, "downloaded": 0, "failed": 0,
                        "nd_synced": None, "nd_missing": None, "current_track": None, "log": []}
    threading.Thread(target=verify_tracks_worker, args=(job_id,), daemon=True).start()
    return jsonify({"job_id": job_id})

@app.route("/library/mismatched-tracks", methods=["GET"])
def library_mismatched_tracks():
    """Return the most recent verify scan's results — doesn't re-scan
    (that's what /library/verify-tracks is for), just serves the saved
    report, filtered against whatever's been whitelisted since."""
    report = load_track_mismatch_report()
    whitelist = load_track_mismatch_whitelist()
    mismatches = [m for m in report.get("mismatches", [])
                  if track_ignore_key(m.get("artist"), m.get("title")) not in whitelist]
    return jsonify({**report, "mismatches": mismatches})

@app.route("/library/mismatched-tracks/whitelist", methods=["POST"])
def library_mismatched_tracks_whitelist():
    """Mark a flagged track as a false positive — hides it from future
    reports without touching the file or blocking anything."""
    data = request.json or {}
    artist, title = data.get("artist", ""), data.get("title", "")
    if not artist or not title:
        return jsonify({"error": "artist and title required"}), 400
    key = track_ignore_key(artist, title)
    whitelist = load_track_mismatch_whitelist()
    whitelist[key] = {"artist": artist, "title": title, "added_at": datetime.utcnow().isoformat()}
    save_track_mismatch_whitelist(whitelist)
    return jsonify({"status": "ok"})

@app.route("/library/mismatched-tracks/remove", methods=["POST"])
def library_mismatched_tracks_remove():
    """Delete a flagged track outright (file + its media_file row, no
    orphaned entry) and blocklist it — for cases with no legitimate
    single-song replacement to flag-wrong to instead (same call as
    /track/flag-wrong otherwise handles)."""
    data = request.json or {}
    path = data.get("path", "")
    artist, title = data.get("artist", ""), data.get("title", "")
    if not path or not artist or not title:
        return jsonify({"error": "path, artist and title required"}), 400

    cfg = load_nd_config()
    ssh_cfg = load_ssh_config()
    ok, err = _delete_track_by_path(path, ssh_cfg, cfg)

    key = track_ignore_key(artist, title)
    ignored = load_ignored_tracks()
    ignored[key] = {
        "artist": artist, "title": title,
        "added_at": datetime.utcnow().isoformat(),
        "reason": "Removed as a mismatched track via /library/mismatched-tracks",
    }
    save_ignored_tracks(ignored)

    return jsonify({"status": "ok" if ok else "partial", "error": err})


# ─── App update check ────────────────────────────────────────────────────────
# Settings > "Check for updates": compares the commit this image was built from
# (APP_COMMIT, a build arg set by the Docker images workflow / docker-compose)
# with the newest commit on GitHub. It only tells you; updating is one command
# on the host (a container can't safely replace itself).
APP_COMMIT = os.environ.get("APP_COMMIT", "").strip()
UPDATE_REPO = os.environ.get("UPDATE_REPO", "Lun-Astra/SpotiDrome").strip()
UPDATE_COMMAND = "docker compose pull && docker compose up -d"
# Update now (Settings): the updater service does it - see updater/updater.sh.
UPDATE_REQUEST_FILE   = "/root/.ssh/update_request.json"
UPDATE_STATUS_FILE    = "/root/.ssh/update_status.json"
UPDATE_LOG_FILE       = "/root/.ssh/update.log"
UPDATER_HEARTBEAT_FILE = "/root/.ssh/updater_heartbeat"

def updater_running():
    try:
        with open(UPDATER_HEARTBEAT_FILE) as f:
            return time.time() - int(f.read().strip()) < 30
    except Exception:
        return False
_update_cache = {"at": 0.0, "data": None}


def _github_json(path):
    r = http.get(f"https://api.github.com/repos/{UPDATE_REPO}{path}", timeout=10,
                 headers={"Accept": "application/vnd.github+json", "User-Agent": "SpotiDrome-update-check"})
    r.raise_for_status()
    return r.json()


@app.route("/update/check")
def update_check():
    now = time.time()
    # GitHub allows 60 anonymous API calls an hour; the button needn't hit it every click.
    if _update_cache["data"] and now - _update_cache["at"] < 300 and request.args.get("force") != "1":
        return jsonify(_update_cache["data"])
    data = {"current": APP_COMMIT[:7] or None, "repo": UPDATE_REPO, "command": UPDATE_COMMAND,
            "updater": updater_running()}
    try:
        head = _github_json("/commits/main")
        data["latest"] = head["sha"][:7]
        data["latest_date"] = head["commit"]["committer"]["date"]
        if not APP_COMMIT:
            data["status"] = "unknown"   # built without APP_COMMIT (e.g. an old local build)
        elif head["sha"].startswith(APP_COMMIT):
            data["status"] = "up_to_date"
        else:
            try:
                cmp = _github_json(f"/compare/{APP_COMMIT}...{head['sha']}")
            except http.HTTPError as e:
                if e.response is not None and e.response.status_code == 404:
                    cmp = None   # this build's commit isn't on GitHub (any more)
                else:
                    raise
            if cmp is None:
                data["status"] = "unknown"
            elif cmp.get("ahead_by", 0) == 0:
                data["status"] = "up_to_date"
            else:
                data["status"] = "update_available"
                data["behind_by"] = cmp["ahead_by"]
                data["changes"] = [c["commit"]["message"].split("\n", 1)[0]
                                   for c in reversed(cmp.get("commits", []))][:8]
    except Exception as e:
        data["status"] = "error"
        data["error"] = f"Couldn't reach GitHub: {e}"
    _update_cache.update(at=now, data=data)
    return jsonify(data)


@app.route("/update/run", methods=["POST"])
def update_run():
    if not updater_running():
        return jsonify({"error": "The updater isn't running. Start it once on the server with: "
                                 "docker compose pull && docker compose up -d"}), 503
    st = _read_update_status()
    if st.get("state") == "running" and time.time() - st.get("at", 0) < 1800:
        return jsonify({"status": "already running"})
    with open(UPDATE_REQUEST_FILE, "w") as f:
        json.dump({"at": time.time(), "by": (g.who or {}).get("user") or (g.who or {}).get("key_name")}, f)
    with open(UPDATE_STATUS_FILE, "w") as f:
        json.dump({"state": "requested", "at": int(time.time()), "message": "Waiting for the updater…"}, f)
    _update_cache.update(at=0, data=None)
    return jsonify({"status": "started"})

def _read_update_status():
    try:
        with open(UPDATE_STATUS_FILE) as f:
            return json.load(f)
    except Exception:
        return {}

@app.route("/update/status")
def update_status():
    try:
        with open(UPDATE_LOG_FILE) as f:
            log = f.read().splitlines()[-40:]
    except Exception:
        log = []
    return jsonify({**_read_update_status(), "log": log, "current": APP_COMMIT[:7] or None,
                    "updater": updater_running()})


# ─── yt-dlp management ───────────────────────────────────────────────────────

@app.route("/ytdlp/version")
def ytdlp_version():
    try:
        result = subprocess.run(["yt-dlp", "--version"], capture_output=True, text=True, timeout=10)
        return jsonify({"version": result.stdout.strip()})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/ytdlp/update", methods=["POST"])
def ytdlp_update():
    # yt-dlp is pip-installed in the image, so `yt-dlp -U` refuses to update
    # itself ("You installed yt-dlp with pip ... Use that to update").
    try:
        before = subprocess.run(["yt-dlp", "--version"], capture_output=True, text=True, timeout=10).stdout.strip()
        result = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--upgrade", "--quiet",
             "--disable-pip-version-check", "--root-user-action=ignore",
             "yt-dlp", "bgutil-ytdlp-pot-provider"],
            capture_output=True, text=True, timeout=300
        )
        after = subprocess.run(["yt-dlp", "--version"], capture_output=True, text=True, timeout=10).stdout.strip()
        output = (result.stdout + result.stderr).strip()
        if result.returncode != 0:
            return jsonify({"error": output or f"pip exited with code {result.returncode}"}), 500
        summary = f"Updated yt-dlp {before} → {after}" if after != before else f"yt-dlp {after} is already the latest version"
        return jsonify({"status": "ok", "output": "\n".join(filter(None, [summary, output]))})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# ─── Cookies management ───────────────────────────────────────────────────────

COOKIES_FILE = "/root/.ssh/yt_cookies.txt"

@app.route("/cookies/status")
def cookies_status():
    exists = os.path.exists(COOKIES_FILE)
    if exists:
        size = os.path.getsize(COOKIES_FILE)
        mtime = os.path.getmtime(COOKIES_FILE)
        from datetime import datetime
        modified = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M")
        return jsonify({"configured": True, "size": size, "modified": modified})
    return jsonify({"configured": False})

@app.route("/cookies/upload", methods=["POST"])
def cookies_upload():
    data = request.json
    content_str = data.get("content", "").strip()
    if not content_str:
        return jsonify({"error": "No cookie content provided"}), 400
    if "youtube" not in content_str.lower() and "HTTP Cookie" not in content_str and "# Netscape" not in content_str:
        return jsonify({"error": "Doesn\'t look like a valid Netscape cookie file"}), 400
    with open(COOKIES_FILE, "w") as f:
        f.write(content_str)
    return jsonify({"status": "ok"})

@app.route("/cookies/delete", methods=["DELETE"])
def cookies_delete():
    try:
        if os.path.exists(COOKIES_FILE):
            os.remove(COOKIES_FILE)
        return jsonify({"status": "ok"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# ─── Ignored tracks ─────────────────────────────────────────────────────────

@app.route("/tracked/ignored", methods=["GET"])
def list_ignored_tracks():
    return jsonify(load_ignored_tracks())

@app.route("/tracked/ignored", methods=["POST"])
def add_ignored_track():
    data = request.json or {}
    artist, title = data.get("artist", ""), data.get("title", "")
    if not artist or not title:
        return jsonify({"error": "artist and title required"}), 400
    key = track_ignore_key(artist, title)
    ignored = load_ignored_tracks()
    ignored[key] = {"artist": artist, "title": title, "added_at": datetime.utcnow().isoformat()}
    save_ignored_tracks(ignored)
    return jsonify({"status": "ok", "key": key})

@app.route("/tracked/ignored", methods=["DELETE"])
def remove_ignored_track():
    data = request.json or {}
    artist, title = data.get("artist", ""), data.get("title", "")
    if not artist or not title:
        return jsonify({"error": "artist and title required"}), 400
    key = track_ignore_key(artist, title)
    ignored = load_ignored_tracks()
    ignored.pop(key, None)
    save_ignored_tracks(ignored)
    return jsonify({"status": "ok"})

# ─── Failed downloads (manual-retry) ───────────────────────────────────────────

@app.route("/failed")
def list_failed_tracks_route():
    data = load_failed_tracks()
    result = [{**entry, "key": key} for key, entry in data.items()
              if not is_track_ignored(entry.get("artist"), entry.get("name"))]
    result.sort(key=lambda e: e.get("last_attempt") or "", reverse=True)
    return jsonify(result)

@app.route("/failed/dismiss", methods=["POST"])
def dismiss_failed_track():
    key = (request.json or {}).get("key", "")
    if not key:
        return jsonify({"error": "key required"}), 400
    with failed_tracks_lock:
        data = load_failed_tracks()
        data.pop(key, None)
        save_failed_tracks(data)
    return jsonify({"status": "ok"})

def _download_and_replace_track(artist, title, album, album_artist, duration_ms,
                                 playlist_name, url, ssh_cfg, nd_cfg,
                                 delete_existing_remote=False):
    """Download `url`, validate it actually looks like the expected track,
    tag it, and sync it to Navidrome. Shared by /failed/retry (retrying a
    recorded failure) and /track/flag-wrong (replacing a track that's
    already in the library — the download looked successful at the time,
    it just turned out to be the wrong audio, e.g. a title collision with a
    different song). Returns a plain dict, ready to jsonify."""
    album = album or "Unknown Album"
    # Only add the song to a playlist the caller named; a plain replace used to
    # collect every song in a separate "Manual Downloads" playlist.
    sync_playlist = bool(playlist_name)
    playlist_name = playlist_name or "Manual Downloads"
    local_dir = os.path.join(DOWNLOAD_DIR, sanitize(playlist_name))
    album_dir = os.path.join(local_dir, sanitize(album))
    os.makedirs(album_dir, exist_ok=True)
    filename = sanitize(f"{artist} - {title}")
    out_template = os.path.join(album_dir, f"{filename}.%(ext)s")

    tmp_job_id = f"manual_retry_{int(time.time()*1000)}"
    with job_lock:
        jobs[tmp_job_id] = {"id": tmp_job_id, "playlist": f"[Manual retry] {playlist_name}",
                            "status": "running", "total": 1, "current": 1,
                            "downloaded": 0, "failed": 0, "nd_synced": None, "nd_missing": None,
                            "current_track": f"{artist} - {title}", "log": []}

    is_youtube_url = "youtube.com" in url or "youtu.be" in url
    use_cookies = is_youtube_url and os.path.exists(COOKIES_FILE)
    rc, killed, stdout, stderr = _download_via_yt_dlp(
        url, out_template, tmp_job_id, f"{artist} - {title}", use_cookies=use_cookies)

    if use_cookies and killed is None and rc != 0 and "403" in (stderr or ""):
        with job_lock:
            jobs[tmp_job_id]["log"].append("↻ Retrying without cookies after 403")
        rc, killed, stdout, stderr = _download_via_yt_dlp(
            url, out_template, tmp_job_id, f"{artist} - {title}", use_cookies=False)

    used_android_fallback = False
    if is_youtube_url and killed is None and rc != 0 and "403" in (stderr or ""):
        used_android_fallback = True
        with job_lock:
            jobs[tmp_job_id]["log"].append("↻ Retrying via android client (lower quality) after repeated 403")
        rc, killed, stdout, stderr = _download_via_yt_dlp(
            url, out_template, tmp_job_id, f"{artist} - {title}", use_cookies=False, player_client="android")

    with job_lock:
        jobs[tmp_job_id]["status"] = "done"

    if killed == "timeout":
        return {"success": False, "message": "Download timed out after 30s"}
    if killed == "skipped":
        return {"success": False, "message": "Download was skipped"}
    if rc != 0:
        reason = _extract_yt_dlp_error(stderr) or f"yt-dlp exited with code {rc}"
        return {"success": False, "message": reason}

    flac_path = out_template.replace(".%(ext)s", ".flac")
    if not os.path.exists(flac_path):
        return {"success": False, "message": "File missing after download"}

    # The link was pasted by hand, so it's trusted (#6): the automatic checks
    # (non-music content, artist tag, duration) only add a note, they don't reject.
    wrong_reason = _downloaded_file_looks_wrong(flac_path, title, duration_ms, expected_artist=artist)
    if wrong_reason:
        with job_lock:
            jobs[tmp_job_id]["log"].append(f"⚠ Pasted link kept although {wrong_reason}: {artist} - {title}")

    # Unlike a failed download (nothing to overwrite), a flagged-wrong track
    # already has a file sitting in Navidrome under this exact name — delete
    # it before uploading the new one (only now that the download worked, so
    # a failed one keeps the old file), so a stale Navidrome DB row doesn't
    # survive alongside the new one if the filename ever ends up differing.
    kept = {}
    if delete_existing_remote and ssh_cfg:
        remote_path = f"{ssh_cfg['music_path']}/{sanitize(album)}/{filename}.flac"
        # Keep the old file's place in its album: a replacement used to come
        # back without a track number (showing as track 0, first in the album).
        kept = _read_remote_album_tags(ssh_cfg, remote_path)
        if kept:
            with job_lock:
                jobs[tmp_job_id]["log"].append(f"↺ Keeping album tags of the old file: {kept}")
        rm_cmd = _ssh_cmd(ssh_cfg, f"rm -f -- {shlex.quote(remote_path)}")
        result = subprocess.run(rm_cmd, capture_output=True, text=True, timeout=15)
        with job_lock:
            jobs[tmp_job_id]["log"].append(f"🗑 Removed existing file at {remote_path}")
        print(f"[flag-wrong] rm '{remote_path}' -> rc={result.returncode} err={result.stderr}", file=sys.stderr)

    source_url = extract_resolved_url(stdout) or url
    genre = lookup_genre(artist)
    fix_tags(flac_path, title, artist, album, album_artist=album_artist,
             source_url=source_url, genre=genre,
             track_number=kept.get("tracknumber"), disc_number=kept.get("discnumber"),
             spotify_album_id=kept.get("spotify_album_id"), isrc=kept.get("isrc"))
    new_album, flac_path = maybe_correct_album(
        flac_path, title, artist, album, playlist_name, source_url, local_dir, album_artist=album_artist)

    synced_to_navidrome = False
    if ssh_cfg:
        retried_track = {"id": None, "name": title, "artist": artist, "album": new_album,
                          "album_artist": album_artist, "duration_ms": duration_ms,
                          "image": None, "source_url": source_url}
        batch_upload_and_cleanup(local_dir, ssh_cfg, nd_cfg, playlist_name, [retried_track], tmp_job_id,
                                 sync_playlist=sync_playlist)
        synced_to_navidrome = True

    clear_failed_track(artist, title)
    _trust_pasted_track(artist, title)
    with job_lock:
        jobs[tmp_job_id]["downloaded"] = 1

    message = f"Downloaded (album: {new_album})"
    message += " and synced to Navidrome" if synced_to_navidrome else " — no SSH configured, file left in local storage"
    if used_android_fallback:
        message += " — ⚠ lower quality (android fallback after repeated YouTube 403s)"
    if wrong_reason:
        message += f" — note: {wrong_reason}, kept because you pasted this link"
    return {"success": True, "message": message}

_READ_ALBUM_TAGS_SCRIPT = r"""
import json, sys
from mutagen import File
t = File(sys.argv[1])
out = {}
if t is not None and t.tags is not None:
    for k in ("tracknumber", "discnumber", "spotify_album_id", "isrc"):
        v = (t.tags.get(k) or [""])[0]
        if v:
            out[k] = str(v).split("/")[0].strip() if k in ("tracknumber", "discnumber") else str(v)
print(json.dumps(out))
"""

def _read_remote_album_tags(ssh_cfg, remote_path):
    """Track/disc number, Spotify album ID and ISRC of a file on the
    Navidrome host ({} if it's missing or unreadable)."""
    cmd = _ssh_cmd(ssh_cfg, f"python3 -c {shlex.quote(_READ_ALBUM_TAGS_SCRIPT)} {shlex.quote(remote_path)}")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        return json.loads(r.stdout.strip().splitlines()[-1]) if r.returncode == 0 and r.stdout.strip() else {}
    except Exception as e:
        print(f"[flag-wrong] reading tags of '{remote_path}' failed: {e}", file=sys.stderr)
        return {}

def _trust_pasted_track(artist, title):
    """A track replaced from a hand-pasted link isn't checked by Verify
    Tracks again (#6): it goes on the mismatch whitelist and off the
    current report."""
    key = track_ignore_key(artist, title)
    whitelist = load_track_mismatch_whitelist()
    whitelist[key] = {"artist": artist, "title": title, "added_at": datetime.utcnow().isoformat(),
                      "reason": "pasted link"}
    save_track_mismatch_whitelist(whitelist)
    report = load_track_mismatch_report()
    kept = [m for m in report.get("mismatches", [])
            if track_ignore_key(m.get("artist", ""), m.get("title", "")) != key]
    if len(kept) != len(report.get("mismatches", [])):
        report["mismatches"] = kept
        save_track_mismatch_report(report)

@app.route("/failed/retry", methods=["POST"])
def retry_failed_track():
    body = request.json or {}
    key = body.get("key", "")
    url = (body.get("url") or "").strip()
    if not key or not url:
        return jsonify({"error": "key and url required"}), 400

    entry = load_failed_tracks().get(key)
    if not entry:
        return jsonify({"error": "Unknown failed track (it may already be resolved)"}), 404

    result = _download_and_replace_track(
        entry.get("artist", ""), entry.get("name", ""), entry.get("album"),
        entry.get("album_artist"), entry.get("duration_ms", 0),
        entry.get("playlist_name"), url,
        load_ssh_config(), load_nd_config(), delete_existing_remote=False)
    return jsonify(result)

@app.route("/track/flag-wrong", methods=["POST"])
def flag_wrong_track():
    """Replace a track that's already in the library but turned out to be
    the wrong audio under a correct-looking name — most often a title
    collision with a different artist's or soundtrack's same-titled song
    (see the title-collision checks above). Unlike /failed/retry, this track was never a recorded
    failure — the original download looked successful — so the caller
    supplies the track's own expected metadata directly instead of a
    failed_tracks key, and the existing file gets deleted up front rather
    than merely overwritten."""
    body = request.json or {}
    artist = (body.get("artist") or "").strip()
    title = (body.get("name") or "").strip()
    url = (body.get("url") or "").strip()
    if not artist or not title or not url:
        return jsonify({"error": "artist, name and url required"}), 400

    result = _download_and_replace_track(
        artist, title, body.get("album"), body.get("album_artist"),
        body.get("duration_ms", 0), body.get("playlist_name"), url,
        load_ssh_config(), load_nd_config(), delete_existing_remote=True)
    return jsonify(result)

# ─── Sync health routes ────────────────────────────────────────────────────────

@app.route("/health/dead-links")
def health_dead_links():
    return jsonify(load_dead_links())

@app.route("/health/duplicate-report")
def health_duplicate_report():
    return jsonify(load_duplicate_report())

@app.route("/health/summary")
def health_summary():
    tracked = load_tracked()
    sync_health = load_sync_health()
    dead_links = load_dead_links()

    playlists = []
    for playlist_id, info in tracked.items():
        health = sync_health.get(info.get("id") or playlist_id, {})
        playlists.append({
            "id": playlist_id,
            "name": info.get("name") + (f" ({info['owner']})" if info.get("owner") else ""),
            "last_synced": info.get("last_synced"),
            "last_status": health.get("last_status", "unknown"),
            "downloaded": health.get("downloaded"),
            "failed": health.get("failed"),
            "dead_link_count": len(dead_links.get(playlist_id, [])),
        })

    unknown_album_count = None
    nd_cfg = load_nd_config()
    if nd_cfg:
        try:
            data = nd_subsonic("search3", cfg=nd_cfg, query="Unknown Album",
                               songCount=500, albumCount=0, artistCount=0)
            songs = data.get("searchResult3", {}).get("song", [])
            unknown_album_count = sum(1 for s in songs if s.get("album", "").strip().lower() == "unknown album")
        except Exception:
            unknown_album_count = None

    return jsonify({
        "playlists": playlists,
        "unknown_album_count": unknown_album_count,
        "duplicate_report": load_duplicate_report(),
        "title_duplicate_report": load_title_duplicate_report(),
    })

# ─── Fill in Track Numbers ────────────────────────────────────────────────────
# Tracks downloaded before track numbers were tagged (and tracks from sources
# without them) have none. This looks each album up - Spotify first, else the
# YT Music album of a track's own source video - and writes official track and
# disc numbers. Safety rules (learned from the first library-wide run):
# the album name must match exactly (normalized) and the title too; one source
# per album (YT Music flattens multi-disc albums, so it's never mixed with
# Spotify); two different songs getting the same number -> both skipped;
# existing numbers are never overwritten; albums are grouped by folder+album,
# not album artist (older files may lack that tag).
_TN_INVENTORY_SCRIPT = r"""
import os, json, sys
from mutagen.flac import FLAC
root = sys.argv[1]; out = []
for dp, dn, fn in os.walk(root):
    for f in fn:
        if not f.lower().endswith(".flac"): continue
        p = os.path.join(dp, f)
        try:
            t = FLAC(p); g = lambda k: (t.get(k) or [""])[0]
            if g("tracknumber") and g("spotify_album_id"): continue
            out.append([os.path.relpath(p, root), g("album"), g("albumartist"), g("artist"), g("title"), g("comment") or g("purl"), bool(g("tracknumber"))])
        except Exception:
            pass
json.dump(out, sys.stdout)
"""
_TN_WRITE_SCRIPT = r"""
import os, json, sys
from mutagen.flac import FLAC
root = sys.argv[1]; plan = json.load(sys.stdin); n = 0
for rel, (disc, num, aid) in plan.items():
    try:
        t = FLAC(os.path.join(root, rel)); changed = False
        if num and not (t.get("tracknumber") or [""])[0]:
            t["tracknumber"] = [str(num)]; changed = True
            if disc: t["discnumber"] = [str(disc)]
        if aid and not (t.get("spotify_album_id") or [""])[0]:
            t["spotify_album_id"] = [aid]; changed = True
        if changed: t.save(); n += 1
    except Exception:
        pass
print(n)
"""

def _tn_norm(s):
    s = re.sub(r"\s*[\(\[]\s*(feat\.?|ft\.?|with|prod\.?)\b[^\)\]]*[\)\]]", "", s or "", flags=re.I)
    s = re.sub(r"\s+-\s+(feat\.?|ft\.?)\s.*$", "", s, flags=re.I)
    return re.sub(r"[\W_]+", " ", s.lower()).strip()


def _tn_video_id(src):
    m = re.search(r"(?:v=|youtu\.be/)([\w-]{11})", src or "")
    return m.group(1) if m else None


def tracknumber_worker(job_id):
    def log(msg):
        with job_lock:
            jobs[job_id]["log"].append(msg)
    with job_lock:
        jobs[job_id]["status"] = "running"
    try:
        ssh_cfg = load_ssh_config()
        cmd = _ssh_cmd(ssh_cfg, f"{_remote_python(ssh_cfg)} -c {shlex.quote(_TN_INVENTORY_SCRIPT)} {shlex.quote(ssh_cfg['music_path'])}")
        result = _run_remote_scan(cmd, timeout=REMOTE_SCAN_TIMEOUT)
        if result.returncode != 0:
            raise RuntimeError(result.stderr[-300:] or "inventory failed")
        rows = json.loads(result.stdout or "[]")
        groups = {}
        for rel, album, albumartist, artist, title, src, numbered in rows:
            if album.strip().lower() in BAD_ALBUM_VALUES:
                continue
            groups.setdefault((rel.rsplit("/", 1)[0] if "/" in rel else "", album), []).append(
                {"rel": rel, "albumartist": albumartist, "artist": artist, "title": title, "src": src, "numbered": numbered})
        log(f"ℹ {len(rows)} track(s) without a track number or album ID in {len(groups)} album(s)")
        with job_lock:
            jobs[job_id]["total"] = len(groups)
        sp, _url = get_sp(no_retry=True)
        yt = _get_ytmusic()
        plan = {}
        for i, ((folder, album), tracks) in enumerate(sorted(groups.items())):
            with job_lock:
                jobs[job_id]["current"] = i + 1
                jobs[job_id]["current_track"] = album
                if jobs[job_id].get("cancel_requested"):
                    log("⏹ Stopped by user request"); break
            titles = {_tn_norm(t["title"]) for t in tracks}
            chosen = {}
            # 1) Spotify: exact album name, overlapping artists (or VA), contains our titles.
            if sp:
                aa = next((t["albumartist"] or t["artist"] for t in tracks if (t["albumartist"] or t["artist"])), "")
                va = aa.strip().lower() in ("", "various artists")
                q = f'album:"{album}"' + ("" if va else f' artist:"{primary_artist(aa)}"')
                try:
                    try:
                        found = sp.search(q=q, type="album", limit=10)["albums"]["items"]
                    except Exception as e:
                        if getattr(e, "http_status", None) == 429:
                            raise
                        sp, _url = get_sp(no_retry=True)   # access tokens expire after about an hour
                        found = sp.search(q=q, type="album", limit=10)["albums"]["items"] if sp else []
                    best = None
                    for a in found:
                        if _tn_norm(a["name"]) != _tn_norm(album):
                            continue
                        if not va and not (_artist_names(aa) & {x["name"].lower() for x in a["artists"]}):
                            continue
                        items, off = [], 0
                        while True:
                            page = sp.album_tracks(a["id"], limit=50, offset=off)
                            items += page["items"]
                            if not page.get("next"): break
                            off += 50
                        tl = {_tn_norm(t["name"]): (t["disc_number"], t["track_number"]) for t in items}
                        hits = len(titles & set(tl))
                        if hits and (best is None or hits > best[0]):
                            best = (hits, tl, a["id"])
                    if best:
                        chosen = {t["rel"]: best[1][_tn_norm(t["title"])] + (best[2],)
                                  for t in tracks if _tn_norm(t["title"]) in best[1]}
                except Exception as e:
                    if getattr(e, "http_status", None) == 429:
                        wait = (getattr(e, "headers", None) or {}).get("Retry-After")
                        log("⚠ Spotify rate limit" + (f" (retry after {wait}s)" if wait else "")
                            + " - continuing with YouTube Music only")
                        sp = None
                    else:
                        log(f"⚠ Spotify lookup failed for {album}: {e}")
            # 2) Only when Spotify matched nothing: the YT Music album of a source video.
            if not chosen and not all(t["numbered"] for t in tracks):
                vid = next((_tn_video_id(t["src"]) for t in tracks if _tn_video_id(t["src"])), None)
                if vid and yt:
                    try:
                        wp = yt.get_watch_playlist(videoId=vid, limit=1)
                        alb = ((wp.get("tracks") or [{}])[0].get("album") or {})
                        if alb.get("id") and _tn_norm(alb.get("name")) == _tn_norm(album):
                            full = yt.get_album(alb["id"])
                            by_vid = {t.get("videoId"): t.get("trackNumber") for t in full["tracks"] if t.get("trackNumber")}
                            by_title = {_tn_norm(t["title"]): t.get("trackNumber") for t in full["tracks"] if t.get("trackNumber")}
                            for t in tracks:
                                num = by_vid.get(_tn_video_id(t["src"])) or by_title.get(_tn_norm(t["title"]))
                                if num:
                                    chosen[t["rel"]] = (1, num, None)
                    except Exception:
                        pass
            # 3) Two different songs with the same number -> skip both.
            seen = {}
            numbered = {t["rel"] for t in tracks if t["numbered"]}
            for rel, v in chosen.items():
                seen.setdefault(v[:2], set()).add(_tn_norm(next(t["title"] for t in tracks if t["rel"] == rel)))
            for rel, (disc, num, aid) in chosen.items():
                if len(seen[(disc, num)]) == 1 or rel in numbered:
                    # an already-numbered track only gets its album ID
                    plan[rel] = [None, None, aid] if rel in numbered else [disc, num, aid]
            time.sleep(0.1)
        log(f"ℹ Found official numbers for {len(plan)} track(s)")
        written = 0
        if plan:
            cmd = _ssh_cmd(ssh_cfg, f"{_remote_python(ssh_cfg)} -c {shlex.quote(_TN_WRITE_SCRIPT)} {shlex.quote(ssh_cfg['music_path'])}")
            r = subprocess.run(cmd, input=json.dumps(plan), capture_output=True, text=True, timeout=900)
            written = int((r.stdout or "0").strip() or 0) if r.returncode == 0 else 0
            if r.returncode != 0:
                log(f"✗ Writing tags failed: {r.stderr[-200:]}")
        log(f"✅ Done: {written} track(s) updated (numbers and/or Spotify album IDs), {len(rows) - written} without a confident match")
        nd_cfg = load_nd_config()
        if written and nd_cfg:
            ok, _msg = nd_trigger_scan(nd_cfg)
            if ok:
                log("🔄 Library scan triggered (subsonic)")
    except Exception as e:
        log(f"✗ {e}")
    finally:
        with job_lock:
            jobs[job_id]["status"] = "done"
            jobs[job_id]["current_track"] = None
        save_jobs()


@app.route("/library/fill-track-numbers", methods=["POST"])
def library_fill_track_numbers():
    if not load_ssh_config():
        return jsonify({"error": "SSH not configured"}), 400
    job_id = f"track_numbers_{int(time.time()*1000)}"
    with job_lock:
        jobs[job_id] = {"id": job_id, "playlist": "[Track Numbers] Library", "status": "pending",
                        "total": 0, "current": 0, "downloaded": 0, "failed": 0, "log": [], "current_track": None}
    threading.Thread(target=tracknumber_worker, args=(job_id,), daemon=True).start()
    return jsonify({"job_id": job_id})


# ─── Fix Album Art ────────────────────────────────────────────────────────────
# yt-dlp embeds the YouTube thumbnail as a track's cover, and Navidrome shows an
# album's first track's picture. A thumbnail is 16:9: at best the real cover with
# flat bars beside it, at worst a frame of the music video or a lyric-video card.
# This gives every album one square cover on all its tracks: the official one from
# Spotify (the album's Spotify ID, else an exact album + artist search), else the
# thumbnail with its flat bars trimmed off. Albums whose tracks already share one
# square picture are left alone; thumbnails that aren't a cover are only reported.
# Every replaced picture is backed up on the host first (see _ART_WRITE_SCRIPT).
_ART_INVENTORY_SCRIPT = r"""
import os, json, sys, hashlib, struct
from mutagen.flac import FLAC
from mutagen.id3 import ID3
def dims(b):
    try:
        if b[:8] == b'\x89PNG\r\n\x1a\n': return list(struct.unpack('>II', b[16:24]))
        if b[:2] == b'\xff\xd8':
            i = 2
            while i < len(b) - 9:
                if b[i] != 0xFF: i += 1; continue
                m = b[i+1]
                if m in (0xC0,0xC1,0xC2,0xC3,0xC5,0xC6,0xC7,0xC9,0xCA,0xCB,0xCD,0xCE,0xCF):
                    h, w = struct.unpack('>HH', b[i+5:i+9]); return [w, h]
                i += 2 + struct.unpack('>H', b[i+2:i+4])[0]
    except Exception: pass
    return [0, 0]
root = sys.argv[1]; out = []
for dp, dn, fn in os.walk(root):
    for f in fn:
        ext = f.lower().rsplit('.', 1)[-1]
        if ext not in ('flac', 'mp3'): continue
        p = os.path.join(dp, f)
        try:
            if ext == 'flac':
                t = FLAC(p); g = lambda k: (t.get(k) or [''])[0]
                pics = t.pictures; data = pics[0].data if pics else None
                row = [g('album'), g('albumartist'), g('artist'), g('spotify_album_id')]
            else:
                t = ID3(p); g = lambda k: str(t.get(k) or '')
                ap = t.getall('APIC'); data = ap[0].data if ap else None
                sid = [x.text[0] for x in t.getall('TXXX') if x.desc.lower() == 'spotify_album_id' and x.text]
                row = [g('TALB'), g('TPE2'), g('TPE1'), sid[0] if sid else '']
            out.append([os.path.relpath(p, root)] + row + [dims(data) if data else None, hashlib.md5(data).hexdigest() if data else None])
        except Exception:
            pass
json.dump(out, sys.stdout)
"""
_ART_READ_SCRIPT = r"""
import os, json, sys, base64
from mutagen.flac import FLAC
from mutagen.id3 import ID3
root = sys.argv[1]; out = {}
for rel in json.load(sys.stdin):
    try:
        p = os.path.join(root, rel)
        if p.lower().endswith('.flac'):
            pics = FLAC(p).pictures; data = pics[0].data if pics else None
        else:
            ap = ID3(p).getall('APIC'); data = ap[0].data if ap else None
        if data: out[rel] = base64.b64encode(data).decode()
    except Exception:
        pass
json.dump(out, sys.stdout)
"""
# stdin: {"backup": dir, "covers": {key: [mime, base64]}, "files": {rel: key}}. Before a
# file's pictures are replaced they're saved as <backup>/<md5>.bin (once per picture) and
# listed in <backup>/manifest.jsonl, so _ART_RESTORE_SCRIPT can put them back.
_ART_WRITE_SCRIPT = r"""
import os, json, sys, base64, hashlib
from mutagen.flac import FLAC, Picture
from mutagen.id3 import ID3, APIC, error as ID3Error
root = sys.argv[1]; job = json.load(sys.stdin)
backup = os.path.expanduser(job['backup']); os.makedirs(backup, exist_ok=True)
covers = {k: (m, base64.b64decode(b)) for k, (m, b) in job['covers'].items()}
def keep(data):
    h = hashlib.md5(data).hexdigest(); f = os.path.join(backup, h + '.bin')
    if not os.path.exists(f):
        with open(f, 'wb') as o: o.write(data)
    return h
done, failed = 0, []
with open(os.path.join(backup, 'manifest.jsonl'), 'a') as man:
    for rel, key in job['files'].items():
        p = os.path.join(root, rel); mime, data = covers[key]
        try:
            if p.lower().endswith('.flac'):
                t = FLAC(p)
                old = [{'md5': keep(x.data), 'mime': x.mime, 'type': x.type, 'desc': x.desc} for x in t.pictures]
                t.clear_pictures(); pic = Picture(); pic.data = data; pic.type = 3; pic.mime = mime
                t.add_picture(pic); t.save()
            else:
                try: t = ID3(p)
                except ID3Error: t = ID3()
                old = [{'md5': keep(x.data), 'mime': x.mime, 'type': int(x.type), 'desc': x.desc} for x in t.getall('APIC')]
                t.delall('APIC'); t.add(APIC(encoding=3, mime=mime, type=3, desc='Cover', data=data)); t.save(p)
            man.write(json.dumps({'file': rel, 'pictures': old}) + '\n'); done += 1
        except Exception as e:
            failed.append([rel, str(e)[:150]])
print(json.dumps({'updated': done, 'failed': failed}))
"""
# Manual undo: python3 -c "$_ART_RESTORE_SCRIPT" <music path> <backup dir> on the host.
_ART_RESTORE_SCRIPT = r"""
import os, json, sys
from mutagen.flac import FLAC, Picture
from mutagen.id3 import ID3, APIC
root, backup = sys.argv[1], os.path.expanduser(sys.argv[2]); entries = {}
for line in open(os.path.join(backup, 'manifest.jsonl')):
    e = json.loads(line); entries.setdefault(e['file'], e)   # the first entry = the original
n = 0
for rel, e in entries.items():
    p = os.path.join(root, rel)
    if not os.path.exists(p): continue
    pics = [(x, open(os.path.join(backup, x['md5'] + '.bin'), 'rb').read()) for x in e['pictures']]
    if p.lower().endswith('.flac'):
        t = FLAC(p); t.clear_pictures()
        for x, data in pics:
            pic = Picture(); pic.data = data; pic.type = x['type']; pic.mime = x['mime']; pic.desc = x['desc']; t.add_picture(pic)
        t.save()
    else:
        t = ID3(p); t.delall('APIC')
        for x, data in pics: t.add(APIC(encoding=3, mime=x['mime'], type=x['type'], desc=x['desc'], data=data))
        t.save(p)
    n += 1
print(n)
"""


def _art_is_square(d):
    return bool(d) and d[0] > 0 and d[1] > 0 and abs(d[0] - d[1]) <= 0.02 * max(d)


def _trim_thumbnail_to_cover(data):
    """A YouTube thumbnail with the real cover on flat bars -> just the cover (JPEG bytes).
    None when the picture isn't that (a video frame, blurred bars, already square)."""
    from PIL import Image, ImageChops
    import io
    img = Image.open(io.BytesIO(data)).convert("RGB")
    w, h = img.size
    if _art_is_square([w, h]):
        return None
    # The bar colour from the four corners; they must agree, or there are no flat bars.
    corners = [img.getpixel(xy) for xy in ((1, 1), (w - 2, 1), (1, h - 2), (w - 2, h - 2))]
    bar = tuple(sum(c[i] for c in corners) // 4 for i in range(3))
    if any(abs(c[i] - bar[i]) > 12 for c in corners for i in range(3)):
        return None
    diff = ImageChops.difference(img, Image.new("RGB", img.size, bar)).convert("L")
    box = diff.point(lambda v: 255 if v > 24 else 0).getbbox()
    if not box:
        return None
    cw, ch = box[2] - box[0], box[3] - box[1]
    # What's left must be (nearly) square and of a decent size: that's the cover. Some
    # uploads stretch it a little; its centre square is used then.
    if min(cw, ch) < 0.45 * min(w, h) or min(cw, ch) < 0.8 * max(cw, ch):
        return None
    side = min(cw, ch)
    cx, cy = (box[0] + box[2]) // 2, (box[1] + box[3]) // 2
    cover = img.crop((cx - side // 2, cy - side // 2, cx - side // 2 + side, cy - side // 2 + side))
    out = io.BytesIO()
    cover.save(out, "JPEG", quality=92)
    return out.getvalue()


_spotify_cover_cache = {}   # Spotify album ID -> cover URL (or None)

def _spotify_cover_urls(sp, album_ids, log=None):
    """Cover URLs for Spotify album IDs, cached. One album per request: the batch endpoint
    (GET /albums?ids=) is gone for Development-mode apps since Feb 2026. A short pause
    between requests; on a rate limit (429) the rest is left out, so the caller falls back
    to an album search / YouTube Music for those instead of waiting."""
    todo = [a for a in dict.fromkeys(album_ids) if a and a not in _spotify_cover_cache]
    for n, a in enumerate(todo):
        if n:
            time.sleep(0.15)
        try:
            alb = sp.album(a)
        except spotipy.SpotifyException as e:
            if e.http_status == 429:
                if log:
                    log(f"⚠ Spotify rate limit after {n} of {len(todo)} album lookups - the rest use the fallbacks")
                break
            alb = None
        imgs = (alb or {}).get("images") or []
        _spotify_cover_cache[a] = max(imgs, key=lambda x: x.get("width") or 0)["url"] if imgs else None
    return {a: _spotify_cover_cache.get(a) for a in album_ids}


def _spotify_search_cover(sp, album, album_artist):
    """The cover of the Spotify album with exactly this name (and an overlapping artist,
    unless it's Various Artists) - same matching rules as Fill in Track Numbers."""
    va = album_artist.strip().lower() in ("", "various artists")
    q = f'album:"{album}"' + ("" if va else f' artist:"{primary_artist(album_artist)}"')
    for a in sp.search(q=q, type="album", limit=10)["albums"]["items"]:
        if _tn_norm(a["name"]) != _tn_norm(album):
            continue
        if not va and not (_artist_names(album_artist) & {x["name"].lower() for x in a["artists"]}):
            continue
        imgs = a.get("images") or []
        if imgs:
            return max(imgs, key=lambda x: x.get("width") or 0)["url"]
    return None


_ytm_cover_cache = {}

def _ytm_album_cover(album, album_artist):
    """YouTube Music's own artwork for the album with exactly this name (and an overlapping
    artist, unless it's Various Artists) - square, official, and needs no Spotify login.
    Asked at 1200 px (the search hands out 544 px links; the size is part of the URL)."""
    key = (_tn_norm(album), (album_artist or "").strip().lower())
    if key in _ytm_cover_cache:
        return _ytm_cover_cache[key]
    va = (album_artist or "").strip().lower() in ("", "various artists")
    query = album if va else f"{primary_artist(album_artist)} {album}"
    results = _ytm_call("search", query, filter="albums", limit=10)
    if results is None:
        return None   # YouTube Music unreachable: not remembered, may work next time
    def artist_ok(a):
        return va or bool(_artist_names(album_artist) & {(x.get("name") or "").lower() for x in a.get("artists") or []})
    # The exact name first; else the same album in another edition ("The Eminem Show
    # (Expanded Edition)" for "The Eminem Show") - same artwork.
    plain = _tn_norm(edition_base(album))
    match = (next((a for a in results if _tn_norm(a.get("title") or "") == key[0] and artist_ok(a)), None)
             or next((a for a in results if plain and _tn_norm(edition_base(a.get("title") or "")) == plain and artist_ok(a)), None))
    thumbs = (match or {}).get("thumbnails") or []
    url = re.sub(r"=w\d+-h\d+", "=w1200-h1200", max(thumbs, key=lambda t: t.get("width") or 0)["url"]) if thumbs else None
    _ytm_cover_cache[key] = url
    return url



_official_cover_cache = {}

def _official_cover_url(album, album_artist, spotify_album_id=None):
    """An album's official cover: Spotify's by album ID, else a Spotify album search, else
    YouTube Music's album artwork. None when none of them has this album (the caller then
    trims the YouTube thumbnail). Cached per album, so an album's tracks search once."""
    if spotify_album_id:
        sp, _url = get_sp(no_retry=True)
        try:
            url = _spotify_cover_urls(sp, [spotify_album_id]).get(spotify_album_id) if sp else None
        except Exception:
            url = None
        if url:
            return url
    if not album or album.strip().lower() in BAD_ALBUM_VALUES:
        return None
    key = (_tn_norm(album), (album_artist or "").strip().lower())
    if key in _official_cover_cache:
        return _official_cover_cache[key]
    url = None
    sp, _url = get_sp(no_retry=True)
    if sp:
        try:
            url = _spotify_search_cover(sp, album, album_artist or "")
        except Exception as e:
            print(f"[album-art] Spotify search failed for {album}: {e}", file=sys.stderr)
    if not url:
        url = _ytm_album_cover(album, album_artist)
    _official_cover_cache[key] = url
    return url


def _download_cover(url):
    resp = http.get(url, timeout=15)
    resp.raise_for_status()
    mime = (resp.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip() or "image/jpeg"
    return mime, resp.content


def album_art_worker(job_id, only_albums=None):
    def log(msg):
        with job_lock:
            jobs[job_id]["log"].append(msg)
    with job_lock:
        jobs[job_id]["status"] = "running"
    try:
        ssh_cfg = load_ssh_config()
        root = ssh_cfg["music_path"]
        py = _remote_python(ssh_cfg)
        result = _run_remote_scan(_ssh_cmd(ssh_cfg, f"{py} -c {shlex.quote(_ART_INVENTORY_SCRIPT)} {shlex.quote(root)}"),
                                  timeout=REMOTE_SCAN_TIMEOUT)
        if result.returncode != 0:
            raise RuntimeError(result.stderr[-300:] or "inventory failed")
        groups = {}
        for rel, album, albumartist, artist, sid, dims, md5 in json.loads(result.stdout or "[]"):
            if album.strip().lower() in BAD_ALBUM_VALUES:
                continue
            if only_albums and album.strip().lower() not in only_albums:
                continue
            groups.setdefault((rel.rsplit("/", 1)[0] if "/" in rel else "", album), []).append(
                {"rel": rel, "albumartist": albumartist or artist, "sid": sid, "dims": dims, "md5": md5})
        todo = {k: v for k, v in groups.items()
                if not (len({t["md5"] for t in v}) == 1 and _art_is_square(v[0]["dims"]))}
        log(f"ℹ {len(groups)} album(s); {len(groups) - len(todo)} already have one square cover, {len(todo)} to check")
        with job_lock:
            jobs[job_id]["total"] = len(todo)
        sp, _url = get_sp(no_retry=True)
        if not sp:
            log("⚠ Spotify isn't connected - using YouTube Music covers and trimmed thumbnails")

        # 1) Covers by the albums' own Spotify IDs (the ID most of an album's tracks carry).
        main_sid = {}
        for k, tracks in todo.items():
            ids = [t["sid"] for t in tracks if t["sid"]]
            if ids:
                main_sid[k] = max(set(ids), key=ids.count)
        urls = {}
        if sp and main_sid:
            try:
                urls = _spotify_cover_urls(sp, list(main_sid.values()), log=log)
            except Exception as e:
                log(f"⚠ Spotify album lookup failed: {e}")

        BATCH = 40
        backup = f".cache/spotidrome/art-backup/{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        pending = {"covers": {}, "files": {}}
        stats = {"spotify": 0, "search": 0, "ytmusic": 0, "trimmed": 0, "files": 0}
        unfixed = []

        def flush():
            if not pending["files"]:
                return
            body = json.dumps({"backup": backup, **pending})
            r = subprocess.run(_ssh_cmd(ssh_cfg, f"{py} -c {shlex.quote(_ART_WRITE_SCRIPT)} {shlex.quote(root)}"),
                               input=body, capture_output=True, text=True, timeout=600)
            if r.returncode != 0:
                log(f"✗ Writing covers failed: {r.stderr[-200:]}")
            else:
                res = json.loads(r.stdout or "{}")
                stats["files"] += res.get("updated", 0)
                for rel, err in res.get("failed", []):
                    log(f"✗ {rel}: {err}")
            pending["covers"].clear(); pending["files"].clear()

        need_thumb = []
        for i, (key, tracks) in enumerate(sorted(todo.items())):
            folder, album = key
            with job_lock:
                jobs[job_id]["current"] = i + 1
                jobs[job_id]["current_track"] = album
                if jobs[job_id].get("cancel_requested"):
                    log("⏹ Stopped by user request"); break
            url, how = urls.get(main_sid.get(key)), "spotify"
            if not url and sp:
                try:
                    url, how = _spotify_search_cover(sp, album, tracks[0]["albumartist"]), "search"
                except Exception as e:
                    if getattr(e, "http_status", None) == 429:
                        log("⚠ Spotify rate limit - continuing with YouTube Music covers and trimmed thumbnails"); sp = None
                    else:
                        sp, _url = get_sp(no_retry=True)   # access tokens expire after about an hour
                time.sleep(0.1)
            if not url:
                url, how = _ytm_album_cover(album, tracks[0]["albumartist"]), "ytmusic"
            if url:
                try:
                    mime, data = _download_cover(url)
                    pending["covers"][album + "\x00" + folder] = [mime, base64.b64encode(data).decode()]
                    for t in tracks:
                        pending["files"][t["rel"]] = album + "\x00" + folder
                    stats[how] += 1
                    if len(pending["covers"]) >= BATCH:
                        flush()
                    continue
                except Exception as e:
                    log(f"⚠ {album}: cover download failed ({e})")
            need_thumb.append((key, tracks))
        flush()

        # 2) No Spotify cover: trim the bars off the album's (most common) thumbnail.
        for j in range(0, len(need_thumb), BATCH):
            chunk = need_thumb[j:j + BATCH]
            firsts = {}
            for key, tracks in chunk:
                pics = [t for t in tracks if t["md5"]]
                if pics:
                    common = max({t["md5"] for t in pics}, key=lambda m: sum(t["md5"] == m for t in pics))
                    firsts[key] = next(t["rel"] for t in pics if t["md5"] == common)
            r = subprocess.run(_ssh_cmd(ssh_cfg, f"{py} -c {shlex.quote(_ART_READ_SCRIPT)} {shlex.quote(root)}"),
                               input=json.dumps(list(firsts.values())), capture_output=True, text=True, timeout=300)
            pictures = json.loads(r.stdout or "{}") if r.returncode == 0 else {}
            for key, tracks in chunk:
                folder, album = key
                data = pictures.get(firsts.get(key))
                cover = None
                try:
                    cover = _trim_thumbnail_to_cover(base64.b64decode(data)) if data else None
                except Exception:
                    pass
                if not cover:
                    unfixed.append(f"{album} ({tracks[0]['albumartist']})")
                    continue
                pending["covers"][album + "\x00" + folder] = ["image/jpeg", base64.b64encode(cover).decode()]
                for t in tracks:
                    pending["files"][t["rel"]] = album + "\x00" + folder
                stats["trimmed"] += 1
            flush()

        log(f"✅ Done: {stats['spotify']} album(s) got their Spotify cover, {stats['search']} found by a Spotify search, "
            f"{stats['ytmusic']} got YouTube Music's album cover, "
            f"{stats['trimmed']} had the bars trimmed off their thumbnail - {stats['files']} track(s) updated")
        if unfixed:
            log(f"⚠ {len(unfixed)} album(s) without an official cover, and their thumbnail isn't one either "
                f"(a video frame, or a cover on blurred bars) - left as they were:")
            for name in unfixed[:300]:
                log(f"   • {name}")
        if stats["files"]:
            log(f"ℹ The old pictures are backed up on the Navidrome host in ~/{backup}")
            nd_cfg = load_nd_config()
            if nd_cfg:
                ok, _msg = nd_trigger_scan(nd_cfg, full=True)
                if ok:
                    log("🔄 Library scan triggered (subsonic)")
    except Exception as e:
        log(f"✗ {e}")
    finally:
        with job_lock:
            jobs[job_id]["status"] = "done"
            jobs[job_id]["current_track"] = None
        save_jobs()


_SPLIT_ARTISTS_SCRIPT = r"""
import os, json, sys, time
from mutagen.flac import FLAC
from mutagen.id3 import ID3, TXXX
COMMA_ARTISTS = %s
whole = {n.lower() for n in COMMA_ARTISTS}
def split(a):
    parts = [p.strip() for p in (a or '').split(', ') if p.strip()]
    out, i = [], 0
    while i < len(parts):
        for j in range(len(parts), i + 1, -1):
            if ', '.join(parts[i:j]).lower() in whole:
                out.append(', '.join(parts[i:j])); i = j; break
        else:
            out.append(parts[i]); i += 1
    return list(dict.fromkeys(out))
root = sys.argv[1]; backup = sys.argv[2]
done, failed, undo = [], [], {}
for dp, dn, fn in os.walk(root):
    for f in fn:
        ext = f.lower().rsplit('.', 1)[-1]
        if ext not in ('flac', 'mp3'): continue
        p = os.path.join(dp, f); rel = os.path.relpath(p, root)
        try:
            if ext == 'flac':
                t = FLAC(p); changed = {}
                for src, key in (('artist', 'artists'), ('albumartist', 'albumartists')):
                    names = split((t.get(src) or [''])[0])
                    if len(names) > 1 and t.get(key) != names:
                        changed[key] = t.get(key); t[key] = names
                if changed: t.save()
            else:
                t = ID3(p); changed = {}
                for src, desc in (('TPE1', 'ARTISTS'), ('TPE2', 'ALBUMARTISTS')):
                    names = split(str(t.get(src) or ''))
                    cur = t.get('TXXX:' + desc)
                    if len(names) > 1 and (list(cur.text) if cur else None) != names:
                        changed[desc] = list(cur.text) if cur else None
                        t['TXXX:' + desc] = TXXX(encoding=3, desc=desc, text=names)
                if changed: t.save(p)
            if changed:
                done.append(rel); undo[rel] = changed
        except Exception as e:
            failed.append([rel, str(e)[:200]])
if undo:
    os.makedirs(os.path.dirname(backup), exist_ok=True)
    with open(backup, 'w') as fh: json.dump(undo, fh)
json.dump({'updated': len(done), 'failed': failed, 'examples': done[:15]}, sys.stdout)
""" % json.dumps(COMMA_ARTISTS)


def split_artists_worker(job_id):
    def log(msg):
        with job_lock:
            jobs[job_id]["log"].append(msg)
    with job_lock:
        jobs[job_id]["status"] = "running"
    try:
        ssh_cfg = load_ssh_config()
        py = _remote_python(ssh_cfg)
        backup = f".cache/spotidrome/artists-backup/{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
        log("ℹ Reading every track's artist tags on the Navidrome host…")
        r = _run_remote_scan(_ssh_cmd(ssh_cfg, f"{py} -c {shlex.quote(_SPLIT_ARTISTS_SCRIPT)} "
                                               f"{shlex.quote(ssh_cfg['music_path'])} {shlex.quote(backup)}"),
                             timeout=REMOTE_SCAN_TIMEOUT)
        if r.returncode != 0:
            raise RuntimeError(r.stderr[-300:] or "the script failed")
        res = json.loads(r.stdout or "{}")
        for rel, err in res.get("failed", [])[:50]:
            log(f"✗ {rel}: {err}")
        log(f"✅ Done: {res.get('updated', 0)} track(s) now list each of their artists separately "
            f"({len(res.get('failed', []))} failed).")
        for rel in res.get("examples", []):
            log(f"   • {rel}")
        if res.get("updated"):
            log(f"ℹ The previous values are saved on the Navidrome host in ~/{backup}")
            nd_cfg = load_nd_config()
            if nd_cfg:
                ok, _msg = nd_trigger_scan(nd_cfg, full=True)
                if ok:
                    log("🔄 Library scan triggered (subsonic)")
    except Exception as e:
        log(f"✗ {e}")
    finally:
        with job_lock:
            jobs[job_id]["status"] = "done"
            jobs[job_id]["current_track"] = None


@app.route("/library/split-artists", methods=["POST"])
def library_split_artists():
    """Adds the multi-valued ARTISTS / ALBUMARTISTS tags (see split_artists) to every track
    whose artist is a comma-joined credit, so Navidrome lists each artist separately.
    Only adds tags; the readable artist / album artist tags stay as they are."""
    if not load_ssh_config():
        return jsonify({"error": "SSH not configured"}), 400
    job_id = f"split_artists_{int(time.time()*1000)}"
    with job_lock:
        jobs[job_id] = {"id": job_id, "playlist": "[Split Artists] Library", "status": "pending",
                        "total": 0, "current": 0, "downloaded": 0, "failed": 0, "log": [], "current_track": None}
    threading.Thread(target=split_artists_worker, args=(job_id,), daemon=True).start()
    return jsonify({"job_id": job_id})


@app.route("/library/fix-album-art", methods=["POST"])
def library_fix_album_art():
    """Optional JSON {"albums": [names]} limits the run to those albums."""
    if not load_ssh_config():
        return jsonify({"error": "SSH not configured"}), 400
    only = {a.strip().lower() for a in ((request.get_json(silent=True) or {}).get("albums") or []) if a.strip()} or None
    job_id = f"album_art_{int(time.time()*1000)}"
    with job_lock:
        jobs[job_id] = {"id": job_id, "playlist": "[Album Art] Library", "status": "pending",
                        "total": 0, "current": 0, "downloaded": 0, "failed": 0, "log": [], "current_track": None}
    threading.Thread(target=album_art_worker, args=(job_id, only), daemon=True).start()
    return jsonify({"job_id": job_id})


# ─── Weekly automatic maintenance ─────────────────────────────────────────────
# Each Library Maintenance action can run automatically once a week, on its
# own day (all off by default; the manual buttons stay). It runs after the
# nightly auto-sync window and waits while any other job is still running.
MAINTENANCE_SCHEDULE_FILE = "/root/.ssh/maintenance_schedule.json"
MAINTENANCE_TASKS = {   # task -> (weekday 0=Mon, label, starter endpoint function name)
    "track_numbers":       (0, "Fill in Track Numbers", "library_fill_track_numbers"),
    "relabel_genres":      (1, "Relabel Genres", "retag_genres"),
    "normalize_volume":    (2, "Normalize Volume", "normalize_volume"),
    "fix_broken_entries":  (3, "Fix Broken Entries", "library_orphans_prune"),
    "consolidate_editions": (4, "Consolidate Editions", "library_consolidate_editions"),
    "mismatched_tracks":   (5, "Mismatched Tracks scan", "library_verify_tracks"),
    "album_art":           (6, "Fix Album Art", "library_fix_album_art"),
}
MAINTENANCE_START_UTC_HOUR = 4   # after the default 03:00 UTC auto-sync


def load_maintenance_schedule():
    try:
        with open(MAINTENANCE_SCHEDULE_FILE) as f:
            cfg = json.load(f)
    except Exception:
        cfg = {}
    for task in MAINTENANCE_TASKS:
        cfg.setdefault(task, {"enabled": False, "last_run": None})
    return cfg


def save_maintenance_schedule(cfg):
    with open(MAINTENANCE_SCHEDULE_FILE, "w") as f:
        json.dump(cfg, f, indent=1)


def _any_job_running():
    with job_lock:
        return any(j.get("status") != "done" for j in jobs.values())


def maintenance_scheduler_loop():
    while True:
        time.sleep(300)
        try:
            now = datetime.utcnow()
            if now.hour < MAINTENANCE_START_UTC_HOUR:
                continue
            cfg = load_maintenance_schedule()
            today = now.strftime("%Y-%m-%d")
            for task, (weekday, label, starter) in MAINTENANCE_TASKS.items():
                entry = cfg[task]
                if not entry.get("enabled") or now.weekday() != weekday or entry.get("last_run") == today:
                    continue
                if _any_job_running():
                    break   # try again in 5 minutes
                entry["last_run"] = today
                save_maintenance_schedule(cfg)
                print(f"[maintenance] starting weekly {label}", flush=True)
                with app.test_request_context():
                    globals()[starter]()
        except Exception as e:
            print(f"[maintenance] scheduler error: {e}", file=sys.stderr, flush=True)

threading.Thread(target=maintenance_scheduler_loop, daemon=True).start()


@app.route("/maintenance/schedule", methods=["GET"])
def maintenance_schedule_get():
    cfg = load_maintenance_schedule()
    days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    return jsonify({task: {"enabled": bool(cfg[task].get("enabled")), "last_run": cfg[task].get("last_run"),
                           "day": days[wd], "label": label}
                    for task, (wd, label, _s) in MAINTENANCE_TASKS.items()})


@app.route("/maintenance/schedule", methods=["POST"])
def maintenance_schedule_set():
    data = request.json or {}
    task = data.get("task")
    if task not in MAINTENANCE_TASKS:
        return jsonify({"error": "Unknown task"}), 400
    cfg = load_maintenance_schedule()
    cfg[task]["enabled"] = bool(data.get("enabled"))
    save_maintenance_schedule(cfg)
    return jsonify({"ok": True, "task": task, "enabled": cfg[task]["enabled"]})



# ─── Discover: weekly / daily mixes of songs that aren't in the library yet ────
# Spotify no longer gives apps its Discover Weekly / Daily Mixes (or its
# recommendations), so SpotiDrome makes its own: seeds from what you play most
# in Navidrome, YouTube Music's radio for those songs (plus, optionally, your
# ListenBrainz "Weekly Exploration"), minus everything already in the library
# or picked before. The picks go into a separate Navidrome library ("Discover",
# DISCOVER_MUSIC_PATH, a folder per user) so they never mix with the real one.
# When a mix comes round again, its previous picks are judged on what you did
# with them:
#   starred, rated 4-5 or played DISCOVER_KEEP_PLAYS+ times -> moved into the library
#   rated 1 / "Not for me"                                 -> deleted right away
#   anything else (never played, skipped)                  -> deleted
# Nothing that was picked once is picked again.

DISCOVER_CONFIG_FILE  = "/root/.ssh/discover_config.json"
DISCOVER_STATE_FILE   = "/root/.ssh/discover_state.json"
# Where the Discover folder is, on the Navidrome host (over SSH) and as Navidrome
# sees it. Normally worked out by discover_paths(); these two override that.
DISCOVER_MUSIC_PATH   = os.environ.get("DISCOVER_MUSIC_PATH") or ""
DISCOVER_NAVIDROME_PATH = os.environ.get("DISCOVER_NAVIDROME_PATH") or ""
DISCOVER_DEFAULT_PATH = "/opt/navidrome/discover"
DISCOVER_MIN_NAVIDROME = (0, 58)   # the first with more than one library
DISCOVER_LIBRARY_NAME = "Discover"
DISCOVER_KEEP_PLAYS   = 2      # whole plays (a skipped song isn't scrobbled, so it never counts)
DISCOVER_KEPT_PLAYLIST = "Discover: kept"
DISCOVER_MIXES = {
    "weekly": {"playlist": "Discover Weekly", "every": "week", "seeds": 12, "per_artist": 2, "recent": False},
    "daily":  {"playlist": "Daily Discovery", "every": "day",  "seeds": 5,  "per_artist": 1, "recent": True},
}
DISCOVER_SIZE_LIMITS = {"weekly": (5, 60), "daily": (3, 30)}
DISCOVER_DEFAULTS = {"weekly": {"enabled": False, "size": 30}, "daily": {"enabled": False, "size": 10},
                     "weekday": 0, "hour": 6, "listenbrainz_user": ""}

_discover_lock = threading.Lock()        # one run at a time: they share the Navidrome host
_discover_state_lock = threading.RLock()  # discover_paths() may run inside it
_discover_running = {}                   # user key -> mix being made right now


def _discover_user_key(user):
    if is_default_user(user):
        cfg = load_nd_config()
        return (cfg["user"] if cfg else "default").lower()
    return user.lower()

def _discover_load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}

def _discover_save(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)

def discover_user_config(user):
    """The user's Discover settings. Both mixes are off until the user switches
    them on in Settings: Discover downloads songs and adds a library to Navidrome."""
    key = _discover_user_key(user)
    saved = _discover_load(DISCOVER_CONFIG_FILE).get(key, {})
    cfg = json.loads(json.dumps(DISCOVER_DEFAULTS))
    for mix in DISCOVER_MIXES:
        cfg[mix].update(saved.get(mix, {}))
    for k in ("weekday", "hour", "listenbrainz_user"):
        if k in saved:
            cfg[k] = saved[k]
    cfg["user"] = saved.get("user") or (None if is_default_user(user) else user)
    return cfg

def _discover_history_key(artist, title):
    return f"{primary_artist(artist or '').lower()}|{_normalize_title(title)}"

def _discover_user_dir(key):
    return f"{discover_paths()[0]}/{sanitize(key)}"

def _nd_native(method, path, cfg, **kw):
    """Navidrome's own (non-Subsonic) API, as SpotiDrome's admin account."""
    for fresh in (False, True):
        token = nd_get_token(cfg, fresh=fresh)
        if not token:
            raise ValueError("Couldn't log in to Navidrome's API")
        resp = http.request(method, f"{cfg['url']}/api/{path}", timeout=30,
                            headers={"x-nd-authorization": f"Bearer {token}"}, **kw)
        if resp.status_code != 401:   # 401: the cached token expired, log in again once
            break
    resp.raise_for_status()
    return resp.json() if resp.content else None

_discover_paths_cache = None

def discover_paths():
    """(folder on the Navidrome host, the same folder as Navidrome sees it).
    Set in .env, or else worked out once and remembered in the state file, so
    the folder never moves on its own:
      - Navidrome's library is SSH_MUSIC_PATH itself -> Navidrome runs on the
        host, and the folder is DISCOVER_DEFAULT_PATH
      - otherwise Navidrome runs in a container (docker/podman on the SSH host):
        the folder goes into its data folder (/data, always mounted read-write),
        so it needs no mount of its own"""
    global _discover_paths_cache
    if DISCOVER_MUSIC_PATH or DISCOVER_NAVIDROME_PATH:
        host = DISCOVER_MUSIC_PATH or DISCOVER_DEFAULT_PATH
        return host, DISCOVER_NAVIDROME_PATH or host
    if _discover_paths_cache:
        return _discover_paths_cache
    with _discover_state_lock:
        saved = _discover_load(DISCOVER_STATE_FILE).get("_paths")
        if not saved:
            saved = _discover_detect_paths()
            state = _discover_load(DISCOVER_STATE_FILE)
            state["_paths"] = saved
            _discover_save(DISCOVER_STATE_FILE, state)
            print(f"[discover] Discover folder: {saved[0]} (Navidrome sees {saved[1]})", file=sys.stderr)
    _discover_paths_cache = tuple(saved)
    return _discover_paths_cache

def _discover_navidrome_libraries(nd_cfg):
    try:
        return _nd_native("GET", "library", nd_cfg) or []
    except http.HTTPError as e:
        if e.response is not None and e.response.status_code in (401, 403):
            raise ValueError(f"The Navidrome account in SpotiDrome's settings ({nd_cfg['user']}) has to be "
                             "an admin to add the Discover library") from None
        raise

_DISCOVER_INSPECT = ("for d in docker podman; do command -v $d >/dev/null 2>&1 || continue; "
                     "ids=$($d ps -q 2>/dev/null) || continue; [ -n \"$ids\" ] && $d inspect $ids && exit 0; done; exit 3")

def _discover_detect_paths():
    ssh_cfg, nd_cfg = load_ssh_config(), load_nd_config()
    if not ssh_cfg or not nd_cfg:
        raise ValueError("Navidrome and SSH have to be set up first")
    music = ssh_cfg["music_path"].rstrip("/")
    libs = sorted((l for l in _discover_navidrome_libraries(nd_cfg) if l.get("name") != DISCOVER_LIBRARY_NAME),
                  key=lambda l: l["id"])
    lib_paths = [l.get("path", "").rstrip("/") for l in libs]
    if music in lib_paths:
        return DISCOVER_DEFAULT_PATH, DISCOVER_DEFAULT_PATH
    manual = ("Set DISCOVER_MUSIC_PATH (the folder on the Navidrome host) and DISCOVER_NAVIDROME_PATH "
              "(the same folder as Navidrome sees it) in .env - see the README.")
    r = subprocess.run(_ssh_cmd(ssh_cfg, _DISCOVER_INSPECT), capture_output=True, text=True, timeout=60)
    try:
        containers = json.loads(r.stdout) if r.returncode == 0 else []
    except ValueError:
        containers = []
    if not containers:
        raise ValueError(f"Navidrome's library ({', '.join(lib_paths) or '?'}) isn't {music}, and there's no "
                         f"Navidrome container to be found on {ssh_cfg['host']}. " + manual)

    def host_of(mounts, path):   # the host path of `path` inside a container
        for m in sorted(mounts, key=lambda m: -len(m.get("Destination", ""))):
            dst = m.get("Destination", "").rstrip("/")
            if path == dst or path.startswith(dst + "/"):
                return m.get("Source", "").rstrip("/") + path[len(dst):]
        return None

    for c in containers:
        mounts = c.get("Mounts") or []
        if not any(host_of(mounts, p) == music for p in lib_paths):
            continue   # not the Navidrome that has SpotiDrome's music folder
        env = dict(e.split("=", 1) for e in (c.get("Config", {}).get("Env") or []) if "=" in e)
        data = (env.get("ND_DATAFOLDER") or "/data").rstrip("/")
        mount = next((m for m in mounts if m.get("Destination", "").rstrip("/") == data), None)
        if not mount or not mount.get("RW", True):
            raise ValueError(f"Navidrome runs in container {c.get('Name', '?').lstrip('/')}, but its data folder "
                             f"{data} isn't a read-write mount to put Discover in. " + manual)
        nd_path = f"{data}/discover"
        if any(nd_path == p or nd_path.startswith(p + "/") or p.startswith(nd_path + "/") for p in lib_paths):
            raise ValueError(f"Navidrome's data folder is inside its music library, so Discover can't go there. " + manual)
        return f"{mount['Source'].rstrip('/')}/discover", nd_path
    raise ValueError(f"Navidrome's library ({', '.join(lib_paths) or '?'}) isn't {music}, and none of the containers "
                     f"on {ssh_cfg['host']} has {music} as its music folder. " + manual)

def ensure_discover_library(users=()):
    """The Discover folder and its own Navidrome library; `users` (non-admins)
    get access to it. Returns (library id of the real library, of Discover)."""
    ssh_cfg, nd_cfg = load_ssh_config(), load_nd_config()
    if not ssh_cfg or not nd_cfg:
        raise ValueError("Navidrome and SSH have to be set up first")
    version = nd_subsonic("ping", cfg=nd_cfg).get("serverVersion", "")
    m = re.match(r"(\d+)\.(\d+)", version)
    if m and (int(m[1]), int(m[2])) < DISCOVER_MIN_NAVIDROME:
        raise ValueError(f"Discover needs Navidrome {'.'.join(map(str, DISCOVER_MIN_NAVIDROME))} or newer "
                         f"(yours is {version}): it keeps the new songs in a library of their own")
    host_path, nd_path = discover_paths()
    r = subprocess.run(_ssh_cmd(ssh_cfg, f"mkdir -p {shlex.quote(host_path)}"),
                       capture_output=True, text=True, timeout=30)
    if r.returncode:
        raise ValueError(f"Couldn't make the Discover folder {host_path} on the Navidrome host: "
                         f"{(r.stderr or r.stdout).strip()[:200]}")
    libs = _discover_navidrome_libraries(nd_cfg)
    disc = next((l for l in libs if l.get("path", "").rstrip("/") == nd_path.rstrip("/")), None)
    if not disc:
        try:
            disc = _nd_native("POST", "library", nd_cfg, json={
                "name": DISCOVER_LIBRARY_NAME, "path": nd_path, "defaultNewUsers": False})
        except http.HTTPError as e:
            detail = (e.response.text if e.response is not None else str(e)).strip()[:200]
            raise ValueError(f"Navidrome couldn't add {nd_path} as the Discover library ({detail}). "
                             "Set DISCOVER_MUSIC_PATH and DISCOVER_NAVIDROME_PATH in .env - see the README.") from None
        libs.append(disc)
        print(f"[discover] created Navidrome library {DISCOVER_LIBRARY_NAME} ({nd_path})", file=sys.stderr)
    main = next((l for l in libs if l.get("path", "").rstrip("/") == ssh_cfg["music_path"].rstrip("/")), None) \
        or next(l for l in libs if l["id"] != disc["id"])
    if users:
        try:
            for u in _nd_native("GET", "user", nd_cfg) or []:
                if u.get("isAdmin") or u.get("userName", "").lower() not in {x.lower() for x in users}:
                    continue
                have = [l["id"] for l in (_nd_native("GET", f"user/{u['id']}/library", nd_cfg) or [])]
                if disc["id"] not in have:
                    _nd_native("PUT", f"user/{u['id']}/library", nd_cfg, json={"libraryIds": have + [disc["id"]]})
        except Exception as e:
            print(f"[discover] couldn't give {users} access to the Discover library: {e}", file=sys.stderr)
    return main["id"], disc["id"]

# ── Picking ──

def _discover_seeds(nd_cfg, main_id, count, recent):
    """`count` songs to start from, weighted by how often they were played
    (recently played ones count extra for the daily mix)."""
    albums, seen = [], set()
    for kind, size in (("frequent", 40), ("recent", 25)):
        try:
            data = nd_subsonic("getAlbumList2", cfg=nd_cfg, type=kind, size=size, musicFolderId=main_id)
        except Exception:
            continue
        for a in data.get("albumList2", {}).get("album", []):
            if a["id"] not in seen:
                seen.add(a["id"])
                albums.append((a["id"], kind))
    weighted = []
    for album_id, kind in albums[:50]:
        try:
            songs = nd_subsonic("getAlbum", cfg=nd_cfg, id=album_id).get("album", {}).get("song", [])
        except Exception:
            continue
        for s in songs:
            plays = s.get("playCount") or 0
            weight = plays + (3 if s.get("starred") else 0) + (4 if recent and kind == "recent" and plays else 0)
            if weight > 0:
                weighted.append((weight, s))
    if not weighted:   # nothing played yet: random songs from the library
        try:
            songs = nd_subsonic("getRandomSongs", cfg=nd_cfg, size=count, musicFolderId=main_id) \
                .get("randomSongs", {}).get("song", [])
            weighted = [(1, s) for s in songs]
        except Exception:
            pass
    seeds, artists = [], set()
    pool = list(weighted)
    while pool and len(seeds) < count:
        pick = random.choices(range(len(pool)), weights=[w for w, _s in pool])[0]
        _w, s = pool.pop(pick)
        artist = (s.get("artist") or "").lower()
        if artist in artists and len(artists) < count:
            continue   # spread the seeds over different artists
        artists.add(artist)
        seeds.append({"artist": s.get("artist") or "", "title": s.get("title") or ""})
    return seeds

def _ytmusic_radio(seed):
    ytm = _get_ytmusic()
    if not ytm:
        return []
    try:
        results = ytm.search(f"{primary_artist(seed['artist'])} {seed['title']}", filter="songs", limit=5)
    except Exception:
        return []
    song = next((r for r in results if r.get("videoId") and _title_ok(r.get("title"), seed["title"])
                 and _artist_ok([a.get("name") for a in r.get("artists") or []], seed["artist"])), None)
    if not song:
        return []
    try:
        return ytm.get_watch_playlist(videoId=song["videoId"], radio=True, limit=50).get("tracks", [])[1:]
    except Exception:
        return []

def _listenbrainz_exploration(lb_user):
    """Tracks of the newest "Weekly Exploration" ListenBrainz made for lb_user."""
    try:
        r = http.get(f"https://api.listenbrainz.org/1/user/{lb_user}/playlists/createdfor",
                     params={"count": 25}, timeout=20)
        r.raise_for_status()
        pls = [p["playlist"] for p in r.json().get("playlists", [])
               if "exploration" in p["playlist"].get("title", "").lower()]
        if not pls:
            return []
        mbid = pls[0]["identifier"].rstrip("/").rsplit("/", 1)[-1]
        r = http.get(f"https://api.listenbrainz.org/1/playlist/{mbid}", timeout=20)
        r.raise_for_status()
        return r.json().get("playlist", {}).get("track", [])
    except Exception as e:
        print(f"[discover] ListenBrainz for {lb_user}: {e}", file=sys.stderr)
        return []

def _parse_length(text):
    try:
        parts = [int(p) for p in (text or "").split(":")]
    except ValueError:
        return 0
    sec = 0
    for p in parts:
        sec = sec * 60 + p
    return sec

def discover_pick(nd_cfg, main_id, mix, size, user_cfg, history, log):
    spec = DISCOVER_MIXES[mix]
    seeds = _discover_seeds(nd_cfg, main_id, spec["seeds"], spec["recent"])
    log(f"🌱 {len(seeds)} seed song(s): " + ", ".join(f"{s['artist']} - {s['title']}" for s in seeds))
    ssh_cfg = load_ssh_config()
    library_files = get_all_remote_files(ssh_cfg) | get_all_remote_files({**ssh_cfg, "music_path": discover_paths()[0]})
    library_index = _index_remote_files_by_title(library_files)
    library_artists = {f.split(" - ", 1)[0].lower() for f in library_files if " - " in f}

    cands = {}
    def add(artist, title, album, seconds, video_id, score, seed_genre=None):
        if not artist or not title or not (90 <= seconds <= 600 or (not seconds and not video_id)):
            return
        key = _discover_history_key(artist, title)
        if key in history or is_track_ignored(artist, title):
            return
        track = {"artist": artist, "name": title}
        if _remote_duplicate_exists(track, library_index):
            return
        c = cands.setdefault(key, {"artist": artist, "name": title, "album": album or title,
                                   "duration_ms": seconds * 1000, "video_id": video_id, "score": 0.0})
        c["score"] += score
        if seed_genre:
            c.setdefault("seed_genres", []).append(seed_genre)

    for seed in seeds:
        for pos, t in enumerate(_ytmusic_radio(seed)):
            if t.get("videoType") not in YTMUSIC_OFFICIAL_VIDEO_TYPES:
                continue
            artist = ", ".join(a["name"] for a in t.get("artists") or [] if a.get("name"))
            add(artist, t.get("title"), (t.get("album") or {}).get("name"),
                _parse_length(t.get("length")), t.get("videoId"), 1.0 + 0.5 * (1 - pos / 50), seed.get("genre"))
    if user_cfg.get("listenbrainz_user"):
        lb = _listenbrainz_exploration(user_cfg["listenbrainz_user"])
        log(f"🧠 ListenBrainz Weekly Exploration: {len(lb)} track(s)")
        for t in lb:
            add(t.get("creator"), t.get("title"), t.get("album"), int((t.get("duration") or 0) / 1000), None, 2.0)

    for c in cands.values():
        if primary_artist(c["artist"]).lower() not in library_artists:
            c["score"] += 0.3            # someone you don't have yet
        c["score"] += random.random() * 0.6  # so two runs from the same seeds still differ
    picks, per_artist = [], {}
    for c in sorted(cands.values(), key=lambda c: -c["score"]):
        a = primary_artist(c["artist"]).lower()
        if per_artist.get(a, 0) >= spec["per_artist"]:
            continue
        per_artist[a] = per_artist.get(a, 0) + 1
        picks.append(c)
        if len(picks) >= size:
            break
    for p in picks:
        p["genre"] = _discover_genre(p)
    log(f"🎯 {len(cands)} new song(s) found, picked {len(picks)}")
    return picks

def _discover_genre(pick):
    """Spotify's genre for the artist; else the most common genre of the library
    songs whose radio found it (a song that sounds like your Metal is Metal
    enough); else YouTube's tags."""
    seeds = pick.get("seed_genres") or []
    return lookup_genre(pick["artist"], youtube=False) \
        or (max(set(seeds), key=seeds.count) if seeds else None) \
        or lookup_genre(pick["artist"])

# ── Judging the previous picks ──

def _discover_remote_path(track, user_dir):
    """The file of a picked song on the Navidrome host (recorded when it was
    uploaded: Subsonic only reports made-up paths) - only ever inside user_dir."""
    full = track.get("path") or ""
    if ".." in full.split("/") or not full.startswith(user_dir + "/"):
        return None
    return full

def _discover_remote_files(user_dir):
    """{file name: full path} of everything in a user's Discover folder."""
    r = subprocess.run(_ssh_cmd(load_ssh_config(), f"find {shlex.quote(user_dir)} -type f -printf '%P\\n'"),
                       capture_output=True, text=True, timeout=120)
    return {os.path.basename(rel): f"{user_dir}/{rel}" for rel in r.stdout.splitlines() if rel}

def _discover_verdict(song):
    if song is None:
        return "drop"
    rating = song.get("userRating") or 0
    if rating == 1:
        return "reject"
    if song.get("starred") or rating >= 4 or (song.get("playCount") or 0) >= DISCOVER_KEEP_PLAYS:
        return "keep"
    return "drop"

def _discover_apply(ssh_cfg, user_dir, moves, removals):
    """moves: [(discover path, library path)], removals: [discover path]. One SSH call."""
    cmds = []
    for src, dst in moves:
        q, qd = shlex.quote(src), shlex.quote(dst)
        cmds.append(f"mkdir -p {shlex.quote(os.path.dirname(dst))} && "
                    f"if [ -e {qd} ]; then rm -f {q}; else mv {q} {qd}; fi")
    for path in removals:
        cmds.append(f"rm -f {shlex.quote(path)}")
    if not cmds:
        return True
    cmds.append(f"find {shlex.quote(user_dir)} -mindepth 1 -type d -empty -delete")
    r = subprocess.run(_ssh_cmd(ssh_cfg, " ; ".join(cmds)), capture_output=True, text=True, timeout=300)
    return r.returncode == 0

def discover_review(key, user, mix, state, log):
    """Judge the mix's previous picks. Returns what was kept, for after the scan."""
    batch = state.get(mix) or {}
    tracks = batch.get("tracks") or []
    if not tracks:
        return []
    nd_cfg = nd_user_config(user)
    ssh_cfg = load_ssh_config()
    user_dir = _discover_user_dir(key)
    moves, removals, kept = [], [], []
    counts = {"keep": 0, "reject": 0, "drop": 0}
    for t in tracks:
        try:
            song = nd_subsonic("getSong", cfg=nd_cfg, id=t["id"]).get("song")
        except Exception:
            song = None
        verdict = _discover_verdict(song)
        counts[verdict] += 1
        state["history"][_discover_history_key(t["artist"], t["title"])] = {"at": int(time.time()), "result": verdict}
        path = _discover_remote_path(t, user_dir)
        if not path:
            continue
        if verdict == "keep":
            moves.append((path, f"{ssh_cfg['music_path']}/{path[len(user_dir) + 1:]}"))
            kept.append({**t, "starred": bool(song and song.get("starred")),
                         "rating": (song or {}).get("userRating") or 0})
        else:
            removals.append(path)
    ok = _discover_apply(ssh_cfg, user_dir, moves, removals)
    log(f"⚖ Last {DISCOVER_MIXES[mix]['playlist']}: {counts['keep']} kept (moved into the library), "
        f"{counts['reject']} not for you, {counts['drop']} not listened to - removed"
        + ("" if ok else " (⚠ some files couldn't be moved/removed)"))
    state[mix] = {**batch, "tracks": []}
    return kept

def _discover_find_song(nd_cfg, artist, title, folder_id):
    try:
        songs = nd_subsonic("search3", cfg=nd_cfg, query=f"{primary_artist(artist)} {title}",
                            songCount=10, albumCount=0, artistCount=0, musicFolderId=folder_id) \
            .get("searchResult3", {}).get("song", [])
    except Exception:
        return None
    for s in songs:
        if _title_ok(s.get("title"), title) and _artist_ok([s.get("artist") or ""], artist):
            return s
    return None

def _discover_replace_songs(nd_cfg, pl_id, song_ids):
    """Replace the playlist's whole song list. Not by index: getPlaylist leaves out songs
    whose file is gone (last mix's, moved or deleted), so its indexes don't match."""
    nd_subsonic("createPlaylist", cfg=nd_cfg, playlistId=pl_id, songId=list(song_ids))

def _discover_set_playlist(nd_cfg, name, song_ids):
    pl_id, _created = nd_get_or_create_playlist(name, nd_cfg)
    _discover_replace_songs(nd_cfg, pl_id, song_ids)
    nd_subsonic("updatePlaylist", cfg=nd_cfg, playlistId=pl_id,
                comment="Made by SpotiDrome Discover: songs that aren't in your library yet. "
                        "Star the ones you like - those stay.")
    return pl_id

# ── A run ──

def discover_run(user, mix, reason="schedule"):
    key = _discover_user_key(user)
    spec = DISCOVER_MIXES[mix]
    user_cfg = discover_user_config(user)
    size = int(user_cfg[mix].get("size") or 10)
    job_id = f"job_{int(time.time()*1000)}"
    playlist_label = spec["playlist"] if is_default_user(user) else f"{spec['playlist']} ({user})"
    with job_lock:
        jobs[job_id] = {"id": job_id, "playlist": playlist_label, "status": "pending",
                        "total": size, "current": 0, "downloaded": 0, "failed": 0,
                        "nd_synced": None, "nd_missing": None, "current_track": "Picking songs…",
                        "log": [f"🔭 {spec['playlist']} ({reason})"], "owner": user, "kind": "discover"}
    def log(msg):
        with job_lock:
            jobs[job_id]["log"].append(msg)
    with _discover_lock:
        _discover_running[key] = mix
        try:
            _discover_run_locked(key, user, mix, spec, size, user_cfg, job_id, log)
        except Exception as e:
            log(f"✗ Discover failed: {e}")
            with job_lock:
                jobs[job_id]["status"] = "error"
                jobs[job_id]["current_track"] = None
            with _discover_state_lock:
                state = _discover_load(DISCOVER_STATE_FILE)
                st = state.setdefault(key, {})
                st.setdefault(mix, {})["last_error"] = str(e)
                st[mix]["last_run"] = int(time.time())
                _discover_save(DISCOVER_STATE_FILE, state)
        finally:
            _discover_running.pop(key, None)
            with job_lock:
                save_jobs()

def _discover_run_locked(key, user, mix, spec, size, user_cfg, job_id, log):
    nd_cfg = nd_user_config(user)
    admin_cfg = load_nd_config()
    main_id, disc_id = ensure_discover_library(() if is_default_user(user) else (user,))
    with _discover_state_lock:
        state = _discover_load(DISCOVER_STATE_FILE).get(key, {})
    state.setdefault("history", {})
    state["user"] = user

    # Kept songs get their star/rating and the kept playlist after the scan below. Saved
    # first, so a run that dies halfway still does that next time.
    state["pending_kept"] = (state.get("pending_kept") or []) + discover_review(key, user, mix, state, log)
    with _discover_state_lock:   # the review's moves/deletes are done: remember them now
        all_state = _discover_load(DISCOVER_STATE_FILE)
        all_state[key] = {**all_state.get(key, {}), **state}
        _discover_save(DISCOVER_STATE_FILE, all_state)

    picks = discover_pick(nd_cfg, main_id, mix, size, user_cfg, state["history"], log)
    with job_lock:
        jobs[job_id]["total"] = len(picks)
    if picks:
        download_worker(job_id, [dict(p) for p in picks], jobs[job_id]["playlist"], None,
                        sync_navidrome=False, music_path=_discover_user_dir(key), record_failures=False)
    with job_lock:
        jobs[job_id]["status"] = "scanning"
        jobs[job_id]["current_track"] = "Waiting for Navidrome's scan…"
    ok, msg = nd_trigger_scan(admin_cfg)
    log(f"🔄 {msg}")
    if ok:
        time.sleep(5)
        nd_wait_for_scan(admin_cfg, timeout=600)

    files = _discover_remote_files(_discover_user_dir(key))
    found, downloaded = [], 0
    for p in picks:
        path = files.get(sanitize(f"{p['artist']} - {p['name']}") + ".flac")
        downloaded += bool(path)
        s = _discover_find_song(nd_cfg, p["artist"], p["name"], disc_id) if path else None
        if s:
            found.append({"id": s["id"], "artist": p["artist"], "title": p["name"], "path": path,
                          "video_id": p.get("video_id")})
        state["history"][_discover_history_key(p["artist"], p["name"])] = {"at": int(time.time()), "result": "picked"}
    if downloaded and not found:
        host_path, nd_path = discover_paths()
        raise ValueError(f"The songs were downloaded to {host_path}, but Navidrome doesn't see them in its "
                         f"Discover library ({nd_path}). Set DISCOVER_MUSIC_PATH and DISCOVER_NAVIDROME_PATH "
                         "in .env - see the README.")
    pl_id = _discover_set_playlist(nd_cfg, spec["playlist"], [f["id"] for f in found])
    log(f"✅ {spec['playlist']}: {len(found)} new song(s) in the playlist")

    kept, state["pending_kept"] = state.get("pending_kept") or [], []
    if kept:   # they're in the real library now: carry the star/rating over, list them
        kept_ids = []
        for k in kept:
            s = _discover_find_song(nd_cfg, k["artist"], k["title"], main_id)
            if not s:
                continue
            kept_ids.append(s["id"])
            try:
                if k["starred"]:
                    nd_subsonic("star", cfg=nd_cfg, id=s["id"])
                if k["rating"]:
                    nd_subsonic("setRating", cfg=nd_cfg, id=s["id"], rating=k["rating"])
            except Exception:
                pass
        if kept_ids:
            kpl, _c = nd_get_or_create_playlist(DISCOVER_KEPT_PLAYLIST, nd_cfg)
            nd_subsonic("updatePlaylist", cfg=nd_cfg, playlistId=kpl, songIdToAdd=kept_ids)
            log(f"⭐ {len(kept_ids)} kept song(s) added to '{DISCOVER_KEPT_PLAYLIST}'")

    with _discover_state_lock:
        all_state = _discover_load(DISCOVER_STATE_FILE)
        state[mix] = {"tracks": found, "playlist_id": pl_id, "generated_at": int(time.time()),
                      "last_run": int(time.time()), "last_error": None, "job_id": job_id}
        all_state[key] = {**all_state.get(key, {}), **state}
        _discover_save(DISCOVER_STATE_FILE, all_state)
    with job_lock:
        jobs[job_id]["status"] = "done"
        jobs[job_id]["current_track"] = None

def discover_reject(key, user, song_ids):
    """"Not for me": delete these Discover songs now and take them off the playlists."""
    with _discover_state_lock:
        all_state = _discover_load(DISCOVER_STATE_FILE)
        state = all_state.get(key, {})
        nd_cfg = nd_user_config(user)
        user_dir = _discover_user_dir(key)
        removals, removed = [], 0
        for mix, spec in DISCOVER_MIXES.items():
            batch = state.get(mix) or {}
            gone = [t for t in batch.get("tracks", []) if t["id"] in song_ids]
            if not gone:
                continue
            for t in gone:
                state.setdefault("history", {})[_discover_history_key(t["artist"], t["title"])] = \
                    {"at": int(time.time()), "result": "reject"}
                path = _discover_remote_path(t, user_dir)
                if path:
                    removals.append(path)
            batch["tracks"] = [t for t in batch["tracks"] if t["id"] not in song_ids]
            removed += len(gone)
            try:
                _discover_replace_songs(nd_cfg, batch["playlist_id"], [t["id"] for t in batch["tracks"]])
            except Exception as e:
                print(f"[discover] couldn't update {spec['playlist']}: {e}", file=sys.stderr)
        if removals:
            _discover_apply(load_ssh_config(), user_dir, [], removals)
        all_state[key] = state
        _discover_save(DISCOVER_STATE_FILE, all_state)
    return removed

def _discover_check_ratings(key, user, state):
    """Songs someone rated 1 star in any Navidrome client count as "Not for me"."""
    nd_cfg = nd_user_config(user)
    bad = []
    for mix in DISCOVER_MIXES:
        batch = state.get(mix) or {}
        if not batch.get("tracks") or not batch.get("playlist_id"):
            continue
        try:
            entries = nd_subsonic("getPlaylist", cfg=nd_cfg, id=batch["playlist_id"]).get("playlist", {}).get("entry", [])
        except Exception:
            continue
        bad += [e["id"] for e in entries if e.get("userRating") == 1]
    if bad:
        n = discover_reject(key, user, set(bad))
        print(f"[discover] {key}: removed {n} song(s) rated 1 star", file=sys.stderr)

def _discover_due(mix, user_cfg, last_run, now):
    hour = int(user_cfg.get("hour", 6))
    slot = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if now < slot:
        slot -= timedelta(days=1)
    if DISCOVER_MIXES[mix]["every"] == "week":
        while slot.weekday() != int(user_cfg.get("weekday", 0)):
            slot -= timedelta(days=1)
    return (last_run or 0) < slot.timestamp()

def discover_users():
    users = [None]
    for key, cfg in _discover_load(DISCOVER_CONFIG_FILE).items():
        if cfg.get("user") and not is_default_user(cfg["user"]):
            users.append(cfg["user"])
    return users

def discover_scheduler_loop():
    time.sleep(120)
    while True:
        try:
            for user in discover_users():
                key = _discover_user_key(user)
                user_cfg = discover_user_config(user)
                state = _discover_load(DISCOVER_STATE_FILE).get(key, {})
                try:
                    _discover_check_ratings(key, user, state)
                except Exception as e:
                    print(f"[discover] rating check for {key}: {e}", file=sys.stderr)
                for mix in DISCOVER_MIXES:
                    if user_cfg[mix].get("enabled") and \
                            _discover_due(mix, user_cfg, (state.get(mix) or {}).get("last_run"), datetime.now()):
                        discover_run(user, mix)
                        state = _discover_load(DISCOVER_STATE_FILE).get(key, {})
        except Exception as e:
            print(f"[discover] scheduler error: {e}", file=sys.stderr, flush=True)
        time.sleep(300)

threading.Thread(target=discover_scheduler_loop, daemon=True).start()


@app.route("/discover", methods=["GET"])
def discover_get():
    user = current_user()
    key = _discover_user_key(user)
    cfg = discover_user_config(user)
    state = _discover_load(DISCOVER_STATE_FILE).get(key, {})
    now = datetime.now()
    mixes = {}
    for mix, spec in DISCOVER_MIXES.items():
        b = state.get(mix) or {}
        mixes[mix] = {"playlist": spec["playlist"], "playlist_id": b.get("playlist_id"),
                      "enabled": bool(cfg[mix].get("enabled")), "size": cfg[mix].get("size"),
                      "song_ids": [t["id"] for t in b.get("tracks", [])],
                      "generated_at": b.get("generated_at"), "last_run": b.get("last_run"),
                      "last_error": b.get("last_error"), "job_id": b.get("job_id"),
                      "running": _discover_running.get(key) == mix,
                      "due": cfg[mix].get("enabled") and _discover_due(mix, cfg, b.get("last_run"), now)}
    hist = state.get("history", {})
    return jsonify({"mixes": mixes, "weekday": cfg["weekday"], "hour": cfg["hour"],
                    "listenbrainz_user": cfg["listenbrainz_user"], "keep_plays": DISCOVER_KEEP_PLAYS,
                    "kept_playlist": DISCOVER_KEPT_PLAYLIST,
                    "kept_total": sum(1 for h in hist.values() if h.get("result") == "keep"),
                    "picked_total": len(hist)})

@app.route("/discover/config", methods=["POST"])
def discover_set_config():
    user = current_user()
    key = _discover_user_key(user)
    data = request.json or {}
    with _discover_state_lock:
        all_cfg = _discover_load(DISCOVER_CONFIG_FILE)
        cfg = all_cfg.get(key, {})
        for mix, (lo, hi) in DISCOVER_SIZE_LIMITS.items():
            if isinstance(data.get(mix), dict):
                m = cfg.setdefault(mix, {})
                if "enabled" in data[mix]:
                    m["enabled"] = bool(data[mix]["enabled"])
                if "size" in data[mix]:
                    m["size"] = max(lo, min(hi, int(data[mix]["size"])))
        if "weekday" in data:
            cfg["weekday"] = max(0, min(6, int(data["weekday"])))
        if "hour" in data:
            cfg["hour"] = max(0, min(23, int(data["hour"])))
        if "listenbrainz_user" in data:
            cfg["listenbrainz_user"] = re.sub(r"[^\w.\-]", "", str(data["listenbrainz_user"]))[:64]
        if not is_default_user(user):
            cfg["user"] = user
        all_cfg[key] = cfg
        _discover_save(DISCOVER_CONFIG_FILE, all_cfg)
    return discover_get()

@app.route("/discover/run", methods=["POST"])
def discover_run_now():
    user = current_user()
    mix = (request.json or {}).get("mix", "weekly")
    if mix not in DISCOVER_MIXES:
        return jsonify({"error": "Unknown mix"}), 400
    if _discover_running.get(_discover_user_key(user)):
        return jsonify({"error": "A Discover mix is being made right now"}), 409
    threading.Thread(target=discover_run, args=(user, mix, "made now"), daemon=True).start()
    return jsonify({"ok": True})

@app.route("/discover/feedback", methods=["POST"])
def discover_feedback():
    """keep = star it (it moves into the library at the next run); reject = "Not
    for me": deleted now, never picked again; unkeep = take the star off."""
    user = current_user()
    data = request.json or {}
    song_id, action = data.get("song_id"), data.get("action")
    if not song_id or action not in ("keep", "unkeep", "reject"):
        return jsonify({"error": "song_id and action (keep, unkeep, reject) needed"}), 400
    key = _discover_user_key(user)
    state = _discover_load(DISCOVER_STATE_FILE).get(key, {})
    if not any(t["id"] == song_id for m in DISCOVER_MIXES for t in (state.get(m) or {}).get("tracks", [])):
        return jsonify({"error": "That song isn't in your Discover mixes"}), 404
    if action == "reject":
        return jsonify({"ok": True, "removed": discover_reject(key, user, {song_id})})
    nd_subsonic("star" if action == "keep" else "unstar", cfg=nd_user_config(user), id=song_id)
    return jsonify({"ok": True})


# ─── Lyrics search ────────────────────────────────────────────────────────────
# Search the library by a line of lyrics (LunaDrome's search bar). None of the
# files carry lyrics and Navidrome's search doesn't look inside them, so this
# keeps its own index: each library song's lyrics fetched once from LRCLIB (by
# Navidrome song id), checked again after 30 days when nothing was found.
# Filled in the background, a song every ~2 seconds (LRCLIB rate-limits), so a
# big library takes a few hours the first time.

import math, unicodedata

LYRICS_INDEX_FILE = "/root/.ssh/lyrics_index.json"
LRCLIB_HEADERS = {"User-Agent": "SpotiDrome (https://github.com/Lun-Astra/SpotiDrome)"}
_lyrics_lock = threading.Lock()
_lyrics_index = None      # {song_id: {artist, title, album, status, lyrics, checked_at}}
_lyrics_state = {"running": False, "checked": 0, "todo": 0, "last_run": None}

def load_lyrics_index():
    global _lyrics_index
    with _lyrics_lock:
        if _lyrics_index is None:
            try:
                with open(LYRICS_INDEX_FILE) as f:
                    _lyrics_index = json.load(f)
            except (FileNotFoundError, ValueError):
                _lyrics_index = {}
        return _lyrics_index

def save_lyrics_index():
    with _lyrics_lock:
        data = json.dumps(_lyrics_index or {})
    tmp = LYRICS_INDEX_FILE + ".tmp"
    with open(tmp, "w") as f:
        f.write(data)
    os.replace(tmp, LYRICS_INDEX_FILE)

_LYRICS_TITLE_NOISE = re.compile(
    r"\s*[\(\[][^)\]]*(remaster|official|video|audio|lyric|visuali|4k|hd|explicit|version|edit|mix|cover)[^)\]]*[\)\]]",
    re.I)

def _lyrics_clean_title(title):
    t = _LYRICS_TITLE_NOISE.sub("", title or "")
    t = re.sub(r"\s+-\s+.*(remaster|version|edit|live|mix).*$", "", t, flags=re.I)
    return t.strip() or (title or "")

def _lyrics_primary_artist(artist):
    return re.split(r",|\s+feat\.?\s+|\s+ft\.?\s+|\s+&\s+", artist or "", maxsplit=1, flags=re.I)[0].strip()

def _lrclib_lookup(song):
    """(status, lyrics) for one Navidrome song: "found", "instrumental" or "none".
    Raises on a network/server error, so the song is simply tried next run."""
    artist = _lyrics_primary_artist(song.get("artist"))
    title = _lyrics_clean_title(song.get("title"))
    duration = song.get("duration") or 0
    r = http.get("https://lrclib.net/api/get", headers=LRCLIB_HEADERS, timeout=20, params={
        "artist_name": artist, "track_name": title, "album_name": song.get("album") or "", "duration": duration})
    if r.status_code == 200:
        d = r.json() or {}
        if d.get("plainLyrics"):
            return "found", d["plainLyrics"]
        if d.get("instrumental"):
            return "instrumental", ""
    elif r.status_code != 404:
        r.raise_for_status()
    r = http.get("https://lrclib.net/api/search", headers=LRCLIB_HEADERS, timeout=20,
                     params={"artist_name": artist, "track_name": title})
    r.raise_for_status()
    results = r.json() or []
    # Closest length first; a different recording of the same song is fine for searching.
    with_lyrics = sorted((x for x in results if x.get("plainLyrics")),
                         key=lambda x: abs((x.get("duration") or 0) - duration))
    if with_lyrics and (not duration or abs((with_lyrics[0].get("duration") or 0) - duration) <= 30):
        return "found", with_lyrics[0]["plainLyrics"]
    if any(x.get("instrumental") for x in results):
        return "instrumental", ""
    return "none", ""

def _all_library_songs():
    cfg = load_nd_config()
    songs, offset = [], 0
    while cfg:
        page = nd_subsonic("search3", cfg=cfg, query="", songCount=500, songOffset=offset,
                           artistCount=0, albumCount=0).get("searchResult3", {}).get("song", [])
        songs += page
        offset += len(page)
        if len(page) < 500:
            break
    return songs

def lyrics_index_update():
    """Fetch lyrics for library songs not in the index yet (or not found 30+ days
    ago), and forget songs that left the library."""
    index = load_lyrics_index()
    songs = _all_library_songs()
    if not songs:
        return
    ids = {s["id"] for s in songs}
    now = time.time()
    with _lyrics_lock:
        for gone in [k for k in index if k not in ids]:
            del index[gone]
    todo = [s for s in songs if s["id"] not in index
            or (index[s["id"]]["status"] == "none" and now - index[s["id"]].get("checked_at", 0) > 30 * 86400)]
    _lyrics_state.update(running=True, checked=0, todo=len(todo))
    print(f"[lyrics] {len(todo)} song(s) to look up, {len(index)} indexed", file=sys.stderr)
    try:
        for n, song in enumerate(todo, 1):
            try:
                status, lyrics = _lrclib_lookup(song)
            except Exception as e:
                print(f"[lyrics] {song.get('artist')} - {song.get('title')}: {e}", file=sys.stderr)
                # Too many requests: wait as long as LRCLIB asks (at least a minute).
                resp = getattr(e, "response", None)
                wait = 30
                if resp is not None and resp.status_code == 429:
                    try:
                        wait = max(60, int(resp.headers.get("Retry-After", 60)))
                    except ValueError:
                        wait = 60
                time.sleep(wait)
                continue
            with _lyrics_lock:
                index[song["id"]] = {"artist": song.get("artist") or "", "title": song.get("title") or "",
                                     "album": song.get("album") or "", "status": status,
                                     "lyrics": lyrics, "checked_at": now}
            _lyrics_state["checked"] = n
            if n % 50 == 0:
                save_lyrics_index()
            time.sleep(2)
    finally:
        save_lyrics_index()
        _lyrics_state.update(running=False, last_run=datetime.utcnow().isoformat())

def lyrics_index_loop():
    time.sleep(120)
    while True:
        try:
            lyrics_index_update()
        except Exception as e:
            print(f"[lyrics] update failed: {e}", file=sys.stderr)
            _lyrics_state["running"] = False
        time.sleep(6 * 3600)   # new downloads get their lyrics within a few hours

threading.Thread(target=lyrics_index_loop, daemon=True).start()

def _lyrics_words(text):
    text = unicodedata.normalize("NFKD", text or "").lower()
    text = "".join(c for c in text if not unicodedata.combining(c) and c not in "'’")
    return re.findall(r"\w+", text)

_lyrics_df_cache = {"size": -1, "df": {}, "docs": {}}

def _lyrics_doc_words():
    """Per indexed song its lyric words (joined, and as a set), plus how many songs
    hold each word; rebuilt when the index changes size."""
    with _lyrics_lock:
        entries = {k: v for k, v in (_lyrics_index or {}).items() if v.get("status") == "found"}
    if _lyrics_df_cache["size"] != len(entries):
        docs, df = {}, {}
        for k, v in entries.items():
            words = _lyrics_words(v.get("lyrics"))
            docs[k] = (" ".join(words), set(words), v)
            for w in docs[k][1]:
                df[w] = df.get(w, 0) + 1
        _lyrics_df_cache.update(size=len(entries), df=df, docs=docs)
    return _lyrics_df_cache["docs"], _lyrics_df_cache["df"]

def search_lyrics(query, limit=20):
    """Songs whose lyrics hold the query: the words in that order first, then songs
    holding nearly all of it (a line half-remembered or slightly wrong). Rare words
    weigh more than common ones, so "crawling in my skin" needs "crawling", not
    just "in my skin"."""
    q = _lyrics_words(query)
    if len(q) < 2:
        return []
    phrase = " ".join(q)
    qset = set(q)
    docs, df = _lyrics_doc_words()
    n = max(1, len(docs))
    weight = {w: math.log((n + 1) / (df.get(w, 0) + 0.5)) for w in qset}
    total = sum(weight.values()) or 1
    hits = []
    for song_id, (joined, words, e) in docs.items():
        if f" {phrase} " in f" {joined} ":
            score = 2.0
        else:
            score = sum(weight[w] for w in qset & words) / total
            if score < 0.8:
                continue
        lines = [l for l in (e.get("lyrics") or "").splitlines() if l.strip()]
        best_line = max(lines, key=lambda l: sum(weight[w] for w in qset & set(_lyrics_words(l))), default="")
        hits.append((score, song_id, e, best_line.strip()))
    hits.sort(key=lambda h: -h[0])
    return [{"id": sid, "title": e["title"], "artist": e["artist"], "album": e["album"],
             "line": line, "exact": score >= 2} for score, sid, e, line in hits[:limit]]

@app.route("/search/lyrics")
def search_lyrics_route():
    query = (request.args.get("q") or "").strip()
    try:
        limit = max(1, min(50, int(request.args.get("limit", 20))))
    except ValueError:
        limit = 20
    load_lyrics_index()
    with _lyrics_lock:
        found = sum(1 for v in _lyrics_index.values() if v.get("status") == "found")
        total = len(_lyrics_index)
    return jsonify({"results": search_lyrics(query, limit), "indexed": total, "with_lyrics": found,
                    "updating": _lyrics_state["running"],
                    "progress": {"checked": _lyrics_state["checked"], "todo": _lyrics_state["todo"]}})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
