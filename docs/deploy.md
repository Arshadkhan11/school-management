# Deploy staging (DigitalOcean + Cloudflare)

You run every cloud step. The repo only ships files and scripts.

## Parked until deploy

The **deploy** workflow is manual-only for now (`workflow_dispatch`). The **CI** checks run on every pull request and on `main`; they never deploy.

**To deploy automatically**, restore the trigger in:

- `.github/workflows/deploy.yml` — put back `push:` to `main` (keep `workflow_dispatch` for force/manual)

Dockerfile, Compose, Caddy, backup scripts, and this doc stay as they are.

**Manual steps still left before a real staging cutover:**

1. DigitalOcean droplet (Bangalore, 2 GB) + `scripts/bootstrap-server.sh`
2. Cloudflare DNS (`*` and `admin`) and SSL mode Full (strict)
3. Cloudflare Origin Certificate on the server (`/etc/karobapaar/certs/`)
4. Server env file `/etc/karobapaar/staging.env` from `.env.staging.example`
5. GitHub Environment secrets (`DEPLOY_HOST`, `DEPLOY_USER`, `DEPLOY_SSH_KEY`) and GHCR pull login on the droplet
6. Spaces bucket + backup encryption passphrase (and optional heartbeat URL)
7. First deploy (Actions → Run workflow, or compose by hand) and first school via the tech panel

## Architecture

- One Ubuntu droplet in **Bangalore (BLR1)**, 2 GB RAM.
- Docker Compose: **Caddy** (TLS) → **app** (gunicorn) → **Postgres** (named volume).
- Cloudflare proxy in front, SSL mode **Full (strict)**, Cloudflare **Origin Certificate** on the droplet.
- One environment now: **staging**. Production later = separate droplet + `/etc/karobapaar/production.env` + GitHub Environment `production` with required reviewers.

**Why Caddy:** mounting a Cloudflare Origin Certificate is a two-line `tls` directive, HTTP→HTTPS is built in, and the Caddyfile stays short. Nginx would also work; Caddy is less config for this shape.

## 1. DNS (Cloudflare)

For your domain (example `example.com`):

| Type | Name | Target | Proxy |
| --- | --- | --- | --- |
| A | `@` | droplet IP | Proxied |
| A | `*` | droplet IP | Proxied |
| A | `admin` | droplet IP | Proxied (covered by `*` but explicit is fine) |

Wildcard `*.example.com` serves every school subdomain. `admin.example.com` is the tech panel + platform API.

SSL/TLS mode: **Full (strict)**.

### Block `/internal/*` at Cloudflare

Ops metrics live at `/internal/metrics/` (authenticated). Caddy already returns **404** for `/internal` and `/internal/*` on the public HTTPS site so the path never reaches the app through Cloudflare. Add a matching Cloudflare rule as defence in depth:

1. Cloudflare → Security → WAF → Custom rules (or Configuration Rules).
2. Expression: `(starts_with(http.request.uri.path, "/internal"))`
3. Action: **Block** (or Managed Challenge).

Reach metrics only from the droplet/Docker network (for example `docker compose exec app curl … http://127.0.0.1:8000/internal/metrics/` with a signed-in session cookie), never via `https://school.example.com/internal/…`.

## 2. Cloudflare Origin Certificate

1. Cloudflare → SSL/TLS → Origin Server → Create certificate.
2. Hostnames: `example.com`, `*.example.com`.
3. Save the certificate PEM and private key on the droplet only:

```bash
# as the deploy user, after step 3 (Droplet)
nano /etc/karobapaar/certs/origin.pem   # paste certificate
nano /etc/karobapaar/certs/origin.key   # paste private key
chmod 600 /etc/karobapaar/certs/origin.*
```

Never commit these files. `deploy/certs/` is gitignored via practice — keep them only under `/etc/karobapaar/certs`.

## 3. Droplet

1. Create an Ubuntu LTS droplet in **Bangalore**, 2 GB.
2. Note its public IP and your home/office public IP for SSH allowlisting.
3. As root, from your laptop (with this repo checked out):

```bash
scp scripts/bootstrap-server.sh root@DROPLET_IP:/tmp/
ssh root@DROPLET_IP \
  SSH_PUBKEY='ssh-ed25519 AAAA… your@laptop' \
  SSH_ALLOW_IP='YOUR.PUBLIC.IP.ADDR/32' \
  ALLOW_GITHUB_DEPLOY=1 \
  bash /tmp/bootstrap-server.sh
```

The script: non-root `deploy` user, SSH keys only, disables password login, unattended upgrades, 2 GB swap, Docker, UFW (80/443, and SSH).

`ALLOW_GITHUB_DEPLOY=1` lets the **Deploy** workflow reach the server: SSH accepts keys only, never root, and slows repeated tries. Leave it out to allow SSH from your address only; the workflow then cannot deploy and you deploy by hand.

