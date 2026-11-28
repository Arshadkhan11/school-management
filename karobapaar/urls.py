from django.contrib import admin
from django.urls import include, path

from school.views.health import health, metrics_view

urlpatterns = [
    path("health", health, name="health"),
    path("internal/metrics/", metrics_view, name="internal_metrics"),
    path("", include("school.urls")),
    path("", include("workflow.urls")),
    path("", include("karobapaar.platform.urls")),
    path("admin/", admin.site.urls),
]

handler403 = "school.views.forbidden_page"
handler404 = "school.views.not_found_page"
handler500 = "school.views.server_error_page"
