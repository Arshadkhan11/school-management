# Runbook

What to do when something is wrong. Each section: symptoms → how to confirm → fix → when to escalate.

**Last reviewed:** 27 November 2026 (Asia/Calcutta)  
**Owner:** Engineering / on-call (tech team)

## Quick links

- Deploy steps: [deploy.md](deploy.md)  
- Restore a backup: [restore.md](restore.md)  
- Support API curls: [troubleshooting.md](troubleshooting.md)  
- Monitoring sketch: [monitoring.md](monitoring.md)

---

## Site down

**Symptoms:** Browser cannot open any school or admin host. Uptime check red.

**Confirm:**

```bash
curl -sS -o /dev/null -w "%{http_code}\n" https://admin.<domain>/health
curl -sS -o /dev/null -w "%{http_code}\n" https://sunrise.<domain>/health
```

On the droplet: `docker compose --env-file /etc/karobapaar/staging.env ps`

**Fix:** Restart app/Caddy if containers exited. Check disk and memory. If the image or env is bad, roll back (see “Bad deploy”).

**Escalate:** Whole droplet unreachable, Cloudflare outage, or DNS change you did not make.

---

## 500 errors

**Symptoms:** Users see a generic error. Logs show status 500. Sentry (if enabled) has events.

**Confirm:** Search logs for `"status": 500` and the `request_id` from the response header `X-Request-ID`. Ask the reporter for that id.

**Fix:** Reproduce on staging if you can. Prefer a forward fix. Do not turn `DJANGO_DEBUG=1` on a public host.

**Escalate:** Data corruption, or you need a schema change under time pressure.

---

## Login failures or lockouts

**Symptoms:** “Wrong password”, sudden lockouts, or platform 2FA loops.

**Confirm:**

- Correct host? Same username exists on two schools; the host picks the person.
- django-axes lockout: too many failed tries for username+IP.
- Only if `KAROBAPAAR_REQUIRE_OTP=1`: platform users and school admins need an authenticator code after password.

**Fix:** Wait for cool-off (about 15 minutes) or clear the axes lock as a platform admin with a ticket. The person can use **Forgot password?**, which also clears the lock, or reset it from school Users (school admin) or platform panel. If reset emails do not arrive, check that the notify worker is running and `NOTIFY_EMAIL_BACKEND=brevo`. Never paste passwords into chat or tickets.

**Escalate:** Suspected account takeover or mass failed-login spike (possible attack).

---

## A school can’t see its data

**Symptoms:** Empty lists that should have students, or “not found” on known ids.

**Confirm:**

- Are they on the right subdomain?
- Is the school subscription **blocked** or **suspended**?
- Are records **archived**?
- Support API with `?school=<slug>` (see below) to see if data exists for that school only.

**Fix:** Fix DNS/host typos. Unblock subscription if it was wrong (see below). Restore archived people if that was the mistake.

**Escalate:** Data from school A appears under school B (tenancy bug) — treat as a security incident.

---

## Attendance not submitted

**Symptoms:** Office board shows missing registers after morning cutoff.

**Confirm:** Open the section for today. Check calendar (holiday / weekly off). Check whether a cover register was started. Look at workflow state on the register detail.

**Fix:** Teacher or cover submit. Late-entry open for past working days (admin/coordinator). Correction after cutoff needs a second person to approve.

**Escalate:** Systematic failure across all sections after a deploy.

---

## Slow pages

**Symptoms:** Pages take many seconds. Logs show high `duration_ms`.

**Confirm:** One school or all? One path or many? Droplet CPU/RAM/disk.

**Fix:** Restart if memory pressure. Check for a runaway query after a recent change. Scale later if traffic is real.

**Escalate:** Database lock or disk IO saturation you cannot clear.

---

## Disk full

**Symptoms:** Writes fail, containers restart, backups fail.

**Confirm:** `df -h` on the droplet. Docker volume sizes.

**Fix:** Clear old Docker images/logs carefully. Never delete the Postgres volume. Expand the droplet if needed.

**Escalate:** Disk full and you are unsure which volume is safe to trim.

---

## Failed backup

**Symptoms:** Backup heartbeat missing. Spaces object missing. Deploy blocked on pre-deploy backup.

**Confirm:** `docker compose … logs backup`. Spaces credentials and encryption passphrase still valid.

**Fix:** Fix credentials; run `docker compose run --rm backup once`. Do not “skip backup” on production cutovers.

