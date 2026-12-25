# anime.spherein.space in the sphere k3s cluster (sphere-server/k8s/apps/anime). Data in PostgreSQL (sphere_pg.py).
# The build context is staged by sphere-server/k8s/scripts/apply-anime.sh: this folder's files plus AnimDL's
# package copied in as animdl-src/ (server.py imports animdl from ANIMDL_DIR, not from PyPI).
FROM docker.io/library/python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1     SPHERE_LOG_STDOUT=1 ANIMEVIEWER_BIND=0.0.0.0 ANIMEVIEWER_DATA=/data ANIMDL_DIR=/opt/animdl
WORKDIR /app
COPY requirements.txt ./
# Every package pinned with its hash (requirements.txt is generated from requirements.in): the same build each time,
# and a tampered or re-uploaded file is refused.
RUN pip install --require-hashes -r requirements.txt && rm -rf /root/.cache
COPY animdl-src /opt/animdl/animdl
COPY server.py sphere_auth.py sphere_errors.py sphere_kit.py sphere_pg.py sphere_search.py watch_party.py watch_state.py search_model.bin ./
COPY web ./web
COPY firetv/AnimeTV.apk ./firetv/AnimeTV.apk
RUN python -m compileall -q /app /opt/animdl
USER 10001:10001
EXPOSE 8796
CMD ["python", "server.py"]
# Build identity for /healthz (scripts/build.sh in sphere-server/k8s passes it). It changes with every build, so it
# comes last and busts no cached layer.
ARG SPHERE_BUILD
ENV SPHERE_BUILD=$SPHERE_BUILD
