"""The real server.py against the stand-ins of fakes.py, in a process of its own (so it can be killed and started
again). Run by run.py with the server's Python; not for use by hand.  serve.py <folder of server.py> <port>"""
import json
import os
import re
import sys

repo, port = sys.argv[1], sys.argv[2]
sys.path.insert(0, repo)
import server  # noqa: E402

public = server.public_ip
server.public_ip = lambda ip: ip == "127.0.0.1" or public(ip)   # only here: the stand-in CDNs are on this PC
for name, value in json.loads(os.environ.get("TEST_SETTINGS") or "{}").items():
    if name.startswith("watch_party."):
        setattr(server.watch_party, name[12:], value)
    elif hasattr(server, name):
        setattr(server, name, value)

from animdl.core.codebase.providers import miruro  # noqa: E402

site = os.environ["TEST_SOURCE_SITE"]
miruro.BASE_URL, miruro.REGEX = site, re.compile(re.escape(site) + r"/watch/([A-Za-z0-9_-]+)(?=[/?#]|$)")
sys.argv = ["server.py", "--port", port, "--trust-loopback"]
server.main()
