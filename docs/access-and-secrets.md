# Access and secrets

Where each secret lives, and who should hold it. **No real secrets belong in this file or in git.**

**Last reviewed:** 27 November 2026 (Asia/Calcutta)  
**Owner:** Engineering lead + infra owner

## Rules

- Secrets live in the environment or a secret store, never in the repository.  
- `.env` and `/etc/karobapaar/*.env` are local/server only.  
- Platform API tokens are shown once; only a hash is stored.  
- Seed passwords and 2FA recovery codes are printed once to a terminal; do not paste them into tickets.

## Inventory

| Secret / credential | Where it lives | Who should have access |
| --- | --- | --- |
| `DJANGO_SECRET_KEY` | Local `.env`; server `/etc/karobapaar/staging.env` (later production.env) | Engineers with deploy access; rotate invalidates sessions |
| `DATABASE_URL` / Postgres password | Server env; Compose `POSTGRES_PASSWORD` | Infra + on-call; not school staff |
| Cloudflare Origin cert + private key | Droplet `/etc/karobapaar/certs/` | Infra only |
| Deploy SSH key | GitHub Environment secret `DEPLOY_SSH_KEY` | CI deploy role; rotate if leaked |
| `DEPLOY_HOST` / `DEPLOY_USER` | GitHub Environment secrets | CI deploy role |
| Image download token | Made by GitHub for each deploy, ends with it | Nobody needs to keep it |
| Spaces / S3 access keys | Server env for backup job | Infra; backup operators |
| Backup encryption passphrase | Server secret store / env | Infra; keep old value until new backups decrypt |
| Backup heartbeat URL | Server env (optional) | Infra |
| `SENTRY_DSN` | Server env (optional) | Infra; DSN is a write token for events — still treat as secret |
| Platform user passwords | Hashed in the database only | Account owner; reset via panel |
| School user temporary passwords | Shown once at create/reset; hashed after | School admin or platform admin who created them; send out of band |
| Platform API Bearer tokens | Shown once; `ApiToken.token_hash` in DB | The person who created the token; revoke from panel |
| TOTP secrets / backup codes | Device tables; printed by seed only in demo | Account owner; reset OTP from platform panel with a ticket |
| Cloudflare account / DNS | Cloudflare org | Infra |
| DigitalOcean droplet access | DO account / SSH | Infra |

## Who may do what

| Action | Who |
| --- | --- |
| Create platform API tokens | Platform user after 2FA |
| Call `/api/platform/v1/` or `/api/support/v1/` | Tech team with a valid token |
| Record a school payment | Platform superuser (or support with payment flag) |
| Reset a school user’s password | School admin (same school) or platform staff |
| Read student attendance for support | Tech team via support API with ticket + audit |
| Change server env or certs | Infra / on-call |

## If a secret leaks

1. Rotate it (new value in env or panel revoke).  
2. Restart or recreate affected containers.  
3. Note the incident and request ids.  
4. For git history leaks, rotate anyway; cleaning history is a separate deliberate step.

## Related

- [onboarding-new-engineer.md](onboarding-new-engineer.md)  
- [runbook.md](runbook.md) (rotate a secret)  
- [troubleshooting.md](troubleshooting.md)  
