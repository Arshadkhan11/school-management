# Architecture

Plain overview of how KaroBapaar is put together. Read this before you change code.

**Last reviewed:** 27 November 2026 (Asia/Calcutta)  
**Owner:** Engineering (tech team)

## Picture of the system

```mermaid
flowchart LR
  User[Browser] --> CF[Cloudflare]
  CF --> Caddy[Caddy TLS]
  Caddy --> App[Django app]
  App --> DB[(Postgres)]
  App --> Logs[JSON logs]
  Backup[Backup job] --> Spaces[Object storage]
  DB --> Backup
```

Locally there is no Cloudflare or Caddy. You run Django with `runserver` and often use SQLite instead of Postgres.

## Main apps

| Package | What it does |
| --- | --- |
| `school` | Almost everything a school sees: people, sections, attendance, calendar, timetable, logins |
| `workflow` | Shared “work item” engine: draft → submit → return / approve → publish, plus append-only audit rows |
| `karobapaar.platform` | Tech-team panel and APIs on `admin.<domain>`: schools, tokens, support lookups |
| `karobapaar` (project) | Settings, URLs, health check, middleware wiring |

## How a request flows

1. The browser hits a host like `sunrise.example.com` or `admin.example.com`.
2. Middleware assigns or keeps an `X-Request-ID` (a short id for this request). The same id goes on the response and into logs.
3. Middleware reads the host and picks the school (or the tech panel). Wrong host → 404.
4. For a school host, every database query is limited to that school (see tenancy below).
5. Auth checks the signed-in user. School users must belong to that school.
6. The view runs. State changes for attendance and timetable go through `workflow.services`, not by editing rows ad hoc.
7. One access log line is written (path, status, duration, request id). No passwords, tokens, or request bodies.

## How schools are separated

**Subdomain:** The host name chooses the school.  
`sunrise.localhost` is Sunrise. `lakeview.localhost` is Lakeview. `admin.localhost` is the tech panel.

**Tenant model:** Almost every business table has a required `school` foreign key. The default manager refuses to run unless a school is set for the current request (or a `tenant_context` in tests/commands). That stops accidental “all schools” queries.

**Shared database:** One Postgres (or SQLite locally) holds every school. Isolation is in the application, not separate databases.

## Roles

| Role | Where they sign in | What they do |
| --- | --- | --- |
| Admin | School host | Office setup, users, attendance oversight, timetable, settings |
| Coordinator | School host | Review corrections and timetables, help with attendance |
| Teacher | School host | Own classes, attendance, own timetable |
| Parent | School host | Own children’s attendance and timetable only |
| Management | School host | Read-only boards and reports |
| Platform superuser | `admin.` host | Tech panel, payments, tokens, 2FA |
| Platform support | `admin.` host | Tech panel and support API; payments only if allowed |

## Workflow states

A **WorkItem** is one piece of work (for example today’s register for class 6 A, or a class timetable).

Common states:

| State | Meaning |
| --- | --- |
| draft | Author can still edit |
| submitted | Waiting for a reviewer (when review is required) |
| returned | Reviewer sent it back with a reason |
| approved | Reviewer approved (marks/report cards wait here before publish) |
| published | Live version people should see |

Rules that matter day to day:

- Attendance: first submit usually goes **live** at once. After the school’s cutoff time, changes need a **correction** and another person to approve.
- Timetable: approve **also publishes**. The person who submitted cannot approve their own item (maker-checker).
- Corrections create a **new revision** that points at the old one. The old row stays for history.

## Related docs

- [onboarding-new-engineer.md](onboarding-new-engineer.md) — set up and change code  
- [runbook.md](runbook.md) — when production hurts  
- [troubleshooting.md](troubleshooting.md) — support API curls  
- [access-and-secrets.md](access-and-secrets.md) — where secrets live  
- [data-and-privacy.md](data-and-privacy.md) — personal data rules  
