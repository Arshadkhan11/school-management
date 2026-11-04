from django.contrib import admin
from django.core.exceptions import PermissionDenied

from .models import AuditEvent


@admin.register(AuditEvent)
class AuditEventAdmin(admin.ModelAdmin):
    """Read-only. Events are written by the workflow service and never edited."""

    list_display = ("at", "item", "actor", "action", "state_before", "state_after")
    fields = (
        "item",
        "actor",
        "action",
        "state_before",
        "state_after",
        "note",
        "old_value",
        "new_value",
        "at",
    )
    readonly_fields = fields

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_view_permission(self, request, obj=None):
        user = request.user
        return bool(
            user
            and user.is_active
            and user.is_staff
            and getattr(user, "is_platform_user", False)
        )

    def get_queryset(self, request):
        return AuditEvent.unscoped.all()

    def save_model(self, request, obj, form, change):
        raise PermissionDenied("Audit events cannot be changed.")

    def delete_model(self, request, obj):
        raise PermissionDenied("Audit events cannot be deleted.")

    def delete_queryset(self, request, queryset):
        raise PermissionDenied("Audit events cannot be deleted.")
