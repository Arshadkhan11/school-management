# KaroBapaar

School office app. Many schools share one database. Each school is a subdomain and sees only its own students, teachers, parents, sections, attendance, and workflow items. A school can write data only while its subscription is in the full state. Payments are recorded by hand. The tech team manages schools from a panel or from the platform API.

The Django app package is `school`. That name is provisional until the product name is settled. The platform app lives at `karobapaar/platform` (app label `platform`) so it does not shadow Python's standard-library `platform` module.

Daily attendance is a WorkItem (`kind=attendance`) per section per day. Teachers save a draft and submit; the first submit publishes and goes live. Edits are allowed until the school's cutoff (default 11:00 Asia/Kolkata). After that, a correction needs coordinator or admin approval (the requester cannot approve their own). Parents see only the live published version. Admins and coordinators can **Mark as cover** when a class teacher is absent. Students, parents, teachers, and sections are **archived** (not hard-deleted) from the office UI. Management has a read-only attendance board. The workflow sandbox and styleguide show only when `DEBUG` is on (or to platform staff); teachers and coordinators never see them.

## Run it locally

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python manage.py migrate
.venv/bin/python manage.py seed
.venv/bin/python manage.py runserver 0.0.0.0:8741
```

`BASE_DOMAIN` defaults to `localhost`. The host decides the school. The port is ignored, so `8000` works the same way if you prefer it. Do not open the bare host (`http://127.0.0.1:8741` or `http://localhost:8741`): there is no school there, and the app returns 404.

| Host | What it is |
| --- | --- |
| http://sunrise.localhost:8741/ | Sunrise Public School, full access |
| http://lakeview.localhost:8741/ | Lakeview Academy, paid until yesterday, inside the 14-day grace period (read only) |
| http://admin.localhost:8741/platform/schools/ | Tech-team panel and the platform API |

`*.localhost` resolves to this machine in current browsers. No hosts-file edit is required.

`seed` loads both schools and the platform logins. Run it again and it leaves them alone. `seed --reset` deletes every school, person, and login in this database, then loads the sample again. The command prints the current authenticator secrets and backup codes. Those values are not stored in this repository.

`publish_due_items` publishes approved marks and report cards whose release time has passed, one school at a time, and skips a school that is not in the full state. It is not on a schedule.

## Sample logins

Password for every sample login: `Demo-school-2026`

Sign in with the username, not the email. The same username can exist in two schools. The host decides which person it is.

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

Platform sign-in asks for an authenticator code. `seed` prints a current code, the secret, three backup codes, and the authenticator link. A superuser can record a payment. Support can manage schools and users, and can record a payment only when `can_record_payment` is turned on.

School admins open Users on their own host to reset, deactivate, or reactivate a teacher, parent, coordinator, or management login. They cannot change another admin. New school logins are created by the tech team.

## Platform API

Only `admin.<BASE_DOMAIN>` serves `/api/platform/v1/`. Create a token from API tokens after the authenticator step. The raw token is shown once. See [docs/postman.md](docs/postman.md).

## Look

- Page background `#F7F3EC`, navy `#0A233F`, button orange `#F47221`.
- Headings use Raleway. Body text uses DM Sans. Both fonts are files in `static/fonts`.
- Large numbers use `#DC6414` so they pass WCAG AA on white. The orange button keeps `#F47221` and uses navy text, which also passes.
- Cards are white with a thin border. Icons are Lucide SVGs. Search and the style-guide form use HTMX, and the same pages work as ordinary form posts.

The stylesheet is already built at `static/css/app.css`. Rebuild it without Node:

```bash
./scripts/build-css.sh
```

That script downloads the Tailwind standalone CLI for your machine into `bin/` (gitignored) and writes `static/css/app.css`.

## Tests

```bash
.venv/bin/python manage.py test
```
