#!/usr/bin/env bash
# Fail if known-bad secrets reappear in the working tree (not git history).
# For a full history scan, install gitleaks: https://github.com/gitleaks/gitleaks
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

PATTERNS=(
  'Demo-school-2026'
  'django-insecure-l\(2m\)_78\$wqi\$nm_ah@x2bq4qq\*mtsivbw60so66=yvur19zj3'
)

failed=0
for pattern in "${PATTERNS[@]}"; do
  if command -v rg >/dev/null 2>&1; then
    if rg -n --hidden \
      --glob '!.git/**' \
      --glob '!.venv/**' \
      --glob '!db.sqlite3' \
      --glob '!scripts/check-secrets.sh' \
      -e "$pattern" . >/tmp/secret-hits.txt 2>/dev/null; then
      echo "Forbidden secret pattern found: $pattern"
      cat /tmp/secret-hits.txt
      failed=1
    fi
  else
    if grep -RInE \
      --exclude-dir=.git \
      --exclude-dir=.venv \
      --exclude=check-secrets.sh \
      -e "$pattern" . >/tmp/secret-hits.txt 2>/dev/null; then
      echo "Forbidden secret pattern found: $pattern"
      cat /tmp/secret-hits.txt
      failed=1
    fi
  fi
done

if [[ "$failed" -ne 0 ]]; then
  echo "Secret check failed."
  exit 1
fi
echo "Secret check passed (known-bad patterns absent from working tree)."
echo "Recommended for CI and history: gitleaks detect --source . --verbose"
