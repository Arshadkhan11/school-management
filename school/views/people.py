from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.views.decorators.http import require_http_methods

from ..access import role_required
from ..attendance import section_has_open_register
from ..forms import ParentForm, SectionForm, StudentForm, TeacherForm
from ..models import Section, Student, Teacher, User
from ..timetable import teacher_week_slots


def _archive_now():
    return timezone.now()


def _paginate(request, queryset, list_url):
    page = Paginator(queryset, 40).get_page(request.GET.get("page") or 1)
    params = request.GET.copy()
    params.pop("page", None)
    base = params.urlencode()

    def link(number):
        query = f"{base}&page={number}" if base else f"page={number}"
        return f"{list_url}?{query}"

    return {
        "page_obj": page,
        "page_query": base,
        "previous_url": link(page.previous_page_number()) if page.has_previous() else "",
        "next_url": link(page.next_page_number()) if page.has_next() else "",
    }


def _render_directory(request, context):
    template = "school/_results.html" if request.headers.get("HX-Request") else "school/directory.html"
    return render(request, template, context)


def _student_rows(students):
    rows = []
    for student in students:
        rows.append(
            {
                "pairs": [
                    {"label": "Admission number", "value": student.admission_number},
                    {
                        "label": "Name",
                        "value": format_html(
                            "<a class='text-link cell-strong' href='{}'>{}</a>",
                            reverse("student_attendance", args=[student.pk]),
                            student.full_name,
                        ),
                    },
                    {"label": "Section", "value": student.section.label},
                    {"label": "Roll number", "value": student.roll_number},
                ],
                "url": reverse("student_edit", args=[student.pk]),
                "action": "Edit",
            }
        )
    return rows


@role_required(User.Role.ADMIN)
def student_list(request):
    school = request.user.school
    query = request.GET.get("q", "").strip()
    section = None
    section_raw = request.GET.get("section", "").strip()
    if section_raw.isdigit():
        section = Section.objects.filter(school=school, pk=int(section_raw)).first()
    students = Student.objects.filter(school=school, archived_at__isnull=True).select_related("section")
    if query:
        students = students.filter(Q(full_name__icontains=query) | Q(admission_number__icontains=query))
    if section:
        students = students.filter(section=section)
    paging = _paginate(request, students, reverse("students"))
    add_url = reverse("student_create")
    if section:
        add_url = f"{add_url}?section={section.pk}"
    context = {
        "title": "Students",
        "lede": "Everyone on the roll at this school.",
        "action_label": "Add student",
        "action_url": add_url,
        "list_url": reverse("students"),
        "query": query,
        "section_id": section.pk if section else "",
        "filter_label": section.label if section else "",
        "clear_url": reverse("students"),
        "headers": ["Admission number", "Name", "Section", "Roll number"],
        "rows": _student_rows(paging["page_obj"].object_list),
        **paging,
        "show_action": True,
        "noun": "student",
        "caption": "Students",
        "search_label": "Search by name or admission number",
        "empty_title": "No students on the roll yet",
        "empty_text": "Use Add student to put the first pupil on the roll.",
        "search_empty_title": (
            f"No students in {section.label}" if section and not query else "No students match that search"
        ),
        "search_empty_text": (
            "Use Add student to put a pupil in this section."
            if section and not query
            else "Try another name or admission number."
        ),
    }
    return _render_directory(request, context)


