# Data and privacy

What personal data we store, who may see it, and how to handle export or deletion requests.

**Last reviewed:** 28 November 2026 (Asia/Calcutta)  
**Owner:** Engineering lead + product owner

## Hard rule

**Nobody looks at student or parent personal data without a ticket and an audit entry.**

Use the support API or platform tools when you must investigate. Every support call writes a platform audit row. Prefer usernames and ids in notes, not full student stories in Slack.

## What personal data is stored

| Data | Examples | Where |
| --- | --- | --- |
| School staff logins | Name, username, email, phone, role | `User` |
| Teachers | Employee code, link to login | `Teacher` |
| Students | Name, admission number, roll, guardian name/phone | `Student` |
| Parents | Login + links to children | `User`, `ParentLink` |
| Attendance | Present / absent / late / on leave per day | `AttendanceMark` on a WorkItem |
| Timetable | Which teacher teaches which class period | `TimetableSlot` |
| Workflow audit | Who submitted/approved, notes | `workflow.AuditEvent` |
| School settings audit | Calendar/settings/report export | `SchoolAuditEvent` |
| Platform audit | Tech-team actions and support lookups | `PlatformAuditEvent` |
| Security events | Failed login style events (limited) | `SecurityEvent` |

Passwords are stored only as hashes (Argon2). API tokens are stored only as hashes. We do not keep card payments in this app; subscription payments are recorded by the tech team as office records.

## Who can see what

| Viewer | Scope |
| --- | --- |
| Parent | Only linked children |
| Teacher | Own classes and own teaching load |
| Coordinator / admin | Their school’s office data |
| Management | Read-only boards and reports for their school |
| Platform staff | All schools via admin host and APIs — **still need a ticket for student-level digging** |
| Other schools | Nothing — tenancy blocks cross-school queries |

Logs intentionally avoid student and parent names. They use ids, school slug, and request id.

## Consent and notices

- Versioned `PrivacyNotice` per school; platform DRAFT text is clearly marked for lawyer review.
- Append-only `ConsentRecord` (parent/guardian, masked IP). Parents must accept a new notice version before child pages.
- Office Consent board + CSV; Support API returns **counts only** (`GET /api/support/v1/consent/?school=`).
- Details: [privacy-and-legal-todo.md](privacy-and-legal-todo.md), [support-process.md](support-process.md).

## Export

- **Monthly attendance CSV:** school office can export from the attendance report screen. That write is audited as a report export.  
- **Whole-school data dump for a legal request:** platform panel → school detail → export (tech team only). Requires the school admin’s written request reference. Produces a zip of CSVs (students, parents, teachers, sections, attendance, marks, leave, announcements, consent). One-time download; expires (`DATA_EXPORT_TTL_HOURS`, default 24). No password hashes or secrets. Audited on school + platform trails.

## Delete or close a school

- **People:** office **archives** students, parents, teachers, and sections. Past attendance stays for history; they leave the active roll.  
- **Child erasure request:** soft-delete hold (`DATA_DELETION_HOLD_DAYS`, default 30), then `manage.py purge_held_deletions`. Refuses while `dispute_open` is set. Purge clears personal fields; keeps anonymised aggregates.  
- **School closure / erasure:** same hold + signed-off checklist (backups noted; admin confirmed). Backups age out per `BACKUP_RETENTION_DAYS` (default 14); live retention setting `DATA_RETENTION_DAYS` (default 365). Never run `seed --reset` on a real database. Never drop the whole database to satisfy one school.

## Parent sees the wrong child

Treat as a **security incident**. See [runbook.md](runbook.md). Fix the `ParentLink`, preserve logs, notify the owner.

## Related

- [privacy-and-legal-todo.md](privacy-and-legal-todo.md)  
- [pilot-onboarding-checklist.md](pilot-onboarding-checklist.md)  
- [launch-checklist.md](launch-checklist.md)  
- [access-and-secrets.md](access-and-secrets.md)  
- [troubleshooting.md](troubleshooting.md)  
- [architecture.md](architecture.md)  
