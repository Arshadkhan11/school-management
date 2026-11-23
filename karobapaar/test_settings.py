"""Throwaway settings for the test suite. Never used in production."""

import os

os.environ.setdefault("KAROBAPAAR_TESTING", "1")
os.environ.setdefault("DJANGO_DEBUG", "0")
os.environ.setdefault(
    "DJANGO_SECRET_KEY",
    "test-only-throwaway-key-not-for-any-real-deployment",
)
os.environ.setdefault("ALLOWED_HOSTS", "testserver,localhost,127.0.0.1,.localhost")
os.environ.setdefault("BASE_DOMAIN", "localhost")
os.environ.setdefault("SHOW_DEMO_LOGINS", "0")

from karobapaar.settings import *  # noqa: E402,F401,F403
