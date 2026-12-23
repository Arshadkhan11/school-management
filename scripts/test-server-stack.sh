#!/usr/bin/env bash
# Start the real server setup (Caddy, app, Postgres, worker, backup) with throwaway values
# and check it. Used by CI. Needs Docker, and ports 80 and 443 free. Not for a live server.
set -euo pipefail
cd "$(dirname "$0")/.."

[[ ! -e /etc/karobapaar ]] || { echo "This looks like a real server. Stopping." >&2; exit 1; }

WORK="$(mktemp -d)"
export COMPOSE_PROJECT_NAME=ednext-stack-test
export ENV_FILE="$WORK/test.env" ORIGIN_CERT_DIR="$WORK/certs"
dc() { docker compose --env-file "$ENV_FILE" "$@"; }
finish() {
  local code=$?
  [[ $code == 0 ]] || dc logs --tail 40 || true
  dc down -v >/dev/null 2>&1 || true
  rm -rf "$WORK"
  exit $code
}
trap finish EXIT
step() { echo "== $*"; }

mkdir -p "$ORIGIN_CERT_DIR" "$WORK/bucket"
chmod 755 "$WORK"; chmod 777 "$WORK/bucket"
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=stack.test" \
  -addext "subjectAltName=DNS:stack.test,DNS:*.stack.test" \
  -keyout "$ORIGIN_CERT_DIR/origin.key" -out "$ORIGIN_CERT_DIR/origin.pem" 2>/dev/null

DB_PASS="$(openssl rand -hex 16)"
sed -e "s/example\.com/stack.test/g" \
  -e "s/^DJANGO_SECRET_KEY=.*/DJANGO_SECRET_KEY=$(openssl rand -hex 40)/" \
  -e "s/change-me-db-password/$DB_PASS/g" \
  -e "s/^BACKUP_ENCRYPTION_PASSPHRASE=.*/BACKUP_ENCRYPTION_PASSPHRASE=$(openssl rand -hex 16)/" \
  -e "s#^BACKUP_S3_ENDPOINT=.*#BACKUP_S3_ENDPOINT=http://127.0.0.1:9#" \
  -e "s/^NOTIFY_EMAIL_BACKEND=.*/NOTIFY_EMAIL_BACKEND=console/" \
  -e "s#^APP_IMAGE=.*#APP_IMAGE=ednext-stack-test:local#" \
  -e "s#^ENV_FILE=.*#ENV_FILE=$ENV_FILE#" \
  -e "s#^ORIGIN_CERT_DIR=.*#ORIGIN_CERT_DIR=$ORIGIN_CERT_DIR#" \
  .env.staging.example >"$ENV_FILE"

image_now() { grep '^APP_IMAGE=' "$ENV_FILE" | cut -d= -f2-; }
site_up() { BASE_DOMAIN=stack.test SMOKE_LOCAL=1 bash scripts/smoke-test.sh; }

step "First deploy on an empty server"
docker build -q -t ednext-stack-test:local .
bash scripts/deploy.sh ednext-stack-test:local
[[ "$(image_now)" == ednext-stack-test:local ]]

step "A failed backup stops the deploy"
docker tag ednext-stack-test:local ednext-stack-test:next
if bash scripts/deploy.sh ednext-stack-test:next >"$WORK/out.txt" 2>&1; then
  echo "deployed without a backup" >&2; exit 1
fi
grep -q "backup failed, so nothing was changed" "$WORK/out.txt" || { cat "$WORK/out.txt" >&2; exit 1; }
[[ "$(image_now)" == ednext-stack-test:local ]]

step "A broken version is taken back"
printf 'FROM ednext-stack-test:local\nCMD ["sleep", "600"]\n' | docker build -q -t ednext-stack-test:broken -
if SKIP_BACKUP=1 DEPLOY_WAIT_SECONDS=60 bash scripts/deploy.sh ednext-stack-test:broken >"$WORK/out.txt" 2>&1; then
  echo "a broken version counted as a good deploy" >&2; exit 1
fi
grep -q "old version is live again" "$WORK/out.txt" || { cat "$WORK/out.txt" >&2; exit 1; }
[[ "$(image_now)" == ednext-stack-test:local ]]
site_up

step "A good update goes live"
SKIP_BACKUP=1 bash scripts/deploy.sh ednext-stack-test:next
[[ "$(image_now)" == ednext-stack-test:next ]]

step "A visitor cannot fake their address"
curl -sk -o /dev/null --connect-to ::127.0.0.1:443 -H 'CF-Connecting-IP: 6.6.6.6' -H 'X-Real-IP: 6.6.6.6' \
  "https://admin.stack.test/login/?probe=1"
sleep 1
seen="$(dc logs app --no-log-prefix | grep '"/login/"' | tail -1)"
echo "$seen" | grep -q client_ip || { echo "no address in the log: $seen" >&2; exit 1; }
if echo "$seen" | grep -q '6\.6\.6\.6'; then echo "fake address accepted" >&2; exit 1; fi

step "Attachments survive an update"
dc exec -T app sh -c 'mkdir -p /app/media/announcements && echo keep-me > /app/media/announcements/t.txt'
dc up -d --force-recreate --wait --wait-timeout 180 app
dc exec -T app grep -q keep-me /app/media/announcements/t.txt

step "Backup holds the database and the attachments"
cat >"$WORK/aws" <<'STUB'
#!/bin/sh
# Stand-in for the storage service: "cp" keeps the file, everything else does nothing.
while [ $# -gt 0 ] && [ "$1" != cp ]; do shift; done
[ "${1:-}" = cp ] || exit 0
cp "$2" "/bucket/$(echo "$3" | tr '/:' '__')"
chmod 644 /bucket/*
STUB
chmod 755 "$WORK/aws"
dc run --rm -v "$WORK/aws:/usr/local/bin/aws:ro" -v "$WORK/bucket:/bucket" backup once
BACKUP_ENCRYPTION_PASSPHRASE="$(grep ^BACKUP_ENCRYPTION_PASSPHRASE= "$ENV_FILE" | cut -d= -f2-)"
export BACKUP_ENCRYPTION_PASSPHRASE
open_backup() { openssl enc -d -aes-256-cbc -pbkdf2 -pass env:BACKUP_ENCRYPTION_PASSPHRASE -in "$1"; }
open_backup "$WORK"/bucket/*.sql.gz.enc | gunzip >"$WORK/dump.sql"
grep -q 'CREATE TABLE public.school_school ' "$WORK/dump.sql"
open_backup "$WORK"/bucket/*.tar.gz.enc | tar -tzf - >"$WORK/files.txt"
grep -q announcements/t.txt "$WORK/files.txt"

echo "Server setup works."
