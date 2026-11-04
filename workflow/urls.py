from django.urls import path

from . import views

urlpatterns = [
    path("workflow/", views.sandbox, name="workflow_sandbox"),
    path("workflow/<int:pk>/", views.item_detail, name="workflow_item"),
]
