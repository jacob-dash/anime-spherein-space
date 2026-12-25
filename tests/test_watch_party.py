"""Tests of the watch party: its rules (watch_party.py) and what its public host gives to whom. Stand-ins as in
test_server.py: nothing here touches a live site, a database or a source."""
import http.client
import json
import threading
import time
import unittest
from unittest import mock

import test_server as base
import watch_party

server = base.server
WATCH, ANIME, WEST = "watch.test", "https://anime.test", "https://west.test"
TAB, TAB2 = "tab-one-1", "tab-two-2"


def file_media(source="A" * 12, key="B" * 12, **more):
    return {"kind": "file", "title": "Show", "sub": "Episode 1", "url": f"/m/{source}/{key}", "hls": True, "tracks": [], **more}


EMBED = {"kind": "embed", "title": "Film", "sub": "", "url": "https://player.test/movie/1?startAt={t}", "live": False, "sandbox": "", "referrer": "no-referrer"}


class Rules(unittest.TestCase):
    def setUp(self):
        self.kept, self.clock = [], 1_000_000.0
        fake = mock.patch.object(watch_party.time, "time", lambda: self.clock)
        fake.start()
        self.addCleanup(fake.stop)
        self.party = watch_party.Party(lambda: None, lambda doc: self.kept.append(json.dumps(doc)))
        self.party.open()
        self.name = ""

    def tell(self, op="play", tab=TAB, browser="b1", t=10, playing=True, media=None, **more):
        return self.party.steer(browser, {"op": op, "tab": tab, "media": media or file_media(), "t": t, "playing": playing, **more})

    def see(self):
        self.name = self.party.join(self.token, self.name) or self.name
        return self.party.watch(self.token, self.name, "", 0)

    def begin(self, **more):
        self.token = self.tell("start", **more)["token"]

    def test_a_guest_is_where_the_owner_is(self):
        self.begin()
        self.clock += 4
        self.tell(t=14)
        self.assertEqual((self.see()["status"], self.see()["t"]), ("playing", 14))
        self.clock += 2
        self.assertEqual(self.see()["t"], 16)            # between two reports the picture goes on
        self.tell(t=16, playing=False)
        self.clock += 60
        self.assertEqual((self.see()["status"], self.see()["t"]), ("paused", 16))

    def test_a_small_seek_while_paused_is_told(self):
        self.begin(playing=False)
        self.tell(t=10.1, playing=False)
        self.assertEqual(self.see()["t"], 10.1)

    def test_playing_begins_nothing(self):
        self.assertEqual(self.tell(), {"on": False})
        self.assertIsNone(self.party.now)

    def test_reload_and_episode_change_keep_the_link(self):
        self.begin()
        self.tell("leave")
        self.clock += 2
        self.assertEqual(self.see()["status"], "playing")
        self.assertTrue(self.tell(tab=TAB2, take=True, media=file_media("C" * 12))["here"])   # the reloaded page is another tab
        self.assertEqual(self.see()["media"]["url"], f"/m/{'C' * 12}/{'B' * 12}")
        self.assertEqual(self.party.now["token"], self.token)

    def test_away_back_and_over(self):
        self.begin()
        self.clock += 1
        self.tell("leave", t=11)
        self.clock += 10
        seen = self.see()
        self.assertEqual((seen["status"], seen["t"]), ("away", 10))
        self.assertAlmostEqual(seen["left"], 15 * 60 - 11, delta=1)
        self.tell(t=11)
        self.assertEqual(self.see()["status"], "playing")
        self.clock += 15 * 60 + 1
        self.assertIsNone(self.see())
        self.assertEqual(self.kept[-1], "null")
        self.assertEqual(self.tell(take=True), {"on": False})   # and the page left open does not bring it back

    def test_a_silent_owner_is_away(self):
        self.begin()
        self.clock += 20
        self.assertEqual(self.see()["status"], "away")

    def test_twelve_hours_at_most(self):
        self.begin()
        for _ in range(12 * 60 + 1):
            self.clock += 60
            self.tell()
        self.assertIsNone(self.see())

    def test_the_link_of_an_ended_party_stays_dead(self):
        self.begin()
        self.tell("end")
        self.assertIsNone(self.see())
        old = self.token
        self.begin()
        self.assertNotEqual(old, self.token)
        self.assertIsNone(self.party.join(old))

    def test_another_browser_takes_over_only_when_told_to(self):
        self.begin()
        self.assertFalse(self.tell(tab=TAB2, browser="b2", take=True, media=EMBED)["here"])
        self.assertFalse(self.tell(tab=TAB2)["here"])            # nor another tab that merely plays
        self.assertTrue(self.tell("start", tab=TAB2, browser="b2", take=True, media=EMBED)["here"])
        self.assertFalse(self.tell()["here"])
        self.assertEqual(self.see()["media"]["kind"], "embed")
        self.tell("leave")                                       # the tab it left says goodbye: nobody minds
        self.clock += 6
        self.assertEqual(self.see()["status"], "playing")

    def test_full(self):
        self.begin()
        names = [self.party.join(self.token, address=f"192.0.2.{i}") for i in range(watch_party.GUESTS)]
        self.assertEqual(len(set(names)), watch_party.GUESTS)
        self.assertIs(self.party.join(self.token), False)
        self.clock += 30
        self.assertEqual(self.party.join(self.token, names[0]), names[0])
        self.clock += 30                                        # the others have gone
        self.assertTrue(self.party.join(self.token))

    def test_one_address_does_not_take_every_place(self):
        self.begin()
        self.assertTrue(all(self.party.join(self.token, address="192.0.2.1") for _ in range(watch_party.SAME_ADDRESS)))
        self.assertIs(self.party.join(self.token, address="192.0.2.1"), False)
        self.assertTrue(self.party.join(self.token, address="192.0.2.2"))

    def test_a_made_up_name_is_nobody(self):
        self.begin()
        for name in ("guest-001", "", "A" * 40, "A" * 16 + "0" * 24, None):
            self.assertIsNone(self.party.watch(self.token, name, "", 0))
            self.assertFalse(self.party.may_fetch(self.token, name, "A" * 12))
            self.assertFalse(self.party.is_guest(self.token, name))
        self.assertEqual(self.party.guests, {})

    def test_words_that_come_late(self):
        self.begin(n=1)
        self.tell(n=5)
        self.tell("leave", n=4)
        self.clock += 6
        self.assertEqual(self.see()["status"], "playing")
        self.tell("leave", n=7)
        self.tell(n=6)
        self.clock += 6
        self.assertEqual(self.see()["status"], "away")

    def test_media(self):
        bad = [None, {}, {"kind": "x", "url": "/m/a/b"}, file_media("short"), file_media(key="../../etc/pw"), {**EMBED, "url": "javascript:alert(1)"},
               {**EMBED, "url": "http://player.test/"}, {**EMBED, "url": "https://user@player.test/"}, {**EMBED, "url": 'https://player.test/"><b>'},
               {**EMBED, "url": "https://player.test/" + "x" * 1000}, {**EMBED, "url": "https://[bad/"}, {**EMBED, "url": 5}]
        for media in bad:
            self.assertIsNone(watch_party.clean_media(media), media)
        got = watch_party.clean_media(file_media(tracks=[{"url": f"/m/{'A' * 12}/{'D' * 12}", "label": "English"}, {"url": f"/m/{'Z' * 12}/{'D' * 12}"},
                                                         {"url": "https://x.test/a"}, 5], more="x"))
        self.assertEqual([t["label"] for t in got["tracks"]], ["English"])   # another source's subtitles are not passed on
        self.assertNotIn("more", got)
        self.assertEqual(watch_party.clean_media({**EMBED, "referrer": "unsafe-url"})["referrer"], "no-referrer")

    def test_after_a_restart_it_goes_on(self):
        self.begin()
        name = self.party.join(self.token)
        again = watch_party.Party(lambda: json.loads(self.kept[-1]), lambda doc: None)
        again.open()
        self.assertEqual(again.watch(self.token, name, "", 0)["status"], "playing")   # the same guest, without joining again

    def test_an_unknown_store_is_neither_no_party_nor_a_new_one(self):
        def down():
            raise RuntimeError("down")
        party = watch_party.Party(down)
        with self.assertRaises(RuntimeError):
            party.open()
        for ask in (lambda: party.for_owner("b1"), lambda: party.join("A" * 32), lambda: party.steer("b1", {"op": "end", "tab": TAB})):
            with self.assertRaises(watch_party.NotYet):
                ask()


