# Restore a database backup

Backups are `pg_dump` SQL, gzipped, then encrypted with AES-256-CBC (openssl + passphrase) before upload to DigitalOcean Spaces. They never leave the server in plaintext.

## Prerequisites

- The encryption passphrase (`BACKUP_ENCRYPTION_PASSPHRASE` from the server env file).
- `openssl`, `gunzip` / `gzip`, `psql`, and network access to a **scratch** Postgres (not production until verified).
- The `.sql.gz.enc` object downloaded from Spaces.

## Download from Spaces

```bash
aws --endpoint-url https://blr1.digitaloceanspaces.com \
  s3 cp s3://YOUR_BUCKET/postgres/karobapaar-YYYYMMDD-HHMMSS.sql.gz.enc \
  ./karobapaar-restore.sql.gz.enc
```

Announcement attachments are in a second file from the same time, under `media/` in the bucket: `karobapaar-YYYYMMDD-HHMMSS.tar.gz.enc`.

## Restore attachments

On the server, with the passphrase in `BACKUP_ENCRYPTION_PASSPHRASE`:

```bash
openssl enc -d -aes-256-cbc -pbkdf2 -pass env:BACKUP_ENCRYPTION_PASSPHRASE -in karobapaar-….tar.gz.enc \
  | docker compose --env-file /etc/karobapaar/staging.env exec -T app tar -xzf - -C /app/media
```

## Restore into a scratch database

Create an empty database, then:

```bash
export BACKUP_ENCRYPTION_PASSPHRASE='…'   # from the server secret store
createdb -h SCRATCH_HOST -U USER karobapaar_restore

./scripts/restore.sh \
  --backup ./karobapaar-restore.sql.gz.enc \
  --database-url "postgres://USER:PASSWORD@SCRATCH_HOST:5432/karobapaar_restore"
```

The script decrypts, loads SQL, and prints row counts for:

- `school_school`
- `school_user`
- `school_student`
- `workflow_workitem`
- `school_attendancemark`

Compare those counts to a recent known-good snapshot or the production admin panel totals before promoting the restore.

## Promote to the live database (careful)

1. Put the site in maintenance (stop `app` or enable a maintenance page at Caddy).
2. Take one more live backup: `docker compose run --rm backup once`.
3. Restore into a new Postgres volume / managed database.
4. Point `DATABASE_URL` at the restored database.
5. Start `app`, run `scripts/smoke-test.sh`.
6. Only then remove the old volume.

## Pre-deploy backups

The deploy workflow runs `docker compose run --rm backup once` before migrate/restart. If that step fails, investigate Spaces credentials before continuing a production cutover.
