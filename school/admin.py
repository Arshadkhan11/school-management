from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin

from .models import ConsentRecord, School, SecurityEvent, User


class PlatformOnly(admin.ModelAdmin):
    def has_module_permission(self, request):
        return _platform(request)

    def has_view_permission(self, request, obj=None):
        return _platform(request)


def _platform(request):
    user = request.user
    return bool(user.is_active and user.is_staff and getattr(user, "is_platform_user", False))


@admin.register(School)
class SchoolAdmin(PlatformOnly):
    list_display = ("name", "slug", "status", "paid_until")
    search_fields = ("name", "slug")


@admin.register(User)
class UserAdmin(DjangoUserAdmin):
    list_display = ("username", "login_id", "role", "school", "is_active")
    ordering = ("login_id",)
    fieldsets = (
        (None, {"fields": ("login_id", "username", "password")}),
        ("School", {"fields": ("full_name", "role", "school", "email", "phone", "must_change_password", "can_record_payment")}),
        ("Access", {"fields": ("is_active", "is_staff", "is_superuser")}),
    )
    add_fieldsets = fieldsets

    def has_module_permission(self, request):
        return _platform(request)

    def has_view_permission(self, request, obj=None):
        return _platform(request)


@admin.register(SecurityEvent)
class SecurityEventAdmin(PlatformOnly):
    list_display = ("at", "school", "username", "action", "ip_address")
    readonly_fields = ("school", "actor", "username", "action", "ip_address", "note", "at")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        return SecurityEvent.unscoped.all()


@admin.register(ConsentRecord)
class ConsentRecordAdmin(PlatformOnly):
    """Append-only: view in admin only — no add/change/delete."""

    list_display = ("at", "school", "parent", "student", "purpose", "decision")
    readonly_fields = (
        "school",
        "parent",
        "student",
        "notice",
        "purpose",
        "decision",
        "how_given",
        "source_ip_masked",
        "given_by_parent_guardian",
        "at",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        return ConsentRecord.unscoped.all()