def _student_form(request, student=None):
    from ..people_services import PeopleError, create_student_record, move_student

    school = request.user.school
    if not Section.objects.filter(school=school, archived_at__isnull=True).exists() and student is None:
        return render(
            request,
            "school/need_record.html",
            {
                "title": "Add student",
                "lede": "A student has to sit in a section.",
                "empty_title": "Add a section first",
                "empty_text": "The roll needs at least one section before you can add a student.",
                "action_label": "Add section",
                "action_url": reverse("section_create"),
            },
        )
    if request.method == "POST":
        form = StudentForm(request.POST, school=school, instance=student)
        if form.is_valid():
            data = form.cleaned_data
            try:
                if student is None:
                    saved = create_student_record(
                        actor=request.user,
                        school=school,
                        full_name=data["full_name"],
                        admission_number=data["admission_number"],
                        roll_number=data["roll_number"],
                        section=data["section"],
                        guardian_name=data.get("guardian_name") or "",
                        guardian_phone=data.get("guardian_phone") or "",
                    )
                    messages.success(request, f"{saved.full_name} was added to the roll.")
                else:
                    new_section = data["section"]
                    if student.section_id != new_section.pk:
                        saved = move_student(
                            actor=request.user,
                            school=school,
                            student=student,
                            to_section=new_section,
                            roll_number=data["roll_number"],
                            note="Moved from student edit",
                        )
                        saved.full_name = data["full_name"]
                        saved.admission_number = data["admission_number"]
                        saved.guardian_name = data.get("guardian_name") or ""
                        saved.guardian_phone = data.get("guardian_phone") or ""
                        saved.save()
                    else:
                        saved = form.save()
                    messages.success(request, f"{saved.full_name} was saved.")
            except PeopleError as exc:
                form.add_error(None, exc.messages[0] if getattr(exc, "messages", None) else str(exc))
            else:
                return redirect("students")
    else:
        initial = {}
        if student is None:
            section_raw = request.GET.get("section", "")
            if (
                section_raw.isdigit()
                and Section.objects.filter(
                    school=school, pk=section_raw, archived_at__isnull=True
                ).exists()
            ):
                initial["section"] = section_raw
        form = StudentForm(school=school, instance=student, initial=initial)
    editing = student is not None
    archive_url = ""
    archive_label = ""
    restore_url = ""
    restore_label = ""
    if editing:
        if student.archived_at:
            restore_url = reverse("student_restore", args=[student.pk])
            restore_label = "Restore this student"
        else:
            archive_url = reverse("student_archive", args=[student.pk])
            archive_label = "Archive this student"
    return render(
        request,
        "school/form.html",
        {
            "title": "Edit student" if editing else "Add student",
            "lede": "Change the details, then save." if editing else "They will show on the roll straight away.",
            "form": form,
            "submit_label": "Save student",
            "extra_url": reverse("student_attendance", args=[student.pk]) if editing else "",
            "extra_label": "See attendance",
            "delete_url": archive_url,
            "delete_label": archive_label,
            "restore_url": restore_url,
            "restore_label": restore_label,
        },
    )


@role_required(User.Role.ADMIN)
def student_create(request):
    return _student_form(request)


@role_required(User.Role.ADMIN)
def student_edit(request, pk):
    student = get_object_or_404(Student, pk=pk, school=request.user.school)
    return _student_form(request, student)


@role_required(User.Role.ADMIN)
@require_http_methods(["GET", "POST"])
def student_archive(request, pk):
    student = get_object_or_404(Student, pk=pk, school=request.user.school, archived_at__isnull=True)
    if request.method == "POST":
        student.archived_at = _archive_now()
        student.save(update_fields=["archived_at"])
        messages.success(request, f"{student.full_name} was archived. History is kept.")
        return redirect("students")
    return render(
        request,
        "school/confirm_delete.html",
        {
            "title": f"Archive {student.full_name}?",
            "text": "They leave the active roll and new registers. Past attendance stays.",
            "action_label": "Archive student",
            "cancel_url": reverse("student_edit", args=[student.pk]),
            "cancel_label": "Keep on the roll",
        },
    )


@role_required(User.Role.ADMIN)
@require_http_methods(["GET", "POST"])
def student_restore(request, pk):
    student = get_object_or_404(Student, pk=pk, school=request.user.school, archived_at__isnull=False)
    if request.method == "POST":
        student.archived_at = None
        student.save(update_fields=["archived_at"])
        messages.success(request, f"{student.full_name} was restored to the roll.")
        return redirect("students")
    return render(
        request,
        "school/confirm_delete.html",
        {
            "title": f"Restore {student.full_name}?",
            "text": "They will appear on the active roll and new registers again.",
            "action_label": "Restore student",
            "cancel_url": reverse("student_edit", args=[student.pk]),
            "cancel_label": "Leave archived",
        },
    )


