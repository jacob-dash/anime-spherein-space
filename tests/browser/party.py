"""Browser tests of the watch party: the owner on anime and on west, guests with nothing but the link, and between them
a stand-in for the gateway (HTTPS on made-up names, the owner's word signed for a GET, none for another site's POST).

    <python with playwright> tests/browser/party.py [-v] [Party.test_name ...]

Settings as in run.py, PARTY_SHOTS (a folder for screenshots) and WEST_REPO (default ../west-spherein-space; without it the tests with west are skipped).
One browser, closed at the end. Nothing leaves this PC."""
import base64
import contextlib
import datetime
import http.client
import json
import os

import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.x509.oid import NameOID
from playwright.sync_api import sync_playwright

import fakes
import run

WEST = Path(os.environ.get("WEST_REPO") or run.REPO.parent / "west-spherein-space")
WEST_PYTHON = os.environ.get("SPHERE_PYTHON") or sys.executable
OWNER = "4242"
NAMES = {n: f"{n}.party.test" for n in ("anime", "west", "watch")}
# West's players are other sites: this one keeps time as VidLink does. It takes no commands, only clicks on its page.
PLAYER = """<!doctype html><title>player</title><body style="background:#223;color:#fff">player<script>
const from = Number(new URL(location).searchParams.get('startAt') || 0), quiet = /silent|live/.test(location.pathname);
let t = from, on = false, at = 0;
const now = () => t + (on ? (performance.now() - at) / 1000 : 0);
const say = event => { if (!quiet) parent.postMessage({type: 'PLAYER_EVENT', data: {event, currentTime: now(), duration: 3000}}, '*'); };
window.go = (to, play = on) => { t = to ?? now(); on = play; at = performance.now(); say(to != null ? 'seeked' : on ? 'play' : 'pause'); };
window.now = now;
setTimeout(() => { go(null, true); setInterval(() => { if (on) say('timeupdate'); }, 500); }, 1200);
</script>"""


class Gateway:
    """What the real one does for these hosts, as far as it matters here."""

    def __init__(self):
        self.up, self.seen, self.key, self.lock = {}, [], Ed25519PrivateKey.generate(), threading.Lock()
        folder = self.folder = Path(tempfile.mkdtemp(prefix="party-gateway-"))
        (folder / "signing.pub").write_bytes(self.key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
        tls, name = ec.generate_private_key(ec.SECP256R1()), x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "party.test")])
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(tls.public_key()).serial_number(1)
                .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=2))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName("*.party.test"), x509.DNSName("player.test")]), False).sign(tls, hashes.SHA256()))
        (folder / "tls.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM) + tls.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version, timeout = "HTTP/1.1", 60

            def log_message(self, *_):
                pass

            def do_GET(self):
                gateway.handle(self)
            do_POST = do_HEAD = do_GET

        class Quiet(ThreadingHTTPServer):
            daemon_threads, request_queue_size = True, 64

            def handle_error(self, *_):
                pass

        self.server = Quiet(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(folder / "tls.pem")
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True, do_handshake_on_connect=False)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def word(self, host, amr="hwk"):
        b64 = lambda raw: base64.urlsafe_b64encode(raw).decode().rstrip("=")  # noqa: E731
        now = int(time.time())
        payload = "v2." + b64(json.dumps({"sub": OWNER, "login": "owner", "host": host, "amr": [amr], "iat": now, "exp": now + 60}).encode())
        return f"{payload}.{b64(self.key.sign(payload.encode()))}"

    def handle(self, r):
        host, body = r.headers.get("Host", "").split(":")[0], r.rfile.read(int(r.headers.get("Content-Length") or 0))
        cookie = r.headers.get("Cookie") or ""
        with self.lock:
            self.seen.append({"host": host, "method": r.command, "path": r.path, "referer": r.headers.get("Referer"), "owner": "sphere=owner" in cookie, "at": time.time(),
                              "op": json.loads(body).get("op") if r.path == "/host" and body else None})
        if host == "player.test":
            r.send_response(200)
            r.send_header("Content-Type", "text/html")
            r.send_header("Content-Length", str(len(PLAYER)))
            r.end_headers()
            return r.wfile.write(PLAYER.encode())
        to = self.up.get(host)
        if not to:
            return r.send_error(502)
        port, inner = to
        headers = {k: v for k, v in r.headers.items() if k.lower() not in ("host", "cookie", "x-sphere-auth", "x-real-ip", "connection")}
        headers.update({"Host": inner, "X-Real-IP": "192.0.2.1", "Connection": "close"})
        kept = "; ".join(c for c in cookie.split("; ") if c and not c.startswith("sphere="))
        if kept:
            headers["Cookie"] = kept
        elsewhere = r.command == "POST" and r.headers.get("Origin") != f"https://{host}"
        if "sphere=owner" in cookie and not elsewhere:
            headers["X-Sphere-Auth"] = self.word(host)
        elif host != NAMES["watch"]:
            return r.send_error(401)
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=90)
        try:
            c.request(r.command, r.path, body or None, headers)
            got = c.getresponse()
            r.send_response(got.status)
            for k, v in got.getheaders():
                if k.lower() not in ("connection", "server", "date", "transfer-encoding"):
                    r.send_header(k, v)
            r.send_header("Connection", "close")
            r.close_connection = True
            r.end_headers()
            while chunk := got.read1(65536):
                r.wfile.write(chunk)
        except OSError:
            r.close_connection = True
        finally:
            c.close()
        return None

    def close(self):
        self.server.shutdown()
        self.server.server_close()


