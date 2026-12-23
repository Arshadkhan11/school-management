# Phase 9a security review

**Branch:** `phase-9a-hardening` (from `main` @ `1a15c0e`)  
**Date:** 28 November 2026 (Asia/Calcutta)  
**Scope:** Hardening and review — school-admin TOTP included as the remaining High fix.

## Findings table

| ID | Severity | Area | Finding | Status |
| --- | --- | --- | --- | --- |
| H1 | **High** | Health / disclosure | Public `/health` exposed notify queue depth headers | **Fixed** — bare 200/503; metrics at `/internal/metrics/` |
| H2 | **High** | Authz | No automated URL allowlist walk | **Fixed** — `AuthorizationSweepTests` |
| H3 | **High** | Tenant / IDOR | Foreign school/user IDs | **Fixed / confirmed** — Phase 9a + Phase 2b isolation |
| H4 | **High** | Auth | School admin TOTP not required | **Reopened, accepted by owner (Dec 2026)**: two-factor is off by default for school admins and platform staff; `KAROBAPAAR_REQUIRE_OTP=1` restores it. When on — enrol + 10 recovery codes; axes lockout; platform reset audited; `DJANGO_SKIP_SCHOOL_ADMIN_OTP` DEBUG-only |
| M1 | **Medium** | Headers | No CSP | **Fixed** — `SecurityHeadersMiddleware` |
| M2 | **Medium** | Sessions | 14-day sessions | **Fixed** — 12h + save-every-request |
| M3 | **Medium** | Deploy check | Local DEBUG noise / spectacular | **Fixed** — prod `security.W*` clean; spectacular silenced; HSTS preload |
| M4 | **Medium** | XSS | `mark_safe` icon + chip | **Reviewed** — allowlisted SVGs / controlled chip labels |
| M5 | **Medium** | Dependencies | Unpinned / unhashed requirements | **Partial** — versions pinned; hash pinning remains |
| M6 | **Medium** | Bandit B608 | `seed.py` DELETE SQL | **Accepted** — fixed table-name whitelist |
| M7 | **Medium** | Tenant | School metrics were global | **Fixed** — school-scoped counts |
| M8 | **Medium** | Tenant | Cross-school email uniqueness oracle | **Fixed** — per-school `clean_email` |
| M9 | **Medium** | Uploads | MIME sniff extension fallback | **Remains** — mitigated by attachment + nosniff |
| M10 | **Medium** | Uploads | No proxy body cap | **Fixed** — Caddy `request_body max_size 6MB` |
| M11 | **Medium** | Ops | `/internal/*` public via edge | **Fixed** — Caddy 404 + Cloudflare WAF note in `docs/deploy.md` |
| L1 | **Low** | Rate limits | Login beyond axes | **Remains** — axes + Cloudflare enough for staging |
| L2 | **Low** | Password reset | Self-serve by emailed link: single use, one hour, same reply for unknown logins, rate-limited, never stored or logged; not for platform staff | **OK** |
| L3 | **Low** | Secrets history | gitleaks not in CI | **Remains** |
| L4 | **Low** | Design | `User` without TenantManager | **Accepted** — platform nullable school |
| L5 | **Low** | IDOR coverage | Thin paths | **Fixed** — leave/calendar/notification/print covered |

## What was fixed

1. Bare `/health`; authenticated `/internal/metrics/` (school-scoped for school staff).
2. CSP / security headers; session 12h; HSTS preload in prod path.
3. Authz sweep + IDOR + session host + logout/password-session tests.
4. **School-admin TOTP** (off by default; when `KAROBAPAAR_REQUIRE_OTP=1`): first login forces `/account/otp/enroll/` (QR URL + manual key), then **10** single-use recovery codes shown once; verify via `/account/otp/`; wrong codes feed **django-axes** (429 lockout); coordinators may enrol optionally; teachers/parents unchanged; platform staff reset is audited (`otp_reset` + `SecurityEvent`); school admins cannot reset peers; seed installs demo admin authenticators; `DJANGO_SKIP_SCHOOL_ADMIN_OTP=1` only when `DEBUG=1`.
5. Caddy blocks `/internal/*` (404) and caps bodies at 6 MB; Cloudflare WAF note in deploy.md.
6. Per-school email uniqueness; pinned requirements; restore drill + RPO/RTO; load script.

