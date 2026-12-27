#!/usr/bin/env sh
# celine-net Setup, Launcher & Updater (Linux / macOS)
set -eu

cd "$(dirname "$0")"

ALL_PROFILES="--profile web --profile shellbox --profile shellbox-reset --profile browser --profile discord --profile whatsapp --profile reranker"
CLI_CMD="${1:-}"

printf '\n========================================================\n'
printf '  celine-net Setup, Launcher & Updater\n'
printf '========================================================\n\n'

ask_yn() {
    prompt=$1
    default=$2
    printf '%s ' "$prompt"
    read -r ans || ans=""
    case "${ans:-$default}" in
        [Yy]*) return 0 ;;
        [Nn]*) return 1 ;;
        *) [ "$default" = "Y" ] && return 0 || return 1 ;;
    esac
}

# ---- 1. Check Docker & Compose & Engine >= 26 --------------------------------
if ! command -v docker >/dev/null 2>&1; then
    echo "[!] Docker was not found on PATH."
    if [ "$(uname -s)" = "Darwin" ]; then
        echo "    Install Docker Desktop for Mac (https://www.docker.com/products/docker-desktop/) or OrbStack, then run ./setup.sh again."
    else
        echo "    Install Docker Engine 26+ (https://docs.docker.com/engine/install/) and run ./setup.sh again."
    fi
    exit 1
fi

if ! docker info >/dev/null 2>&1; then
    if [ "$(uname -s)" = "Darwin" ] && [ -d "/Applications/Docker.app" ]; then
        echo "Docker Desktop is not running yet. Starting Docker.app for you..."
        open -a Docker
        i=0
        while [ "$i" -lt 60 ]; do
            if docker info >/dev/null 2>&1; then
                break
            fi
            i=$((i + 1))
            sleep 2
        done
    fi
    if ! docker info >/dev/null 2>&1; then
        echo "[!] Docker is installed, but the daemon is not running (or your user lacks permission)."
        echo "    Start Docker (or run with sudo / add your user to the docker group) and try again."
        exit 1
    fi
fi

dk_os=$(docker info --format '{{.OSType}}' 2>/dev/null || true)
if [ -n "$dk_os" ] && [ "$dk_os" != "linux" ]; then
    echo "[!] Docker is set to '$dk_os' containers instead of 'linux'. Switch to Linux containers and re-run."
    exit 1
fi

dk_major=$(docker version --format '{{.Server.Version}}' 2>/dev/null | cut -d. -f1 || true)
case "$dk_major" in
    ''|*[!0-9]*) ;;
    *)
        if [ "$dk_major" -lt 26 ]; then
            echo "[!] Your Docker Engine version is $dk_major (needs Docker Engine 26 or newer)."
            exit 1
        fi
        ;;
esac

if ! docker compose version >/dev/null 2>&1; then
    echo "[!] 'docker compose' (Compose v2) was not found. Install docker-compose-plugin and try again."
    exit 1
fi

# ---- Helpers -----------------------------------------------------------------
load_env() {
    CUR_PROFILES=""
    LOGIN_MODE="on"
    PUBLISH_RAW="127.0.0.1:8766"
    APP_PORT="8766"
    TZ_VAL=""
    if [ -f .env ]; then
        while IFS='=' read -r k v || [ -n "$k" ]; do
            case "$k" in
                ''|'#'*) continue ;;
                COMPOSE_PROFILES) CUR_PROFILES=$v ;;
                CELINE_LOGIN) [ -n "$v" ] && LOGIN_MODE=$v ;;
                CELINE_PUBLISH) [ -n "$v" ] && PUBLISH_RAW=$v ;;
                TZ) [ -n "$v" ] && TZ_VAL=$v ;;
            esac
        done < .env
    fi
    APP_PORT=${PUBLISH_RAW##*:}
}

detect_tz() {
    if [ -r /etc/timezone ]; then
        cat /etc/timezone
        return
    fi
    if [ -L /etc/localtime ]; then
        tz_link=$(readlink /etc/localtime 2>/dev/null || true)
        case "$tz_link" in
            */zoneinfo/*) printf '%s\n' "${tz_link#*/zoneinfo/}"; return ;;
        esac
    fi
    printf 'UTC\n'
}

port_busy() {
    p=$1
    if command -v ss >/dev/null 2>&1; then
        ss -ltn "sport = :$p" 2>/dev/null | grep -q ":$p" && return 0 || return 1
    elif command -v lsof >/dev/null 2>&1; then
        lsof -iTCP:"$p" -sTCP:LISTEN >/dev/null 2>&1 && return 0 || return 1
    fi
    return 1
}

find_free_port() {
    p=$1
    while [ "$p" -lt 8899 ]; do
        if ! port_busy "$p"; then
            printf '%s\n' "$p"
            return
        fi
        p=$((p + 1))
    done
    printf '%s\n' "$1"
}

