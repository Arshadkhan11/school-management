# Migration compatibility

Every deploy can briefly run the **new** database schema with the **previous** app image (or the reverse during a rollback). Migrations must stay safe for that window.

## Rule

Do **not** drop or rename a column or table in the same release that stops using it.

Use expand / contract:

1. **Expand** — add the new column/table (nullable or with a default). Deploy.
2. **Migrate reads/writes** — app uses the new shape; still tolerant of the old column. Deploy.
3. **Contract** — in a later release, drop the old column/table once nothing reads it.

## CI

`scripts/check-migration-safety.py` fails the build if a migration uses `RemoveField`, `DeleteModel`, `RenameField`, `RenameModel`, or destructive `RunSQL` (`DROP TABLE` / `DROP COLUMN` / renames).

If you truly need a destructive change, split it across releases and temporarily adjust the checker only with review.
