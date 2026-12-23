# Pilot onboarding checklist

Steps to bring one school onto the app, then open classes one by one. Use plain language with the school office. Mark each box when done.

**Last reviewed:** 28 November 2026 (Asia/Calcutta)  
**Owner:** Pilot lead (tech team) with the school admin

## Before day one

1. Confirm brand and support settings in the server env: `BRAND_NAME`, `SUPPORT_EMAIL`, `SUPPORT_HOURS`, `LEGAL_ENTITY`.
2. Create the school on the platform panel. Set the subdomain and paid-until date.
3. Copy the platform DRAFT privacy notice to the school and publish it (still marked DRAFT for the lawyer).
4. Create the school admin login. Hand over credentials in person or by a sealed sheet — never in a shared chat.
5. Give every school admin a long, unique password. Two-factor is off by default, so the password is the only protection.
6. Agree who is on call for the first two weeks (at least two people).

## Data collection template

Collect one sheet per class (CSV or paper → CSV):

| Column | Notes |
| --- | --- |
| admission_number | Unique in the school |
| full_name | Child’s legal name as the office uses it |
| grade / section | Match the sections you will create |
| roll_number | Optional but useful |
| guardian_name | Parent or guardian |
| guardian_phone | School contact number |
| parent_email | For login invite / support (optional at pilot) |

Do not collect passwords on paper. The app creates temporary passwords at import time.

## Import (dry-run first)

1. Create sections in the app.
2. Upload the CSV with **dry-run**. Fix every row the preview flags.
3. Commit the import. Download the credentials handout.
4. Spot-check five students and their parent links.
5. Keep the paper register open in parallel for attendance until go/no-go passes.

## Credentials handout

- Print or PDF the handout from the import screen.
- Give each teacher their own login; no shared teacher accounts.
- Parents get their own logins. Students under 18 do **not** get a login in this phase.
- Tell parents to change the temporary password on first sign-in.

## Parent consent drive

1. Publish the privacy notice (DRAFT banner stays until the lawyer signs off).
2. Ask every linked parent to sign in, read the notice, and tick **core school service** (required). Optional WhatsApp / AI stay off unless they choose them.
3. Office uses **Consent** in the nav: counts per class + list of who has not accepted. Export CSV if needed for follow-up calls.
4. Do not show a parent their child’s pages until required consent is recorded for the current notice version.

## Parallel paper attendance

For each class in the pilot window:

- Teachers mark attendance in the app **and** on the usual paper register.
- Office compares at the end of the day for the first five working days.
- If the app and paper disagree, trust paper for that day, fix the app, and write an incident note.

## Daily check (per class)

- Morning: can the class teacher open today’s sheet?
- Midday: any lockouts or wrong-child reports?
- End of day: attendance submitted; paper vs app match; consent missing list shrinking.

## Go / no-go per class

**Go** when all are true for that class:

- Import dry-run and commit done with no open data errors
- Class teacher and at least one office user can sign in with TOTP where required
- Required parent consents ≥ agreed threshold (pilot default: all linked parents, or written waiver list held by the office)
- Five school days of parallel attendance with no unresolved mismatch
- Support channel and request-id habit working for that school

**No-go / stay on paper** if any of: wrong child shown to a parent, attendance day down with no workaround, cross-school data suspicion, or consent process blocked.

## Rollback

1. Tell teachers: paper register is the source of truth again.
2. Suspend or pause the school on the platform if needed (read-only or blocked).
3. Do **not** purge data during a short rollback — use a deletion hold only on a written request after contract end or a verified data-rights request.
4. Keep audit logs and the incident note. Restore from backup only with [restore.md](restore.md).

## Class-by-class rollout

Finish one class before opening the next. Do not expand the pilot while go/no-go is red for any live class.