copy_clip() {
    if command -v pbcopy >/dev/null 2>&1; then
        printf '%s' "$1" | pbcopy && return 0
    elif [ -n "${WAYLAND_DISPLAY:-}" ] && command -v wl-copy >/dev/null 2>&1; then
        printf '%s' "$1" | wl-copy && return 0
    elif [ -n "${DISPLAY:-}" ] && command -v xclip >/dev/null 2>&1; then
        printf '%s' "$1" | xclip -selection clipboard && return 0
    fi
    return 1
}

print_setup_code() {
    code=$(docker compose exec -T -u celine celine cat /data/app/setup-code.txt 2>/dev/null || true)
    if [ -n "$code" ]; then
        printf 'First-run setup code: %s\n' "$code"
        if copy_clip "$code"; then
            echo "(Copied to your clipboard - just paste on the setup page!)"
        fi
        printf '\n'
    fi
}

update_repo() {
    [ -d .git ] || return 0
    command -v git >/dev/null 2>&1 || return 0
    echo ""
    echo "Checking GitHub for repository updates..."
    if ! git fetch origin master --quiet 2>/dev/null; then
        echo "[i] Could not reach GitHub for git updates; continuing with local files."
        return 0
    fi
    local_sha=$(git rev-parse HEAD 2>/dev/null || true)
    remote_sha=$(git rev-parse origin/master 2>/dev/null || true)
    if [ "$local_sha" = "$remote_sha" ]; then
        echo "Repository files are already up to date."
        return 0
    fi
    if git diff --quiet 2>/dev/null && git diff --cached --quiet 2>/dev/null; then
        echo "Updating repository files from origin/master..."
        git pull --ff-only origin master && exec "$0" _post_pull
    else
        echo ""
        echo "[!] Local changes to repository files were detected:"
        git status -s -uno
        echo ""
        echo "Your .env file and Docker data are NOT affected by resetting repo files."
        if ask_yn "Discard local repo file edits and update cleanly from GitHub? [y/N]:" N; then
            git reset --hard origin/master
            echo "Repository updated to latest origin/master."
            exec "$0" _post_pull
        else
            echo "Keeping your local file edits and continuing."
        fi
    fi
}

pull_and_start() {
    load_env
    echo ""
    echo "Pulling latest Docker images from ghcr.io..."
    docker compose pull
    start_only
}

start_only() {
    load_env
    echo ""
    echo "Starting celine-net containers..."
    if ! docker compose up -d --remove-orphans; then
        echo ""
        echo "[!] Failed to start containers (port $APP_PORT may be in use)."
        echo "    Re-run ./setup.sh and choose [2] to pick a different port."
        docker compose logs --tail 25 || true
        exit 1
    fi

    echo "Waiting for celine to become healthy..."
    i=0
    healthy=0
    while [ "$i" -lt 45 ]; do
        if docker compose ps --status healthy --services 2>/dev/null | grep -qx celine; then
            healthy=1
            break
        fi
        i=$((i + 1))
        sleep 2
    done

    if [ "$healthy" != "1" ]; then
        echo ""
        echo "[!] celine did not report healthy within 90 seconds. Recent container logs:"
        echo "--------------------------------------------------------"
        docker compose logs --tail 40 celine || true
        echo "--------------------------------------------------------"
        exit 1
    fi

    printf '\n========================================================\n'
    printf '  celine-net is running at: http://localhost:%s\n' "$APP_PORT"
    printf '========================================================\n\n'
    if [ "$LOGIN_MODE" = "on" ]; then
        print_setup_code
    fi
    echo "Tip for local LLMs (LM Studio, llama.cpp, Ollama, koboldcpp):"
    echo "  Use http://host.docker.internal:<port> as the Address in Settings -> Models."
    echo ""
    echo "Run ./setup.sh anytime to update, change features, stop, or reset."

    if command -v open >/dev/null 2>&1; then
        open "http://localhost:$APP_PORT" >/dev/null 2>&1 || true
    elif command -v xdg-open >/dev/null 2>&1; then
        xdg-open "http://localhost:$APP_PORT" >/dev/null 2>&1 || true
    fi
}

run_wizard() {
    load_env
    printf '\n--- Configure celine-net ---\n'
    printf 'Press Enter on any question to accept the default in brackets.\n\n'
    profiles=""
    add_p() { [ -z "$profiles" ] && profiles="$1" || profiles="$profiles,$1"; }

    ask_yn "Enable web search via private SearXNG? [Y/n]:" Y && add_p web || true
    if ask_yn "Enable Linux computer for the agent (shellbox)? [y/N]:" N; then
        add_p shellbox
        ask_yn "  Enable daily 4am reset of the Linux box (mounts Docker socket)? [y/N]:" N && add_p shellbox-reset || true
    fi
    ask_yn "Enable Brave browser for the agent (browser)? [y/N]:" N && add_p browser || true
    ask_yn "Enable Discord archive connector (discord)? [y/N]:" N && add_p discord || true
    ask_yn "Enable WhatsApp archive connector (whatsapp)? [y/N]:" N && add_p whatsapp || true

    printf '\n'
    login_mode="on"
    if ! ask_yn "Require login on localhost? (answer n to skip login on this machine) [Y/n]:" Y; then
        login_mode="off"
    fi

    def_port="${APP_PORT:-8766}"
    if ! docker compose ps --services --status running 2>/dev/null | grep -qx celine; then
        free_p=$(find_free_port "$def_port")
        if [ "$free_p" != "$def_port" ]; then
            echo "[i] Port $def_port is in use; suggesting free port $free_p."
            def_port="$free_p"
        fi
    fi
    printf 'Local port for the web UI [%s]: ' "$def_port"
    read -r chosen_port || chosen_port=""
    case "${chosen_port:-$def_port}" in
        ''|*[!0-9]*) APP_PORT="$def_port" ;;
        *) APP_PORT="${chosen_port:-$def_port}" ;;
    esac

    def_tz="${TZ_VAL:-$(detect_tz)}"
    printf 'Time zone [%s]: ' "$def_tz"
    read -r chosen_tz || chosen_tz=""
    TZ_VAL="${chosen_tz:-$def_tz}"

    cat > .env <<EOF
