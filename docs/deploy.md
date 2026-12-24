# Deploy staging (DigitalOcean + Cloudflare)

You run every cloud step. The repo only ships files and scripts.

## How deploying works

| | What happens |
| --- | --- |
| Pull request | **CI** runs every check. Nothing goes live. |
| Merge to `main` | CI runs again. With `AUTO_DEPLOY` on, the new version then goes to staging. |
| Actions → **Deploy** → Run workflow | Deploys by hand, to staging or production. |

Each deploy: checks → build → backup → database changes → start → smoke test. If the backup fails, nothing changes. If the new version does not work, the old one comes back and the run is marked failed.

**Manual steps still left before a real staging cutover:**

1. DigitalOcean droplet (Bangalore, 2 GB) + `scripts/bootstrap-server.sh`
2. Cloudflare DNS (`*` and `admin` to the droplet; the main domain and `www` to the website host) and SSL mode Full (strict)
3. Cloudflare Origin Certificate on the server (`/etc/karobapaar/certs/`)
4. Server env file `/etc/karobapaar/staging.env` from `.env.staging.example`
5. GitHub Environment secrets (`DEPLOY_HOST`, `DEPLOY_USER`, `DEPLOY_SSH_KEY`, `DEPLOY_KNOWN_HOSTS`)
6. Spaces bucket + backup encryption passphrase (and optional heartbeat URL)
7. First deploy (Actions → Run workflow, or compose by hand), first control-panel login, and first school via the tech panel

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
| A | `*` | droplet IP | Proxied |
| A | `admin` | droplet IP | Proxied (covered by `*` but explicit is fine) |
| As your website host says | `@` (the main domain) | website host | As your website host says |
| As your website host says | `www` | website host | As your website host says |

- `*.example.com` serves every school subdomain. `admin.example.com` is the tech panel + platform API.
- `example.com` and `www.example.com` are the marketing website, on separate hosting. **Never point them at the droplet.**
- Add the `www` record even if the website is not ready. Without it, `*` sends `www` to the droplet, which has no page for it.
- Names such as `www`, `mail`, `app`, `help` and `status` are reserved, so no school can take them. The list is `RESERVED_SLUGS` in `karobapaar/platform/services.py`.

SSL/TLS mode: **Full (strict)**. It applies to the whole domain, so if the website records are Proxied, the website host needs its own valid certificate too.

### Block `/internal/*` at Cloudflare

Ops metrics live at `/internal/metrics/` (authenticated). Caddy already returns **404** for `/internal` and `/internal/*` on the public HTTPS site so the path never reaches the app through Cloudflare. Add a matching Cloudflare rule as defence in depth:

1. Cloudflare → Security → WAF → Custom rules (or Configuration Rules).
2. Expression: `(starts_with(http.request.uri.path, "/internal"))`
3. Action: **Block** (or Managed Challenge).

Reach metrics only from the droplet/Docker network (for example `docker compose exec app curl … http://127.0.0.1:8000/internal/metrics/` with a signed-in session cookie), never via `https://school.example.com/internal/…`.

## 2. Cloudflare Origin Certificate

1. Cloudflare → SSL/TLS → Origin Server → Create certificate.
2. Hostnames: `*.example.com` (this covers `admin` and every school). Cloudflare also suggests `example.com`; leaving it in does no harm. The website does not use this certificate.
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

### AI helper for teachers (optional)

1. Create a Claude Console account at platform.claude.com, add credit, and set a monthly spend limit there.
2. Create an API key and put it in `staging.env` as `ANTHROPIC_API_KEY`. Leave it empty to keep AI off.
3. Restart the app, then turn AI on for one school at a time (see "AI helper for teachers" in [how-to-use.md](how-to-use.md)).

`AI_MODEL` defaults to `claude-haiku-5-5`, the cheapest. A stronger model costs 20 to 40 times more per question.

## 5. GitHub

### Environments

- Create Environment **`staging`** (no required reviewers needed for now).
- Create Environment **`production`** with **required reviewers** (manual approval) for later.

### A key only for GitHub

On your own computer, make a separate key, so you can remove it without losing your own access:

