"""Reserved module name — hosted shared-password demos were removed.

Client and tester accounts must be created in-app (or via PLATFORM_BOOTSTRAP_PASSWORD
for the first platform admin only). Two-factor is never skipped for demos.
"""

from __future__ import annotations

# Kept empty so old imports fail closed rather than re-enable demo sync.
HOSTED_DEMO_USERNAMES = ()
HOSTED_DEMO_LOGINS = ()


def hosted_demo_password() -> str:
    return ""


def hosted_demo_enabled() -> bool:
    return False


def sync_hosted_demo_passwords() -> None:
    return