def _teacher_rows(teachers):
    rows = []
    for teacher in teachers:
        classes = ", ".join(section.label for section in teacher.class_sections.all()) or "None yet"
        rows.append(
            {
                "pairs": [
                    {
                        "label": "Name",
                        "value": format_html("<span class='cell-strong'>{}</span>", teacher.user.full_name),
                    },
                    {"label": "Employee code", "value": teacher.employee_code},
                    {"label": "Email", "value": teacher.user.email},
                    {"label": "Phone", "value": teacher.phone or "Not set"},
                    {"label": "Class teacher for", "value": classes},
                ],
                "url": reverse("teacher_edit", args=[teacher.pk]),
                "action": "Edit",
            }
        )
    return rows


@role_required(User.Role.ADMIN)
def teacher_list(request):
    query = request.GET.get("q", "").strip()
    teachers = (
        Teacher.objects.filter(school=request.user.school, archived_at__isnull=True)
        .select_related("user")
        .prefetch_related("class_sections")
    )
    if query:
        teachers = teachers.filter(
            Q(user__full_name__icontains=query)
            | Q(employee_code__icontains=query)
            | Q(user__email__icontains=query)
        )
    paging = _paginate(request, teachers, reverse("teachers"))
    context = {
        "title": "Teachers",
        "lede": "Staff who can sign in, and the sections they lead.",
        "action_label": "Add teacher",
        "action_url": reverse("teacher_create"),
        "list_url": reverse("teachers"),
        "query": query,
        "headers": ["Name", "Employee code", "Email", "Phone", "Class teacher for"],
        "rows": _teacher_rows(paging["page_obj"].object_list),
        **paging,
        "show_action": True,
        "noun": "teacher",
        "caption": "Teachers",
        "search_label": "Search by name, code, or email",
        "empty_title": "No teachers on the staff list yet",
        "empty_text": "Use Add teacher to create a login. A temporary password is shown once.",
        "search_empty_title": "No teachers match that search",
        "search_empty_text": "Try another name, code, or email.",
    }
    return _render_directory(request, context)


def _teacher_message(teacher, created, took_sections):
    name = teacher.user.full_name
    if created and took_sections:
        return f"{name} was added and set as class teacher for the sections you ticked."
    if created:
        return f"{name} was added."
    if took_sections:
        return f"{name} was saved and set as class teacher for the sections you ticked."
    return f"{name} was saved."


@role_required(User.Role.ADMIN)
def teacher_create(request):
    return _teacher_form(request)


@role_required(User.Role.ADMIN)
def teacher_edit(request, pk):
    teacher = get_object_or_404(Teacher.objects.select_related("user"), pk=pk, school=request.user.school)
    return _teacher_form(request, teacher)


def _teacher_form(request, teacher=None):
    school = request.user.school
    if request.method == "POST":
        form = TeacherForm(request.POST, school=school, instance=teacher)
        if form.is_valid():
            saved = form.save()
            if teacher is None:
                return render(
                    request,
                    "platform/revealed.html",
                    {
                        "title": "Teacher login created",
                        "lede": f"Give this to {saved.user.full_name} once. It will not be shown again.",
                        "username": saved.user.username,
                        "password": form.temporary_password,
                        "next_url": None,
                        "next_name": "teachers",
                    },
                )
            messages.success(
                request,
                _teacher_message(saved, False, bool(form.cleaned_data["sections"])),
            )
            return redirect("teachers")
    else:
        form = TeacherForm(school=school, instance=teacher)
    editing = teacher is not None
    archive_url = ""
    archive_label = ""
    restore_url = ""
    restore_label = ""
    if editing:
        if teacher.archived_at:
            restore_url = reverse("teacher_restore", args=[teacher.pk])
            restore_label = "Restore this teacher"
        else:
            archive_url = reverse("teacher_archive", args=[teacher.pk])
            archive_label = "Archive this teacher"
    return render(
        request,
        "school/form.html",
        {
            "title": "Edit teacher" if editing else "Add teacher",
            "lede": (
                "Change the details, then save."
                if editing
                else "A username and temporary password are generated for you."
            ),
            "form": form,
            "submit_label": "Save teacher",
            "extra_url": reverse("timetable_print_teacher", args=[teacher.pk]) if editing else "",
            "extra_label": "See this teacher's timetable",
            "delete_url": archive_url,
            "delete_label": archive_label,
            "restore_url": restore_url,
            "restore_label": restore_label,
        },
    )


