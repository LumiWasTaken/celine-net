#!/bin/sh
# shellbox-manager: the shellbox's morning reset (docs/DEPLOY.md "Shellbox").
#
# At SHELLBOX_RESET_AT (HH:MM in TZ, docker-compose.yml) it recreates the shellbox
# service, which throws away everything outside its home. The reset is announced on the
# intercom with the nightly restart (docs/DEPLOY.md "Announcing a restart"). It drives
# docker compose through the Docker socket, on the stack folder (read-only at /stack),
# under the stack's own project name.
#
# Morning snapshots of the agent's home are opt-in: SHELLBOX_SNAPSHOT_KEEP_DAYS defaults
# to 0, which disables snapshots and creates no shellbox-snapshots folder. When
# SHELLBOX_SNAPSHOT_KEEP_DAYS is positive, it mounts /home/celine's host folder read-only
# and syncs one folder per day into SHELLBOX_SNAPSHOTS or <parent>/shellbox-snapshots/<date>
# (hardlinking the previous snapshot with cp -al, syncing via rsync -a --delete, and
# pruning folders older than SHELLBOX_SNAPSHOT_KEEP_DAYS days).
set -eu
if [ "${1:-}" != reset ]; then
    at=${SHELLBOX_RESET_AT:?docker-compose.yml sets it}
    echo "$((10#${at#*:})) $((10#${at%:*})) * * * shellbox-manager reset > /proc/1/fd/1 2>&1" > /etc/crontabs/root
    echo "shellbox-manager: the shellbox resets at $at ($(date +%Z))"
    exec crond -f -d 8
fi
project=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$(hostname)")
compose() { docker compose -p "$project" --project-directory /stack "$@"; }

snapshot() {
    box=$(compose ps -q shellbox)
    [ -n "$box" ] || return 0
    image=$(docker inspect -f '{{.Config.Image}}' "$box")
    source=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/home/celine"}}{{.Source}}{{end}}{{end}}' "$box")
    if [ -z "$source" ]; then
        echo "no mount on /home/celine"
        return 1
    fi
    snaps=${SHELLBOX_SNAPSHOTS:-$(dirname "$source")/shellbox-snapshots}
    oldest=$(date -d "@$(($(date +%s) - keep * 86400))" +%F)
    # the shellbox image has rsync
    docker run --rm --network none -v "$source:/source:ro" -v "$snaps:/snapshots" --entrypoint sh "$image" -c '
        set -eu
        day=$1 s=/snapshots
        mkdir -p "$s"
        last=$(cd "$s" && ls -1d [0-9]* 2>/dev/null | tail -n 1)
        if [ -n "$last" ] && [ "$last" != "$day" ]; then cp -al "$s/$last" "$s/$day"; fi
        rsync -a --delete /source/ "$s/$day/"
        for old in $(cd "$s" && ls -1d [0-9]*); do
            if [ "$old" \< "$2" ]; then rm -rf "${s:?}/$old"; fi
        done' sh "$(date +%F)" "$oldest"
}

keep=${SHELLBOX_SNAPSHOT_KEEP_DAYS:-0}
case "${keep#-}" in
    ''|*[!0-9]*)
        echo "invalid SHELLBOX_SNAPSHOT_KEEP_DAYS: $keep"
        echo "$(date '+%F %R') home snapshot failed, the reset goes on"
        ;;
    *)
        if [ "$keep" -gt 0 ]; then
            if snapshot; then
                echo "$(date '+%F %R') home snapshot kept"
            else
                echo "$(date '+%F %R') home snapshot failed, the reset goes on"
            fi
        fi
        ;;
esac
compose up -d --force-recreate --no-deps shellbox
echo "$(date '+%F %R') shellbox reset"
