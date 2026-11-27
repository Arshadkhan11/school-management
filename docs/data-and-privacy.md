# Data and privacy

What personal data we store, who may see it, and how to handle export or deletion requests.

**Last reviewed:** 27 November 2026 (Asia/Calcutta)  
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

## Export

- **Monthly attendance CSV:** school office can export from the attendance report screen. That write is audited as a report export.  
- **Whole-school data dump for a legal request:** there is no one-click product button yet. Open a ticket. An engineer exports only that school’s rows (with `tenant_context` / filters), stores the file in an approved place, and logs who did it. Prefer a database backup restore into an isolated scratch database ([restore.md](restore.md)) over poking production by hand.

## Delete or close a school

- **People:** office **archives** students, parents, teachers, and sections. Past attendance stays for history; they leave the active roll.  
- **School closure / erasure request:** not a casual `DELETE`. Open a ticket with legal/product. Plan: confirm backup, export if required, then a reviewed script or manual removal of that school’s tenant rows. Never run `seed --reset` on a real database. Never drop the whole database to satisfy one school.

## Parent sees the wrong child

Treat as a **security incident**. See [runbook.md](runbook.md). Fix the `ParentLink`, preserve logs, notify the owner.

## Related

- [access-and-secrets.md](access-and-secrets.md)  
- [troubleshooting.md](troubleshooting.md)  
- [architecture.md](architecture.md)  
