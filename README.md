<h1 align="center">anime.spherein.space</h1>

<p align="center">
  A private anime player for phones, desktops and TVs: AniList for the catalogue, AnimDL for the streams, relayed through a small Python server behind an SSO gateway.
</p>

<p align="center">
  <img alt="Python" src="https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white">
  <img alt="httpx" src="https://img.shields.io/badge/httpx-0.29-000000">
  <img alt="PostgreSQL" src="https://img.shields.io/badge/PostgreSQL-psycopg_3-4169E1?logo=postgresql&logoColor=white">
  <img alt="Docker" src="https://img.shields.io/badge/Docker-python:3.13--slim-2496ED?logo=docker&logoColor=white">
  <img alt="Fire TV" src="https://img.shields.io/badge/Fire_TV-Android_5.1%2B-FF9900?logo=amazon&logoColor=white">
</p>

AnimeViewer puts [AnimDL](https://github.com/jacob-dash/animdl) in a browser. It uses a local
AnimDL checkout as a library: it finds the show for an AniList entry, lists its episodes, extracts
the streams and plays them in AnimDL's own browser player
([hls.js](https://github.com/video-dev/hls.js) and
[SubtitlesOctopus](https://github.com/libass/JavascriptSubtitlesOctopus) for styled subtitles).

Every playlist, key and subtitle is fetched by the server with the headers the source demands and
passed on. Video segments come through the server too, except from CDNs that serve them to any page;
those the viewer's browser fetches itself ("direct play"). Only addresses AnimDL returned, or that
were found in its playlists, can be fetched, and only on the public internet.

[`server.py`](server.py) is the whole server (standard library HTTP server plus httpx); its opening
comment explains the design. [`web/`](web) is the single-page app and [`firetv/`](firetv) is the
Fire TV wrapper app.

## Contents

- [Features](#features)
- [How it works](#how-it-works)
- [Watch party](#watch-party)
- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Configuration](#configuration)
- [API](#api)
- [Access model](#access-model)
- [Security notes](#security-notes)
- [Data and storage](#data-and-storage)
- [Development](#development)
- [Deployment](#deployment)
- [Fire TV app](#fire-tv-app)
- [Project layout](#project-layout)
- [Troubleshooting](#troubleshooting)
- [Credits](#credits)

## Features

**Browsing**

- **Home**: Continue watching (from your AniList list and your progress here), Airing today, and
  Popular this season, with wide banner slides.
- **Calendar** of airing episodes, **Season** pages (Winter, Spring, Summer, Fall of any year from
  1961; the 50 most popular series and films), **Search**, and **My list** with the five AniList
  statuses (Watching, Planning, Completed, Paused, Dropped; Rewatching counts as Watching).
- Show pages with related seasons and AniList's recommendations.
- Wide artwork for shows without an AniList banner, tried in order: AniList's banner, Kitsu's, the
  previous season's banner, the trailer's full-size YouTube still. Kept 14 days (misses 1 day).
- Adult titles are never shown.

**Watching**

- Sub or dub. The episode starts with the first good source while the others are still being looked
  for (four at a time); a click takes the next one.
- **A source that fails or hangs is replaced by itself**, at the same second, up to asking for new
  addresses once. A lost connection is waited for instead.
- **Fullscreen, volume, speed and subtitle choice stay** from one episode or source to the next: the
  player is loaded once.
- **An episode survives a restart or deploy of the server**: the sources being played are kept in the
  database for a day.
- English subtitles start on (a plain track before "signs and songs" tracks); styled ASS subtitles
  are rendered in WebAssembly.
- Fullscreen with landscape lock on phones; on an iPhone, where only a bare video can go fullscreen,
  the player fills the page instead.
- **Direct play**: when a CDN serves segments to any page (open CORS), the browser fetches them
  itself and the video never passes through the server. If that fails mid-play, the player switches
  to the relayed copy at the same position.
- **Progress to AniList**: passing 85 % of an episode moves your AniList progress up to it (never
  down); a finished show becomes Completed.
- **The same progress on every device**: where you stopped, the episodes you watched and sub or dub
  are kept on the server, so a show stopped on the phone resumes on the TV. Pages report what
  happened, not their copy of the state, and the server merges it: every episode keeps its place and
  a device that slept for a week undoes nothing. A guest link keeps its progress on its own device.
- **The next episode starts at once**: its sources are fetched in the last three minutes of the one
  playing; if they no longer play, fresh ones are fetched.
- **Skip intro, ending and recap** from [AniSkip](https://aniskip.com)'s times, shown only when they
  were timed on a video of the same length. On a TV, OK takes it.
- The source that last played for a show is tried first next time.
- **Not the right show?** on the show page picks another AnimDL match; the choice is kept for every
  device and guest link.
- Lock screen, headset and notification controls (Media Session): play, pause, seek, previous and
  next episode.

**TVs**

- TV mode for TV browsers (Tizen, webOS, Android TV, Fire TV and others) through the shared
  [`web/tv.js`](web/tv.js): large focus ring, D-pad navigation, Back button, media keys.
- In the player: OK plays and pauses, Left/Right skip 10 s (held: 30 s), Down opens subtitles and
  settings, Up goes to Previous / Next / Close, Back exits.
- A [Fire TV app](#fire-tv-app) that shows the site full screen.

**Watch party**

- A button in the player makes a link; people who open it watch along without an account. See [Watch party](#watch-party).

## How it works

```mermaid
flowchart LR
    V[Browser, phone<br/>or Fire TV app] -->|HTTPS| G[SSO gateway<br/>sphere-auth]
    G -->|X-Sphere-Auth v2| S[server.py<br/>:8796]
    S -->|/api/anime/*| A[AniList proxy service<br/>holds the AniList sign-in]
    A --> AL[AniList]
    S -->|banners| K[Kitsu, YouTube stills]
    S -->|match, episodes, streams| D[AnimDL<br/>as a library]
    D -->|PublicOnly client| P[Anime sources]
    S -->|/m/... relay<br/>PublicOnly client| C[Stream CDNs]
    V -.->|direct play:<br/>open-CORS segments| C
    S --> DB[(PostgreSQL<br/>art cache, access list,<br/>progress, picks,<br/>sources in play)]
    S -->|skip times| SK[AniSkip]
```

1. **Catalogue.** Everything from AniList (calendar, search, show details, seasons, the owner's
   lists, "episode watched") goes through a separate **AniList proxy service**. It holds the AniList
   sign-in and paces the requests; this server never sees the AniList token. When that service is
   briefly down, the last answer is served instead of an error.
2. **Match.** `/api/match` finds the AnimDL show for an AniList id: exactly by AniList id where the
   provider lists it (AnimDL's default provider, Miruro, does), else by title. The titles always
   come from AniList, never from the request. Matches are cached for six hours.
3. **Play.** `/api/play` asks AnimDL for the episode's streams and answers with the first good one (at
   most 45 s, then 504); `/api/play/more` gives the others. Each source's addresses are registered, and
   every playlist line, key and subtitle becomes a local `/m/<source>/<key>` address. The page hands
   one source after another to the player in its frame.
4. **Relay.** `/m/...` fetches the registered address with the source's headers and streams it back.
   Playlists are rewritten on the fly; segments from open-CORS CDNs are left pointing at the CDN.

AnimDL is loaded the first time a source is needed, so the server starts quickly and uses about
9 MB less while nobody is watching.

## Watch party

The owner presses **Watch party** in the player, here or on [West](https://github.com/jacob-dash/west-spherein-space), and sends the
link that was copied (`https://watch.<domain>/#<token>`). Guests press "Tap to join" and see the player, the title and nothing
else. They have volume, subtitles and fullscreen; play, pause, place, speed and what is next are the owner's.

- **One party at a time**, on one link: the next episode, another title or the other site takes the guests along. It follows the
  browser it was started in; on another device "Move it here" takes it over.
- **It ends** when the owner presses "End party", 15 minutes after their player was last open (until then guests read "Paused, the
  host stepped away"), or after 12 hours. The link is then dead for good. A reload or a deploy does not end it.
- **How exact.** Anime plays in this site's own player: guests are within a fraction of a second. West's players are other
  sites and take no commands: one that reports its position and takes a start time is closed on pause and opened again at the
  owner's place, to a few seconds; one that reports nothing cannot be followed, and both sides are told so. Live sports only
  start and stop together.
- **Six guests at most**, three behind one address. Video from here goes through the server's own upload: measured on two shows, 0.7 to 1.8 Mbit/s for each
  guest (they get at most 720p where a source has several sizes) and about 0.1 MB of memory, against 12 to 21 Mbit/s of upload.
  West's players cost nothing here. Guests get at most 20 of the relay's connections.

How it is built: [`web/party.js`](web/party.js) (the same file in both repos) tells `POST /host` on the watch host what plays, every 5
seconds and at every change. [`watch_party.py`](watch_party.py) keeps the one party, in memory and as one settings row. Guests
([`web/watch.html`](web/watch.html)) ask `/state`, which answers when something changes. The watch host is a site of its own at the gateway,
open to signed-out visitors, with these routes and 404 for all others:

| Method | Path | Who | Purpose |
| --- | --- | --- | --- |
| GET | `/`, two small files | anyone | The guest page. The token is after `#`, which no browser sends. |
| GET | `/player.html`, the player's files | guest | The player, without the owner's controls. |
| POST | `/join` | the link | Trades the token for a cookie (`HttpOnly`, `SameSite=Strict`). 20 tries per address, then one every 6 s. |
| GET | `/state[?v=]` | guest | What plays and where; waits up to 25 s for news. |
| GET | `/m/{source}/{n}` | guest | Only addresses of the source being played now, all of it relayed (never a CDN's own address). A running transfer is cut when that changes. |
| GET, POST | `/host` | owner | From the two sites' pages only. The gateway vouches for the owner on the GET, which gives a key for 15 minutes; the POSTs bring the key. |

## Requirements

- **Python 3.13** with the packages in [`requirements.txt`](requirements.txt) (hash-pinned; it
  includes AnimDL's own dependencies).
- An **AnimDL checkout** (this deployment uses the fork at
  [jacob-dash/animdl](https://github.com/jacob-dash/animdl), which adds the Miruro provider and the
  browser player this server serves). It is imported from `ANIMDL_DIR`, not installed from PyPI.
  The server runs from inside that folder (AnimDL reads `./animdl_config.yml`).
- The **sphere-auth gateway** ([auth-spherein-space](https://github.com/jacob-dash/auth-spherein-space))
  in front, with its Ed25519 public key readable by the server.
- An **AniList proxy service** that answers the routes listed under
  [The AniList service contract](#the-anilist-service-contract).
- Optional: **PostgreSQL** for the art cache and access list. Without one configured, the server
  uses JSON files in its data folder.

## Quick start

```sh
python3.13 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.txt

git clone https://github.com/jacob-dash/animdl ~/animdl

export SPHERE_AUTH_PUBLIC_KEY_FILE=/path/to/signing.pub
export SPHERE_AUTH_DIR=/path/to/gateway-config      # holds sphere.config.json with allowedGithubIds
export ANIMEVIEWER_NEWSMAP_URL=http://127.0.0.1:3001 # the AniList proxy service
export SPHERE_PG=off                                 # JSON files instead of PostgreSQL
.venv/bin/python server.py                           # http://127.0.0.1:8796
```

On Windows, run it with the AnimDL checkout's own interpreter if that is where the packages are:

```bat
<animdl>\.venv\Scripts\python.exe server.py
```

A test copy that stays off the live data, lets any local request in and listens on another port:

```sh
SPHERE_PG=off ANIMEVIEWER_DATA=/tmp/anime-test python server.py --port 18796 --trust-loopback
```

Without a console (for example under `pythonw`), output goes to `server.log` in the data folder,
moved aside to `server.log.1` past 2 MB. `SPHERE_LOG_STDOUT=1` keeps it on standard output.

## Configuration

Command-line flags take their defaults from environment variables.

| Flag | Variable | Default | Meaning |
| --- | --- | --- | --- |
| `--port` | `ANIMEVIEWER_PORT` | `8796` | Port to listen on. |
| `--bind` | `ANIMEVIEWER_BIND` | `127.0.0.1` | Address to listen on (`0.0.0.0` in the container image). |
| `--hostname` | `ANIMEVIEWER_HOSTNAME` | `anime.spherein.space` | The public name. Assertions must name it, and it is the `Origin` used for direct-play checks. |
| `--trust-loopback` | `ANIMEVIEWER_TRUST_LOOPBACK=1` | off | Any request to `127.0.0.1` / `localhost` counts as this machine, without the browser check or the write token. For test copies only. |
| `--import-legacy DIR` | | | Import `art.json` and `access.json` from `DIR` into PostgreSQL (idempotent), then exit. |

<details>
<summary><strong>Environment variables</strong></summary>

| Variable | Default | Meaning |
| --- | --- | --- |
| `ANIMDL_DIR` | `~/animdl` | The AnimDL checkout. |
| `ANIMEVIEWER_DATA` | `%LOCALAPPDATA%\AnimeViewer` (else `AnimeViewer/` in the repo) | Data folder: log, local token, gzipped player files, JSON fallback. |
| `SPHERE_LOG_STDOUT` | unset | `1` logs to standard output instead of `server.log`. |
| `ANIMEVIEWER_WATCH_HOST` | `watch.spherein.space` | The host of [watch parties](#watch-party). Empty: none. |
| `ANIMEVIEWER_DIRECT` | `on` | `off` sends every video segment through the server (no direct play). |
| `ANIMEVIEWER_MAX_THREADS` | `512` | Connections handled at once; past that a new one waits 2 s and is closed. |
| `ANIMEVIEWER_LOCAL_TOKEN_FILE` | `<data>/local-token.txt` | The local write token (made on first start, owner-only permissions). |
| `ANIMEVIEWER_NEWSMAP_URL` | unset | Base URL of the AniList proxy service. When unset, `http://127.0.0.1:<PORT>` from that service's `.env` (default port 3000). |
| `ANIMEVIEWER_NEWSMAP_HOST` | `localhost:3000` | `Host` header sent to the AniList proxy service (with `ANIMEVIEWER_NEWSMAP_URL`). |
| `ANIMEVIEWER_NEWSMAP_KEY` | unset | Sent as `X-NewsMap-Cluster` to the AniList proxy service when `ANIMEVIEWER_NEWSMAP_URL` is set (how a container proves who it is). |
| `NEWSMAP_DIR` | a default folder | Folder of the AniList proxy service, whose `.env` gives `PORT`, `PUBLIC_URL` and, as a last resort, `ADMIN_GITHUB_IDS`. |
| `SPHERE_AUTH_PUBLIC_KEY_FILE` | `%LOCALAPPDATA%\sphere-auth\signing.pub` | The gateway's Ed25519 public key (PEM), read again when it changes. |
| `SPHERE_AUTH_DIR` | `../auth-spherein-space` if present | Folder holding the gateway's `sphere.config.json` (`allowedGithubIds`). |
| `DATABASE_POOL_URL` | unset | PostgreSQL URL for runtime queries (a transaction-mode pooler is fine). |
| `DATABASE_URL` | unset | Direct PostgreSQL URL, used for migrations (and for queries when no pool URL is set). |
| `SPHERE_PG_ENV` | a default file beside the repo folder | An env file with `DATABASE_POOL_URL` / `DATABASE_URL`, used when neither is in the environment. |
| `SPHERE_PG` | unset | `off` ignores any database and uses the JSON files. |
| `SPHERE_PG_POOL` | `4` | Largest pool size. |

</details>

### Search by meaning

The search box also finds shows by what they are about, and "More like this" goes on with the shows nearest in meaning
after AniList's recommendations. `server.py --catalogue` fills table `catalog` from the last release of
[anime-offline-database](https://github.com/manami-project/anime-offline-database) (ODbL 1.0: names, tags, pictures),
adds the source manga's synopsis from [MangaDex](https://mangadex.org) where there is one, and makes the vectors
(`sphere_search.py`: static word vectors from [potion-base-8M](https://huggingface.co/minishlab/potion-base-8M), MIT, in
`search_model.bin`, plus BM25) in `search_vectors`, with the model's name and dimension. It needs the PostgreSQL
extension `vector`; without it, or without a database, the site searches AniList by title only, as before. The dataset
ended on 2026-07-04: newer shows are found by title only.

### The AniList service contract

The server calls these routes on the AniList proxy service, with `Host` set as above. Answers that
can be cached are kept briefly here (calendar and search 15 min, show details and seasons 1 h,
lists 1 min).

| Method | Path | Used for |
| --- | --- | --- |
| GET | `/api/anime/schedule` | Calendar (`items`) |
| GET | `/api/anime/search?q=&n=20` | Search (`results`) |
| GET | `/api/anime/media/{id}` | Show details with `related` and `recommended` |
| GET | `/api/anime/season?season=&year=` | Season (`items`) |
| GET | `/api/anime/art?ids=` | Banner, MAL id, prequel banner and trailer per show |
| GET | `/api/anime/watching[?refresh=1]` | Continue watching (`connected`, `entries`) |
| GET | `/api/anime/list[?refresh=1]` | All lists (`connected`, `lists[].entries`) |
| POST | `/api/anime/watched` | `{"mediaId", "episode"}`: move progress up |

## API

<details>
<summary><strong>Routes</strong></summary>

| Method | Path | Who | Purpose |
| --- | --- | --- | --- |
| GET | `/healthz` | open | Always 200: `{"ok":true,"db":bool}`. A database outage is reported, not fatal. |
| GET | `/login[?next=]` | open | Sign-in page pointing at the gateway (`/.sphere/login`); redirects to `next` when already signed in. |
| GET | `/manifest.json`, `/icon.svg`, `/tv.js` | open | Web app manifest, icon, TV script. |
| GET | `/`, `/calendar`, `/search`, `/season`, `/library`, `/watch`, `/show/{id}` | signed in | The single-page app. |
| GET | `/player.html` | signed in | AnimDL's player page, with the site's TV, fullscreen, subtitle and direct-play additions. |
| GET | `/hls.min.js`, `/ass/*` | signed in | The player's scripts and subtitle renderer, from the AnimDL checkout. |
| GET | `/tv.apk` | owner | The Fire TV app (not for guest links). |
| GET | `/m/{source}/{n}[?relay=1]` | signed in | Relayed playlist, key, subtitle or segment. `relay=1` keeps every segment on the relay. |
| GET | `/api/me` | signed in | `login`, `local`, `guest`. |
| GET | `/api/calendar` | signed in | Airing schedule. |
| GET | `/api/find?q=` | signed in | Search AniList (2 to 100 characters). |
| GET | `/api/info?id=` | signed in | One show with related and recommended titles. |
| GET | `/api/season?season=&year=` | signed in | A season's most popular series and films. |
| GET | `/api/art?ids=` | signed in | Wide artwork for up to 30 AniList ids. |
| GET | `/api/lists[?refresh=1]` | owner | All AniList lists (guests: not connected). |
| GET | `/api/watching[?refresh=1]` | owner | Continue watching; `"readonly": true` for a browser on this machine. |
| GET | `/api/match?id=` | signed in | The AnimDL show for an AniList id, plus up to 20 candidates. |
| GET | `/api/episodes?url=` | signed in | Episode numbers for an AnimDL show address. |
| GET | `/api/play?url=&ep=[&dub=1][&prefer=]` | signed in | The episode's first good sources, with local addresses; `prefer` is the name of the one wanted first. `more`: an id for the rest. |
| GET | `/api/play/more?id=` | signed in | The sources found after that answer. |
| POST | `/api/watched` | owner | `{"id": <AniList id>, "ep": <episode>}`: move AniList progress up. |
| GET | `/api/skips?id=&ep=` | signed in | Opening, ending and recap times from AniSkip (empty when it has none or does not answer). |
| GET | `/api/progress[?key=]` | owner | Watch progress of every show or one, and `writable` (guests: empty, not writable). |
| POST | `/api/progress` | owner | `{"events": [...]}`, up to 50: an episode was opened or played to a place, something about the show, the show was removed. Answers with those shows as they are now. (`{"entries": ...}` from pages loaded before December 2026 is merged too.) |
| POST | `/api/pick` | owner | `{"id", "url", "name"}`: use this AnimDL show for an AniList id (`"url": null` goes back to the automatic match). |
| GET | `/api/stats` | owner | Since the start: extractions per provider (ok, none, timeout, error) and relay results per host. |

Errors are `{"error": "..."}`; 429 and 503 carry `Retry-After`. Every answer of this server has
`X-Answered-By: anime`, so the page can tell its 502 and 504 (final) from those of a proxy during a restart. `/api/match`, `/api/episodes`,
`/api/play` and `/api/skips` refuse `HEAD` (405), because they do real work at the source.

</details>

## Access model

The server has no sign-in of its own. The gateway adds a v2 `X-Sphere-Auth` assertion
(`v2.<base64url payload>.<base64url Ed25519 signature>`) to each request of a signed-in visitor,
checked by [`sphere_auth.py`](sphere_auth.py) and pinned to `--hostname`.

| Caller | How it is recognised | What it may do |
| --- | --- | --- |
| **Owner** | A valid assertion naming this host whose `sub` is an allowed GitHub account id | Everything |
| **Guest link** | Same, with `"guest"` in `amr` (guest links carry the owner's `sub`) | Browse and watch within a budget. The owner's AniList reads as not connected; every POST is 403; `/tv.apk` is 403; only AnimDL's default provider. |
| **This machine** | Loopback peer, `Host` is `127.0.0.1:<port>` or `localhost:<port>`, no tunnel or gateway headers, and the browser says `Sec-Fetch-Site: same-origin` or `none` | Look and watch without signing in. POSTs also need the `X-Anime-Token` header with the local token, so a browser tab here is read-only. |

Allowed account ids come from the database (settings key `access`, `{"allowed_ids": [...]}`), else
the gateway's `allowedGithubIds`, else `ADMIN_GITHUB_IDS` in the AniList proxy service's `.env` when
the gateway's config cannot be read. All are re-read when they change; no restart is needed.

Requests whose `Host` is not the public name or this machine's address are refused (403).

**Guest limits** (per visitor, by the address the gateway names in `X-Real-IP` or `CF-Connecting-IP`):

| Limit | Value |
| --- | --- |
| Request budget | 60 at once, refilled at 0.5 per second. Costs: search 3, show 3, season 3, match 4, episodes 2, play 4, art 1. Answers already cached are free. |
| Plays | One at a time, 8 per minute |
| Video passing through the relay at once | 12 per visitor, 48 for all guests |

Over a limit the answer is 429 with `Retry-After`. The owner is never counted.

## Security notes

- **Public addresses only.** The clients that fetch from sources (AnimDL's scraper and the relay)
  use `PublicOnly`, an httpcore network backend that resolves the name, refuses the connection
  unless every address is public, and connects to the numeric address it checked. Loopback, private,
  link-local, multicast and tunnelled IPv6 ranges (6to4, Teredo, NAT64) are refused, and proxy
  settings from the environment are never read. At start the server tries a few local and private
  addresses (including the cloud metadata address) and **refuses to start** if any of them is not
  refused. The client for the AniList proxy service is the only exception.
- **Registered addresses only.** `/m/` serves only addresses a source registered (at most 20,000 per
  source; 60 sources kept, each forgotten after 6 idle hours). Playlists and subtitles are capped at
  8 MB.
- **Relayed bytes are never a page.** They go out with `Content-Security-Policy: sandbox`, and their
  type is sniffed: MPEG-TS and MP4 are labelled as video, anything else that is not audio or video
  becomes `application/octet-stream`.
- **Content Security Policy.** Pages allow scripts only from the site and the page's own inline
  scripts by hash (worked out from the file), so text from AniList or a source can never run. The
  player page only plays the site's own `/m/` addresses, whatever its URL fragment says.
- **Cross-site requests.** A POST must carry no `Origin` or the request's own host. POSTs, `/m/` and
  the routes that do work at the source refuse browsers that report `Sec-Fetch-Site` other than
  `same-origin` or `none`.
- **Request hygiene.** Chunked bodies, duplicate `Content-Length` and bodies on GET/HEAD are refused
  and the connection closed; POST bodies are at most 4 KB of JSON. On Windows the port is taken
  exclusively, so a second copy cannot start on it.
- **Time limits.** A play waits at most 20 s for the one before it (503) and gives up on a source
  after 45 s (504). If the whole process freezes for 10 s, every thread's stack is written to the log.

## Data and storage

With PostgreSQL configured, the data lives in six key-value tables (one row per key, a `jsonb`
value), created at start under an advisory lock:

| Table | Key | Value |
| --- | --- | --- |
| `art` | AniList id | `[checked at, picture URL]` |
| `settings` | `access` | `{"allowed_ids": [...]}` |
| `watch` | `a:<AniList id>` or `u:<AnimDL address>` | The owner's progress in that show as [`watch_state.py`](watch_state.py) keeps it (the newest 300; removals for 90 days). |
| `progress` | the same | The same in the form of before December 2026, written in the same transaction, so that version can be put back and goes on from there. When it wrote last, its changes are taken in on the next read. |
| `media` | source id | The addresses of a source being played (one day, the newest 400). |
| `picks` | AniList id | `{"url", "name", "at"}`: the AnimDL show picked by hand. |

The art cache, access list and picks have a fallback (the art cache works from fresh lookups only;
the access list keeps its last copy; without picks the automatic match is used), and the pages keep
their own copy of the progress, so a database outage never takes the site down. The connection layer, [`sphere_pg.py`](sphere_pg.py),
is shared with other sites; change it in one place and copy it.

Without a database (`SPHERE_PG=off`, or no URL configured), the same data lives in `art.json` and
`access.json` in the data folder (and `watch.json`, `progress.json`, `picks.json`, `media.json`). `--import-legacy <dir>` moves those files into PostgreSQL: rows
changed in the database after the file was written are kept, every document is read back, and the
file is renamed `*.before-postgres.json`. After that, the server refuses to fall back to JSON.

The data folder also holds `server.log`, `local-token.txt` and `static-gz/` (the player's large
scripts gzipped once each).

## Development

```sh
python -m unittest discover -s tests -v
```

The tests use throwaway stand-ins for the data folder, the gateway's key and config, and the
AniList proxy service, and touch no network and no database. Run them before a deploy: they cover
who gets in, what a guest may do, what may be fetched, and the limits.

More, each run by hand:

```sh
<python with playwright> tests/browser/run.py -v       # the real page, player and server against a recorded source page and fake CDNs
<python with playwright> tests/browser/party.py -v     # watch parties: the owner here and on west, guests, a stand-in gateway (WEST_REPO)
<python with playwright> tests/browser/measure.py      # how long from pressing an episode to the picture
SPHERE_TEST_DATABASE_URL=<throwaway db> python tests/progress_db.py    # progress and stored sources in PostgreSQL
SPHERE_TEST_DATABASE_URL=<throwaway db> python tests/errors_db.py
```

The rules for progress are the examples in [`tests/progress-vectors.json`](tests/progress-vectors.json); change a rule
there first.

### Dependencies

[`requirements.in`](requirements.in) lists the direct dependencies (including AnimDL's own imports);
[`requirements.txt`](requirements.txt) is generated from it with every package pinned by hash:

```sh
pip-compile --generate-hashes --allow-unsafe --strip-extras --output-file requirements.txt requirements.in
pip-audit -r requirements.txt --require-hashes --disable-pip       # known vulnerabilities
```

Run `pip-compile` (pip-tools) under Python 3.13.

### Shared files

`watch_state.py`, `tests/test_watch_state.py` and `tests/progress-vectors.json` are the same files in west.
`sphere_auth.py`, `sphere_kit.py` and `web/tv.js` are generated from the gateway repository's
`clients/` folder and checked against it there; change them in that repository, not here.
[`.gitattributes`](.gitattributes) keeps every file byte for byte (`-text`) for that check and so
shell scripts keep LF line ends.

Contributions are welcome as issues or pull requests.

## Deployment

### Container image

The [`Dockerfile`](Dockerfile) builds on `python:3.13-slim` (pinned by digest), installs
`requirements.txt` with `--require-hashes`, and runs as uid 10001 on port 8796. AnimDL is not
installed from PyPI: copy the AnimDL checkout's `animdl/` package folder into the build context as
`animdl-src/` first.

```sh
cp -r ~/animdl/animdl animdl-src
docker build -t anime-viewer .
docker run --rm -p 8796:8796 \
  -e DATABASE_URL='postgresql://...' \
  -e SPHERE_AUTH_PUBLIC_KEY_FILE=/keys/signing.pub \
  -e SPHERE_AUTH_DIR=/config \
  -e ANIMEVIEWER_NEWSMAP_URL=http://anilist-proxy:3001 \
  -v /srv/keys:/keys:ro -v /srv/gateway-config:/config:ro -v anime-data:/data \
  anime-viewer
```

The image sets `SPHERE_LOG_STDOUT=1`, `ANIMEVIEWER_BIND=0.0.0.0`, `ANIMEVIEWER_DATA=/data` and
`ANIMDL_DIR=/opt/animdl`, and ships the prebuilt Fire TV app for `/tv.apk`.

### Kubernetes

- Run **one replica**: the registry of sources an episode's player may fetch is kept in the process,
  so a second pod would not know the first one's `/m/` addresses.
- Probe `GET /healthz` (always 200 while the process answers; `db` reports the database).
- In a pod, only the pod's own loopback is "this machine": a `kubectl port-forward` lands there, the
  gateway and other pods never do.
- A NetworkPolicy that allows only DNS, PostgreSQL, the AniList proxy service and the public internet
  is a good fit, since the server needs nothing else.

## Fire TV app

[`firetv/`](firetv) holds a small Android TV / Fire TV app (package `space.spherein.anime.tv`,
version 1.1, Android 5.1+) that shows the site in a full-screen WebView. The site's own `tv.js`
does the TV work; the wrapper only:

- gives the page the whole screen, with no browser bars or pointer,
- adds `SphereTV/1.0` to the user agent so the page switches to TV mode,
- passes the remote's Back, Menu (reload) and media buttons (play, pause, fast-forward, rewind) to
  the page,
- loads only the site, the gateway's sign-in, and GitHub's sign-in pages; anything else is ignored,
- shows an offline page when the site cannot be reached.

`allowBackup` is off, so the sign-in cookie never leaves the device in an ADB backup. The site
address is set in `MainActivity.java` (`HOME` and `allowed()`).

**Build** with the Android SDK tools alone, no Gradle (build-tools 34.0.0, platform `android-34`,
a JDK):

```sh
sh firetv/build.sh      # ANDROID_SDK_ROOT, JAVA_HOME and ANIMETV_KS_PASS_FILE override the defaults
```

The first build creates `firetv/sign.keystore` with a random password, kept outside the project in
the file named by `ANIMETV_KS_PASS_FILE`.

> [!IMPORTANT]
> `firetv/sign.keystore` is not in the repository and must never be (it is in `.gitignore`). An
> update installs over the old app only when it is signed with the same key.

**Install** over Wi-Fi from Windows (turn on ADB debugging under Developer options first):

```bat
firetv\install.cmd 192.168.1.50        rem install, then turn ADB debugging off again
firetv\install.cmd 192.168.1.50 keep   rem install, leave ADB debugging on
```

The owner can also download the current build from the site at `/tv.apk`.

## Project layout

```text
.
├── server.py             the whole server: sign-in check, AniList calls, AnimDL, relay, limits
├── watch_party.py        the rules of a watch party
├── sphere_auth.py        gateway assertion verifier (generated, do not edit here)
├── sphere_kit.py         shared helpers: atomic writes, health body (generated)
├── sphere_pg.py          PostgreSQL key-value store with JSON fallback (shared with other sites)
├── requirements.in       direct dependencies
├── requirements.txt      generated, hash-pinned
├── Dockerfile            container image (needs animdl-src/ in the build context)
├── web/
│   ├── index.html        the single-page app (home, calendar, season, search, my list, player)
│   ├── watch.html        the page of a watch party's guests
│   ├── party.js          the owner's side of it (same file in west)
│   ├── tv.js             TV mode and remote navigation (generated)
│   ├── manifest.json     web app manifest
│   └── icon.svg          icon
├── firetv/
│   ├── AndroidManifest.xml, res/, src/   the Fire TV wrapper app
│   ├── build.sh          build and sign without Gradle
│   ├── install.cmd       install over ADB, then turn ADB off
│   └── AnimeTV.apk       prebuilt app, served at /tv.apk
└── tests/                unit tests (no network or database) and browser tests
```

## Troubleshooting

**"AniList could not be reached" or "AniList is not connected".** The AniList proxy service is down
or has no AniList account signed in. Cached answers are served while it restarts.

**"Another episode is still being fetched."** A provider with a sub/dub switch handles one play at a
time; a second play waits up to 20 s, then gets 503. Try again a moment later.

**"The source took too long to answer."** The source did not answer within 75 s. Try another source
or episode.

**The server will not start: "httpx/httpcore changed".** The start-up check found that the fetching
client could reach a local address, which means a library update changed what `PublicOnly` relies
on. Pin the previous versions in `requirements.txt` until it is fixed.

**A browser tab on this machine cannot mark episodes watched.** That is by design: local writes need
the `X-Anime-Token` header, which a browser does not send. The page is told it is read-only.

**Video starts but stalls on a direct-play source.** The player falls back to the relay on its own;
`ANIMEVIEWER_DIRECT=off` turns direct play off altogether.

## Credits

- [AnimDL](https://github.com/justfoolingaround/animdl) by justfoolingaround, used through the fork
  at [jacob-dash/animdl](https://github.com/jacob-dash/animdl)
- [hls.js](https://github.com/video-dev/hls.js) and
  [SubtitlesOctopus](https://github.com/libass/JavascriptSubtitlesOctopus) (libass in WebAssembly),
  shipped with AnimDL's player
- [AniList](https://anilist.co/) for the catalogue and lists, [Kitsu](https://kitsu.io/) for banners
- [httpx](https://www.python-httpx.org/), [psycopg](https://www.psycopg.org/) and
  [cryptography](https://cryptography.io/)
