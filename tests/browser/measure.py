"""How long from pressing an episode to the picture moving, measured the same way on any version of the site.

    <python with playwright> tests/browser/measure.py [runs]                 the stand-ins of fakes.py, with waits like the real ones
    <python with playwright> tests/browser/measure.py --live <address> ...   a test copy that is already running: each
                                                                             address is a page with an episode list

The settings of run.py apply (ANIME_REPO, ANIMDL_DIR, ANIME_PYTHON). Prints one JSON line per situation."""
import json
import statistics
import sys
import time

from playwright.sync_api import sync_playwright

import fakes
import run

# Seen on the real site on 24 December 2026: a page 0.3 s, a source's playlist 0.14 to 0.82 s.
WAITS = dict(zip(fakes.CDNS, (0.4, 0.2, 0.8, 0.3, 0.5, 0.2, 0.6, 0.3)))
PRESS = """n => { window.pressed = performance.now(); document.querySelector(`#eps [data-ep="${n}"]`).click(); }"""
SHOWN = f"""() => {{ try {{ const v = {run.VIDEO}; return v.readyState > 2 && !v.paused && v.currentTime > window.fromHere && veil.hidden
    ? (performance.now() - window.pressed) / 1000 : false; }} catch (e) {{ return false; }} }}"""


def press(page, episode):
    page.evaluate("window.fromHere = 0.05")
    page.evaluate(PRESS, episode)
    return round(page.wait_for_function(SHOWN, polling=30, timeout=120_000).json_value(), 2)


def tell(what, times):
    print(json.dumps({"situation": what, "median": round(statistics.median(times), 2), "times": times}), flush=True)


def with_fakes(browser, runs):
    world = fakes.World(page_wait=0.3)
    site = run.Site(world)
    try:
        for what, dead in (("all sources answer", ()), ("three of eight are dead", ("icarus", "cloudflare", "vault-6"))):
            times = []
            for n in range(runs):
                site.stop()   # nothing remembered from the run before
                site.start()
                world.reset()
                for name, wait in WAITS.items():
                    world.ways[name].update(wait=wait, piece_wait=0.15, **({"master": "hang"} if name in dead else {}))
                context = browser.new_context(viewport={"width": 1280, "height": 800})
                try:
                    page = context.new_page()
                    page.goto(site.url + "/show/1")
                    page.wait_for_selector("#eps [data-ep]")
                    page.wait_for_timeout(500)
                    times.append(press(page, 1 + n % fakes.EPISODES))
                finally:
                    context.close()
            tell(what, times)
    finally:
        site.close()
        world.close()


def live(browser, addresses):
    times = []
    for address in addresses:
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        try:
            page = context.new_page()
            page.goto(address)
            page.wait_for_selector("#eps [data-ep]", timeout=60_000)
            page.wait_for_timeout(1000)
            try:
                times.append(press(page, page.evaluate("current.episodes[0]")))
            except Exception as e:   # noqa: BLE001 - said, and the others are still measured
                print(json.dumps({"address": address, "failed": str(e)[:200], "says": page.evaluate("veil.textContent")}), flush=True)
        finally:
            context.close()
        time.sleep(5)   # polite to the source site
    if times:
        tell("live", times)


if __name__ == "__main__":
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--autoplay-policy=no-user-gesture-required", "--mute-audio"])
        try:
            if sys.argv[1:2] == ["--live"]:
                live(browser, sys.argv[2:])
            else:
                with_fakes(browser, int(sys.argv[1]) if len(sys.argv) > 1 else 5)
        finally:
            browser.close()