@role_required(User.Role.ADMIN)
@require_http_methods(["GET", "POST"])
def teacher_archive(request, pk):
    teacher = get_object_or_404(
        Teacher.objects.select_related("user"),
        pk=pk,
        school=request.user.school,
        archived_at__isnull=True,
    )
    sections = list(teacher.class_sections.filter(archived_at__isnull=True))
    if request.method == "POST":
        if sections:
            messages.error(
                request,
                f"{teacher.user.full_name} is still a class teacher. Choose someone else first.",
            )
            return redirect("teacher_archive", pk=teacher.pk)
        now = _archive_now()
        teacher.archived_at = now
        teacher.save(update_fields=["archived_at"])
        user = teacher.user
        user.archived_at = now
        user.is_active = False
        user.save(update_fields=["archived_at", "is_active"])
        messages.success(request, f"{teacher.user.full_name} was archived. History is kept.")
        return redirect("teachers")
    return render(
        request,
        "school/confirm_delete.html",
        {
            "title": f"Archive {teacher.user.full_name}?",
            "text": "They leave the active staff list and cannot sign in. History is kept.",
            "action_label": "Archive teacher",
            "cancel_url": reverse("teacher_edit", args=[teacher.pk]),
            "cancel_label": "Keep teacher",
            "blocked": bool(sections),
            "blocked_text": (
                f"{teacher.user.full_name} is the class teacher for "
                + ", ".join(section.label for section in sections)
                + ". Choose someone else on each section before archiving this login."
            ),
            "blocked_links": [
                {"url": reverse("section_edit", args=[section.pk]), "label": f"Open {section.label}"}
                for section in sections
            ],
        },
    )


@role_required(User.Role.ADMIN)
@require_http_methods(["GET", "POST"])
def teacher_restore(request, pk):
    teacher = get_object_or_404(
        Teacher.objects.select_related("user"),
        pk=pk,
        school=request.user.school,
        archived_at__isnull=False,
    )
    if request.method == "POST":
        teacher.archived_at = None
        teacher.save(update_fields=["archived_at"])
        user = teacher.user
        user.archived_at = None
        user.is_active = True
        user.save(update_fields=["archived_at", "is_active"])
        messages.success(request, f"{teacher.user.full_name} was restored.")
        return redirect("teachers")
    return render(
        request,
        "school/confirm_delete.html",
        {
            "title": f"Restore {teacher.user.full_name}?",
            "text": "They will appear on the staff list and can sign in again.",
            "action_label": "Restore teacher",
            "cancel_url": reverse("teacher_edit", args=[teacher.pk]),
            "cancel_label": "Leave archived",
        },
    )


def _parent_rows(parents):
    rows = []
    for parent in parents:
        children = ", ".join(
            link.student.full_name for link in parent.child_links.all()
        ) or "None yet"
        rows.append(
            {
                "pairs": [
                    {
                        "label": "Name",
                        "value": format_html("<span class='cell-strong'>{}</span>", parent.full_name),
                    },
                    {"label": "Email", "value": parent.email},
                    {"label": "Children", "value": children},
                ],
                "url": reverse("parent_edit", args=[parent.pk]),
                "action": "Edit",
            }
        )
    return rows