class Host(unittest.TestCase):
    """The watch host of the real server."""
    @classmethod
    def setUpClass(cls):
        s = server.Server(("127.0.0.1", 0), server.Handler)
        s.trust_loopback, s.hostname = True, base.HOST        # as the live one behind the gateway: loopback alone must not help here
        s.hosts = {base.HOST, f"127.0.0.1:{s.server_port}"}
        s.watch_host, s.watch_origins = WATCH, {ANIME, WEST}
        s.gate, s.local_token = server.Gate(), server.local_token()
        cls.site = base.start(s)
        deadline = time.time() + 5
        while base.OWNER not in s.gate.allowed_ids() and time.time() < deadline:
            time.sleep(0.05)

    @classmethod
    def tearDownClass(cls):
        cls.site.shutdown()

    request = base.Site.ask

    def setUp(self):
        for budget in (server.join_budget, server.watch_budget):
            budget.seen.clear()
        server.party = watch_party.Party()
        server.party.open()
        # What one source made reachable, and what another did.
        self.now, self.other = (server.make_source({"stream_url": f"https://{n}.example/a/master.m3u8", "headers": {}})[1] for n in ("one", "two"))
        self.key = None

    def ask(self, path, method="GET", headers=None, body=None, who=None):
        return self.request(path, method, headers, body, who, host=WATCH)

    def owner(self, op="play", source=None, **more):
        if not self.key:
            status, headers, d = self.ask("/host", headers={"Origin": ANIME}, who=base.assertion(host=WATCH))
            self.assertEqual(status, 200, d)
            self.key = d["key"]
        return self.ask("/host", "POST", {"Origin": ANIME, "Content-Type": "text/plain"}, {
            "op": op, "tab": TAB, "key": self.key, "t": 5, "playing": True, "media": {**file_media(), "url": (source or self.now)["url"]}, **more})

    def join(self, token, address="192.0.2.9"):
        status, headers, _ = self.ask("/join", "POST", {"Origin": f"https://{WATCH}", "X-Real-IP": address}, {"token": token})
        return status, {"Cookie": headers.get("Set-Cookie", "").split(";")[0]}

    def test_a_guest_from_link_to_end(self):
        token = self.owner("start")[2]["token"]
        status, guest = self.join(token)
        self.assertEqual(status, 200)
        status, _, view = self.ask("/state", headers=guest)
        self.assertEqual((status, view["status"], view["media"]["url"]), (200, "playing", self.now["url"]))
        self.assertNotIn(token, json.dumps(view))
        m = server.media[self.now["url"].split("/")[2]]
        m.master = (next(iter(m.urls.values())), "#EXTM3U\nseg1.ts\n", "https://one.example/a/master.m3u8", time.time())
        status, headers, body = self.ask(self.now["url"], headers=guest)
        self.assertEqual(status, 200, body)
        self.assertEqual(self.ask(self.other["url"], headers=guest)[0], 404)   # another title's
        self.assertEqual(self.ask(self.now["url"])[0], 404)                     # no guest
        self.owner(source=self.other)
        self.assertEqual(self.ask(self.now["url"], headers=guest)[0], 404)     # it went on: the last one is closed
        self.owner("end")
        for path in ("/state", self.other["url"]):
            self.assertIn(self.ask(path, headers=guest)[0], (404, 410))
        self.assertEqual(self.join(token)[0], 410)

    def test_the_cookie(self):
        token = self.owner("start")[2]["token"]
        _, headers, _ = self.ask("/join", "POST", {"Origin": f"https://{WATCH}"}, {"token": token})
        for part in ("__Host-watch=", "Secure", "HttpOnly", "SameSite=Strict", "Path=/"):
            self.assertIn(part, headers["Set-Cookie"])

    def test_everything_else_is_not_found(self):
        token = self.owner("start")[2]["token"]
        _, guest = self.join(token)
        for who in (None, "owner", "guest", base.assertion(host=WATCH)):
            for headers in ({}, guest):
                for path in ("/api/progress", "/api/me", "/api/home", "/api/play?url=x&ep=1", "/api/search?q=x", "/healthz", "/index.html", "/party.js",
                             "/tv.js", "/tv.apk", "/show/1", "/csp-report", "/state/", "/m", "/M/", "/m/../api/progress", "/%2e%2e/server.py", "/watch.html", "/manifest.json"):
                    for method in ("GET", "HEAD", "POST"):
                        status, got, data = self.ask(path, method, headers, who=who)
                        self.assertEqual(status, 404, (method, path, who))
                        self.assertNotIn(b"nime", data if isinstance(data, bytes) else json.dumps(data).encode())
        for path in ("/m/", "/m/x", "/m/x/y/z", f"/m/{'A' * 12}/{'B' * 12}", "/m//"):
            self.assertEqual(self.ask(path, headers=guest)[0], 404, path)

    def test_other_methods_are_refused(self):
        for method in ("PUT", "DELETE", "OPTIONS", "PATCH"):
            self.assertGreaterEqual(self.ask("/state", method)[0], 400)

    def test_only_the_owner_gets_a_key(self):
        good = base.assertion(host=WATCH)
        for who, headers in ((None, {"Origin": ANIME}), ("owner", {"Origin": ANIME}), (base.assertion(host=WATCH, amr=("guest",)), {"Origin": ANIME}),
                             (base.assertion(base.STRANGER, host=WATCH), {"Origin": ANIME}), (good, {}), (good, {"Origin": f"https://{WATCH}"}),
                             (good, {"Origin": "https://evil.test"}), (good, {"Origin": "null"})):
            self.assertEqual(self.ask("/host", headers=headers, who=who)[0], 404, headers)
        for key in ("", "x" * 43, None, 5, ["a"]):
            self.assertEqual(self.ask("/host", "POST", {"Origin": ANIME}, {"op": "end", "tab": TAB, "key": key})[0], 403)
        self.owner("start")
        self.assertEqual(self.ask("/host", "POST", {"Origin": "https://evil.test"}, {"op": "end", "tab": TAB, "key": self.key})[0], 404)
        self.assertTrue(server.party.now)

    def test_nonsense_from_the_owners_page(self):
        self.owner("start")
        for more in ({"media": None}, {"media": {"kind": "file", "url": ["a"]}}, {"tab": 5}, {"op": "x"}, {"op": ["x"]}):
            self.assertEqual(self.owner(**more)[0] if "op" not in more else self.owner(more["op"])[0], 400, more)
        self.assertEqual(self.owner(t="x", rate=None)[0], 200)

    def test_joining(self):
        token = self.owner("start")[2]["token"]
        self.assertEqual(self.ask("/join", "POST", {"Origin": ANIME}, {"token": token})[0], 403)
        self.assertEqual(self.ask("/join", "POST", {}, {"token": token})[0], 403)
        self.assertEqual([self.join(t)[0] for t in ("", "x", None, 5, token[:-1], "\u00fc" * 32)], [410] * 6)
        self.assertEqual([self.join(token, f"192.0.2.{i}")[0] for i in range(watch_party.GUESTS + 1)], [200] * watch_party.GUESTS + [429])
        while (status := self.join("x")[0]) == 410:
            pass
        self.assertEqual(status, 429)                           # tries are counted

    def test_a_guest_who_is_told_nothing_waits_and_then_is_told(self):
        token = self.owner("start")[2]["token"]
        _, guest = self.join(token)
        seen = self.ask("/state", headers=guest)[2]["v"]
        threading.Timer(0.5, lambda: self.owner(playing=False)).start()
        began = time.time()
        self.assertEqual(self.ask("/state?v=" + seen, headers=guest)[2]["status"], "paused")
        self.assertTrue(0.4 < time.time() - began < 2)

    def test_a_guest_holds_one_thread(self):
        token = self.owner("start")[2]["token"]
        _, guest = self.join(token)
        seen, done = self.ask("/state", headers=guest)[2]["v"], []
        threads = [threading.Thread(target=lambda: done.append(self.ask("/state?v=" + seen, headers=guest)[0])) for _ in range(6)]
        for t in threads:
            t.start()
        time.sleep(2.5)
        self.assertEqual(done, [200] * 5)
        self.owner(playing=False)
        for t in threads:
            t.join(5)
        self.assertEqual(done, [200] * 6)

    def test_a_running_transfer_ends_with_the_party(self):
        token = self.owner("start")[2]["token"]
        _, guest = self.join(token)
        go = threading.Event()

        class Upstream:
            status_code, url, headers = 200, "https://one.example/a/x.ts", {"content-type": "video/mp2t"}
            __enter__ = lambda s: s  # noqa: E731
            __exit__ = lambda s, *_: None  # noqa: E731

            def iter_bytes(self, _):
                yield b"\x47" * 65536
                go.wait(5)
                for _ in range(50):
                    yield b"\x47" * 65536
        with mock.patch.object(server.relay, "stream", lambda *a, **k: Upstream()):
            c = http.client.HTTPConnection("127.0.0.1", self.site.server_port, timeout=10)
            c.request("GET", self.now["url"], headers={"Host": WATCH, **guest})
            r = c.getresponse()
            self.assertEqual(r.status, 200)
            r.read(65536)
            self.owner("end")
            go.set()
            self.assertEqual(r.read(), b"")
            c.close()

    def test_the_pages(self):
        raw = b'<html><meta charset="utf-8"><script>let a;</script>\n</html>'
        (base.TMP / "librewolf-player.html").write_bytes(raw)
        with mock.patch.object(server, "PLAYERS", base.TMP), mock.patch.dict(server._assets, clear=True):
            _, guest = self.join(self.owner("start")[2]["token"])
            pages = [self.ask("/"), self.ask("/player.html", headers=guest)]
            for path in ("/player.html", "/hls.min.js"):          # a stranger gets no more than the page itself
                for headers in ({}, {"Cookie": "__Host-watch=" + "A" * 32 + "." + "B" * 40}):
                    self.assertEqual(self.ask(path, headers=headers)[0], 404)
            owners = self.request("/player.html", who="owner")[2]
        for status, headers, body in pages:
            self.assertEqual(status, 200)
            self.assertIn("sha256-", headers["Content-Security-Policy"])
            self.assertEqual(headers["Referrer-Policy"], "no-referrer")
            self.assertFalse({"Server", "X-Answered-By"} & set(headers))
            self.assertFalse(b'src="/tv.js' in body)
        self.assertIn("frame-ancestors 'none'", self.ask("/")[1]["Content-Security-Policy"])
        self.assertTrue(b'src="/tv.js' in owners)   # the owner's keeps its remote control

    def test_while_the_database_has_not_answered(self):
        server.party = watch_party.Party()
        self.assertEqual(self.join("A" * 32)[0], 503)
        self.assertEqual(self.ask("/host", headers={"Origin": ANIME}, who=base.assertion(host=WATCH))[0], 503)

    def test_an_end_is_written_when_the_database_is_back(self):
        up, kept = [False], {"party": "old"}
        with mock.patch.object(server.DB, "health", lambda: up[0]), mock.patch.object(server.time, "sleep", lambda _: up.__setitem__(0, True)), \
                mock.patch.object(server.settings, "delete", kept.pop):
            server.save_party({"a": 1})
            server.save_party(None)
            server.party_writer.submit(lambda: None).result(5)
        self.assertEqual(kept, {})

    def test_the_relay_share_of_party_guests(self):
        got = []
        try:
            for who in ("watch:a", "watch:b", "watch:c", "watch:d", "watch:e", "watch:f"):
                got += [who for _ in range(6) if server.relay_start(who)]
            self.assertEqual((got.count("watch:a"), len(got)), (4, 20))
            self.assertTrue(server.relay_start("192.0.2.7"))   # a guest link still gets its own
            got.append("192.0.2.7")
        finally:
            for who in got:
                server.relay_end(who)

    def test_no_party_host_unless_asked_for(self):
        with mock.patch.object(self.site, "watch_host", ""):
            self.assertEqual(self.ask("/")[0], 403)
            self.assertEqual(self.request("/", host="")[0], 403)


if __name__ == "__main__":
    unittest.main()
