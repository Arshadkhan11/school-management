from django.contrib import admin
from django.core.exceptions import PermissionDenied

from .models import ApiToken, PlatformAuditEvent


def _platform(request):
    user = request.user
    return bool(user.is_active and user.is_staff and getattr(user, "is_platform_user", False))


@admin.register(PlatformAuditEvent)
class PlatformAuditEventAdmin(admin.ModelAdmin):
    list_display = ("at", "actor", "action", "school", "source", "token_id")
    readonly_fields = ("actor", "action", "school", "source", "token_id", "payload", "at")

    def has_module_permission(self, request):
        return _platform(request)

    def has_view_permission(self, request, obj=None):
        return _platform(request)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        raise PermissionDenied("Platform audit rows cannot be changed.")

    def delete_model(self, request, obj):
        raise PermissionDenied("Platform audit rows cannot be deleted.")


@admin.register(ApiToken)
class ApiTokenAdmin(admin.ModelAdmin):
    list_display = ("name", "user", "expires_at", "revoked_at")
    readonly_fields = ("token_hash", "created_at", "last_used_at")

    def has_module_permission(self, request):
        return _platform(request)

    def has_view_permission(self, request, obj=None):
        return _platform(request)
