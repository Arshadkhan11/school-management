from dataclasses import dataclass

from django.conf import settings
from django.urls import reverse

from .models import User


def _show_dev_tools(user):
    """Sandbox and styleguide: DEBUG, or platform staff. Not for ordinary school roles."""
    if getattr(user, "is_platform_user", False):
        return True
    return bool(getattr(settings, "DEBUG", False))


@dataclass(frozen=True)
class NavItem:
    label: str
    url_name: str
    icon: str
    short: str = ""

    @property
    def short_label(self):
        return self.short or self.label


ACTIVE_GROUPS = {
    "home": {"home"},
    "students": {
        "students",
        "student_create",
        "student_edit",
        "student_attendance",
        "student_archive",
        "student_restore",
    },
    "parents": {
        "parents",
        "parent_create",
        "parent_edit",
        "parent_archive",
        "parent_restore",
    },
    "teachers": {
        "teachers",
        "teacher_create",
        "teacher_edit",
        "teacher_archive",
        "teacher_restore",
    },
    "sections": {
        "sections",
        "section_create",
        "section_edit",
        "section_archive",
        "section_restore",
    },
    "my_classes": {"my_classes", "my_class"},
    "attendance": {
        "attendance",
        "attendance_section",
        "attendance_section_day",
        "attendance_register",
        "attendance_corrections",
        "attendance_report",
        "attendance_report_picker",
        "attendance_report_csv",
        "absences",
    },
    "attendance_corrections": {"attendance_corrections"},
    "attendance_report_picker": {
        "attendance_report_picker",
        "attendance_report",
        "attendance_report_csv",
    },
    "school_calendar": {"school_calendar", "school_calendar_edit"},
    "results": {
        "results",
        "marks_teacher",
        "marks_review",
        "marks_admin",
        "marks_parent",
        "marks_office",
        "marks_office_csv",
        "marks_grid",
        "marks_sheet",
        "marks_report_card",
        "report_card_review",
        "marks_co_scholastic",
    },
    "timetable": {
        "timetable",
        "timetable_periods",
        "timetable_subjects",
        "timetable_subject_edit",
        "timetable_lesson",
        "timetable_section",
        "timetable_review",
        "timetable_mine",
        "timetable_child",
        "timetable_office",
        "timetable_print_class",
        "timetable_print_teacher",
    },
    "substitutions": {"substitutions"},
    "ask_ai": {"ask_ai"},
    "reports": {"reports", "attendance_report_picker", "attendance_report", "attendance_report_csv"},
    "settings": {"settings", "consent_history", "consent_office", "consent_office_csv", "privacy_notice"},
    "consent_office": {"consent_office", "consent_office_csv"},
    "styleguide": {"styleguide"},
    "workflow_sandbox": {"workflow_sandbox", "workflow_item"},
    "school_users": {
        "school_users",
        "school_user_reset",
        "school_user_deactivate",
        "school_user_reactivate",
        "user_create",
        "username_suggest",
        "bulk_import",
        "bulk_template",
        "bulk_upload",
        "bulk_preview",
        "bulk_confirm",
        "bulk_credentials",
        "bulk_credentials_download",
    },
    "announcements": {
        "announcements",
        "announcement_create",
        "announcement_detail",
        "announcement_withdraw",
        "announcement_publish",
        "announcement_attachment",
    },
    "leave": {
        "leave",
        "leave_apply_student",
        "leave_apply_teacher",
        "leave_detail",
    },
    "notifications": {
        "notifications",
        "notification_bell",
        "notification_preferences",
        "notification_mark_read",
        "notification_mark_all_read",
        "notification_open",
    },
    "platform_schools": {
        "platform_schools",
        "platform_school",
        "platform_school_create",
        "platform_school_edit",
        "platform_school_pay",
        "platform_user_create",
    },
    "platform_tokens": {"platform_tokens"},
    "platform_audit": {"platform_audit"},
}

