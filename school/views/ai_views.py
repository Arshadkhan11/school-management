"""The teacher's Ask AI page."""

from django.http import Http404
from django.shortcuts import render

from ..access import role_required
from ..ai import MAX_QUESTION, AskError, ai_on_for, ask, questions_left
from ..models import User

IDEAS = (
    "Who in my class has been absent several days in a row?",
    "Whose marks fell since the last exam?",
    "What are my lessons tomorrow?",
    "Draft a note to parents about bringing art supplies on Friday",
)


@role_required(User.Role.TEACHER)
def ask_ai(request):
    if not ai_on_for(request.user):
        raise Http404
    context = {"question": "", "max_question": MAX_QUESTION, "ideas": IDEAS}
    if request.method == "POST":
        context["question"] = request.POST.get("question", "")
        try:
            context["answer"] = ask(request.user, context["question"])
        except AskError as exc:
            context["problem"] = str(exc)
    context["left"] = questions_left(request.user.school)
    # Answers name children, so no browser or proxy may keep a copy.
    template = "school/_ask_answer.html" if request.headers.get("HX-Request") else "school/ask_ai.html"
    response = render(request, template, context)
    response["Cache-Control"] = "no-store"
    return response
