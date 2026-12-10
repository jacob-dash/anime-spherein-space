# AnimeViewer

anime.spherein.space: AnimDL in a browser. `server.py` is the whole server (its opening comment says how it
works); `web/` is the page; `firetv/` is the Fire TV wrapper app.

## Run

    <animdl>\.venv\Scripts\python.exe server.py            # 127.0.0.1:8796, AnimDL from ~/animdl
    ... server.py --port 18796 --trust-loopback            # a test copy (SPHERE_PG=off + ANIMEVIEWER_DATA=<dir> keeps it off the live data)

In the cluster it runs from the image built by `sphere-server/k8s/scripts/apply-anime.sh`.

## Tests

    <python> -m unittest discover -s tests -v

They use throwaway stand-ins for the data folder, the gateway's key and NewsMap, and touch nothing live.
Run them before a deploy: they cover who gets in, what a guest may do, what may be fetched, and the limits.

## Dependencies

`requirements.in` lists the direct ones; `requirements.txt` is generated from it with every package pinned by hash:

    pip-compile --generate-hashes --allow-unsafe --strip-extras --output-file requirements.txt requirements.in
    pip-audit -r requirements.txt --require-hashes --disable-pip       # known vulnerabilities

The fetching clients (`scrape`, `relay`) connect only to public internet addresses (`PublicOnly`); the server
checks that at start and refuses to run if this PC's own address is not refused.

## Fire TV app

    sh firetv/build.sh            # needs the Android SDK and the signing password file (see the script)

`firetv/sign.keystore` is not in the repository and must never be: an update installs only when signed with it.
