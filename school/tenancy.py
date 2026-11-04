"""Current school for this request or command.

`Model.objects` only sees that school. With no school set it raises, so a
forgotten filter cannot leak every school. Platform code uses `unscoped`.
"""

from contextlib import contextmanager
from contextvars import ContextVar

from django.core.exceptions import ValidationError
from django.db import models

_current_school = ContextVar("current_school", default=None)


class TenantNotSet(RuntimeError):
    """A school-owned query ran without tenant_context or a request host."""


class TenantMismatch(ValidationError):
    """A record points at a school other than the one in context."""


def current_school():
    return _current_school.get()


@contextmanager
def tenant_context(school):
    token = _current_school.set(school)
    try:
        yield school
    finally:
        _current_school.reset(token)


class TenantQuerySet(models.QuerySet):
    pass


class TenantManager(models.Manager):
    """Default manager. Refuses to run when no school is in context."""

    queryset_class = TenantQuerySet

    def get_queryset(self):
        school = current_school()
        if school is None:
            raise TenantNotSet(
                "No school is set. Use tenant_context(school) or the unscoped manager."
            )
        return self.queryset_class(self.model, using=self._db).filter(school=school)


class UnscopedManager(models.Manager):
    """Every school. For the tech team, seed, and tests that build two schools."""


class TenantModel(models.Model):
    """School-owned row. The school foreign key is required."""

    school = models.ForeignKey(
        "school.School",
        on_delete=models.PROTECT,
        related_name="%(class)s_set",
    )

    objects = TenantManager()
    unscoped = UnscopedManager()

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if self.school_id is None:
            school = current_school()
            if school is None:
                raise TenantNotSet("Set a school before saving this record.")
            self.school = school
        school = current_school()
        # Inside a request, a row cannot be written for a different school.
        if school is not None and self.school_id != school.id:
            raise TenantMismatch("This record belongs to a different school.")
        self.check_same_school()
        super().save(*args, **kwargs)

    def check_same_school(self):
        """Subclasses reject links that point at another school."""


class AppendOnlyQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError("These rows cannot be changed.")

    def delete(self):
        raise ValidationError("These rows cannot be deleted.")

    def bulk_update(self, objs, fields, batch_size=None):
        raise ValidationError("These rows cannot be changed.")


class AppendOnlyMixin:
    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValidationError("These rows cannot be changed.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("These rows cannot be deleted.")
