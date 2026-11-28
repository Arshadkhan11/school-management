# Troubleshooting guide (tech team)

Read-only support lookups for diagnosing school issues. Use the **admin** host
and a personal API token. Every call must name the school. Every call is
audited.

**Do not put real tokens in tickets or chat.** Placeholders below are examples only.

## Auth and hosts

- Host: `https://admin.example.com` (local: `http://admin.localhost:8741`)
- Header: `Authorization: Bearer <your-token>`
- Optional: `X-Request-ID: <short-id>` — echoed on every response; minted if omitted
- Required query param: `school=<slug>` (or numeric school id)

Create a token from the platform panel → Tokens (2FA required). Tokens are
stored hashed; the raw value is shown once.

## Endpoints

Replace `TOKEN` and `sunrise` with your values.

### User lookup

```bash
curl -sS -H "Authorization: Bearer TOKEN" \
  -H "X-Request-ID: help-desk-1001" \
  "https://admin.example.com/api/support/v1/users/?school=sunrise&q=A184220"
```

Lookup by username, email, admission number, or teacher employee code.

```bash
curl -sS -H "Authorization: Bearer TOKEN" \
  "https://admin.example.com/api/support/v1/users/42/?school=sunrise"
```

### Sections

```bash
curl -sS -H "Authorization: Bearer TOKEN" \
  "https://admin.example.com/api/support/v1/sections/?school=sunrise"

curl -sS -H "Authorization: Bearer TOKEN" \
  "https://admin.example.com/api/support/v1/sections/3/?school=sunrise"
```

### Attendance by date

```bash
curl -sS -H "Authorization: Bearer TOKEN" \
  "https://admin.example.com/api/support/v1/attendance/?school=sunrise&date=2026-11-26&section=3"
```

### Timetable (live grid for a section)

```bash
curl -sS -H "Authorization: Bearer TOKEN" \
  "https://admin.example.com/api/support/v1/timetable/?school=sunrise&section=3"
```

Returns the school's shared periods and subjects, optional teacher–subject
links, and the **live** published timetable slots (weekday, period, subject,
teacher). Pending drafts/submissions are omitted by default; add
`include_pending=1` to include them.

### Workflow item + its audit trail

```bash
curl -sS -H "Authorization: Bearer TOKEN" \
  "https://admin.example.com/api/support/v1/workflow/99/?school=sunrise"
```

### Announcements (read-only)

```bash
curl -sS -H "Authorization: Bearer TOKEN" \
  "https://admin.example.com/api/support/v1/announcements/?school=sunrise"

curl -sS -H "Authorization: Bearer TOKEN" \
  "https://admin.example.com/api/support/v1/announcements/12/?school=sunrise&status=published"
```

Returns title, status, audience, section ids, read count, and a short body
preview. Attachment bytes are not returned; use the school UI after ACL.

### Leave requests (read-only)

```bash
curl -sS -H "Authorization: Bearer TOKEN" \
  "https://admin.example.com/api/support/v1/leave/?school=sunrise&status=submitted"

curl -sS -H "Authorization: Bearer TOKEN" \
  "https://admin.example.com/api/support/v1/leave/5/?school=sunrise"
```

Filter with `kind=student|teacher`, `student=<id>`, or `teacher=<id>`.

### Consent status (counts only — no personal fields)

```bash
curl -sS -H "Authorization: Bearer TOKEN" \
  "https://admin.example.com/api/support/v1/consent/?school=sunrise"

curl -sS -H "Authorization: Bearer TOKEN" \
  "https://admin.example.com/api/support/v1/consent/?school=sunrise&section=3"
```

Returns the published notice version and per-section `total_students`, `accepted`, and `missing_count`. It does **not** return parent or child names, emails, or phones. For the named missing list, use the school office Consent CSV.

### School audit search (workflow + people)

Searches `workflow.AuditEvent` and `school.SchoolAuditEvent`. Each row has a
`source` field (`workflow` or `school`). Optional `source=workflow|school`
narrows the search. Password / credential keys are never returned.
Announcement and leave actions appear as `source=school`
(`announcement_*`, `leave_*`).

```bash
# Work item maker-checker trail
curl -sS -H "Authorization: Bearer TOKEN" \
  "https://admin.example.com/api/support/v1/audit-events/?school=sunrise&item=99"

curl -sS -H "Authorization: Bearer TOKEN" \
  "https://admin.example.com/api/support/v1/audit-events/?school=sunrise&action=approve&since=2026-11-01T00:00:00+05:30"

# People admin (password reset, deactivate, bulk import, …)
curl -sS -H "Authorization: Bearer TOKEN" \
  "https://admin.example.com/api/support/v1/audit-events/?school=sunrise&source=school&action=user_reset"

curl -sS -H "Authorization: Bearer TOKEN" \
  "https://admin.example.com/api/support/v1/audit-events/?school=sunrise&source=school&action=user_deactivate"
```

### Notification deliveries (status / error only)

```bash
curl -sS -H "Authorization: Bearer TOKEN" \
  "https://admin.example.com/api/support/v1/notifications/deliveries/?school=sunrise&user=42&date=2026-11-27"

curl -sS -H "Authorization: Bearer TOKEN" \
  "https://admin.example.com/api/support/v1/notifications/deliveries/?school=sunrise&status=failed"
```

Response fields: `status`, `attempts`, `last_error`, `channel`, `event_type`, ids and timestamps — never the notification title/body.

## Finding a request in the logs

Every response includes `X-Request-ID`. JSON logs include the same id on every
line for that request (access line and anything logged while handling it).

```bash
# Example: search structured logs for a request id from a parent complaint
grep '"request_id":"help-desk-1001"' /var/log/karobapaar/*.log
# or with journald
journalctl -u karobapaar --since today | grep 'help-desk-1001'
```

Access lines look like:

```json
{"ts":"...","level":"INFO","logger":"karobapaar.request","msg":"request","request_id":"help-desk-1001","school_slug":"admin","user_id":"12","path":"/api/support/v1/users/","method":"GET","status":200,"duration_ms":18,"client_ip":"..."}
```

Logs never include passwords, tokens, cookies, or request bodies. If you pass
`X-Request-ID` into Sentry, events are tagged `request_id`.

## Error shape

Failed API calls return JSON only (no HTML, no stack traces):

```json
{"code":"school_required","message":"Name the school with ?school=<slug>.","request_id":"help-desk-1001"}
```

Quote `request_id` when escalating.

## Reading the audit trail

1. **Support call audit (who looked up what)** — each support GET writes a
   `PlatformAuditEvent` with actions like `support.user_lookup`,
   `support.attendance_lookup`. See Platform → Audit in the panel, or:

   ```bash
   curl -sS -H "Authorization: Bearer TOKEN" \
     "https://admin.example.com/api/platform/v1/audit-events/?school=<school_id>"
   ```

2. **School audit (workflow + people)** — use the support audit-events
   endpoint above. Rows are tagged `source=workflow` (`workflow.AuditEvent`:
   submit / approve / return) or `source=school` (`SchoolAuditEvent`: people
   create/reset/deactivate, calendar, settings). Open the attendance register
   / workflow item in the school UI for the same WorkItem trail.

## Rate limits

Support endpoints are limited per token (`60/min`). If you see
`code: rate_limited`, wait a minute.

## What this API will not do

- No writes (POST/PATCH/DELETE → `method_not_allowed`)
- No school-staff tokens (school admin/teacher tokens are refused)
- No cross-school data: naming school A never returns school B rows
