from django.apps import AppConfig


class SchoolConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "school"
    # Provisional name. The product is KaroBapaar; rename this package when the app name is settled.
    verbose_name = "School"
