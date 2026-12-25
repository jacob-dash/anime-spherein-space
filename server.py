"""AnimeViewer: AnimDL in a phone browser.

A small web server that uses the local AnimDL installation as a library: search
a title, list its episodes, extract the streams, and play them in AnimDL's own
browser player (hls.js + SubtitlesOctopus). Every playlist, key and subtitle is
fetched here, with the headers the source demands, and passed on. Video segments
come through here too, except from CDNs that serve them to any page (open CORS):
those the viewer's browser fetches itself ("direct play", so that CDN sees the
viewer's address; ANIMEVIEWER_DIRECT=off sends everything through here). Only
addresses AnimDL returned or that were found in its playlists can be fetched,
and only on the public internet.

It listens on loopback (every address in the cluster, where only the gateway may
reach it). The only sign-in is the spherein.space gateway's
(https://auth.spherein.space): it adds a v2 X-Sphere-Auth assertion to every
request (checked by sphere_auth.py, pinned to --hostname), whose sub must be an
allowed GitHub account id (PostgreSQL, settings key "access": allowed_ids; with
none there, the gateway's allowedGithubIds). A browser on this PC itself, not
through the tunnel, may look and watch without signing in; a change made on this
PC (POST) also needs the X-Anime-Token header (local-token.txt in the data
folder). A guest link's assertion (amr "guest") may browse and watch within a
per-visitor budget, but sees the owner's AniList as not connected and gets 403
on every write.

Everything from AniList (calendar, search, show details, the owner's lists and
"episode watched") comes through NewsMap, the only AniList client on this PC:
it holds the sign-in and paces the requests. This server never sees the token.

Run it with AnimDL's own Python:  <animdl>\\.venv\\Scripts\\python.exe server.py
"""
import argparse
import base64
import gzip
import hashlib
import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import suppress
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit

ROOT = Path(__file__).resolve().parent
ANIMDL = Path(os.environ.get("ANIMDL_DIR") or Path.home() / "animdl")
STATE = Path(os.environ.get("ANIMEVIEWER_DATA") or Path(os.environ.get("LOCALAPPDATA") or ROOT) / "AnimeViewer")
STATE.mkdir(parents=True, exist_ok=True)

def _console(stream):
    """A real console window (on Windows, NUL also says it is a terminal, so ask the console itself)."""
    try:
        if stream is None or not stream.isatty():
            return False
        if os.name != "nt":
            return True
        import ctypes
        import msvcrt
        mode = ctypes.c_uint32()
        return bool(ctypes.windll.kernel32.GetConsoleMode(msvcrt.get_osfhandle(stream.fileno()), ctypes.byref(mode)))
    except (AttributeError, ValueError, OSError):
        return False


class _RotatingLog:
    """server.log, moved aside to server.log.1 whenever it passes 2 MB (at start and while running)."""
    LIMIT = 2_000_000

    def __init__(self, path):
        self.path, self.lock = path, threading.RLock()
        try:
            if path.stat().st_size > self.LIMIT:
                path.replace(path.with_suffix(".log.1"))
        except OSError:
            pass
        self.f = open(path, "a", buffering=1, encoding="utf-8")

    def write(self, text):
        with self.lock:
            n = self.f.write(text)
            if "\n" in text:
                try:
                    if os.fstat(self.f.fileno()).st_size > self.LIMIT:
                        self.f.close()   # Windows cannot rename a file that is open
                        try:
                            self.path.replace(self.path.with_suffix(".log.1"))
                        except OSError:
                            pass
                        self._reopen()
                except (OSError, ValueError):
                    if self.f.closed:
                        self._reopen()
            return n

    def _reopen(self):
        """The log again; when it cannot be opened (disk full, held by another program), nowhere: a closed
        file here would make every later log line raise inside the request that wrote it."""
        try:
            self.f = open(self.path, "a", buffering=1, encoding="utf-8")
        except OSError:
            self.f = open(os.devnull, "w", encoding="utf-8")

    def flush(self):
        with self.lock:
            self.f.flush()

    def isatty(self):
        return False

    def fileno(self):
        return self.f.fileno()

    def __getattr__(self, name):
        return getattr(self.f, name)


# No console (pythonw, or started detached by NewsMap/Nova with output thrown away): keep a log, moved aside past 2 MB.
# In a container (SPHERE_LOG_STDOUT=1) the output stays on stdout for the cluster's log.
if not (_console(sys.stdout) and _console(sys.stderr)) and not os.environ.get("SPHERE_LOG_STDOUT"):
    sys.stdout = sys.stderr = _RotatingLog(STATE / "server.log")

# This server's own modules and its HTTP library are imported before AnimDL's folder goes on the path: a file
# of the same name in that checkout must never stand in for the sign-in check.
import httpcore  # noqa: E402
import httpx  # noqa: E402
from sphere_auth import identity as sphere_identity  # noqa: E402
from sphere_errors import Errors  # noqa: E402
from sphere_kit import build_info, health, write_atomic  # noqa: E402
import sphere_pg  # noqa: E402
import sphere_search  # noqa: E402
import watch_party  # noqa: E402
import watch_state  # noqa: E402

sys.path.insert(0, str(ANIMDL))
os.chdir(ANIMDL)   # AnimDL reads ./animdl_config.yml


class _AnimDL:
    """The parts of AnimDL this server uses."""


_animdl, _animdl_lock = None, threading.Lock()


def animdl():
    """AnimDL, loaded the first time a source is asked for (a show's match, its episodes, a stream). Until
    then the server does without it: about 9 MB less while nobody is watching, and a quicker start."""
    global _animdl
    if _animdl is None:
        with _animdl_lock:
            if _animdl is None:
                from animdl.core.cli.helpers import ensure_extraction
                from animdl.core.cli.helpers.searcher import provider_searcher_mapping
                from animdl.core.codebase import providers
                from animdl.core.config import DEFAULT_PROVIDER
                loaded = _AnimDL()
                loaded.ensure_extraction, loaded.searchers = ensure_extraction, provider_searcher_mapping
                loaded.providers, loaded.default = providers, DEFAULT_PROVIDER
                log(f"[animdl] loaded (provider {DEFAULT_PROVIDER})")
                _animdl = loaded
    return _animdl

PLAYERS = ANIMDL / "animdl" / "core" / "cli" / "helpers" / "players"
WEB = ROOT / "web"
STATIC = {   # path -> (file, content type)
    "/tv.apk": (ROOT / "firetv" / "AnimeTV.apk", "application/vnd.android.package-archive"),   # the Fire TV app (firetv/build.sh)
    "/hls.min.js": (PLAYERS / "hls.min.js", "text/javascript"),
    "/ass/subtitles-octopus.js": (PLAYERS / "ass" / "subtitles-octopus.js", "text/javascript"),
    "/ass/subtitles-octopus-worker.js": (PLAYERS / "ass" / "subtitles-octopus-worker.js", "text/javascript"),
    "/ass/subtitles-octopus-worker.wasm": (PLAYERS / "ass" / "subtitles-octopus-worker.wasm", "application/wasm"),
    "/ass/default.woff2": (PLAYERS / "ass" / "default.woff2", "font/woff2"),
}
OWNER_ONLY_STATIC = {"/tv.apk"}   # the owner's own Fire TV build, not for guest links
OPEN = {   # served without a session
    "/manifest.json": (WEB / "manifest.json", "application/manifest+json"),
    "/icon.svg": (WEB / "icon.svg", "image/svg+xml"),
    "/tv.js": (WEB / "tv.js", "text/javascript"),
    "/sphere-ui.css": (WEB / "sphere-ui.css", "text/css"),   # shared theme tokens (auth-spherein-space/clients)
    "/sphere-media.css": (WEB / "sphere-media.css", "text/css"),   # browse UI shared with anime, manga and west
    "/party.js": (WEB / "party.js", "text/javascript"),   # the owner's side of a watch party (same file in west)
}
REVALIDATE = {"/tv.js", "/sphere-ui.css", "/sphere-media.css", "/party.js"}   # change with the page: always asked again (ETag), never stale
MAX_SOURCES = 6
MEDIA_IDLE = 6 * 3600      # a source nobody has touched for this long is forgotten
MEDIA_KEPT = 60
MEDIA_STORED = 86400       # in the database a day: a restart, or a copy of the server beside this one, can go on with it
MEDIA_ROWS = 400           # and no more than this many
HEADERS = {
    "X-Robots-Tag": "noindex, nofollow",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "SAMEORIGIN",
    "X-Answered-By": "anime",   # this server's own answer, a 502 or 504 included; one made in front of it has none
}


def log(*parts):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *parts, flush=True)


class Problem(Exception):
    def __init__(self, status, text):
        super().__init__(text)
        self.status, self.text = status, text


# PostgreSQL since 2026-12-09 (art.json and access.json in the data folder before): table art (AniList id ->
# [checked at, picture url]) and table settings (key "access": {"allowed_ids": [...]}). Since 2026-12-13 also
# progress (the owner's watch progress as it was kept until December 2026, see WatchStore) and picks (AniList id -> the
# AnimDL show chosen by hand when the automatic match was wrong). Migrations are append-only.
DB = sphere_pg.Db("anime", ROOT, [sphere_pg.kv_table_sql("art") + "; " + sphere_pg.kv_table_sql("settings"),
                                  sphere_pg.kv_table_sql("progress") + "; " + sphere_pg.kv_table_sql("picks"),
                                  sphere_pg.kv_table_sql("media"), sphere_pg.kv_table_sql("watch")],
                  lambda text: Problem(503, text), log, STATE)
art_kv = sphere_pg.KV(DB, "art", "art.json")
settings = sphere_pg.KV(DB, "settings", "access.json")
progress_kv = sphere_pg.KV(DB, "progress", "progress.json")
picks_kv = sphere_pg.KV(DB, "picks", "picks.json")
media_kv = sphere_pg.KV(DB, "media", "media.json")   # the sources being played (class Media), for a day
SEARCH = sphere_search.Search(DB, log)   # find by meaning, "More like this"; quietly nothing without its tables


def _record_error(sql, params):
    if not DB.ready.is_set():
        raise ConnectionError("not ready")
    with DB.pool.connection(timeout=3) as c:
        c.execute(sql, params or None)


# Unhandled errors and 500s, one row per distinct problem in the table sphere_errors (sphere_errors.py).
# No messages: the scrapers' errors can name the show somebody watches.
ERRORS = Errors("anime", _record_error if DB.pool else None, build=build_info(ROOT).get("commit"), root=ROOT,
                messages=False, spool=STATE / "errors.spool")
ERROR_ROUTES = {f"/api/{name}" for name in (
    "art", "calendar", "episodes", "find", "info", "lists", "match", "me", "pick", "play", "play/more", "progress", "season",
    "skips", "stats", "watched", "watching")} | {"/", "/login", "/healthz", "/csp-report", "/player.html"}
AWAY = (httpx.TransportError, httpx.HTTPStatusError, OSError, FutureTimeout)   # a source that is away, not a bug here


CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def digits(text, most=12):
    """A plain decimal number ("²" and other Unicode digits pass str.isdigit, then fail int())."""
    return text.isascii() and text.isdigit() and len(text) <= most


# IPv6 ranges that carry an IPv4 address inside (6to4, Teredo, NAT64): they count as global, yet where a
# gateway for them exists they lead to whatever IPv4 address was put in, private ones included.
TUNNELLED = [ipaddress.ip_network(n) for n in ("2002::/16", "2001::/32", "64:ff9b::/96", "64:ff9b:1::/48")]


def public_ip(ip):
    """An address on the public internet: not this PC, the home network, link-local/cloud metadata or multicast."""
    try:
        a = ipaddress.ip_address(str(ip).split("%")[0])
    except ValueError:
        return False
    if a.version == 6 and a.ipv4_mapped:
        a = a.ipv4_mapped
    if a.version == 6 and any(a in n for n in TUNNELLED):
        return False
    return a.is_global and not a.is_multicast


