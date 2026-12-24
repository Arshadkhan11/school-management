#!/usr/bin/env bash
# Post-deploy smoke checks. Exit non-zero on any failure (caller may roll back).
set -euo pipefail

BASE_DOMAIN="${BASE_DOMAIN:?BASE_DOMAIN is required}"
SCHEME="${SMOKE_SCHEME:-https}"
# Optional: a real school to test. Empty on the first deploy, when no school exists yet.
SCHOOL_SLUG="${SMOKE_SCHOOL_SLUG:-}"
ADMIN_HOST="admin.${BASE_DOMAIN}"
SCHOOL_HOST="${SCHOOL_SLUG:-admin}.${BASE_DOMAIN}"
UNKNOWN_HOST="no-such-school-${RANDOM}.${BASE_DOMAIN}"

fail() { echo "SMOKE FAIL: $*" >&2; exit 1; }
ok() { echo "SMOKE OK: $*"; }

# On the server itself: SMOKE_LOCAL=1 asks our own Caddy over HTTPS. Its certificate is
# signed by Cloudflare for Cloudflare, so it is not checked here.
curl() {
  if [[ "${SMOKE_LOCAL:-0}" == "1" ]]; then
    command curl -k --connect-to "::127.0.0.1:443" "$@"
  else
    command curl "$@"
  fi
}

echo "Smoke against ${SCHEME}:// (Host headers for ${BASE_DOMAIN})"

# Prefer hitting the local proxy if SMOKE_BASE_URL is set (e.g. http://127.0.0.1).
ROOT="${SMOKE_BASE_URL:-${SCHEME}://${SCHOOL_HOST}}"

# /health — empty 200
health_code="$(curl -sS -o /tmp/smoke-health.body -w '%{http_code}' --max-time 20 \
  -H "Host: ${SCHOOL_HOST}" "${SMOKE_BASE_URL:-${SCHEME}://${SCHOOL_HOST}}/health" || true)"
[[ "$health_code" == "200" ]] || fail "/health returned ${health_code}"
[[ ! -s /tmp/smoke-health.body ]] || fail "/health body was not empty"
ok "/health 200 empty"

# Login page on school subdomain
if [[ -n "$SCHOOL_SLUG" ]]; then
login_code="$(curl -sS -o /tmp/smoke-login.html -w '%{http_code}' --max-time 20 \
  -H "Host: ${SCHOOL_HOST}" "${SMOKE_BASE_URL:-${SCHEME}://${SCHOOL_HOST}}/login/" || true)"
[[ "$login_code" == "200" ]] || fail "school login returned ${login_code}"
grep -qi 'password\|sign in\|log in\|username' /tmp/smoke-login.html \
  || fail "school login page missing expected fields"
ok "school login ${SCHOOL_HOST}"
fi

# Login page on admin host
admin_code="$(curl -sS -o /tmp/smoke-admin.html -w '%{http_code}' --max-time 20 \
  -H "Host: ${ADMIN_HOST}" "${SMOKE_BASE_URL:-${SCHEME}://${ADMIN_HOST}}/login/" || true)"
[[ "$admin_code" == "200" ]] || fail "admin login returned ${admin_code}"
grep -q csrfmiddlewaretoken /tmp/smoke-admin.html || fail "admin login is not the real sign-in page"
page_css="$(grep -oE '/static/css/app[^"]*\.css' /tmp/smoke-admin.html | head -1)"
[[ -n "$page_css" ]] || fail "admin login has no styles"
css_code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 20 \
  -H "Host: ${ADMIN_HOST}" "${SMOKE_BASE_URL:-${SCHEME}://${ADMIN_HOST}}${page_css}" || true)"
[[ "$css_code" == "200" ]] || fail "the page's styles returned ${css_code}"
ok "admin login ${ADMIN_HOST}"

# Unknown subdomain → 404
unknown_code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 20 \
  -H "Host: ${UNKNOWN_HOST}" "${SMOKE_BASE_URL:-${SCHEME}://${UNKNOWN_HOST}}/" || true)"
[[ "$unknown_code" == "404" ]] || fail "unknown host returned ${unknown_code}, expected 404"
ok "unknown subdomain 404"

# Static file
static_code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 20 \
  -H "Host: ${SCHOOL_HOST}" "${SMOKE_BASE_URL:-${SCHEME}://${SCHOOL_HOST}}/static/css/app.css" || true)"
[[ "$static_code" == "200" ]] || fail "static css returned ${static_code}"
ok "static css"

echo "All smoke checks passed."
