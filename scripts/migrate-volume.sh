#!/bin/sh
# Migrate a legacy Docker named volume (<project>_data) to ${CELINE_DATA_DIR:-./data}.
# Idempotent: exits 0 when no legacy volume exists, when the volume has no app/celine.db,
# or when ./data/app/celine.db already exists. Keeps the legacy volume intact.
set -eu

cd "$(dirname "$0")/.."

env_data_dir=${CELINE_DATA_DIR-}
env_project=${COMPOSE_PROJECT_NAME-}
env_images=${CELINE_IMAGES-}
env_tag=${CELINE_TAG-}

file_data_dir=""
file_project=""
file_images=""
file_tag=""
if [ -f .env ]; then
    while IFS='=' read -r k v || [ -n "$k" ]; do
        k=$(printf '%s' "$k" | tr -d ' \t\r')
        v=$(printf '%s' "$v" | tr -d '\r')
        case "$v" in
            \"*\") v=${v#\"}; v=${v%\"} ;;
            \'*\') v=${v#\'}; v=${v%\'} ;;
        esac
        case "$k" in
            ''|'#'*) continue ;;
            CELINE_DATA_DIR) file_data_dir=$v ;;
            COMPOSE_PROJECT_NAME) file_project=$v ;;
            CELINE_IMAGES) file_images=$v ;;
            CELINE_TAG) file_tag=$v ;;
        esac
    done < .env
fi

DATA_DIR=${env_data_dir:-${file_data_dir:-./data}}
PROJECT_HINT=${env_project:-$file_project}
IMAGES=${env_images:-${file_images:-ghcr.io/lumiwastaken/celine-net}}
TAG=${env_tag:-${file_tag:-latest}}

mkdir -p "$DATA_DIR"
DATA_DIR=$(cd "$DATA_DIR" && pwd)

project=$(docker compose config 2>/dev/null | sed -n 's/^name: //p' | head -n 1 | tr -d '\r ' || true)
if [ -z "$project" ]; then
    raw=${PROJECT_HINT:-$(basename "$PWD")}
    project=$(printf '%s' "$raw" | tr '[:upper:]' '[:lower:]' | sed 's/[^a-z0-9_-]//g; s/^[^a-z0-9]*//')
    [ -n "$project" ] || project="celine-net"
fi

VOL=$(docker volume ls -q \
    --filter "label=com.docker.compose.project=$project" \
    --filter "label=com.docker.compose.volume=data" 2>/dev/null | head -n 1 | tr -d '\r' || true)
if [ -z "$VOL" ] && docker volume inspect "${project}_data" >/dev/null 2>&1; then
    VOL="${project}_data"
fi
[ -n "$VOL" ] || exit 0

APP_IMAGE="${IMAGES}/celine-app:${TAG}"
if docker image inspect "$APP_IMAGE" >/dev/null 2>&1; then
    HELPER="$APP_IMAGE"
else
    HELPER="alpine:3.24.2"
fi

state=$(docker run --rm -u 0:0 -v "$VOL:/src:ro" -v "$DATA_DIR:/dst:ro" \
    --entrypoint sh "$HELPER" -c '
        if [ -s /dst/app/celine.db ]; then
            echo migrated
        elif [ ! -s /src/app/celine.db ]; then
            echo empty
        else
            echo needed
        fi
    ' | tr -d '\r')
[ "$state" = "needed" ] || exit 0

ALL_PROFILES="--profile web --profile shellbox --profile shellbox-reset --profile browser --profile discord --profile whatsapp --profile reranker"
echo "Migrating Docker volume $VOL to $DATA_DIR..."
# shellcheck disable=SC2086
docker compose $ALL_PROFILES down --remove-orphans

docker run --rm -u 0:0 -v "$VOL:/src:ro" -v "$DATA_DIR:/dst" --entrypoint sh "$HELPER" -c '
    set -eu
    rm -rf /dst/app.migrating
    cp -a /src/app /dst/app.migrating
    magic=$(head -c 15 /dst/app.migrating/celine.db || true)
    src_sz=$(stat -c %s /src/app/celine.db)
    dst_sz=$(stat -c %s /dst/app.migrating/celine.db)
    if [ "$magic" != "SQLite format 3" ] || [ "$dst_sz" -le 0 ] || [ "$src_sz" != "$dst_sz" ]; then
        echo "migrate-volume: verification failed for celine.db" >&2
        rm -rf /dst/app.migrating
        exit 1
    fi
    for d in shellbox discord-link wa-link reranker shellbox-snapshots; do
        [ -d "/src/$d" ] || continue
        if [ ! -e "/dst/$d" ]; then
            cp -a "/src/$d" "/dst/$d"
        elif [ -d "/dst/$d" ] && [ -z "$(ls -A "/dst/$d")" ]; then
            cp -a "/src/$d/." "/dst/$d/"
            chown "$(stat -c %u:%g "/src/$d")" "/dst/$d"
            chmod "$(stat -c %a "/src/$d")" "/dst/$d"
        fi
    done
    if [ -d /dst/app ] && [ ! -s /dst/app/celine.db ]; then
        rm -rf /dst/app
    fi
    mv /dst/app.migrating /dst/app
'

echo "Migrated volume $VOL to $DATA_DIR. After verifying your data, remove the old volume with: docker volume rm $VOL"