@role_required(User.Role.ADMIN)
def parent_list(request):
    query = request.GET.get("q", "").strip()
    parents = (
        User.objects.filter(
            school=request.user.school, role=User.Role.PARENT, archived_at__isnull=True
        )
        .prefetch_related("child_links__student")
        .order_by("full_name")
    )
    if query:
        parents = parents.filter(
            Q(full_name__icontains=query)
            | Q(email__icontains=query)
            | Q(child_links__student__full_name__icontains=query)
        ).distinct()
    paging = _paginate(request, parents, reverse("parents"))
    context = {
        "title": "Parents",
        "lede": "Logins that can open a child's page.",
        "action_label": "Add parent",
        "action_url": reverse("parent_create"),
        "list_url": reverse("parents"),
        "query": query,
        "headers": ["Name", "Email", "Children"],
        "rows": _parent_rows(paging["page_obj"].object_list),
        **paging,
        "show_action": True,
        "noun": "parent",
        "caption": "Parents",
        "search_label": "Search by parent or child",
        "empty_title": "No parent logins yet",
        "empty_text": "Use Add parent to create a login. A temporary password is shown once.",
        "search_empty_title": "No parents match that search",
        "search_empty_text": "Try another name or email.",
    }
    return _render_directory(request, context)


def _parent_form(request, parent=None):
    school = request.user.school
    if parent is None and not Student.objects.filter(school=school, archived_at__isnull=True).exists():
        return render(
            request,
            "school/need_record.html",
            {
                "title": "Add parent",
                "lede": "A parent login has to be tied to a child.",
                "empty_title": "Add a student first",
                "empty_text": "Put the child on the roll, then come back and create the parent login.",
                "action_label": "Add student",
                "action_url": reverse("student_create"),
            },
        )
    if request.method == "POST":
        form = ParentForm(request.POST, school=school, instance=parent)
        if form.is_valid():
            saved = form.save()
            if parent is None:
                return render(
                    request,
                    "platform/revealed.html",
                    {
                        "title": "Parent login created",
                        "lede": f"Give this to {saved.full_name} once. It will not be shown again.",
                        "username": saved.username,
                        "password": form.temporary_password,
                        "next_url": None,
                        "next_name": "parents",
                    },
                )
            messages.success(request, f"{saved.full_name} was saved.")
            return redirect("parents")
    else:
        form = ParentForm(school=school, instance=parent)
    editing = parent is not None
    archive_url = ""
    archive_label = ""
    restore_url = ""
    restore_label = ""
    if editing:
        if parent.archived_at:
            restore_url = reverse("parent_restore", args=[parent.pk])
            restore_label = "Restore this parent login"
        else:
            archive_url = reverse("parent_archive", args=[parent.pk])
            archive_label = "Archive this parent login"
    return render(
        request,
        "school/form.html",
        {
            "title": "Edit parent" if editing else "Add parent",
            "lede": (
                "Change who can sign in, and which children they see."
                if editing
                else "A username and temporary password are generated for you."
            ),
            "form": form,
            "submit_label": "Save parent",
            "delete_url": archive_url,
            "delete_label": archive_label,
            "restore_url": restore_url,
            "restore_label": restore_label,
        },
    )


@role_required(User.Role.ADMIN)
def parent_create(request):
    return _parent_form(request)


@role_required(User.Role.ADMIN)
def parent_edit(request, pk):
    parent = get_object_or_404(User, pk=pk, school=request.user.school, role=User.Role.PARENT)
    return _parent_form(request, parent)


@role_required(User.Role.ADMIN)
@require_http_methods(["GET", "POST"])
def parent_archive(request, pk):
    parent = get_object_or_404(
        User, pk=pk, school=request.user.school, role=User.Role.PARENT, archived_at__isnull=True
    )
    if request.method == "POST":
        parent.archived_at = _archive_now()
        parent.is_active = False
        parent.save(update_fields=["archived_at", "is_active"])
        messages.success(request, f"{parent.full_name}'s login was archived. The children stay on the roll.")
        return redirect("parents")
    return render(
        request,
        "school/confirm_delete.html",
        {
            "title": f"Archive {parent.full_name}'s login?",
            "text": "They leave the active list and cannot sign in. History is kept.",
            "action_label": "Archive parent login",
            "cancel_url": reverse("parent_edit", args=[parent.pk]),
            "cancel_label": "Keep parent login",
        },
    )


