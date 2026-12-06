# How to use KaroBapaar

Live app (private): https://karo-bapaar.apps.grok.bot

Code (Cursor Origin): https://cursor.com/codebase/arshad-z3vn1/karo-bapaar

Hosted sign-in is **username + password only** (two-factor is off until you set `KAROBAPAAR_REQUIRE_OTP=1`).

## 1. Open the app

1. Sign in to Cursor.
2. Open https://karo-bapaar.apps.grok.bot
3. If you see “Open this app”, click it (private apps need Cursor access).
4. You land on the school **Sign in** page.

### Invite testers / client

1. Open the app’s **Publish Settings** in Grok Build / Cursor.
2. Invite each tester, or change visibility to **team** / **public** if you want wider access.
3. Send them the live URL above.

## 2. First platform login (you)

1. Username: `super`
2. Password: the value you saved as `PLATFORM_BOOTSTRAP_PASSWORD` in Cursor Secrets  
   (not shown in the app; only you set it).
3. If the password was set after users already existed and login fails, set `PLATFORM_BOOTSTRAP_FORCE=1` once in Secrets, try again, then remove that force flag.
4. Change the password when the app asks.

From the platform panel you manage schools, payments, and can create or reset school users.

## 3. Create school users for testers

School accounts are **not** shared demo passwords. You create them:

1. Sign in as `super` (platform) or as a school admin.
2. Create a school (if needed), then create users: admin, coordinator, teacher, parent, management.
3. Copy each **username** and **temporary password** when the app shows them (shown once).
4. Send those credentials to each tester privately (chat / email — not in the public README).

On the hosted single URL, school roles type:

`schoolslug:username`

Example: `sunrise:T184220` if that user exists in school `sunrise`.

Platform users type only: `super` (or `support`).

## 4. What each role should test

| Role | Typical checks |
| --- | --- |
| Platform superuser | Add school, record payment, open school detail, reset a user if needed |
| School admin | Sections, students, teachers, parents, settings, announcements, approvals |
| Coordinator | Approvals, leave overrides, attendance corrections |
| Teacher | Mark attendance, save/submit, marks, timetable, own leave |
| Parent | See child, attendance, apply leave |
| Management | Read-only attendance board |

Also try a school that is near end of subscription (read-only) if you create one.

## 5. Run locally (developers)

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
python3 scripts/generate_secret_key.py
.venv/bin/python manage.py migrate
.venv/bin/python manage.py seed
.venv/bin/python manage.py runserver 0.0.0.0:8741
```

`seed` prints one-time passwords in the terminal. Open school hosts (not bare localhost):

| Host | Purpose |
| --- | --- |
| http://sunrise.localhost:8741/ | Sample school (full access) |
| http://lakeview.localhost:8741/ | Sample school (read-only grace) |
| http://admin.localhost:8741/platform/schools/ | Platform panel |

Sample usernames after seed (passwords only in the seed terminal output):

| Role | Username |
| --- | --- |
| Sunrise admin | `A184220` |
| Sunrise coordinator | `C552001` |
| Sunrise teacher | `T184220` |
| Sunrise parent | `P184220` |
| Sunrise management | `M441908` |
| Platform | `super` / `support` on `admin.localhost` |

## 6. Turn two-factor back on later

Set secret / env `KAROBAPAAR_REQUIRE_OTP=1` and republish. Until then, hosted testing stays username + password only.
