"""Stand-ins for everything the site talks to: the source site (a recorded page with neutral addresses), its CDNs
(one small server each, so each is a host of its own) and NewsMap. Standard library only; ffmpeg makes the video."""
import json
import re
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
RECORDED = (HERE / "miruro-watch.html").read_text("utf-8")
SHOW, EPISODES = "recorded-show", 5
SECONDS, PIECE = 120, 4
CDNS = ("icarus", "cloudflare", "vault-6", "vault-7", "vidstream", "hd", "vidplay", "vid")


def video():
    """A folder with one HLS episode (H.264 and AAC, 120 s in pieces of 4 s), made once and kept in the temp folder."""
    folder = Path(tempfile.gettempdir()) / f"animeviewer-test-video-{SECONDS}-{PIECE}"
    if not (folder / "index.m3u8").is_file():
        folder.mkdir(exist_ok=True)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=size=320x180:rate=12:duration={SECONDS}",
                        "-f", "lavfi", "-i", f"sine=frequency=330:duration={SECONDS}", "-c:v", "libx264", "-preset", "ultrafast",
                        "-pix_fmt", "yuv420p", "-g", str(12 * PIECE), "-sc_threshold", "0", "-b:v", "60k", "-c:a", "aac", "-b:a", "32k",
                        "-hls_time", str(PIECE), "-hls_playlist_type", "vod", "-hls_segment_filename", str(folder / "seg%03d.ts"),
                        str(folder / "part.m3u8")], check=True, stdin=subprocess.DEVNULL)
        (folder / "part.m3u8").replace(folder / "index.m3u8")
    return folder


class Quiet(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def give(self, status, body=b"", kind="application/json"):
        if not isinstance(body, bytes):
            body = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def handle_error(self, *_):
        pass   # a player that stopped asking


class World:
    """`ways` says how each CDN behaves: {"master" | "piece": "ok" | "hang" | an HTTP status}, "wait": seconds
    before a playlist, "piece_wait": before a piece of video. `seen` is every request, in order."""

    def __init__(self, page_wait=0.0):
        self.page_wait, self.video, self.seen, self.ways, self.servers = page_wait, video(), [], {}, []
        self.lock, self.busy, self.most = threading.Lock(), 0, 0
        self.released = threading.Event()
        self.ports = {name: self.serve(self.cdn(name)) for name in CDNS}
        self.files = self.serve(self.subtitles())
        self.site = self.serve(self.source_site())
        self.newsmap = self.serve(self.newsmap_site())
        self.reset()

    def reset(self):
        self.released.set()
        self.released = threading.Event()
        with self.lock:
            self.seen.clear()
            self.most = 0
            self.horizon = None   # seconds: video from there on is held back, so that the player cannot have it already
            self.ways = {name: {"master": "ok", "piece": "ok", "wait": 0.0, "piece_wait": 0.0} for name in CDNS}

    def reset_seen(self):
        with self.lock:
            self.seen.clear()

    def close(self):
        self.released.set()
        for s in self.servers:
            s.shutdown()
            s.server_close()

    def serve(self, handler):
        s = Server(("127.0.0.1", 0), handler)
        self.servers.append(s)
        threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        return s.server_port

    def note(self, *what):
        with self.lock:
            self.seen.append((round(time.time(), 3), *what))

    def asked(self, *start):
        with self.lock:
            return [s for s in self.seen if s[1:1 + len(start)] == start]

    # ---- the source site ----
    def watch_page(self, episode):
        def host(m):
            name = next(n for n in CDNS if m[1].startswith(n))
            return f"http://127.0.0.1:{self.ports[name]}/{episode}/{m[2]}/"
        page = re.sub(r"https://([a-z0-9-]+)\.cdn\.example/(\w+)/", host, RECORDED)
        page = page.replace("https://files.example/", f"http://127.0.0.1:{self.files}/")
        return page.replace("episodeNumber:3,", f"episodeNumber:{episode},")

    def source_site(self):
        world = self

        class Site(Quiet):
            def do_GET(self):
                u = urlsplit(self.path)
                time.sleep(world.page_wait)
                if u.path == "/search":
                    world.note("search")
                    item = (f'items:[{{id:"{SHOW}",external_ids:{{anilist:["1"]}},title:{{english:"Recorded Show",romaji:"Recorded Show"}},'
                            f'episode_counts:{{raw:null,sub:{EPISODES},dub:{EPISODES}}}}}],entityItems:[]')
                    return self.give(200, item, "text/html")
                episode = min(EPISODES, int((parse_qs(u.query).get("ep") or ["1"])[0]))   # past the end: the last one, as the real site
                world.note("page", episode)
                return self.give(200, world.watch_page(episode), "text/html; charset=utf-8")
        return Site

    # ---- the CDNs ----
    def cdn(self, name):
        world = self

        class Cdn(Quiet):
            def do_GET(self):
                file, way = self.path.rsplit("/", 1)[-1], world.ways[name]
                kind = "piece" if file.endswith(".ts") else "master"
                world.note("cdn", name, self.path)
                if not self.headers.get("Referer"):
                    return self.give(403, "no")
                with world.lock:
                    world.busy += 1
                    world.most = max(world.most, world.busy)
                try:
                    released = world.released
                    while (kind == "piece" and world.horizon is not None and int(file[3:6]) * PIECE >= world.horizon
                           and not released.is_set()):
                        time.sleep(0.05)
                    if way[kind] == "hang":
                        released.wait(60)
                        self.close_connection = True
                        return None
                    released.wait(way["piece_wait" if kind == "piece" else "wait"])
                finally:
                    with world.lock:
                        world.busy -= 1
                if way[kind] != "ok":
                    return self.give(way[kind], "gone")
                if file == "master.m3u8":
                    return self.give(200, "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=120000,RESOLUTION=1920x1080\nindex.m3u8\n",
                                     "application/vnd.apple.mpegurl")
                return self.give(200, (world.video / file).read_bytes(), "video/mp2t" if kind == "piece" else "application/vnd.apple.mpegurl")
        return Cdn

    def subtitles(self):
        class Files(Quiet):
            def do_GET(self):
                self.give(200, "WEBVTT\n\n00:00:01.000 --> 00:01:50.000\nA line of text\n", "text/vtt")
        return Files

    # ---- NewsMap ----
    def newsmap_site(self):
        class NewsMap(Quiet):
            def do_GET(self):
                if self.path.startswith("/api/anime/media/"):
                    return self.give(200, {"id": 1, "title": "Recorded Show", "romaji": "Recorded Show", "format": "TV", "episodes": EPISODES,
                                           "mediaStatus": "FINISHED", "related": [], "recommended": []})
                if self.path.startswith(("/api/anime/schedule", "/api/anime/season")):
                    return self.give(200, {"items": []})
                if self.path.startswith("/api/anime/watching"):
                    return self.give(200, {"connected": False})
                return self.give(200, {})
        return NewsMap
