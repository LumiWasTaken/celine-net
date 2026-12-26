# shellbox-manager: the shellbox's morning reset, inside the stack (manager.sh)
FROM docker:29.8.2-cli AS scripts
COPY shellbox-manager/manager.sh /tmp/manager.sh
RUN tr -d '\r' < /tmp/manager.sh > /out && chmod 755 /out

FROM docker:29.8.2-cli
RUN apk add --no-cache tzdata
COPY --link --from=scripts /out /usr/local/bin/shellbox-manager
ENTRYPOINT ["shellbox-manager"]
