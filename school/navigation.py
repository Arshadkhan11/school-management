from dataclasses import dataclass

from django.urls import reverse

from .models import User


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
    "students": {"students", "student_create", "student_edit", "student_delete"},
    "parents": {"parents", "parent_create", "parent_edit", "parent_delete"},
    "teachers": {"teachers", "teacher_create", "teacher_edit", "teacher_delete"},
    "sections": {"sections", "section_create", "section_edit", "section_delete"},
    "my_classes": {"my_classes", "my_class"},
    "attendance": {
        "attendance",
        "attendance_section",
        "attendance_section_day",
        "attendance_register",
        "attendance_corrections",
    },
    "attendance_corrections": {"attendance_corrections"},
    "results": {"results"},
    "timetable": {"timetable"},
    "substitutions": {"substitutions"},
    "reports": {"reports"},
    "settings": {"settings"},
    "styleguide": {"styleguide"},
    "workflow_sandbox": {"workflow_sandbox", "workflow_item"},
    "school_users": {"school_users", "school_user_reset", "school_user_deactivate", "school_user_reactivate"},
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
    NavItem("Results", "results", "circle-check"),
    NavItem("Timetable", "timetable", "calendar-days"),
    NavItem("Substitutions", "substitutions", "arrow-left-right"),
    NavItem("Reports", "reports", "chart-column"),
    NavItem("Workflow sandbox", "workflow_sandbox", "workflow", "Workflow"),
    NavItem("Settings", "settings", "settings"),
    NavItem("Styleguide", "styleguide", "swatch-book"),
)

TEACHER = (
    NavItem("Dashboard", "home", "layout-dashboard", "Home"),
    NavItem("My classes", "my_classes", "users", "Classes"),
    NavItem("Attendance", "attendance", "clipboard-check"),
    NavItem("Timetable", "timetable", "calendar-days"),
    NavItem("Substitutions", "substitutions", "arrow-left-right"),
    NavItem("Workflow sandbox", "workflow_sandbox", "workflow", "Workflow"),
    NavItem("Settings", "settings", "settings"),
)

COORDINATOR = (
    NavItem("Dashboard", "home", "layout-dashboard", "Home"),
    NavItem("Attendance", "attendance", "clipboard-check"),
    NavItem("Corrections", "attendance_corrections", "circle-check", "Inbox"),
    NavItem("Workflow sandbox", "workflow_sandbox", "workflow", "Workflow"),
    NavItem("Settings", "settings", "settings"),
)

PARENT = (
    NavItem("Home", "home", "layout-dashboard", "Home"),
    NavItem("Attendance", "attendance", "clipboard-check"),
    NavItem("Results", "results", "circle-check"),
    NavItem("Timetable", "timetable", "calendar-days"),
    NavItem("Settings", "settings", "settings"),
)

MANAGEMENT = (
    NavItem("Home", "home", "layout-dashboard", "Home"),
    NavItem("Settings", "settings", "settings"),
)

PLATFORM = (
    NavItem("Schools", "platform_schools", "school", "Schools"),
    NavItem("API tokens", "platform_tokens", "settings", "Tokens"),
    NavItem("Audit", "platform_audit", "clipboard-check", "Audit"),
)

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
    User.Role.ADMIN: ("home", "students", "school_users"),
    User.Role.COORDINATOR: ("home", "attendance", "attendance_corrections", "settings"),
    User.Role.TEACHER: ("home", "my_classes", "attendance", "timetable"),
    User.Role.PARENT: ("home", "attendance", "results", "timetable"),
    User.Role.MANAGEMENT: ("home", "settings"),
    User.Role.PLATFORM_SUPERUSER: ("platform_schools", "platform_tokens", "platform_audit"),
    User.Role.PLATFORM_SUPPORT: ("platform_schools", "platform_tokens", "platform_audit"),
}

MORE = {
    User.Role.ADMIN: (
        "teachers",
        "parents",
        "sections",
        "attendance",
        "results",
        "timetable",
        "substitutions",
        "reports",
        "workflow_sandbox",
        "settings",
        "styleguide",
    ),
    User.Role.COORDINATOR: ("workflow_sandbox",),
    User.Role.TEACHER: ("substitutions", "workflow_sandbox", "settings"),
    User.Role.PARENT: ("settings",),
    User.Role.MANAGEMENT: ("settings",),
    User.Role.PLATFORM_SUPERUSER: (),
    User.Role.PLATFORM_SUPPORT: (),
}


def navigation_for(user, request):
    catalog = CATALOG.get(user.role, ())
    current = ""
    if request.resolver_match is not None:
        current = request.resolver_match.url_name or ""

    def build(item):
        return {
            "label": item.label,
            "short": item.short_label,
            "icon": item.icon,
            "url": reverse(item.url_name),
            "url_name": item.url_name,
            "active": current in ACTIVE_GROUPS.get(item.url_name, {item.url_name}),
        }

    items = [build(item) for item in catalog]
    by_name = {item["url_name"]: item for item in items}
    bottom = [by_name[name] for name in BOTTOM.get(user.role, ()) if name in by_name]
    more = [by_name[name] for name in MORE.get(user.role, ()) if name in by_name]
    return items, bottom, more
