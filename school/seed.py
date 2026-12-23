"""Two sample schools and the tech-team logins.

Passwords are generated at run time, hashed, and printed once to the terminal.
Nothing secret is written to files or stored in plain text.
"""

from datetime import timedelta

from django.apps import apps
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import connection, transaction
from django.utils import timezone
from django_otp.oath import TOTP
from django_otp.plugins.otp_static.models import StaticDevice, StaticToken
from django_otp.plugins.otp_totp.models import TOTPDevice

from .accounts import apply_temporary_password
from .demo import SECOND_PARENT_EMAIL
from .calendar import seed_holidays
from .models import CalendarEntry, ParentLink, School, SchoolSettings, Section, Student, Teacher, User
from .tenancy import tenant_context

TEACHERS = (
    ("Ananya Iyer", "ananya.iyer@sampleschool.edu.in", "T-101", "9000000101", "6", "A", "T184220"),
    ("Rohan Mehta", "rohan.mehta@sampleschool.edu.in", "T-102", "9000000102", "6", "B", "T902114"),
    ("Farah Khan", "farah.khan@sampleschool.edu.in", "T-103", "9000000103", "7", "A", "T330918"),
    ("Joseph D'Souza", "joseph.dsouza@sampleschool.edu.in", "T-104", "9000000104", "7", "B", "T661204"),
    ("Kavita Joshi", "kavita.joshi@sampleschool.edu.in", "T-105", "9000000105", "8", "A", "T448175"),
    ("Harpreet Singh", "harpreet.singh@sampleschool.edu.in", "T-106", "9000000106", "8", "B", "T775630"),
)

STUDENTS = (
    ("Aisha Rahman", "2401", "6", "A", "1", "Meera Kulkarni", "9000000201"),
    ("Vihaan Shah", "2402", "6", "A", "2", "Neel Shah", "9000000202"),
    ("Diya Nair", "2403", "6", "A", "3", "Lakshmi Nair", "9000000203"),
    ("Arjun Reddy", "2404", "6", "A", "4", "Sridhar Reddy", "9000000204"),
    ("Sara Joseph", "2405", "6", "B", "1", "Anita Joseph", "9000000205"),
    ("Kabir Malhotra", "2406", "6", "B", "2", "Rahul Gupta", "9000000206"),
    ("Myra Banerjee", "2407", "6", "B", "3", "Pooja Banerjee", "9000000207"),
    ("Dev Patel", "2408", "6", "B", "4", "Amit Patel", "9000000208"),
    ("Anika Singh", "2409", "7", "A", "1", "Rahul Gupta", "9000000206"),
    ("Ishaan Gupta", "2410", "7", "A", "2", "Nita Gupta", "9000000210"),
    ("Zara Qureshi", "2411", "7", "A", "3", "Imran Qureshi", "9000000211"),
    ("Neil D'Souza", "2412", "7", "A", "4", "Maria D'Souza", "9000000212"),
    ("Pia Menon", "2413", "7", "B", "1", "Rekha Menon", "9000000213"),
    ("Reyansh Jain", "2414", "7", "B", "2", "Alok Jain", "9000000214"),
    ("Sana Pathan", "2415", "7", "B", "3", "Yusuf Pathan", "9000000215"),
    ("Advait Kulkarni", "2416", "7", "B", "4", "Meera Kulkarni", "9000000201"),
    ("Tara Bose", "2417", "8", "A", "1", "Rina Bose", "9000000217"),
    ("Yash Agarwal", "2418", "8", "A", "2", "Vivek Agarwal", "9000000218"),
    ("Inaaya Sheikh", "2419", "8", "A", "3", "Farheen Sheikh", "9000000219"),
    ("Harsh Vardhan", "2420", "8", "A", "4", "Sunil Vardhan", "9000000220"),
    ("Kiara Dey", "2421", "8", "B", "1", "Mou Dey", "9000000221"),
    ("Omar Farooq", "2422", "8", "B", "2", "Salim Farooq", "9000000222"),
    ("Lavanya Rao", "2423", "8", "B", "3", "Padma Rao", "9000000223"),
    ("Rehan Kapoor", "2424", "8", "B", "4", "Naveen Kapoor", "9000000224"),
)

# A reset clears every table in these apps, except the shared settings below.
_SCHOOL_APPS = ("school", "workflow", "platform")
_KEPT_MODELS = {"PlatformPrivacyNoticeDraft", "NotifyOpsCounter"}


def demo_exists():
    return School.objects.filter(slug="sunrise").exists()


