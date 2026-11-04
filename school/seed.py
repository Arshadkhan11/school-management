from django.db import transaction

from .demo import DEMO_PASSWORD, SECOND_PARENT_EMAIL
from .models import ParentLink, School, Section, Student, Teacher, User

TEACHERS = (
    ("Ananya Iyer", "ananya.iyer@sampleschool.edu.in", "T-101", "9000000101", "6", "A"),
    ("Rohan Mehta", "rohan.mehta@sampleschool.edu.in", "T-102", "9000000102", "6", "B"),
    ("Farah Khan", "farah.khan@sampleschool.edu.in", "T-103", "9000000103", "7", "A"),
    ("Joseph D'Souza", "joseph.dsouza@sampleschool.edu.in", "T-104", "9000000104", "7", "B"),
    ("Kavita Joshi", "kavita.joshi@sampleschool.edu.in", "T-105", "9000000105", "8", "A"),
    ("Harpreet Singh", "harpreet.singh@sampleschool.edu.in", "T-106", "9000000106", "8", "B"),
)

# name, admission number, grade, section, roll, guardian, phone
STUDENTS = (
    ("Aisha Rahman", "SS-2401", "6", "A", "1", "Meera Kulkarni", "9000000201"),
    ("Vihaan Shah", "SS-2402", "6", "A", "2", "Neel Shah", "9000000202"),
    ("Diya Nair", "SS-2403", "6", "A", "3", "Lakshmi Nair", "9000000203"),
    ("Arjun Reddy", "SS-2404", "6", "A", "4", "Sridhar Reddy", "9000000204"),
    ("Sara Joseph", "SS-2405", "6", "B", "1", "Anita Joseph", "9000000205"),
    ("Kabir Malhotra", "SS-2406", "6", "B", "2", "Rahul Gupta", "9000000206"),
    ("Myra Banerjee", "SS-2407", "6", "B", "3", "Pooja Banerjee", "9000000207"),
    ("Dev Patel", "SS-2408", "6", "B", "4", "Amit Patel", "9000000208"),
    ("Anika Singh", "SS-2409", "7", "A", "1", "Rahul Gupta", "9000000206"),
    ("Ishaan Gupta", "SS-2410", "7", "A", "2", "Nita Gupta", "9000000210"),
    ("Zara Qureshi", "SS-2411", "7", "A", "3", "Imran Qureshi", "9000000211"),
    ("Neil D'Souza", "SS-2412", "7", "A", "4", "Maria D'Souza", "9000000212"),
    ("Pia Menon", "SS-2413", "7", "B", "1", "Rekha Menon", "9000000213"),
    ("Reyansh Jain", "SS-2414", "7", "B", "2", "Alok Jain", "9000000214"),
    ("Sana Pathan", "SS-2415", "7", "B", "3", "Yusuf Pathan", "9000000215"),
    ("Advait Kulkarni", "SS-2416", "7", "B", "4", "Meera Kulkarni", "9000000201"),
    ("Tara Bose", "SS-2417", "8", "A", "1", "Rina Bose", "9000000217"),
    ("Yash Agarwal", "SS-2418", "8", "A", "2", "Vivek Agarwal", "9000000218"),
    ("Inaaya Sheikh", "SS-2419", "8", "A", "3", "Farheen Sheikh", "9000000219"),
    ("Harsh Vardhan", "SS-2420", "8", "A", "4", "Sunil Vardhan", "9000000220"),
    ("Kiara Dey", "SS-2421", "8", "B", "1", "Mou Dey", "9000000221"),
    ("Omar Farooq", "SS-2422", "8", "B", "2", "Salim Farooq", "9000000222"),
    ("Lavanya Rao", "SS-2423", "8", "B", "3", "Padma Rao", "9000000223"),
    ("Rehan Kapoor", "SS-2424", "8", "B", "4", "Naveen Kapoor", "9000000224"),
)


def demo_exists():
    return User.objects.filter(email="aditi.sharma@sampleschool.edu.in").exists()


def ensure_coordinator():
    """Add the sample coordinator to an existing Sample School without wiping other data."""
    school = School.objects.filter(users__email="aditi.sharma@sampleschool.edu.in").first()
    if school is None:
        return False
    email = "neha.kapoor@sampleschool.edu.in"
    if User.objects.filter(email=email).exists():
        return False
    _user(school, email, "Neha Kapoor", User.Role.COORDINATOR)
    return True


def _clear_workflow_rows():
    """Demo reset only. AuditEvent has no delete path on the model or in the admin."""
    from django.db import connection

    tables = set(connection.introspection.table_names())
    with connection.cursor() as cursor:
        if "workflow_auditevent" in tables:
            cursor.execute("DELETE FROM workflow_auditevent")
        if "workflow_workitem" in tables:
            cursor.execute("DELETE FROM workflow_workitem")


def reset_demo():
    with transaction.atomic():
        _clear_workflow_rows()
        ParentLink.objects.all().delete()
        Student.objects.all().delete()
        Section.objects.update(class_teacher=None)
        Section.objects.all().delete()
        Teacher.objects.all().delete()
        User.objects.all().delete()
        School.objects.all().delete()


def _user(school, email, full_name, role):
    user = User(school=school, email=email, full_name=full_name, role=role)
    user.set_password(DEMO_PASSWORD)
    user.save()
    return user


def seed_demo():
    with transaction.atomic():
        school = School.objects.create(name="Sample School")
        _user(school, "aditi.sharma@sampleschool.edu.in", "Aditi Sharma", User.Role.ADMIN)
        _user(school, "neha.kapoor@sampleschool.edu.in", "Neha Kapoor", User.Role.COORDINATOR)

        sections = {}
        for full_name, email, code, phone, grade, name in TEACHERS:
            user = _user(school, email, full_name, User.Role.TEACHER)
            teacher = Teacher.objects.create(
                user=user, school=school, employee_code=code, phone=phone
            )
            section = Section.objects.create(
                school=school, grade=grade, name=name, class_teacher=teacher
            )
            sections[(grade, name)] = section

        students = {}
        for full_name, admission, grade, name, roll, guardian, phone in STUDENTS:
            student = Student.objects.create(
                school=school,
                section=sections[(grade, name)],
                full_name=full_name,
                admission_number=admission,
                roll_number=roll,
                guardian_name=guardian,
                guardian_phone=phone,
            )
            students[full_name] = student

        meera = _user(school, "meera.kulkarni@sampleschool.edu.in", "Meera Kulkarni", User.Role.PARENT)
        ParentLink.objects.create(parent=meera, student=students["Aisha Rahman"])

        rahul = _user(school, SECOND_PARENT_EMAIL, "Rahul Gupta", User.Role.PARENT)
        ParentLink.objects.create(parent=rahul, student=students["Kabir Malhotra"])
        ParentLink.objects.create(parent=rahul, student=students["Anika Singh"])
        return school
