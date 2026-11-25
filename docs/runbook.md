# Runbook

## Deploy (staging)

1. Merge to `main` or run **Deploy** with environment `staging`.
2. If it is 07:00–12:00 IST on a working day, either wait or re-run with `force=true`.
3. Confirm the workflow green: tests, image push, SSH deploy, smoke.
4. Spot-check `https://admin.<domain>/` and one school login.

Production (later): same workflow, environment `production` (required reviewer). Separate droplet and `/etc/karobapaar/production.env`.

## Roll back

On the droplet:

```bash
cd /opt/karobapaar
ENV_FILE=/etc/karobapaar/staging.env
# Set APP_IMAGE to the previous sha tag in the env file
sudo sed -i 's|^APP_IMAGE=.*|APP_IMAGE=ghcr.io/OWNER/REPO:PREVIOUS_SHA|' "$ENV_FILE"
docker compose --env-file "$ENV_FILE" pull app
docker compose --env-file "$ENV_FILE" up -d
BASE_DOMAIN=… SMOKE_BASE_URL=http://127.0.0.1 SMOKE_SCHEME=http ./scripts/smoke-test.sh
```

A failed smoke test in Actions already attempts this automatically.

## Restore

See [restore.md](restore.md). Always restore into scratch first and compare row counts.

## Rotate a secret

1. Generate the new value (`scripts/generate_secret_key.py` for Django, openssl/Spaces console for others).
2. Edit `/etc/karobapaar/staging.env` on the server.
3. `docker compose --env-file … up -d` (recreate app/backup as needed).
4. For `DJANGO_SECRET_KEY`, all sessions invalidate — warn staff.
5. For Spaces or encryption passphrase, keep the old passphrase until you confirm new backups decrypt.

## Add a school

1. `https://admin.<domain>/` → Schools → create (slug, name, subscription).
2. Create the school admin; send the one-time password securely.
3. DNS is already covered by `*.domain` — no per-school DNS change.

## Morning checks (≈ 08:00 IST)

- [ ] Uptime monitor green for `/health` on a school host and admin host
- [ ] No burst of 5xx in logs / Grafana
- [ ] Disk &lt; 80%, memory &lt; 85%
- [ ] Backup heartbeat succeeded overnight
- [ ] After 10:00 IST on a working day: at least some registers submitted (office process / SQL / future alert)
- [ ] Failed-login spike? Check axes / Cloudflare WAF

## Logs

```bash
docker compose --env-file /etc/karobapaar/staging.env logs -f app caddy
```

App logs are JSON lines (`request_id`, `school_slug`, `user_id`, `path`, `status`, `duration_ms`). Never passwords, tokens, or student/parent names.
