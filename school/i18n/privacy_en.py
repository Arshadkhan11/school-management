"""English privacy/consent strings (plain language).

Hindi and Kannada can add sibling modules (`privacy_hi.py`, `privacy_kn.py`)
with the same keys. Callers load via ``school.i18n.privacy.strings(lang)``.
"""

STRINGS = {
    "notice_title_default": "How we use school information",
    "draft_banner": "DRAFT — to be reviewed by the school's lawyer. This is not legal advice.",
    "consent_heading": "Please read and accept before you continue",
    "consent_lede": (
        "Your school uses this app to run day-to-day office work. "
        "A parent or guardian must agree before you can see a child's information here. "
        "Children under 18 do not get their own login."
    ),
    "purpose_core_label": "Core school service (required)",
    "purpose_core_help": (
        "Attendance, timetable, leave, announcements, and report cards for your child. "
        "Without this, the office cannot show your child's pages in the app."
    ),
    "purpose_whatsapp_label": "WhatsApp updates (optional)",
    "purpose_whatsapp_help": "Short updates on WhatsApp if the school turns this on later. Off by default.",
    "purpose_ai_label": "AI features (optional)",
    "purpose_ai_help": (
        "If the school turns this on, teachers can ask an AI helper about the records they already see. "
        "Your child's name, attendance, marks and leave dates may then be sent to the AI company "
        "(Anthropic) to write the answer. Off by default. Nothing is sent unless you agree."
    ),
    "accept_button": "I have read this and I agree",
    "history_heading": "Your consent history",
    "withdraw_optional": "Turn off",
    "withdraw_required_help": (
        "Turning off the core school service means you will not see your child's pages here. "
        "Please contact the school office if you need to stop using the app."
    ),
    "office_contact": "Contact the school office",
    "given_by_note": "Consent is given by the parent or guardian, not by the child.",
}


# Change this whenever the text below changes, so schools can publish it and parents choose again.
NOTICE_VERSION = "1.1-draft"

DEFAULT_NOTICE_BODY = """\
DRAFT — to be reviewed by the school's lawyer. This is not legal advice.

What this notice covers
This app helps your school keep attendance, timetables, leave, announcements, and report cards.
The school decides what is recorded. The company that runs the software stores it safely for the school.

Who can see information
Teachers and office staff at your school see what they need for their job.
Parents and guardians see only their own children's information.
The tech team may look up records when the school asks for help. They keep a record of those checks.

Children
Students under 18 do not get their own login. A parent or guardian agrees on their behalf.

Choices
The core school service is needed to use the app for your child.
Optional choices (such as WhatsApp or AI features) stay off unless you turn them on.
If you agree to AI features, a teacher's question about your child may be answered with help from an
AI company (Anthropic). It receives your child's name, attendance, marks and leave dates for that answer.

How long we keep information
The school and the software keep records while the school uses the service, and for a retention period
after that (see the school's agreement). Backups age out on that same schedule.

Your rights
You can ask the school for a copy of your child's information, or ask for it to be corrected or deleted.
The school may need a written request. Some records may stay in anonymised form for reports.

Contact
Write to the school office first. For product support, use the support email shown in the app footer.
"""
