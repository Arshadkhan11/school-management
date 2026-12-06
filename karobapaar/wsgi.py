"""
WSGI config for karobapaar project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/howto/deployment/wsgi/
"""

import logging
import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "karobapaar.settings")

application = get_wsgi_application()


def _hosted() -> bool:
    return bool(
        os.environ.get("VERCEL")
        or os.environ.get("VERCEL_ENV")
        or os.environ.get("VERCEL_URL")
        or os.environ.get("AWS_LAMBDA_FUNCTION_NAME")
    )


# Cursor/Vercel publish DBs start empty. Apply migrations once per cold start so
# / and login do not hit missing-table errors. Failures are logged, never raised,
# so a migrate blip cannot take down the health check.
if _hosted() and os.environ.get("KAROBAPAAR_SKIP_HOSTED_MIGRATE") != "1":
    try:
        from django.core.management import call_command

        call_command("migrate", "--noinput", verbosity=0)
    except Exception:  # noqa: BLE001
        logging.getLogger("karobapaar.request").exception("hosted_migrate_failed")
