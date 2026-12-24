"""Progress in a real PostgreSQL: taking over what the version before wrote, going back to it and forward again, two
devices at the same moment, and sources that survive a restart.

    SPHERE_TEST_DATABASE_URL=postgresql://... python tests/progress_db.py      (a throwaway database, never the live one)

The site's tables in that database are dropped first."""
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

url = os.environ.get("SPHERE_TEST_DATABASE_URL")
if not url:
    raise SystemExit("set SPHERE_TEST_DATABASE_URL to a throwaway database")
os.environ.update(DATABASE_URL=url, ANIMEVIEWER_DATA=tempfile.mkdtemp(), SPHERE_LOG_STDOUT="1")
os.environ.pop("DATABASE_POOL_URL", None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import psycopg  # noqa: E402

now = int(time.time() * 1000)
OLD = {"id": 5, "url": None, "name": "Show", "cover": "", "banner": "", "ep": 3, "dub": True, "time": 300.5, "duration": 1420,
       "seen": [1, 2], "src": "hd-1|1080", "updated": now - 3_600_000}


def sql(text, *args):
    with psycopg.connect(url) as c:
        cur = c.execute(text, args or None)
        return cur.fetchall() if cur.description else None


def old_version_writes(key, value):
    """The way sphere_pg.KV.change_one of the version before does it."""
    sql("insert into progress (key, value) values (%s, %s) on conflict (key) do update set value = excluded.value, updated_at = now()",
        key, json.dumps(value))


for table in ("art", "settings", "progress", "picks", "media", "watch", "schema_migrations", "sphere_migrations"):
    sql(f"drop table if exists {table}")

import server  # noqa: E402

assert server.DB.ready.wait(20), server.DB.problem


def play(ep, t, sid, n=1, ago=0, **more):
    return {"key": "a:5", "do": "play", "ep": ep, "t": t, "d": 1400, "sid": sid, "n": n, "age": ago, **more}


# taken over, without anything having been run
old_version_writes("a:5", OLD)
got = server.load_progress()["a:5"]
assert (got["ep"], got["time"], got["seen"], got["dub"], got["name"]) == (3, 300.5, [1, 2], True, "Show"), got
assert server.save_events([play(3, 900, "tv", ago=1000)])["a:5"]["time"] == 900
assert sql("select p.value->>'time', p.updated_at = w.updated_at from progress p join watch w using (key)") == [("900", True)]

# back to the version before for a while, and forward again
kept = sql("select value from progress where key = 'a:5'")[0][0]
old_version_writes("a:5", {**kept, "ep": 4, "time": 200, "duration": 1400, "seen": [1, 2, 3], "updated": int(time.time() * 1000)})
got = server.load_progress("a:5")["a:5"]
assert (got["ep"], got["time"], got["seen"]) == (4, 200, [1, 2, 3]), got
old_version_writes("a:5", {"gone": True, "updated": int(time.time() * 1000)})
assert server.load_progress()["a:5"]["gone"]
time.sleep(0.01)
got = server.save_events([play(1, 100, "new")])["a:5"]
assert (got["ep"], got["time"], got["seen"], got["name"]) == (1, 100, [], "Show"), got

# many devices at the same moment, the show's first event among them
threads = [threading.Thread(target=lambda n=n: server.save_events([{**play(n, 1390, f"d{n}", ended=True), "key": "a:6"}])) for n in range(1, 13)]
[t.start() for t in threads]
[t.join() for t in threads]
assert server.load_progress("a:6")["a:6"]["seen"] == list(range(1, 13)), server.load_progress("a:6")

# old removals and what is too much go from both tables
sql("update watch set value = jsonb_set(value, '{gone}', to_jsonb(%s::bigint)) where key = 'a:5'", 1)
server.PROGRESS_KEPT = 1
assert list(server.load_progress()) == ["a:6"]
assert sql("select (select count(*) from watch), (select count(*) from progress)") == [(1, 1)]

# a source goes on after a restart, and what is a day old is let go
server.serves_openly = lambda url: False
source = server.add_sources([{"stream_url": "https://cdn.example/a/master.m3u8", "headers": {"Referer": "https://site.example/"}, "name": "a"}])[0]
_, _, mid, key = source["url"].split("/")
m = server.media[mid]
m.playlist("#EXTM3U\n#EXTINF:4,\nseg1.ts", "https://cdn.example/a/index.m3u8")
m.save()
server.media.clear()
piece = server.Media.key("https://cdn.example/a/seg1.ts")
assert server.find_media(mid, piece).urls[piece] == "https://cdn.example/a/seg1.ts"
sql("update media set updated_at = now() - interval '25 hours'")
server.media_swept = 0
server.sweep_media()
for _ in range(50):
    if not sql("select 1 from media"):
        break
    time.sleep(0.1)
assert not sql("select 1 from media")
print("ok", flush=True)
server.DB.close()
os._exit(0)
