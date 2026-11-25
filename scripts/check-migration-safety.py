#!/usr/bin/env python3
"""Fail CI when a migration drops or renames a column or table.

Migrations must stay backward compatible with the previous app image so a
rolling deploy (or a brief mixed-version window) does not break reads/writes.
See docs/migrations.md.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MIGRATION_GLOBS = ("school/migrations/*.py", "workflow/migrations/*.py", "karobapaar/platform/migrations/*.py")

# Migrations already on main before the deploy-safety rule. New files are checked.
GRANDFATHERED = {
    "school/migrations/0001_initial.py",
    "school/migrations/0002_attendance.py",
    "school/migrations/0003_alter_user_role.py",
    "school/migrations/0004_phase2b_multischool.py",
    "school/migrations/0005_attendance_on_workflow.py",
    "school/migrations/0006_role_flow_archive_cover.py",
    "school/migrations/0007_phase4a_calendar_settings.py",
    "workflow/migrations/0001_initial.py",
    "workflow/migrations/0002_phase2b_multischool.py",
    "workflow/migrations/0003_workitem_lock_version.py",
    "workflow/migrations/0004_attendance_day.py",
    "workflow/migrations/0005_role_flow_archive_cover.py",
    "karobapaar/platform/migrations/0001_phase2b_multischool.py",
}

# Operations that break the previous image if applied while it is still running.
FORBIDDEN_OPS = {
    "RemoveField",
    "DeleteModel",
    "RenameField",
    "RenameModel",
    "RemoveIndex",
    "RemoveConstraint",
}

FORBIDDEN_SQL_FRAGMENTS = (
    "drop table",
    "drop column",
    "rename column",
    "rename table",
    "alter table",  # narrowed below
)


def _is_destructive_alter(sql: str) -> bool:
    lowered = " ".join(sql.lower().split())
    if "alter table" not in lowered:
        return False
    return any(
        frag in lowered
        for frag in (
            " drop column ",
            " rename column ",
            " rename to ",
            " drop constraint ",
        )
    )


def check_file(path: Path) -> list[str]:
    if path.name == "__init__.py":
        return []
    text = path.read_text(encoding="utf-8")
    tree = ast.parse(text, filename=str(path))
    problems: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = ""
            if isinstance(node.func, ast.Attribute):
                name = node.func.attr
            elif isinstance(node.func, ast.Name):
                name = node.func.id
            if name in FORBIDDEN_OPS:
                problems.append(f"{path}:{node.lineno}: forbidden operation {name}")
            if name in {"RunSQL", "RunPython"}:
                for arg in list(node.args) + [kw.value for kw in node.keywords]:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        if _is_destructive_alter(arg.value) or any(
                            frag in arg.value.lower()
                            for frag in ("drop table", "drop column", "rename column", "rename to")
                        ):
                            problems.append(
                                f"{path}:{node.lineno}: destructive SQL in {name}"
                            )
    return problems


def main() -> int:
    problems: list[str] = []
    for pattern in MIGRATION_GLOBS:
        for path in sorted(ROOT.glob(pattern)):
            rel = str(path.relative_to(ROOT)).replace("\\", "/")
            if rel in GRANDFATHERED:
                continue
            problems.extend(check_file(path))
    if problems:
        print("Migration safety check failed:", file=sys.stderr)
        for line in problems:
            print(f"  {line}", file=sys.stderr)
        print(
            "\nExpand/contract instead: add columns in one release, stop reading "
            "old columns in the next, drop in a later release. See docs/migrations.md.",
            file=sys.stderr,
        )
        return 1
    print("Migration safety check passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
