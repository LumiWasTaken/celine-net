# wa-link: the WhatsApp connector (one linked device). Build from the repository root:
#   docker build -f wa-link/Dockerfile .
#
# The device store and the journal live at /data, outside the image.
# Only one process may use a device store; wa-link locks its state folder.

FROM golang:1.27.1-alpine3.24 AS build
WORKDIR /src
COPY wa-link/go.mod wa-link/go.sum ./
RUN go mod download
COPY wa-link/*.go ./
ARG UPGRADE_DEPS=0
RUN if [ "$UPGRADE_DEPS" != "0" ]; then \
      go get -u go.mau.fi/whatsmeow@latest && go mod tidy; \
    fi
# the compiler's cache stays in the builder, so a change compiles only what it touches
RUN --mount=type=cache,target=/root/.cache/go-build CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/wa-link .

FROM alpine:3.24.2
RUN apk add --no-cache tzdata su-exec \
    && adduser -D -u 1000 celine && mkdir /data && chown celine:celine /data \
    && printf '%s\n' \
        '#!/bin/sh' \
        'set -eu' \
        'if [ "$(id -u)" -eq 0 ]; then' \
        '    chown celine:celine /data' \
        '    exec su-exec celine "$@"' \
        'fi' \
        'exec "$@"' \
        > /usr/local/bin/docker-entrypoint \
    && chmod 755 /usr/local/bin/docker-entrypoint
COPY --link --from=build /out/wa-link /usr/local/bin/wa-link
ENTRYPOINT ["docker-entrypoint"]
ENV CONNECTOR_CLIENTS_FILE=/etc/celine-keys/connectors/connector-clients
VOLUME ["/data"]
EXPOSE 8767

# healthy = the doors answer a known key (the first client in $CONNECTOR_CLIENTS_FILE)
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["sh", "-euc", "if [ \"$(id -u)\" -eq 0 ]; then exec su-exec celine sh -euc \"$1\"; fi; exec sh -euc \"$1\"", "sh", "k=$(head -n1 \"$CONNECTOR_CLIENTS_FILE\"); k=${k%%,*}; k=${k#*:}; k=${k%:*}; wget -q -O /dev/null --header \"Authorization: Bearer $k\" http://127.0.0.1:8767/admin/status"]

CMD ["wa-link", "-store", "/data/store.db", "-state", "/data/state", "-listen", "0.0.0.0:8767"]