ADMIN = (
    NavItem("Dashboard", "home", "layout-dashboard", "Home"),
    NavItem("Users", "school_users", "user-round", "Users"),
    NavItem("Students", "students", "users"),
    NavItem("Parents", "parents", "user-round"),
    NavItem("Teachers", "teachers", "graduation-cap"),
    NavItem("Sections", "sections", "layers"),
    NavItem("Attendance", "attendance", "clipboard-check"),
    NavItem("Corrections", "attendance_corrections", "circle-check", "Inbox"),
    NavItem("Reports", "attendance_report_picker", "chart-column", "Reports"),
    NavItem("Calendar", "school_calendar", "calendar-days", "Calendar"),
    NavItem("Announcements", "announcements", "megaphone", "News"),
    NavItem("Leave", "leave", "calendar-off", "Leave"),
    NavItem("Consent", "consent_office", "clipboard-check", "Consent"),
    NavItem("Results", "results", "circle-check"),
    NavItem("Timetable", "timetable", "calendar-days"),
    NavItem("Substitutions", "substitutions", "arrow-left-right"),
    NavItem("Settings", "settings", "settings"),
)

ADMIN_DEBUG = (
    NavItem("Workflow sandbox", "workflow_sandbox", "workflow", "Workflow"),
    NavItem("Styleguide", "styleguide", "swatch-book"),
)

TEACHER = (
    NavItem("Dashboard", "home", "layout-dashboard", "Home"),
    NavItem("Ask AI", "ask_ai", "message-circle", "Ask AI"),
    NavItem("My classes", "my_classes", "users", "Classes"),
    NavItem("Attendance", "attendance", "clipboard-check"),
    NavItem("Announcements", "announcements", "megaphone", "News"),
    NavItem("Leave", "leave", "calendar-off", "Leave"),
    NavItem("Reports", "attendance_report_picker", "chart-column", "Reports"),
    NavItem("Results", "results", "circle-check"),
    NavItem("Timetable", "timetable", "calendar-days"),
    NavItem("Substitutions", "substitutions", "arrow-left-right"),
    NavItem("Settings", "settings", "settings"),
)

COORDINATOR = (
    NavItem("Dashboard", "home", "layout-dashboard", "Home"),
    NavItem("Attendance", "attendance", "clipboard-check"),
    NavItem("Corrections", "attendance_corrections", "circle-check", "Inbox"),
    NavItem("Announcements", "announcements", "megaphone", "News"),
    NavItem("Leave", "leave", "calendar-off", "Leave"),
    NavItem("Consent", "consent_office", "clipboard-check", "Consent"),
    NavItem("Reports", "attendance_report_picker", "chart-column", "Reports"),
    NavItem("Results", "results", "circle-check"),
    NavItem("Timetable", "timetable", "calendar-days"),
    NavItem("Substitutions", "substitutions", "arrow-left-right"),
    NavItem("Settings", "settings", "settings"),
)

PARENT = (
    NavItem("Home", "home", "layout-dashboard", "Home"),
    NavItem("Attendance", "attendance", "clipboard-check"),
    NavItem("Announcements", "announcements", "megaphone", "News"),
    NavItem("Leave", "leave", "calendar-off", "Leave"),
    NavItem("Results", "results", "circle-check"),
    NavItem("Timetable", "timetable", "calendar-days"),
    NavItem("Settings", "settings", "settings"),
)

MANAGEMENT = (
    NavItem("Home", "home", "layout-dashboard", "Home"),
    NavItem("Attendance", "attendance", "clipboard-check"),
    NavItem("Announcements", "announcements", "megaphone", "News"),
    NavItem("Reports", "attendance_report_picker", "chart-column", "Reports"),
    NavItem("Results", "results", "circle-check"),
    NavItem("Timetable", "timetable", "calendar-days"),
    NavItem("Settings", "settings", "settings"),
)

PLATFORM = (
    NavItem("Schools", "platform_schools", "school", "Schools"),
    NavItem("API tokens", "platform_tokens", "settings", "Tokens"),
    NavItem("Audit", "platform_audit", "clipboard-check", "Audit"),
)

# Long side menus are split into short, named groups. Short menus stay as one list.
GROUPS = (
    ("", ("home", "ask_ai")),
    ("People", ("my_classes", "students", "parents", "teachers", "school_users")),
    ("Classes", ("sections", "timetable", "substitutions", "school_calendar")),
    ("Attendance", ("attendance", "attendance_corrections", "leave", "attendance_report_picker")),
    ("Results and notices", ("results", "announcements", "consent_office")),
    ("Setup", ("settings", "workflow_sandbox", "styleguide")),
)
GROUPED_FROM = 10