class PublicOnly(httpcore.NetworkBackend):
    """Connects only to public internet addresses. Sources choose the addresses AnimDL and the relay fetch
    (playlists, subtitles, redirects), so none of them may reach this PC, the home network or the cluster.
    The address checked is the address connected to, so a name that resolves differently a moment later
    changes nothing."""

    def __init__(self):
        self.real = httpcore.SyncBackend()

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        try:
            found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as e:
            raise httpcore.ConnectError(f"cannot resolve {host}: {e}") from None
        addresses = list(dict.fromkeys(f[4][0] for f in found))
        if not addresses or not all(public_ip(a) for a in addresses):
            raise httpcore.ConnectError(f"{host} is not a public internet address")
        last = None
        for address in addresses:   # the numeric address: nothing is resolved a second time
            try:
                return self.real.connect_tcp(address, port, timeout=timeout, local_address=local_address,
                                             socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                last = e
        raise last

    def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise httpcore.ConnectError("not a public internet address")

    def sleep(self, seconds):
        time.sleep(seconds)


TLS = httpx.create_ssl_context()   # one set of trusted certificates for the three clients, not one each (1 MB less)


class PublicTransport(httpx.HTTPTransport):
    """httpx's transport over a connection pool that connects through PublicOnly. No proxy settings from the
    environment are read (trust_env off here and on the client), so nothing routes around the check."""

    def __init__(self, limits):
        super().__init__(verify=TLS, trust_env=False, limits=limits)
        self._pool = httpcore.ConnectionPool(
            ssl_context=TLS, max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections, keepalive_expiry=limits.keepalive_expiry,
            http1=True, http2=False, network_backend=PublicOnly())


def public_only(limits=httpx.Limits(max_connections=100, max_keepalive_connections=20), **settings):
    """A client that connects to public internet addresses only. Checked by trying: if this PC's own address
    is not refused (the libraries changed underneath), the server does not start."""
    client = httpx.Client(transport=PublicTransport(limits), trust_env=False, **settings)
    for probe in ("http://127.0.0.1:9/", "http://[::1]:9/", "http://10.77.0.1:9/", "http://169.254.169.254/"):
        try:
            client.get(probe, timeout=2)
        except httpx.ConnectError as e:
            if "not a public internet address" in str(e):
                continue
        except httpx.HTTPError:
            pass
        raise RuntimeError(f"httpx/httpcore changed: {probe} was not refused, so this client is not limited to public addresses")
    return client


# One pooled client for NewsMap, Kitsu and YouTube's stills, so connections (and TLS) are reused. Fixed hosts,
# redirects not followed; NewsMap is on loopback (hostlink in the cluster), so this one is not public-only.
web = httpx.Client(timeout=15, verify=TLS, trust_env=False, headers={"Accept": "application/json", "User-Agent": "AnimeViewer"},
                   limits=httpx.Limits(max_connections=32, max_keepalive_connections=8))


class _Flight:
    """One answer being made: whoever asked for the same key meanwhile gets this answer, or this error."""
    __slots__ = ("done", "value", "error")

    def __init__(self):
        self.done, self.value, self.error = threading.Event(), None, None


class TTLCache:
    """key -> value for a while. Requests for the same missing key at the same time wait for one answer;
    when making it fails they all get that failure at once, instead of each trying again in turn (a NewsMap
    that hangs for 15 s would otherwise hold the tenth waiter for 150 s)."""

    KEEP = 86400   # longer than any lifetime asked for below: an entry this old is never served again

    def __init__(self, size=1000):
        self.size, self.data, self.lock, self.pending, self.swept = size, {}, threading.Lock(), {}, 0.0

    def get(self, key, seconds, make, force=False):
        if not force and (hit := self.fresh(key, seconds)):
            return hit[1]
        with self.lock:
            flight = self.pending.get(key)
            mine = flight is None
            if mine:
                flight = self.pending[key] = _Flight()
        if not mine:
            flight.done.wait()
            if flight.error is not None:
                raise flight.error
            return flight.value
        try:
            flight.value = make()
            self.put(key, flight.value)
            return flight.value
        except BaseException as e:
            flight.error = e
            raise
        finally:
            with self.lock:
                self.pending.pop(key, None)
            flight.done.set()

    def fresh(self, key, seconds):
        hit = self.data.get(key)
        return hit if hit and time.time() - hit[0] < seconds else None

    def put(self, key, value):
        with self.lock:
            now = time.time()
            if now - self.swept > 60:   # old answers (a 700 KB list, a season) are let go instead of kept until 1000 pile up
                self.swept = now
                for k in [k for k, v in self.data.items() if now - v[0] > self.KEEP]:
                    del self.data[k]
            if len(self.data) >= self.size:   # the older half goes
                for k in sorted(self.data, key=lambda k: self.data[k][0])[: self.size // 2]:
                    del self.data[k]
            self.data[key] = (time.time(), value)

    def drop(self, *keys):
        with self.lock:
            for k in keys:
                self.data.pop(k, None)


cache = TTLCache()


class WatchedFile:
    """A file's parsed contents, read again only when it changes (looked at no more than once a second)."""

    def __init__(self, path, parse, default=None):
        self.path, self.parse, self.default = Path(path), parse, default
        self.stamp, self.checked, self.value, self.lock = None, -1.0, default, threading.Lock()

    def get(self):
        if time.monotonic() - self.checked < 1:
            return self.value
        with self.lock:
            self.checked = time.monotonic()
            try:
                st = self.path.stat()
            except OSError:
                self.stamp, self.value = None, self.default
                return self.value
            if (st.st_mtime_ns, st.st_size) != self.stamp:
                try:
                    self.value = self.parse(self.path.read_bytes())
                except (OSError, ValueError, TypeError) as e:
                    log(f"[files] cannot read {self.path.name}: {type(e).__name__}")
                    self.value = self.default
                self.stamp = (st.st_mtime_ns, st.st_size)
            return self.value


# ------------------------------------------------------------- sign-in ----
# The spherein.space gateway is the only sign-in: it vouches for the visitor in
# a v2 X-Sphere-Auth assertion. The GitHub account ids allowed in are in
# the settings table, key "access" ({"allowed_ids": [...]}; access.json before), or else the gateway's owner list
# (allowedGithubIds in auth-spherein-space/sphere.config.json; NewsMap's ADMIN_GITHUB_IDS only when that
# file can't be read). All are re-read when they change, so no restart is needed.

INFRA = Path.home() / "Desktop" / "Infrastructure"
NEWSMAP_ENV = Path(os.environ.get("NEWSMAP_DIR") or INFRA / "NewsMap") / ".env"
SPHERE_CONFIG = Path(os.environ.get("SPHERE_AUTH_DIR") or next(
    (d for d in (ROOT.parent / "auth-spherein-space", INFRA / "auth-spherein-space") if (d / "sphere.config.json").is_file()),
    INFRA / "auth-spherein-space")) / "sphere.config.json"


def parse_env(raw):
    found = {}
    for line in raw.decode("utf-8", "replace").splitlines():
        name, sep, value = line.strip().partition("=")
        if sep and not name.startswith("#"):
            found[name.strip()] = value.strip().strip('"').strip("'")
    return found


def parse_object(raw):
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return data


newsmap_env = WatchedFile(NEWSMAP_ENV, parse_env, {})
sphere_config = WatchedFile(SPHERE_CONFIG, lambda raw: parse_object(raw.decode("utf-8-sig")), {})


def owner_ids(config, env):
    """The gateway's allowedGithubIds; NewsMap's ADMIN_GITHUB_IDS only when the gateway's config can't be read."""
    ids = config.get("allowedGithubIds")
    if not isinstance(ids, list):
        ids = env.get("ADMIN_GITHUB_IDS", "").replace(" ", "").split(",")
    return [str(i) for i in ids]


class Gate:
    def __init__(self):
        self._access = {}
        self._ids, self._ids_from = frozenset(), None
        threading.Thread(target=self._follow, name="access", daemon=True).start()

    def _follow(self):
        """settings["access"], read every 5 s on this thread, never on a request's: with the database away a
        read waits 5 s, and the sign-in check must not wait with it. The last copy is kept meanwhile."""
        while True:
            try:
                found = settings.get("access")
                found = found if isinstance(found, dict) else {}
                if found != self._access:
                    self._access = found
            except Problem:
                pass
            except Exception as e:   # noqa: BLE001 - this thread must keep going
                log(f"[access] {type(e).__name__}: {str(e)[:120]}")
            time.sleep(5)

    def access(self):
        return self._access

    def allowed_ids(self):
        raw, config, env = self.access(), sphere_config.get(), newsmap_env.get()
        if self._ids_from is None or any(a is not b for a, b in zip(self._ids_from, (raw, config, env))):
            ids = raw.get("allowed_ids")
            if not ids:   # the gateway's owner, when access.json names nobody
                ids = owner_ids(config, env)
            self._ids = frozenset(str(i) for i in ids if str(i).isdigit())
            self._ids_from = (raw, config, env)
        return self._ids

    def sphere(self, token, hostname):
        """The account the spherein.space gateway vouches for in X-Sphere-Auth, while it is allowed.
        The assertion must be v2 and name this site (hostname), whatever the request's Host header says."""
        if not token or not token.startswith("v2."):   # most requests: skip reading the gateway's key file
            return None
        p = sphere_identity(token, None, guests=True, expect_host=hostname)
        if not p or str(p.get("sub")) not in self.allowed_ids():
            return None
        # A guest link is signed with the owner's id: it may browse and watch, never see or change the owner's AniList.
        amr = p.get("amr") if isinstance(p.get("amr"), list) else []
        guest = "guest" in amr
        return {"id": str(p["sub"]), "login": "guest" if guest else str(p.get("login") or ""), "avatar": "",
                "sphere": True, "guest": guest}


# ------------------------------------------------------------- AniList ----
# NewsMap is the only AniList client on this PC (its server/anime.js): it holds
# the owner's AniList sign-in, paces every request to AniList in one place, keeps
# the one copy of the list that every write updates, and decides what "episode
# watched" does (the same rule as its watch detector, so an episode marked here
# at 85 % is not written a second time). This server asks NewsMap's /api/anime
# routes over loopback as "this PC" (Host localhost), and never sees the token.
# When NewsMap is briefly down (a restart), the last answer is served instead.
# Adult titles are never shown here.

def newsmap_address():
    """NewsMap's own server (PORT) and the Host it takes as this PC: PUBLIC_URL's, which is localhost:3000 here
    (the edge's port; the node server behind it on 3001 answers only to that name)."""
    if os.environ.get("ANIMEVIEWER_NEWSMAP_URL"):   # in the cluster: http://10.77.0.1:3001 (hostlink), Host localhost:3000
        return os.environ["ANIMEVIEWER_NEWSMAP_URL"].rstrip("/"), os.environ.get("ANIMEVIEWER_NEWSMAP_HOST") or "localhost:3000"
    env = newsmap_env.get()
    port = env.get("PORT") or "3000"
    public = urlsplit(env.get("PUBLIC_URL") or "")
    host = public.netloc if public.hostname in ("localhost", "127.0.0.1") else f"localhost:{port}"
    return f"http://127.0.0.1:{port}", host


def newsmap(path, body=None, timeout=15):
    base, host = newsmap_address()
    headers = {"Host": host}
    # In the cluster this pod is not "this PC" to NewsMap: its cluster key says who is calling (NewsMap cluster-key.js).
    key = (os.environ.get("ANIMEVIEWER_NEWSMAP_KEY") or "").strip()
    if key and os.environ.get("ANIMEVIEWER_NEWSMAP_URL"):
        headers["X-NewsMap-Cluster"] = key
    try:
        if body is None:
            r = web.get(base + path, headers=headers, timeout=timeout)
        else:
            r = web.post(base + path, json=body, headers=headers, timeout=timeout)
    except httpx.HTTPError as e:
        raise Problem(503, "NewsMap is not answering, so AniList can't be reached right now.") from e
    if r.status_code >= 400:
        try:
            detail = str(r.json().get("error") or "")[:200]
        except ValueError:
            detail = ""
        if r.status_code == 404:
            raise Problem(404, "That show was not found.")
        if r.status_code in (401, 409) and "connected" in detail.lower():
            raise Problem(409, "AniList is not connected in NewsMap.")
        raise Problem(502, "AniList could not be reached." if r.status_code >= 500 or r.status_code == 429 else detail or "NewsMap refused that.")
    return r.json()


def remembered(key, seconds, make, force=False):
    """cache.get, but when NewsMap can't answer, the last answer (however old) instead of an error."""
    try:
        return cache.get(key, seconds, make, force)
    except Problem as e:
        hit = cache.data.get(key)
        if hit and e.status in (502, 503):
            log(f"[anilist] {key if isinstance(key, str) else key[0]}: NewsMap unavailable, serving the last answer")
            return hit[1]
        raise


def clean(items):
    return [i for i in items if isinstance(i, dict) and not i.get("adult")]


def calendar():
    return remembered("calendar", 900, lambda: {"items": clean(newsmap("/api/anime/schedule")["items"]), "from": "newsmap"})


def about(ids):
    """Cards from the catalogue (sphere_search.py) for these AniList ids, in their order. Opening one asks AniList,
    where info() still refuses an adult title."""
    cards = SEARCH.cards(ids)
    return clean([{"id": i, **cards[i]} for i in ids if i in cards])


def find(q):
    """Shows by name (AniList, through NewsMap) and by what they are about (the catalogue)."""
    def make():
        by_title = clean(newsmap("/api/anime/search?" + urlencode({"q": q, "n": 20}))["results"])
        return sphere_search.blend(q, by_title, about([i for i, _ in SEARCH.by_text(q, 24)]))
    return remembered(("find", q.lower()), 900, make)


def series(title):
    """A title without its season, part or film name: one key for a whole franchise."""
    return simple(SEQUEL.sub("", title or "")) or title


def more_like(anilist_id, shown, count):
    """The `count` shows nearest in meaning, one of each series and none of a series already shown."""
    seen = {series(m.get(k)) for m in shown for k in ("title", "romaji") if m.get(k)}
    ids, out = {m.get("id") for m in shown} | {anilist_id}, []
    for m in about([i for i in SEARCH.like(anilist_id, 100) if i not in ids]) if count > 0 else ():
        if (key := series(m["title"])) not in seen:
            seen.add(key)
            out.append(m)
    return out[:max(0, count)]


MORE_LIKE_THIS = 20   # shows in the row: AniList's recommendations (up to 14), then the nearest in meaning


def info(anilist_id):
    """One show, with its related seasons and AniList's recommendations (covers included)."""
    def make():
        m = newsmap(f"/api/anime/media/{anilist_id}")
        if not m or m.get("adult") or m.get("error"):
            raise Problem(404, "That show was not found.")
        m.pop("relations", None)
        m["related"] = clean(m.get("related") or [])
        m["recommended"] = clean(m.get("recommended") or [])
        m["recommended"] += more_like(anilist_id, [m, *m["related"], *m["recommended"]], MORE_LIKE_THIS - len(m["recommended"]))
        return m
    return remembered(("info", anilist_id), 3600, make)


SEASON_FORMATS = {"TV", "TV_SHORT", "ONA", "MOVIE"}


def season(name, year):
    def make():   # NewsMap's season, most popular first: the series and films, fifty of them
        items = newsmap("/api/anime/season?" + urlencode({"season": name, "year": year}))["items"]
        return [m for m in clean(items) if m.get("format") in SEASON_FORMATS][:50]
    return remembered(("season", name, year), 3600, make)


# A sharp wide picture for shows AniList has no banner for (the home page's big
# slides and Continue cards). In order: AniList's banner, Kitsu's banner, the banner
# of the season before it, the trailer's full-size YouTube still. NewsMap gives the
# AniList side (banner, MAL id, prequel's banner, trailer); Kitsu and YouTube are
# asked here. Kept on disk.
ART_KEEP, ART_MISS_KEEP = 14 * 86400, 86400
YOUTUBE_ID = re.compile(r"[\w-]{6,20}")
art_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="art")   # one slow lookup no longer holds up the rest


def _art_find(a):
    if a.get("banner"):
        return a["banner"]
    if a.get("mal"):
        try:
            r = web.get("https://kitsu.io/api/edge/mappings", timeout=10, headers={"Accept": "application/vnd.api+json"}, params={
                "filter[externalSite]": "myanimelist/anime", "filter[externalId]": a["mal"], "include": "item"})
            for it in r.json().get("included") or []:
                c = (it.get("attributes") or {}).get("coverImage") or {}
                if c.get("original") or c.get("large"):
                    return c.get("original") or c.get("large")
        except (httpx.HTTPError, ValueError):
            pass
    if a.get("prequelBanner"):
        return a["prequelBanner"]
    if YOUTUBE_ID.fullmatch(a.get("youtube") or ""):
        url = f"https://i.ytimg.com/vi/{a['youtube']}/maxresdefault.jpg"
        try:
            if web.head(url, timeout=8).status_code == 200:
                return url
        except httpx.HTTPError:
            pass
    return ""


def art(ids):
    now = time.time()
    keys = [str(i) for i in ids]
    try:
        known, stored = art_kv.get_many(keys), True
    except Problem:   # a cache: without the database it still answers, from fresh lookups only
        known, stored = {}, False
    fresh = lambda k: k in known and now - known[k][0] < (ART_KEEP if known[k][1] else ART_MISS_KEEP)  # noqa: E731
    want = [i for i, k in zip(ids, keys) if not fresh(k)]
    if want:
        try:
            found = newsmap("/api/anime/art?" + urlencode({"ids": ",".join(map(str, want))}))
        except Problem as e:
            log(f"[art] AniList lookup through NewsMap failed ({e.status})")
            found = {}
        if found:
            pairs = [(k, v) for k, v in found.items() if isinstance(v, dict)]
            pictures = list(art_pool.map(_art_find, [v for _, v in pairs]))
            new = {str(k): [now, picture] for (k, _), picture in zip(pairs, pictures)}
            known.update(new)
            if stored:
                try:
                    art_kv.put_many(new)
                except Problem:
                    pass
    return {k: known[k][1] for k in keys if k in known and known[k][1]}


# ---------------------------------------------------- AniList account ----
# The owner's AniList, through NewsMap (the account connected there). The name
# and profile address are never passed on. A short cache here only spares
# loopback trips: NewsMap keeps the real copy and updates it on every write.

LIST_STATUSES = ("CURRENT", "PLANNING", "COMPLETED", "PAUSED", "DROPPED")
LIST_FIELDS = ("id", "title", "format", "episodes", "mediaStatus", "season", "cover", "coverLarge", "color", "next")


def watching(force=False):
    def make():
        data = newsmap("/api/anime/watching" + ("?refresh=1" if force else ""))
        if not data.get("connected"):
            return {"connected": False, "entries": []}
        return {"connected": True, "entries": clean(data.get("entries") or [])}
    try:
        return remembered("watching", 60, make, force)
    except Problem as e:
        if e.status == 409:
            return {"connected": False, "entries": []}
        raise


def all_lists(force=False):
    """Every status of the AniList account connected in NewsMap (Rewatching counts as Watching)."""
    def make():
        data = newsmap("/api/anime/list" + ("?refresh=1" if force else ""), timeout=30)
        out, seen = {s: [] for s in LIST_STATUSES}, set()
        if not data.get("connected"):
            return {"connected": False, "lists": out}
        for lst in data.get("lists") or []:
            for e in lst.get("entries") or []:
                status = "CURRENT" if e.get("status") == "REPEATING" else e.get("status")
                if e.get("adult") or status not in out or (status, e.get("id")) in seen:
                    continue
                seen.add((status, e["id"]))
                out[status].append({k: e.get(k) for k in LIST_FIELDS}
                                   | {"score": e.get("avg"), "progress": e.get("progress") or 0, "mine": e.get("score") or 0,
                                      "updatedAt": e.get("updatedAt") or 0})
        for items in out.values():
            items.sort(key=lambda e: -e["updatedAt"])
        return {"connected": True, "lists": out}
    return remembered("lists", 60, make, force)


def mark_watched(media_id, episode):
    """Move AniList progress up to this episode (never down); finished shows become Completed. NewsMap's rule."""
    if not isinstance(episode, int) or isinstance(episode, bool) or not 0 < episode <= 100000:
        raise Problem(400, "Invalid episode")
    saved = newsmap("/api/anime/watched", {"mediaId": media_id, "episode": episode})
    cache.drop("watching", "lists")
    if saved.get("changed"):
        log(f"[anilist] marked {media_id} episode {episode} ({saved.get('status')})")
    return {"progress": saved.get("progress"), "status": saved.get("status"), "changed": bool(saved.get("changed"))}


# ------------------------------------------------------ watch progress ----
# Where the owner stopped in each episode, what was watched, and per show the audio, the source that last played and
# what a card needs. The rules are west's (watch_state.py, the same file; the examples are tests/progress-vectors.json):
# a page sends events with how long ago they happened, never its own copy of the state, and gets the merged state back.
# On top of those rules here: a show can be removed (what happened before that is forgotten, what came after it stays),
# and the facts about a show are each kept from the newest event that carried them.
watch_state.DONE_AT = 0.85   # an episode's ending and preview are longer than a film's credits
PROGRESS_KEY = re.compile(r"a:\d{1,9}|u:https?://[^\s\x00-\x1f\x7f]{1,400}")
PROGRESS_KEPT, PROGRESS_GONE_DAYS = 300, 90
PROGRESS_BODY = 128 * 1024   # a POST of up to 50 events, or of 20 shows from a page of before, each with its watched list
SITTING = re.compile(r"[\w-]{1,40}")


def _text(value, most):
    return value[:most] if isinstance(value, str) and not CONTROL.search(value) else ""


def _https(value):
    value = _text(value, 500)
    return value if value.startswith("https://") else ""


def _amount(value, low, high):
    """A plain number in [low, high], else None (booleans are not numbers here)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or not low <= value <= high:
        return None
    return int(value) if value == int(value) else float(value)


def now_ms():
    return int(time.time() * 1000)


def _facts(sent):
    """What a page may say about a show itself, by field; anything of a wrong type or size is left out."""
    url = _text(sent.get("url"), 400)
    found = {
        "id": _amount(sent.get("id"), 1, 999_999_999) if isinstance(sent.get("id"), int) else None,
        "url": url if urlsplit(url).scheme in ("http", "https") else None,
        "name": _text(sent.get("name"), 200), "cover": _https(sent.get("cover")), "banner": _https(sent.get("banner")),
        "src": _text(sent.get("src"), 80), "out": _amount(sent.get("out"), 0, 100000),   # out: the newest episode there is
    }
    found = {k: v for k, v in found.items() if v not in (None, "")}
    if isinstance(sent.get("dub"), bool):
        found["dub"] = sent["dub"]
    return found


def _known_key(key):
    if not isinstance(key, str) or not PROGRESS_KEY.fullmatch(key):
        raise Problem(400, "Bad progress")


def clean_progress(key, entry):
    """One show as a page of before December 2026 sent it (its whole copy), reduced to the known fields."""
    _known_key(key)
    updated = _amount(entry.get("updated"), 1, time.time() * 1000 + 86_400_000) if isinstance(entry, dict) else None
    if updated is None:
        raise Problem(400, "Bad progress")
    if entry.get("gone"):
        return {"gone": True, "updated": int(updated)}
    seen = entry.get("seen") if isinstance(entry.get("seen"), list) else []
    return {**_facts(entry), "updated": int(updated), "ep": _amount(entry.get("ep"), 0, 100000),
            "time": _amount(entry.get("time"), 0, 86400) or 0, "duration": _amount(entry.get("duration"), 0, 86400) or 0,
            "seen": sorted({n for n in (_amount(s, 0, 100000) for s in seen[:5000]) if n is not None})[:3000]}


def clean_event(sent):
    """(key, event) from what a page sent: {key, do: open | play | set | gone, age, ep, t, d, ended, sid, n, show}."""
    if not isinstance(sent, dict):
        raise Problem(400, "Bad progress")
    key, do = sent.get("key"), sent.get("do")
    _known_key(key)
    # How long ago, not when: clocks differ between devices, and a report can wait in a page for days. One that cannot
    # be placed (a device whose clock jumped) is not taken for something new.
    if _amount(sent.get("age", 0), 0, 60 * 86_400_000) is None:
        raise Problem(400, "Bad progress")
    event = {"do": do, "at": now_ms() - int(sent.get("age", 0)),
             "show": _facts(sent["show"]) if isinstance(sent.get("show"), dict) else {}}
    if do in ("open", "play"):
        ep, sid = _amount(sent.get("ep"), 0, 100000), sent.get("sid")
        if ep is None or not isinstance(sid, str) or not SITTING.fullmatch(sid):
            raise Problem(400, "Bad progress")
        event.update(unit=str(ep), sid=sid, n=int(_amount(sent.get("n"), 0, 1e9) or 0))
    elif do not in ("set", "gone"):
        raise Problem(400, "Bad progress")
    if do == "play":
        event.update(t=round(_amount(sent.get("t"), 0, 86400) or 0, 1), d=round(_amount(sent.get("d"), 0, 86400) or 0, 1),
                     ended=sent.get("ended") is True)
    return key, event


def take_facts(doc, facts, at):
    show, since = doc.setdefault("show", {}), doc.setdefault("since", {})
    for name, value in facts.items():
        if at >= since.get(name, 0):
            show[name], since[name] = value, at


def take_event(doc, event):
    at = event["at"]
    if event["do"] == "gone":
        doc["gone"] = max(doc.get("gone", 0), at)
        for part in ("seen", "unseen"):
            doc[part] = {unit: when for unit, when in doc[part].items() if when > at}
        doc["pos"] = {unit: p for unit, p in doc["pos"].items() if p["at"] > at}
        if doc["last"] and doc["last"]["at"] <= at:
            doc["last"] = None
        if doc["again"] <= at:
            doc["again"] = 0
        return
    if at <= doc.get("gone", 0):
        return
    take_facts(doc, event["show"], at)
    if event["do"] != "set":
        watch_state.apply(doc, event)


def adopt_progress(doc, old):
    """Takes in a whole copy of a show: from the table of the version before, or from a page of before. Its watched
    episodes are added to those known, and never taken away: a copy that lacks one may only be older."""
    at = min(int(old.get("updated") or 0), now_ms())
    if old.get("gone"):
        return take_event(doc, {"do": "gone", "at": at})
    if at <= doc.get("gone", 0):
        return
    take_facts(doc, _facts(old), at)
    mine = progress_of(doc)
    # Marked just before it was opened, so that an episode under way again counts as under way.
    marked = [unit for unit in map(str, old.get("seen") or []) if unit not in doc["seen"]]
    if marked:
        watch_state.apply(doc, {"do": "seen", "units": marked, "at": at - 2})
    ep, t, d = old.get("ep"), old.get("time") or 0, old.get("duration") or 0
    if ep is not None and (ep, t) != (mine.get("ep"), mine.get("time")):
        watch_state.apply(doc, {"do": "open", "unit": str(ep), "at": at - 1})
        if t:
            watch_state.apply(doc, {"do": "play", "unit": str(ep), "t": t, "d": d, "at": at})
    doc["at"] = max(doc["at"], at)


def progress_of(doc):
    """One show as the page keeps it: {updated, id, url, name, ..., ep: the one to play next, time, duration: its place,
    seen, places: {episode: [seconds, length]}, caught: true when `ep` is not out yet}, or {gone, updated}. The fields
    of before December 2026 mean what they did, so the version before reads it as its own."""
    number = lambda unit: _amount(float(unit), 0, 100000)   # noqa: E731
    units = {*doc["seen"], *doc["pos"], *([doc["last"]["unit"]] if doc["last"] else [])}
    if not units and doc.get("gone", 0) >= doc["at"] and doc.get("gone"):
        return {"gone": True, "updated": doc["gone"]}
    show = doc.get("show") or {}
    out = {"updated": doc["at"] or max((doc.get("since") or {}).values(), default=0), "id": None, "url": None, "name": "",
           "cover": "", "banner": "", "dub": False, **{k: v for k, v in show.items() if k != "out"},
           "ep": None, "time": 0, "duration": 0, "seen": sorted(number(unit) for unit in doc["seen"])}
    if units:
        top = max(map(float, units))
        # How many are out is known from the page that played it last; without that, the next one is taken to be.
        last_out = max(top, show["out"]) if "out" in show else int(top) + 1
        order = sorted({*units, *(str(n) for n in range(1, int(min(last_out, 5000)) + 1))}, key=float)
        unit = watch_state.up_next(doc, order)
        if unit is None:
            out.update(ep=int(last_out) + 1, caught=True)
        else:
            t, d = watch_state.place(doc, unit)
            out.update(ep=number(unit), time=t, duration=d if t else 0)
        out["places"] = {unit: [t, d] for unit in doc["pos"] for t, d in [watch_state.place(doc, unit)] if t}
    return out


class WatchStore:
    """key -> the document of watch_state.py plus {show, since, gone}, in the table `watch`.

    The table `progress` gets the show as progress_of() gives it in the same transaction: that is what the version
    before December 2026 reads, so it can be put back at any time and goes on from there. Both rows then carry the same
    updated_at; when they differ, that version wrote last (before this one existed, during a rollout, after a rollback)
    and its copy is taken in. That is the whole migration: nothing runs at start and nothing is deleted. As in west."""

    def __init__(self, db, old):
        self.db, self.old, self.files = db, old, sphere_pg.KV(db, "watch", "watch.json")

    @staticmethod
    def _load(new, old, foreign):
        doc = new or {**watch_state.blank(), "show": {}, "since": {}, "gone": 0}
        if isinstance(old, dict) and (foreign or not new):
            adopt_progress(doc, old)
        return doc

    def read(self, key=None):
        """{key: document}, of every show or of one."""
        if not self.db.enabled:
            new, old = self.files.all(), self.old.all()
            return {k: self._load(new.get(k), old.get(k), False) for k in {**old, **new} if key in (None, k)}
        with self.db.conn() as c:
            rows = c.execute("select coalesce(w.key, p.key), w.value, p.value, w.updated_at is distinct from p.updated_at "
                             "from watch w full join progress p on p.key = w.key"
                             + ("" if key is None else " where coalesce(w.key, p.key) = %s"), () if key is None else (key,)).fetchall()
        return {row[0]: self._load(*row[1:]) for row in rows}

    def change(self, key, fn):
        """fn(doc) changes one show's document (a blank one when there is none). Returns the show as it is now."""
        if not self.db.enabled:
            def go(new):
                doc = self._load(dict(new), self.old.get(key), False)
                fn(doc)
                new.clear()
                new.update(doc)
                self.old.put(key, progress_of(doc))
                return progress_of(doc)
            return self.files.change_one(key, go)
        with self.db.conn() as c:
            # One change of a show at a time, also its very first one (there is no row to lock yet).
            c.execute("select pg_advisory_xact_lock(%s, hashtext(%s))", (self.files.key_lock, key))
            old = c.execute("select value, updated_at from progress where key = %s for update", (key,)).fetchone()
            new = c.execute("select value, updated_at from watch where key = %s", (key,)).fetchone()
            doc = self._load(new and new[0], old and old[0], bool(old and new and old[1] != new[1]))
            fn(doc)
            shown = progress_of(doc)
            for table, value in (("progress", shown), ("watch", doc)):
                c.execute(f"insert into {table} (key, value, updated_at) values (%s, %s, now()) on conflict (key) "
                          "do update set value = excluded.value, updated_at = excluded.updated_at", (key, sphere_pg.Jsonb(value)))
            return shown

    def delete(self, key):
        self.files.delete(key)
        self.old.delete(key)


watch = WatchStore(DB, progress_kv)


def save_events(events):
    """Takes a page's events in and gives back the shows they were about. One that can never be taken is passed over,
    so that it does not hold up the others the page has waiting."""
    if not isinstance(events, list) or not 0 < len(events) <= 50:
        raise Problem(400, "Bad progress")
    by_show = {}
    for sent in events:
        try:
            key, event = clean_event(sent)
        except Problem:
            continue
        by_show.setdefault(key, []).append(event)

    def take(doc, mine):
        for event in mine:
            take_event(doc, event)
    return {key: watch.change(key, lambda doc, mine=mine: take(doc, mine)) for key, mine in by_show.items()}


def save_progress(entries):
    """Whole copies, from a page loaded before December 2026 or left on a device by one: merged in. How many."""
    if not isinstance(entries, dict) or not 0 < len(entries) <= 20:
        raise Problem(400, "Bad progress")
    cleaned = {k: clean_progress(k, v) for k, v in entries.items()}   # all checked before any is written
    for key, entry in cleaned.items():
        watch.change(key, lambda doc, entry=entry: adopt_progress(doc, entry))
    return len(cleaned)


def load_progress(key=None):
    """Every show's progress (or one's); past PROGRESS_KEPT shows the oldest go, and old removals are forgotten."""
    if key is not None:
        _known_key(key)
        return {k: progress_of(doc) for k, doc in watch.read(key).items()}
    found = {k: progress_of(doc) for k, doc in watch.read().items()}
    cutoff = now_ms() - PROGRESS_GONE_DAYS * 86_400_000
    ordered = sorted(found.items(), key=lambda kv: -kv[1]["updated"])
    drop = [k for n, (k, v) in enumerate(ordered) if n >= PROGRESS_KEPT or (v.get("gone") and v["updated"] < cutoff)]
    for k in drop:
        watch.delete(k)
        found.pop(k, None)
    return found


# ------------------------------------------------------- chosen matches ----
# When the automatic match finds the wrong show (a title match picks another season), the owner picks the right
# one on the show page. The choice is kept here, for every device and guest link, until it is changed or cleared.

def pick_for(anilist_id):
    try:
        found = picks_kv.get(str(anilist_id))
    except Problem:   # without the database the automatic match still answers
        return None
    return found if isinstance(found, dict) and isinstance(found.get("url"), str) else None


def with_pick(anilist_id, found):
    """The match answer with the hand-picked show in place of the automatic one, when there is one."""
    chosen = pick_for(anilist_id)
    if not chosen:
        return found
    listed = next((c for c in found.get("candidates") or () if c.get("url") == chosen["url"]), None)
    best = listed or {"url": chosen["url"], "name": chosen.get("name") or "", "anilist": None, "sub": None, "dub": None}
    return {**found, "match": best, "picked": True}


def save_pick(anilist_id, url, name):
    if url is None:
        picks_kv.delete(str(anilist_id))
        log(f"[pick] {anilist_id}: back to the automatic match")
        return {"picked": False}
    provider_for(url)   # only a show page one of AnimDL's providers knows
    picks_kv.put(str(anilist_id), {"url": url, "name": _text(name, 200), "at": int(time.time())})
    log(f"[pick] {anilist_id}: chosen by hand")
    return {"picked": True}


# ---------------------------------------------------------- skip times ----
# Opening, ending and recap times from AniSkip (crowd-sourced, keyed by MyAnimeList id and episode), for the
# player's "Skip intro" button. Each answer comes with the length of the upload it was timed on; the page keeps
# only those that fit the video it is playing. Never a reason for playback to fail: no answer is no skips.
SKIP_TYPES = ("op", "ed", "mixed-op", "mixed-ed", "recap")
aniskip = public_only(httpx.Limits(max_connections=8, max_keepalive_connections=2), timeout=8,
                      headers={"User-Agent": "AnimeViewer", "Accept": "application/json"})


def shape_skips(data):
    out = []
    for r in (data.get("results") or []) if isinstance(data, dict) and data.get("found") else []:
        if not isinstance(r, dict) or r.get("skipType") not in SKIP_TYPES or not isinstance(r.get("interval"), dict):
            continue
        start = _amount(r["interval"].get("startTime"), 0, 86400)
        end = _amount(r["interval"].get("endTime"), 0, 86400)
        length = _amount(r.get("episodeLength"), 0, 86400) or 0
        if start is not None and end is not None and end - start >= 5:
            out.append({"type": r["skipType"], "start": round(start, 2), "end": round(end, 2), "length": round(length, 2)})
    return out[:12]


def fetch_skips(mal, episode):
    params = [("types", t) for t in SKIP_TYPES] + [("episodeLength", "0")]
    try:
        r = aniskip.get(f"https://api.aniskip.com/v2/skip-times/{mal}/{episode}", params=params)
        return shape_skips(r.json()) if r.status_code in (200, 404) else None
    except (httpx.HTTPError, ValueError):
        return None


def skips(anilist_id, episode):
    mal = info(anilist_id).get("mal")
    if not isinstance(mal, int) or isinstance(mal, bool) or mal <= 0 or not isinstance(episode, int) or episode <= 0:
        return []
    def make():
        found = fetch_skips(mal, episode)
        if found is None:   # AniSkip did not answer: asked again in a while, not for a whole day
            raise Problem(502, "no skip times")
        return found
    try:
        return cache.get(("skips", mal, episode), 86400, make)
    except Problem:
        return []


# --------------------------------------------------------- source health ----
# Since the start of this process: how extractions went per provider, and how the relay fared per host (the
# addresses a source registered). /api/stats shows it to the owner, so a provider or CDN that broke shows up
# before it fails mid-episode. Memory only: a restart starts it again.
STATS_HOSTS = 300
stats_lock = threading.Lock()
stats_started = time.time()
play_stats = {}    # provider -> {"ok", "none", "timeout", "error"}
host_stats = {}    # relay host -> [ok, failed, last failure]


def count_play(provider, outcome):
    with stats_lock:
        row = play_stats.setdefault(str(provider)[:40], {"ok": 0, "none": 0, "timeout": 0, "error": 0})
        row[outcome] += 1


def count_relay(host, ok):
    with stats_lock:
        row = host_stats.get(host)
        if row is None:
            if len(host_stats) >= STATS_HOSTS:   # the quietest half goes
                for k in sorted(host_stats, key=lambda k: sum(host_stats[k][:2]))[: STATS_HOSTS // 2]:
                    del host_stats[k]
            row = host_stats[host] = [0, 0, 0]
        row[0 if ok else 1] += 1
        if not ok:
            row[2] = int(time.time())


def stats():
    with stats_lock:
        hosts = sorted(host_stats.items(), key=lambda kv: (-kv[1][1], -kv[1][0]))[:50]
        return {"since": int(stats_started), "plays": {k: dict(v) for k, v in play_stats.items()},
                "hosts": [{"host": CONTROL.sub("", h)[:100], "ok": ok, "failed": bad, "lastFailed": at or None}
                          for h, (ok, bad, at) in hosts]}


# -------------------------------------------------------------- AnimDL ----

scrape = public_only(headers={"user-agent": "animdl/1.0.0"}, timeout=30, follow_redirects=True)
provider_lock = threading.Lock()   # the sub/dub switch is a module setting in AnimDL
PLAY_LOCK_WAIT = 20        # a play waits this long for the one before it, then answers 503
PLAY_DEADLINE = 45         # and gives up on a source after this long (504); the gateway's own limit is longer
BETTER_WAIT = 0.4          # with one good source in hand, how long a better one may still take
WISHED_WAIT = 1.2          # the same while the source that last played, or one in HD, may still come
HUNT_KEPT = 300            # the sources found after the answer can be asked for this long (/api/play/more)
play_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="play")


def provider_for(url, guest=False):
    """Only an address one of AnimDL's providers recognises as its own show page. A guest link gets only the
    default provider (the one the catalogue's matches use), not every AnimDL provider (some are adult sites)."""
    if (not isinstance(url, str) or not 0 < len(url) <= 400 or CONTROL.search(url)
            or urlsplit(url).scheme not in ("http", "https")):
        raise Problem(400, "Unknown show")
    match, module, name = animdl().providers.get_provider(url, raise_on_failure=False)
    if module is None:
        raise Problem(400, "Unknown show")
    if guest and name != animdl().default:
        raise Problem(403, "Not for guest links.")
    return match, module, name


def search(query):
    name, _, rest = query.partition(":")
    searchers = animdl().searchers
    provider = animdl().default
    if name in searchers and rest.strip():
        provider, query = name, rest.strip()
    found, seen = [], set()
    for item in searchers[provider](scrape, query):
        url, title = item.get("anime_url"), item.get("name")
        if url and title and url not in seen:
            seen.add(url)
            found.append({"url": url, "name": str(title).strip()})
        if len(found) >= 40:
            break
    return {"provider": provider, "results": found}


MIRURO_ITEM = re.compile(r'\{id:"([\w-]+)",external_ids:\{([^{}]*)\},title:\{([^{}]*)\}')
MIRURO_COUNTS = re.compile(r"episode_counts:\{raw:(\d+|null),sub:(\d+|null),dub:(\d+|null)\}")


def simple(text):
    return re.sub(r"[^a-z0-9]+", "", str(text).lower())


def miruro_search(query):
    """Miruro's results with the AniList id and sub/dub episode counts it lists for each."""
    from animdl.core.codebase.providers import miruro
    r = scrape.get(miruro.BASE_URL + "/search", params={"q": query}, headers=miruro.PAGE_HEADERS)
    r.raise_for_status()
    items = r.text.partition("items:[")[2].split("],entityItems:", 1)[0]
    found = []
    hits = list(MIRURO_ITEM.finditer(items))
    for n, hit in enumerate(hits):
        titles = {k: json.loads(v) for k, v in re.findall(r'(\w+):("(?:[^"\\]|\\.)*")', hit[3])}
        rest = items[hit.end(): hits[n + 1].start() if n + 1 < len(hits) else len(items)]
        counts = MIRURO_COUNTS.search(rest)
        aid = re.search(r'anilist:\["(\d+)"', hit[2])
        name = titles.get("english") or titles.get("romaji") or titles.get("native")
        if name:
            found.append({"url": miruro.watch_url(hit[1]), "name": name, "anilist": int(aid[1]) if aid else None,
                          "sub": int(counts[2]) if counts and counts[2] != "null" else None,
                          "dub": int(counts[3]) if counts and counts[3] != "null" else None})
    return found


def match(anilist_id):
    """The AnimDL show for an AniList entry: exact by AniList id where the provider lists it, else by title.
    The titles always come from AniList (info), never the request: a made-up title could otherwise store a wrong
    match under this id for six hours, for everyone (as manga does for its sources)."""
    def make():
        m = info(anilist_id)
        return _match(anilist_id, [m.get("title"), m.get("romaji")])
    return cache.get(("match", anilist_id), 6 * 3600, make)


def _match(anilist_id, titles):
    titles = [t for t in dict.fromkeys(t.strip() for t in titles if t and t.strip())][:3]
    candidates, seen, best = [], set(), None
    for title in titles:
        if animdl().default == "miruro":
            found = miruro_search(title)
        else:
            found = [{**r, "anilist": None, "sub": None, "dub": None} for r in search(title)["results"]]
        for item in found:
            if item["url"] not in seen:
                seen.add(item["url"])
                candidates.append(item)
        best = next((c for c in candidates if c["anilist"] == anilist_id), None)
        if best:
            break
    if not best:
        wanted = {simple(t) for t in titles}
        best = next((c for c in candidates if simple(c["name"]) in wanted and c["anilist"] is None), None)
    return {"match": best, "candidates": candidates[:20]}


def number(value):
    try:
        n = float(value)
    except (TypeError, ValueError):
        raise Problem(400, "Invalid episode") from None
    if not 0 <= n <= 100000:
        raise Problem(400, "Invalid episode")
    return int(n) if n == int(n) else n


def episodes(url, guest=False):
    pattern, module, _ = provider_for(url, guest)
    def make():   # numbers only: the page writes them into its episode buttons
        found = {ep for _, ep in module.fetcher(scrape, url, lambda _e: True, pattern)}
        return sorted(ep for ep in found if isinstance(ep, (int, float)) and not isinstance(ep, bool))
    return cache.get(("episodes", url), 600, make)


# A guest link's plays, per visitor (the address the gateway names): one at a time and GUEST_PLAYS a minute, so a
# loop on a guest link cannot keep provider_lock busy and queue the owner's playback behind it. The owner is not counted.
GUEST_PLAYS = 8
guest_plays = {}            # visitor -> [start times in the last minute]
guest_busy = set()          # visitors with a play running
guest_hunts = []             # (visitor, Hunt) of guests, while it runs: a search goes on after the play was answered
GUEST_HUNTS, GUEST_HUNTS_ALL = 2, 3   # searches running at once: per visitor, and for all guests (of play_pool's 8)
guest_lock = threading.Lock()


def guest_play_start(visitor):
    now = time.time()
    with guest_lock:
        if len(guest_plays) > 500:   # forget visitors with nothing in the last minute
            for k in [k for k, v in guest_plays.items() if not v or now - v[-1] > 60]:
                del guest_plays[k]
        recent = [t for t in guest_plays.get(visitor, ()) if now - t < 60]
        guest_hunts[:] = [(who, h) for who, h in guest_hunts if not h.finished]
        mine = [h for who, h in guest_hunts if who == visitor]
        for h in mine:
            h.stopped = True   # what an earlier play still looks for is not wanted any more
        if visitor in guest_busy or len(recent) >= GUEST_PLAYS or len(mine) >= GUEST_HUNTS or len(guest_hunts) >= GUEST_HUNTS_ALL:
            guest_plays[visitor] = recent
            raise Problem(429, "Too many plays at once. Wait a moment and try again.")
        recent.append(now)
        guest_plays[visitor] = recent
        guest_busy.add(visitor)


def guest_play_end(visitor):
    with guest_lock:
        guest_busy.discard(visitor)


def quality(value):
    """A stream's height as a whole number, or None: the page shows it, and the sources are sorted by it."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if 0 < n < 100000 else None


def _extract(module, url, pattern, episode):
    for caller, ep in module.fetcher(scrape, url, lambda e: e == episode, pattern):
        if ep == episode:
            return list(animdl().ensure_extraction(scrape, caller))
    return []


def _streams(module, url, pattern, episode, dub):
    saved = {k: getattr(module, k) for k in ("SUPERANIME_TYPE_OF", "SUPERANIME_RETURN_ALL") if hasattr(module, k)}
    if not saved:   # a provider with no sub/dub switch: nothing shared to guard, plays do not queue
        return _extract(module, url, pattern, episode)
    if not provider_lock.acquire(timeout=PLAY_LOCK_WAIT):
        raise Problem(503, "Another episode is still being fetched. Try again in a moment.")
    try:
        if "SUPERANIME_TYPE_OF" in saved:
            module.SUPERANIME_TYPE_OF = "dub" if dub else "sub"
        if "SUPERANIME_RETURN_ALL" in saved:
            module.SUPERANIME_RETURN_ALL = True   # every source, so the page can fall back to the next one
        return _extract(module, url, pattern, episode)
    finally:
        for k, v in saved.items():
            setattr(module, k, v)
        provider_lock.release()


def _found(module, url, pattern, episode, dub, prefer):
    """The episode's streams as they are found: a provider with find_sources (Miruro) gives each one as soon as it
    has answered, best guess first; any other gives them all at the end."""
    if hasattr(module, "find_sources"):
        return module.find_sources(scrape, pattern.group(1), episode, kind="dub" if dub else "sub", prefer=prefer or None, most=MAX_SOURCES)
    return iter(_streams(module, url, pattern, episode, dub))


class Hunt:
    """The search for one episode's sources, on its own thread: the player starts with the first good one while the
    others are still being asked."""

    def __init__(self, prefer=""):
        self.id, self.born, self.prefer = secrets.token_urlsafe(9), time.monotonic(), prefer
        self.streams, self.given, self.finished, self.stopped, self.error = [], 0, False, False, None
        self.later, self.later_lock = None, threading.Lock()   # what /api/play/more answered
        self.news = threading.Condition()

    def run(self, look):
        found = None
        try:
            if self.stopped:
                return
            found = look()
            for s in found:
                if self.stopped:
                    return
                if (isinstance(s, dict) and s.get("stream_url") and not s.get("audio_tracks")
                        and urlsplit(str(s["stream_url"])).scheme in ("http", "https")):
                    with self.news:
                        self.streams.append({**s, "stream_url": str(s["stream_url"]), "quality": quality(s.get("quality"))})
                        self.news.notify_all()
                        if len(self.streams) >= MAX_SOURCES:
                            return
        except BaseException as e:   # noqa: BLE001 - raised again in the request that waits for it
            self.error = e
        finally:
            with suppress(Exception):
                if hasattr(found, "close"):
                    found.close()
            with self.news:
                self.finished = True
                self.news.notify_all()

    def content(self):
        """Nothing better is worth waiting for: the wished source is here, or the best guess in HD."""
        if self.prefer and any(s.get("name") == self.prefer for s in self.streams):
            return True
        return not self.prefer and any(s.get("rank", 0) == 0 and (s["quality"] or 0) >= 720 for s in self.streams)

    def first(self):
        """The sources to start with: soon after the first good one, or none when there is none."""
        with self.news:
            if not self.news.wait_for(lambda: self.streams or self.finished, PLAY_DEADLINE):
                self.stopped = True
                raise Problem(504, "The source took too long to answer. Try again, or another source.")
            if self.streams and not self.finished:
                began = time.monotonic()
                self.news.wait_for(lambda: self.finished or self.content(), BETTER_WAIT)
                poor = max(s["quality"] or 0 for s in self.streams) < 720
                if self.prefer or poor:
                    self.news.wait_for(lambda: self.finished or self.content(), max(0, WISHED_WAIT - (time.monotonic() - began)))
            if self.error is not None and not self.streams:
                raise self.error
            return self.take()

    def rest(self):
        """The ones found since, once the search is over."""
        with self.news:
            self.news.wait_for(lambda: self.finished, PLAY_DEADLINE)
            return self.take()

    def take(self):
        found, self.given = self.streams[self.given:], len(self.streams)
        return found


hunts, hunts_lock, HUNTS = {}, threading.Lock(), 30   # id -> a Hunt that has, or may still find, later sources


def hunt(url, episode, dub, guest=False, prefer="", visitor=""):
    """The search runs on its own few threads with a time limit, so one source that hangs costs its asker
    PLAY_DEADLINE and the next one PLAY_LOCK_WAIT, not every play from then on."""
    pattern, module, _ = provider_for(url, guest)
    h = Hunt(prefer)
    if guest:
        with guest_lock:
            guest_hunts.append((visitor, h))
    play_pool.submit(h.run, lambda: _found(module, url, pattern, episode, dub, prefer))
    return h


def streams(url, episode, dub, guest=False, prefer="", visitor=""):
    """(the sources to start with, the Hunt that may still find more or None)."""
    h = hunt(url, episode, dub, guest, prefer, visitor)
    found = h.first()
    if h.finished and h.given == len(h.streams):
        return found, None
    with hunts_lock:
        for key in [k for k, old in hunts.items() if time.monotonic() - old.born > HUNT_KEPT]:
            del hunts[key]
        while len(hunts) >= HUNTS:
            del hunts[next(iter(hunts))]
        hunts[h.id] = h
    return found, h


def later_streams(key):
    """Those as the page gets them. Asked again (the answer was lost on its way), it is the same answer."""
    with hunts_lock:
        h = hunts.get(key)
    if not h:
        return []
    with h.later_lock:
        if h.later is None:
            found = h.rest()
            learn_hosts(found)
            h.later, h.streams = add_sources(found), []
        return h.later


# ---------------------------------------------------- guest link limits ----
# A guest link (or a People member) spends from a per-visitor budget on everything that makes this server ask
# someone else: AniList through NewsMap (whose rate limit Nova and NewsMap share), Kitsu, the source site.
# Answers already in the cache are free. The owner is never counted.
GUEST_BURST, GUEST_REFILL = 60.0, 0.5      # 60 at once, then one every 2 s
GUEST_RELAYS, GUEST_RELAYS_ALL = 12, 48    # video passing through at once: per visitor, and for all guests (of 64)


class Budget:
    def __init__(self, burst, refill):
        self.burst, self.refill, self.lock, self.seen = burst, refill, threading.Lock(), {}

    def take(self, who, cost):
        now = time.monotonic()
        with self.lock:
            if len(self.seen) > 2000:   # visitors whose budget is full again are forgotten
                for k in [k for k, (left, at) in self.seen.items() if left + (now - at) * self.refill >= self.burst]:
                    del self.seen[k]
            left, at = self.seen.get(who, (self.burst, now))
            left = min(self.burst, left + (now - at) * self.refill)
            if left < cost:
                self.seen[who] = (left, now)
                wait = max(1, int((cost - left) / self.refill) + 1)
                raise Problem(429, f"Too many requests from this guest link. Try again in {wait} s.")
            self.seen[who] = (left - cost, now)


guest_budget = Budget(GUEST_BURST, GUEST_REFILL)
relay_lock = threading.Lock()
relays = {}   # guest visitor -> video requests passing through right now


def relay_start(visitor):
    party = visitor.startswith("watch:")   # a watch party's guest: a share of their own, inside the one for all
    each, most = (4, 20) if party else (GUEST_RELAYS, GUEST_RELAYS_ALL)
    with relay_lock:
        same = sum(n for who, n in relays.items() if who.startswith("watch:") == party)
        if relays.get(visitor, 0) >= each or same >= most or sum(relays.values()) >= GUEST_RELAYS_ALL:
            return False
        relays[visitor] = relays.get(visitor, 0) + 1
        return True


def relay_end(visitor):
    with relay_lock:
        left = relays.get(visitor, 0) - 1
        if left > 0:
            relays[visitor] = left
        else:
            relays.pop(visitor, None)


# --------------------------------------------------------------- relay ----

relay = public_only(httpx.Limits(max_connections=64, max_keepalive_connections=16),
                    follow_redirects=True, timeout=httpx.Timeout(30, connect=10))
REFUSED = (401, 403, 404, 410)
MASTER_FRESH = 60          # a playlist fetched while its source was checked is passed on without asking again
TEXT_LIMIT = 8 << 20       # a playlist or subtitle file bigger than this is not one
MEDIA_URLS = 20000         # addresses one source may register (a 4-hour film in 2 s pieces, in five qualities)
HOSTS_KEPT = 500           # hosts remembered as open or not; past this the oldest half is forgotten
DIRECT = os.environ.get("ANIMEVIEWER_DIRECT", "on").lower() != "off"   # off: every segment comes through here
# Relayed bytes are never a page of this site, whatever the source says they are.
MEDIA_CSP = {"Content-Security-Policy": "sandbox; default-src 'none'"}


def read_capped(chunks, first=b""):
    """All of a text response, up to TEXT_LIMIT (else ValueError)."""
    data = bytearray(first)
    for chunk in chunks:
        data += chunk
        if len(data) > TEXT_LIMIT:
            raise ValueError("response too large")
    return bytes(data)
media = {}                 # source id -> Media
URI_ATTR = re.compile(r'URI="([^"]+)"')
media_lock = threading.Lock()


# Direct play. Most of these CDNs hand video only to their own site (a Referer/Origin a browser cannot fake),
# so their video has to come through here. Some serve segments to anyone with open CORS; for those the playlist
# (fetched here, it needs the headers) points the viewer's browser straight at the CDN, and the video never
# touches this PC. Asked per segment host once, by a request that looks like the viewer's browser.
PUBLIC_ORIGIN = "https://anime.spherein.space"
BROWSER_UA = "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Mobile Safari/537.36"
DIRECT_TTL = 6 * 3600
open_hosts = {}            # segment host -> (served openly?, when asked)
direct_streams = {}        # playlist host -> its segments went straight to the browser last time
open_lock = threading.Lock()


def serves_openly(url):
    """Whether a browser on any page could fetch this segment itself: no special headers, CORS allowed."""
    host = urlsplit(url).netloc.lower()
    known = open_hosts.get(host)
    if known and time.time() - known[1] < DIRECT_TTL:
        return known[0]
    ok = False
    try:
        with relay.stream("GET", url, headers={"User-Agent": BROWSER_UA, "Origin": PUBLIC_ORIGIN, "Range": "bytes=0-1"},
                          timeout=httpx.Timeout(6, connect=4)) as r:
            allowed = r.headers.get("access-control-allow-origin", "")
            ok = r.status_code in (200, 206) and allowed in ("*", PUBLIC_ORIGIN)
    except httpx.HTTPError:
        ok = False
    with open_lock:
        if len(open_hosts) >= HOSTS_KEPT:
            for k in sorted(open_hosts, key=lambda k: open_hosts[k][1])[: HOSTS_KEPT // 2]:
                del open_hosts[k]
        if len(direct_streams) >= HOSTS_KEPT:
            direct_streams.clear()
        open_hosts[host] = (ok, time.time())
    log(f"[direct] {CONTROL.sub('', host)[:100]}: {'straight to the browser' if ok else 'relayed (the CDN only serves its own site)'}")
    return ok


learning = set()
learner = ThreadPoolExecutor(max_workers=3)


def learn(stream):
    """In the background, find out whether a source's segments could go straight to the browser,
    so the next episode can start with that source."""
    host = urlsplit(stream["stream_url"]).netloc.lower()
    try:
        headers = {str(k): str(v) for k, v in (stream.get("headers") or {}).items()}
        url = stream["stream_url"]
        for step in range(2):            # a master playlist, then one of its variants
            if step == 0 and stream.get("master") and stream.get("master_url"):   # here since the source was checked
                text, where = stream["master"].lstrip("\ufeff"), stream["master_url"]
            else:
                with relay.stream("GET", url, headers=headers, timeout=httpx.Timeout(10, connect=5)) as r:
                    if r.status_code >= 400:
                        return
                    text = read_capped(r.iter_bytes(64 * 1024)).decode("utf-8", "replace").lstrip("\ufeff")
                    where = str(r.url)
            if not text.startswith("#EXTM3U"):
                return
            links = [line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")]
            if not links:
                return
            url = urljoin(where, links[0])
            if "#EXT-X-STREAM-INF" not in text:
                direct_streams[host] = serves_openly(url)
                return
    except (httpx.HTTPError, ValueError):
        pass
    finally:
        learning.discard(host)


def learn_hosts(streams):
    for s in streams:
        host = urlsplit(s["stream_url"]).netloc.lower()
        if DIRECT and host not in direct_streams and host not in learning:
            learning.add(host)
            learner.submit(learn, s)


MEDIA_ID, MEDIA_KEY = re.compile(r"[\w-]{12}"), re.compile(r"[\w-]{12}")


class Media:
    """One source of one episode: the addresses the player may ask for. An address's key is made from the address,
    so two copies of the server (during a deploy) never give one key to two addresses."""

    def __init__(self, stream):
        self.id = secrets.token_urlsafe(9)
        self.headers = {str(k): str(v) for k, v in (stream.get("headers") or {}).items()}
        self.urls, self.unsaved, self.subtitles = {}, {}, set()
        self.host = urlsplit(stream["stream_url"]).netloc.lower()
        self.lock, self.touched = threading.Lock(), time.time()
        self.master = None   # (address, playlist, where it came from, when): fetched while the source was checked
        if stream.get("master") and stream.get("master_url"):
            self.master = (stream["stream_url"], stream["master"], stream["master_url"], time.time())

    @staticmethod
    def key(url):
        return base64.urlsafe_b64encode(hashlib.blake2b(url.encode("utf-8", "surrogatepass"), digest_size=9).digest()).decode()

    def register(self, url):
        if urlsplit(url).scheme not in ("http", "https"):
            raise ValueError("Unsupported media URL")
        key = self.key(url)
        with self.lock:
            if key not in self.urls:
                if len(self.urls) >= MEDIA_URLS:
                    raise ValueError("Too many addresses for one source")
                self.urls[key] = self.unsaved[key] = url
        return f"/m/{self.id}/{key}"

    # ---- kept in the database, so an episode goes on after a restart ----
    def document(self):
        with self.lock:
            self.unsaved = {}
            return {"headers": self.headers, "host": self.host, "urls": dict(self.urls), "subs": sorted(self.subtitles), "at": int(time.time())}

    def save(self):
        """Adds the addresses found since the last time to the stored copy."""
        with self.lock:
            new, self.unsaved = self.unsaved, {}
        if new:
            def add(doc):
                if doc:   # not one that has been let go meanwhile
                    doc["urls"].update(new)
            if not stored("save", lambda: media_kv.change_one(self.id, add) or True):
                with self.lock:
                    self.unsaved = {**new, **self.unsaved}

    @classmethod
    def load(cls, key):
        doc = stored("load", lambda: media_kv.get(key)) if MEDIA_ID.fullmatch(key) else None
        if not isinstance(doc, dict) or time.time() - (doc.get("at") or 0) > MEDIA_STORED:
            return None
        m = cls({"stream_url": f"https://{doc['host']}/", "headers": doc["headers"]})
        m.id, m.urls, m.subtitles = key, dict(doc["urls"]), set(doc["subs"])
        return m

    def local(self, base, uri, suffix):
        """A playlist attribute's address made local; one that is not http(s) (a data: key, a DRM scheme) stays
        as it is, for the player to deal with, instead of failing the whole playlist."""
        target = urljoin(base, uri)
        if urlsplit(target).scheme not in ("http", "https"):
            return uri
        return self.register(target) + suffix

    def playlist(self, body, base, relay_only=False):
        """The playlist with every address made local, except video segments a browser may fetch itself.
        relay_only (the player's fallback after a direct segment failed) keeps everything local."""
        suffix = "?relay=1" if relay_only else ""
        master = "#EXT-X-STREAM-INF" in body
        direct = None                     # decided at the first segment
        lines = []
        for line in body.splitlines():
            if line.startswith("#"):
                # Keys, init segments, audio and subtitle playlists: small, and some need the headers.
                line = URI_ATTR.sub(lambda m: 'URI="' + self.local(base, m[1], suffix) + '"', line)
            elif line.strip():
                target = urljoin(base, line.strip())
                if master:
                    line = self.register(target) + suffix
                else:
                    if direct is None:
                        direct = DIRECT and not relay_only and serves_openly(target)
                    line = target if direct else self.register(target)
            lines.append(line)
        if direct is not None and not relay_only:
            direct_streams[self.host] = direct
        return "\n".join(lines).encode()


STARTED = time.monotonic()


def stored(what, do):
    """The database's answer, or None: playback goes on from memory alone while it is away."""
    # Just started, its first check is still to come: a player that was in the middle of an episode waits that long.
    if not DB.health() and not (time.monotonic() - STARTED < 15 and DB.ready.wait(5)):
        return None
    try:
        return do()
    except Exception as e:   # noqa: BLE001 - whatever it is, the picture matters more
        log(f"[media] {what}: {type(e).__name__}: {str(e)[:120]}")
        return None


media_swept = 0.0


def sweep_media():
    """Now and then lets go of the stored sources nobody plays any more."""
    global media_swept
    if time.time() - media_swept < 600:
        return
    media_swept = time.time()

    def go():
        if DB.enabled:
            with DB.conn() as c:
                c.execute("delete from media where updated_at < now() - make_interval(secs => %s) or key in "
                          "(select key from media order by updated_at desc offset %s)", (MEDIA_STORED, MEDIA_ROWS))
        else:
            newest = sorted(media_kv.all().items(), key=lambda kv: -kv[1]["at"])
            for n, (key, doc) in enumerate(newest):
                if n >= MEDIA_ROWS or time.time() - doc["at"] > MEDIA_STORED:
                    media_kv.delete(key)
    stored("sweep", go)


def keep_media(m):
    now = time.time()
    with media_lock:
        for key in [k for k, v in media.items() if now - v.touched > MEDIA_IDLE]:
            del media[key]
        while len(media) >= MEDIA_KEPT:
            del media[min(media, key=lambda k: media[k].touched)]
        return media.setdefault(m.id, m)


def find_media(source, key=None):
    """The source, from memory or (after a restart, or when a copy of this server beside it made it) the database."""
    m = media.get(source)
    if m and (key is None or key in m.urls):
        return m
    if not MEDIA_ID.fullmatch(source) or not (key and MEDIA_KEY.fullmatch(key)):
        return None
    kept = Media.load(source)
    if not kept:
        return m
    m = keep_media(kept)
    if m is not kept:   # an address another copy of the server added
        with m.lock:
            m.urls = {**kept.urls, **m.urls}
    return m


def add_sources(streams):
    """What the page needs to play these sources, with every address made local."""
    made = [make_source(s) for s in streams]
    if made:
        stored("new", lambda: media_kv.put_many({m.id: m.document() for m, _ in made}))
        sweep_media()
    return [source for _, source in made]


def make_source(stream):
    m = Media(stream)
    path = urlsplit(stream["stream_url"]).path.lower()
    tracks = []
    listed = {t.get("url"): t for t in stream.get("subtitle_tracks") or () if isinstance(t, dict)}
    for sub in stream.get("subtitle") or ():
        try:
            local = m.register(sub)
        except ValueError:
            continue
        m.subtitles.add(sub)
        meta = listed.get(sub) or {}
        tracks.append({"url": local, "label": str(meta.get("label") or ""), "language": str(meta.get("language") or "")})
    source = {
        "url": m.register(stream["stream_url"]),
        "hls": bool(stream.get("hls_segment_extensions") or path.endswith(".m3u8")),
        "quality": quality(stream.get("quality")),
        "name": _text(str(stream.get("name") or ""), 80),   # the same on every episode, so the page can ask for it again
        "label": str(stream.get("title") or "")[:80],
        "subtitle_tracks": tracks,
    }
    keep_media(m)
    return m, source


# --------------------------------------------------------- watch party ----
# What the owner plays here or on west, for people with a link, on a host of its own (watch_party.py, web/watch.html).
# The database keeps one row for it in the table settings, so that a restart or a deploy does not end a party.

WATCH_HOST = os.environ.get("ANIMEVIEWER_WATCH_HOST", "watch.spherein.space").strip().lower()   # empty: no parties
WATCH_COOKIE, WATCH_BROWSER = "__Host-watch", "__Host-watch-owner"
WATCH_WAIT = 25            # a guest's question is answered after this long at the latest
WATCH_OPEN = {"/sphere-ui.css": OPEN["/sphere-ui.css"], "/icon.svg": OPEN["/icon.svg"]}   # with the page itself, all a stranger gets
WATCH_FILES = {   # the player's, for guests
    **{path: found for path, found in STATIC.items() if path not in OWNER_ONLY_STATIC}}
party_writer = ThreadPoolExecutor(max_workers=1)   # in order, and never while a guest waits
join_budget = Budget(20, 1 / 6)      # per address: links tried
watch_budget = Budget(240, 4)        # per address: everything else but video (one household may hold several guests)


def load_party():
    if not DB.health():
        raise Problem(503, "Just a moment.")
    return settings.get("party")


def save_party(doc):
    global party_newest
    party_newest = mine = json.dumps(doc) if doc else ""
    party_writer.submit(write_party, mine)


def write_party(mine):
    """Until it is written, or something newer is to be: an ended party must not come back with a restart."""
    while mine is party_newest:
        try:
            if DB.health():
                return settings.put("party", json.loads(mine)) if mine else settings.delete("party")
        except Exception as e:   # noqa: BLE001 - tried again
            log(f"[party] not kept yet: {type(e).__name__}")
        time.sleep(2)
    return None


def open_party():
    while True:
        try:
            return party.open()
        except Exception as e:   # noqa: BLE001 - until then its guests and the owner are told to wait (503)
            log(f"[party] not read yet: {type(e).__name__}")
            time.sleep(1)


party_newest = None
party = watch_party.Party(load_party, save_party)


MEDIA_TYPES = {"application/octet-stream", "application/mp4", "application/vnd.apple.mpegurl", "application/x-mpegurl",
               "binary/octet-stream"}


def sniff(first, declared):
    """These CDNs serve video segments under image names and types; say what they are. Anything that is
    not audio or video (an HTML page, an SVG with a script) goes out as plain bytes, never as a page."""
    if len(first) > 188 and first[0] == 0x47 and first[188] == 0x47:
        return "video/mp2t"
    if first[4:8] in (b"ftyp", b"styp", b"moof", b"sidx"):
        return "video/mp4"
    kind = (declared or "").split(";")[0].strip().lower()
    if kind.startswith(("video/", "audio/")) or kind in MEDIA_TYPES:
        return kind
    return "application/octet-stream"


# -------------------------------------------------------------- server ----

PAGE_CSS = """:root{color-scheme:dark}*{box-sizing:border-box}
body{margin:0;min-height:100dvh;display:grid;place-items:center;padding:16px;background:#1b1a18;color:#ece8e1;
font:15px/1.5 ui-sans-serif,-apple-system,"Segoe UI",Inter,Roboto,sans-serif;-webkit-font-smoothing:antialiased}
main{width:min(100%,380px);background:#22211e;border:1px solid #3a3834;border-radius:16px;padding:28px 24px;text-align:center}
.logo{width:56px;height:56px;margin:0 auto 14px;display:block}
h1{font-size:20px;margin:0 0 6px;letter-spacing:-.2px}p{margin:0 0 20px;color:#b8b2a8;font-size:14px}
a.btn{display:flex;align-items:center;justify-content:center;gap:10px;padding:12px 16px;border-radius:10px;
background:#ece8e1;color:#1b1a18;font-weight:600;text-decoration:none}a.btn:active{transform:scale(.98)}
a.btn svg{width:20px;height:20px}a.alt{display:inline-block;margin-top:14px;color:#8a847a;font-size:13px}
.bad{color:#e06c6c}"""
LOGO = ('<svg class="logo" viewBox="0 0 512 512" aria-hidden="true"><rect width="512" height="512" rx="112" fill="#2a2926"/>'
        '<path d="M200 152v208l176-104z" fill="#d97757"/></svg>')
def message_page(title, text, link="/login", label="Try again", bad=False, alt=None):
    esc = lambda v: str(v).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")  # noqa: E731
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, '
            f'initial-scale=1"><meta name="robots" content="noindex, nofollow"><meta name="theme-color" content="#1b1a18">'
            f'<title>{esc(title)} · Anime</title><link rel="icon" href="/icon.svg"><style>{PAGE_CSS}</style></head><body><main>{LOGO}'
            f'<h1>{esc(title)}</h1><p class="{"bad" if bad else ""}">{esc(text)}</p>'
            f'<a class="btn" href="{esc(link)}">{esc(label)}</a>'
            + (f'<a class="alt" href="{esc(alt[0])}">{esc(alt[1])}</a>' if alt else "") + '</main></body></html>')


def safe_next(value):
    value = str(value or "")
    if not value.startswith("/") or value.startswith("//") or "\\" in value or len(value) > 500 or CONTROL.search(value):
        return "/"
    # Spaces and non-ASCII letters percent-encoded: a Location header carries ASCII only.
    return quote(value, safe="!#$%&'()*+,-./:;=?@[]^_`{|}~")


APP_PATHS = re.compile(r"^/(?:calendar|search|season|library|watch|show/\d{1,9})?/?$")


# AnimDL's player page is served as it is, with its LibreWolf wording made neutral
# and a few lines added for a phone: real fullscreen, and English subtitles on.
PLAYER_WORDS = (
    ("LibreWolf could not load this stream. Try another source in AnimDL.", "Could not load this stream."),
    ("LibreWolf could not load this video.", "Could not load this video."),
    ("Open an HTTP or HTTPS stream from AnimDL.", "Nothing to play."),
)
PLAYER_EXTRA = """<style>
/* TV (tv.js sets html.tv): controls sized for a remote at couch distance, clear of overscan. */
@media (min-width: 1500px) {   /* sizes for a 1920-wide page; a TV browser that keeps a small viewport uses the normal ones */
html.tv #controls { padding: 72px 56px 36px; }
html.tv .control-row { gap: 14px; }
html.tv button { width: 60px; height: 60px; border-radius: 16px; }
html.tv button svg { width: 32px; height: 32px; }
html.tv #play { width: 72px; height: 72px; }
html.tv #time { font-size: 22px; margin-left: 14px; }
html.tv #status { top: 48px; left: 56px; right: 56px; font-size: 24px; }
html.tv #volume { display: none; }
html.tv #seek { height: 8px; margin-bottom: 22px; }
html.tv input[type="range"]::-webkit-slider-thumb { width: 22px; height: 22px; }
html.tv .popover { bottom: 160px; right: 56px; width: 380px; padding: 26px; }
html.tv .popover h2 { font-size: 22px; } html.tv .popover label { font-size: 18px; }
html.tv select { font-size: 20px; padding: 14px; }
}
/* Focus in the site's colours (tv.js's own ring is white). */
html.tv button:focus-visible, html.tv input:focus-visible, html.tv select:focus-visible { outline: none !important; box-shadow: none !important; background: #d97757 !important; color: #1b1a18 !important; }
html.tv input[type="range"]:focus-visible { background: transparent !important; outline: 3px solid #d97757 !important; outline-offset: 6px !important; }
/* Watching on a TV: the remote drives the video itself (OK, Left/Right), the player's buttons stay out of sight
   until Down opens them (#player.tvopts), and a bar of its own shows the time, progress and keys. */
html.tv #player:not(.tvopts) #controls { opacity: 0 !important; transform: translateY(10px); pointer-events: none; }
.tvui { position: absolute; inset: 0; z-index: 3; pointer-events: none; font-family: system-ui, sans-serif; }
.tvbar { position: absolute; left: 0; right: 0; bottom: 0; padding: 110px 56px 34px; background: linear-gradient(to top, rgba(0,0,0,.9), rgba(0,0,0,.55) 55%, transparent); opacity: 0; transition: opacity .25s; }
.tvui.show .tvbar { opacity: 1; }
#player.tvopts .tvbar { opacity: 0 !important; }
/* styled (ASS) subtitles are drawn on a canvas: it slides up clear of the bar while the bar shows */
html.tv .libassjs-canvas { transition: translate .25s; }   /* not its parent: the renderer re-aligns the canvas to the video when the parent moves */
html.tv #player.tvlift .libassjs-canvas, html.tv #player.tvopts .libassjs-canvas { translate: 0 -130px; }
.tvrow { display: flex; align-items: center; gap: 22px; }
.tvprog { position: relative; flex: 1; height: 8px; border-radius: 4px; background: rgba(255,255,255,.28); overflow: hidden; }
.tvprog i, .tvprog s { position: absolute; left: 0; top: 0; bottom: 0; width: 0; }
.tvprog s { background: rgba(255,255,255,.3); }
.tvprog i { background: #d97757; }
.tvtime { font-size: 22px; color: #fff; font-variant-numeric: tabular-nums; white-space: nowrap; }
.tvhint { margin-top: 14px; font-size: 16px; color: #9a958c; }
.tvhint kbd { font: inherit; color: #e8e2d8; padding: 1px 8px; margin-right: 5px; border: 1px solid #55514a; border-radius: 6px; }
.tvhint span { margin-right: 26px; }
.tvflash { position: absolute; left: 50%; top: 50%; transform: translate(-50%, -50%); padding: 18px 36px; border-radius: 18px; background: rgba(0,0,0,.72); color: #fff; font-size: 40px; font-weight: 700; white-space: nowrap; }
.tvflash small { display: block; font-size: 20px; font-weight: 500; color: #cfc9bf; margin-top: 6px; text-align: center; }
</style>
<script>
(() => {
    if (!window.TV || !TV.on) return;
    // Remote control, Netflix style: OK plays and pauses, Left / Right skip 10 s (held: 30 s at a time), Down opens
    // the player's buttons (subtitles, settings), Up goes to the page's bar over the video (Previous / Next / Close).
    // A menu holds focus while open; a focused button lets go after a few quiet seconds during playback.
    for (const m of document.querySelectorAll('.popover')) m.classList.add('tv-modal');
    const video = document.querySelector('video'), box = document.getElementById('player'), playBtn = document.getElementById('play');
    const ui = document.createElement('div');
    ui.className = 'tvui';
    ui.innerHTML = '<div class="tvflash" hidden></div><div class="tvbar"><div class="tvrow"><div class="tvprog"><s></s><i></i></div><span class="tvtime"></span></div>'
        + '<div class="tvhint"><span><kbd>OK</kbd>Pause / play</span><span><kbd>◀ ▶</kbd>Skip 10s, hold for 30s</span>'
        + '<span><kbd>▼</kbd>Subtitles &amp; settings</span><span><kbd>▲</kbd>Next episode, source</span><span><kbd>Back</kbd>Exit</span></div></div>';
    box.append(ui);
    const flashEl = ui.querySelector('.tvflash');
    let pending = null, seekTimer = 0, hideTimer = 0, flashTimer = 0, lastRep = 0, quiet = 0;
    const menuOpen = () => !!document.querySelector('.popover:not([hidden])');
    const focused = () => { const a = document.activeElement; return !!a && a !== document.body; };
    const hms = s => { s = Math.max(0, Math.floor(s)); const h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60, x = s % 60;
        return (h ? h + ':' + String(m).padStart(2, '0') : m) + ':' + String(x).padStart(2, '0'); };
    function draw() {
        const d = video.duration, t = pending ?? video.currentTime;
        const live = !Number.isFinite(d) || d <= 0;
        ui.querySelector('.tvtime').textContent = live ? (d === Infinity ? '● LIVE' : '') : hms(t) + ' / ' + hms(d);
        ui.querySelector('.tvprog i').style.width = live ? '0' : Math.min(100, t / d * 100) + '%';
        let ahead = 0;
        try { for (let i = 0; i < video.buffered.length; i++) if (video.buffered.start(i) <= video.currentTime + 1) ahead = Math.max(ahead, video.buffered.end(i)); } catch {}
        ui.querySelector('.tvprog s').style.width = live ? '0' : Math.min(100, ahead / d * 100) + '%';
    }
    // Subtitles move up while the bar is showing: the player lifts its captions whenever it isn't "idle".
    const captions = up => { box.classList.toggle('idle', !up); box.classList.toggle('tvlift', up); if (typeof placeCaptions === 'function') placeCaptions(); };
    function show(stay) {
        ui.classList.add('show'); draw(); captions(true);
        clearTimeout(hideTimer);
        if (!stay) hideTimer = setTimeout(() => { if (pending == null && !video.paused) { ui.classList.remove('show'); if (!focused()) captions(false); } }, 4000);
    }
    function flash(html, stay) {
        flashEl.innerHTML = html; flashEl.hidden = false;
        clearTimeout(flashTimer);
        if (!stay) flashTimer = setTimeout(() => { flashEl.hidden = true; }, 900);
    }
    function seekBy(sec) {
        const d = video.duration;
        if (!Number.isFinite(d) || d <= 0) return show();
        pending = Math.max(0, Math.min(d - 2, (pending ?? video.currentTime) + sec));
        flash((sec > 0 ? '+' : '−') + Math.abs(sec) + 's<small>' + hms(pending) + '</small>');
        show(true);
        clearTimeout(seekTimer);
        seekTimer = setTimeout(() => { video.currentTime = pending; pending = null; show(); }, 650);
    }
    // Pause, play, however they came (OK, the remote's Play/Pause, the page): say so in the middle.
    video.addEventListener('pause', () => { if (!video.ended) { flash('❚❚ Paused', true); show(true); } });
    video.addEventListener('play', () => { flashEl.hidden = true; show(); rest(); });
    video.addEventListener('timeupdate', () => { if (ui.classList.contains('show') && pending == null) draw(); });
    show(true);   // the time and keys while it loads
    // The player's buttons are shown only while one of them has focus.
    const opts = () => box.classList.toggle('tvopts', focused());
    document.addEventListener('focusin', opts);
    document.addEventListener('focusout', () => setTimeout(opts, 0));
    // Coming into the player (from the page, or a button letting go) leaves the focus on the picture, not a button.
    const first = TV.focusFirst;
    TV.focusFirst = () => {
        if (menuOpen()) return first();
        const a = document.activeElement;
        if (a && a !== document.body) a.blur();
        opts();
    };
    function rest() {
        clearTimeout(quiet);
        quiet = setTimeout(() => {
            const a = document.activeElement;
            if (!video.paused && a && a !== document.body && !a.closest('.popover')) a.blur();
        }, 4000);
    }
    // Back (from the page's tv-back) closes a menu or the buttons before it closes the player.
    window.tvLetGo = () => {
        if (pending != null) { clearTimeout(seekTimer); pending = null; flashEl.hidden = true; show(); return true; }
        if (!focused() && !menuOpen()) return false;
        if (typeof closeMenus === 'function') closeMenus();
        if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
        opts(); show();
        return true;
    };
    // Pressed in here, tv.js takes the focus off the button before it asks the page: so it is asked first.
    addEventListener('tv-back', event => { if (window.tvLetGo()) event.preventDefault(); });
    document.addEventListener('keydown', event => {
        rest();
        if (focused() || menuOpen()) { wake(); return; }   // in the buttons or a menu: tv.js moves between them
        const k = event.key, stop = () => { event.preventDefault(); event.stopImmediatePropagation(); };
        if (k === 'Enter' || k === ' ') {
            stop(); if (event.repeat) return;
            // While "Skip intro" (or ending, recap) is offered, OK takes it, as on a streaming service's player.
            if (typeof window.skipNow === 'function' && window.skipNow()) return;
            video.paused ? video.play() : video.pause(); return;
        }
        if (k === 'ArrowLeft' || k === 'ArrowRight') {
            stop();
            if (event.repeat) { if (Date.now() - lastRep < 220) return; lastRep = Date.now(); }
            seekBy((k === 'ArrowRight' ? 1 : -1) * (event.repeat ? 30 : 10));
            return;
        }
        if (k === 'ArrowDown') { stop(); ui.classList.remove('show'); wake(); playBtn.focus(); return; }
        if (k === 'ArrowUp') {
            stop(); show();
            try { if (window.frameElement && parent.TV && parent.TV.on) { parent.focus(); if (!parent.TV.moveFrom(window.frameElement, 'up')) window.focus(); } } catch {}
        }
    }, true);
})();
</script>
<script>
(() => {
    // The page sits in a frame, so "fill window" becomes fullscreen (the whole
    // frame, so the subtitles drawn over the video come along).
    const full = document.createElement('button');
    full.type = 'button'; full.id = 'fullscreen'; full.title = 'Fullscreen'; full.setAttribute('aria-label', 'Fullscreen');
    icon(full, 'fill');
    fill.replaceWith(full);
    const root = document.documentElement;
    full.addEventListener('click', async () => {
        if (document.fullscreenElement) { document.exitFullscreen(); return; }
        if (root.requestFullscreen) {
            try {
                await root.requestFullscreen();
                try { await screen.orientation.lock('landscape'); } catch {}
                return;
            } catch {}
        }
        // An iPhone has no fullscreen for anything but a bare video: fill the page instead.
        if (parent !== window && parent.toggleTheater) parent.toggleTheater();
        else if (video.webkitEnterFullscreen) video.webkitEnterFullscreen();
    });
    document.addEventListener('fullscreenchange', () => icon(full, document.fullscreenElement ? 'shrink' : 'fill'));
    // Subtitles start off in AnimDL's player; here the English track starts on. A choice made by hand (a language, or
    // off) is kept for what plays next in this window.
    let wish = null, waits = [];
    captions.addEventListener('change', () => {
        const track = tracks[Number(captions.value)];
        wish = captions.value === 'off' ? {off: true} : track ? {label: track.label, language: track.language || ''} : wish;
    });
    const plain = track => !/forced|sign|song/i.test(track.label || '');
    const english = track => /^en/i.test(track.language || '') || /english/i.test(track.label || '');
    function pick() {
        if (selectedTrack !== 'off' || wish?.off) return;
        const shown = tracks.filter(track => !track.option.hidden);
        const track = (wish && (shown.find(t => t.label === wish.label) || shown.find(t => wish.language && t.language === wish.language && plain(t))))
            || shown.find(t => english(t) && plain(t)) || shown.find(english);
        if (track) selectTrack(String(tracks.indexOf(track)));
    }

    // Direct play: some video segments come straight from the CDN, not through the site. If this
    // browser cannot get one (network, blocker, the CDN changed its mind), play the same source
    // through the site instead, from the same spot.
    let relayed = false;
    const viaSite = href => { const u = new URL(href, location.href); u.searchParams.set('relay', '1'); return u.href; };
    const offSite = url => { try { return new URL(url, location.href).origin !== location.origin; } catch { return false; } };
    const begun = mine => {
        for (const w of waits) clearTimeout(w);
        waits = [0, 1500, 4000, 9000].map(ms => setTimeout(pick, ms));
        relayed = false;
        if (!mine) return;
        mine.on(Hls.Events.ERROR, (_event, data) => {
            if (relayed || mine !== hls || !mine.url || !offSite(data.frag?.url || data.context?.url || data.url || '')) return;
            relayed = true;
            const at = video.currentTime, playing = !video.paused;
            mine.once(Hls.Events.MANIFEST_PARSED, () => {
                if (at > 0) video.currentTime = at;
                if (playing) video.play().catch(() => {});
            });
            mine.loadSource(viaSite(mine.url));
        });
    };
    player.addEventListener('mediaload', event => begun(event.detail.hls));
    if (hls || video.currentSrc) begun(hls);   // given in the address: it started before this script
    // Safari's own HLS: a media error, seen before the player's handler reports it, retries through the site.
    window.addEventListener('error', event => {
        if (event.target !== video || hls || relayed || !video.currentSrc || offSite(video.currentSrc)) return;
        relayed = true;
        event.stopImmediatePropagation();
        const at = video.currentTime;
        video.src = viaSite(video.currentSrc);
        if (at > 0) video.addEventListener('loadedmetadata', () => { video.currentTime = at; }, {once: true});
        video.play().catch(() => {});
    }, true);
})();
</script>
</html>"""


# Runs before the player reads its address: it plays only this site's own relayed media (/m/...), so a link
# cannot make it show someone else's video inside this site or fetch addresses elsewhere.
PLAYER_GUARD = """<script>
(() => {
    const ours = v => { try { const u = new URL(v, location.href); return u.origin === location.origin && u.pathname.startsWith('/m/'); } catch { return false; } };
    // The player asks this for everything it is given to play, by address or by the page around it.
    window.mediaAllowed = media => {
        const tracks = media.subtitle_tracks?.length ? media.subtitle_tracks : media.subtitles || [];
        return ours(media.url) && !media.heartbeat && Array.isArray(tracks) && tracks.every(t => ours(typeof t === 'string' ? t : t?.url));
    };
    let ok = false;
    try {
        const fragment = decodeURIComponent(location.hash.slice(1));
        ok = window.mediaAllowed(fragment.startsWith('{') ? JSON.parse(fragment) : {url: fragment});
    } catch {}
    if (!ok && location.hash) history.replaceState(null, '', location.pathname + location.search);
})();
</script>"""


def player_page(raw):
    page = raw.decode("utf-8")
    for old, new in PLAYER_WORDS:
        page = page.replace(old, new)
    # TV remote support (shared with the site): loaded first so it sees every key after the player's own handler.
    page = page.replace('<meta charset="utf-8">', '<meta charset="utf-8">\n<script src="/tv.js"></script>\n' + PLAYER_GUARD, 1)
    head, _, _ = page.rpartition("</html>")
    return (head + PLAYER_EXTRA).encode()


# The player as a guest of a watch party gets it: volume, subtitles and fullscreen are theirs, the rest follows the
# owner (web/watch.html drives it). No remote control support: there is nothing to steer.
GUEST_PLAYER = """<style>
#seek, #play, #back, #forward, #settings { display: none !important; }
#time { margin-left: 0; }
</style>
<script>
(() => {
    const mine = new Set(['f', 'm', 'escape', 'tab', 'enter', 'shift']);
    addEventListener('keydown', event => {
        if (mine.has(event.key.toLowerCase()) || event.target.closest?.('input,select,button')) return;
        event.stopImmediatePropagation();
    }, true);
    addEventListener('click', event => { if (event.target === video && event.detail < 2) { event.stopImmediatePropagation(); wake(); } }, true);
    for (const action of ['play', 'pause', 'stop', 'seekbackward', 'seekforward', 'seekto'])
        try { navigator.mediaSession.setActionHandler(action, () => {}); } catch {}
    // This PC's upload is shared by all guests: 720p is enough for them where the source has it.
    player.addEventListener('mediaload', event => event.detail.hls?.on(Hls.Events.MANIFEST_PARSED, (_event, data) => {
        const fits = data.levels.map((level, i) => level.height && level.height <= 720 ? i : -1).filter(i => i >= 0);
        if (fits.length) event.detail.hls.autoLevelCapping = Math.max(...fits);
    }));
})();
</script>
</html>"""


def guest_player_page(raw):
    head, _, _ = player_page(raw).decode().replace('<script src="/tv.js"></script>\n', "", 1).rpartition("</html>")
    return (head + GUEST_PLAYER).encode()


# Files are kept in memory with an ETag, and read again only when they change on disk.
_assets, _assets_lock = {}, threading.Lock()


INLINE_SCRIPT = re.compile(rb"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.S | re.I)

# Content-Security-Policy of the pages: scripts only from this site or the page's own inline scripts
# (by hash, worked out from the file), so text from AniList or a source can never run as script.
APP_CSP = ("default-src 'self'; script-src 'self' {scripts} 'report-sample'; style-src 'self' 'unsafe-inline'; img-src 'self' https: data: blob:; "
           "media-src 'self' blob:; connect-src 'self' {watch}; frame-src 'self'; worker-src 'self' blob:; font-src 'self' data:; "
           "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'self'; report-uri /csp-report")
# The player also fetches video straight from CDNs that allow it (direct play), and renders ASS subtitles in WebAssembly.
PLAYER_CSP = ("default-src 'self'; script-src 'self' {scripts} 'report-sample' 'wasm-unsafe-eval'; style-src 'self' 'unsafe-inline'; "
              "img-src 'self' data: blob:; media-src 'self' blob: https:; connect-src 'self' https:; worker-src 'self' blob:; "
              "font-src 'self' data:; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'; "
              "report-uri /csp-report")
# The page of a watch party. West's players are other sites in a frame, hence frame-src https:.
WATCH_CSP = ("default-src 'none'; script-src {scripts}; style-src 'self' 'unsafe-inline'; img-src 'self'; connect-src 'self'; "
             "frame-src 'self' https:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
MESSAGE_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
DATA_CSP = "default-src 'none'; frame-ancestors 'none'"


def script_hashes(body):
    # Browsers hash the script as parsed, with CRLF and CR line ends turned into LF.
    texts = (s.replace(b"\r\n", b"\n").replace(b"\r", b"\n") for s in INLINE_SCRIPT.findall(body))
    return " ".join("'sha256-" + base64.b64encode(hashlib.sha256(s).digest()).decode() + "'" for s in texts)


# ---- the pages' own health ----
# A page whose scripts the browser refuses still answers 200, so /healthz alone would say nothing if a CSP mismatch
# left it blank (manga, 2026-12-10). The CSPs ask browsers to report what they block (report-uri, with a sample of
# the script); a report counts only when the sample is the start of one of that page's own inline scripts (not an
# extension's) under the policy served now. One process serves the site, so the report is kept in memory: /healthz
# says ok: false until a deploy (a restart) changes the page or its policy, and the monitor shows it as degraded.
_page_blocked = {}   # sha256 of the policy -> what was blocked
PAGE_REPORT_SECONDS = 2 * 86_400


def _squash(text):
    return " ".join(str(text).split())


def page_policies():
    """(body, policy) of each page that runs inline scripts, as served now."""
    out = []
    for args in ((WEB / "index.html", None, APP_CSP), (PLAYERS / "librewolf-player.html", player_page, PLAYER_CSP)):
        with suppress(Exception):
            found = asset(*args)
            if found and found[0] is not None and found[2]:
                out.append((found[0], found[2]))
    return out


def note_page_report(data):
    report = data.get("csp-report") if isinstance(data, dict) else None
    if not isinstance(report, dict):
        return
    directive = str(report.get("effective-directive") or report.get("violated-directive") or "")
    sample = _squash(report.get("script-sample") or "")
    if str(report.get("blocked-uri") or "") != "inline" or not directive.startswith("script-src") or len(sample) < 8:
        return
    for body, policy in page_policies():
        if _squash(report.get("original-policy") or "") != _squash(policy):
            continue   # an old copy of the page in some tab, or another page
        texts = (_squash(s.replace(b"\r\n", b"\n").replace(b"\r", b"\n").decode("utf-8", "replace"))[:400]
                 for s in INLINE_SCRIPT.findall(body))
        if any(t.startswith(sample) for t in texts):
            key = hashlib.sha256(policy.encode()).hexdigest()
            page = urlsplit(str(report.get("document-uri") or "")).path[:200] or "/"
            if key not in _page_blocked:
                log(f"[page] a browser blocked this page's own script ({page}: {sample[:40]!r})")
            _page_blocked[key] = {"at": time.time(), "page": page}
            return


def page_problem():
    """The /healthz problem while browsers report a page's own script blocked under the policy served now."""
    if not _page_blocked:
        return None
    current = {hashlib.sha256(policy.encode()).hexdigest() for _, policy in page_policies()}
    for key, found in list(_page_blocked.items()):
        if key not in current or time.time() - found["at"] > PAGE_REPORT_SECONDS:
            _page_blocked.pop(key, None)
        else:
            return f"browsers block the page's script ({found['page']}), so it does not load"
    return None


# Text answers (pages, scripts, JSON, playlists, subtitles) go out gzipped to whoever accepts it: the tunnel
# carries a fraction of the bytes (the 700 KB list of every AniList entry becomes about a tenth).
GZIP_TYPES = ("text/", "application/json", "application/manifest+json", "image/svg+xml", "application/wasm",
              "application/vnd.apple.mpegurl")
GZIP_MIN = 1024   # below this the saving is not worth the header
PACKED = STATE / "static-gz"   # the player's files gzipped once each: <name>.<etag>.gz, one per file


def gzip_ok(content_type):
    return content_type.startswith(GZIP_TYPES)


def accepts_gzip(headers):
    for part in headers.get("Accept-Encoding", "").lower().split(","):
        name, _, q = part.strip().partition(";")
        if name.strip() in ("gzip", "x-gzip"):
            return q.replace(" ", "") not in ("q=0", "q=0.0", "q=0.00", "q=0.000")
    return False


def packed_file(path, tag, body):
    """The gzipped copy of a player file on disk (made when the file is new or has changed), or None."""
    if path.suffix.lower() not in (".js", ".wasm") or len(body) < GZIP_MIN:
        return None
    target = PACKED / f"{path.name}.{tag}.gz"
    try:
        if not target.is_file():
            PACKED.mkdir(exist_ok=True)
            write_atomic(target, gzip.compress(body, 9, mtime=0))
        for old in PACKED.glob(path.name + ".*.gz"):   # an earlier version's copy
            if old != target:
                old.unlink(missing_ok=True)
        return target
    except OSError as e:
        log(f"[files] no gzipped copy of {path.name}: {type(e).__name__}")
        return None


def asset(path, transform=None, csp=None, big=False):
    """(body, etag, Content-Security-Policy or None, gzipped body or None) of a file, or None when it is missing.
    big (the player's scripts, the 2 MB subtitle renderer): not kept in memory. The body is None, and the last
    item is the path of the gzipped copy on disk, or None."""
    found = _assets.get((path, transform))   # the player page has a second form, for guests of a watch party
    if found is None:
        def parse(raw):
            body = transform(raw) if transform else raw
            policy = csp.format(scripts=script_hashes(body), watch=f"https://{WATCH_HOST}" if WATCH_HOST else "") if csp else None
            tag = hashlib.blake2b(body, digest_size=12).hexdigest()
            if big:
                return None, f'"{tag}"', policy, packed_file(Path(path), tag, body)
            packed = gzip.compress(body, 9, mtime=0) if len(body) >= GZIP_MIN else body
            return body, f'"{tag}"', policy, packed if len(packed) < len(body) else None
        with _assets_lock:
            found = _assets.setdefault((path, transform), WatchedFile(path, parse))
    return found.get()


# A program on this PC that changes something over loopback (POST) also sends this header with the token in
# <data>\local-token.txt (made once, readable only by this account), as manga, west and music do. A browser tab
# on localhost can look and watch, but another local program cannot write to AniList by claiming to be one.
LOCAL_TOKEN_HEADER = "X-Anime-Token"
LOCAL_TOKEN_FILE = Path(os.environ.get("ANIMEVIEWER_LOCAL_TOKEN_FILE") or STATE / "local-token.txt")


def owner_only(path):
    """Only this account may read the file: no inherited access (other accounts on this PC, sandbox users)."""
    if os.name == "nt" and os.environ.get("USERNAME"):
        subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{os.environ['USERNAME']}:F"],
                       capture_output=True, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        os.chmod(path, 0o600)


def local_token():
    try:
        s = LOCAL_TOKEN_FILE.read_text("ascii").strip()
        if len(s) >= 32 and all(c in "0123456789abcdef" for c in s):
            return s
    except (OSError, ValueError):
        pass
    s = secrets.token_hex(32)
    LOCAL_TOKEN_FILE.write_bytes(b"")   # restrict it before the secret goes in
    owner_only(LOCAL_TOKEN_FILE)
    LOCAL_TOKEN_FILE.write_text(s, "ascii")
    return s


MAX_THREADS = int(os.environ.get("ANIMEVIEWER_MAX_THREADS") or 512)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128   # the default of 5 refuses connections when a page asks for many things at once
    # On Windows SO_REUSEADDR lets a second copy bind the same port and take half the requests;
    # take the port exclusively instead, so a second copy fails to start.
    allow_reuse_address = os.name != "nt"
    watch_host, watch_origins = "", frozenset()   # no watch parties unless main() says where

    def __init__(self, *args, **kwargs):
        self.slots = threading.BoundedSemaphore(MAX_THREADS)
        super().__init__(*args, **kwargs)

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def process_request(self, request, client_address):
        """One thread per connection, but no more than MAX_THREADS of them: past that a new connection waits a
        moment for a free one and is then closed, instead of threads piling up until memory runs out."""
        if not self.slots.acquire(timeout=2):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return   # a phone that went away mid-request: nothing to report
        ERRORS.report(sys.exc_info()[1])
        super().handle_error(request, client_address)


# Headers that only a request through the tunnel carries (Cloudflare's, and the gateway's X-Forwarded-*).
LOCAL_NEVER = ("Cf-Connecting-IP", "Cf-Ray", "Cf-Visitor", "X-Forwarded-For", "X-Forwarded-Host", "X-Sphere-Auth")
# Routes whose GET does work (searches a source, takes a source slot): never for a page on another site.
SIDE_EFFECT_GETS = ("/api/match", "/api/episodes", "/api/play", "/api/play/more", "/api/skips")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "AnimeViewer"

    def send_header(self, key, value):
        # The watch host does not say what is behind it.
        if key in ("Server", "X-Answered-By") and self.server.watch_host and (getattr(self, "headers", None) or {}).get("Host", "").lower() == self.server.watch_host:
            return
        super().send_header(key, value)

    sys_version = ""
    timeout = 120   # idle keep-alive connections are closed instead of holding a thread forever

    def log_message(self, *_):
        pass

    def send_response(self, code, message=None):
        self.answered = True   # from here on an error can no longer become a second answer on this connection
        super().send_response(code, message)

    # ---- answering ----
    def send(self, status, body=b"", content_type="text/plain; charset=utf-8", extra=None, packed=None):
        """`packed`: the body already gzipped (a file's, made once); other text is gzipped here as it goes out."""
        if isinstance(body, str):
            body = body.encode()
        headers = {**HEADERS, "Content-Type": content_type, "Cache-Control": "no-store", **(extra or {})}
        if status == 200 and len(body) >= GZIP_MIN and gzip_ok(content_type):
            headers["Vary"] = "Accept-Encoding"
            if accepts_gzip(self.headers):
                body = packed if packed is not None else gzip.compress(body, 5, mtime=0)
                headers["Content-Encoding"] = "gzip"
        headers["Content-Length"] = str(len(body))
        self.send_response(status)
        if status == 304:
            del headers["Content-Type"], headers["Content-Length"]
        for key, value in headers.items():
            for one in value if isinstance(value, list) else [value]:
                self.send_header(key, one)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def json(self, status, data, extra=None):
        self.send(status, json.dumps(data, separators=(",", ":")), "application/json",
                  {"Content-Security-Policy": DATA_CSP, **(extra or {})})

    def file(self, path, content_type, cache="private, max-age=86400", transform=None, csp=None, big=False):
        found = asset(path, transform, csp, big)
        if not found:
            return self.send(404, "Not found")
        body, etag, policy, packed = found
        if packed is not None and (not gzip_ok(content_type) or (body is None and not packed.is_file())):
            packed = None
        gz = packed is not None and accepts_gzip(self.headers)
        if gz:
            etag = etag[:-1] + '-gz"'   # the gzipped copy is a different answer, so it gets its own strong ETag
        extra = {"Cache-Control": cache, "ETag": etag, **({"Content-Security-Policy": policy} if policy else {}),
                 **({"Vary": "Accept-Encoding"} if packed is not None else {})}
        if etag in self.headers.get("If-None-Match", ""):
            return self.send(304, b"", content_type, extra)
        if body is None:
            return self.send_file(packed if gz else path, content_type, {**extra, **({"Content-Encoding": "gzip"} if gz else {})})
        return self.send(200, body, content_type, extra, packed)

    def send_file(self, path, content_type, extra):
        """A file straight from disk, 64 KB at a time."""
        try:
            f = open(path, "rb")
        except OSError:
            return self.send(404, "Not found")
        with f:
            left = os.fstat(f.fileno()).st_size
            self.send_response(200)
            for key, value in {**HEADERS, "Content-Type": content_type, "Content-Length": str(left), **extra}.items():
                self.send_header(key, value)
            self.end_headers()
            if self.command == "HEAD":
                return None
            try:
                while left > 0:
                    chunk = f.read(min(65536, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except OSError:
                pass
            if left:   # the reader went away part way: the headers are out, so all that is left is to hang up
                self.close_connection = True
        return None

    # ---- who is asking ----
    @property
    def public(self):
        return self.headers.get("Host", "").lower() == self.server.hostname

    def on_this_pc(self):
        """A browser on this PC itself (not through the tunnel), opening the site directly or from its own pages.
        Browsers say so in Sec-Fetch-Site; another program, or a server tricked into fetching an address
        (and a page on another site), does not get in this way. --trust-loopback lets any local request in (tests)."""
        if self.public or any(self.headers.get(h) for h in LOCAL_NEVER):
            return False
        try:   # in the cluster the server listens on every address: only the pod's own loopback counts
            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                return False
        except ValueError:
            return False
        return self.server.trust_loopback or self.headers.get("Sec-Fetch-Site") in ("same-origin", "none")

    def visitor(self):
        """Who to count a guest's plays against: the visitor's address as the gateway names it."""
        return (self.headers.get("X-Real-IP") or self.headers.get("Cf-Connecting-IP") or "").strip()[:64] or self.client_address[0]

    def bad_framing(self):
        """A body this server would not read (any on GET/HEAD, chunked anywhere, or two lengths) would otherwise
        be taken for the next request on the connection: refuse it and hang up."""
        lengths = self.headers.get_all("Content-Length") or []
        if self.headers.get("Transfer-Encoding") is not None or len(lengths) > 1:
            return True
        return self.command != "POST" and bool(lengths) and lengths[0].strip() != "0"

    def who(self):
        """The signed-in account; a browser on this PC itself needs none."""
        if self.on_this_pc():
            return {"login": "this PC", "local": True}
        return self.server.gate.sphere(self.headers.get("X-Sphere-Auth"), self.server.hostname)

    def local_token_ok(self):
        got = self.headers.get(LOCAL_TOKEN_HEADER) or ""
        return secrets.compare_digest(got.encode("ascii", "replace"), self.server.local_token.encode())

    def from_elsewhere(self):
        """A browser saying the request was started by another site's page (a sibling *.spherein.space one
        included). Programs and old browsers send no Sec-Fetch-Site and pass; they carry no session either."""
        return self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none")

    # ---- routes ----
    def do_GET(self):
        self.route()

    do_HEAD = do_GET
    do_POST = do_GET

    def route(self):
        self.body_read = self.answered = False
        if self.bad_framing():
            self.close_connection = True
            return self.send(400, "Bad request", extra={"Connection": "close"})
        try:
            self.handle_route()
        except Problem as e:
            if self.answered:
                self.close_connection = True
            else:
                self.json(e.status, {"error": e.text}, {"Retry-After": "5"} if e.status in (429, 503) else None)
        except (BrokenPipeError, ConnectionError):
            self.close_connection = True
        except Exception as e:   # a scraper that broke, a source that went away
            log(f"[error] {self.path.split('?')[0][:120]}: {type(e).__name__}: {CONTROL.sub(' ', str(e))[:200]}")
            if not isinstance(e, AWAY):
                path = self.path.split("?")[0]
                path = "/m/:media" if path.startswith("/m/") else path if path in ERROR_ROUTES else "/other"
                ERRORS.report(e, self.command, path, self.headers.get("traceparent"))
            if self.answered:   # part of an answer is out: a second one would be read as its body
                self.close_connection = True
                return
            try:
                self.json(502, {"error": "AnimDL could not get that. Try again, or another title." if self.public else "That did not work. Try again."})
            except Exception:
                self.close_connection = True
        finally:
            if self.command == "POST" and not self.body_read:   # its body is still on the connection
                self.close_connection = True

    def body(self, most=4096):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= most:
            self.close_connection = True
            raise Problem(400, "Bad request")
        raw = self.rfile.read(length)
        self.body_read = len(raw) == length
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            raise Problem(400, "Bad request") from None
        return data if isinstance(data, dict) else {}

    def handle_route(self):
        server = self.server
        host = self.headers.get("Host", "").lower()
        if server.watch_host and host == server.watch_host:
            try:
                return self.watch_route()
            except watch_party.NotYet:
                raise Problem(503, "Just a moment.") from None
        if host not in server.hosts:
            self.close_connection = True
            return self.json(403, {"error": "forbidden"})
        url = urlsplit(self.path)
        path, query, method = url.path, parse_qs(url.query), self.command
        one = lambda name: (query.get(name) or [""])[0].strip()  # noqa: E731
        if path == "/csp-report" and method == "POST":
            data = self.body() if self.who() else {}
            note_page_report(data)
            return self.send(204, b"")
        if method == "POST":
            origin = self.headers.get("Origin")
            if (origin is not None and urlsplit(origin).netloc.lower() != host) or self.from_elsewhere():
                self.close_connection = True
                return self.json(403, {"error": "forbidden"})
        elif path == "/healthz":
            # Up means this process answers. The database holds a picture cache and the access list, and both
            # have a fallback, so its state is reported ("db") without taking the site (or the pod) down.
            problem = page_problem()   # still 200: the process serves, the page itself is broken
            return self.json(200, health(not problem, db=bool(DB.health()), **({"problems": [problem]} if problem else {}),
                                         build=build_info(ROOT)))
        user = self.who()
        html = lambda text, status=200, extra=None: self.send(  # noqa: E731
            status, text, "text/html; charset=utf-8", {"Content-Security-Policy": MESSAGE_CSP, **(extra or {})})

        # ---- signing in: only at the spherein.space gateway ----
        if path == "/login" and method != "POST":
            if user:
                return self.send(303, extra={"Location": safe_next(one("next"))})
            return html(message_page("Anime", "Sign in at spherein.space to search, follow the calendar and watch on this device.",
                                     "/.sphere/login", "Sign in with spherein.space"))
        if path in OPEN and method != "POST":
            return self.file(*OPEN[path], *(("no-cache",) if path in REVALIDATE else ()))
        if not user:
            if method == "POST":
                self.body()
            if method != "POST" and "text/html" in self.headers.get("Accept", ""):
                return self.send(303, extra={"Location": "/login?" + urlencode({"next": safe_next(self.path)})})
            return self.json(401, {"error": "Sign in first", "login": "/login"})

        # A guest link may browse the catalogue and watch. The owner's AniList (lists, progress, scores, name)
        # reads as not connected, and nothing a guest sends may change anything: writes are 403.
        guest = bool(user.get("guest"))
        local = bool(user.get("local"))
        visitor = self.visitor() if guest else ""

        def spend(cost, key=None, seconds=0):
            """Charged to a guest's budget, unless the answer is already here (429 when it has run out)."""
            if guest and not (key is not None and cache.fresh(key, seconds)):
                guest_budget.take(visitor, cost)

        if method == "POST":
            data = self.body(PROGRESS_BODY if path == "/api/progress" else 4096)
            if guest:
                return self.json(403, {"error": "A guest link cannot change anything here."})
            if local and not server.trust_loopback and not self.local_token_ok():
                raise Problem(403, f"A change made on this PC needs the {LOCAL_TOKEN_HEADER} header (the token is in local-token.txt in the data folder).")
            if path == "/api/watched":
                media_id, episode = data.get("id"), data.get("ep")
                if not isinstance(media_id, int) or media_id <= 0:
                    raise Problem(400, "Unknown show")
                return self.json(200, mark_watched(media_id, episode))
            if path == "/api/progress":
                if "events" in data:
                    return self.json(200, {"entries": save_events(data["events"])})
                return self.json(200, {"saved": save_progress(data.get("entries"))})
            if path == "/api/pick":
                media_id, url = data.get("id"), data.get("url")
                if not isinstance(media_id, int) or isinstance(media_id, bool) or not 0 < media_id < 10**9:
                    raise Problem(400, "Unknown show")
                if url is not None and not isinstance(url, str):
                    raise Problem(400, "Unknown show")
                return self.json(200, save_pick(media_id, url, data.get("name")))
            return self.json(404, {"error": "Not found"})

        # ---- the app ----
        if APP_PATHS.match(path):
            return self.file(WEB / "index.html", "text/html; charset=utf-8", "private, no-cache", csp=APP_CSP)
        if path == "/player.html":
            return self.file(PLAYERS / "librewolf-player.html", "text/html; charset=utf-8", "private, no-cache", player_page, PLAYER_CSP)
        if path in STATIC:
            if guest and path in OWNER_ONLY_STATIC:
                return self.json(403, {"error": "Not for guest links."})
            return self.file(*STATIC[path], big=True)
        if path.startswith("/m/"):
            if self.from_elsewhere():
                return self.send(403, "Forbidden", extra=MEDIA_CSP)
            if not guest:
                return self.media(path, one("relay") == "1")
            if not relay_start(visitor):
                return self.send(429, "Too many videos at once", extra={**MEDIA_CSP, "Retry-After": "2"})
            try:
                return self.media(path, one("relay") == "1")
            finally:
                relay_end(visitor)
        if path == "/api/me":
            if guest:
                return self.json(200, {"login": "guest", "avatar": "", "local": False, "guest": True})
            return self.json(200, {"login": user["login"], "avatar": user.get("avatar", ""), "local": bool(user.get("local")), "guest": False})
        if path == "/api/lists":
            if guest:   # the owner's AniList stays private: shown as not connected
                return self.json(200, {"connected": False, "lists": {s: [] for s in LIST_STATUSES}})
            return self.json(200, all_lists(one("refresh") == "1"))
        if path == "/api/watching":
            if guest:
                return self.json(200, {"connected": False, "entries": []})
            # On this PC the page can look but not write (no token in a browser): it is told so, and leaves
            # "episode watched" to NewsMap's own watch detector instead of asking and being refused.
            return self.json(200, {**watching(one("refresh") == "1"), **({"readonly": True} if local and not server.trust_loopback else {})})
        if path == "/api/progress":
            # The owner's own progress: a guest link has none here (its page keeps its own on the device).
            if guest:
                return self.json(200, {"entries": {}, "writable": False})
            return self.json(200, {"entries": load_progress(one("key") or None), "writable": not (local and not server.trust_loopback)})
        if path == "/api/stats":
            if guest:
                return self.json(403, {"error": "Not for guest links."})
            return self.json(200, stats())
        if path == "/api/calendar":
            return self.json(200, calendar())
        if path == "/api/find":
            q = one("q")[:100]
            if len(q) < 2 or CONTROL.search(q):
                return self.json(200, {"results": []})
            spend(3, ("find", q.lower()), 900)
            return self.json(200, {"results": find(q)})
        if path == "/api/art":
            ids = [int(x) for x in one("ids").split(",") if digits(x)][:30]
            spend(1)
            return self.json(200, art(ids))
        if path == "/api/info":
            if not digits(one("id")):
                raise Problem(400, "Unknown show")
            spend(3, ("info", int(one("id"))), 3600)
            return self.json(200, info(int(one("id"))))
        if path == "/api/season":
            name, year = one("season").upper(), one("year")
            if name not in ("WINTER", "SPRING", "SUMMER", "FALL") or not (digits(year, 4) and 1960 < int(year) < 2100):
                raise Problem(400, "Unknown season")
            spend(3, ("season", name, int(year)), 3600)
            return self.json(200, {"items": season(name, int(year))})
        if path in SIDE_EFFECT_GETS:
            if self.from_elsewhere():
                return self.json(403, {"error": "forbidden"})
            if method == "HEAD":   # these do real work at the source: not for a request that wants no answer
                return self.json(405, {"error": "Method not allowed"}, {"Allow": "GET"})
        if path == "/api/match":
            if not digits(one("id")):
                raise Problem(400, "Unknown show")
            spend(4, ("match", int(one("id"))), 6 * 3600)
            # t= is ignored: the titles come from AniList. A show picked by hand stands in for the automatic match.
            return self.json(200, with_pick(int(one("id")), match(int(one("id")))))
        if path == "/api/skips":
            if not digits(one("id")) or not digits(one("ep"), 6) or int(one("ep")) < 1:
                raise Problem(400, "Unknown episode")
            spend(1)   # the show (for its MyAnimeList id) and AniSkip: both usually already here
            return self.json(200, {"skips": skips(int(one("id")), int(one("ep")))})
        if path == "/api/episodes":
            provider_for(one("url"), guest)   # refused before it counts against the visitor
            spend(2, ("episodes", one("url")), 600)
            return self.json(200, {"episodes": episodes(one("url"), guest)})
        if path == "/api/play":
            episode, dub, prefer = number(one("ep")), one("dub") == "1", _text(one("prefer"), 80)
            pattern, _, provider = provider_for(one("url"), guest)   # refused before it counts against the visitor
            shown = pattern.group(0)[:200]
            if guest:
                guest_play_start(visitor)
            try:
                if guest:
                    spend(4)
                found, hunting = streams(one("url"), episode, dub, guest, prefer, visitor)
            except Problem as e:
                if e.status == 504:
                    count_play(provider, "timeout")
                raise
            except Exception:
                count_play(provider, "error")
                raise
            finally:
                if guest:
                    guest_play_end(visitor)
            count_play(provider, "ok" if found else "none")
            if not found:
                raise Problem(404, f"No {'dubbed ' if dub else ''}stream was found for episode {episode}.")
            log(f"[play] {shown} episode {episode}{' dub' if dub else ''}: {len(found)} source(s){' so far' if hunting else ''}")
            # At the same quality, a source whose video went straight to the browser last time comes first, unless
            # it would mean no subtitles (the direct ones seen so far have none and nothing burned in).
            def goes_direct(s):
                return bool(direct_streams.get(urlsplit(s["stream_url"]).netloc.lower()) and (dub or s.get("subtitle")))
            found.sort(key=lambda s: (not prefer or s.get("name") != prefer, -(s.get("quality") or 0), not goes_direct(s), s.get("rank", 0)))
            learn_hosts(found)
            return self.json(200, {"episode": episode, "sources": add_sources(found), **({"more": hunting.id} if hunting else {})})
        if path == "/api/play/more":   # the sources that answered after the first ones were given out
            return self.json(200, {"sources": later_streams(one("id"))})
        return self.json(404, {"error": "Not found"})

    # ---- the watch host: a public one, so everything not named here is 404 ----
    def cookie(self, name):
        for part in "; ".join(self.headers.get_all("Cookie") or []).split(";"):
            key, _, value = part.strip().partition("=")
            if key == name:
                return value
        return ""

    def watch_route(self):
        url, method = urlsplit(self.path), self.command
        path, query = url.path, parse_qs(url.query)
        if path == "/host":
            return self.watch_owner()
        if method == "POST":
            if path != "/join":
                return self.send(404, "Not found")
            if self.headers.get("Origin") != f"https://{self.server.watch_host}":
                return self.send(403, "Forbidden")
            join_budget.take(self.visitor(), 1)
            token = self.body().get("token")
            guest = party.join(token, self.cookie(WATCH_COOKIE).partition(".")[2], self.visitor())
            if not guest:
                return self.json(*((410, {"error": "ended"}) if guest is None else (429, {"error": "full"})))
            return self.json(200, {}, {"Set-Cookie": f"{WATCH_COOKIE}={token}.{guest}; Path=/; Max-Age={watch_party.LONGEST}; Secure; HttpOnly; SameSite=Strict"})
        if path == "/":
            return self.file(WEB / "watch.html", "text/html; charset=utf-8", "private, no-cache", csp=WATCH_CSP)
        if path in WATCH_OPEN:
            return self.file(*WATCH_OPEN[path])
        token, _, guest = self.cookie(WATCH_COOKIE).partition(".")
        known = path in ("/state", "/player.html") or path in WATCH_FILES or path.startswith("/m/")
        if not known or not watch_party.NAME.fullmatch(guest) or self.from_elsewhere():
            return self.send(404, "Not found")
        if not path.startswith("/m/"):
            watch_budget.take(self.visitor(), 1)
        if path != "/state" and not party.is_guest(token, guest):
            return self.send(404, "Not found")
        if path == "/player.html":
            return self.file(PLAYERS / "librewolf-player.html", "text/html; charset=utf-8", "private, no-cache", guest_player_page, PLAYER_CSP)
        if path in WATCH_FILES:
            return self.file(*WATCH_FILES[path], big=True)
        if path == "/state":
            seen = (query.get("v") or [""])[0]
            view = party.watch(token, guest, seen, WATCH_WAIT if seen and method != "HEAD" else 0, self.visitor())
            if not view:
                return self.json(*((410, {"error": "ended"}) if view is None else (429, {"error": "full"})))
            return self.json(200, view)
        may = lambda: party.may_fetch(token, guest, path.split("/")[2])  # noqa: E731
        if not may():
            return self.send(404, "Not found", extra=MEDIA_CSP)
        visitor = "watch:" + guest
        if not relay_start(visitor):
            return self.send(429, "Too many videos at once", extra={**MEDIA_CSP, "Retry-After": "2"})
        try:
            return self.media(path, True, may)   # all of it from here: a CDN's own address would go on working after the party
        finally:
            relay_end(visitor)

    def watch_owner(self):
        """The owner's page, here or on west. A GET carries the gateway's word for who asks and gives a key; the gateway
        gives no such word for a POST from another host, so those bring the key."""
        origin = self.headers.get("Origin") or ""
        if origin not in self.server.watch_origins:
            return self.send(404, "Not found")
        cors = {"Access-Control-Allow-Origin": origin, "Access-Control-Allow-Credentials": "true", "Vary": "Origin"}
        watch_budget.take(self.visitor(), 1)
        if self.command == "GET":
            user = self.server.gate.sphere(self.headers.get("X-Sphere-Auth"), self.server.watch_host)
            if not user or user["guest"]:
                return self.send(404, "Not found", extra=cors)
            browser = self.cookie(WATCH_BROWSER)
            if not watch_party.TOKEN.fullmatch(browser):
                browser = secrets.token_urlsafe(24)
            return self.json(200, {"key": party.key_for(browser), **party.for_owner(browser)},
                             {**cors, "Set-Cookie": f"{WATCH_BROWSER}={browser}; Path=/; Max-Age=31536000; Secure; HttpOnly; SameSite=Strict"})
        if self.command != "POST":
            return self.send(404, "Not found")
        sent = self.body(32 * 1024)
        browser = party.browser_of(sent.get("key"))
        if not browser:
            return self.json(403, {"error": "key"}, cors)
        try:
            return self.json(200, party.steer(browser, sent), cors)
        except ValueError:
            return self.json(400, {"error": "Bad request"}, cors)

    def playlist(self, m, text, base, relay_only):
        body = m.playlist(text.lstrip("\ufeff"), base, relay_only)
        m.save()   # before the player knows these addresses: it may ask for them from the next copy of this server
        return self.send(200, body, "application/vnd.apple.mpegurl", MEDIA_CSP)

    def media(self, path, relay_only=False, may=None):
        _, _, source, key = path.split("/", 3) if path.count("/") == 3 else ("", "", "", "")
        m = find_media(source, key)
        target = m.urls.get(key) if m else None
        if not target:
            return self.send(404, "Not found", extra=MEDIA_CSP)
        m.touched = time.time()
        master = m.master
        if master and time.time() - master[3] >= MASTER_FRESH:
            master = m.master = None
        if master and master[0] == target:
            return self.playlist(m, master[1], master[2], relay_only)
        headers = {**m.headers, "Accept-Encoding": "identity"}
        if self.headers.get("Range"):
            headers["Range"] = self.headers["Range"]
        try:
            with relay.stream("GET", target, headers=headers) as upstream:
                count_relay(urlsplit(target).netloc.lower(), upstream.status_code < 400)
                if upstream.status_code >= 400:
                    # Refused or gone (an address that has run out): 410 tells the player not to ask again and to
                    # change to another source at once. Anything else may pass, so it tries for a while.
                    return self.send(410 if upstream.status_code in REFUSED else 502, "Media source unavailable", extra=MEDIA_CSP)
                chunks = upstream.iter_bytes(64 * 1024)
                first = next(chunks, b"")
                is_subtitle = target in m.subtitles
                if is_subtitle or first.lstrip(b"\xef\xbb\xbf \r\n\t").startswith(b"#EXTM3U"):
                    data = read_capped(chunks, first)
                    if is_subtitle:
                        return self.send(200, data, "text/plain; charset=utf-8", {"Cache-Control": "private, max-age=3600", **MEDIA_CSP})
                    return self.playlist(m, data.decode("utf-8", "replace"), str(upstream.url), relay_only)
                extra = {**HEADERS, **MEDIA_CSP, "Content-Type": sniff(first, upstream.headers.get("content-type")),
                         "Cache-Control": "private, max-age=3600"}
                for key in ("Content-Range", "Accept-Ranges"):
                    if key in upstream.headers:
                        extra[key] = upstream.headers[key]
                if "content-length" in upstream.headers and "content-encoding" not in upstream.headers:
                    extra["Content-Length"] = upstream.headers["content-length"]
                else:
                    extra["Connection"] = "close"
                    self.close_connection = True
                self.send_response(upstream.status_code)
                for key, value in extra.items():
                    self.send_header(key, value)
                self.end_headers()
                if self.command == "HEAD":
                    self.close_connection = True   # the source's body is dropped with the connection
                    return None
                try:
                    self.wfile.write(first)
                    for chunk in chunks:
                        if may and not may():   # the party ended, or went on to something else
                            self.close_connection = True
                            return None
                        self.wfile.write(chunk)
                except (httpx.HTTPError, OSError):
                    self.close_connection = True   # headers are out: all that is left is to hang up
                return None
        except (httpx.HTTPError, ValueError) as e:
            if isinstance(e, httpx.HTTPError) and not self.answered:   # it never answered (a refused or dead host)
                count_relay(urlsplit(target).netloc.lower(), False)
            return self.send(502, "Media source unavailable", extra=MEDIA_CSP)


def watch_for_stalls():
    """Writes every thread's stack to the log while the whole process is frozen (10 s; often from 5 s, where the keep-alive
    gives up on a site that does not answer /healthz in 5), so a freeze can be traced. faulthandler's
    timer runs outside Python, so it fires during the freeze; this loop pushes it back every 5 s."""
    import faulthandler
    try:
        sys.stderr.fileno()
    except (AttributeError, OSError, ValueError):
        return
    while True:
        # re-armed every 5 s (it was every 1 s); the 10 s timeout stays above that, so a
        # normal loop never fires it and any freeze of 10 s or more (often from 5 s) is dumped
        faulthandler.dump_traceback_later(10, file=sys.stderr)
        time.sleep(5)


# ------------------------------------------------- the search catalogue ----
# What "find by meaning" knows: the shows of manami-project's anime-offline-database (ODbL 1.0; names, tags, picture)
# that link to AniList, and for the ones made from a manga that manga's synopsis from MangaDex. AniList's terms forbid
# collecting its data. The dataset ended with this release (2026-07-04), so shows newer than it are found by name only,
# and one run of `server.py --catalogue` is enough until the texts or the model change.
DATASET = "https://github.com/manami-project/anime-offline-database/releases/download/2026-27/anime-offline-database.jsonl"
DATASET_SHA256 = "8a63189782176fe19e00eca275288ba855ce54d6cb4d7ae97ec71450f861b1aa"
CATALOGUE_UA = {"User-Agent": "AnimeViewer/1.0 (personal viewer)", "Accept": "application/json"}
ADULT_TAGS = {"hentai", "adult audience only", "18 restricted", "smut", "erotica", "plot with porn"}
EMPTY_TAGS = {   # on nearly every show, or a copy of another tag: they would only crowd the text
    "japanese production", "present", "place", "time", "earth", "asia", "japan", "new", "tropes", "plot continuity", "manga",
    "anime", "original work", "heterosexual", "sci fi", "science-fiction", "sci-fi", "based on a manga", "episodic",
    "ensemble cast", "full cgi", "cgi"}
SEQUEL = re.compile(r"(?i)\s*(season|part|cour|2nd|3rd|\d+(st|nd|rd|th)|movie|ova|special|:).*$")


def catalogue_item(x, synopses, position=0):
    """One dataset entry as a catalogue row, or None: no AniList id, adult, or too little known about it."""
    ids = [m.group(1) for s in x.get("sources") or [] if (m := re.fullmatch(r"https://anilist\.co/anime/(\d{1,9})", s))]
    tags, score = x.get("tags") or [], (x.get("score") or {}).get("arithmeticMean")
    names = [n for n in [x.get("title"), *(x.get("synonyms") or [])] if n]
    if not ids or not names or not score or len(tags) < 4 or ADULT_TAGS & set(tags):
        return None
    keys = [k for n in names if len(k := simple(n)) > 3]
    body = next((synopses[k] for k in keys if k in synopses), "") or synopses.get(simple(SEQUEL.sub("", names[0])), "")
    if len(x["sources"]) < 5 and not body:   # few sites know it: mostly shorts and adverts
        return None
    season = x.get("animeSeason") or {}
    when = " ".join(str(p) for p in ((season.get("season") or "").title().replace("Undefined", ""), season.get("year") or "") if p)
    latin = [n for n in names if re.fullmatch(r"[\x20-\x7e\u2019\u00d7\u25b3\u2013\u2014]+", n)]
    return {"id": int(ids[0]), "titles": (latin or names)[:12], "tags": [t for t in tags if t not in EMPTY_TAGS][:40], "body": body,
            "position": position, "extra": {
                "title": names[0], "format": x.get("type") if x.get("type") != "UNKNOWN" else "", "season": when,
                "episodes": x.get("episodes") or None, "score": round(score * 10), "cover": _https(x.get("thumbnail")),
                "coverLarge": _https(x.get("picture"))}}


def manga_synopses(titles=10_000, rest=1.0, waits=(5, 30, 120)):
    """{name: synopsis} of MangaDex's most followed safe and suggestive manga, a page of a hundred a second."""
    found = {}
    for offset in range(0, titles, 100):
        for wait in (*waits, None):
            r = None
            try:
                r = scrape.get("https://api.mangadex.org/manga", headers=CATALOGUE_UA, params={
                    "limit": 100, "offset": offset, "order[followedCount]": "desc", "contentRating[]": ["safe", "suggestive"]})
                r.raise_for_status()
                break
            except httpx.HTTPError as e:   # MangaDex now and then answers 400 to a page it gives a moment later
                if wait is None:
                    raise
                log(f"[search] MangaDex page at {offset}: {r.status_code if r is not None else type(e).__name__}; again in {wait} s")
                time.sleep(wait)
        page = r.json().get("data") or []
        for m in page:
            text = sphere_search.mangadex_text(m.get("attributes") or {})
            for name in text["titles"] if text["body"] else ():
                found.setdefault(simple(name), text["body"][:1500])
        if len(page) < 100:
            break
        time.sleep(rest)
    return found


def build_catalogue():
    """Reads the dataset and makes the vectors that are missing (a run that was stopped goes on where it was)."""
    if not DB.enabled or not DB.ready.wait(timeout=60):
        raise SystemExit(f"no database ({DB.problem or 'not configured'})")
    with sphere_pg.psycopg.connect(DB.direct_url, autocommit=True, connect_timeout=5, application_name="anime-catalogue") as c:
        c.execute("set statement_timeout = '60s'")
        if not c.execute("select pg_try_advisory_lock(%s, 2)", (DB.lock_id & 0x7FFFFFFF,)).fetchone()[0]:
            raise SystemExit("another catalogue run is going on")
        if not SEARCH.setup(c):
            raise SystemExit("the database has no extension vector (the Database resource in the k8s kit)")
        synopses, items, digest = manga_synopses(), {}, hashlib.sha256()
        with scrape.stream("GET", DATASET, headers=CATALOGUE_UA, timeout=60) as r, tempfile.TemporaryFile() as file:
            r.raise_for_status()
            for piece in r.iter_bytes(1 << 20):
                digest.update(piece)
                file.write(piece)
            if digest.hexdigest() != DATASET_SHA256:
                raise SystemExit("the dataset is not the file this was written for")
            file.seek(0)
            for n, line in enumerate(file):
                if n and (item := catalogue_item(json.loads(line), synopses, n)):
                    items.setdefault(item["id"], item)
        rows = list(items.values())
        for at in range(0, len(rows), 200):
            with c.transaction():
                SEARCH.store(c, rows[at:at + 200])
            time.sleep(0.1)
        done = {"vectors": SEARCH.build(c), "titles": c.execute("select count(*) from search_vectors").fetchone()[0],
                "synopses": sum(bool(i["body"]) for i in rows)}
    log(f"[search] catalogue: {json.dumps(done)}")
    return done


def main():
    parser = argparse.ArgumentParser(description="AnimDL in a phone browser.")
    parser.add_argument("--port", type=int, default=int(os.environ.get("ANIMEVIEWER_PORT") or 8796))
    parser.add_argument("--hostname", default=os.environ.get("ANIMEVIEWER_HOSTNAME") or "anime.spherein.space",
                        help="the public name the Cloudflare Tunnel serves this under")
    parser.add_argument("--trust-loopback", action="store_true", default=os.environ.get("ANIMEVIEWER_TRUST_LOOPBACK") == "1",
                        help="let any request to 127.0.0.1 in without signing in, not only a browser's (for test copies)")
    parser.add_argument("--bind", default=os.environ.get("ANIMEVIEWER_BIND") or "127.0.0.1",
                        help="address to listen on (0.0.0.0 in the cluster)")
    parser.add_argument("--import-legacy", metavar="DIR",
                        help="import art.json and access.json from DIR into PostgreSQL (idempotent), then exit")
    parser.add_argument("--catalogue", action="store_true",
                        help="read the search catalogue and make its vectors, then exit (resumes)")
    args = parser.parse_args()
    if args.catalogue:
        build_catalogue()
        return
    if args.import_legacy:
        shape = lambda name, data: {"access": data} if name == "access.json" else data  # noqa: E731
        print(json.dumps(sphere_pg.import_legacy(DB, {"art.json": art_kv, "access.json": settings}, args.import_legacy, log, shape)))
        return
    server = Server((args.bind, args.port), Handler)
    server.trust_loopback = args.trust_loopback
    server.hostname = args.hostname.strip().lower().strip(".")
    global PUBLIC_ORIGIN
    PUBLIC_ORIGIN = f"https://{server.hostname}"
    server.hosts = {server.hostname, f"127.0.0.1:{args.port}", f"localhost:{args.port}"}
    server.watch_host = WATCH_HOST
    server.watch_origins = {f"https://{server.hostname}", "https://" + server.hostname.replace("anime.", "west.", 1)}
    if WATCH_HOST:
        threading.Thread(target=open_party, name="party", daemon=True).start()
    server.gate = Gate()
    server.local_token = local_token()
    ERRORS.install().start()
    threading.Thread(target=watch_for_stalls, name="stall-watch", daemon=True).start()
    log(f"AnimeViewer on http://{args.bind}:{args.port} for https://{server.hostname} (AnimDL in {ANIMDL}, loaded when first used)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
