"""
WSGI config for karobapaar project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/howto/deployment/wsgi/
"""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "karobapaar.settings")

# Do not migrate (or touch Postgres) at import time. On Cursor/Vercel a slow or
# unreachable DATABASE_URL hangs cold start and surfaces as FUNCTION_INVOCATION_FAILED.
application = get_wsgi_application()
