"""Tests of the server's own rules: who gets in, what a guest may do, what may be fetched, and the limits.

Nothing here touches the live site, PostgreSQL, AniList or a source: the data folder, the gateway's key and
owner list, and NewsMap are throwaway stand-ins made below, before server.py is imported.

    <python> -m unittest discover -s tests -v        (from the project folder, with the server's Python)
"""
import base64
import http.client
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="animeviewer-test-"))
OWNER, STRANGER = "4242", "777"
HOST = "anime.test"


class NewsMapStub(BaseHTTPRequestHandler):
    """NewsMap's /api/anime routes, as far as the server uses them."""
    calls = []

    def log_message(self, *_):
        pass

    def answer(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        NewsMapStub.calls.append(self.path)
        if self.path.startswith("/api/anime/search"):
            return self.answer({"results": [{"id": 1, "title": "Show"}, {"id": 2, "title": "Adult", "adult": True}]})
        if self.path.startswith("/api/anime/media/"):
            return self.answer({"id": 1, "mal": 99, "title": "Show", "romaji": "Shou", "related": [], "recommended": []})
        if self.path.startswith("/api/anime/watching"):
            return self.answer({"connected": True, "entries": [{"id": 1, "title": "Show", "progress": 3}]})
        if self.path.startswith("/api/anime/slow"):
            time.sleep(0.3)
            return self.answer({"error": "down"}, 500)
        return self.answer({"error": "not found"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        NewsMapStub.calls.append((self.path, json.loads(self.rfile.read(length) or b"{}")))
        return self.answer({"progress": 4, "status": "CURRENT", "changed": True})


def start(server):
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


newsmap = start(ThreadingHTTPServer(("127.0.0.1", 0), NewsMapStub))
KEY = Ed25519PrivateKey.generate()
(TMP / "signing.pub").write_bytes(KEY.public_key().public_bytes(
    serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
(TMP / "auth").mkdir()
(TMP / "auth" / "sphere.config.json").write_text(json.dumps({"allowedGithubIds": [int(OWNER)]}), "utf-8")
(TMP / "animdl").mkdir()
(TMP / "data").mkdir()
os.environ.update({
    "SPHERE_PG": "off", "SPHERE_LOG_STDOUT": "1", "ANIMEVIEWER_DATA": str(TMP / "data"), "ANIMDL_DIR": str(TMP / "animdl"),
    "SPHERE_AUTH_PUBLIC_KEY_FILE": str(TMP / "signing.pub"), "SPHERE_AUTH_DIR": str(TMP / "auth"),
    "NEWSMAP_DIR": str(TMP / "nowhere"), "ANIMEVIEWER_NEWSMAP_URL": f"http://127.0.0.1:{newsmap.server_port}",
})
for name in ("DATABASE_URL", "DATABASE_POOL_URL", "SPHERE_PG_ENV", "ANIMEVIEWER_LOCAL_TOKEN_FILE", "ANIMEVIEWER_DIRECT"):
    os.environ.pop(name, None)
sys.path.insert(0, str(ROOT))
import server  # noqa: E402

server.log = lambda *parts: None


def b64(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def assertion(sub=OWNER, amr=("hwk",), host=HOST, age=0, life=60):
    now = int(time.time()) - age
    payload = b64(json.dumps({"sub": sub, "login": "owner", "host": host, "amr": list(amr), "iat": now, "exp": now + life}).encode())
    return f"v2.{payload}.{b64(KEY.sign(('v2.' + payload).encode()))}"


class FakeSearch:
    """The catalogue with three shows in it."""
    shows = {5: {"title": "Five"}, 6: {"title": "Six", "adult": True}, 7: {"title": "Seven"}, 1: {"title": "Show"}}

    def by_text(self, query, limit=20):
        return [(i, 1.0) for i in self.shows]

    def like(self, item_id, limit=20):
        return [i for i in self.shows if i != item_id]

    def cards(self, ids):
        return {i: self.shows[i] for i in ids if i in self.shows}


class Meaning(unittest.TestCase):
    """Search by meaning and "More like this", with NewsMap and the catalogue replaced."""

    def setUp(self):
        self.kept, server.SEARCH = server.SEARCH, FakeSearch()
        server.cache.data.clear()

    def tearDown(self):
        server.SEARCH = self.kept
        server.cache.data.clear()

    def test_name_first_then_meaning_and_no_adult_title(self):
        self.assertEqual([m["id"] for m in server.find("show")], [1, 5, 7])

    def test_a_description_puts_meaning_first(self):
        self.assertEqual([m["id"] for m in server.find("five friends on a boat")], [5, 1, 7])

    def test_more_like_this(self):
        self.assertEqual([m["id"] for m in server.info(1)["recommended"]], [5, 7])

    def test_more_like_this_has_one_show_of_a_series(self):
        server.SEARCH.shows = {5: {"title": "Five Movie 02: Blue"}, 6: {"title": "Five"}, 7: {"title": "Show 2nd Season"}, 8: {"title": "Eight"}}
        self.assertEqual([m["id"] for m in server.info(1)["recommended"]], [5, 8])

    def test_as_before_without_a_catalogue(self):
        server.SEARCH = self.kept   # no database in the tests
        self.assertEqual([m["id"] for m in server.find("five friends on a boat")], [1])
        self.assertEqual(server.info(1)["recommended"], [])

    def test_a_catalogue_row(self):
        entry = {"sources": ["https://anidb.net/anime/1", "https://anilist.co/anime/77"], "title": "Tabi 2nd Season", "type": "TV",
                 "episodes": 12, "animeSeason": {"season": "FALL", "year": 2018}, "picture": "https://p.example/a.jpg",
                 "thumbnail": "javascript:x", "score": {"arithmeticMean": 7.34}, "synonyms": ["\u65c5", "Journey Two"],
                 "tags": ["drama", "travel", "japan", "camping"]}
        got = server.catalogue_item(entry, {"tabi": "A long walk."}, 3)
        self.assertEqual((got["id"], got["titles"], got["tags"], got["body"]),
                         (77, ["Tabi 2nd Season", "Journey Two"], ["drama", "travel", "camping"], "A long walk."))
        self.assertEqual(got["extra"], {"title": "Tabi 2nd Season", "format": "TV", "season": "Fall 2018", "episodes": 12, "score": 73,
                                        "cover": "", "coverLarge": "https://p.example/a.jpg"})
        self.assertIsNone(server.catalogue_item(entry, {}))   # few sites know it and there is no synopsis
        self.assertIsNone(server.catalogue_item({**entry, "tags": [*entry["tags"], "hentai"]}, {"tabi": "x"}))
        self.assertIsNone(server.catalogue_item({**entry, "sources": ["https://anidb.net/anime/1"]}, {"tabi": "x"}))


class Site(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        s = server.Server(("127.0.0.1", 0), server.Handler)
        s.trust_loopback, s.hostname = False, HOST
        s.hosts = {HOST, f"127.0.0.1:{s.server_port}", f"localhost:{s.server_port}"}
        s.gate, s.local_token = server.Gate(), server.local_token()
        cls.site = start(s)
        deadline = time.time() + 5
        while OWNER not in s.gate.allowed_ids() and time.time() < deadline:
            time.sleep(0.05)

    @classmethod
    def tearDownClass(cls):
        cls.site.shutdown()

    def setUp(self):
        server.cache.data.clear()
        server.guest_budget.seen.clear()
        server.progress_kv.data.clear()
        server.watch.files.data.clear()
        server.picks_kv.data.clear()
        server.media_kv.data.clear()
        NewsMapStub.calls.clear()

    def ask(self, path, method="GET", headers=None, body=None, who=None, host=HOST):
        """(status, headers, parsed JSON or bytes) for one request; who: "owner", "guest" or an assertion."""
        h = {"Host": host, **(headers or {})}
        if who:
            h["X-Sphere-Auth"] = {"owner": assertion(), "guest": assertion(amr=("guest",))}.get(who, who)
        if body is not None:
            body = json.dumps(body).encode()
            h.setdefault("Content-Type", "application/json")
        c = http.client.HTTPConnection("127.0.0.1", self.site.server_port, timeout=10)
        try:
            c.request(method, path, body=body, headers=h)
            r = c.getresponse()
            raw = r.read()
        finally:
            c.close()
        try:
            data = json.loads(raw)
        except ValueError:
            data = raw
        return r.status, dict(r.getheaders()), data

    def local(self, path, **kw):
        headers = {"Sec-Fetch-Site": "none", **kw.pop("headers", {})}
        return self.ask(path, host=f"127.0.0.1:{self.site.server_port}", headers=headers, **kw)

    # ---- who gets in ----
    def test_health_is_open_and_does_not_hang_on_the_database(self):
        status, _, data = self.ask("/healthz")
        self.assertEqual(status, 200)
        self.assertIs(data["ok"], True)
        self.assertIn("db", data)
        self.assertEqual(set(data["build"]), {"commit", "dirty", "built_at", "source"})

    def test_every_stylesheet_the_page_links_is_served(self):
        # The page links its shared stylesheets: each must be a route, asked again on every load (no stale copy).
        links = re.findall(r'<link rel="stylesheet" href="([^"]+)">', (ROOT / "web" / "index.html").read_text("utf-8"))
        self.assertEqual(links, ["/sphere-ui.css", "/sphere-media.css"])
        for path in links:
            status, headers, body = self.ask(path, who="guest")
            self.assertEqual(status, 200, path)
            self.assertTrue(headers["Content-Type"].startswith("text/css"), path)
            self.assertEqual(headers["Cache-Control"], "no-cache", path)
            self.assertEqual(body, (ROOT / "web" / path.lstrip("/")).read_bytes(), path)

    def test_unknown_host_is_refused(self):
        self.assertEqual(self.ask("/healthz", host="evil.example")[0], 403)
        self.assertEqual(self.ask("/api/me", host="evil.example", who="owner")[0], 403)

    def test_no_assertion_is_401_and_pages_go_to_login(self):
        self.assertEqual(self.ask("/api/me")[0], 401)
        status, headers, _ = self.ask("/show/5", headers={"Accept": "text/html"})
        self.assertEqual((status, headers["Location"]), (303, "/login?next=%2Fshow%2F5"))

    def test_owner_assertion_gets_in(self):
        status, _, data = self.ask("/api/me", who="owner")
        self.assertEqual((status, data["guest"], data["local"]), (200, False, False))

    def test_bad_assertions_are_refused(self):
        other = Ed25519PrivateKey.generate()
        payload = assertion().split(".")[1]
        forged = f"v2.{payload}.{b64(other.sign(('v2.' + payload).encode()))}"
        for name, token in {
            "another site's": assertion(host="west.test"), "expired": assertion(age=600),
            "too long-lived": assertion(life=3600), "not an allowed account": assertion(sub=STRANGER),
            "forged": forged, "v1": "v1.abc.def", "no amr": assertion(amr=())[:-2] + "xx",
        }.items():
            with self.subTest(name):
                self.assertEqual(self.ask("/api/me", who=token)[0], 401)

    def test_loopback_host_through_the_gateway_is_not_this_pc(self):
        # the tunnel's and the gateway's headers never come from a browser on this PC
        for header in ("Cf-Connecting-IP", "X-Forwarded-For", "X-Sphere-Auth"):
            with self.subTest(header):
                self.assertEqual(self.local("/api/me", headers={header: "1.2.3.4"})[0], 401)
        self.assertEqual(self.local("/api/me", headers={"Sec-Fetch-Site": "cross-site"})[0], 401)
        self.assertEqual(self.ask("/api/me", host=f"127.0.0.1:{self.site.server_port}")[0], 401)   # a program, no Sec-Fetch-Site

    # ---- this PC ----
    def test_this_pc_can_look_but_needs_the_token_to_write(self):
        status, _, data = self.local("/api/watching")
        self.assertEqual((status, data["connected"], data["readonly"]), (200, True, True))
        self.assertEqual(self.local("/api/watched", method="POST", body={"id": 1, "ep": 4})[0], 403)
        self.assertEqual(self.local("/api/watched", method="POST", body={"id": 1, "ep": 4},
                                    headers={"X-Anime-Token": "0" * 64})[0], 403)
        self.assertFalse([c for c in NewsMapStub.calls if isinstance(c, tuple)])
        status, _, data = self.local("/api/watched", method="POST", body={"id": 1, "ep": 4},
                                     headers={"X-Anime-Token": self.site.local_token})
        self.assertEqual((status, data["changed"]), (200, True))
        self.assertEqual(NewsMapStub.calls[-1], ("/api/anime/watched", {"mediaId": 1, "episode": 4}))

    # ---- guests ----
    def test_guest_reads_but_never_writes_or_sees_the_owner(self):
        status, _, data = self.ask("/api/me", who="guest")
        self.assertEqual((status, data["guest"], data["login"]), (200, True, "guest"))
        self.assertEqual(self.ask("/api/watching", who="guest")[2], {"connected": False, "entries": []})
        self.assertFalse(self.ask("/api/lists", who="guest")[2]["connected"])
        self.assertEqual(self.ask("/api/watched", method="POST", body={"id": 1, "ep": 4}, who="guest")[0], 403)
        self.assertEqual(self.ask("/tv.apk", who="guest")[0], 403)
        self.assertFalse(NewsMapStub.calls)

    def test_guest_budget_runs_out_and_cached_answers_are_free(self):
        headers = {"X-Real-IP": "203.0.113.9"}
        for n in range(20):   # 20 searches at 3 each: the whole burst
            self.assertEqual(self.ask(f"/api/find?q=show{n}", who="guest", headers=headers)[0], 200, n)
        status, got, data = self.ask("/api/find?q=one-more", who="guest", headers=headers)
        self.assertEqual(status, 429)
        self.assertIn("Retry-After", got)
        self.assertIn("guest link", data["error"])
        self.assertEqual(self.ask("/api/find?q=show3", who="guest", headers=headers)[0], 200)        # already here
        self.assertEqual(self.ask("/api/find?q=fresh", who="guest", headers={"X-Real-IP": "203.0.113.10"})[0], 200)
        self.assertEqual(self.ask("/api/find?q=one-more", who="owner", headers=headers)[0], 200)     # the owner is not counted

    def test_budget_refills(self):
        b = server.Budget(4, 100)
        b.take("a", 4)
        with self.assertRaises(server.Problem):
            b.take("a", 4)
        time.sleep(0.06)
        b.take("a", 4)

    def test_guest_relay_caps(self):
        server.relays.clear()
        self.assertTrue(all(server.relay_start("a") for _ in range(server.GUEST_RELAYS)))
        self.assertFalse(server.relay_start("a"))
        self.assertTrue(server.relay_start("b"))
        server.relay_end("a")
        self.assertTrue(server.relay_start("a"))
        server.relays.clear()
        for n in range(server.GUEST_RELAYS_ALL):
            self.assertTrue(server.relay_start(f"v{n}"))
        self.assertFalse(server.relay_start("one more"))
        server.relays.clear()

    # ---- other sites' pages ----
    def test_posts_and_working_gets_from_other_sites_are_refused(self):
        post = dict(method="POST", body={"id": 1, "ep": 4}, who="owner")
        self.assertEqual(self.ask("/api/watched", headers={"Origin": "https://evil.example"}, **post)[0], 403)
        self.assertEqual(self.ask("/api/watched", headers={"Origin": "null"}, **post)[0], 403)
        for site in ("cross-site", "same-site"):
            with self.subTest(site):
                self.assertEqual(self.ask("/api/watched", headers={"Sec-Fetch-Site": site}, **post)[0], 403)
                for path in ("/api/match?id=1", "/api/episodes?url=x", "/api/play?url=x&ep=1", "/m/abc/0"):
                    self.assertEqual(self.ask(path, who="owner", headers={"Sec-Fetch-Site": site})[0], 403, path)
        self.assertFalse([c for c in NewsMapStub.calls if isinstance(c, tuple)])
        self.assertEqual(self.ask("/api/watched", headers={"Origin": f"https://{HOST}", "Sec-Fetch-Site": "same-origin"}, **post)[0], 200)

    def test_head_does_no_work_at_a_source(self):
        self.assertEqual(self.ask("/api/play?url=https://x.example/watch/a&ep=1", method="HEAD", who="owner")[0], 405)

    # ---- input ----
    def test_numbers_must_be_plain_digits(self):
        for path in ("/api/info?id=%C2%B2", "/api/match?id=%C2%B2", "/api/info?id=", "/api/info?id=1e3",
                     "/api/season?season=FALL&year=%C2%B2%C2%B2%C2%B2%C2%B2"):
            with self.subTest(path):
                self.assertEqual(self.ask(path, who="owner")[0], 400)
        self.assertEqual(self.ask("/m/nope/%C2%B2", who="owner")[0], 404)
        self.assertEqual(self.ask("/api/art?ids=%C2%B2,x", who="owner")[2], {})
        self.assertTrue(server.digits("123"))
        self.assertFalse(server.digits("²"))
        self.assertFalse(server.digits("1" * 13))

    def test_show_address_is_checked_before_anything_is_loaded(self):
        for url in ("", "ftp://x/watch/a", "https://x.example/watch/a?%0A2026-01-01%20fake%20log%20line", "x" * 401):
            with self.subTest(url):
                self.assertEqual(self.ask("/api/episodes?url=" + url, who="owner")[0], 400)
        self.assertIsNone(server._animdl)   # AnimDL was never needed to say no

    def test_safe_next(self):
        self.assertEqual(server.safe_next("/show/5?ep=2"), "/show/5?ep=2")
        for bad in ("//evil.example", "https://evil.example", "/\\evil.example", "/a\r\nSet-Cookie: x=1", "", None, "/" + "a" * 600):
            with self.subTest(bad):
                self.assertEqual(server.safe_next(bad), "/")

    def test_quality_is_a_number_or_nothing(self):
        self.assertEqual([server.quality(v) for v in (720, "1080", 480.0, None, "<img src=x>", -5, 10 ** 9, [1])],
                         [720, 1080, 480, None, None, None, None, None])

    # ---- what may be fetched ----
    def test_public_addresses_only(self):
        for ip in ("127.0.0.1", "10.77.0.1", "10.42.0.5", "192.168.1.20", "169.254.169.254", "100.64.0.1", "0.0.0.0",
                   "::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1", "fe80::1", "fd00::1", "224.0.0.1", "ff02::1",
                   "2002:7f00:1::1", "2001:0:4136:e378:8000:63bf:3fff:fdd2", "64:ff9b::7f00:1", "not an address"):
            with self.subTest(ip):
                self.assertFalse(server.public_ip(ip))
        for ip in ("1.1.1.1", "8.8.8.8", "2606:4700:4700::1111"):
            with self.subTest(ip):
                self.assertTrue(server.public_ip(ip))

    def test_fetching_clients_refuse_this_pc_and_the_home_network(self):
        for client in (server.scrape, server.relay, server.aniskip):
            for url in (f"http://127.0.0.1:{newsmap.server_port}/api/anime/watching", "http://localhost:3001/",
                        "http://10.77.0.1:3001/", "http://192.168.4.1/", "http://[::1]:3001/"):
                with self.subTest(url):
                    with self.assertRaises(server.httpx.ConnectError) as caught:
                        client.get(url, timeout=3)
                    self.assertIn("not a public internet address", str(caught.exception))
        self.assertFalse([c for c in NewsMapStub.calls if "watching" in str(c)])

    def test_proxy_settings_are_not_read(self):
        self.assertFalse(server.scrape.trust_env or server.relay.trust_env or server.web.trust_env)

    # ---- playlists ----
    def test_playlist_addresses_become_local(self):
        old = server.serves_openly
        server.serves_openly = lambda url: False
        try:
            m = server.Media({"stream_url": "https://cdn.example/a/master.m3u8", "headers": {"Referer": "https://site.example/"}})
            body = "\n".join(["#EXTM3U", '#EXT-X-KEY:METHOD=AES-128,URI="key.bin"',
                              '#EXT-X-KEY:METHOD=AES-128,URI="data:text/plain;base64,AAAA"',
                              '#EXT-X-SESSION-KEY:METHOD=SAMPLE-AES,URI="skd://drm"', "#EXTINF:4,", "seg1.ts",
                              "#EXTINF:4,", "https://other.example/seg2.ts"])
            out = m.playlist(body, "https://cdn.example/a/index.m3u8").decode().splitlines()
        finally:
            server.serves_openly = old
        key = lambda url: f"/m/{m.id}/{server.Media.key(url)}"  # noqa: E731
        self.assertEqual(out[1], f'#EXT-X-KEY:METHOD=AES-128,URI="{key("https://cdn.example/a/key.bin")}"')
        self.assertEqual(out[2], '#EXT-X-KEY:METHOD=AES-128,URI="data:text/plain;base64,AAAA"')   # left for the player
        self.assertEqual(out[3], '#EXT-X-SESSION-KEY:METHOD=SAMPLE-AES,URI="skd://drm"')
        self.assertEqual((out[5], out[7]), (key("https://cdn.example/a/seg1.ts"), key("https://other.example/seg2.ts")))
        self.assertEqual(list(m.urls.values()), ["https://cdn.example/a/key.bin", "https://cdn.example/a/seg1.ts", "https://other.example/seg2.ts"])

    def test_one_source_cannot_register_without_end(self):
        m = server.Media({"stream_url": "https://cdn.example/a.m3u8"})
        old, server.MEDIA_URLS = server.MEDIA_URLS, 3
        try:
            for n in range(3):
                m.register(f"https://cdn.example/{n}.ts")
            m.register("https://cdn.example/0.ts")   # one it has: fine
            with self.assertRaises(ValueError):
                m.register("https://cdn.example/3.ts")
        finally:
            server.MEDIA_URLS = old
        with self.assertRaises(ValueError):
            m.register("file:///etc/passwd")

    def test_relayed_bytes_are_never_a_page(self):
        self.assertEqual(server.sniff(b"<html><script>alert(1)</script>", "text/html"), "application/octet-stream")
        self.assertEqual(server.sniff(b"<svg onload=alert(1)>", "image/svg+xml"), "application/octet-stream")
        self.assertEqual(server.sniff(b"\x00\x00\x00\x18ftypmp42", "image/png"), "video/mp4")

    # ---- the cache ----
    def test_one_failure_answers_everyone_who_waited(self):
        cache, made, errors = server.TTLCache(), [], []

        def make():
            made.append(1)
            time.sleep(0.3)
            raise server.Problem(503, "down")

        def ask():
            try:
                cache.get("k", 60, make)
            except server.Problem as e:
                errors.append(e.status)

        threads = [threading.Thread(target=ask) for _ in range(6)]
        began = time.time()
        for t in threads:
            t.start()
            time.sleep(0.01)
        for t in threads:
            t.join()
        self.assertEqual((len(made), errors), (1, [503] * 6))
        self.assertLess(time.time() - began, 1.0)   # not six failures one after another
        self.assertEqual(cache.get("k", 60, lambda: "back"), "back")
        self.assertFalse(cache.pending)

    def test_one_answer_is_made_once(self):
        cache, made = server.TTLCache(), []

        def make():
            made.append(1)
            time.sleep(0.1)
            return "v"

        got = []
        threads = [threading.Thread(target=lambda: got.append(cache.get("k", 60, make))) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((len(made), got), (1, ["v"] * 5))

    # ---- plays ----
    def test_a_stuck_source_does_not_hold_every_play(self):
        class Provider:   # a provider with AnimDL's sub/dub switch whose site never answers
            SUPERANIME_TYPE_OF = "sub"
            release = threading.Event()

            @staticmethod
            def fetcher(session, url, check, pattern):
                Provider.release.wait(5)
                return iter(())

        saved = server.provider_for, server.PLAY_DEADLINE, server.PLAY_LOCK_WAIT
        server.provider_for = lambda url, guest=False: (None, Provider, "test")
        server.PLAY_DEADLINE, server.PLAY_LOCK_WAIT = 0.4, 0.2
        try:
            began = time.time()
            with self.assertRaises(server.Problem) as first:
                server.streams("https://x.example/watch/a", 1, False)
            with self.assertRaises(server.Problem) as second:   # the first is still holding the switch
                server.streams("https://x.example/watch/a", 2, False)
            self.assertEqual((first.exception.status, second.exception.status), (504, 503))
            self.assertLess(time.time() - began, 2)
            Provider.release.set()
            time.sleep(0.2)
            self.assertEqual(server.streams("https://x.example/watch/a", 3, False), ([], None))   # and it recovers
            self.assertEqual(Provider.SUPERANIME_TYPE_OF, "sub")
        finally:
            Provider.release.set()
            server.provider_for, server.PLAY_DEADLINE, server.PLAY_LOCK_WAIT = saved

    # ---- the search for sources ----
    def hunting(self, steps, prefer=""):
        """streams() with a provider that gives `steps`: (seconds to wait, a stream or an error)."""
        class Provider:
            closed = []

            @staticmethod
            def find_sources(session, show, episode, kind, prefer, most):
                try:
                    for wait, what in steps:
                        time.sleep(wait)
                        if isinstance(what, Exception):
                            raise what
                        yield {"stream_url": f"https://{what['name'].split('/')[-1]}.example/master.m3u8", "quality": 1080, **what}
                finally:
                    Provider.closed.append(show)
        saved = {name: getattr(server, name) for name in ("provider_for", "BETTER_WAIT", "WISHED_WAIT")}
        self.addCleanup(lambda: [setattr(server, name, value) for name, value in saved.items()])
        server.BETTER_WAIT = server.WISHED_WAIT = 2   # generous: a busy PC must not fail these
        server.provider_for = lambda url, guest=False: (re.match(r".*/watch/(\w+)", url), Provider, "test")
        self.addCleanup(lambda: setattr(server, "learn_hosts", learn))
        learn, server.learn_hosts = server.learn_hosts, lambda streams: None
        return Provider

    def test_play_answers_with_the_first_good_source_and_gives_the_rest_later(self):
        self.hunting([(0, {"name": "a", "rank": 0}), (2.5, {"name": "b", "rank": 1})])
        began = time.time()
        _, _, data = self.ask("/api/play?url=https://x.example/watch/a&ep=1", who="owner")
        self.assertLess(time.time() - began, 2)
        self.assertEqual([s["name"] for s in data["sources"]], ["a"])
        _, _, more = self.ask("/api/play/more?id=" + data["more"], who="owner")
        self.assertEqual([s["name"] for s in more["sources"]], ["b"])
        self.assertEqual(self.ask("/api/play/more?id=" + data["more"], who="owner")[2], more)   # a lost answer can be asked for again
        self.assertEqual(self.ask("/api/play/more?id=" + data["more"], who="owner", headers={"Sec-Fetch-Site": "cross-site"})[0], 403)

    def test_a_guests_searches_leave_room_for_the_owner(self):
        self.hunting([(0, {"name": "a", "rank": 0}), (3, {"name": "b", "rank": 1})])
        play = lambda who, ip: self.ask("/api/play?url=https://x.example/watch/a&ep=1", who=who, headers={"X-Real-IP": ip})[0]   # noqa: E731
        server.guest_plays.clear()
        try:
            self.assertEqual([play("guest", "203.0.113.1") for _ in range(3)], [200, 200, 429])   # two searches still run
            self.assertEqual([play("guest", f"203.0.113.{n}") for n in (2, 3)], [200, 429])       # three for all guests
            self.assertEqual(play("owner", "203.0.113.9"), 200)
        finally:
            server.guest_plays.clear()
            for _, h in server.guest_hunts:
                h.stopped = True
            server.guest_hunts.clear()

    def test_a_better_source_gets_a_moment(self):
        self.hunting([(0, {"name": "c", "rank": 2}), (0.15, {"name": "a", "rank": 0}), (4, {"name": "b", "rank": 1})])
        data = self.ask("/api/play?url=https://x.example/watch/a&ep=1", who="owner")[2]
        self.assertEqual([s["name"] for s in data["sources"]], ["a", "c"])

    def test_the_wished_source_gets_longer_and_comes_first(self):
        self.hunting([(0, {"name": "a", "rank": 1}), (0.7, {"name": "b", "rank": 0, "quality": 720}), (4, {"name": "c", "rank": 2})])
        data = self.ask("/api/play?url=https://x.example/watch/a&ep=1&prefer=b", who="owner")[2]
        self.assertEqual([s["name"] for s in data["sources"]], ["b", "a"])

    def test_a_search_that_breaks_later_keeps_what_it_had(self):
        self.hunting([(0, {"name": "a", "rank": 0}), (0.1, RuntimeError("the page changed"))])
        data = self.ask("/api/play?url=https://x.example/watch/a&ep=1", who="owner")[2]
        self.assertEqual([s["name"] for s in data["sources"]], ["a"])
        self.hunting([(0, server.httpx.ConnectError("away"))])
        self.assertEqual(self.ask("/api/play?url=https://x.example/watch/a&ep=1", who="owner")[0], 502)

    def test_nothing_found_and_too_late(self):
        self.hunting([])
        self.assertEqual(self.ask("/api/play?url=https://x.example/watch/a&ep=1", who="owner")[0], 404)
        old, server.PLAY_DEADLINE = server.PLAY_DEADLINE, 0.2
        try:
            provider = self.hunting([(0.6, {"name": "a"}), (0, {"name": "b"})])
            status, headers, _ = self.ask("/api/play?url=https://x.example/watch/a&ep=1", who="owner")
            self.assertEqual((status, headers.get("X-Answered-By")), (504, "anime"))   # the page does not ask again
            time.sleep(0.8)
            self.assertEqual(provider.closed, ["a"])   # and the search has stopped
        finally:
            server.PLAY_DEADLINE = old

    # ---- an episode goes on after a restart ----
    def test_a_source_survives_a_restart(self):
        old, server.serves_openly = server.serves_openly, lambda url: False
        try:
            source = server.add_sources([{"stream_url": "https://cdn.example/a/master.m3u8", "headers": {"Referer": "https://site.example/"},
                                          "subtitle": ["https://cdn.example/en.vtt"], "name": "a"}])[0]
            _, _, mid, key = source["url"].split("/")
            m = server.media[mid]
            m.playlist("#EXTM3U\n#EXTINF:4,\nseg1.ts", "https://cdn.example/a/index.m3u8")
            m.save()
            server.media.clear()   # a new process
            piece = server.Media.key("https://cdn.example/a/seg1.ts")
            back = server.find_media(mid, piece)
            self.assertEqual((back.headers, back.urls[piece], back.urls[key], back.subtitles, back.host),
                             ({"Referer": "https://site.example/"}, "https://cdn.example/a/seg1.ts", "https://cdn.example/a/master.m3u8",
                              {"https://cdn.example/en.vtt"}, "cdn.example"))
            # an address the other copy of the server adds during a deploy
            other = server.Media.load(mid)
            other.register("https://cdn.example/a/seg2.ts")
            other.save()
            self.assertIn("https://cdn.example/a/seg2.ts", server.find_media(mid, server.Media.key("https://cdn.example/a/seg2.ts")).urls.values())
            self.assertIn(piece, server.media_kv.get(mid)["urls"])
            self.assertIsNone(server.find_media("A" * 12, piece))
            self.assertEqual(self.ask(f"/m/{mid}/{'B' * 12}", who="owner")[0], 404)
        finally:
            server.serves_openly = old

    def test_stored_sources_are_let_go(self):
        now = int(time.time())
        doc = lambda at: {"headers": {}, "host": "cdn.example", "urls": {}, "subs": [], "at": at}  # noqa: E731
        old, server.MEDIA_ROWS = server.MEDIA_ROWS, 3
        try:
            server.media_kv.put_many({f"{n:012}": doc(now - n) for n in range(5)} | {"x" * 12: doc(now - 2 * 86400)})
            self.assertIsNone(server.Media.load("x" * 12))
            server.media_swept = 0
            server.sweep_media()
            self.assertEqual(set(server.media_kv.all()), {f"{n:012}" for n in range(3)})
        finally:
            server.MEDIA_ROWS = old

    def test_playback_goes_on_without_the_database(self):
        class Away:
            def __getattr__(self, name):
                def fail(*_):
                    raise server.Problem(503, "away")
                return fail
        old, server.media_kv = server.media_kv, Away()
        try:
            source = server.add_sources([{"stream_url": "https://cdn.example/a/master.m3u8"}])[0]
            _, _, mid, key = source["url"].split("/")
            m = server.find_media(mid, key)
            m.register("https://cdn.example/seg.ts")
            m.save()
            self.assertEqual(len(m.unsaved), 1)   # tried again with the next playlist
        finally:
            server.media_kv = old

    # ---- answers ----
    def test_pages_carry_their_policies(self):
        status, headers, body = self.ask("/", who="owner")
        self.assertEqual(status, 200)
        self.assertIn("script-src 'self' 'sha256-", headers["Content-Security-Policy"])
        self.assertNotIn("'unsafe-inline'", headers["Content-Security-Policy"].split("style-src")[0])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["X-Frame-Options"], "SAMEORIGIN")
        self.assertNotIn("Access-Control-Allow-Origin", headers)

    def test_search_hides_adult_titles(self):
        self.assertEqual(self.ask("/api/find?q=show", who="owner")[2], {"results": [{"id": 1, "title": "Show"}]})

    # ---- progress on every device ----
    def save(self, entries, who="owner", **kw):
        return self.ask("/api/progress", method="POST", body={"entries": entries}, who=who, **kw)

    def tell(self, *events, who="owner", **kw):
        return self.ask("/api/progress", method="POST", body={"events": list(events)}, who=who, **kw)

    @staticmethod
    def played(ep, t, sid="phone", n=1, ago=0, **more):
        return {"key": "a:5", "do": "play", "ep": ep, "t": t, "d": 1400, "sid": sid, "n": n, "age": ago * 1000, **more}

    def entry(self, key="a:5"):
        return self.ask("/api/progress", who="owner")[2]["entries"][key]

    def test_a_stale_device_does_not_undo_another(self):
        """The bug of before: opening a show on a phone that had slept stamped its old copy as the newest."""
        self.tell(self.played(3, 300, ago=9000, show={"id": 5, "name": "Show"}))
        self.tell(self.played(3, 1300, sid="tv", n=1, ago=5000), self.played(4, 1300, sid="tv2", n=1, ago=3000), self.played(5, 700, sid="tv3", n=1, ago=60))
        _, _, data = self.tell({"key": "a:5", "do": "set", "show": {"dub": True}}, {"key": "a:5", "do": "open", "ep": 5, "sid": "phone2", "n": 1, "age": 0})
        got = data["entries"]["a:5"]
        self.assertEqual((got["ep"], got["time"], got["seen"], got["dub"], got["name"]), (5, 700, [3, 4], True, "Show"))
        self.assertEqual(self.entry(), got)

    def test_a_report_that_waited_takes_its_own_time(self):
        self.tell(self.played(6, 900, sid="tv", ago=100))
        self.tell(self.played(6, 200, ago=4000), self.played(2, 1390, sid="phone0", n=3, ago=8000, ended=True))
        got = self.entry()
        self.assertEqual((got["ep"], got["time"], got["seen"], got["places"]), (6, 900, [2], {"6": [900, 1400]}))

    def test_every_episode_keeps_its_place(self):
        self.tell(self.played(3, 500, ago=100), self.played(4, 200, sid="b", ago=50))
        got = self.entry()
        self.assertEqual((got["ep"], got["places"]), (4, {"3": [500, 1400], "4": [200, 1400]}))

    def test_after_the_last_episode_there_is_nothing_to_resume(self):
        self.tell(self.played(12, 1390, ended=True, show={"out": 12}))
        self.assertEqual((self.entry()["ep"], self.entry()["caught"], self.entry()["time"]), (13, True, 0))
        self.tell(self.played(3, 1390, sid="b", ended=True, show={"out": 24}))
        self.assertEqual((self.entry()["ep"], "caught" in self.entry()), (13, False))   # after the furthest one watched

    def test_a_removed_show_stays_removed_until_it_is_watched_again(self):
        self.tell(self.played(3, 500, ago=100, show={"name": "Show"}))
        self.assertTrue(self.tell({"key": "a:5", "do": "gone", "age": 50_000})[2]["entries"]["a:5"]["gone"])
        self.tell(self.played(2, 1390, sid="late", ago=80, ended=True))   # from before it was removed
        self.assertTrue(self.entry()["gone"])
        self.tell(self.played(1, 100, sid="new"))
        self.assertEqual((self.entry()["ep"], self.entry()["time"], self.entry()["seen"], self.entry()["name"]), (1, 100, [], "Show"))

    def test_events_that_make_no_sense_are_passed_over(self):
        bad = [None, {}, {"key": "x:1", "do": "gone"}, {"key": "a:7", "do": "open", "ep": 1}, {"key": "a:7", "do": "open", "ep": "1", "sid": "a"},
               {"key": "a:7", "do": "play", "ep": 1, "sid": "a b"}, {"key": "a:7", "do": "drop"},
               {**self.played(9, 100), "key": "a:7", "age": 61 * 86_400_000}, {**self.played(9, 100), "key": "a:7", "age": -5}]
        status, _, data = self.tell(*bad, self.played(1, 100))
        self.assertEqual((status, list(data["entries"]), set(server.watch.read())), (200, ["a:5"], {"a:5"}))
        for body in ({"events": []}, {"events": {}}, {"events": [self.played(1, 1)] * 51}):
            self.assertEqual(self.ask("/api/progress", method="POST", body=body, who="owner")[0], 400)

    def test_one_show_alone(self):
        self.tell(self.played(1, 100), {**self.played(1, 100), "key": "a:6"})
        self.assertEqual(list(self.ask("/api/progress?key=a:6", who="owner")[2]["entries"]), ["a:6"])
        self.assertEqual(self.ask("/api/progress?key=a:77", who="owner")[2]["entries"], {})
        self.assertEqual(self.ask("/api/progress?key=x", who="owner")[0], 400)

    def test_what_the_version_before_kept_is_taken_over_and_handed_back(self):
        now = int(time.time() * 1000)
        server.progress_kv.put("a:5", {"id": 5, "url": None, "name": "Show", "ep": 3, "time": 300.5, "duration": 1420, "seen": [1, 2],
                                       "dub": True, "src": "hd-1|1080", "cover": "", "banner": "", "updated": now - 90_000})
        before = self.entry()
        self.assertEqual((before["ep"], before["time"], before["seen"], before["dub"], before["src"]), (3, 300.5, [1, 2], True, "hd-1|1080"))
        self.tell(self.played(3, 800))
        kept = server.progress_kv.get("a:5")   # what that version reads after a way back
        self.assertEqual((kept["ep"], kept["time"], kept["duration"], kept["seen"], kept["dub"], kept["name"]), (3, 800, 1400, [1, 2], True, "Show"))

    def test_watching_again_is_taken_over_too(self):
        now = int(time.time() * 1000)
        server.progress_kv.put("a:5", {"name": "Show", "ep": 2, "time": 600, "duration": 1400, "seen": [1, 2, 3], "updated": now - 90_000})
        self.assertEqual((self.entry()["ep"], self.entry()["time"]), (2, 600))
        self.tell(self.played(2, 1390, ended=True))
        self.assertEqual(self.entry()["ep"], 3)

    # Pages loaded before December 2026 send whole copies of shows.
    def test_a_whole_copy_is_merged(self):
        now = int(time.time() * 1000)
        phone = {"id": 5, "name": "Show", "ep": 3, "time": 300.5, "duration": 1420, "seen": [1, 2], "dub": False,
                 "src": "hd-1|1080", "cover": "https://img.example/c.jpg", "updated": now - 1000}
        self.assertEqual(self.save({"a:5": phone})[2], {"saved": 1})
        self.save({"a:5": {**phone, "ep": 1, "seen": [7], "updated": now - 5000}})   # older: only its watched episode counts
        got = self.entry()
        self.assertEqual((got["ep"], got["time"], got["seen"], got["src"]), (3, 300.5, [1, 2, 7], "hd-1|1080"))
        self.save({"a:5": {"gone": True, "updated": now}})
        self.assertEqual(self.entry(), {"gone": True, "updated": now})

    def test_progress_keeps_only_known_fields(self):
        now = int(time.time() * 1000)
        self.save({"a:6": {"updated": now, "name": "x" * 500, "cover": "javascript:alert(1)", "ep": True, "time": -4,
                           "seen": [1, "2", None, 3.5, 10 ** 9], "extra": "<script>", "id": "6"}})
        got = self.entry("a:6")
        self.assertEqual((len(got["name"]), got["cover"], got["ep"], got["time"], got["seen"], got["id"]), (200, "", 4, 0, [1, 3.5], None))
        self.assertNotIn("extra", got)
        for bad in ({"x:1": {"updated": now}}, {"a:7": {"updated": "soon"}}, {"a:7": {"updated": now + 10 ** 10}}, {"a:7": 3},
                    {"u:https://a b": {"updated": now}}, {f"a:{n}": {"updated": now} for n in range(21)}, {}):
            with self.subTest(bad=str(bad)[:40]):
                self.assertEqual(self.save(bad)[0], 400)
        self.assertEqual(set(server.progress_kv.all()), {"a:6"})   # a bad batch writes nothing

    def test_progress_body_may_carry_a_long_show(self):
        entry = {"updated": int(time.time() * 1000), "name": "Long", "seen": list(range(1, 1101))}
        self.assertEqual(self.save({"a:21": entry})[2], {"saved": 1})
        self.assertEqual(len(server.progress_kv.get("a:21")["seen"]), 1100)

    def test_progress_is_the_owners_alone(self):
        self.save({"a:5": {"updated": int(time.time() * 1000), "name": "Show"}})
        self.assertEqual(self.ask("/api/progress", who="guest")[2], {"entries": {}, "writable": False})
        self.assertEqual(self.save({"a:8": {"updated": int(time.time() * 1000)}}, who="guest")[0], 403)
        self.assertEqual(self.tell(self.played(1, 100), who="guest")[0], 403)
        status, _, data = self.local("/api/progress")   # this PC: may look, cannot write without the token
        self.assertEqual((status, data["writable"], list(data["entries"])), (200, False, ["a:5"]))
        self.assertEqual(self.save({"a:8": {"updated": 1}}, who=None, host=f"127.0.0.1:{self.site.server_port}",
                                   headers={"Sec-Fetch-Site": "none"})[0], 403)
        self.assertEqual(self.save({"a:9": {"updated": 1}}, headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(set(server.progress_kv.all()), {"a:5"})

    def test_old_progress_is_let_go(self):
        old, server.PROGRESS_KEPT = server.PROGRESS_KEPT, 3
        try:
            now = int(time.time() * 1000)
            server.progress_kv.put_many({f"a:{n}": {"updated": now - n} for n in range(1, 6)}
                                        | {"a:99": {"gone": True, "updated": now - 200 * 86_400_000}})
            self.assertEqual(set(server.load_progress()), {"a:1", "a:2", "a:3"})
            self.assertEqual(set(server.progress_kv.all()), {"a:1", "a:2", "a:3"})
        finally:
            server.PROGRESS_KEPT = old

    # ---- a show picked by hand ----
    def test_a_picked_show_stands_in_for_the_match(self):
        auto = {"url": "https://src.example/watch/s2", "name": "Show 2", "anilist": None, "sub": 12, "dub": 0}
        right = {"url": "https://src.example/watch/s1", "name": "Show", "anilist": None, "sub": 24, "dub": 24}
        saved = server.match, server.provider_for
        server.match = lambda anilist_id: {"match": auto, "candidates": [auto, right]}
        server.provider_for = lambda url, guest=False: (None, None, "test")
        try:
            self.assertNotIn("picked", self.ask("/api/match?id=5", who="owner")[2])
            pick = {"id": 5, "url": right["url"], "name": "Show"}
            self.assertEqual(self.ask("/api/pick", method="POST", body=pick, who="guest")[0], 403)
            self.assertEqual(self.ask("/api/pick", method="POST", body=pick, who="owner")[2], {"picked": True})
            for who in ("owner", "guest"):
                data = self.ask("/api/match?id=5", who=who)[2]
                self.assertEqual((data["match"], data["picked"]), (right, True))
            self.assertEqual(self.ask("/api/pick", method="POST", body={"id": 5, "url": None}, who="owner")[2], {"picked": False})
            self.assertEqual(self.ask("/api/match?id=5", who="owner")[2]["match"], auto)
            for bad in ({"id": True, "url": right["url"]}, {"id": "5", "url": right["url"]}, {"id": 5, "url": 7}):
                self.assertEqual(self.ask("/api/pick", method="POST", body=bad, who="owner")[0], 400)
        finally:
            server.match, server.provider_for = saved

    def test_a_pick_must_be_a_known_show_page(self):
        status = self.ask("/api/pick", method="POST", body={"id": 5, "url": "ftp://x/watch/a"}, who="owner")[0]
        self.assertEqual(status, 400)
        self.assertEqual(server.picks_kv.all(), {})

    # ---- skip times ----
    def test_skip_times_are_checked(self):
        data = {"found": True, "results": [
            {"interval": {"startTime": 54.711, "endTime": 145.111}, "skipType": "op", "episodeLength": 1435.122},
            {"interval": {"startTime": 1338.2, "endTime": 1428.2}, "skipType": "ed", "episodeLength": 1435},
            {"interval": {"startTime": 10, "endTime": 12}, "skipType": "op"},                       # too short
            {"interval": {"startTime": "1", "endTime": 90}, "skipType": "op"},                      # not a number
            {"interval": {"startTime": 1, "endTime": 90}, "skipType": "<img>"},                     # unknown kind
            "junk"]}
        self.assertEqual(server.shape_skips(data), [
            {"type": "op", "start": 54.71, "end": 145.11, "length": 1435.12},
            {"type": "ed", "start": 1338.2, "end": 1428.2, "length": 1435}])
        self.assertEqual(server.shape_skips({"found": False, "results": [data["results"][0]]}), [])
        self.assertEqual(server.shape_skips(None), [])

    def test_skip_times_by_mal_id_and_asked_once(self):
        asked, saved = [], server.fetch_skips
        server.fetch_skips = lambda mal, ep: asked.append((mal, ep)) or [{"type": "op", "start": 1, "end": 90, "length": 0}]
        try:
            for _ in range(2):
                status, _, data = self.ask("/api/skips?id=1&ep=3", who="owner")
                self.assertEqual((status, data["skips"][0]["end"]), (200, 90))
            self.assertEqual(asked, [(99, 3)])
            for path in ("/api/skips?id=1&ep=0", "/api/skips?id=1&ep=1.5", "/api/skips?id=x&ep=1"):
                self.assertEqual(self.ask(path, who="owner")[0], 400, path)
            self.assertEqual(self.ask("/api/skips?id=1&ep=3", who="owner", headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
            server.fetch_skips = lambda mal, ep: None   # AniSkip down: no skips, and asked again next time
            self.assertEqual(self.ask("/api/skips?id=1&ep=4", who="owner")[2], {"skips": []})
            self.assertIsNone(server.cache.fresh(("skips", 99, 4), 86400))
        finally:
            server.fetch_skips = saved

    # ---- source health ----
    def test_stats_count_plays_and_relays_for_the_owner(self):
        server.play_stats.clear(); server.host_stats.clear()
        server.count_play("miruro", "ok"); server.count_play("miruro", "timeout")
        server.count_relay("cdn.example", True); server.count_relay("cdn.example", False); server.count_relay("ok.example", True)
        status, _, data = self.ask("/api/stats", who="owner")
        self.assertEqual(status, 200)
        self.assertEqual(data["plays"]["miruro"], {"ok": 1, "none": 0, "timeout": 1, "error": 0})
        self.assertEqual([(h["host"], h["ok"], h["failed"]) for h in data["hosts"]], [("cdn.example", 1, 1), ("ok.example", 1, 0)])
        self.assertEqual(self.ask("/api/stats", who="guest")[0], 403)
        old, server.STATS_HOSTS = server.STATS_HOSTS, 4
        try:
            for n in range(10):
                server.count_relay(f"h{n}.example", True)
            self.assertLessEqual(len(server.host_stats), 4)
        finally:
            server.STATS_HOSTS = old


if __name__ == "__main__":
    unittest.main()
