"""Browser tests: the real page, player and server against a recorded source page and fake CDNs (fakes.py).

    <python with playwright> tests/browser/run.py [-v] [Player.test_name ...]

One headless browser, closed at the end. Settings (environment): ANIME_PYTHON (the server's Python, default
../animdl/.venv), BROWSER_CHANNEL (msedge where Playwright's own browser cannot play H.264), ANIMDL_DIR (default ../animdl), ANIME_REPO (the folder of the server.py under test, default this one).
Needs ffmpeg. Nothing leaves this PC."""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fakes  # noqa: E402

REPO = Path(os.environ.get("ANIME_REPO") or HERE.parent.parent)
ANIMDL = Path(os.environ.get("ANIMDL_DIR") or HERE.parent.parent.parent / "animdl")
PYTHON = os.environ.get("ANIME_PYTHON") or str(HERE.parent.parent.parent / "animdl" / ".venv" / "Scripts" / "python.exe")
PHONE = {"viewport": {"width": 390, "height": 844}, "device_scale_factor": 2, "is_mobile": True, "has_touch": True}
TV_AGENT = "Mozilla/5.0 (Linux; Android 9; AFTMM) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36 SphereTV/1.0"

# In the page: the player's video and what it shows.
VIDEO = "document.querySelector('#frame').contentWindow.document.querySelector('video')"
STATE = f"""() => {{ try {{ const v = {VIDEO}; return {{t: v.currentTime, paused: v.paused, ended: v.ended, ready: v.readyState,
    d: v.duration, rate: v.playbackRate, ep: current?.episode, source: current?.sources?.[current.sourceIndex]?.name || null,
    says: v.ownerDocument.querySelector('#status').textContent, veil: veil.hidden ? '' : veil.textContent}}; }} catch (e) {{ return {{t: 0, ep: current?.episode, veil: veil.hidden ? '' : veil.textContent}}; }} }}"""


def wait_for(page, expression, seconds=30, every=50):
    """What the expression gives once it is true. Not Playwright's wait_for_function: that evaluates text inside the
    page, which the site's Content-Security-Policy rightly refuses."""
    end = time.time() + seconds
    while not (value := page.evaluate(expression)):
        if time.time() > end:
            raise AssertionError(f"not true after {seconds} s: {expression}")
        page.wait_for_timeout(every)
    return value


