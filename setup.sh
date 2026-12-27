#!/usr/bin/env sh
set -eu

cd "$(dirname "$0")"

printf '\n=== celine-net setup ===\n\n'

if ! command -v docker >/dev/null 2>&1; then
    echo "Docker was not found on PATH. Install Docker Engine or Docker Desktop and run ./setup.sh again."
    exit 1
fi

if ! docker info >/dev/null 2>&1; then
    echo "Docker is installed, but the Docker daemon is not running. Start Docker and run ./setup.sh again."
    exit 1
fi

if ! docker compose version >/dev/null 2>&1; then
    echo "Docker Compose v2 was not found. Install the compose plugin and try again."
    exit 1
fi

ask_yn() {
    prompt=$1
    default=$2
    printf '%s ' "$prompt"
    read -r ans || ans=""
    case "${ans:-$default}" in
        [Yy]*) return 0 ;;
        *) return 1 ;;
    esac
}

write_env=1
if [ -f .env ]; then
    echo "Found an existing .env file in this folder."
    if ! ask_yn "Overwrite .env with new choices? [y/N]:" N; then
        write_env=0
    fi
fi

login_mode="on"
if [ "$write_env" = "1" ]; then
    printf '\nPick which optional services to run alongside the app. Press Enter for the default.\n\n'
    profiles=""
    add_profile() {
        if [ -z "$profiles" ]; then
            profiles="$1"
        else
            profiles="$profiles,$1"
        fi
    }

    if ask_yn "Web search via private SearXNG? [Y/n]:" Y; then
        add_profile web
    fi
    if ask_yn "Linux computer for the agent (shellbox)? [y/N]:" N; then
        add_profile shellbox
        if ask_yn "  Daily morning reset of the Linux box (mounts Docker socket)? [y/N]:" N; then
            add_profile shellbox-reset
        fi
    fi
    if ask_yn "Brave browser for the agent (browser)? [y/N]:" N; then
        add_profile browser
    fi
    if ask_yn "Discord archive connector (discord)? [y/N]:" N; then
        add_profile discord
    fi
    if ask_yn "WhatsApp archive connector (whatsapp)? [y/N]:" N; then
        add_profile whatsapp
    fi

    printf '\n'
    if ! ask_yn "Require login on localhost? (say n for local-only single user) [Y/n]:" Y; then
        login_mode="off"
    fi

    default_tz="UTC"
    if [ -r /etc/timezone ]; then
        default_tz=$(cat /etc/timezone)
    elif [ -L /etc/localtime ]; then
        tz_link=$(readlink /etc/localtime 2>/dev/null || true)
        case "$tz_link" in
            */zoneinfo/*) default_tz=${tz_link#*/zoneinfo/} ;;
        esac
    fi
    printf 'Time zone (IANA name) [%s]: ' "$default_tz"
    read -r tz_val || tz_val=""
    tz_val=${tz_val:-$default_tz}

    cat > .env <<EOF
# Written by setup.sh
COMPOSE_PROFILES=$profiles
CELINE_IMAGES=ghcr.io/lumiwastaken/celine-net
CELINE_TAG=latest
CELINE_PUBLISH=127.0.0.1:8766
CELINE_LOGIN=$login_mode
TZ=$tz_val
EOF
    printf '\nWrote .env (COMPOSE_PROFILES=%s, CELINE_LOGIN=%s, TZ=%s).\n' "$profiles" "$login_mode" "$tz_val"
fi

printf '\nPulling latest images from ghcr.io...\n'
docker compose pull

printf '\nStarting celine-net...\n'
docker compose up -d

printf '\nWaiting for celine to become healthy...\n'
i=0
while [ "$i" -lt 45 ]; do
    if docker compose ps --status healthy --services 2>/dev/null | grep -qx celine; then
        break
    fi
    i=$((i + 1))
    sleep 2
done

printf '\nceline-net is running at: http://localhost:8766\n\n'
if [ "$login_mode" = "on" ]; then
    code=$(docker compose exec -T -u celine celine cat /data/app/setup-code.txt 2>/dev/null || true)
    if [ -n "$code" ]; then
        printf 'First-run setup code: %s\n\n' "$code"
    fi
fi
echo "Local model server tip: use http://host.docker.internal:<port> in Settings, Models."
echo "To stop later: docker compose down"

if command -v open >/dev/null 2>&1; then
    open "http://localhost:8766" >/dev/null 2>&1 || true
elif command -v xdg-open >/dev/null 2>&1; then
    xdg-open "http://localhost:8766" >/dev/null 2>&1 || true
fi