**Escalate:** Cannot decrypt a recent backup — keep old passphrase; call for help before rotating again.

---

## Bad deploy and rollback

**Symptoms:** Smoke test failed, or users broken right after a release.

**Confirm:** GitHub Actions deploy log. Current `APP_IMAGE` in `/etc/karobapaar/staging.env`.

**Fix (droplet):**

```bash
cd /opt/karobapaar
ENV_FILE=/etc/karobapaar/staging.env
# Point APP_IMAGE at the previous known-good sha tag, then:
docker compose --env-file "$ENV_FILE" pull app
docker compose --env-file "$ENV_FILE" up -d
BASE_DOMAIN=… SMOKE_BASE_URL=http://127.0.0.1 SMOKE_SCHEME=http ./scripts/smoke-test.sh
```

Actions may already attempt this after a failed smoke.

**Escalate:** Rollback also fails, or migrations need a forward fix.

---

## Certificate expiry

**Symptoms:** Browser TLS warnings. Cloudflare origin errors.

**Confirm:** Origin certificate dates in Cloudflare and files under `/etc/karobapaar/certs/`.

**Fix:** Renew Cloudflare Origin Certificate; replace `origin.pem` / `origin.key`; reload Caddy. Keep SSL mode Full (strict).

**Escalate:** You lack Cloudflare access.

---

## School subscription blocked by mistake

**Symptoms:** School sees “subscription ended” or cannot write. Status suspended or paid_until in the past beyond grace.

**Confirm:** Platform panel → school detail. Note `status`, `paid_until`, `grace_days`, access state.

**Fix:** With a ticket: reactivate and/or mark paid from the panel (or platform API). Record why in platform audit. Tell the school when they can retry.

**Escalate:** Payment disputes or legal hold — product/ops owner decides.

---

## Parent sees the wrong child (security incident)

**Symptoms:** Parent A sees Parent B’s child, or data from another school.

**Confirm:** Do **not** dig through student screens casually. Open a ticket. Use the support API only with `?school=` and log the request id. Check `ParentLink` for that parent. Check host/school slug.

**Fix:** Correct or remove the wrong link. Reset affected sessions if needed. Write platform + school audit notes. Notify the owner named below.

**Escalate:** Immediately if cross-school leakage is confirmed. Preserve logs (`request_id`). Do not delete evidence.

---

## Using the support API

Tech-team only. Hashed personal Bearer token. Every call must name `?school=<slug>`. GET only. Each call writes a platform audit row.

Full curl examples: [troubleshooting.md](troubleshooting.md).

Find a request in logs by `X-Request-ID` / `request_id` in JSON logs.

### Which audit model holds what

| Model | What it records | Support API |
| --- | --- | --- |
| `workflow.AuditEvent` | Maker-checker trail on a WorkItem (submit/approve/publish, attendance/marks edits) | Yes — `GET /api/support/v1/audit-events/` (`source=workflow`) |
| `school.SchoolAuditEvent` | School office actions not tied to a work item: calendar, settings, report export, **people admin** (create/update/reset/deactivate/move/bulk import), **announcements** (`announcement_*`), **leave** (`leave_*`). Never stores passwords. | Yes — same endpoint (`source=school`). Omit `source` to search both. Password keys are scrubbed from JSON. |
| Announcements / leave | Support read-only: `GET /api/support/v1/announcements/` and `GET /api/support/v1/leave/` (school-scoped, audited). | Yes |
| Notification deliveries | Outbox status only (no email body/title): `GET /api/support/v1/notifications/deliveries/?school=&user=&date=` | Yes |
| Consent status | Per-section **counts** only (accepted / missing / total). No parent or child names. `GET /api/support/v1/consent/?school=` | Yes |
| `school.SecurityEvent` | Login success/failure, lockout, password reset, user created/deactivated (security trail). Never stores passwords. | No |
| `platform.PlatformAuditEvent` | Tech-team panel and platform/support API calls | Panel `/platform/audit/` and platform API |

### Consent status (troubleshooting)

When parents cannot see child pages after a new notice version:

```bash
curl -sS -H "Authorization: Bearer TOKEN" \
  "https://admin.HOST/api/support/v1/consent/?school=SLUG"
```

Optional `&section=<id>`. Returns notice version plus counts. For names of who has not accepted, the school office uses the in-app Consent board (CSV) — not this API.

