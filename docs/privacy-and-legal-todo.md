# Privacy and legal todo

What a lawyer must review before calling the notice and contracts final. This file is an engineering checklist, **not legal advice**.

**Last reviewed:** 28 November 2026 (Asia/Calcutta)  
**Owner:** Pilot lead (tech) + school’s counsel

## Not legal advice

Nothing in the app, these docs, or the DRAFT privacy text is legal advice. The school’s lawyer must review and approve wording for that school. The platform DRAFT is a starting point only.

## Must be reviewed by a lawyer

| Item | Status in product | Notes |
| --- | --- | --- |
| Privacy notice text | **DRAFT** — banner says so in-app | Versioned per school; English first; Hindi/Kannada files ready later |
| Consent wording and purposes | **DRAFT** | Core required; WhatsApp / AI optional, default off |
| AI helper for teachers | Built, **off by default** | Sends names, attendance, marks and leave dates of consenting children to Anthropic (USA). Confirm the consent wording, cross-border transfer, and Anthropic's retention terms before any real school uses it |
| Data processing agreement (DPA) with the school | **Not in app** — document externally | Roles of school vs processor |
| Terms of use / subscription terms | **Not in app** — document externally | Contract end, liability, support |
| Retention period | Configured as `DATA_RETENTION_DAYS` (default **365**) | Backups age out with `BACKUP_RETENTION_DAYS` (default **14**) |
| Child data / under-18 logins | Product rule: parents/guardians only in this phase | Confirm against applicable law for the school |
| Cross-border storage / subprocessors | Ops decision | List hosting and email (Brevo) for the DPA |
| Data subject request process | In-app tools for export/delete (tech team) | Confirm timelines and school-office handoff |

## What is a draft

- Platform default notice (`PlatformPrivacyNoticeDraft`) and any school copy still carrying the DRAFT banner.
- Consent UI strings in `school/i18n/privacy_*.py` until counsel approves.
- Pilot checklists and this file.

## What is already operational (still not “approved legal text”)

- Append-only `ConsentRecord` with masked source IP and parent/guardian flag.
- Parent gate after a new published notice version.
- Office consent counts + CSV (CSV-injection safe).
- School data export (zip of CSVs, one-time expiring link, audited, request reference required).
- Child / school deletion: soft-delete hold (`DATA_DELETION_HOLD_DAYS`, default 30), then purge of personal fields; refuse purge while a dispute flag is set; school purge needs checklist sign-off.
- Support API consent **counts** only (no personal fields).

## Retention (document for counsel)

| Store | Default | Setting |
| --- | --- | --- |
| Live school records after contract end / deletion hold | 365 days until purge workflow completes | `DATA_RETENTION_DAYS` |
| Soft-delete hold before purge | 30 days | `DATA_DELETION_HOLD_DAYS` |
| Encrypted database backups | 14 days, then age out | `BACKUP_RETENTION_DAYS` |
| One-time data export zip | 24 hours | `DATA_EXPORT_TTL_HOURS` |

After a school purge, backups may still hold older snapshots until they age out per `BACKUP_RETENTION_DAYS`. Note that on the school deletion checklist.

## Open questions for counsel

1. Exact notice and consent wording for each pilot school (language, local requirements).
2. Whether optional purposes need separate schedules in the DPA.
3. How the school accepts written deletion/export requests (email template, identity check).
4. Whether anonymised aggregates after purge are acceptable for statutory reports.
