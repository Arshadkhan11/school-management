#!/usr/bin/env python3
"""Refuse deploys between 07:00 and 12:00 Asia/Kolkata on school working days.

Working days here match the product default: every day except Sunday.
Pass --force to override (GitHub Actions workflow_dispatch input).
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def blocked(now: datetime | None = None) -> bool:
    now = now or datetime.now(IST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    else:
        now = now.astimezone(IST)
    if now.weekday() == 6:  # Sunday
        return False
    minutes = now.hour * 60 + now.minute
    return 7 * 60 <= minutes < 12 * 60


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--force", action="store_true", help="Bypass the window guard")
    args = parser.parse_args()
    now = datetime.now(IST)
    if args.force:
        print(f"Deploy window guard bypassed (--force) at {now.isoformat()}")
        return 0
    if blocked(now):
        print(
            f"Refusing deploy at {now.isoformat()}: "
            "no deploys 07:00–12:00 Asia/Kolkata on working days (Sun excluded). "
            "Re-run with force=true if this is an emergency.",
            file=sys.stderr,
        )
        return 1
    print(f"Deploy window OK at {now.isoformat()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
