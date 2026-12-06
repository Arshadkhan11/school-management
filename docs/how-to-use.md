# How to use KaroBapaar

**App URL:** https://karo-bapaar.apps.grok.bot

**Source code:** https://github.com/Arshadkhan11/school-management

Sign-in is **username + password** (no authenticator app required for this test build).

## 1. Open the app

1. Open the app URL above in your browser.
2. If you are asked to authorize access, use the account the owner invited you with.
3. You should see the **Sign in** page.

### For the owner: invite testers

1. Open the app’s publish / sharing settings.
2. Invite each tester, or set who can open the app (private invite, team, or public link).
3. Send testers the app URL and their school login (see below).

## 2. First admin login (owner)

1. Username: `super`
2. Password: the platform bootstrap password you configured for this deployment  
   (kept only in your secret store — not shown on the sign-in page).
3. If login fails after you first set that password on an already-seeded database, set a one-time force-reset flag in your secret store, sign in once, then remove the flag.
4. Change the password when the app asks.

From the platform panel you manage schools, payments, and school users.

## 3. Create school users for testers

There is no shared public demo password list. The owner creates accounts:

1. Sign in as `super` (or as a school admin).
2. Create a school if needed, then create users: admin, coordinator, teacher, parent, management.
3. When the app shows a **username** and **temporary password**, copy them (shown once).
4. Send those credentials to each tester privately.

On this hosted URL, school roles type:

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

Also try a school near end of subscription (read-only) if you create one.

## 5. Run locally (QA / cybersecurity)

Testers should **clone the GitHub repo and run locally** (not only the hosted URL).

Full steps, role matrix, and security checklist: **[tester-guide.md](tester-guide.md)**

```bash
git clone https://github.com/Arshadkhan11/school-management.git
cd school-management
# then follow tester-guide.md: venv, .env, migrate, seed, runserver
```

`seed` prints one-time passwords in the terminal. Open `sunrise.localhost:8741`, `lakeview.localhost:8741`, or `admin.localhost:8741` — not bare localhost.
## 6. Turn two-factor back on later

Set `KAROBAPAAR_REQUIRE_OTP=1` in the deployment environment and redeploy. Until then, this test build stays username + password only.
