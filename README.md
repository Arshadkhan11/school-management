# Ednext365

School office app. Many schools share one database. Each school is a subdomain and sees only its own students, teachers, parents, sections, attendance, and workflow items. A school can write data only while its subscription is in the full state. Payments are recorded by hand. The tech team manages schools from a panel or from the platform API.

## How to use (testers & client)

**Live app:** https://karo-bapaar.apps.grok.bot  
**GitHub:** https://github.com/Arshadkhan11/school-management

Full walkthrough: **[docs/how-to-use.md](docs/how-to-use.md)**  
Local QA / cybersecurity setup: **[docs/tester-guide.md](docs/tester-guide.md)**

Short version:

1. Open the live URL (invite testers from the app’s sharing settings).
2. Owner signs in as `super` with the configured bootstrap password.
3. Create school users in the app; send each tester their username and password privately.
4. On the hosted URL, school users type `schoolslug:username` (example: `sunrise:T184220`).
5. Sign-in is username + password only; set `KAROBAPAAR_REQUIRE_OTP=1` later if you want two-factor.

The Django app package is `school`. The product is Ednext365; the internal package, env variable prefix, and server paths still use the earlier name `karobapaar` so existing deployments keep working. The platform app lives at `karobapaar/platform` (app label `platform`) so it does not shadow Python's standard-library `platform` module.

Daily attendance is a WorkItem (`kind=attendance`) per section per day. Teachers save a draft and submit; the first submit publishes and goes live. Edits are allowed until the school's cutoff (default 11:00 Asia/Kolkata). After that, a correction needs coordinator or admin approval (the requester cannot approve their own). Parents see only the live published version. Admins and coordinators can **Mark as cover** when a class teacher is absent. Students, parents, teachers, and sections are **archived** (not hard-deleted) from the office UI. Management has a read-only attendance board. The workflow sandbox and styleguide show only when `DEBUG` is on (or to platform staff); teachers and coordinators never see them.

**Announcements** (admin/coordinator): school-wide or selected sections; parents and teachers see only what is addressed to them. Attachments (images/PDF, 5 MB) are stored under `MEDIA_ROOT` (outside the web root) and streamed after ACL checks — there is no public `/media/` URL.

**Leave:** parents apply for their own children (class teacher approves; coordinator can override); teachers apply for themselves (coordinator approves). Approved student leave marks attendance **On leave** via a superseding revision and is excluded from the monthly attendance % denominator: `(present + late) / (working days so far − approved leave days)`; future days never count.

**Notifications (Phase 8a):** domain actions write in-app notification + delivery outbox rows in the same transaction. A `notify-worker` Compose service sends email (console/file in dev, Amazon SES in production). Parents can tune preferences except absence alerts. WhatsApp and push are not built yet — channel enums and provider interface leave room for them.

## Configuration

Every secret and host-specific value comes from the environment (or a local `.env` file, which is gitignored). Nothing secret is committed.