@role_required(User.Role.ADMIN)
@require_http_methods(["GET", "POST"])
def parent_restore(request, pk):
    parent = get_object_or_404(
        User, pk=pk, school=request.user.school, role=User.Role.PARENT, archived_at__isnull=False
    )
    if request.method == "POST":
        parent.archived_at = None
        parent.is_active = True
        parent.save(update_fields=["archived_at", "is_active"])
        messages.success(request, f"{parent.full_name}'s login was restored.")
        return redirect("parents")
    return render(
        request,
        "school/confirm_delete.html",
        {
            "title": f"Restore {parent.full_name}'s login?",
            "text": "They will appear on the parent list and can sign in again.",
            "action_label": "Restore parent login",
            "cancel_url": reverse("parent_edit", args=[parent.pk]),
            "cancel_label": "Leave archived",
        },
    )


def _section_rows(sections):
    rows = []
    for section in sections:
        teacher = section.class_teacher.user.full_name if section.class_teacher_id else "Not set"
        rows.append(
            {
                "pairs": [
                    {
                        "label": "Section",
                        "value": format_html("<span class='cell-strong'>{}</span>", section.label),
                    },
                    {"label": "Class teacher", "value": teacher},
                    {"label": "Students", "value": section.student_count},
                ],
                "url": reverse("section_edit", args=[section.pk]),
                "action": "Edit",
            }
        )
    return rows


@role_required(User.Role.ADMIN)
def section_list(request):
    query = request.GET.get("q", "").strip()
    sections = (
        Section.objects.filter(school=request.user.school, archived_at__isnull=True)
        .select_related("class_teacher__user")
        .annotate(student_count=Count("students", filter=Q(students__archived_at__isnull=True)))
    )
    if query:
        sections = sections.filter(
            Q(grade__icontains=query)
            | Q(name__icontains=query)
            | Q(class_teacher__user__full_name__icontains=query)
        )
    paging = _paginate(request, sections, reverse("sections"))
    context = {
        "title": "Sections",
        "lede": "Classes and the teacher who leads each one.",
        "action_label": "Add section",
        "action_url": reverse("section_create"),
        "list_url": reverse("sections"),
        "query": query,
        "headers": ["Section", "Class teacher", "Students"],
        "rows": _section_rows(paging["page_obj"].object_list),
        **paging,
        "show_action": True,
        "noun": "section",
        "caption": "Sections",
        "search_label": "Search by class or teacher",
        "empty_title": "No sections yet",
        "empty_text": "Use Add section to create a class, such as Class 6 A.",
        "search_empty_title": "No sections match that search",
        "search_empty_text": "Try another class or teacher name.",
    }
    return _render_directory(request, context)


def _section_form(request, section=None):
    school = request.user.school
    if request.method == "POST":
        form = SectionForm(request.POST, school=school, instance=section)
        if form.is_valid():
            saved = form.save()
            if section is None:
                messages.success(request, f"{saved.label} was added.")
            else:
                messages.success(request, f"{saved.label} was saved.")
            return redirect("sections")
    else:
        form = SectionForm(school=school, instance=section)
    editing = section is not None
    archive_url = ""
    archive_label = ""
    restore_url = ""
    restore_label = ""
    if editing:
        if section.archived_at:
            restore_url = reverse("section_restore", args=[section.pk])
            restore_label = "Restore this section"
        else:
            archive_url = reverse("section_archive", args=[section.pk])
            archive_label = "Archive this section"
    return render(
        request,
        "school/form.html",
        {
            "title": "Edit section" if editing else "Add section",
            "lede": "Change the class, then save." if editing else "For example, Class 6 A.",
            "form": form,
            "submit_label": "Save section",
            "delete_url": archive_url,
            "delete_label": archive_label,
            "restore_url": restore_url,
            "restore_label": restore_label,
            "extra_url": f"{reverse('students')}?section={section.pk}" if editing else "",
            "extra_label": "View students in this section" if editing else "",
        },
    )


