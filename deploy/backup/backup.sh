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
export BACKUP_ENCRYPTION_PASSPHRASE
export AWS_DEFAULT_REGION="${BACKUP_S3_REGION:-blr1}"

log() { printf '%s %s\n' "$(date -Iseconds)" "$*"; }

case "$BACKUP_ENCRYPTION_PASSPHRASE" in
  *change-me*) echo "BACKUP_ENCRYPTION_PASSPHRASE is still the example value" >&2; exit 1 ;;
esac

store() { aws --endpoint-url "$AWS_ENDPOINT_URL" s3 "$@"; }

# plain file → encrypted file → bucket. The passphrase goes through the environment, not the command line.
upload_encrypted() {
  local plain="$1" remote="$2" ok=0
  openssl enc -aes-256-cbc -pbkdf2 -salt -pass env:BACKUP_ENCRYPTION_PASSPHRASE \
    -in "$plain" -out "$plain.enc" && store cp "$plain.enc" "$remote" || ok=1
  rm -f "$plain" "$plain.enc"
  [[ $ok == 0 ]] && log "uploaded $remote"
  return $ok
}

# Drop objects older than retention (best-effort).
retire_old() {
  local folder="$1" cutoff key day
  cutoff="$(date -u -d "@$(( $(date +%s) - RETENTION_DAYS * 86400 ))" +%Y%m%d)"
  store ls "s3://${BACKUP_S3_BUCKET}/${folder}/" | awk '{print $4}' | while read -r key; do
    day="$(echo "$key" | sed -n 's/.*karobapaar-\([0-9]\{8\}\).*/\1/p')"
    if [[ -n "$day" && "$day" < "$cutoff" ]]; then
      log "retiring s3://${BACKUP_S3_BUCKET}/${folder}/${key}"
      store rm "s3://${BACKUP_S3_BUCKET}/${folder}/${key}" || true
    fi
  done || true
}

run_backup() {
  # "|| backup failed" in the loop turns off set -e in here, so each step is checked.
  local stamp url tmp
  stamp="$(TZ=Asia/Kolkata date +%Y%m%d-%H%M%S)"
  # Strip SQLAlchemy-style scheme if present; pg_dump wants postgres:// or libpq URL.
  url="${DATABASE_URL/postgresql+psycopg:\/\//postgres:\/\/}"
  url="${url/postgresql:\/\//postgres:\/\/}"

  log "starting pg_dump"
  tmp="$(mktemp)"
  # A dump that stops half-way must not be stored as if it were a good backup.
  pg_dump --no-owner --no-acl --format=plain "$url" | gzip -9 >"$tmp" || { rm -f "$tmp"; return 1; }
  upload_encrypted "$tmp" "s3://${BACKUP_S3_BUCKET}/postgres/karobapaar-${stamp}.sql.gz.enc" || return 1

  # Announcement attachments.
  if [[ -d "${BACKUP_MEDIA_DIR:-}" ]]; then
    tmp="$(mktemp)"
    tar -C "$BACKUP_MEDIA_DIR" -czf "$tmp" . || { rm -f "$tmp"; return 1; }
    upload_encrypted "$tmp" "s3://${BACKUP_S3_BUCKET}/media/karobapaar-${stamp}.tar.gz.enc" || return 1
    retire_old media
  fi
  retire_old postgres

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
