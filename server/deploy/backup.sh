#!/bin/sh
set -eu
umask 077
if [ "$#" -ne 3 ]; then
    echo "Usage: sh backup.sh ENV_FILE COMPOSE_PROJECT OUTPUT.dump" >&2
    exit 2
fi
config=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)/compose.yml
env_file=$1 project=$2 output=$3
if [ -e "$output" ]; then
    echo "Destination exists; choose a new backup name." >&2
    exit 2
fi
temporary=$(mktemp "$(dirname -- "$output")/.travel-dump.XXXXXXXX")
trap 'rm -f -- "$temporary"' EXIT HUP INT TERM
docker compose --env-file "$env_file" -p "$project" -f "$config" exec -T postgres \
    pg_dump -U travel -d travel --format=custom --no-owner --no-privileges > "$temporary"
test -s "$temporary"
ln -- "$temporary" "$output"
printf 'Backup saved: %s\n' "$output"
