# Phase 9a security review

**Branch:** `phase-9a-hardening` (from `main` @ `1a15c0e`)  
**Date:** 28 November 2026 (Asia/Calcutta)  
**Scope:** Hardening and review only — no new product features.

## Findings table

| ID | Severity | Area | Finding | Status |
| --- | --- | --- | --- | --- |
| H1 | **High** | Health / disclosure | Public `/health` exposed notify queue depth headers (`X-Notify-*`) | **Fixed** — bare 200/503 empty body; metrics at authenticated `GET /internal/metrics/` |
| H2 | **High** | Authz | No automated walk of every URL against an anonymous allowlist | **Fixed** — `AuthorizationSweepTests` fails the suite if a private view returns 200 anonymously |
| H3 | **High** | Tenant / IDOR | Need confirmation every ID’d view hides foreign school / foreign user rows | **Fixed / confirmed** — extended cross-tenant IDOR tests; existing Phase 2b isolation retained |
| H4 | **High** | Auth | School **admin** role does not require TOTP (platform does) | **Remains** — enforcing school-admin 2FA needs enrollment UX; deferred (see Remaining) |
| M1 | **Medium** | Headers | No Content-Security-Policy | **Fixed** — `SecurityHeadersMiddleware` (CSP, nosniff, frame, referrer, permissions-policy) |
| M2 | **Medium** | Sessions | Session lifetime was 14 days | **Fixed** — 12h + `SESSION_SAVE_EVERY_REQUEST` |
| M3 | **Medium** | Deploy check | `check --deploy` noisy under local DEBUG; spectacular W001/W002 | **Fixed** — prod path clears `security.W*`; spectacular silenced; HSTS preload on when not DEBUG |
| M4 | **Medium** | XSS surface | `mark_safe` in icon tag + workflow chip | **Reviewed, remains documented** — icons from on-disk SVG with name allowlist; chip HTML from controlled template context |
| M5 | **Medium** | Dependencies | Unpinned / unhashed requirements | **Partially fixed** — versions pinned; hash pinning still on checklist |
| M6 | **Medium** | Bandit B608 | `seed.py` builds `DELETE FROM {name}` | **Accepted risk** — table names from a fixed whitelist constant, not request input |
| M7 | **Medium** | Tenant | School admin metrics returned **global** notify queue depth | **Fixed** — school staff get `scope=school` counts; platform only sees global |
| M8 | **Medium** | Tenant | Teacher/parent email uniqueness queried across all schools (oracle) | **Fixed** — `clean_email` scoped to `school=self.school` |
| M9 | **Medium** | Uploads | MIME sniff may fall back to extension after magic fails | **Remains** — mitigated by `as_attachment` + nosniff; tighten sniff later |
| M10 | **Medium** | Uploads | No reverse-proxy request-body cap before Django `read()` | **Remains** — add Caddy `request_body` limits before go-live |
| L1 | **Low** | Rate limits | No dedicated login HTTP rate limit beyond axes lockout | **Remains** — axes (5 fails / 15 min / username+IP) + Cloudflare; optional edge rate limit later |
| L2 | **Low** | Password reset | No public self-serve reset endpoint (admin-initiated only) | **OK** — N/A for public rate-limit surface |
| L3 | **Low** | Secrets in history | Working tree clean; gitleaks not yet required in CI | **Remains** — add gitleaks to CI before go-live |
| L4 | **Low** | Design | `User` has no `TenantManager` (nullable school for platform) | **Accepted** — intentional; always filter by school/host in views |
| L5 | **Low** | IDOR coverage | Leave/calendar/notification/print paths thinner in older tests | **Fixed** — Phase 9a IDOR targets extended (views already school-filtered) |

## What was fixed

1. **Health split** — `school/views/health.py`: public `/health` empty body; `/internal/metrics/` for admin/coordinator/platform.
2. **School-scoped metrics** — school staff no longer see other schools' queue depths (`queue_depth(school=…)`).
3. **Email uniqueness** scoped per school on teacher/parent forms (no cross-school oracle).
4. **CSP + security headers** — `school/security_headers.py` wired into `MIDDLEWARE`.
5. **Session hardening** — 12h age, save-every-request; Secure cookies when DEBUG off; HttpOnly session cookie; SameSite=Lax.
6. **HSTS preload** enabled when not DEBUG/tests.
7. **Authorization sweep + IDOR + session host + logout/password-session tests** — `school/tests/test_phase9a_security.py`.
8. **Phase 8a tests** updated to assert bare health + metrics JSON.
9. **Restore drill** executed with real encrypted dump → scratch Postgres; login verified.
10. **RPO/RTO** recorded in `docs/runbook.md`.
11. **Load script** — `scripts/load_morning_rush.py` (40 teachers + 300 parents).
12. **Requirements** pinned to exact versions used in this review.
13. **`pip-audit`** — no known vulnerabilities.
14. **`scripts/check-secrets.sh`** — passed on working tree.

Scan notes folded in from [Tenant isolation model scan](bc-d5c6316b-a6d9-5842-afac-7bee2cfdd99b), [Scan tenant models and isolation](bc-c5f64a44-740f-538b-9750-0e63520a37b8), and [Scan safe/csrf/uploads/secrets](bc-cd1a6528-3252-5eb4-9764-a7644b7738c0).

