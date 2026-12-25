# AnimeViewer (anime.spherein.space)

A private anime player for phones, desktops and TVs: AniList (through NewsMap's `/api/anime/*` routes, the only
AniList client) for the catalogue, a local AnimDL checkout (`../animdl`) for the streams, relayed through
`server.py` (standard library HTTP server plus httpx). `web/` is the page, `firetv/` the Fire TV app. Port 8796.
Served from k3s (Deployment, 1 replica: the stream registry is per process) behind the spherein.space gateway;
data in PostgreSQL (database `anime`). Machine-specific facts are in the owner's private notes (SPHERE.md).

## Tests

- Run with the server's own interpreter, the animdl checkout's venv (Python 3.13), from this folder:
  `../animdl/.venv/Scripts/python.exe -m unittest discover -s tests` (107 tests, about 15 s).
- They need no network and no database: `tests/test_server.py` sets `SPHERE_PG=off`, a throwaway data folder,
  key, owner list and a NewsMap stand-in before importing `server.py`. Keep it that way for new tests.
- Browser tests (`tests/browser/run.py`: real page, player and server, recorded source page, fake CDNs; needs Playwright and
  ffmpeg, `ANIMDL_DIR` for an animdl checkout under test): run them after any change to playing, progress or the player.
  `tests/browser/party.py` does the same for watch parties (with the west checkout in `WEST_REPO`): run it after a change to
  `watch_party.py`, `web/party.js`, `web/watch.html` or a player. `BROWSER_CHANNEL=msedge` where Playwright's browser has no H.264.
  `tests/browser/measure.py` measures press to picture. `tests/progress_db.py` needs a throwaway PostgreSQL.
- The pre-push hook (`.githooks/pre-push`) runs the same suite: `sh .githooks/pre-push`. Enable once per clone:
  `git config privacy-guard.localhooks .githooks`. `SPHERE_CHECKS=off git push` skips it.
- Never start a copy on 8796 or against the live database.

## Deploy and roll back (pointers only)

- Deploy: `scripts/apply-anime.sh` in the k8s kit (`sphere-server/k8s`), run inside the cluster's WSL distro.
  Re-run it after changing the owner ids (ConfigMap `anime-owners`).
- Roll back to the Windows copy: `scripts/cutover-anime.ps1 -Rollback` in the same kit (it moves the parked on-flag
  back).
- `/healthz` is always 200 with `{"ok", "db", "build"}`: a database outage must not fail the probe.
- Unhandled errors, and requests that failed for another reason than the network (answered 502), are recorded in the
  table `sphere_errors` (`ERRORS` in `server.py`; a new `/api` path goes in `ERROR_ROUTES`). Test: `SPHERE_TEST_DATABASE_URL=<throwaway db> python tests/errors_db.py`.

## Never

- Never edit `sphere_auth.py`, `sphere_errors.py`, `sphere_kit.py` or `web/tv.js`: they are generated from the gateway repo's
  `clients/` and checked for drift. Change them there and sync. `.gitattributes` keeps every file byte for byte.
- `sphere_pg.py` is the same file in manga, west and anime: change one, copy it to the other two.
- `sphere_search.py` and `search_model.bin` (search by meaning) are the same files in manga and anime: change one, copy
  it to the other. Its tables need the database extension `vector`; the site must keep working without it, so they are
  never part of the migrations. Changing the model or how texts are made means a new `MODEL` name, then a
  `server.py --catalogue` run.
- `watch_state.py`, `tests/test_watch_state.py` and `tests/progress-vectors.json` (the rules for progress) are the same files
  as in west: change one, copy it. A page sends events with their age, never its copy of the state. The table `progress`
  is still written for the version before December 2026 (see `WatchStore`); stop that only when nobody wants to go back.
- Watch party (README): the watch host is PUBLIC. Everything not named in `Handler.watch_route` stays 404 there; a guest reaches only the
  media of the source being played. `web/party.js` is the same file in west: change one, copy it.
- The player page is animdl's `players/librewolf-player.html`: the page calls its `loadMedia`/`unloadMedia` and listens to
  `mediaload`/`mediafail`. Deploy both repos together (animdl first in time: the old site works with the new player).
- AniList's terms forbid collecting its data: the search catalogue comes from anime-offline-database and MangaDex only.
- Packages: edit `requirements.in`, then `pip-compile --generate-hashes`; the image installs `requirements.txt`
  with `--require-hashes`, and the animdl venv must get the same set.
- Every outgoing fetch goes through `PublicOnly` (no private, loopback, link-local or tunnelled addresses); NewsMap
  is the only exception. Don't add a client that bypasses it.
- Loopback POSTs need the `X-Anime-Token` local token; a tab on localhost is read-only. Cross-site requests are
  refused on POSTs, the side-effect GETs and `/m/`.
- Guests (amr `guest`): default provider only, a token budget and relay caps (429 + Retry-After), plays limited per
  visitor. Check `amr` on every new route.
- Blank-page check: inline scripts are allowed by CSP hash, computed the way browsers do (CRLF turned into LF).
  Never hash raw bytes. Keep `'report-sample'` and `report-uri /csp-report`.
- No own AniList token and no second login: AniList through NewsMap, identity only from the gateway's v2
  assertion (`expectHost` pinned).
- No personal data, machine paths, secret locations or the Fire TV signing key in the repo (a privacy guard checks
  every commit).

## Bugs and regressions
- Before fixing a bug, write a test that fails because of it, then fix it and watch the test pass. Keep the test.
- For a production incident, reproduce it locally from the live state (a copy of the data, never the live store) before changing code, and call it fixed only when that same reproduction is clean.
