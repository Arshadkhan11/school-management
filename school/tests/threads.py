"""Helper for tests that use real threads."""

from functools import wraps

from django.db import connections


def closes_connection(worker):
    """Close the thread's own database connection, or PostgreSQL cannot drop the test database."""

    @wraps(worker)
    def run(*args, **kwargs):
        try:
            return worker(*args, **kwargs)
        finally:
            connections.close_all()

    return run
