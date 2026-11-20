#!/bin/sh
set -eu
if [ "$#" -ne 3 ]; then
    echo "Usage: sh restore-check.sh ENV_FILE COMPOSE_PROJECT INPUT.dump" >&2
    exit 2
fi
config=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)/compose.yml
env_file=$1 project=$2 input=$3
test -s "$input"
database=travel_restore_$(date +%s)_$$
compose() { docker compose --env-file "$env_file" -p "$project" -f "$config" exec -T postgres "$@"; }
compose createdb -U travel "$database"
trap 'compose dropdb -U travel --if-exists "$database"' EXIT
compose pg_restore -U travel -d "$database" --exit-on-error --single-transaction --no-owner < "$input"
compose psql -U travel -d "$database" -v ON_ERROR_STOP=1 <<'SQL'
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM public.shared_trip trip LEFT JOIN public.official_trip_version version
          ON version.id=trip.current_version_id AND version.trip_id=trip.trip_id
        WHERE trip.current_version_id IS NOT NULL AND version.id IS NULL
    ) THEN RAISE EXCEPTION 'A formal version pointer is broken'; END IF;
    IF EXISTS (
        SELECT 1 FROM public.shared_trip trip
        LEFT JOIN agent.trips agent_trip ON agent_trip.id=trip.trip_id AND agent_trip.owner_id=trip.owner_id
        WHERE trip.current_version_id IS NOT NULL AND (agent_trip.id IS NULL OR
            agent_trip.accepted_version_id IS DISTINCT FROM trip.current_version_id)
        AND NOT EXISTS (SELECT 1 FROM public.publication_delivery delivery
            WHERE delivery.trip_id=trip.trip_id AND delivery.version_id=trip.current_version_id AND delivery.status='pending')
    ) THEN RAISE EXCEPTION 'The Agent version projection is missing without a pending delivery'; END IF;
END $$;
SELECT (SELECT count(*) FROM public.app_user) AS accounts,
       (SELECT count(*) FROM public.shared_trip) AS trips,
       (SELECT count(*) FROM public.official_trip_version) AS official_versions,
       (SELECT count(*) FROM agent_checkpoint.checkpoints) AS checkpoints;
SQL
