# KaroBapaar

School office app for the daily roll: students, teachers, parents, sections, and today's attendance. Class teachers send a register. The office sees which classes have not sent it. Parents see only their own child's mark for today. Results, the timetable, substitutions, and reports are still in the menu as later work, and those pages do not show made-up numbers.

The Django app package is `school`. That name is provisional until the product name for the app is settled.

## Run it

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python manage.py migrate
.venv/bin/python manage.py seed
.venv/bin/python manage.py runserver 0.0.0.0:8741
```

Open http://127.0.0.1:8741

`seed` loads Sample School. Run it again and it leaves the existing school alone. `seed --reset` deletes every school, person, and login in this database, then loads the sample again.

## Sample logins

Password for each one: `Demo-school-2026`

| Role | Email | What you see |
| --- | --- | --- |
| Admin | aditi.sharma@sampleschool.edu.in | The whole school roll |
| Teacher | ananya.iyer@sampleschool.edu.in | Class 6 A only |
| Parent | meera.kulkarni@sampleschool.edu.in | One child, Aisha Rahman |
| Parent | rahul.gupta@sampleschool.edu.in | Two children, with a switcher |

Change a name or password under Settings. Only the admin can rename the school.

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
.venv/bin/python manage.py test school
```