def assert_seed_allowed(*, allow_production=False):
    """Refuse outside DEBUG unless both the CLI flag and ALLOW_DEMO_SEED=1 are set."""
    import os

    if settings.DEBUG or getattr(settings, "RUNNING_TESTS", False):
        return
    env_ok = os.environ.get("ALLOW_DEMO_SEED", "") == "1"
    if allow_production and env_ok:
        return
    raise ImproperlyConfigured(
        "seed_demo refuses to run when DEBUG is off. "
        "For an emergency on a non-DEBUG host, pass --allow-production and set ALLOW_DEMO_SEED=1."
    )


def _tables_to_clear():
    """Found from the models, so a new feature's table can never be forgotten here."""
    return [
        model._meta.db_table
        for label in _SCHOOL_APPS
        for model in apps.get_app_config(label).get_models()
        if model not in (User, School) and model.__name__ not in _KEPT_MODELS
    ]


def reset_demo():
    """Demo reset is the only place append-only tables are cleared, so it uses SQL.

    Links between rows are checked when the transaction ends, so the order does not matter.
    """
    with transaction.atomic():
        with connection.cursor() as cursor:
            for table in _tables_to_clear():
                cursor.execute(f"DELETE FROM {connection.ops.quote_name(table)}")  # nosec B608 — model table names only
        User.objects.all().delete()
        School.objects.all().delete()


def _user(school, username, email, full_name, role, credentials):
    user = User(
        school=school,
        username=username,
        email=email,
        full_name=full_name,
        role=role,
        must_change_password=False,
    )
    password = apply_temporary_password(user)
    user.must_change_password = False
    user.save()
    host = f"{school.slug}.localhost" if school is not None else "admin.localhost"
    credentials.append(
        {
            "label": f"{full_name} ({role})",
            "host": host,
            "username": username,
            "password": password,
        }
    )
    return user


def _seed_admin_totp(user, lines):
    """Demo school admins get a confirmed authenticator so local OTP stays usable."""
    from school.otp import install_demo_totp

    _device, codes, token = install_demo_totp(user)
    if not settings.REQUIRE_OTP:
        return
    lines.append(
        f"2FA for {user.username} @{user.school.slug}: current code {token}; "
        f"recovery (once each): {', '.join(codes[:3])}…"
    )


def _load_people(school, email_domain, admission_prefix, admin, coordinator, parent, parent_two, credentials, lines=None):
    admin_user = _user(school, admin[0], admin[1], admin[2], User.Role.ADMIN, credentials)
    if lines is not None:
        _seed_admin_totp(admin_user, lines)
    _user(school, coordinator[0], coordinator[1], coordinator[2], User.Role.COORDINATOR, credentials)
    _user(
        school,
        "M441908",
        f"management@{email_domain}",
        "Office Management",
        User.Role.MANAGEMENT,
        credentials,
    )
    sections = {}
    for full_name, email, code, phone, grade, name, username in TEACHERS:
        local, _, _domain = email.partition("@")
        user = _user(
            school,
            username,
            f"{local}@{email_domain}",
            full_name,
            User.Role.TEACHER,
            credentials,
        )
        teacher = Teacher.objects.create(user=user, school=school, employee_code=code, phone=phone)
        section = Section.objects.create(school=school, grade=grade, name=name, class_teacher=teacher)
        sections[(grade, name)] = section
    students = {}
    for full_name, number, grade, name, roll, guardian, phone in STUDENTS:
        student = Student.objects.create(
            school=school,
            section=sections[(grade, name)],
            full_name=full_name,
            admission_number=f"{admission_prefix}-{number}",
            roll_number=roll,
            guardian_name=guardian,
            guardian_phone=phone,
        )
        students[full_name] = student
    meera = _user(school, parent[0], parent[1], parent[2], User.Role.PARENT, credentials)
    ParentLink.objects.create(school=school, parent=meera, student=students["Aisha Rahman"])
    rahul = _user(school, parent_two[0], parent_two[1], parent_two[2], User.Role.PARENT, credentials)
    ParentLink.objects.create(school=school, parent=rahul, student=students["Kabir Malhotra"])
    ParentLink.objects.create(school=school, parent=rahul, student=students["Anika Singh"])


def _school(name, slug, paid_until, status):
    return School.objects.create(
        name=name,
        slug=slug,
        status=status,
        paid_until=paid_until,
        grace_days=14,
    )