```bash
ssh-keygen -t ed25519 -N "" -C github-deploy -f github-deploy-key
```

```bash
ssh deploy@DROPLET_IP "cat >> ~/.ssh/authorized_keys" < github-deploy-key.pub
```

Then get the server's identity, so GitHub cannot be sent to a fake server:

```bash
ssh-keyscan -t ed25519 DROPLET_IP
```

### Secrets (put them in the `staging` environment)

| Secret | Value |
| --- | --- |
| `DEPLOY_HOST` | Droplet IP |
| `DEPLOY_USER` | `deploy` |
| `DEPLOY_SSH_KEY` | Everything in `github-deploy-key`. Delete the file afterwards. |
| `DEPLOY_KNOWN_HOSTS` | The line `ssh-keyscan` printed |

### Variables

| Variable | Value |
| --- | --- |
| `AUTO_DEPLOY` | Repository variable. `true` = every merge to `main` goes to staging. Leave it out until the first deploy by hand has worked. |
| `DEPLOY_PATH` | Optional, default `/opt/karobapaar` |
| `ENV_FILE` | Optional, default `/etc/karobapaar/staging.env`. For production set it in that environment. |

The server signs in to GitHub's image store with a token that ends with each deploy, so there is no password to set up.

### Checks to require before merging

Settings → Branches → add a rule for `main` → **Require status checks to pass**, then pick:

- `Tests + migration safety + image build`
- `Full server setup`
- `Known security holes in libraries`

## 6. First deploy

1. Actions → **Deploy** → Run workflow → `staging`.
2. It refuses 07:00–12:00 India time, Monday to Saturday, unless you tick **force**. The same applies to automatic deploys: open the failed run after 12:00 and choose **Re-run all jobs**.
3. When it is green, open `https://admin.<BASE_DOMAIN>/`. You should see the sign-in page; step 7 makes your login. Do not test with `https://<BASE_DOMAIN>/`: that is the marketing website, not this app.
4. Check that backups work: `docker compose --env-file /etc/karobapaar/staging.env run --rm backup once`. Every later deploy needs a working backup.
5. Set `AUTO_DEPLOY` to `true` if you want automatic deploys.

Manual first bring-up if Actions are not ready:

```bash
cd /opt/karobapaar
export ENV_FILE=/etc/karobapaar/staging.env
docker build -t ednext365:first .
./scripts/deploy.sh ednext365:first
```

## 7. Create your login and the first school (tech panel)

1. Create the first control-panel login. On the server, as `deploy`:

   ```bash
   cd /opt/karobapaar
   docker compose --env-file /etc/karobapaar/staging.env exec app python manage.py create_platform_user
   ```

   It asks for a username (for example `super`), your name, and a password twice. Nothing appears while you type the password. It needs at least 10 characters and must not be a common password. For a support login, add `--role platform_support` at the end. Do not use Django's `createsuperuser`; it does not work with this app.
2. Open `https://admin.<BASE_DOMAIN>/` and sign in with that username and password.
3. Only if `KAROBAPAAR_REQUIRE_OTP=1`: complete authenticator enrollment.
4. Use **Schools** to create the school (slug → `https://<slug>.<BASE_DOMAIN>/`).
5. Create the school admin user from the panel; give them the one-time password out of band.

## Checklist you must do by hand

- [ ] Droplet in Bangalore
- [ ] Cloudflare DNS: `*` + `admin` → droplet, main domain + `www` → website host
- [ ] SSL Full (strict) + Origin Certificate on disk
- [ ] `bootstrap-server.sh` with your SSH key and IP
- [ ] `/etc/karobapaar/staging.env` filled (no placeholders)
- [ ] Brevo domain verified + API key + test email received
- [ ] Spaces bucket + keys + encryption passphrase
- [ ] GitHub secrets + staging environment
- [ ] Required checks on `main`
- [ ] First deploy + first control-panel login (`create_platform_user`) + first school via tech panel
- [ ] `AUTO_DEPLOY` = `true` (only if you want automatic deploys)
- [ ] Outside uptime check on `https://admin.<BASE_DOMAIN>/health`
