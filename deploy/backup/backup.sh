#!/usr/bin/env bash
# Nightly encrypted pg_dump → S3-compatible storage (DigitalOcean Spaces).
# Encrypts on the server before upload. Heartbeat ping on success.
set -euo pipefail

: "${DATABASE_URL:?DATABASE_URL is required}"
: "${BACKUP_S3_BUCKET:?BACKUP_S3_BUCKET is required}"
: "${BACKUP_ENCRYPTION_PASSPHRASE:?BACKUP_ENCRYPTION_PASSPHRASE is required}"

RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-14}"
SCHEDULE_HOUR="${BACKUP_HOUR_IST:-2}"
AWS_ENDPOINT_URL="${BACKUP_S3_ENDPOINT:?BACKUP_S3_ENDPOINT is required}"
export AWS_ACCESS_KEY_ID="${BACKUP_S3_ACCESS_KEY:?BACKUP_S3_ACCESS_KEY is required}"
export AWS_SECRET_ACCESS_KEY="${BACKUP_S3_SECRET_KEY:?BACKUP_S3_SECRET_KEY is required}"
export AWS_DEFAULT_REGION="${BACKUP_S3_REGION:-blr1}"

log() { printf '%s %s\n' "$(date -Iseconds)" "$*"; }

run_backup() {
  local stamp tmp enc remote
  stamp="$(TZ=Asia/Kolkata date +%Y%m%d-%H%M%S)"
  tmp="$(mktemp)"
  enc="$(mktemp)"
  remote="s3://${BACKUP_S3_BUCKET}/postgres/karobapaar-${stamp}.sql.gz.enc"

  log "starting pg_dump"
  # Strip SQLAlchemy-style scheme if present; pg_dump wants postgres:// or libpq URL.
  local url="${DATABASE_URL/postgresql+psycopg:\/\//postgres:\/\/}"
  url="${url/postgresql:\/\//postgres:\/\/}"

  pg_dump --no-owner --no-acl --format=plain "$url" | gzip -9 >"$tmp"
  openssl enc -aes-256-cbc -pbkdf2 -salt \
    -pass "pass:${BACKUP_ENCRYPTION_PASSPHRASE}" \
    -in "$tmp" -out "$enc"
  rm -f "$tmp"

  aws --endpoint-url "$AWS_ENDPOINT_URL" s3 cp "$enc" "$remote"
  rm -f "$enc"
  log "uploaded $remote"

  # Drop objects older than retention (best-effort; Spaces list + delete).
  cutoff="$(TZ=Asia/Kolkata date -d "-${RETENTION_DAYS} days" +%Y%m%d 2>/dev/null || date -u -d "-${RETENTION_DAYS} days" +%Y%m%d)"
  aws --endpoint-url "$AWS_ENDPOINT_URL" s3 ls "s3://${BACKUP_S3_BUCKET}/postgres/" \
    | awk '{print $4}' \
    | while read -r key; do
        [[ -z "$key" ]] && continue
        day="$(echo "$key" | sed -n 's/.*karobapaar-\([0-9]\{8\}\).*/\1/p')"
        if [[ -n "$day" && "$day" < "$cutoff" ]]; then
          log "retiring s3://${BACKUP_S3_BUCKET}/postgres/${key}"
          aws --endpoint-url "$AWS_ENDPOINT_URL" s3 rm "s3://${BACKUP_S3_BUCKET}/postgres/${key}" || true
        fi
      done

  if [[ -n "${BACKUP_HEARTBEAT_URL:-}" ]]; then
    curl -fsS -m 10 "$BACKUP_HEARTBEAT_URL" >/dev/null || log "heartbeat ping failed"
  fi
  log "backup ok"
}

# Pre-deploy / one-shot mode.
if [[ "${1:-}" == "once" ]]; then
  run_backup
  exit 0
fi

log "backup loop started; daily at ${SCHEDULE_HOUR}:00 Asia/Kolkata"
while true; do
  hour="$(TZ=Asia/Kolkata date +%H)"
  if [[ "$hour" == "$(printf '%02d' "$SCHEDULE_HOUR")" ]]; then
    run_backup || log "backup failed"
    # Avoid double-run in the same hour.
    sleep 3600
  fi
  sleep 60
done
