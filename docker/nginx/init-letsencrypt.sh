#!/usr/bin/env sh
#
# First-time TLS certificate issuance for TRACE-X.
#
# Run this ONCE, on the deployment host, before the first
# `docker compose -f docker-compose.prod.yml up -d`. Afterwards the certbot
# service renews automatically and this script is not needed again.
#
#   cd docker && ./nginx/init-letsencrypt.sh
#
# Why a script is needed at all: nginx will not start without a certificate
# (the :443 server block references one), but the ACME http-01 challenge needs
# nginx already serving :80. This breaks that cycle by planting a throwaway
# self-signed certificate, starting nginx against it, obtaining the real
# certificate over the now-working challenge path, and swapping it in.
#
# Prerequisites:
#   - TRACEX_DOMAIN and CERTBOT_EMAIL set in docker/.env
#   - the domain's A/AAAA record already pointing at this host
#   - ports 80 and 443 reachable from the internet (Let's Encrypt must connect)

set -eu

COMPOSE_FILE="docker-compose.prod.yml"

# Resolve compose v2 (`docker compose`) or v1 (`docker-compose`).
if docker compose version >/dev/null 2>&1; then
    COMPOSE="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then
    COMPOSE="docker-compose"
else
    echo "error: neither 'docker compose' nor 'docker-compose' is available" >&2
    exit 1
fi

if [ ! -f "$COMPOSE_FILE" ]; then
    echo "error: $COMPOSE_FILE not found -- run this from the docker/ directory" >&2
    exit 1
fi

if [ ! -f .env ]; then
    echo "error: docker/.env not found. Copy .env.example to .env and fill it in." >&2
    exit 1
fi

# shellcheck disable=SC1091
. ./.env

: "${TRACEX_DOMAIN:?TRACEX_DOMAIN must be set in docker/.env}"
: "${CERTBOT_EMAIL:?CERTBOT_EMAIL must be set in docker/.env}"

# Let's Encrypt rate-limits failed issuance hard (5 failures per account, per
# hostname, per hour). Set CERTBOT_STAGING=1 in docker/.env to rehearse against
# the staging CA first -- the resulting certificate is untrusted by browsers,
# so unset it and re-run this script to get a real one.
STAGING_ARG=""
if [ "${CERTBOT_STAGING:-0}" = "1" ]; then
    STAGING_ARG="--staging"
    echo "==> STAGING mode: the issued certificate will NOT be browser-trusted."
fi

CERT_PATH="/etc/letsencrypt/live/$TRACEX_DOMAIN"

echo "==> Issuing for: $TRACEX_DOMAIN  (contact: $CERTBOT_EMAIL)"

# If a real certificate is already present, don't burn a rate-limit slot.
if $COMPOSE -f "$COMPOSE_FILE" run --rm --entrypoint sh certbot \
        -c "[ -s $CERT_PATH/fullchain.pem ] && [ ! -f $CERT_PATH/.tracex-dummy ]" 2>/dev/null; then
    echo "==> A certificate for $TRACEX_DOMAIN already exists. Nothing to do."
    echo "    (To force reissue: $COMPOSE -f $COMPOSE_FILE run --rm certbot \\"
    echo "       certonly --webroot -w /var/www/certbot -d $TRACEX_DOMAIN --force-renewal)"
    exit 0
fi

echo "==> Planting a temporary self-signed certificate so nginx can start"
$COMPOSE -f "$COMPOSE_FILE" run --rm --entrypoint sh certbot -c "
    set -e
    mkdir -p '$CERT_PATH'
    openssl req -x509 -nodes -newkey rsa:2048 -days 1 \
        -keyout '$CERT_PATH/privkey.pem' \
        -out '$CERT_PATH/fullchain.pem' \
        -subj '/CN=$TRACEX_DOMAIN' 2>/dev/null
    cp '$CERT_PATH/fullchain.pem' '$CERT_PATH/chain.pem'
    touch '$CERT_PATH/.tracex-dummy'
"

echo "==> Starting nginx against the temporary certificate"
$COMPOSE -f "$COMPOSE_FILE" up -d nginx

# Give nginx a moment to bind :80 before Let's Encrypt tries the challenge.
echo "==> Waiting for nginx to accept connections"
i=0
while [ "$i" -lt 30 ]; do
    if $COMPOSE -f "$COMPOSE_FILE" exec -T nginx nginx -t >/dev/null 2>&1; then
        break
    fi
    i=$((i + 1))
    sleep 1
done

echo "==> Removing the temporary certificate"
$COMPOSE -f "$COMPOSE_FILE" run --rm --entrypoint sh certbot -c "rm -rf '$CERT_PATH'"

echo "==> Requesting the real certificate from Let's Encrypt"
$COMPOSE -f "$COMPOSE_FILE" run --rm --entrypoint certbot certbot \
    certonly --webroot -w /var/www/certbot \
    $STAGING_ARG \
    --email "$CERTBOT_EMAIL" \
    -d "$TRACEX_DOMAIN" \
    --rsa-key-size 4096 \
    --agree-tos \
    --no-eff-email \
    --non-interactive

echo "==> Reloading nginx onto the real certificate"
$COMPOSE -f "$COMPOSE_FILE" exec -T nginx nginx -s reload

echo
echo "Done. https://$TRACEX_DOMAIN should now serve a valid certificate."
echo "Bring up the rest of the stack with:"
echo "  $COMPOSE -f $COMPOSE_FILE up -d"