GUEST = """() => { const f = document.querySelector('#own'), v = f?.contentWindow?.document.querySelector('video');
    const cover = document.querySelector('#cover');
    return {t: v?.currentTime ?? null, paused: v?.paused, seeking: v?.seeking, says: cover.hidden ? '' : cover.innerText, bar: document.querySelector('#says').textContent,
        title: document.querySelector('#title').textContent, sub: document.querySelector('#sub').textContent,
        frame: document.querySelector('#stage iframe:not(#own)')?.src || '', catch: !document.querySelector('#catch').hidden}; }"""


class Party(unittest.TestCase):
    settings = {}

    @classmethod
    def setUpClass(cls):
        cls.gateway = Gateway()
        cls.addClassCleanup(cls.gateway.close)
        cls.world = fakes.World()
        cls.addClassCleanup(cls.world.close)
        env = {"SPHERE_AUTH_PUBLIC_KEY_FILE": str(cls.gateway.folder / "signing.pub"), "ANIMEVIEWER_HOSTNAME": NAMES["anime"], "ANIMEVIEWER_WATCH_HOST": NAMES["watch"]}
        with unittest.mock.patch.dict(os.environ, env):
            cls.site = run.Site(cls.world, **cls.settings)
        cls.addClassCleanup(cls.site.close)
        (Path(cls.site.data) / "sphere.config.json").write_text(json.dumps({"allowedGithubIds": [int(OWNER)]}), "utf-8")
        time.sleep(1.5)
        cls.gateway.up.update({NAMES["anime"]: (cls.site.port, NAMES["anime"]), NAMES["watch"]: (cls.site.port, NAMES["watch"])})
        cls.west = None
        if (WEST / "tests" / "page_server.py").is_file():
            cls.west = subprocess.Popen([WEST_PYTHON, str(WEST / "tests" / "page_server.py")], stdout=subprocess.PIPE, text=True,
                                        env={**os.environ, "WESTVIEWER_WATCH_HOST": NAMES["watch"], "PYTHONDONTWRITEBYTECODE": "1"})
            cls.addClassCleanup(cls.west.kill)
            cls.gateway.up[NAMES["west"]] = (json.loads(cls.west.stdout.readline())["port"], "west.test")
        cls.browser = PLAYWRIGHT.chromium.launch(channel=os.environ.get("BROWSER_CHANNEL") or None, args=[
            "--autoplay-policy=no-user-gesture-required", "--mute-audio", "--ignore-certificate-errors", "--host-resolver-rules=" + ", ".join(
                f"MAP {n}:443 127.0.0.1:{cls.gateway.port}" for n in (*NAMES.values(), "player.test"))])
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.world.reset()
        self.gateway.seen.clear()
        self.owner = self.device(owner=True)
        self.addCleanup(self.over)

    def over(self):
        with contextlib.suppress(Exception):
            self.owner.evaluate("async () => {}")
            page = self.owner.context.new_page()
            page.goto(f"https://{NAMES['anime']}/")
            page.evaluate("""async h => { const d = await (await fetch(h, {credentials: 'include'})).json();
                await fetch(h, {method: 'POST', credentials: 'include', headers: {'Content-Type': 'text/plain'}, body: JSON.stringify({op: 'end', tab: 'cleaning-up', key: d.key})}); }""",
                          f"https://{NAMES['watch']}/host")

    def device(self, owner=False, **options):
        context = self.browser.new_context(ignore_https_errors=True, viewport={"width": 1280, "height": 800}, permissions=["clipboard-read", "clipboard-write"], **options) \
            if "viewport" not in options else self.browser.new_context(ignore_https_errors=True, **options)
        self.addCleanup(context.close)
        if owner:
            context.add_cookies([{"name": "sphere", "value": "owner", "domain": ".party.test", "path": "/", "secure": True, "httpOnly": True, "sameSite": "Lax"}])
        return self.tab(context)

    def tab(self, context):
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if "Content Security Policy" in m.text and "frame-ancestors" not in m.text else None)
        self.addCleanup(lambda: self.assertEqual(errors, []))
        return page

    # ---- the owner ----
    def anime(self, episode=1, page=None):
        page = page or self.owner
        page.goto(f"https://{NAMES['anime']}/show/1?ep={episode}")
        return self.plays(episode, page)

    def plays(self, episode, page=None):
        return self.until(lambda: page_state(page or self.owner), lambda s: s["ep"] == episode and s["t"] > 0.2 and not s["paused"] and not s["veil"], 25)

    def film(self, page=None, query="", path="/watch/movie/tt0000002"):
        page = page or self.owner
        page.goto(f"https://{NAMES['west']}{path}{query}")
        page.wait_for_selector("#player iframe")

    def start(self, page=None):
        page = page or self.owner
        page.click(".pty-btn")
        page.click(".pty [data-do=start]")
        page.wait_for_selector(".pty input")
        link = page.input_value(".pty input")
        self.assertEqual(page.evaluate("navigator.clipboard.readText()"), link)
        page.keyboard.press("Escape")
        return link

    def video(self, js, page=None):
        return (page or self.owner).evaluate(f"() => {{ const v = {run.VIDEO}; {js} }}")

    def player(self, page):
        """The stand-in player in this page (west, or a guest)."""
        return next(f for f in page.frames if "player.test" in f.url)

    # ---- the guests ----
    def guest(self, link, tap=True, **options):
        page = self.device(**options)
        page.goto(link)
        if tap:
            page.click("#tap", timeout=15000)
        return page

    def until(self, look, what, seconds=12, why=""):
        end = time.time() + seconds
        while True:
            s = look()
            if what(s):
                return s
            if time.time() > end:
                self.fail(f"{why or 'not reached'} after {seconds} s: {s}")
            self.owner.wait_for_timeout(60)

    def sees(self, guest, what, seconds=12, why=""):
        return self.until(lambda: guest.evaluate(GUEST), what, seconds, why)

    def together(self, *guests, within=0.35, seconds=15):
        """Everyone's picture is at the owner's place, as near as asking one page after another can tell."""
        for g in guests:
            def off():
                began = time.time()
                before, theirs = self.video("return v.currentTime"), g.evaluate(GUEST)["t"]
                after = self.video("return v.currentTime")
                return {"off": (theirs or 0) - (before + after) / 2, "took": time.time() - began, "at": theirs, "owner": after}
            self.until(off, lambda s: s["took"] < 0.3 and abs(s["off"]) < within, seconds, "together")

    # ---- anime ----
    def test_two_guests_follow_everything(self):
        self.anime()
        link = self.start()
        self.assertRegex(link, r"^https://watch\.party\.test/#[\w-]{32}$")
        one = self.guest(link)
        self.sees(one, lambda s: s["title"] == "Recorded Show" and s["sub"] == "Episode 1" and s["paused"] is False)
        self.video("v.currentTime = 40")
        two = self.guest(link)                                           # late
        self.sees(two, lambda s: s["t"] > 40)
        self.together(one, two)
        self.video("v.pause()")
        began = time.time()
        for g in (one, two):
            self.sees(g, lambda s: s["paused"] and s["says"] == "Paused", 3)
        self.assertLess(time.time() - began, 2)
        self.together(one, two, within=0.12)
        self.video("v.currentTime = 80")                                 # moved while paused
        self.together(one, two, within=0.12)
        self.video("v.play()")
        for g in (one, two):
            self.sees(g, lambda s: s["paused"] is False and s["t"] > 80 and not s["says"])
        self.together(one, two)
        self.owner.click("#next")                                        # the same link goes on with the next episode
        self.plays(2)
        for g in (one, two):
            self.sees(g, lambda s: s["sub"] == "Episode 2" and s["paused"] is False and s["t"] < 60, 20)
        self.together(one, two)
        self.until(lambda: self.owner.evaluate("document.querySelector('.pty-btn .lbl').textContent"), lambda s: s == "Party (2)")

    def test_speed(self):
        self.anime()
        g = self.guest(self.start())
        self.video("v.playbackRate = 1.5")
        self.sees(g, lambda s: s["t"] > 5)
        self.together(g)

    def test_a_guest_steers_nothing(self):
        self.anime()
        g = self.guest(self.start())
        self.sees(g, lambda s: s["t"] and s["t"] > 1)
        player = g.frame_locator("#own")
        for control in ("#seek", "#play", "#back", "#forward", "#settings"):
            self.assertFalse(player.locator(control).is_visible(), control)
        for control in ("#fullscreen",):
            self.assertTrue(player.locator(control).count())
        player.locator("video").click(position={"x": 300, "y": 200})
        for key in ("Space", "ArrowRight", "k", "l", "0"):
            g.keyboard.press(key)
        g.wait_for_timeout(500)
        self.together(g)
        self.assertFalse(g.evaluate(GUEST)["paused"])
        self.assertFalse(self.video("return v.paused"))

    def test_reload_away_back(self):
        self.anime(2)
        g = self.guest(self.start())
        self.video("v.currentTime = 30")
        self.sees(g, lambda s: s["t"] > 30)
        self.owner.wait_for_timeout(6000)                                 # the place is kept every 5 s
        said = []
        self.owner.reload()
        self.until(lambda: said.append(g.evaluate(GUEST)["says"]) or page_state(self.owner), lambda s: s["ep"] == 2 and s["t"] > 1 and not s["paused"], 20)
        self.sees(g, lambda s: s["paused"] is False and not s["says"])
        self.together(g)
        self.owner.goto("about:blank")
        gone = time.time()
        try:
            s = self.sees(g, lambda s: "stepped away" in s["says"], 10)
        except AssertionError:
            print([(round(x["at"] - gone, 2), x["method"], x["op"]) for x in self.gateway.seen if x["path"] == "/host"])
            raise
        self.assertRegex(s["says"], r"ends if they are not back in 15 min")
        self.assertTrue(g.evaluate(GUEST)["paused"])
        self.anime(3)
        self.sees(g, lambda s: s["sub"] == "Episode 3" and s["paused"] is False and not s["says"], 20)
        self.together(g)

    def test_end(self):
        self.anime()
        link = self.start()
        g = self.guest(link)
        self.sees(g, lambda s: s["t"] and s["t"] > 1)
        self.owner.click(".pty-btn")
        self.owner.click(".pty [data-do=end]")
        self.sees(g, lambda s: "is over" in s["says"], 5)
        self.assertEqual(len(g.query_selector_all("iframe")), 0)
        late = self.guest(link, tap=False)
        self.sees(late, lambda s: "is over" in s["says"])
        self.assertFalse(late.evaluate("[...document.querySelectorAll('button')].some(b => b.offsetParent)"))
        self.assertNotEqual(self.start(), link)
        self.sees(self.guest(link, tap=False), lambda s: "is over" in s["says"])

    def test_another_tab_takes_it_and_gives_it_back(self):
        self.anime()
        g = self.guest(self.start())
        self.sees(g, lambda s: s["t"] and s["t"] > 1)
        other = self.tab(self.owner.context)
        self.anime(3, other)
        self.sees(g, lambda s: s["sub"] == "Episode 3" and s["paused"] is False, 20)
        other.close()
        self.sees(g, lambda s: s["sub"] == "Episode 1" and s["paused"] is False and not s["says"], 25)
        self.together(g)

    def test_the_player_closed_and_another_opened(self):
        self.anime()
        g = self.guest(self.start())
        self.sees(g, lambda s: s["t"] and s["t"] > 1)
        self.owner.click("#closePlayer")
        self.sees(g, lambda s: s["says"] == "Paused", 3)
        self.owner.wait_for_timeout(5000)
        self.assertEqual(g.evaluate(GUEST)["says"], "Paused")             # not yet "stepped away"
        self.owner.click('#eps [data-ep="2"]')
        self.sees(g, lambda s: s["sub"] == "Episode 2" and s["paused"] is False and not s["says"], 20)
        self.together(g)
        self.owner.click("#closePlayer")
        self.sees(g, lambda s: "stepped away" in s["says"], 20)

    def test_a_browser_without_cookies_is_told(self):
        self.anime()
        page = self.device()
        page.route("**/state*", lambda r: r.fulfill(status=404, body="Not found"))   # what a guest without the cookie gets
        page.goto(self.start())
        self.sees(page, lambda s: "cookies" in s["says"], 15)

    def test_the_wrong_links(self):
        self.anime()
        link = self.start()
        self.sees(self.guest(link.split("#")[0], tap=False), lambda s: "not complete" in s["says"])
        self.sees(self.guest(link[:-32] + "A" * 32, tap=False), lambda s: "is over" in s["says"])

    def test_what_a_guest_reaches(self):
        self.anime()
        link = self.start()
        g = self.guest(link)
        self.sees(g, lambda s: s["t"] and s["t"] > 1)
        got = g.evaluate("""async () => { const out = {}; for (const p of ['/api/progress', '/api/me', '/api/home', '/show/1', '/index.html', '/tv.apk', '/host', '/m/AAAAAAAAAAAA/AAAAAAAAAAAA', '/healthz'])
            out[p] = (await fetch(p)).status; return out; }""")
        self.assertEqual(set(got.values()), {404}, got)
        old = self.owner.evaluate("session.source.url")
        self.assertEqual(g.evaluate("async u => (await fetch(u)).status", old), 200)
        self.owner.click("#next")
        self.plays(2)
        self.sees(g, lambda s: s["sub"] == "Episode 2")
        self.assertEqual(g.evaluate("async u => (await fetch(u)).status", old), 404)
        # The link stays between the page and its owner.
        token = link.split("#")[1]
        self.assertFalse([s for s in self.gateway.seen if token in s["path"] or token in (s["referer"] or "")])
        self.assertNotIn(token, self.site.text())
        self.assertFalse(g.evaluate("document.cookie"))

    def test_a_phone(self):
        self.anime()
        g = self.guest(self.start(), **run.PHONE)
        self.sees(g, lambda s: s["paused"] is False and s["t"] > 1)
        self.together(g)
        self.assertLessEqual(g.evaluate("document.documentElement.scrollWidth"), 390)
        shot(g, "guest-phone")
        self.video("v.pause()")
        self.sees(g, lambda s: s["says"] == "Paused")
        shot(g, "guest-phone-paused")
        phone = self.device(owner=True, **run.PHONE)
        self.anime(1, phone)
        phone.click(".pty-btn")
        phone.wait_for_selector(".pty")
        self.until(lambda: phone.inner_text(".pty"), lambda s: "another window" in s)
        box = phone.locator(".pty").bounding_box()
        self.assertTrue(box["x"] >= 0 and box["x"] + box["width"] <= 390 and box["y"] >= 0 and box["y"] + box["height"] <= 844, box)
        shot(phone, "owner-phone")
        self.assertEqual(self.sees(g, lambda s: True)["says"], "Paused")   # the phone did not take the party over by opening a player
        phone.click(".pty [data-do=start]")
        self.sees(g, lambda s: s["paused"] is False, 10)

    def test_a_private_link_button_is_not_for_others(self):
        page = self.device(owner=True)
        page.route("**/api/progress*", lambda r: r.fulfill(json={"writable": False, "entries": {}}))
        self.anime(1, page)
        page.wait_for_timeout(500)
        self.assertEqual(page.locator(".pty-btn").count(), 0)

    def test_a_restart_of_the_site(self):
        self.anime()
        g = self.guest(self.start())
        self.sees(g, lambda s: s["t"] and s["t"] > 2)
        self.owner.wait_for_timeout(1000)
        self.site.stop()
        self.owner.wait_for_timeout(1500)
        self.site.start()
        self.sees(g, lambda s: s["paused"] is False and not s["bar"] and not s["says"], 40)
        self.together(g, seconds=40)

    # ---- west ----
    def need_west(self):
        if not self.west:
            self.skipTest("no west checkout")

    def near(self, guest, within=2.5, seconds=15):
        def off():
            try:
                return self.player(guest).evaluate("now()") - self.player(self.owner).evaluate("now()")
            except StopIteration:
                return 999
        return self.until(off, lambda s: abs(s) < within, seconds, "near")

    def test_west_to_anime_and_back(self):
        self.need_west()
        self.film()
        link = self.start()
        g = self.guest(link)
        self.sees(g, lambda s: s["title"] == "A Film" and s["frame"].startswith("https://player.test/movie/tt0000002?startAt="))
        self.near(g, 5)   # the first head start is a guess
        g.wait_for_timeout(3000)
        self.player(self.owner).evaluate("go(1200)")
        self.sees(g, lambda s: "startAt=120" in s["frame"], 8)
        self.near(g)
        shot(self.owner, "owner-west")
        self.player(self.owner).evaluate("go(null, false)")
        self.sees(g, lambda s: s["says"] == "Paused" and not s["frame"], 5)
        self.player(self.owner).evaluate("go(null, true)")
        self.near(g)
        self.sees(g, lambda s: s["bar"] == "In step to a few seconds")
        self.film(path="/watch/series/tt0000001/1/1")
        self.sees(g, lambda s: s["title"] == "A Show" and "/tv/tt0000001/1/1" in s["frame"], 15)
        self.anime()
        self.sees(g, lambda s: s["title"] == "Recorded Show" and s["paused"] is False and not s["frame"], 20)
        self.together(g)
        self.film()
        self.sees(g, lambda s: s["title"] == "A Film" and s["frame"], 20)
        self.near(g)
        self.assertIsNone(next((s for s in self.gateway.seen if s["host"] == "player.test" and s["referer"]), None))

    def test_a_guest_who_falls_behind_catches_up(self):
        self.need_west()
        self.film()
        g = self.guest(self.start())
        self.near(g, 5)
        g.wait_for_timeout(3000)
        self.player(g).evaluate("go(null, false)")
        g.wait_for_timeout(9000)
        s = self.sees(g, lambda s: s["catch"] and "behind" in s["bar"], 40)
        g.click("#catch")
        self.near(g)
        self.sees(g, lambda s: not s["catch"])

    def test_a_player_that_says_nothing(self):
        self.need_west()
        self.film(query="?p=silent")
        self.owner.click(".pty-btn")
        self.until(lambda: self.owner.inner_text(".pty"), lambda s: "does not say where you are" in s)
        self.owner.keyboard.press("Escape")
        g = self.guest(self.start())
        self.sees(g, lambda s: "/silent/" in s["frame"] and s["bar"] == "This player cannot be kept in step")
        self.owner.click(".pty-btn")
        self.owner.click(".pty [data-do=hold]")
        self.sees(g, lambda s: s["bar"] == "Paused. Pause yours too." and s["frame"])

    def test_live(self):
        self.need_west()
        self.film(path="/sports/watch/7")
        g = self.guest(self.start())
        self.sees(g, lambda s: s["title"] == "A Game" and s["frame"].endswith("/live/one") and "Live" in s["bar"])
        self.owner.click(".pty-btn")
        self.owner.click(".pty [data-do=hold]")
        self.sees(g, lambda s: s["says"] == "Paused" and not s["frame"])
        self.owner.click(".pty [data-do=hold]")
        self.sees(g, lambda s: s["frame"].endswith("/live/one"))
        self.owner.keyboard.press("Escape")
        self.owner.click("#srvBtn")
        self.owner.click(".sheet .prov[data-k='1']")
        self.sees(g, lambda s: s["frame"].endswith("/live/two"))


