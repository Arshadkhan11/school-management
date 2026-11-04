from django.urls import include, path

urlpatterns = [
    path("", include("school.urls")),
    path("", include("workflow.urls")),
]

handler403 = "school.views.forbidden_page"
handler404 = "school.views.not_found_page"
