from django.urls import path
from drf_spectacular.views import SpectacularAPIView
from rest_framework.authentication import SessionAuthentication

from . import api, support_api, views

urlpatterns = [
    path("platform/schools/", views.school_list, name="platform_schools"),
    path("platform/schools/new/", views.school_create, name="platform_school_create"),
    path("platform/schools/<int:pk>/", views.school_detail, name="platform_school"),
    path("platform/schools/<int:pk>/edit/", views.school_edit, name="platform_school_edit"),
    path("platform/schools/<int:pk>/pay/", views.school_pay, name="platform_school_pay"),
    path("platform/schools/<int:pk>/suspend/", views.school_suspend, name="platform_school_suspend"),
    path("platform/schools/<int:pk>/reactivate/", views.school_reactivate, name="platform_school_reactivate"),
    path("platform/schools/<int:pk>/privacy-copy/", views.school_privacy_copy, name="platform_privacy_copy"),
    path("platform/schools/<int:pk>/data-export/", views.school_data_export, name="platform_data_export"),
    path("platform/schools/<int:pk>/child-delete/", views.school_child_delete_hold, name="platform_child_delete"),
    path("platform/schools/<int:pk>/school-delete/", views.school_delete_hold, name="platform_school_delete"),
    path("platform/exports/<str:token>/", views.export_download, name="platform_export_download"),
    path("platform/schools/<int:pk>/users/new/", views.user_create, name="platform_user_create"),
    path("platform/users/<int:pk>/reset/", views.user_reset, name="platform_user_reset"),
    path("platform/users/<int:pk>/deactivate/", views.user_active, {"active": False}, name="platform_user_deactivate"),
    path("platform/users/<int:pk>/reactivate/", views.user_active, {"active": True}, name="platform_user_reactivate"),
    path("platform/users/<int:pk>/otp-reset/", views.user_otp_reset, name="platform_otp_reset"),
    path("platform/tokens/", views.tokens, name="platform_tokens"),
    path("platform/audit/", views.audit_list, name="platform_audit"),
    path("platform/otp/", views.otp_verify, name="platform_otp"),
    path("platform/otp/enroll/", views.otp_enroll, name="platform_otp_enroll"),
    path("api/platform/v1/schools/", api.SchoolListCreate.as_view(), name="api_schools"),
    path("api/platform/v1/schools/<int:pk>/", api.SchoolDetail.as_view(), name="api_school"),
    path("api/platform/v1/schools/<int:pk>/suspend/", api.SchoolAction.as_view(action_name="suspend"), name="api_suspend"),
    path("api/platform/v1/schools/<int:pk>/reactivate/", api.SchoolAction.as_view(action_name="reactivate"), name="api_reactivate"),
    path("api/platform/v1/schools/<int:pk>/mark-paid/", api.MarkPaid.as_view(), name="api_mark_paid"),
    path("api/platform/v1/schools/<int:pk>/payments/", api.PaymentList.as_view(), name="api_payments"),
    path("api/platform/v1/schools/<int:pk>/users/", api.SchoolUsers.as_view(), name="api_school_users"),
    path("api/platform/v1/users/<int:pk>/deactivate/", api.UserActive.as_view(active=False), name="api_deactivate"),
    path("api/platform/v1/users/<int:pk>/reactivate/", api.UserActive.as_view(active=True), name="api_reactivate"),
    path("api/platform/v1/users/<int:pk>/reset-password/", api.ResetPassword.as_view(), name="api_reset_password"),
    path("api/platform/v1/audit-events/", api.AuditList.as_view(), name="api_audit"),
    path(
        "api/platform/v1/schema/",
        SpectacularAPIView.as_view(
            authentication_classes=[*api._AUTH, SessionAuthentication],
            permission_classes=api._PERM,
        ),
        name="api_schema",
    ),
    # Read-only support lookups (tech team only). Always pass ?school=<slug>.
    path("api/support/v1/users/", support_api.UserLookup.as_view(), name="support_users"),
    path("api/support/v1/users/<int:pk>/", support_api.UserDetail.as_view(), name="support_user"),
    path("api/support/v1/sections/", support_api.SectionLookup.as_view(), name="support_sections"),
    path(
        "api/support/v1/sections/<int:pk>/",
        support_api.SectionLookup.as_view(),
        name="support_section",
    ),
    path(
        "api/support/v1/attendance/",
        support_api.AttendanceByDate.as_view(),
        name="support_attendance",
    ),
    path(
        "api/support/v1/timetable/",
        support_api.TimetableLookup.as_view(),
        name="support_timetable",
    ),
    path(
        "api/support/v1/workflow/<int:pk>/",
        support_api.WorkflowItemLookup.as_view(),
        name="support_workflow",
    ),
    path(
        "api/support/v1/audit-events/",
        support_api.AuditEventSearch.as_view(),
        name="support_audit",
    ),
    path(
        "api/support/v1/announcements/",
        support_api.AnnouncementLookup.as_view(),
        name="support_announcements",
    ),
    path(
        "api/support/v1/announcements/<int:pk>/",
        support_api.AnnouncementLookup.as_view(),
        name="support_announcement",
    ),
    path(
        "api/support/v1/leave/",
        support_api.LeaveLookup.as_view(),
        name="support_leave",
    ),
    path(
        "api/support/v1/leave/<int:pk>/",
        support_api.LeaveLookup.as_view(),
        name="support_leave_detail",
    ),
    path(
        "api/support/v1/notifications/deliveries/",
        support_api.NotificationDeliveryLookup.as_view(),
        name="support_notification_deliveries",
    ),
    path(
        "api/support/v1/consent/",
        support_api.ConsentStatusLookup.as_view(),
        name="support_consent_status",
    ),
]
