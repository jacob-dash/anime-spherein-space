"""One watch party: what the owner is playing, and the people who follow it with a link.

The owner's player page (anime's own or west's, web/party.js) says what is playing and where; guests on the watch host
read it. Nothing else crosses over: a guest cannot change anything, and reaches only the media named here. One party at
a time, held in memory and kept in the database (server.py gives `load` and `save`) so that a restart does not end it.

It ends when the owner says so, HOST_GONE after the owner's player was last open, or LONGEST after it began. Its token
is then worthless for good."""
import hashlib
import hmac
import re
import secrets
import threading
import time
from urllib.parse import urlsplit

HOST_GONE = 15 * 60       # the owner's player closed for this long ends the party
LONGEST = 12 * 3600       # and so does this much time, whatever happens
SILENT = 15               # a player that says nothing for this long while playing has gone (it reports every 5 s)
SILENT_PAUSED = 80        # a paused one in a background tab: browsers let its timers run once a minute
LEAVING = 4               # a page that said goodbye may be reloading or changing episode
GUEST_GONE = 45           # a guest asks at least every 25 s
GUESTS = 6                # measured: see README, "Watch party"
SAME_ADDRESS = 3          # of them behind one address, so that one person cannot take every place
KEY_LIFE = 15 * 60        # a page's right to steer, asked for again with the owner's session
KEYS = 40
JUMP = {"file": 0.3, "embed": 2.5}   # guests are told of a place that is off by more than this (seconds)

FILE_URL = re.compile(r"/m/([\w-]{12})/[\w-]{12}")
REFERRERS = ("no-referrer", "origin", "strict-origin", "strict-origin-when-cross-origin")
TOKEN = re.compile(r"[\w-]{32}")
NAME = re.compile(r"[\w-]{8,40}")


def text(value, most):
    return re.sub(r"[\x00-\x1f\x7f]", " ", value)[:most].strip() if isinstance(value, str) else ""


def amount(value, low, high, other):
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and value == value
    return min(high, max(low, value)) if ok else other


def clean_media(sent):
    """What the owner's page says is playing, with only the known fields, or None when it is not right."""
    if not isinstance(sent, dict):
        return None
    out = {"kind": sent.get("kind"), "title": text(sent.get("title"), 200), "sub": text(sent.get("sub"), 200)}
    url = sent.get("url")
    if not isinstance(url, str) or len(url) > 1000:
        return None
    if out["kind"] == "file":
        m = FILE_URL.fullmatch(url)
        if not m:
            return None
        tracks = []
        for t in (sent.get("tracks") if isinstance(sent.get("tracks"), list) else [])[:60]:
            own = FILE_URL.fullmatch(t["url"]) if isinstance(t, dict) and isinstance(t.get("url"), str) else None
            if own and own[1] == m[1]:   # the same source's
                tracks.append({"url": t["url"], "label": text(t.get("label"), 80), "language": text(t.get("language"), 40)})
        return {**out, "url": url, "hls": sent.get("hls") is True, "tracks": tracks}
    if out["kind"] == "embed":
        try:
            u = urlsplit(url)
            if u.scheme != "https" or not u.hostname or "@" in u.netloc or re.search(r"[\x00-\x20\x7f\"<>\\]", url):
                return None
        except ValueError:
            return None
        return {**out, "url": url, "live": sent.get("live") is True, "sandbox": text(sent.get("sandbox"), 200),
                "referrer": sent["referrer"] if sent.get("referrer") in REFERRERS else "no-referrer"}
    return None


class NotYet(Exception):
    """The database has not yet said whether a party goes on: neither "no party" nor a new one then."""