class Short(Party):
    """With minutes that last seconds."""
    settings = {"watch_party.HOST_GONE": 8, "watch_party.LONGEST": 45}

    def test_gone_for_good(self):
        self.anime()
        link = self.start()
        g = self.guest(link)
        self.sees(g, lambda s: s["t"] and s["t"] > 1)
        self.owner.goto("about:blank")
        self.sees(g, lambda s: "stepped away" in s["says"], 10)
        self.sees(g, lambda s: "is over" in s["says"], 12)
        self.anime()                                                     # back too late: a player is no party
        self.owner.wait_for_timeout(6000)
        self.sees(self.guest(link, tap=False), lambda s: "is over" in s["says"])

    def test_the_longest(self):
        self.anime()
        g = self.guest(self.start())
        self.sees(g, lambda s: "is over" in s["says"], 60)
        self.until(lambda: self.owner.evaluate("document.querySelector('.pty-btn .lbl').textContent"), lambda s: s == "Watch party")


for name in [n for n in vars(Party) if n.startswith("test_")]:
    setattr(Short, name, None)


def page_state(page):
    try:
        return page.evaluate(run.STATE)
    except Exception:   # noqa: BLE001 - it is on its way to another page
        return {"ep": None, "t": 0, "paused": True, "veil": ""}


def shot(page, name):
    if os.environ.get("PARTY_SHOTS"):
        page.screenshot(path=str(Path(os.environ["PARTY_SHOTS"]) / f"{name}.png"))


if __name__ == "__main__":
    with sync_playwright() as PLAYWRIGHT:
        done = unittest.main(exit=False, failfast="--all" not in sys.argv, argv=[a for a in sys.argv if a != "--all"]).result
    sys.exit(not done.wasSuccessful())
