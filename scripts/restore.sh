#!/usr/bin/env bash
# Restore an encrypted backup into a scratch database and print row counts.
# See docs/restore.md for the full checklist.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage:
  scripts/restore.sh --backup /path/to/file.sql.gz.enc --database-url postgres://... --passphrase-env BACKUP_ENCRYPTION_PASSPHRASE

Restores into the target DATABASE URL (use a scratch database, never production
blindly). Decrypts with openssl, gunzips, loads with psql, then prints counts.
EOF
}

BACKUP=""
DATABASE_URL=""
PASS_ENV="BACKUP_ENCRYPTION_PASSPHRASE"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --backup) BACKUP="$2"; shift 2 ;;
    --database-url) DATABASE_URL="$2"; shift 2 ;;
    --passphrase-env) PASS_ENV="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown arg: $1" >&2; usage; exit 2 ;;
  esac
done

: "${BACKUP:?--backup is required}"
: "${DATABASE_URL:?--database-url is required}"
PASS="${!PASS_ENV:-}"
: "${PASS:?Set $PASS_ENV to the encryption passphrase}"

command -v openssl >/dev/null
command -v gunzip >/dev/null
command -v psql >/dev/null

tmp_gz="$(mktemp)"
tmp_sql="$(mktemp)"
trap 'rm -f "$tmp_gz" "$tmp_sql"' EXIT

openssl enc -d -aes-256-cbc -pbkdf2 \
  -pass "pass:${PASS}" \
  -in "$BACKUP" -out "$tmp_gz"
gunzip -c "$tmp_gz" >"$tmp_sql"

echo "Loading into scratch database…"
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f "$tmp_sql"

echo "Row counts:"
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 <<'SQL'
SELECT 'school_school' AS table, COUNT(*) FROM school_school
UNION ALL SELECT 'school_user', COUNT(*) FROM school_user
UNION ALL SELECT 'school_student', COUNT(*) FROM school_student
UNION ALL SELECT 'workflow_workitem', COUNT(*) FROM workflow_workitem
UNION ALL SELECT 'school_attendancemark', COUNT(*) FROM school_attendancemark
ORDER BY 1;
SQL

echo "Restore finished."
