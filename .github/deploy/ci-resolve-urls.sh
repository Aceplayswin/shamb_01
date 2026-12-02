#!/usr/bin/env bash
# Print the canonical public URLs as KEY=value lines for GITHUB_ENV.
set -euo pipefail

valid_host() {
  [[ "$1" =~ ^[A-Za-z0-9.-]+$ ]] && [[ "$1" != .* ]] && [[ "$1" != *..* ]]
}

DOMAIN="${DOMAIN:-ranamatch.com}"
API_DOMAIN="${API_DOMAIN:-api.ranamatch.com}"
ADMIN_DOMAIN="${ADMIN_DOMAIN:-admin.ranamatch.com}"
AFFILIATE_DOMAIN="${AFFILIATE_DOMAIN:-affiliate.ranamatch.com}"
AGENT_DOMAIN="${AGENT_DOMAIN:-agent.ranamatch.com}"
SUPERADMIN_DOMAIN="${SUPERADMIN_DOMAIN:-superadmin.ranamatch.com}"
SUPERADMIN_API_DOMAIN="${SUPERADMIN_API_DOMAIN:-api.superadmin.ranamatch.com}"

for name in DOMAIN API_DOMAIN ADMIN_DOMAIN AFFILIATE_DOMAIN AGENT_DOMAIN SUPERADMIN_DOMAIN SUPERADMIN_API_DOMAIN; do
  value="${!name}"
  if ! valid_host "$value"; then
    echo "::error::$name contains an invalid host name: $value" >&2
    exit 1
  fi
done

# The production domain set is HTTPS. Certificate issuance is handled on the
# server; TLS_EMAIL is optional because certbot can register without email.
SITE_URL="${SITE_URL:-https://$DOMAIN}"
API_URL="${API_URL:-https://$API_DOMAIN}"
ADMIN_URL="${ADMIN_URL:-https://$ADMIN_DOMAIN}"
AFFILIATE_URL="${AFFILIATE_URL:-https://$AFFILIATE_DOMAIN}"
AGENT_URL="${AGENT_URL:-https://$AGENT_DOMAIN}"
SUPERADMIN_URL="${SUPERADMIN_URL:-https://$SUPERADMIN_DOMAIN}"
SUPERADMIN_API_URL="${SUPERADMIN_API_URL:-https://$SUPERADMIN_API_DOMAIN}"
WS_URL="${WS_URL:-wss://$API_DOMAIN/ws}"

for name in SITE_URL API_URL ADMIN_URL AFFILIATE_URL AGENT_URL SUPERADMIN_URL SUPERADMIN_API_URL WS_URL; do
  value="${!name}"
  printf '%s=%s\n' "$name" "${value%/}"
done
