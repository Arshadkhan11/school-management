# Tester guide (local setup)

For QA and cybersecurity reviewers: run the app on your machine from GitHub, then exercise each role and tenancy boundary.

**Repository:** https://github.com/Arshadkhan11/school-management  

**Branch:** `main`

A hosted staging URL (if provided by the product owner) is optional. Prefer local for a full, controlled review.

---

## 1. Prerequisites

- Python 3.12+
- Git
- Optional but recommended: Postgres 16 (same major as production). SQLite is fine for a quick smoke check only.

---

## 2. Pull and start

```bash
git clone https://github.com/Arshadkhan11/school-management.git
cd school-management
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
python3 scripts/generate_secret_key.py
```

Edit `.env` at least:

```env
DJANGO_DEBUG=1
DJANGO_SECURE_COOKIES=0
BASE_DOMAIN=localhost
ALLOWED_HOSTS=localhost,127.0.0.1,.localhost
CSRF_TRUSTED_ORIGINS=http://127.0.0.1:8741,http://localhost:8741
# Optional for simpler local admin login (DEBUG only):
DJANGO_SKIP_SCHOOL_ADMIN_OTP=1
```

Database (pick one):

```env
# Quick local smoke:
DATABASE_URL=sqlite:///db.sqlite3

# Or Postgres (preferred for sign-off):
# DATABASE_URL=postgres://USER:PASSWORD@127.0.0.1:5432/DBNAME
```

Then:

```bash
.venv/bin/python manage.py migrate
.venv/bin/python manage.py seed
.venv/bin/python manage.py runserver 0.0.0.0:8741
```

**Copy the passwords printed by `seed` immediately.** They are random, shown once, and not stored in the repo.

---

## 3. Which URL to open

Do **not** use bare `http://127.0.0.1:8741/` — there is no school there.

| URL | Who |
| --- | --- |
| http://sunrise.localhost:8741/ | Sunrise school (full access sample) |
| http://lakeview.localhost:8741/ | Lakeview school (read-only grace sample) |
| http://admin.localhost:8741/platform/schools/ | Platform / tech panel |

`*.localhost` resolves on current browsers; no hosts-file edit needed.

Sign in with the **username** from the table below and the **password from your `seed` output**.

| School / host | Role | Username |
| --- | --- | --- |
| sunrise.localhost | Admin | `A184220` |
| sunrise.localhost | Coordinator | `C552001` |
| sunrise.localhost | Teacher | `T184220` |
| sunrise.localhost | Parent | `P184220` |
| sunrise.localhost | Management | `M441908` |
| lakeview.localhost | Admin | `A184220` |
| admin.localhost | Platform superuser | `super` |
| admin.localhost | Platform support | `support` |

Same short username can exist in two schools; the **host** selects the tenant.

---

## 4. What to test (functional)

Walk each role on **Sunrise** (write) and spot-check **Lakeview** (read-only):

| Role | Focus |
| --- | --- |
| Platform | List schools, open school detail, record payment, user reset paths |
| School admin | Users, sections, students, settings, announcements, approvals |
| Coordinator | Approvals, leave overrides, attendance corrections |
| Teacher | Attendance draft → submit, marks, timetable, own leave |
| Parent | Child view, attendance, leave apply |
| Management | Read-only attendance board |

Also confirm: logout, wrong password, deactivated user (if you deactivate one), and password change when prompted.

---

## 5. What to test (security / tenancy)

Authorized review only. Suggested checks:

1. **Tenant isolation** — While logged into Sunrise, try Lakeview URLs/IDs (and the reverse). Expect deny / empty / 404, never the other school’s data.
2. **Host binding** — Same username on `sunrise.localhost` vs `lakeview.localhost` must not cross data.
3. **Role authorization** — Teacher must not reach admin-only actions; parent must not see other children’s data; management stays read-only.
4. **Platform vs school** — Platform session must not act as a school user on a school host (and the reverse).
5. **CSRF** — State-changing POSTs without a valid CSRF token should fail.
6. **Session** — Logout clears access; session cookie flags under `DJANGO_DEBUG=0` / secure cookie settings when you harden `.env`.
7. **Uploads** — Announcement attachments: type/size limits; no public `/media/` listing.
8. **Read-only school** — On Lakeview, writes should be blocked; reads may still work during grace.
9. **Secrets** — Confirm `.env` is gitignored; no passwords in the repository; `seed` passwords only in your terminal.
10. **Automated suite** (optional):

```bash
.venv/bin/python manage.py test
```

---

## 6. What to send back

Please report:

- Environment (OS, Python, SQLite vs Postgres)
- Commit SHA you tested (`git rev-parse HEAD`)
- Role + host for each finding
- Steps, expected vs actual, screenshots if useful
- Severity (blocker / high / medium / low / note)

Do **not** paste production secrets or real personal data into tickets.

---

## 7. Reset sample data

```bash
.venv/bin/python manage.py seed --reset
```

That wipes the local DB sample and reseeds. Copy the new passwords from the terminal again.
