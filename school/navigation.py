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
    "attendance": {"attendance", "attendance_section"},
    "results": {"results"},
    "timetable": {"timetable"},
    "substitutions": {"substitutions"},
    "reports": {"reports"},
    "settings": {"settings"},
    "styleguide": {"styleguide"},
    "workflow_sandbox": {"workflow_sandbox", "workflow_item"},
}

ADMIN = (
    NavItem("Dashboard", "home", "layout-dashboard", "Home"),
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

CATALOG = {
    User.Role.ADMIN: ADMIN,
    User.Role.COORDINATOR: COORDINATOR,
    User.Role.TEACHER: TEACHER,
    User.Role.PARENT: PARENT,
}

BOTTOM = {
    User.Role.ADMIN: ("home", "students", "teachers"),
    User.Role.COORDINATOR: ("home", "workflow_sandbox", "settings"),
    User.Role.TEACHER: ("home", "my_classes", "attendance", "timetable"),
    User.Role.PARENT: ("home", "attendance", "results", "timetable"),
}

MORE = {
    User.Role.ADMIN: (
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
    User.Role.COORDINATOR: (),
    User.Role.TEACHER: ("substitutions", "workflow_sandbox", "settings"),
    User.Role.PARENT: ("settings",),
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
