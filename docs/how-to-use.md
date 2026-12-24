# How to use Ednext365

**App URL:** https://karo-bapaar.apps.grok.bot

**Source code:** https://github.com/Arshadkhan11/school-management

Sign-in is **username + password** (no authenticator app required).

## 1. Open the app

1. Open the app URL above in your browser.
2. If you are asked to authorize access, use the account the owner invited you with.
3. You should see the **Sign in** page.

### For the owner: invite testers

1. Open the app’s publish / sharing settings.
2. Invite each tester, or set who can open the app (private invite, team, or public link).
3. Send testers the app URL and their school login (see below).

## 2. First admin login (owner)

### On your own server

1. On the server, run:

   ```bash
   cd /opt/karobapaar
   docker compose --env-file /etc/karobapaar/staging.env exec app python manage.py create_platform_user
   ```

2. Type a username (for example `super`), your name, and a password of at least 10 characters, twice. Nothing appears while you type the password.
3. Open `https://admin.<your domain>/` and sign in with that username and password.

For a support login, add `--role platform_support` at the end of the command.

### On the hosted test app

1. Username: `super`
2. Password: the platform bootstrap password you configured for this deployment  
   (kept only in your secret store — not shown on the sign-in page).
3. If login fails after you first set that password on an already-seeded database, set a one-time force-reset flag in your secret store, sign in once, then remove the flag.
4. Change the password when the app asks.

### After signing in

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
| School admin | Sections, students, teachers, parents, settings, announcements, approvals, school day and breaks, subjects, timetable (publishes directly), often-absent list, substitutions |
| Coordinator | Approvals, leave overrides, attendance corrections, timetable (needs approval), substitutions |
| Teacher | Today's lessons, mark attendance (nobody is preselected), save/submit, marks, timetable, own leave |
| Parent | See child, today's lessons, attendance, apply leave |
| Management | Read-only attendance board |

### Forgot password

Anyone with a school login can choose **Forgot password?** on the sign-in page and type their username or email. The app emails a link that works once, for one hour. People with no email on file still ask the school office. The `super` and `support` logins cannot use this.

### Setting up a timetable

1. Timetable > **School day and breaks**: enter the first class time, number of classes, tea break and lunch break. Change any row afterwards.
2. Timetable > **Subjects**: type every subject, one per line. There is no limit.
3. Open a class and choose any lesson to set its subject and teacher. A teacher who is already in another class at that time is refused.
4. **Publish timetable**. Teachers and parents see nothing until then.

### Swapping two teachers

Open a lesson, choose **Swap with another class**, and pick the other class's lesson. Both classes change in one step. In a published timetable only the admin can swap, and it goes live straight away.

### When a teacher is on leave

1. Approve the teacher's leave.
2. Open **Substitutions**, pick the day, choose a free teacher for each lesson and press **Assign**.
3. The substitute gets an alert and sees the lesson on their home screen. The child's parents see the substitute's name for that day.
4. If the leave is cancelled or the timetable changes, a booking that no longer fits is cancelled and the substitute is told.

### AI helper for teachers

It is off until two things are done: the AI key is on the server (see [deploy.md](deploy.md)), and a platform user opens the school > **Edit details** and sets **AI questions a month**.

1. On the school's page in the platform panel, press **Copy DRAFT notice to this school** with **Publish** ticked. The new wording names the AI company, and every parent is asked to choose again. AI cannot be turned on before this. Have a lawyer check the wording first.
2. A teacher then sees **Ask AI** in the menu. It answers from classes they lead and marks for subjects they teach.
3. Children are left out unless a parent ticked **AI features** and no other parent said no. The page says how many were left out.
4. It only reads. It cannot save, approve or send anything, and questions and answers are not kept.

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
## 6. Turn two-factor on (optional)

Set `KAROBAPAAR_REQUIRE_OTP=1` in the deployment environment and redeploy. It then applies to school admins and platform staff. It is off by default.
