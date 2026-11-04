from django.urls import path
from drf_spectacular.views import SpectacularAPIView
from rest_framework.authentication import SessionAuthentication

from . import api, views

urlpatterns = [
    path("platform/schools/", views.school_list, name="platform_schools"),
    path("platform/schools/new/", views.school_create, name="platform_school_create"),
    path("platform/schools/<int:pk>/", views.school_detail, name="platform_school"),
    path("platform/schools/<int:pk>/edit/", views.school_edit, name="platform_school_edit"),
    path("platform/schools/<int:pk>/pay/", views.school_pay, name="platform_school_pay"),
    path("platform/schools/<int:pk>/suspend/", views.school_suspend, name="platform_school_suspend"),
    path("platform/schools/<int:pk>/reactivate/", views.school_reactivate, name="platform_school_reactivate"),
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
]
