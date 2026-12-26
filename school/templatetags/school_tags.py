import re
from pathlib import Path

from django import template
from django.utils.safestring import mark_safe

register = template.Library()
ICON_DIR = Path(__file__).resolve().parent.parent / "icons"
_NAME = re.compile(r"[a-z0-9-]+")
_CLASS = re.compile(r"[A-Za-z0-9 _-]+")


@register.simple_tag
def icon(name, css="icon"):
    if not _NAME.fullmatch(name or ""):
        return ""
    if not _CLASS.fullmatch(css or ""):
        css = "icon"
    path = ICON_DIR / f"{name}.svg"
    try:
        svg = path.read_text()
    except OSError:
        return ""
    svg = re.sub(
        r"<svg\b",
        f'<svg class="{css}" aria-hidden="true" focusable="false"',
        svg,
        count=1,
    )
    return mark_safe(svg)  # nosec B308 B703 — name allowlisted; SVG files are ours on disk


@register.filter
def initials(name):
    """Up to two letters for the round badge beside a name."""
    words = re.sub(r"<[^>]*>", "", str(name or "")).split()
    return "".join(word[0] for word in words[:1] + words[1:][-1:]).upper()


@register.filter
def badge_tone(name):
    """A steady colour number from 1 to 5, so one person always looks the same."""
    return sum(map(ord, re.sub(r"<[^>]*>", "", str(name or "")))) % 5 + 1