class Site:
    """server.py in its own process, on a port and data folder that stay the same when it is started again."""

    def __init__(self, world, **settings):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.url, self.data = f"http://127.0.0.1:{self.port}", tempfile.mkdtemp(prefix="animeviewer-browser-")
        self.env = {**os.environ, "SPHERE_PG": "off", "SPHERE_LOG_STDOUT": "1", "ANIMEVIEWER_DATA": self.data, "ANIMDL_DIR": str(ANIMDL),
                    "NEWSMAP_DIR": self.data, "SPHERE_AUTH_DIR": self.data, "ANIMEVIEWER_NEWSMAP_URL": f"http://127.0.0.1:{world.newsmap}",
                    "TEST_SOURCE_SITE": f"http://127.0.0.1:{world.site}", "TEST_SETTINGS": json.dumps(settings), "PYTHONDONTWRITEBYTECODE": "1"}
        for name in ("DATABASE_URL", "DATABASE_POOL_URL", "SPHERE_PG_ENV", "ANIMEVIEWER_LOCAL_TOKEN_FILE"):
            self.env.pop(name, None)
        self.log = open(Path(self.data) / "test.log", "ab")
        self.process = None
        self.start()

    def start(self):
        self.process = subprocess.Popen([PYTHON, str(HERE / "serve.py"), str(REPO), str(self.port)], env=self.env,
                                        stdin=subprocess.DEVNULL, stdout=self.log, stderr=self.log)
        for _ in range(200):
            try:
                urllib.request.urlopen(self.url + "/healthz", timeout=2).read()
                return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("the site did not start:\n" + self.text()[-3000:])

    def stop(self):
        if self.process:   # a venv's python.exe on Windows is a launcher: end what it started too
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.process.pid)], capture_output=True, check=False)
            else:
                self.process.kill()
            self.process.wait(10)
            self.process = None

    def close(self):
        self.stop()
        self.log.close()
        shutil.rmtree(self.data, ignore_errors=True)

    def text(self):
        return (Path(self.data) / "test.log").read_text("utf-8", "replace")

    def ask(self, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        r = urllib.request.Request(self.url + path, data, {"Content-Type": "application/json"} if data else {})
        with urllib.request.urlopen(r, timeout=30) as got:
            return json.loads(got.read())


class Browser(unittest.TestCase):
    settings = {}
    context_options = {"viewport": {"width": 1280, "height": 800}}

    @classmethod
    def setUpClass(cls):
        cls.world = fakes.World()
        cls.addClassCleanup(cls.world.close)
        cls.site = Site(cls.world, **cls.settings)
        cls.addClassCleanup(cls.site.close)

    def setUp(self):
        self.world.reset()
        self.show = f"http://127.0.0.1:{self.world.site}/watch/{fakes.SHOW}/x"
        # A clean slate for each test: nothing watched yet.
        for key in self.site.ask("/api/progress")["entries"]:
            self.site.ask("/api/progress", {"entries": {key: {"gone": True, "updated": int(time.time() * 1000)}}})
        self.context = BROWSER.new_context(**self.context_options)
        self.addCleanup(self.context.close)
        self.page = self.open_page(self.context)

    def open_page(self, context):
        page = context.new_page()
        page.errors, page.asked = [], []
        page.on("pageerror", lambda e: page.errors.append(str(e)))
        page.on("request", lambda r: page.asked.append(r.url.replace(self.site.url, "")))
        self.addCleanup(lambda: self.assertEqual(page.errors, []))
        return page

    def open(self, path="/show/1", page=None):
        page = page or self.page
        page.goto(self.site.url + path)
        return page

    def pick(self, episode, page=None):
        (page or self.page).click(f'#eps [data-ep="{episode}"]')

    def state(self, page=None):
        return (page or self.page).evaluate(STATE)

    def until(self, what, seconds=15, page=None, why=""):
        """Waits for what(state) and gives that state."""
        end = time.time() + seconds
        while True:
            s = self.state(page)
            if what(s):
                return s
            if time.time() > end:
                self.fail(f"{why or 'not reached'} after {seconds} s: {s}")
            (page or self.page).wait_for_timeout(50)

    def playing(self, episode, at=0.2, seconds=20, page=None):
        return self.until(lambda s: s["ep"] == episode and s["t"] > at and not s["paused"] and not s["veil"], seconds, page, f"episode {episode} plays")

    def seek(self, seconds, page=None):
        (page or self.page).evaluate(f"t => {{ {VIDEO}.currentTime = t; }}", seconds)

    def another_device(self):
        context = BROWSER.new_context(**self.context_options)
        self.addCleanup(context.close)
        return self.open_page(context)

    def put_away(self, page=None):
        """What the page does when it is left: what it has to say goes out now."""
        (page or self.page).evaluate("() => { dispatchEvent(new Event('pagehide')); }")

    def entry(self):
        return self.site.ask("/api/progress")["entries"].get("a:1") or {}

    def saved(self, what, seconds=5):
        end = time.time() + seconds
        while True:
            e = self.entry()
            if e and not e.get("gone") and what(e):
                return e
            if time.time() > end:
                self.fail(f"not saved: {e}")
            time.sleep(0.1)

    def served(self):
        """The CDN whose video is playing (others may just have been checked)."""
        return [name for _, _, name, path in self.world.asked("cdn") if path.endswith(".ts")][-1]

    def frame(self, page=None):
        return (page or self.page).frame_locator("#frame")


class Timeout(Browser):
    """Alone with its short deadline: on a busy PC a good source may need longer than that."""
    settings = {"PLAY_DEADLINE": 1.5}

    def test_a_source_timeout_is_told_once_and_soon(self):
        for way in self.world.ways.values():
            way["master"] = "hang"
        self.open()
        began = time.time()
        self.pick(1)
        said = self.until(lambda s: s["veil"] and "Getting" not in s["veil"], 12, why="the page gives up")
        self.assertLess(time.time() - began, 6)
        self.assertIn("too long", said["veil"])
        self.assertNotIn("restarting", said["veil"])
        self.assertEqual(len([u for u in self.page.asked if u.startswith("/api/play?")]), 1)


class Bugs(Browser):
    """What the audit of 2026-12-24 found (with Timeout above)."""

    def test_the_source_that_last_worked_comes_first(self):
        self.open()
        self.pick(1)
        self.playing(1)
        self.page.click("#source")   # by hand: the second source
        second = self.until(lambda s: s["t"] > 0.2 and not s["veil"] and self.page.evaluate("current.sourceIndex") == 1)
        name = self.page.evaluate("sourceName(current.sources[1])")
        self.assertTrue(name)
        self.assertEqual(self.page.evaluate("library()['a:1'].src"), name)
        self.pick(2)
        self.playing(2)
        self.assertEqual(self.page.evaluate("sourceName(current.sources[current.sourceIndex])"), name, second)

    def test_the_next_episode_stays_in_fullscreen(self):
        self.open()
        self.pick(1)
        self.playing(1)
        self.page.mouse.move(400, 300)
        self.frame().locator("#fullscreen").click()
        full = "Boolean(document.querySelector('#frame').contentDocument.fullscreenElement)"
        wait_for(self.page, full)
        self.seek(fakes.SECONDS - 1.5)
        self.playing(2)
        self.assertTrue(self.page.evaluate(full), "still fullscreen on the next episode")

    def test_another_devices_newer_place_is_not_undone(self):
        self.open()
        self.pick(1)
        self.playing(1)
        self.seek(40)
        self.playing(1, 45.5)
        self.page.click("#closePlayer")
        self.put_away()
        self.saved(lambda e: e["time"] > 44)
        tv = self.another_device()
        self.open(page=tv)
        self.pick(1, tv)
        self.assertGreater(self.playing(1, page=tv)["t"], 40)
        self.seek(70, tv)
        self.playing(1, 75.5, page=tv)
        self.put_away(tv)
        self.saved(lambda e: e["time"] > 74)
        self.pick(1)                                            # the first page was open all along
        self.assertGreater(self.playing(1)["t"], 70)
        self.put_away()
        self.page.wait_for_timeout(500)
        self.assertGreater(self.entry()["time"], 70)

    def test_a_source_that_dies_mid_episode_is_replaced_at_the_same_place(self):
        self.world.horizon = 40                                 # the player buffers minutes ahead if it can
        self.open()
        self.pick(1)
        self.playing(1)
        first = self.page.evaluate("current.sourceIndex")
        served = self.served()
        self.world.ways[served]["piece"] = self.world.ways[served]["master"] = 403
        self.world.horizon = None
        self.seek(80)
        s = self.until(lambda s: s["t"] > 80.5 and not s["paused"] and not s["veil"], 60, why="another source goes on")
        self.assertLess(s["t"], 95)
        self.assertEqual(s["ep"], 1)
        self.assertNotEqual(self.page.evaluate("current.sourceIndex"), first)


class Playing(Browser):
    """One episode after another, on a desktop."""

    def test_resume_goes_on_where_it_was(self):
        self.open()
        self.pick(3)
        self.playing(3)
        self.seek(50)
        self.playing(3, 55.5)
        self.page.wait_for_timeout(300)
        self.page.goto(self.site.url + "/")
        self.page.click(".wide")
        s = self.playing(3, 50)
        self.assertLess(s["t"], 75)
        # nothing from the beginning was fetched to get there
        self.assertNotIn("seg000.ts", " ".join(r[3] for r in self.world.asked("cdn")[-3:]))

    def test_the_next_episode_is_ready_before_this_one_ends(self):
        self.open()
        self.pick(1)
        self.playing(1)
        self.seek(100)
        self.playing(1, 100.2)
        wait_for(self.page, "ahead && ahead.ep === 2")
        self.world.reset()
        self.page.evaluate(f"() => {{ {VIDEO}.playbackRate = {VIDEO}.defaultPlaybackRate = 1.5; {VIDEO}.volume = 0.4; }}")
        self.seek(fakes.SECONDS - 1)
        s = self.playing(2)
        self.assertEqual(self.world.asked("page"), [])          # its sources were already here
        self.assertEqual(s["rate"], 1.5)
        self.assertAlmostEqual(self.page.evaluate(VIDEO + ".volume"), 0.4)
        self.assertEqual(self.page.evaluate("library()['a:1'].ep"), 2)
        self.assertIn(1, self.page.evaluate("library()['a:1'].seen"))
        self.assertIn("ep=2", self.page.url)

    def test_a_dead_first_source_costs_no_wait(self):
        for name in ("icarus", "cloudflare", "vault-6"):
            self.world.ways[name]["master"] = "hang"
        self.open()
        began = time.time()
        self.pick(1)
        self.playing(1)
        self.assertLess(time.time() - began, 8)

    def test_a_source_that_hangs_mid_episode_is_given_up(self):
        self.world.horizon = 40                                 # the player buffers minutes ahead if it can
        self.open()
        self.pick(1)
        self.playing(1)
        served = self.served()
        self.world.ways[served]["piece"] = "hang"
        self.world.horizon = None
        self.seek(80)
        s = self.until(lambda s: s["t"] > 80.5 and not s["veil"], 45, why="another source goes on")
        self.assertLess(s["t"], 95)

    def test_all_sources_run_out_and_new_ones_are_asked_for_once(self):
        self.world.horizon = 40                                 # the player buffers minutes ahead if it can
        self.open()
        self.pick(1)
        self.playing(1)
        self.page.evaluate("current.rest")
        for way in self.world.ways.values():
            way["piece"] = way["master"] = 403
        self.world.reset_seen()
        self.world.horizon = None
        self.seek(80)
        s = self.until(lambda s: s["veil"] and "source" not in s["veil"].lower().replace("tap “source”", "") and "Getting" not in s["veil"]
                       and "Loading" not in s["veil"], 60, why="it says so")
        pages = [episode for _, _, episode in self.world.asked("page")]
        self.assertEqual(pages.count(1), 1)
        self.assertLessEqual(pages.count(2), 1)                  # the next episode, asked for ahead: not once per source
        self.assertNotIn("restarting", s["veil"])
        for way in self.world.ways.values():
            way["piece"] = way["master"] = "ok"
        self.page.click("#eps [data-ep='1']")
        self.assertGreater(self.playing(1, 70)["t"], 70)         # and the place was not lost

    def test_a_restart_of_the_site_does_not_stop_the_episode(self):
        self.world.horizon = 40                                 # the player buffers minutes ahead if it can
        self.open()
        self.pick(1)
        self.playing(1)
        first = self.page.evaluate("current.sourceIndex")
        self.site.stop()
        self.world.horizon = None
        self.seek(90)                                           # nothing of it is here yet
        self.page.wait_for_timeout(1500)
        self.site.start()
        s = self.until(lambda s: s["t"] > 90.5 and not s["paused"], 30, why="it goes on")
        self.assertLess(s["t"], 100)
        self.assertEqual(self.page.evaluate("current.sourceIndex"), first)   # the same source: its addresses were kept

    def test_a_long_outage_of_the_site_is_waited_out(self):
        """The site being away is not the sources' fault: none is given up, and the episode goes on by itself."""
        self.world.horizon = 40
        self.open()
        self.pick(1)
        self.playing(1)
        first = self.page.evaluate("current.sourceIndex")
        self.site.stop()
        self.world.horizon = None
        self.seek(90)
        self.page.wait_for_timeout(45_000)
        self.site.start()
        s = self.until(lambda s: s["t"] > 90.5 and not s["paused"], 30, why="it goes on")
        self.assertLess(s["t"], 100)
        self.assertEqual(self.page.evaluate("current.sourceIndex"), first)

    def test_subtitles_start_in_english_and_a_choice_is_kept(self):
        self.open()
        self.pick(1)
        self.playing(1)
        shown = """() => { const d = document.querySelector('#frame').contentDocument, c = d.querySelector('#captions');
            return c.options[c.selectedIndex].textContent; }"""
        wait_for(self.page, f"({shown})().startsWith('English')")
        self.page.evaluate("""() => { const c = document.querySelector('#frame').contentDocument.querySelector('#captions');
            c.value = 'off'; c.dispatchEvent(new Event('change')); }""")
        self.page.click("#next")
        self.playing(2)
        self.page.wait_for_timeout(2000)
        self.assertEqual(self.page.evaluate(shown), "Off")

    def test_closing_the_player_ends_it(self):
        self.open()
        self.pick(1)
        self.playing(1)
        self.page.click("#closePlayer")
        self.world.reset()
        self.page.wait_for_timeout(1500)
        self.assertEqual(self.world.asked("cdn"), [])
        self.assertTrue(self.page.evaluate("document.querySelector('#stageWrap').hidden"))
        self.pick(2)
        self.playing(2)


class Devices(Browser):
    """The same progress on every device (docs: watch_state.py, tests/progress-vectors.json)."""

    def test_a_report_that_could_not_be_sent_goes_out_at_the_next_visit(self):
        self.open()
        # As the version before answers during a deploy, so not to be taken for "never". In the page itself: a request
        # made while it closes passes Playwright's routes by.
        self.page.evaluate("""() => { const real = window.fetch;
            window.fetch = (u, o) => o?.method === 'POST' && String(u) === '/api/progress' ? Promise.resolve(new Response('{"error": "Bad progress"}', {status: 400})) : real(u, o); }""")
        self.pick(2)
        self.playing(2)
        self.seek(40)
        self.playing(2, 45.5)
        self.page.goto("about:blank")
        self.assertTrue(self.entry()["gone"] if self.entry() else True)
        self.open("/")
        e = self.saved(lambda e: e["ep"] == 2)
        self.assertGreater(e["time"], 44)
        wait_for(self.page, "outAll().length === 0")

    def test_a_paused_page_follows_the_other_device(self):
        self.open()
        self.pick(1)
        self.playing(1)
        self.seek(35)
        self.playing(1, 40.5)
        self.page.evaluate(VIDEO + ".pause()")
        self.put_away()
        self.saved(lambda e: e["time"] > 39)
        self.site.ask("/api/progress", {"events": [{"key": "a:1", "do": "play", "ep": 1, "t": 80, "d": 120, "sid": "other", "n": 1, "age": 0}]})
        self.page.evaluate("pullProgress(0)")
        s = self.until(lambda s: s["t"] > 79)
        self.assertTrue(s["paused"])

    def test_a_late_answer_from_the_server_does_not_cost_the_place(self):
        """The page does not know that another device went on, and hears it only after the picture has started."""
        self.open()
        self.pick(1)
        self.playing(1)
        self.seek(35)
        self.playing(1, 40.5)
        self.page.click("#closePlayer")
        self.page.evaluate("sendOut()")
        self.saved(lambda e: e["time"] > 39)
        self.site.ask("/api/progress", {"events": [{"key": "a:1", "do": "play", "ep": 1, "t": 80, "d": 120, "sid": "other", "n": 1, "age": 0}]})
        # Slow only for the answer (in the page, so that nothing else waits for it).
        self.page.evaluate("""() => { const real = window.fetch;
            window.fetch = (u, o) => String(u).startsWith('/api/progress') && !o?.method ? new Promise(r => setTimeout(r, 6000)).then(() => real(u, o)) : real(u, o); }""")
        self.pick(1)
        self.assertLess(self.playing(1)["t"], 50)
        self.until(lambda s: s["t"] > 79, 12, why="it goes to the newer place")
        self.page.evaluate("sendOut()")
        self.page.wait_for_timeout(500)
        self.assertGreaterEqual(self.entry()["time"], 79)

    def test_removed_on_one_device_is_removed_on_the_other(self):
        self.open()
        self.pick(1)
        self.playing(1, 6)
        self.put_away()
        self.saved(lambda e: e["ep"] == 1)
        tv = self.another_device()
        self.open("/", tv)
        tv.hover(".wide")
        tv.click("[data-drop]")
        self.put_away(tv)
        tv.wait_for_timeout(500)
        self.assertTrue(self.entry()["gone"])
        self.page.goto(self.site.url + "/")
        wait_for(self.page, "!library()['a:1']")

    def test_what_the_page_of_before_kept_on_the_device_is_handed_over(self):
        old = {"a:77": {"id": 77, "url": None, "name": "Other show", "cover": "", "banner": "", "seen": [1], "ep": 2, "dub": False,
                        "time": 60, "duration": 120, "updated": int(time.time() * 1000) - 60_000}}
        self.context.add_init_script("if (!localStorage.getItem('test')) { localStorage.setItem('test', '1'); localStorage.setItem('anime.library', %s); }"
                                     % json.dumps(json.dumps(old)))
        self.open("/")
        wait_for(self.page, "read('anime.sync', '') === 2")
        got = self.site.ask("/api/progress")["entries"]["a:77"]
        self.assertEqual((got["ep"], got["time"], got["seen"], got["name"]), (2, 60, [1], "Other show"))
        wait_for(self.page, "library()['a:77']?.places?.['2']?.[0] === 60")

    def test_after_the_last_episode_it_says_so(self):
        self.open()
        last = wait_for(self.page, "current?.episodes?.at(-1)")
        self.pick(last)
        self.playing(last)
        self.seek(fakes.SECONDS - 2)
        wait_for(self.page, "library()['a:1'].caught === true")
        self.put_away()
        self.assertTrue(self.saved(lambda e: last in e["seen"])["caught"])


class Phone(Browser):
    context_options = PHONE

    def test_the_player_fits_and_plays(self):
        self.open()
        self.page.tap('#eps [data-ep="1"]')
        self.playing(1)
        box = self.page.evaluate("(() => { const r = document.querySelector('#stage').getBoundingClientRect(); return [r.left, r.width, r.height]; })()")
        self.assertEqual((box[0], box[1]), (0, 390))
        self.assertAlmostEqual(box[2] / box[1], 9 / 16, delta=0.03)
        self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), 390)
        for button in ("#prev", "#next", "#closePlayer"):
            r = self.page.locator(button).bounding_box()
            self.assertTrue(r["x"] >= 0 and r["x"] + r["width"] <= 390 and r["height"] >= 32, (button, r))
        self.page.tap("#next")
        self.playing(2)


