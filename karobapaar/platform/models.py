"""Tech-team records: API tokens and the platform audit log."""

import hashlib

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from school.tenancy import AppendOnlyMixin, AppendOnlyQuerySet


class PlatformAuditQuerySet(AppendOnlyQuerySet):
    pass


class PlatformAuditManager(models.Manager):
    def get_queryset(self):
        return PlatformAuditQuerySet(self.model, using=self._db)


class PlatformAuditEvent(AppendOnlyMixin, models.Model):
    """Who changed a school or a user, from the panel, the API, or the server. Rows are never edited."""

    class Source(models.TextChoices):
        PANEL = "panel", "Panel"
        API = "api", "API"
        SERVER = "server", "Server command"

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        on_delete=models.PROTECT,
        related_name="platform_audit_events",
    )
    action = models.CharField(max_length=64)
    school = models.ForeignKey(
        "school.School",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="platform_audit_events",
    )
    source = models.CharField(max_length=16, choices=Source.choices)
    # The token id at the time. Not a foreign key, so revoking a token keeps the row.
    token_id = models.PositiveBigIntegerField(null=True, blank=True)
    payload = models.JSONField(default=dict, blank=True)
    at = models.DateTimeField(auto_now_add=True)

    objects = PlatformAuditManager()

    class Meta:
        ordering = ["-at", "-pk"]
        indexes = [models.Index(fields=["school", "at"])]

    def __str__(self):
        return f"{self.action} via {self.source}"


class ApiToken(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="api_tokens",
    )
    name = models.CharField(max_length=80)
    token_hash = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.name

    @staticmethod
    def hash_raw(raw):
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @property
    def is_usable(self):
        from django.utils import timezone

        if self.revoked_at is not None:
            return False
        return self.expires_at > timezone.now()


def refuse_audit_change():
    raise ValidationError("Platform audit rows cannot be changed.")
