#!/usr/bin/env sh
#
# Back up every stateful store in the TRACE-X production stack.
#
#   cd docker && ./scripts/backup.sh [output-dir]
#
# Default output directory is ./backups, relative to docker/. Each run writes a
# timestamped set:
#
#   <out>/<timestamp>/postgres.sql.gz    logical dump, restore with psql
#   <out>/<timestamp>/neo4j.dump         offline dump, restore with neo4j-admin
#   <out>/<timestamp>/MANIFEST           what was captured, and from which image
#
# Suitable for cron:
#   0 3 * * * cd /srv/trace-x/docker && ./scripts/backup.sh /var/backups/tracex
#
# IMPORTANT -- Neo4j Community cannot dump a running database. `neo4j-admin
# database dump` requires the store to be offline, so this script STOPS the
# neo4j container for the duration of that one step and starts it again
# afterwards, including on failure. Budget for that downtime, or move to a
# volume-snapshot strategy if you cannot take it. Postgres is dumped live via
# pg_dump and needs no downtime.
#
# Restores are in docs/runbooks/deployment.md; test one before you rely on this.

set -eu

COMPOSE_FILE="docker-compose.prod.yml"
OUT_ROOT="${1:-./backups}"
STAMP="$(date +%Y%m%d_%H%M%S)"
OUT="$OUT_ROOT/$STAMP"

if docker compose version >/dev/null 2>&1; then
    COMPOSE="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then
    COMPOSE="docker-compose"
else
    echo "error: neither 'docker compose' nor 'docker-compose' is available" >&2
    exit 1
fi

[ -f "$COMPOSE_FILE" ] || { echo "error: run this from the docker/ directory" >&2; exit 1; }
[ -f .env ] || { echo "error: docker/.env not found" >&2; exit 1; }

# shellcheck disable=SC1091
. ./.env
POSTGRES_USER="${POSTGRES_USER:-tracex}"
POSTGRES_DB="${POSTGRES_DB:-tracex}"

mkdir -p "$OUT"
echo "==> Backing up to $OUT"

# --- Postgres: live logical dump -------------------------------------------
echo "==> Postgres (pg_dump, no downtime)"
$COMPOSE -f "$COMPOSE_FILE" exec -T postgres \
    pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists \
    | gzip > "$OUT/postgres.sql.gz"

# gzip of an empty/failed dump still exits 0, so check the result is plausible.
if [ ! -s "$OUT/postgres.sql.gz" ] || [ "$(gzip -dc "$OUT/postgres.sql.gz" | head -c 1 | wc -c)" -eq 0 ]; then
    echo "error: postgres dump is empty -- refusing to report success" >&2
    exit 1
fi
echo "    $(du -h "$OUT/postgres.sql.gz" | cut -f1)"

# --- Neo4j: offline dump, container stopped for the duration ----------------
echo "==> Neo4j (offline dump -- stopping the container)"
neo4j_was_running=0
if [ -n "$($COMPOSE -f "$COMPOSE_FILE" ps -q neo4j 2>/dev/null)" ]; then
    neo4j_was_running=1
fi

restart_neo4j() {
    if [ "$neo4j_was_running" -eq 1 ]; then
        echo "==> Restarting neo4j"
        $COMPOSE -f "$COMPOSE_FILE" start neo4j >/dev/null 2>&1 || \
            $COMPOSE -f "$COMPOSE_FILE" up -d neo4j >/dev/null
    fi
}
trap restart_neo4j EXIT INT TERM

$COMPOSE -f "$COMPOSE_FILE" stop neo4j >/dev/null

# run --rm gives a container with the same volumes but no running server
$COMPOSE -f "$COMPOSE_FILE" run --rm --no-deps --entrypoint sh neo4j -c \
    "neo4j-admin database dump neo4j --to-path=/backups --overwrite-destination=true"

# Lift it out of the neo4j_backups volume into the output directory.
$COMPOSE -f "$COMPOSE_FILE" run --rm --no-deps --entrypoint sh neo4j -c \
    "cat /backups/neo4j.dump" > "$OUT/neo4j.dump"

[ -s "$OUT/neo4j.dump" ] || { echo "error: neo4j dump is empty" >&2; exit 1; }
echo "    $(du -h "$OUT/neo4j.dump" | cut -f1)"

restart_neo4j
trap - EXIT INT TERM

# --- Manifest ---------------------------------------------------------------
{
    echo "TRACE-X backup"
    echo "taken:     $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "host:      $(hostname)"
    echo "postgres:  $POSTGRES_DB as $POSTGRES_USER (pg_dump --clean --if-exists)"
    echo "neo4j:     database 'neo4j' (neo4j-admin database dump)"
    echo
    echo "NOT included: Redis (JWT blacklist and chat sessions are"
    echo "  reconstructible -- logged-out tokens fall back to expiry, chat"
    echo "  history is lost), Prometheus and Grafana data, and TLS certificates"
    echo "  (certbot reissues them)."
} > "$OUT/MANIFEST"

echo
echo "Done. $OUT"
ls -la "$OUT"