Data export / deletion holds: platform panel on the school detail page (tech team, written request reference). Purge after hold: `manage.py purge_held_deletions --actor-username=…`. Retention: `DATA_RETENTION_DAYS` (default 365); backups age out with `BACKUP_RETENTION_DAYS` (default 14). See [privacy-and-legal-todo.md](privacy-and-legal-todo.md) and [support-process.md](support-process.md).

For “who reset this teacher’s password?” use support audit-events with `?school=<slug>&source=school&action=user_reset` (or omit `source` to include workflow rows too). `SecurityEvent` remains a separate login-side trail and is not in this endpoint.

---

## Parent did not get a notification (Phase 8a)

**Symptoms:** Parent says they never saw an absence / leave / report-card alert (in-app or email).

**Confirm:**

1. Support API (status + error only — no message body):
   ```
   curl -sS -H "Authorization: Bearer TOKEN" \
     "https://admin.HOST/api/support/v1/notifications/deliveries/?school=SLUG&user=USER_ID&date=YYYY-MM-DD"
   ```
2. Check `status`: `pending` (still queued / quiet hours / waiting for worker), `sent`, `failed`, `skipped` (`no_email`, `rate_limited`, preference off).
3. Check `NotificationPreference` for that user+event+channel (absence email/in-app cannot be turned off).
4. Confirm `ParentLink` ties the parent to the child. Parents only receive events for their own children.
5. Read-only / blocked schools enqueue nothing (except future platform billing — not in this phase).

**Fix:**

- Prefer fixing the cause (email address, preference, school access, rate cap).
- To retry a failed delivery: set `status=pending`, `next_attempt_at=now()`, leave `attempts` as-is (or reset carefully). The `notify-worker` Compose service claims with `SKIP LOCKED`.
- Do **not** re-run the domain action to “force” a send if the idempotency key already exists — that would no-op by design.

**Worker health:**

- Compose service `notify-worker` runs `manage.py notify_worker` (loop + sleep).
- Logs under logger `karobapaar.notify` include `queue_pending` / `queue_failed` each tick.
- Public `GET /health` returns an empty 200 (or 503) only — no queue headers or other details.
- Authenticated ops metrics: `GET /internal/metrics/` (school admin/coordinator or platform staff) returns JSON `notify_pending`, `notify_failed`, `notify_hook_failures`.

### Email delivery semantics (crash after send)

| Event | Policy | Behaviour on crash after provider accept, before `status=sent` |
| --- | --- | --- |
| `absence_marked` (email) | **At-least-once** | Worker may send again on restart. A duplicate email is acceptable; a lost absence alert is not. |
| All other email events | **At-most-once** | A durable `handoff:` marker is written on `provider_message_id` before the provider call. Restart marks `sent` without calling the provider again (no second email; a rare lost email is preferred over a duplicate). |

In-app deliveries are marked `sent` when the notification row is created (no provider).

### Daily email caps

School-wide and per-user daily email caps are stored in `NotificationEmailCapCounter` (Postgres), not process-local memory, so multiple `notify-worker` / app processes share the same counts.

---

## Backup RPO and RTO

| Metric | Target | How we meet it |
| --- | --- | --- |
| **RPO** (max data loss) | **24 hours** (staging); aim **≤ 1 hour** before production go-live | Encrypted `pg_dump` to Spaces via Compose `backup` service. Pre-deploy backup runs before migrate. Heartbeat must stay green. |
| **RTO** (time to restore) | **≤ 2 hours** for a single-droplet scratch restore + smoke | Follow [restore.md](restore.md) / `scripts/restore.sh` into a scratch database, compare row counts, point `DATABASE_URL`, smoke + one school login. |

**Restore drill (Phase 9a):** Took a live `pg_dump`, encrypted with AES-256-CBC, restored with `scripts/restore.sh` into `karobapaar_restore_drill`, verified row counts (`school_school`, `school_user`, `school_student`, …), and confirmed the app boots and a school admin session reaches `/` against the restored DB.

---

## Routine deploy and morning checks

**Deploy (staging):** merge or run Deploy with environment `staging`. Avoid 07:00–12:00 IST on working days unless `force=true`. Confirm smoke green. Spot-check admin and one school.

**Morning (~08:00 IST):** uptime green; no 5xx burst; disk &lt; 80%; backup heartbeat OK; watch failed-login spikes.

**Rotate a secret:** edit server env only; recreate containers; for `DJANGO_SECRET_KEY` warn that sessions die; keep old backup passphrase until new backups decrypt.
