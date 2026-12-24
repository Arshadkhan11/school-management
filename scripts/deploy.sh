#!/usr/bin/env bash
# Put one app version live on this server, and go back to the old one if it does not work.
# GitHub's Deploy workflow runs this. By hand:
#   cd /opt/karobapaar && ./scripts/deploy.sh ghcr.io/owner/repo:<commit>
set -euo pipefail

NEW_IMAGE="${1:?Usage: scripts/deploy.sh IMAGE}"
export ENV_FILE="${ENV_FILE:-/etc/karobapaar/staging.env}"
WAIT="${DEPLOY_WAIT_SECONDS:-180}"
cd "$(dirname "$0")/.."

[[ -s "$ENV_FILE" ]] || { echo "$ENV_FILE is missing or empty. Fill it in first." >&2; exit 1; }

# No command below may read from the terminal: over SSH it would hang or eat its input.
exec </dev/null

dc() { docker compose --env-file "$ENV_FILE" "$@"; }
setting() { grep -E "^$1=" "$ENV_FILE" | tail -n1 | cut -d= -f2- || true; }
use_image() {
  if grep -q '^APP_IMAGE=' "$ENV_FILE"; then
    sed -i "s|^APP_IMAGE=.*|APP_IMAGE=$1|" "$ENV_FILE"
  else
    echo "APP_IMAGE=$1" >>"$ENV_FILE"
  fi
}
have_image() { docker image inspect "$1" >/dev/null 2>&1 || docker pull -q "$1"; }
start() {
  dc up -d --wait --wait-timeout "$WAIT" && dc restart caddy && sleep 3 # restart: read a changed Caddyfile
}
site_works() {
  BASE_DOMAIN="$(setting BASE_DOMAIN)" SMOKE_LOCAL=1 bash scripts/smoke-test.sh
}

OLD_IMAGE=""
if [[ -n "$(dc ps -q --status running app)" ]]; then OLD_IMAGE="$(setting APP_IMAGE)"; fi
echo "Now: ${OLD_IMAGE:-nothing running}"
echo "New: $NEW_IMAGE"

have_image "$NEW_IMAGE"
dc build -q backup

# A running site has data to lose, so no backup means no deploy.
if [[ -n "$OLD_IMAGE" ]]; then
  if [[ "${SKIP_BACKUP:-0}" == "1" ]]; then
    echo "WARNING: deploying without a backup, as asked"
  elif ! dc run --rm -T backup once; then
    echo "The backup failed, so nothing was changed. Fix the backup, then deploy again." >&2
    exit 1
  fi
fi

go_live() {
  use_image "$NEW_IMAGE" \
    && dc run --rm -T app python manage.py migrate --noinput \
    && start \
    && site_works
}

if ! go_live; then
  echo "The new version did not work." >&2
  dc logs --tail 40 app >&2 || true
  if [[ -n "$OLD_IMAGE" ]]; then
    echo "Going back to $OLD_IMAGE" >&2
    use_image "$OLD_IMAGE"
    if have_image "$OLD_IMAGE" && start && site_works; then
      echo "The old version is live again." >&2
    else
      echo "GOING BACK ALSO FAILED. The site may be down: see docs/runbook.md." >&2
    fi
  fi
  exit 1
fi

# Keep this version and the last one; older ones fill the disk.
docker image ls --format '{{.Repository}}:{{.Tag}}' "${NEW_IMAGE%:*}" | while read -r image; do
  [[ "$image" == "$NEW_IMAGE" || "$image" == "$OLD_IMAGE" ]] || docker image rm "$image" >/dev/null || true
done
echo "Live: $NEW_IMAGE"