## Auth / web security confirmation

| Control | Status |
| --- | --- |
| Argon2 | Yes |
| django-axes | 5 fails / 15 min / username+IP (login **and** school OTP) |
| TOTP | **Platform** and **school admin** required; coordinator optional |
| Session cookie domain | Unset (host-only) |
| CSRF | On; no `csrf_exempt` |
| Uploads | Sniff + size; outside web root; ACL stream |
| `/internal/*` | Caddy 404 on public edge; app-auth still required on Docker network |

## Load and queries (Phase 9a drill)

**Scenario:** school `loadtest` — **40 teachers**, **10 sections**, **300 students** / parents. Script: `scripts/load_morning_rush.py` (Django test client, `DJANGO_DEBUG=1`, Postgres). Class teachers submit attendance for their section; remaining teachers open attendance home; 300 parents open `/`.

| Workload | n | p50 | p95 | max |
| --- | --- | --- | --- | --- |
| Teacher attendance submit + page | 40 | **8.7 ms** | **34.7 ms** | **153.6 ms** |
| Parent home | 300 | **12.0 ms** | **12.9 ms** | **43.2 ms** |

**Slowest 5 SQL statements (parent home rush):**

1. `SELECT … school_student …` (~1.0 ms) — linked children for the parent dashboard  
2. `SELECT … workflow_workitem …` (~1.0 ms) — recent/attendance work items  
3. `SELECT … school_school …` — tenant host resolution  
4. `SELECT … django_session …` — session load  
5. `SELECT … school_user …` — authenticated user  

Attendance rush page GETs stayed around **9 queries** (session + section ACL); parent home around **14 queries** (students, work items, calendar, settings, attendance marks, unread notification count).

**What was fixed from the load pass:** no N+1 requiring a new migration; existing indexes on `(school, user, read_at)` and section/student lookups were adequate. Load script pairs class teachers with their sections so ACL 404s do not skew timings.

## What remains

| Item | Severity | Why it remains |
| --- | --- | --- |
| pip hash pinning (`--require-hashes`) | Medium | Needs lockfile / CI install path change |
| MIME sniff rejects when magic fails | Medium | Mitigated today by `Content-Disposition: attachment` + nosniff; product-safe tightening later |
| gitleaks (or equivalent) in CI | Low | Script documents the command; CI wiring is ops |
| Stricter CSP (drop `'unsafe-inline'` styles) | Low | Needs stylesheet/HTMX nonce work |
| Edge rate limits beyond axes | Low | Axes + Cloudflare sufficient pre-launch |
| Load test under real Gunicorn workers | Low | Drill used Django test client; staging soak still useful |

## Before go-live checklist

- [ ] `DJANGO_DEBUG=0`; **never** set `DJANGO_SKIP_SCHOOL_ADMIN_OTP` in staging/production  
- [ ] Long random `DJANGO_SECRET_KEY`; strict `ALLOWED_HOSTS` + `BASE_DOMAIN`  
- [ ] Secure cookies + SSL redirect + HSTS behind Cloudflare Full (strict)  
- [ ] Cloudflare WAF rule blocking `/internal/*` (Caddy already 404s)  
- [ ] `manage.py check --deploy` clean for `security.W*`  
- [ ] gitleaks in CI; hash-pinned install  
- [ ] Restore drill on production-shaped backup  
- [ ] Confirm every school admin has enrolled (or was reset by platform with a ticket)  
- [ ] Full Postgres suite green on the release commit  

## Tests

- `school/tests/test_phase9a_security.py` — authz, metrics, IDOR, sessions, CSP  
- `school/tests/test_phase9a_otp.py` — enrol block, axes lockout, recovery once, platform reset audit, peer admin denied, teachers/parents unaffected, DEBUG skip setting  

```bash
DATABASE_URL=postgres://… .venv/bin/python manage.py test
```