The `deploy` user owns `/etc/karobapaar` and runs Docker, but has no `sudo`. For root tasks use the droplet's **Console** in DigitalOcean.

4. Copy the project to the server (or let the first deploy sync compose files):

```bash
rsync -a --exclude .git --exclude .env ./ deploy@DROPLET_IP:/opt/karobapaar/
```

5. Fill env:

```bash
scp .env.staging.example deploy@DROPLET_IP:/tmp/staging.env.example
ssh deploy@DROPLET_IP
cp /tmp/staging.env.example /etc/karobapaar/staging.env
chmod 600 /etc/karobapaar/staging.env
nano /etc/karobapaar/staging.env   # real secrets, BASE_DOMAIN, etc.
```

Generate `DJANGO_SECRET_KEY` with `python3 scripts/generate_secret_key.py` locally and paste the value.

## 4. Spaces (backups)

1. Create a private Spaces bucket in BLR1.
2. Create Spaces access keys.
3. Put endpoint, bucket, keys, and a long `BACKUP_ENCRYPTION_PASSPHRASE` in `staging.env`.
4. Optional: set `BACKUP_HEARTBEAT_URL` to a healthchecks.io (or similar) ping URL.

Each night stores two encrypted files: the database (`postgres/`) and announcement attachments (`media/`).

## Email (Brevo)

DigitalOcean blocks the usual email ports, so the app sends through Brevo over HTTPS.

1. Create a Brevo account and verify your domain there (add the DNS records it shows to Cloudflare).
2. Create an API key.
3. In `staging.env` set `NOTIFY_EMAIL_BACKEND=brevo`, `NOTIFY_EMAIL_FROM` (an address on the verified domain) and `BREVO_API_KEY`. The app refuses to start while these are example values.
4. After the first deploy, use **Forgot password?** on a real login and check the email arrives.

If Brevo asks for allowed IP addresses, add the droplet's address.

## 5. GitHub

### Environments

- Create Environment **`staging`** (no required reviewers needed for now).
- Create Environment **`production`** with **required reviewers** (manual approval) for later.

### Secrets (repository or environment)

| Secret | Purpose |
| --- | --- |
| `DEPLOY_HOST` | Droplet IP or hostname |
| `DEPLOY_USER` | `deploy` |
| `DEPLOY_SSH_KEY` | Private ed25519 key for `deploy` (restricted to this host) |

### Variables (optional)

| Variable | Default |
| --- | --- |
| `DEPLOY_PATH` | `/opt/karobapaar` |
| `ENV_FILE` | `/etc/karobapaar/staging.env` |

Package registry: Actions pushes to `ghcr.io/<owner>/<repo>:<sha>`. Make the package visible to the droplet (pat or attach the image as private and `docker login ghcr.io` once on the server as `deploy`).

## 6. First deploy

1. Push to `main` (or run **Deploy** workflow manually for `staging`).
2. Deploy window: refused **07:00–12:00 Asia/Kolkata** on working days (Sunday allowed) unless `force=true`.
3. Watch the workflow: tests → build/push image → SSH deploy (pre-deploy backup → migrate → up → smoke). Smoke failure rolls back to the previous `APP_IMAGE`.

Manual first bring-up if Actions are not ready:

```bash
cd /opt/karobapaar
export ENV_FILE=/etc/karobapaar/staging.env
# Set APP_IMAGE in the env file to a built tag, or: docker compose build
docker compose --env-file "$ENV_FILE" up -d
docker compose --env-file "$ENV_FILE" run --rm app python manage.py migrate
BASE_DOMAIN=example.com SMOKE_LOCAL=1 ./scripts/smoke-test.sh
```

## 7. Create the first school (tech panel)

1. Open `https://admin.<BASE_DOMAIN>/`.
2. Sign in as a platform user (create one with `createsuperuser` / platform bootstrap on the app container if needed).
3. Only if `KAROBAPAAR_REQUIRE_OTP=1`: complete authenticator enrollment.
4. Use **Schools** to create the school (slug → `https://<slug>.<BASE_DOMAIN>/`).
5. Create the school admin user from the panel; give them the one-time password out of band.

## Checklist you must do by hand

- [ ] Droplet in Bangalore
- [ ] Cloudflare DNS `*` + `admin` (+ apex)
- [ ] SSL Full (strict) + Origin Certificate on disk
- [ ] `bootstrap-server.sh` with your SSH key and IP
- [ ] `/etc/karobapaar/staging.env` filled (no placeholders)
- [ ] Brevo domain verified + API key + test email received
- [ ] Spaces bucket + keys + encryption passphrase
- [ ] GitHub secrets + staging environment
- [ ] GHCR pull access on the droplet
- [ ] First deploy + first school via tech panel