## Auth / web security confirmation

| Control | Status |
| --- | --- |
| Argon2 password hasher | Yes (`PASSWORD_HASHERS`) |
| django-axes lockout | 5 failures, 15 min cool-off, username+IP (school-prefixed) |
| TOTP | Required for **platform** users after password; **not** yet for school admin |
| Session cookie domain | Unset (host-only) — school A cookie rejected on school B host |
| Admin host | `admin.<BASE_DOMAIN>` separate from school subdomains |
| Logout | POST; deletes session row |
| Password change | `update_session_auth_hash` keeps current browser; other sessions fail auth-hash check (tested) |
| CSRF | Middleware on; **no** `csrf_exempt` in the tree |
| Uploads | Type sniff + size limit; stored under `MEDIA_ROOT` (no public `/media/`); ACL-checked stream view; safe filenames |
| DEBUG in production | Defaults off; required secrets / `ALLOWED_HOSTS` / `BASE_DOMAIN` when DEBUG=0 |
| Custom 404/500 | `school/views/auth.py` — generic copy, no stack traces |
| Trusted proxy | `SECURE_PROXY_SSL_HEADER` + Cloudflare Client-IP middleware (peer must be CF) |

## Tenant isolation scan (summary)

- Domain rows that belong to a school inherit `TenantModel` / tenant-scoped manager (covered by `IsolationTests` asserting every non-abstract `TenantModel` subclass).
- Platform models (`ApiToken`, `PlatformAuditEvent`) are intentionally global.
- `User` is school-nullable for platform staff; school hosts reject platform users and foreign `school_id`.
- Raw SQL in `seed.reset_demo` uses a fixed table-name whitelist.
- No `csrf_exempt` views found.
- Session cookie is not shared across school subdomains (`SESSION_COOKIE_DOMAIN` unset); middleware logs out mismatched school sessions (403).

## Load and queries (Phase 9a drill)

School `loadtest`: **40 teachers, 10 sections, 300 students**.

| Workload | n | p50 | p95 | max |
| --- | --- | --- | --- | --- |
| Teacher attendance submit + page | 40 | ~8–50 ms | ~30–66 ms | ~144–221 ms |
| Parent home | 300 | ~12 ms | ~13 ms | ~40 ms |

Parent home stayed around **14 SQL statements** (students, work items, calendar, settings, attendance marks, unread notification count) — no N+1 explosion observed. Existing indexes on `(school, user, read_at)` and section/student lookups are adequate for this size. No new index migration required from this drill.

## Dependencies and secrets

- **pip-audit:** clean.
- **bandit (-ll):** medium hits only on reviewed `mark_safe` and seed whitelist SQL.
- **Secrets:** `./scripts/check-secrets.sh` clean; no `.pem` / `.env` committed; recommend `gitleaks detect` in CI for history.
- **Logs / health / Sentry:** request logger avoids bodies/cookies; `/health` bare; Sentry `send_default_pii` off.

## What remains and why

| Item | Why not fixed in 9a |
| --- | --- |
| School-admin TOTP (H4) | Needs device enrollment + recovery UX for every school admin; would change login product behavior |
| pip hash pinning (M5) | Needs lockfile/`pip-compile --generate-hashes` + CI install path change |
| gitleaks in CI (L3) | Ops/CI change; script already documents the command |
| Stricter CSP (no `'unsafe-inline'` styles) | Would require stylesheet/HTMX nonce work |
| Edge rate limits on login (L1) | Axes + Cloudflare sufficient for staging; tune before public launch |

## Before go-live checklist

- [ ] `DJANGO_DEBUG=0`, long random `DJANGO_SECRET_KEY` (≥50 chars), strict `ALLOWED_HOSTS` + `BASE_DOMAIN`
- [ ] `DJANGO_SECURE_COOKIES=1`, `DJANGO_SECURE_SSL_REDIRECT=1`, HSTS seconds confirmed behind Cloudflare Full (strict)
- [ ] Confirm `CSRF_TRUSTED_ORIGINS` includes `https://*.<BASE_DOMAIN>` and admin origin
- [ ] `manage.py check --deploy` clean for `security.W*` on the production image
- [ ] Decide and ship **school-admin TOTP** (or accept risk in writing)
- [ ] Add **gitleaks** (or equivalent) to CI; rotate any key ever printed in chat/logs
- [ ] Hash-pinned install (`pip install --require-hashes`)
- [ ] Restore drill on production-shaped backup; compare counts; smoke + login
- [ ] Backup heartbeat + Spaces credentials verified; RPO meeting ≤1h if required
- [ ] Load test against staging with real Gunicorn workers (not only Django test client)
- [ ] Review CSP reports / tighten `script-src` if needed
- [ ] Confirm Sentry scrubbing and that `/health` stays bare on the public edge
- [ ] Caddy/proxy **request body size** caps for uploads
- [ ] Tighten attachment MIME sniff (reject when magic fails)
- [ ] Full Postgres test suite green on the release commit

## Tests added

- `school/tests/test_phase9a_security.py` — authz sweep, metrics authz, IDOR, session host, password/logout sessions, CSP headers, deploy security flags
- Updates to Phase 8a health assertions

Run:

```bash
DATABASE_URL=postgres://… .venv/bin/python manage.py test
```