class Remote(Browser):
    """A TV browser and its remote: arrows, OK, Back."""
    context_options = {"viewport": {"width": 1920, "height": 1080}, "user_agent": TV_AGENT}

    def key(self, name, wait=250):
        self.page.keyboard.press(name)
        self.page.wait_for_timeout(wait)

    def in_player(self):
        return self.page.evaluate("document.activeElement.id === 'frame'")

    def test_an_episode_with_the_remote_alone(self):
        self.open()
        wait_for(self.page, "document.activeElement && document.activeElement.id === 'playMain'", 8)
        self.key("Enter")
        self.playing(1)
        self.assertTrue(self.in_player())
        self.key("ArrowRight")
        self.playing(1, 9.5)                                    # 10 s on
        self.key("Enter")
        self.assertTrue(self.state()["paused"])
        self.key("Enter")
        self.assertFalse(self.state()["paused"])
        self.key("ArrowUp")                                     # the bar over the picture: Next
        self.assertEqual(self.page.evaluate("document.activeElement.id"), "next")
        self.key("Enter")
        self.playing(2)
        self.assertTrue(self.in_player())
        self.key("ArrowDown")                                   # the player's own buttons
        self.assertEqual(self.page.evaluate("document.querySelector('#frame').contentDocument.activeElement.id"), "play")
        self.key("Escape")
        self.assertIsNotNone(self.state()["ep"])                 # Back lets go of the buttons first
        self.key("Escape")
        wait_for(self.page, "document.querySelector('#stageWrap').hidden")

    def test_the_remote_still_works_after_a_source_changed_by_itself(self):
        self.world.horizon = 40                                 # the player buffers minutes ahead if it can
        self.open()
        self.pick(1)
        self.playing(1)
        served = self.served()
        self.world.ways[served]["piece"] = self.world.ways[served]["master"] = 403
        self.world.horizon = None
        self.seek(80)
        self.until(lambda s: s["t"] > 80.5 and not s["veil"] and not s["paused"], 60)
        self.assertTrue(self.in_player())
        self.key("Enter")
        self.assertTrue(self.state()["paused"])


if __name__ == "__main__":
    with sync_playwright() as p:
        BROWSER = p.chromium.launch(channel=os.environ.get("BROWSER_CHANNEL") or None, args=["--autoplay-policy=no-user-gesture-required", "--mute-audio"])
        try:
            done = unittest.main(exit=False).result
        finally:
            BROWSER.close()
    sys.exit(not done.wasSuccessful())
