"""A deliberate error in a test copy of the site ends up in sphere_errors, and the page still gets its answer.

    SPHERE_TEST_DATABASE_URL=postgresql://... python tests/errors_db.py      (a throwaway database, never the live one)

The table sphere_errors in that database is dropped first."""
import http.client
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

with psycopg.connect(url) as c:
    c.execute("drop table if exists sphere_errors")

import server  # noqa: E402


def broken(*_):
    raise KeyError("Jane Example")


def away(*_):
    raise server.httpx.ConnectError("source away")


server.calendar, server.all_lists = away, broken
site = server.Server(("127.0.0.1", 0), server.Handler)
port = site.server_address[1]
site.hostname, site.local_hosts = "site.test", {f"127.0.0.1:{port}"}
site.hosts = {site.hostname} | site.local_hosts
site.trust_loopback, site.local_token = True, "test"
server.ERRORS.install().start()
threading.Thread(target=site.serve_forever, daemon=True).start()
assert server.DB.ready.wait(20), server.DB.problem


def get(path):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    c.request("GET", path, headers={"traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"})
    return c.getresponse().status


assert [get("/api/lists?refresh=1") for _ in range(3)] == [502] * 3
assert get("/api/calendar") == 502   # a source that is away: not recorded
assert get("/api/nothing-here") == 404
assert get("/healthz") == 200
threading.Thread(target=lambda: 1 / 0).start()

rows = []
for _ in range(100):
    time.sleep(0.2)
    with psycopg.connect(url) as c:
        if c.execute("select to_regclass('sphere_errors')").fetchone()[0]:
            rows = c.execute("select kind, message, route, count, frames, trace_id from sphere_errors order by kind").fetchall()
    if len(rows) >= 2:
        break
print(rows)
assert [r[:4] for r in rows] == [("KeyError", "", "GET /api/lists", 3), ("ZeroDivisionError", "", "", 1)]
assert rows[0][4].startswith("errors_db.py:broken:") and "server.py:handle_route:" in rows[0][4]
assert rows[0][5] == "4bf92f3577b34da6a3ce929d0e0e4736"
print("ok")
