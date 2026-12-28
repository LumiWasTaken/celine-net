# discord-link: the Discord connector. Build from the repository root:
#   docker build -f connectors/discord/Dockerfile .
#
# Its state (the login, the journal) lives at /data, outside the image. Clients come
# from CONNECTOR_CLIENTS_FILE at run time (/etc/celine-keys/connectors/connector-clients,
# mounted read-only from keys-public/connectors/ by compose).

FROM ghcr.io/astral-sh/uv:0.12.18 AS uv

FROM python:3.14.7-slim-trixie AS build
COPY --from=uv /uv /bin/uv
ENV UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1 UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY connectors/discord/pyproject.toml connectors/discord/uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --no-install-project
COPY connectors/discord/discord_link/ ./discord_link/
ARG UPGRADE_DEPS=0
RUN --mount=type=cache,target=/root/.cache/uv \
    if [ "$UPGRADE_DEPS" != "0" ]; then uv lock --upgrade; fi && \
    uv sync --locked --no-dev --no-editable && \
    /app/.venv/bin/python -c "import discord_link.app"

FROM python:3.14.7-slim-trixie
RUN useradd --uid 1000 --create-home celine && mkdir /data && chown celine:celine /data \
    && printf '%s\n' \
        '#!/bin/sh' \
        'set -eu' \
        'if [ "$(id -u)" -eq 0 ]; then' \
        '    chown celine:celine /data' \
        '    exec setpriv --reuid=celine --regid=celine --init-groups env HOME=/home/celine "$@"' \
        'fi' \
        'exec "$@"' \
        > /usr/local/bin/docker-entrypoint \
    && chmod 755 /usr/local/bin/docker-entrypoint
COPY --link --from=build /app/.venv /app/.venv
ENTRYPOINT ["docker-entrypoint"]
ENV PATH="/app/.venv/bin:$PATH" \
    CONNECTOR_CLIENTS_FILE=/etc/celine-keys/connectors/connector-clients \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
VOLUME ["/data"]
EXPOSE 8768

# healthy = the doors answer a known key (the first client in CONNECTOR_CLIENTS_FILE)
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["sh", "-euc", "if [ \"$(id -u)\" -eq 0 ]; then exec setpriv --reuid=celine --regid=celine --init-groups python -c \"$1\"; fi; exec python -c \"$1\"", "sh", "import os, sys, urllib.request as u; k = open(os.environ['CONNECTOR_CLIENTS_FILE']).read().replace('\\n', ',').split(',')[0].split(':')[1]; r = u.urlopen(u.Request('http://127.0.0.1:8768/admin/status', headers={'Authorization': 'Bearer ' + k}), timeout=4); sys.exit(0 if r.status == 200 else 1)"]

CMD ["discord-link", "--state", "/data", "--listen", "0.0.0.0:8768"]