# Generated by setup.sh
COMPOSE_PROFILES=$profiles
CELINE_IMAGES=ghcr.io/lumiwastaken/celine-net
CELINE_TAG=latest
CELINE_PUBLISH=127.0.0.1:$APP_PORT
CELINE_LOGIN=$login_mode
TZ=$TZ_VAL
EOF
    printf '\nSaved .env (port %s, login %s, time zone %s).\n' "$APP_PORT" "$login_mode" "$TZ_VAL"
    # shellcheck disable=SC2086
    docker compose $ALL_PROFILES down --remove-orphans >/dev/null 2>&1 || true
    pull_and_start
}

do_stop() {
    echo ""
    echo "Stopping all celine-net containers (your data stays intact)..."
    # shellcheck disable=SC2086
    docker compose $ALL_PROFILES down --remove-orphans
    echo "Stopped."
}

do_logs() {
    load_env
    echo ""
    echo "--- Running containers ---"
    # shellcheck disable=SC2086
    docker compose $ALL_PROFILES ps
    echo ""
    [ "$LOGIN_MODE" = "on" ] && print_setup_code || true
    echo "--- Last 40 log lines (celine) ---"
    docker compose logs --tail 40 celine || true
    echo ""
}

do_reset() {
    printf '\n========================================================\n'
    printf '  WARNING: FACTORY RESET\n'
    printf '========================================================\n'
    echo "This will permanently delete ALL celine-net Docker volumes:"
    echo "  - All chats, memories/notebook, and documents"
    echo "  - All saved settings, API keys, and passkeys/passwords"
    echo "  - Linked WhatsApp / Discord sessions and shellbox files"
    echo ""
    printf 'Type RESET in ALL CAPS to wipe everything (or press Enter to cancel): '
    read -r confirm || confirm=""
    if [ "$confirm" != "RESET" ]; then
        echo "Reset cancelled. Nothing was deleted."
        return 0
    fi
    echo ""
    echo "Stopping containers and deleting volumes..."
    # shellcheck disable=SC2086
    docker compose $ALL_PROFILES down -v --remove-orphans
    rm -f .env
    echo "Everything wiped cleanly. Starting fresh setup..."
    APP_PORT="8766"
    TZ_VAL=""
    run_wizard
}

# ---- Dispatch CLI command or interactive menu --------------------------------
load_env

case "$CLI_CMD" in
    _post_pull) pull_and_start; exit 0 ;;
    update) update_repo; pull_and_start; exit 0 ;;
    start) start_only; exit 0 ;;
    stop) do_stop; exit 0 ;;
    logs) do_logs; exit 0 ;;
    reset) do_reset; exit 0 ;;
    reconfigure) run_wizard; exit 0 ;;
esac

if [ ! -f .env ]; then
    run_wizard
    exit 0
fi

while true; do
    load_env
    echo ""
    echo "Current configuration (.env):"
    echo "  URL:      http://localhost:$APP_PORT"
    echo "  Login:    $LOGIN_MODE"
    if [ -n "$CUR_PROFILES" ]; then
        echo "  Add-ons:  $CUR_PROFILES"
    else
        echo "  Add-ons:  none (core app only)"
    fi
    echo ""
    echo "What would you like to do?"
    echo "  [1] Start / Update  (update git repo + pull latest Docker images + start)"
    echo "  [2] Change features, port, or login settings"
    echo "  [3] Stop celine-net"
    echo "  [4] View status, recent logs & first-run setup code"
    echo "  [5] Start fresh     (wipe all data, chats & settings and set up from scratch)"
    echo "  [Q] Quit"
    echo ""
    printf 'Select [1-5 or Q] (Enter = 1): '
    read -r choice || choice="q"
    choice=${choice:-1}
    case "$choice" in
        1) update_repo; pull_and_start; exit 0 ;;
        2) run_wizard; exit 0 ;;
        3) do_stop; exit 0 ;;
        4) do_logs ;;
        5) do_reset; exit 0 ;;
        [Qq]*) exit 0 ;;
        *) echo "Invalid choice." ;;
    esac
done
