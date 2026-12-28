#!/bin/sh
# Keeps browserd running: starts it again 1 s after it exits, and kills it when its
# /health has not answered for 10 s (a hung browserd answers nothing). browserd's own
# start routine then kills what is left of Xvnc and Brave and starts them again.
set -eu
if [ "$(id -u)" -eq 0 ]; then
    chown celine:celine /home/celine
    [ -n "$(ls -A /home/celine)" ] || setpriv --reuid=celine --regid=celine --init-groups cp -r /etc/skel/. /home/celine
    exec setpriv --reuid=celine --regid=celine --init-groups env HOME=/home/celine "$0" "$@"
fi
while true; do
    python3 /usr/local/bin/browserd &
    pid=$!
    answered=$(date +%s)
    while kill -0 "$pid" 2>/dev/null; do
        sleep 1
        if curl -fs -m 1 -o /dev/null http://127.0.0.1:${BROWSER_PORT:-8771}/health; then
            answered=$(date +%s)
        elif [ $(( $(date +%s) - answered )) -ge 10 ]; then
            echo "run.sh: browserd did not answer for 10 s, killing it"
            kill -9 "$pid" 2>/dev/null || true
        fi
    done
    wait "$pid" || true
    sleep 1
done
