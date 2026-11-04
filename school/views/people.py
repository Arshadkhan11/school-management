from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.html import format_html
from django.views.decorators.http import require_http_methods

from ..access import role_required
from ..forms import ParentForm, SectionForm, StudentForm, TeacherForm
from ..models import Section, Student, Teacher, User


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
                        "value": format_html("<span class='cell-strong'>{}</span>", student.full_name),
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
    students = Student.objects.filter(school=school).select_related("section")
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
    school = request.user.school
    if not Section.objects.filter(school=school).exists() and student is None:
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
            saved = form.save()
            if student is None:
                messages.success(request, f"{saved.full_name} was added to the roll.")
            else:
                messages.success(request, f"{saved.full_name} was saved.")
            return redirect("students")
    else:
        initial = {}
        if student is None:
            section_raw = request.GET.get("section", "")
            if section_raw.isdigit() and Section.objects.filter(school=school, pk=section_raw).exists():
                initial["section"] = section_raw
        form = StudentForm(school=school, instance=student, initial=initial)
    editing = student is not None
    return render(
        request,
        "school/form.html",
        {
            "title": "Edit student" if editing else "Add student",
            "lede": "Change the details, then save." if editing else "They will show on the roll straight away.",
            "form": form,
            "submit_label": "Save student",
            "delete_url": reverse("student_delete", args=[student.pk]) if editing else "",
            "delete_label": "Remove this student" if editing else "",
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
def student_delete(request, pk):
    student = get_object_or_404(Student, pk=pk, school=request.user.school)
    if request.method == "POST":
        name = student.full_name
        student.delete()
        messages.success(request, f"{name} was removed from the roll.")
        return redirect("students")
    return render(
        request,
        "school/confirm_delete.html",
        {
            "title": f"Remove {student.full_name}?",
            "text": "They will come off the roll. The section stays.",
            "action_label": "Remove student",
            "cancel_url": reverse("student_edit", args=[student.pk]),
            "cancel_label": "Keep student",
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
        Teacher.objects.filter(school=request.user.school)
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
        "action_label": "",
        "action_url": "",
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
        "empty_text": "The tech team creates teacher logins.",
        "search_empty_title": "No teachers match that search",
        "search_empty_text": "Try another name, code, or email.",
    }
    return _render_directory(request, context)


def _teacher_message(teacher, created, took_sections):
    name = teacher.user.full_name
    if created and took_sections:
        return f"{name} was added and set as class teacher for the sections you ticked."
    if created:
        return f"{name} was added. They can sign in with the email and password you set."
    if took_sections:
        return f"{name} was saved and set as class teacher for the sections you ticked."
    return f"{name} was saved."


@role_required(User.Role.ADMIN)
def teacher_create(request):
    return render(
        request,
        "school/later.html",
        {
            "title": "Add teacher",
            "text": "The tech team creates teacher logins. Ask them when you need a new one.",
        },
    )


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
            messages.success(
                request,
                _teacher_message(saved, teacher is None, bool(form.cleaned_data["sections"])),
            )
            return redirect("teachers")
    else:
        form = TeacherForm(school=school, instance=teacher)
    editing = teacher is not None
    return render(
        request,
        "school/form.html",
        {
            "title": "Edit teacher" if editing else "Add teacher",
            "lede": (
                "Change the details, then save."
                if editing
                else "This creates a login the teacher can use."
            ),
            "form": form,
            "submit_label": "Save teacher",
            "delete_url": reverse("teacher_delete", args=[teacher.pk]) if editing else "",
            "delete_label": "Remove this teacher" if editing else "",
        },
    )


@role_required(User.Role.ADMIN)
@require_http_methods(["GET", "POST"])
def teacher_delete(request, pk):
    teacher = get_object_or_404(
        Teacher.objects.select_related("user"), pk=pk, school=request.user.school
    )
    sections = list(teacher.class_sections.all())
    if request.method == "POST":
        if sections:
            messages.error(
                request,
                f"{teacher.user.full_name} is still a class teacher. Choose someone else first.",
            )
            return redirect("teacher_delete", pk=teacher.pk)
        name = teacher.user.full_name
        user = teacher.user
        teacher.delete()
        user.delete()
        messages.success(request, f"{name} was removed. Their login no longer works.")
        return redirect("teachers")
    return render(
        request,
        "school/confirm_delete.html",
        {
            "title": f"Remove {teacher.user.full_name}?",
            "text": "They will no longer be able to sign in.",
            "action_label": "Remove teacher",
            "cancel_url": reverse("teacher_edit", args=[teacher.pk]),
            "cancel_label": "Keep teacher",
            "blocked": bool(sections),
            "blocked_text": (
                f"{teacher.user.full_name} is the class teacher for "
                + ", ".join(section.label for section in sections)
                + ". Choose someone else on each section before removing this login."
            ),
            "blocked_links": [
                {"url": reverse("section_edit", args=[section.pk]), "label": f"Open {section.label}"}
                for section in sections
            ],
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
        User.objects.filter(school=request.user.school, role=User.Role.PARENT)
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
        "action_label": "",
        "action_url": "",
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
        "empty_text": "The tech team creates parent logins.",
        "search_empty_title": "No parents match that search",
        "search_empty_text": "Try another name or email.",
    }
    return _render_directory(request, context)


def _parent_form(request, parent=None):
    school = request.user.school
    if parent is None and not Student.objects.filter(school=school).exists():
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
                messages.success(
                    request,
                    f"{saved.full_name} can now sign in and see the children you ticked.",
                )
            else:
                messages.success(request, f"{saved.full_name} was saved.")
            return redirect("parents")
    else:
        form = ParentForm(school=school, instance=parent)
    editing = parent is not None
    return render(
        request,
        "school/form.html",
        {
            "title": "Edit parent" if editing else "Add parent",
            "lede": (
                "Change who can sign in, and which children they see."
                if editing
                else "This creates a login for a parent or guardian."
            ),
            "form": form,
            "submit_label": "Save parent",
            "delete_url": reverse("parent_delete", args=[parent.pk]) if editing else "",
            "delete_label": "Remove this parent login" if editing else "",
        },
    )


@role_required(User.Role.ADMIN)
def parent_create(request):
    return render(
        request,
        "school/later.html",
        {
            "title": "Add parent",
            "text": "The tech team creates parent logins. Ask them when a family needs one.",
        },
    )


@role_required(User.Role.ADMIN)
def parent_edit(request, pk):
    parent = get_object_or_404(User, pk=pk, school=request.user.school, role=User.Role.PARENT)
    return _parent_form(request, parent)


@role_required(User.Role.ADMIN)
@require_http_methods(["GET", "POST"])
def parent_delete(request, pk):
    parent = get_object_or_404(User, pk=pk, school=request.user.school, role=User.Role.PARENT)
    if request.method == "POST":
        name = parent.full_name
        parent.delete()
        messages.success(request, f"{name}'s login was removed. The children stay on the roll.")
        return redirect("parents")
    return render(
        request,
        "school/confirm_delete.html",
        {
            "title": f"Remove {parent.full_name}'s login?",
            "text": "They will no longer be able to sign in. The children stay on the roll.",
            "action_label": "Remove parent login",
            "cancel_url": reverse("parent_edit", args=[parent.pk]),
            "cancel_label": "Keep parent login",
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
        Section.objects.filter(school=request.user.school)
        .select_related("class_teacher__user")
        .annotate(student_count=Count("students"))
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
    return render(
        request,
        "school/form.html",
        {
            "title": "Edit section" if editing else "Add section",
            "lede": "Change the class, then save." if editing else "For example, Class 6 A.",
            "form": form,
            "submit_label": "Save section",
            "delete_url": reverse("section_delete", args=[section.pk]) if editing else "",
            "delete_label": "Remove this section" if editing else "",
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
def section_delete(request, pk):
    section = get_object_or_404(Section, pk=pk, school=request.user.school)
    student_count = section.students.count()
    if request.method == "POST":
        if student_count:
            messages.error(
                request,
                f"{section.label} still has {student_count} student"
                f"{'s' if student_count != 1 else ''}. Move them before removing this section.",
            )
            return redirect("section_delete", pk=section.pk)
        label = section.label
        section.delete()
        messages.success(request, f"{label} was removed.")
        return redirect("sections")
    return render(
        request,
        "school/confirm_delete.html",
        {
            "title": f"Remove {section.label}?",
            "text": "Only an empty section can be removed.",
            "action_label": "Remove section",
            "cancel_url": reverse("section_edit", args=[section.pk]),
            "cancel_label": "Keep section",
            "blocked": student_count > 0,
            "blocked_text": (
                f"{section.label} still has {student_count} student"
                f"{'s' if student_count != 1 else ''}. Move them to another section first."
            ),
            "blocked_links": [
                {
                    "url": f"{reverse('students')}?section={section.pk}",
                    "label": "View students",
                }
            ]
            if student_count
            else [],
        },
    )


@role_required(User.Role.TEACHER)
def my_classes(request):
    sections = (
        Section.objects.filter(class_teacher__user=request.user)
        .annotate(student_count=Count("students"))
        .order_by("grade_sort", "name")
    )
    return render(request, "school/my_classes.html", {"sections": sections})


@role_required(User.Role.TEACHER)
def my_class(request, pk):
    section = get_object_or_404(
        Section.objects.select_related("class_teacher__user"),
        pk=pk,
        class_teacher__user=request.user,
    )
    students = section.students.order_by("roll_number", "full_name")
    rows = [
        {
            "pairs": [
                {"label": "Roll number", "value": student.roll_number},
                {
                    "label": "Name",
                    "value": format_html("<span class='cell-strong'>{}</span>", student.full_name),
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