| Variable | Required in production | What it does |
| --- | --- | --- |
| `DJANGO_SECRET_KEY` | Yes | Django signing key for sessions and cookies. |
| `DJANGO_DEBUG` | Yes (set `0`) | `1` for local development. Defaults to `0`. |
| `ALLOWED_HOSTS` | Yes | Comma-separated hosts, e.g. `school.example.com,.example.com`. |
| `BASE_DOMAIN` | Yes | Parent domain for school subdomains, e.g. `example.com`. |
| `DATABASE_URL` | Yes | Database connection. `postgres://USER:PASSWORD@HOST:5432/DBNAME` or `sqlite:///…`. |
| `DJANGO_SECURE_COOKIES` | No | Defaults to `1` when DEBUG is off, `0` when on. |
| `CSRF_TRUSTED_ORIGINS` | Often | Comma-separated origins for CSRF, e.g. `https://school.example.com`. |
| `SHOW_DEMO_LOGINS` | No | `1` only with DEBUG to show sample usernames on sign-in (never passwords). |
| `ALLOW_DEMO_SEED` | No | With `seed --allow-production`, allows seeding when DEBUG is off. On managed hosting, seed runs only when this is explicitly set to `1` (never auto-enabled). |
| `PLATFORM_BOOTSTRAP_PASSWORD` | Hosted first boot | Creates the first platform user `super` when no platform users exist. Prefer rotating after first sign-in. |
| `PLATFORM_BOOTSTRAP_FORCE` | No | Set to `1` once to reset `super` password from `PLATFORM_BOOTSTRAP_PASSWORD` and clear its authenticator (then remove this flag). |
| `KAROBAPAAR_REQUIRE_OTP` | No | `1` turns two-factor back on. Off by default everywhere. |
| `HOSTED_DEMO_PASSWORD` | No | Removed — do not use. Shared demo passwords are not supported. |
| `TEST_BANNER_TEXT` | No | When set, shows a banner on every page (staging: `TEST VERSION. Do not enter real data.`). |
| `SENTRY_DSN` | No | Error tracking. Empty disables. `send_default_pii` is off. |
| `KAROBAPAAR_MEDIA_ROOT` | No | Absolute path for announcement attachments. Defaults to `<repo>/media` (gitignored). |

## Staging deploy

Docker Compose on a DigitalOcean droplet behind Cloudflare (Full / strict, Origin Certificate). See:

- [docs/deploy.md](docs/deploy.md) — droplet, DNS, certs, GitHub secrets, first school
- [docs/runbook.md](docs/runbook.md) — deploy, roll back, restore, morning checks
- [docs/restore.md](docs/restore.md) — encrypted backup restore
- [docs/monitoring.md](docs/monitoring.md) — alerts and Grafana Alloy sketch
- [docs/migrations.md](docs/migrations.md) — expand/contract rule

Proxy is **Caddy** (short Origin Certificate config). Env file lives on the server only (`.env.staging.example`).

Copy `.env.example` to `.env` and generate a secret key:

```bash
cp .env.example .env
python3 scripts/generate_secret_key.py
```

That writes a random `DJANGO_SECRET_KEY` into `.env` without printing it. The app refuses to start when DEBUG is off and `DJANGO_SECRET_KEY` (or another required value) is missing or still a placeholder.

### Secret scanning

```bash
./scripts/check-secrets.sh
```

