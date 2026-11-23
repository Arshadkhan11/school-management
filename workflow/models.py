from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.urls import reverse

from school.models import Section, User
from school.tenancy import TenantManager, TenantModel, TenantNotSet, UnscopedManager, current_school

from .rules import Kind

STATE_CHIPS = {
    "draft": ("later", "Draft"),
    "submitted": ("attention", "Submitted"),
    "returned": ("problem", "Returned"),
    "approved": ("info", "Approved"),
    "published": ("ready", "Published"),
}

VALUE_LABELS = {
    "title": "Title",
    "reason": "Reason",
    "revision": "Revision",
    "publish_at": "Release time",
    "edit_until": "Edit until",
    "due_at": "Due",
    "superseded_at": "Superseded at",
    "supersedes_id": "Corrects",
}


def chip_for_state(code):
    pair = STATE_CHIPS.get(code or "")
    if pair is None:
        return None
    tone, label = pair
    return {"tone": tone, "label": label}


class AuditImmutable(Exception):
    """Raised when code tries to change or remove an audit event."""


class AuditEventQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise AuditImmutable("Audit events cannot be changed.")

    def delete(self):
        raise AuditImmutable("Audit events cannot be deleted.")

    def bulk_update(self, objs, fields, batch_size=None):
        raise AuditImmutable("Audit events cannot be changed.")

    def bulk_create(self, objs, **kwargs):
        for obj in objs:
            if getattr(obj, "pk", None):
                raise AuditImmutable("Audit events cannot be changed.")
        return super().bulk_create(objs, **kwargs)


class AuditEventManager(TenantManager):
    queryset_class = AuditEventQuerySet

    def get_queryset(self):
        school = current_school()
        if school is None:
            raise TenantNotSet(
                "No school is set. Use tenant_context(school) or the unscoped manager."
            )
        return AuditEventQuerySet(self.model, using=self._db).filter(school=school)

    def bulk_create(self, objs, **kwargs):
        return self.get_queryset().bulk_create(objs, **kwargs)


class WorkItem(TenantModel):
    # Defined in rules.py so a new kind is added in that one file.
    Kind = Kind

    class State(models.TextChoices):
        DRAFT = "draft", "Draft"
        SUBMITTED = "submitted", "Submitted"
        RETURNED = "returned", "Returned"
        APPROVED = "approved", "Approved"
        PUBLISHED = "published", "Published"

    kind = models.CharField(max_length=20, choices=Kind.choices)
    title = models.CharField(max_length=200)
    section = models.ForeignKey(
        Section,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="work_items",
    )
    state = models.CharField(max_length=20, choices=State.choices, default=State.DRAFT)
    revision = models.PositiveIntegerField(default=1)
    # Incremented on every action. SQLite ignores SELECT FOR UPDATE, so this
    # compare-and-set is what stops two overlapping actions both committing.
    lock_version = models.PositiveIntegerField(default=0)
    supersedes = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="corrections",
    )
    reason = models.TextField(blank=True)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="work_items_created")
    submitted_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="work_items_submitted",
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="work_items_approved",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    published_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="work_items_published",
    )
    published_at = models.DateTimeField(null=True, blank=True)
    publish_at = models.DateTimeField(null=True, blank=True)
    edit_until = models.DateTimeField(null=True, blank=True)
    due_at = models.DateTimeField(null=True, blank=True)
    # Set when a correction is published. The row stays. This is not a state.
    superseded_at = models.DateTimeField(null=True, blank=True)
    # Later phases point this at the attendance row, timetable, or marks batch.
    content_type = models.ForeignKey(ContentType, null=True, blank=True, on_delete=models.SET_NULL)
    object_id = models.PositiveBigIntegerField(null=True, blank=True)
    content_object = GenericForeignKey("content_type", "object_id")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["school", "state", "publish_at"], name="workflow_due_publish"),
        ]

    def check_same_school(self):
        from school.models import _same

        _same(self.school_id, self.section, "The section")
        _same(self.school_id, self.created_by, "The author")
        _same(self.school_id, self.submitted_by, "The person who submitted it")
        _same(self.school_id, self.approved_by, "The person who approved it")
        _same(self.school_id, self.published_by, "The person who published it")
        _same(self.school_id, self.supersedes, "The item this corrects")

    def __str__(self):
        return self.title

    def get_absolute_url(self):
        return reverse("workflow_item", args=[self.pk])

    @property
    def is_live(self):
        return self.state == self.State.PUBLISHED and self.superseded_at is None

    @property
    def chip(self):
        if self.superseded_at is not None:
            return {"tone": "later", "label": "Superseded"}
        return chip_for_state(self.state)


class AuditEvent(TenantModel):
    class Action(models.TextChoices):
        CREATE = "create", "Created"
        SUBMIT = "submit", "Submitted"
        EDIT = "edit", "Edited"
        RETURN = "return", "Returned to the author"
        APPROVE = "approve", "Approved"
        PUBLISH = "publish", "Published"
        SCHEDULE = "schedule", "Release time set"
        CORRECTION = "correction", "Correction requested"
        SUPERSEDED = "superseded", "Superseded"

    item = models.ForeignKey(WorkItem, on_delete=models.PROTECT, related_name="events")
    actor = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="audit_events",
    )
    action = models.CharField(max_length=20, choices=Action.choices)
    state_before = models.CharField(max_length=20, blank=True)
    state_after = models.CharField(max_length=20, blank=True)
    note = models.TextField(blank=True)
    old_value = models.JSONField(null=True, blank=True)
    new_value = models.JSONField(null=True, blank=True)
    at = models.DateTimeField(auto_now_add=True)

    objects = AuditEventManager()
    unscoped = UnscopedManager.from_queryset(AuditEventQuerySet)()

    class Meta:
        ordering = ["at", "pk"]
        indexes = [models.Index(fields=["school", "at"])]

    def __str__(self):
        return f"{self.get_action_display()} on {self.item_id}"

    def check_same_school(self):
        from school.models import _same

        _same(self.school_id, self.item, "The work item")
        _same(self.school_id, self.actor, "The actor")

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise AuditImmutable("Audit events cannot be changed.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AuditImmutable("Audit events cannot be deleted.")

    @property
    def before_chip(self):
        return chip_for_state(self.state_before)

    @property
    def after_chip(self):
        return chip_for_state(self.state_after)

    @property
    def change_summary(self):
        old = self.old_value or {}
        new = self.new_value or {}
        parts = []
        seen = []
        for key in list(old) + list(new):
            if key in seen or key == "state":
                continue
            seen.append(key)
            before = old.get(key)
            after = new.get(key)
            if before == after or (before in (None, "") and after in (None, "")):
                continue
            label = VALUE_LABELS.get(key, key)
            parts.append(f"{label}: {_show(before)} → {_show(after)}")
        if self.note and not parts:
            return self.note
        if self.note:
            return f"{self.note} {' '.join(parts)}"
        return " ".join(parts)


def _show(value):
    if value in (None, ""):
        return "—"
    return str(value)