CATALOG = {
    User.Role.ADMIN: ADMIN,
    User.Role.COORDINATOR: COORDINATOR,
    User.Role.TEACHER: TEACHER,
    User.Role.PARENT: PARENT,
    User.Role.MANAGEMENT: MANAGEMENT,
    User.Role.PLATFORM_SUPERUSER: PLATFORM,
    User.Role.PLATFORM_SUPPORT: PLATFORM,
}

BOTTOM = {
    User.Role.ADMIN: ("home", "attendance", "timetable", "students"),
    User.Role.COORDINATOR: ("home", "attendance", "attendance_corrections", "results"),
    User.Role.TEACHER: ("home", "timetable", "attendance", "my_classes"),
    User.Role.PARENT: ("home", "attendance", "results", "timetable"),
    User.Role.MANAGEMENT: ("home", "attendance", "results", "timetable"),
    User.Role.PLATFORM_SUPERUSER: ("platform_schools", "platform_tokens", "platform_audit"),
    User.Role.PLATFORM_SUPPORT: ("platform_schools", "platform_tokens", "platform_audit"),
}

MORE = {
    User.Role.ADMIN: (
        "attendance_corrections",
        "school_users",
        "teachers",
        "parents",
        "sections",
        "attendance_report_picker",
        "school_calendar",
        "announcements",
        "leave",
        "consent_office",
        "results",
        "substitutions",
        "settings",
    ),
    User.Role.COORDINATOR: (
        "announcements",
        "leave",
        "consent_office",
        "attendance_report_picker",
        "timetable",
        "substitutions",
        "settings",
    ),
    User.Role.TEACHER: (
        "ask_ai",
        "announcements",
        "leave",
        "attendance_report_picker",
        "results",
        "substitutions",
        "settings",
    ),
    User.Role.PARENT: ("announcements", "leave", "settings"),
    User.Role.MANAGEMENT: ("announcements", "attendance_report_picker", "settings"),
    User.Role.PLATFORM_SUPERUSER: (),
    User.Role.PLATFORM_SUPPORT: (),
}


def pending_corrections_badge(user):
    """Pending correction count for admin and coordinator nav badges."""
    if not user.is_authenticated or user.school_id is None:
        return 0
    if user.role not in (User.Role.ADMIN, User.Role.COORDINATOR):
        return 0
    from .attendance import pending_corrections

    return pending_corrections(user.school).count()


def _grouped(items):
    """Items in group order; the first of each group carries the heading."""
    if len(items) < GROUPED_FROM:
        return items
    by_name = {item["url_name"]: item for item in items}
    ordered = []
    for heading, names in GROUPS:
        found = [by_name.pop(name) for name in names if name in by_name]
        if found and heading:
            found[0]["heading"] = heading
        ordered.extend(found)
    return ordered + list(by_name.values())


def navigation_for(user, request):
    catalog = list(CATALOG.get(user.role, ()))
    if user.role == User.Role.TEACHER:
        from .ai import ai_on_for

        if not ai_on_for(user):
            catalog = [item for item in catalog if item.url_name != "ask_ai"]
    # Sandbox / styleguide: platform always; school admin only while DEBUG is on.
    if user.is_platform_user or (user.role == User.Role.ADMIN and _show_dev_tools(user)):
        catalog.extend(ADMIN_DEBUG)
    current = ""
    if request.resolver_match is not None:
        current = request.resolver_match.url_name or ""
    badge_count = pending_corrections_badge(user)

    def build(item):
        badge = badge_count if item.url_name == "attendance_corrections" and badge_count else 0
        return {
            "label": item.label,
            "short": item.short_label,
            "icon": item.icon,
            "url": reverse(item.url_name),
            "url_name": item.url_name,
            "active": current in ACTIVE_GROUPS.get(item.url_name, {item.url_name}),
            "badge": badge,
        }

    items = [build(item) for item in catalog]
    by_name = {item["url_name"]: item for item in items}
    bottom = [by_name[name] for name in BOTTOM.get(user.role, ()) if name in by_name]
    more_names = list(MORE.get(user.role, ()))
    if user.is_platform_user or (user.role == User.Role.ADMIN and _show_dev_tools(user)):
        more_names.extend(["workflow_sandbox", "styleguide"])
    more = [by_name[name] for name in more_names if name in by_name]
    return _grouped(items), bottom, more
