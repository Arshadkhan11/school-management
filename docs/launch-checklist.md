# Launch checklist

Gate before opening a pilot school (or a new class wave) to live parents and teachers.

**Last reviewed:** 28 November 2026 (Asia/Calcutta)  
**Owner:** On-call tech team + school admin

## Email and domain

- [ ] Brevo (or chosen email backend) **verified** for the From domain; test message received.
- [ ] School and admin hostnames resolve; TLS certificates valid (Cloudflare origin + Caddy).
- [ ] `BRAND_NAME`, `SUPPORT_EMAIL`, `SUPPORT_HOURS`, `LEGAL_ENTITY` set for this environment (no placeholder on staging go-live).

## Backups and restore

- [ ] Encrypted backup job running; heartbeat green.
- [ ] A backup was **restored successfully in the last 7 days** (scratch DB) per [restore.md](restore.md).
- [ ] Retention documented: live data `DATA_RETENTION_DAYS` (default 365); backups `BACKUP_RETENTION_DAYS` (default 14).

## Access and secrets

- [ ] TOTP enrolled for **all** platform admins and all school admins on this school.
- [ ] No shared teacher or office accounts; each person has their own login.
- [ ] Secrets rotated for this environment since the last shared paste (DB password, `DJANGO_SECRET_KEY` if exposed, backup passphrase, API tokens as needed).
- [ ] Alert recipients named: **at least two people** (email/phone) for urgent incidents.

## Pilot operations

- [ ] Paper register kept **in parallel** for attendance until class go/no-go passes ([pilot-onboarding-checklist.md](pilot-onboarding-checklist.md)).
- [ ] Privacy notice published (DRAFT banner until lawyer sign-off).
- [ ] Parent consent drive started; office can open Consent status + CSV.
- [ ] Support process and request-id habit agreed ([support-process.md](support-process.md)).

## Sign-off

| Role | Name | Date | Initials |
| --- | --- | --- | --- |
| Tech on-call |  |  |  |
| School admin |  |  |  |