@role_required(User.Role.ADMIN)
def section_create(request):
    return _section_form(request)


@role_required(User.Role.ADMIN)
def section_edit(request, pk):
    section = get_object_or_404(Section, pk=pk, school=request.user.school)
    return _section_form(request, section)


@role_required(User.Role.ADMIN)
@require_http_methods(["GET", "POST"])
def section_archive(request, pk):
    section = get_object_or_404(Section, pk=pk, school=request.user.school, archived_at__isnull=True)
    open_register = section_has_open_register(section)
    if request.method == "POST":
        if open_register:
            messages.error(
                request,
                f"{section.label} still has an open register. Finish or cancel it before archiving.",
            )
            return redirect("section_archive", pk=section.pk)
        section.archived_at = _archive_now()
        section.save(update_fields=["archived_at"])
        messages.success(request, f"{section.label} was archived. History is kept.")
        return redirect("sections")
    return render(
        request,
        "school/confirm_delete.html",
        {
            "title": f"Archive {section.label}?",
            "text": "The section leaves active lists. Past registers stay.",
            "action_label": "Archive section",
            "cancel_url": reverse("section_edit", args=[section.pk]),
            "cancel_label": "Keep section",
            "blocked": open_register,
            "blocked_text": (
                f"{section.label} still has an open register. Finish or cancel it before archiving."
            ),
            "blocked_links": [
                {
                    "url": reverse("attendance_section", args=[section.pk]),
                    "label": "Open attendance",
                }
            ]
            if open_register
            else [],
        },
    )


@role_required(User.Role.ADMIN)
@require_http_methods(["GET", "POST"])
def section_restore(request, pk):
    section = get_object_or_404(Section, pk=pk, school=request.user.school, archived_at__isnull=False)
    if request.method == "POST":
        section.archived_at = None
        section.save(update_fields=["archived_at"])
        messages.success(request, f"{section.label} was restored.")
        return redirect("sections")
    return render(
        request,
        "school/confirm_delete.html",
        {
            "title": f"Restore {section.label}?",
            "text": "The section will appear on active lists again.",
            "action_label": "Restore section",
            "cancel_url": reverse("section_edit", args=[section.pk]),
            "cancel_label": "Leave archived",
        },
    )


@role_required(User.Role.TEACHER)
def my_classes(request):
    sections = (
        Section.objects.filter(class_teacher__user=request.user, archived_at__isnull=True)
        .annotate(student_count=Count("students", filter=Q(students__archived_at__isnull=True)))
        .order_by("grade_sort", "name")
    )
    teacher = Teacher.objects.filter(user=request.user, archived_at__isnull=True).first()
    taught = {}
    for slot in teacher_week_slots(teacher) if teacher else []:
        row = taught.setdefault(slot.section_id, {"section": slot.section, "subjects": [], "lessons": 0})
        row["lessons"] += 1
        if slot.subject.name not in row["subjects"]:
            row["subjects"].append(slot.subject.name)
    rows = sorted(taught.values(), key=lambda row: (row["section"].grade_sort, row["section"].name))
    return render(request, "school/my_classes.html", {"sections": sections, "taught": rows})


@role_required(User.Role.TEACHER)
def my_class(request, pk):
    section = get_object_or_404(
        Section.objects.select_related("class_teacher__user"),
        pk=pk,
        class_teacher__user=request.user,
        archived_at__isnull=True,
    )
    students = section.students.filter(archived_at__isnull=True).order_by("roll_number", "full_name")
    rows = [
        {
            "pairs": [
                {"label": "Roll number", "value": student.roll_number},
                {
                    "label": "Name",
                    "value": format_html(
                        "<a class='text-link cell-strong' href='{}'>{}</a>",
                        reverse("student_attendance", args=[student.pk]),
                        student.full_name,
                    ),
                },
                {"label": "Admission number", "value": student.admission_number},
            ]
        }
        for student in students
    ]
    return render(
        request,
        "school/my_class.html",
        {
            "section": section,
            "headers": ["Roll number", "Name", "Admission number"],
            "rows": rows,
        },
    )