def _platform_user(username, full_name, role, credentials):
    user = User(
        username=username,
        full_name=full_name,
        role=role,
        is_staff=True,
        must_change_password=False,
        can_record_payment=False,
    )
    password = apply_temporary_password(user)
    user.must_change_password = False
    user.save()
    credentials.append(
        {
            "label": f"{full_name} ({role})",
            "host": "admin.localhost",
            "username": username,
            "password": password,
        }
    )
    device = TOTPDevice.objects.create(user=user, name="Authenticator", confirmed=True)
    static = StaticDevice.objects.create(user=user, name="Backup codes", confirmed=True)
    codes = []
    for _ in range(3):
        code = StaticToken.random_token()
        StaticToken.objects.create(device=static, token=code)
        codes.append(code)
    totp = TOTP(device.bin_key)
    return user, device, totp.token(), codes


def seed_demo(*, allow_production=False):
    assert_seed_allowed(allow_production=allow_production)
    today = timezone.localdate()
    credentials = []
    lines = []
    with transaction.atomic():
        sunrise = _school("Sunrise Public School", "sunrise", today + timedelta(days=365), School.Status.ACTIVE)
        with tenant_context(sunrise):
            SchoolSettings.objects.create(school=sunrise)
            _load_people(
                sunrise,
                "sampleschool.edu.in",
                "SS",
                ("A184220", "aditi.sharma@sampleschool.edu.in", "Aditi Sharma"),
                ("C552001", "neha.kapoor@sampleschool.edu.in", "Neha Kapoor"),
                ("P184220", "meera.kulkarni@sampleschool.edu.in", "Meera Kulkarni"),
                ("P902114", SECOND_PARENT_EMAIL, "Rahul Gupta"),
                credentials,
                lines=lines,
            )
            seed_holidays(sunrise, today.year)
        lakeview = _school("Lakeview Academy", "lakeview", today - timedelta(days=1), School.Status.ACTIVE)
        with tenant_context(lakeview):
            SchoolSettings.objects.create(school=lakeview)
            _load_people(
                lakeview,
                "lakeview.test",
                "LA",
                ("A184220", "kiran.desai@lakeview.test", "Kiran Desai"),
                ("C773640", "neha.kapoor@lakeview.test", "Neha Kapoor"),
                ("P184220", "meera.kulkarni@lakeview.test", "Meera Kulkarni"),
                ("P902114", "rahul.gupta@lakeview.test", "Rahul Gupta"),
                credentials,
                lines=lines,
            )
            seed_holidays(lakeview, today.year)
        # Platform DRAFT privacy text + a published copy for each sample school.
        # Demo parents get core consent so seeded dashboards work without the gate.
        from school.models import ConsentPurpose, ParentLink, User as SeedUser
        from school.privacy import (
            copy_draft_to_school,
            ensure_platform_draft,
            publish_notice,
            record_consent_batch,
        )

        ensure_platform_draft()
        for school in (sunrise, lakeview):
            with tenant_context(school):
                notice = copy_draft_to_school(school=school, actor=None)
                publish_notice(school=school, notice=notice, actor=None)
                for parent in SeedUser.objects.filter(school=school, role=SeedUser.Role.PARENT):
                    if not ParentLink.objects.filter(school=school, parent=parent).exists():
                        continue
                    record_consent_batch(
                        school=school,
                        parent=parent,
                        notice=notice,
                        decisions={ConsentPurpose.CORE_SCHOOL_SERVICE: True},
                        source_ip="",
                    )
        _superuser, super_device, super_code, super_codes = _platform_user(
            "super", "Arun Mehta", User.Role.PLATFORM_SUPERUSER, credentials
        )
        _support, support_device, support_code, support_codes = _platform_user(
            "support", "Leela Nair", User.Role.PLATFORM_SUPPORT, credentials
        )
    lines.append("Sample logins (shown once — copy them now):")
    for row in credentials:
        lines.append(
            f"  {row['label']}: http://{row['host']}:8741/  username {row['username']}  password {row['password']}"
        )
    lines.extend(
        [
            "Platform panel: http://admin.localhost:8741/platform/schools/",
        ]
    )
    if not settings.REQUIRE_OTP:
        return lines
    lines.extend(
        [
            f"Platform superuser 2FA: secret {super_device.key}  code now {super_code}  backup {', '.join(super_codes)}",
            f"Platform support 2FA: secret {support_device.key}  code now {support_code}  backup {', '.join(support_codes)}",
            f"Authenticator link for super: {super_device.config_url}",
            f"Authenticator link for support: {support_device.config_url}",
        ]
    )
    return lines