That fails if known-bad strings reappear in the working tree. For full history and broader patterns, use [gitleaks](https://github.com/gitleaks/gitleaks) in CI (`gitleaks detect --source . --verbose`). Ask before adding it as a required CI dependency.

## Run it locally

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
python3 scripts/generate_secret_key.py
.venv/bin/python manage.py migrate
.venv/bin/python manage.py seed
.venv/bin/python manage.py runserver 0.0.0.0:8741
```

`seed` prints each sample username and a one-time random password to the terminal. Copy them then; they are not stored in plain text and are not shown on the sign-in page. `seed` refuses to run when `DJANGO_DEBUG` is off unless you pass `--allow-production` and set `ALLOW_DEMO_SEED=1`.

`BASE_DOMAIN` defaults to `localhost` in DEBUG. The host decides the school. The port is ignored, so `8000` works the same way if you prefer it. Do not open the bare host (`http://127.0.0.1:8741` or `http://localhost:8741`): there is no school there, and the app returns 404.

| Host | What it is |
| --- | --- |
| http://sunrise.localhost:8741/ | Sunrise Public School, full access |
| http://lakeview.localhost:8741/ | Lakeview Academy, paid until yesterday, inside the 14-day grace period (read only) |
| http://admin.localhost:8741/platform/schools/ | Tech-team panel and the platform API |

`*.localhost` resolves to this machine in current browsers. No hosts-file edit is required.

`seed` loads both schools and the platform logins. Run it again and it leaves them alone. `seed --reset` deletes every school, person, and login in this database, then loads the sample again. When two-factor is on, the command also prints the current authenticator secrets and backup codes, to the terminal only. Those values are not stored in this repository.

`publish_due_items` publishes approved marks and report cards whose release time has passed, one school at a time, and skips a school that is not in the full state. It is not on a schedule.

## Sample logins

Sign in with the username, not the email. The same username can exist in two schools. The host decides which person it is. Passwords are generated by `seed` and printed once.

| School | Role | Username | Person |
| --- | --- | --- | --- |
| Sunrise | Admin | A184220 | Aditi Sharma |
| Sunrise | Coordinator | C552001 | Neha Kapoor |
| Sunrise | Teacher | T184220 | Ananya Iyer, class 6 A |
| Sunrise | Parent | P184220 | Meera Kulkarni, Aisha Rahman |
| Sunrise | Parent | P902114 | Rahul Gupta, two children |
| Sunrise | Management | M441908 | Office Management |
| Lakeview | Admin | A184220 | Kiran Desai |
| Lakeview | Coordinator | C773640 | Neha Kapoor |
| Platform | Superuser | super | Arun Mehta, on admin.localhost |
| Platform | Support | support | Leela Nair, on admin.localhost |

Other Lakeview teachers and parents use the same usernames as Sunrise (`T184220`, `P184220`, `P902114`, `M441908`) and sign in on `lakeview.localhost`.

Two-factor sign-in is off by default, so everyone signs in with a username and password. The rest of this section's authenticator steps apply only with `KAROBAPAAR_REQUIRE_OTP=1`.

With two-factor on, platform sign-in asks for an authenticator code and `seed` prints a current code, the secret, three backup codes, and the authenticator link. A superuser can record a payment. Support can manage schools and users, and can record a payment only when `can_record_payment` is turned on.

With two-factor on, **school admins** must enrol an authenticator on first sign-in (ten recovery codes shown once). Coordinators may enrol optionally. `seed` installs a demo authenticator for each school admin and prints a current code plus sample recovery codes. For local DEBUG only, `DJANGO_SKIP_SCHOOL_ADMIN_OTP=1` skips the school-admin TOTP gate (never set in staging/production). Platform staff can reset a school admin’s 2FA from the tech panel (audited); a school admin cannot reset another admin’s 2FA.

School admins open Users on their own host to reset, deactivate, or reactivate a teacher, parent, coordinator, or management login. They cannot change another admin. New teacher and parent logins can also be created by a school admin (username and temporary password shown once).

## Platform API

Only `admin.<BASE_DOMAIN>` serves `/api/platform/v1/`. Create a token from API tokens. The raw token is shown once. See [docs/postman.md](docs/postman.md).

## Look

- Page background `#F4F8FD`, navy `#0A233F`, button orange `#F47221`.
- All text uses DM Sans, a file in `static/fonts`.
- Large numbers are navy. The orange button is `#F47221` with navy text, which passes WCAG AA.
- Cards are white with rounded corners and a light border. The sky background is only for sign-in and the greeting on home screens. Icons are Lucide SVGs. Search and the style-guide form use HTMX, and the same pages work as ordinary form posts.

The stylesheet is already built at `static/css/app.css`. Rebuild it without Node:

```bash
./scripts/build-css.sh
```

That script downloads the Tailwind standalone CLI for your machine into `bin/` (gitignored) and writes `static/css/app.css`.

## Responsive audit screenshots

`docs/screenshots/` is gitignored (local captures only). With the app running on port 8741 and demo credentials in `/tmp/demo-creds.json` (written by a local seed helper, never committed):

```bash
# Install Playwright once (Chromium)
npm install --no-save playwright
npx playwright install chromium

# Seed demo schools, capture passwords once
.venv/bin/python manage.py seed --reset
# Copy printed passwords into /tmp/demo-creds.json as {"A184220":"…","T184220":"…",…}

SECTION_ID=<class-6-a-section-pk> node scripts/responsive-audit.mjs
# Optional tighter layout pass:
SECTION_ID=<class-6-a-section-pk> node scripts/responsive-audit-precise.mjs
```

Screenshots land in `docs/screenshots/`. Re-run after CSS or layout changes.

## Tests

```bash
.venv/bin/python manage.py test
```

Tests use `karobapaar.test_settings` with a throwaway secret key.
