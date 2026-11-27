# Onboarding for a new engineer

Goal: a working local app and a green test run in under an hour. Short steps. Do them in order.

**Last reviewed:** 27 November 2026 (Asia/Calcutta)  
**Owner:** Engineering (tech team)

## What you need

- Git  
- Python 3.12+ (`python3 --version`)  
- The `venv` module for that Python  
- Docker (for the local Postgres used by the default test run)  
- About 1 GB free disk  

On Debian or Ubuntu, if `python3 -m venv` fails with “ensurepip is not available”, install the package first:

```bash
sudo apt install python3.12-venv
```

(Use your Python minor version if it is not 3.12.)

You do **not** need Node for normal work. CSS is already built in `static/css/app.css`.

## 1. Get the code

```bash
git clone <this-repo-url> karobapaar
cd karobapaar
git checkout main
```

If you already have a checkout, `cd` into it and `git checkout main` instead of cloning again.

## 2. Create a virtual environment

```bash
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt
```

After this, prefer `.venv/bin/python` and `.venv/bin/pip` so you do not use the system site-packages by mistake.

## 3. Local settings

```bash
cp .env.example .env
python3 scripts/generate_secret_key.py
```

That writes a random `DJANGO_SECRET_KEY` into `.env` (it does not print the key). Keep `DJANGO_DEBUG=1` for local work.

Set `DATABASE_URL` to the same major Postgres as production (16). With the compose `db` service:

```bash
# In .env — password must match POSTGRES_PASSWORD for the db container
DATABASE_URL=postgres://karobapaar:YOUR_PASSWORD@127.0.0.1:5432/karobapaar
```

Publish the DB port when running compose locally (the staging stack keeps it internal-only). Example:

```bash
POSTGRES_PASSWORD=YOUR_PASSWORD docker compose run -d --name karobapaar-db -p 5432:5432 db
```

Or run any Postgres 16 instance and point `DATABASE_URL` at it. Leaving `DATABASE_URL` empty uses SQLite (`db.sqlite3`) — fine for a quick smoke check of the app, not for the default test run.

## 4. Database and sample data

```bash
.venv/bin/python manage.py migrate
.venv/bin/python manage.py seed
```

`seed` prints usernames and one-time passwords. **Copy them now.** They are not stored in the repo and are not shown on the login page. Platform users also get an authenticator secret and a one-time code — copy those if you will open the tech panel.

## 5. Run the tests (Postgres by default)

Tests should run against Postgres 16 — the same major version as production. With `DATABASE_URL` set as above:

```bash
.venv/bin/python manage.py test
```

Expect a green run (currently on the order of ~210 tests). You may see sample “seed” lines in the output from a test that exercises seeding — that is normal. The last lines should say `OK`.

**SQLite quick check only:** if you temporarily unset `DATABASE_URL`, Django falls back to SQLite. Use that for a fast local smoke of a small change, not as the sign-off run. Concurrent workflow tests can deadlock on SQLite; Postgres is the source of truth.

## 6. Run the app

```bash
.venv/bin/python manage.py runserver 0.0.0.0:8741
```

Open a **school** host, not bare `http://127.0.0.1:8741/` (that returns 404 on purpose):

| URL | What it is |
| --- | --- |
| http://sunrise.localhost:8741/ | Sample school (full access) |
| http://lakeview.localhost:8741/ | Second sample school (read-only grace) |
| http://admin.localhost:8741/platform/schools/ | Tech panel (password + authenticator) |

If you are not signed in, the school home may redirect to `/login/` (HTTP 302). That is expected. Sign in with the **username** from seed (for example `A184220`), not the email.
## 7. Make and submit a change

1. `git checkout -b cursor/short-description-a5e6` (or your team’s branch rule).  
2. Change only what you need. Prefer small commits.  
3. Run `.venv/bin/python manage.py test` again (on Postgres).  
4. Run `./scripts/check-secrets.sh` before you push.  
5. Open a pull request. Do not force-push shared branches. Do not push secrets.

Read [architecture.md](architecture.md) before large changes. Workflow state changes go through `workflow.services`.

## What must never be done in production

- Do not set `DJANGO_DEBUG=1` on a public server.  
- Do not run `seed` or `seed --reset` against a real school database.  
- Do not commit `.env`, tokens, passwords, or Origin private keys.  
- Do not look at student or parent data without a ticket and an audit entry ([data-and-privacy.md](data-and-privacy.md)).  
- Do not skip the pre-deploy backup on a real cutover.  
- Do not “fix” tenancy filters to query all schools in app code.

## What to check before deploy

- [ ] Tests green on your branch  
- [ ] Migrations follow expand/contract ([migrations.md](migrations.md))  
- [ ] No secrets in the diff (`./scripts/check-secrets.sh`)  
- [ ] Staging env still has real values (not placeholders)  
- [ ] You know the previous image tag for rollback ([runbook.md](runbook.md))  
- [ ] Avoid peak morning window unless forced (see deploy/runbook)

## Next reading

1. [architecture.md](architecture.md)  
2. [runbook.md](runbook.md)  
3. [troubleshooting.md](troubleshooting.md)  
4. [access-and-secrets.md](access-and-secrets.md)  
5. [data-and-privacy.md](data-and-privacy.md)  
6. [deploy.md](deploy.md) when you touch staging  
