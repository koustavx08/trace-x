#!/usr/bin/env sh
#
# Pre-deploy check for the TRACE-X production stack.
#
#   cd docker && ./scripts/preflight.sh
#
# Validates the deploy-level configuration that lives in docker/.env and is
# consumed by docker-compose.prod.yml -- the domain, the TLS contact, and the
# secrets the compose file refuses to default. This is deliberately separate
# from apps/api/scripts/validate_env.py, which loads the backend's pydantic
# Settings and so can only see variables the application itself reads; it knows
# nothing about TRACEX_DOMAIN, CERTBOT_EMAIL or ADMIN_BIND_HOST. Run both.
#
# Exits non-zero if anything would break the deploy. Warnings do not fail.

set -eu

FAIL=0
WARN=0
ok()   { printf '  [ ok ] %s\n' "$1"; }
bad()  { printf '  [FAIL] %s\n' "$1"; FAIL=$((FAIL + 1)); }
warn() { printf '  [warn] %s\n' "$1"; WARN=$((WARN + 1)); }

[ -f docker-compose.prod.yml ] || { echo "error: run this from the docker/ directory" >&2; exit 1; }

echo "TRACE-X deploy preflight"
echo

# --- docker/.env ------------------------------------------------------------
echo "Configuration"
if [ ! -f .env ]; then
    bad ".env is missing -- cp .env.example .env and fill it in"
    echo
    echo "$FAIL blocking issue(s)."
    exit 1
fi
ok ".env present"

# shellcheck disable=SC1091
. ./.env

require() {
    eval "v=\${$1:-}"
    if [ -z "$v" ]; then
        bad "$1 is unset or empty${2:+ -- $2}"
    else
        ok "$1 set"
    fi
}

require TRACEX_DOMAIN "nginx server_name and the certificate paths"
require CERTBOT_EMAIL "Let's Encrypt expiry notices"
require SECRET_KEY    "JWT signing"
require POSTGRES_PASSWORD
require NEO4J_PASSWORD
require REDIS_PASSWORD "Redis holds the JWT blacklist; an open instance is an auth bypass"
require GRAFANA_ADMIN_PASSWORD

# SECRET_KEY strength -- the backend requires >= 32 characters in production.
if [ -n "${SECRET_KEY:-}" ]; then
    n=$(printf '%s' "$SECRET_KEY" | wc -c)
    if [ "$n" -lt 32 ]; then
        bad "SECRET_KEY is $n characters; production requires at least 32"
    else
        ok "SECRET_KEY length ($n characters)"
    fi
    case "$SECRET_KEY" in
        test|changeme|secret|trace-x-super-secret-key-change-in-production)
            bad "SECRET_KEY is a placeholder value" ;;
    esac
fi

# Dev-default passwords must not survive into production. Written as explicit
# `if` blocks rather than `[ ... ] && bad ...`: under `set -e` the latter only
# survives a false test because of a POSIX exemption for non-final commands in
# an && list, which is too subtle to rely on.
if [ "${NEO4J_PASSWORD:-}" = "tracexneo4j" ]; then
    bad "NEO4J_PASSWORD is still the dev default"
fi
if [ "${POSTGRES_PASSWORD:-}" = "tracex" ]; then
    bad "POSTGRES_PASSWORD is still the dev default"
fi

# CORS must name the same origin nginx serves, or every browser call fails.
if [ -n "${TRACEX_DOMAIN:-}" ] && [ -n "${CORS_ORIGINS:-}" ]; then
    case "$CORS_ORIGINS" in
        *"$TRACEX_DOMAIN"*) ok "CORS_ORIGINS includes $TRACEX_DOMAIN" ;;
        *) bad "CORS_ORIGINS does not mention $TRACEX_DOMAIN -- browser requests will be blocked" ;;
    esac
fi

case "${TRACEX_DOMAIN:-}" in
    *.example.com|tracex.yourdomain.com) bad "TRACEX_DOMAIN is still a placeholder" ;;
esac

if [ "${CERTBOT_STAGING:-0}" = "1" ]; then
    warn "CERTBOT_STAGING=1 -- certificates will NOT be browser-trusted"
fi

echo
echo "Exposure"
# ADMIN_BIND_HOST widens the admin ports beyond loopback when set.
case "${ADMIN_BIND_HOST:-127.0.0.1}" in
    127.0.0.1|localhost) ok "admin ports bound to loopback only" ;;
    0.0.0.0) bad "ADMIN_BIND_HOST=0.0.0.0 publishes Postgres, Redis, Neo4j, Prometheus and Grafana to the internet" ;;
    *) warn "ADMIN_BIND_HOST=${ADMIN_BIND_HOST} -- confirm that interface is not public" ;;
esac

echo
echo "Compose"
if docker compose version >/dev/null 2>&1; then
    COMPOSE="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then
    COMPOSE="docker-compose"
else
    bad "neither 'docker compose' nor 'docker-compose' is installed"
    COMPOSE=""
fi

if [ -n "$COMPOSE" ]; then
    ok "$COMPOSE available"
    if $COMPOSE -f docker-compose.prod.yml config --quiet 2>/dev/null; then
        ok "docker-compose.prod.yml resolves"
    else
        bad "docker-compose.prod.yml failed to resolve -- run: $COMPOSE -f docker-compose.prod.yml config"
    fi
fi

echo
echo "DNS and reachability"
if [ -z "${TRACEX_DOMAIN:-}" ]; then
    warn "skipped -- TRACEX_DOMAIN is not set"
elif [ -n "${TRACEX_DOMAIN:-}" ]; then
    resolved=""
    if command -v getent >/dev/null 2>&1; then
        resolved=$(getent hosts "$TRACEX_DOMAIN" 2>/dev/null | head -1 | cut -d' ' -f1)
    elif command -v dig >/dev/null 2>&1; then
        resolved=$(dig +short "$TRACEX_DOMAIN" 2>/dev/null | head -1)
    fi
    if [ -n "$resolved" ]; then
        ok "$TRACEX_DOMAIN resolves to $resolved"
        warn "confirm $resolved is THIS host -- Let's Encrypt connects back to it on :80"
    else
        bad "$TRACEX_DOMAIN does not resolve -- certificate issuance will fail"
    fi
fi

echo
if [ "$FAIL" -gt 0 ]; then
    echo "$FAIL blocking issue(s), $WARN warning(s). Fix the failures before deploying."
    exit 1
fi
echo "Preflight passed ($WARN warning(s))."
echo
echo "Next:"
echo "  ./nginx/init-letsencrypt.sh          # once, to obtain certificates"
echo "  $COMPOSE -f docker-compose.prod.yml up -d"