class Party:
    def __init__(self, load=lambda: None, save=lambda doc: None):
        self.load, self.save, self.loaded = load, save, False
        self.news = threading.Condition(threading.RLock())
        self.now = None      # the party: see start()
        self.guests = {}     # guest id -> (when last heard of, address)
        self.turns = {}      # guest id -> their newest question: it ends the one before, so each holds one thread
        self.keys = {}       # key -> (until when, the browser it was given to)
        self.saved = 0.0
        self.boot, self.count = secrets.token_urlsafe(6), 0

    # ---- its life ----
    def open(self):
        """Once, before anything else: the party of before a restart. Raises what `load` does."""
        doc = self.load()
        with self.news:
            if isinstance(doc, dict) and TOKEN.fullmatch(str(doc.get("token"))) and isinstance(doc.get("secret"), str):
                self.now = doc
            self.loaded = True

    def current(self):
        """The party going on, or None. Called with the lock held."""
        if not self.loaded:
            raise NotYet
        p = self.now
        if p and (time.time() - p["seen"] > HOST_GONE or time.time() - p["born"] > LONGEST):
            self.finish()
        return self.now

    def finish(self):
        self.now = None
        self.guests.clear()
        self.turns.clear()
        self.changed()

    def changed(self):
        """Tells the guests who are waiting, and the database."""
        self.count += 1
        self.saved = time.time()
        self.news.notify_all()
        self.save(self.now)

    # ---- the owner ----
    def key_for(self, browser):
        with self.news:
            now = time.time()
            self.keys = {k: v for k, v in list(self.keys.items())[-KEYS:] if v[0] > now}
            key = secrets.token_urlsafe(32)
            self.keys[key] = (now + KEY_LIFE, browser)
            return key

    def browser_of(self, key):
        with self.news:
            found = self.keys.get(key) if isinstance(key, str) else None
            return found[1] if found and found[0] > time.time() else None

    def for_owner(self, browser, tab=""):
        with self.news:
            p = self.current()
            if not p:
                return {"on": False}
            return {"on": True, "token": p["token"], "guests": len(self.present()), "most": GUESTS, "here": bool(tab) and p["tab"] == tab,
                    "mine": p["browser"] == browser, "away": self.status(p, time.time()) == "away", "ends": round(p["born"] + LONGEST - time.time())}

    def steer(self, browser, sent):
        """What the owner's page asks. op: start | end | leave | play (here it plays; take: also from another browser)."""
        op, tab, n = sent.get("op"), sent.get("tab"), amount(sent.get("n"), 0, 1e12, 0)   # n: a tab's words are numbered
        if not isinstance(tab, str) or not NAME.fullmatch(tab):
            raise ValueError("tab")
        with self.news:
            p, now = self.current(), time.time()
            if p and p["tab"] == tab and n < p["n"]:   # it comes late: a newer word of this tab was heard already
                return self.for_owner(browser, tab)
            if op == "end":
                if p:
                    self.finish()
            elif op == "leave":
                if p and p["tab"] == tab and p["left"] is None:
                    p["left"], p["n"] = now, n
            elif op in ("start", "play"):
                media = clean_media(sent.get("media"))
                if not media:
                    raise ValueError("media")
                if op == "start" and not p:
                    self.guests.clear()
                    p = self.now = {"token": secrets.token_urlsafe(24), "secret": secrets.token_urlsafe(24), "n": 0, "born": now, "seen": now, "left": None, "tab": tab, "browser": browser,
                                    "media": None, "part": 0, "playing": False, "t": 0.0, "at": now, "rate": 1.0}
                if not p or (p["tab"] != tab and not (sent.get("take") is True and (p["browser"] == browser or op == "start"))):
                    return self.for_owner(browser, tab)   # it goes on in another tab
                self.follow(p, tab, browser, media, sent, now)
            else:
                raise ValueError("op")
            return self.for_owner(browser, tab)

    def follow(self, p, tab, browser, media, sent, now):
        before = self.status(p, now)
        t, rate = amount(sent.get("t"), 0, 86400 * 2, 0.0), amount(sent.get("rate"), 0.25, 4, 1.0)
        playing = sent.get("playing") is True
        other = media != p["media"]
        moved = abs(self.place(p, now) - t) > JUMP[media["kind"]] or not playing and abs(p["t"] - t) > 0.05
        p.update(tab=tab, browser=browser, seen=now, left=None, n=amount(sent.get("n"), 0, 1e12, 0))
        if other:
            p["part"] += 1
        if other or moved or playing != p["playing"] or rate != p["rate"] or before == "away":
            p.update(media=media, playing=playing, t=t, at=now, rate=rate)
            self.changed()
        elif now - self.saved > 60:   # `seen` is what a restart goes by
            self.saved = now
            self.save(p)

    # ---- the guests ----
    @staticmethod
    def place(p, now):
        return p["t"] + ((now - p["at"]) * p["rate"] if p["playing"] else 0)

    @staticmethod
    def gone_at(p):
        """When the owner is taken to have left, if nothing more is heard."""
        quiet = p["seen"] + (SILENT if p["playing"] else SILENT_PAUSED)
        return min(quiet, p["left"] + LEAVING) if p["left"] is not None else quiet

    def status(self, p, now):
        return "away" if now >= self.gone_at(p) else "playing" if p["playing"] else "paused"

    def present(self):
        now = time.time()
        for g in [g for g, (at, _) in self.guests.items() if now - at > GUEST_GONE]:
            del self.guests[g]
            self.turns.pop(g, None)
        return self.guests

    def admits(self, token):
        """The party this token opens, or None."""
        p = self.current()
        return p if p and isinstance(token, str) and secrets.compare_digest(token.encode("utf-8", "replace"), p["token"].encode()) else None

    @staticmethod
    def signed(p, name):
        return name + hmac.new(p["secret"].encode(), name.encode(), hashlib.sha256).hexdigest()[:24]

    def known(self, token, guest):
        """The party, when this guest's name is one it gave out itself (also before a restart)."""
        p = self.admits(token)
        ok = p and isinstance(guest, str) and NAME.fullmatch(guest) and hmac.compare_digest(guest, self.signed(p, guest[:16]))
        return p if ok else None

    def join(self, token, guest="", address=""):
        """A name for this guest, or the one they have. None: no such party; False: full."""
        with self.news:
            p = self.admits(token)
            if not p:
                return None
            if not self.known(token, guest):
                guest = self.signed(p, secrets.token_urlsafe(12))
            return self.seat(guest, address) and guest

    def seat(self, guest, address):
        present = self.present()
        if guest not in present and (len(present) >= GUESTS or sum(a == address for _, a in present.values()) >= SAME_ADDRESS):
            return False
        present[guest] = (time.time(), address)
        return True

    def view(self, p):
        now = time.time()
        status = self.status(p, now)
        # Gone while playing: everyone waits where the owner was last heard of.
        t = self.place(p, min(now, p["seen"]) if status == "away" else now)
        return {"v": f"{self.boot}.{self.count}.{status}", "now": now, "status": status, "t": round(t, 3), "at": now, "rate": p["rate"],
                "part": p["part"], "media": p["media"], **({"left": max(0, round(p["seen"] + HOST_GONE - now))} if status == "away" else {})}

    def watch(self, token, guest, seen, wait, address=""):
        """None: not (or no longer) a guest; False: full; else the party as a guest sees it: at once when it is not what `seen` says, else when it changes or after `wait`."""
        until = time.monotonic() + wait
        with self.news:
            if self.known(token, guest) and self.seat(guest, address):
                turn = self.turns[guest] = self.turns.get(guest, 0) + 1
            while True:
                if not self.known(token, guest):
                    return None
                if not self.seat(guest, address):
                    return False
                view = self.view(self.now)
                left = until - time.monotonic()
                if view["v"] != seen or left <= 0 or self.turns.get(guest) != turn:
                    return view
                self.news.wait(min(1.0, left))   # a second at most: time alone ends things too

    def is_guest(self, token, guest):
        with self.news:
            return self.known(token, guest) is not None

    def may_fetch(self, token, guest, source):
        """Whether this guest may have the video of this source now: only the one being played."""
        with self.news:
            p = self.known(token, guest)
            media = p and p["media"]
            if not media or media["kind"] != "file" or FILE_URL.fullmatch(media["url"])[1] != source:
                return False
            return guest in self.present()
