from django.apps import AppConfig


class SchoolConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "school"
    # The product is Ednext365. This package name is internal.
    verbose_name = "School"

    def ready(self):
        from axes.signals import user_locked_out

        from . import signals

        user_locked_out.connect(signals.on_user_locked_out, dispatch_uid="school.lockout")
