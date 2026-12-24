"""Load privacy/consent strings by language code (English now; hi/kn ready)."""

from __future__ import annotations

from importlib import import_module


def strings(language: str = "en") -> dict:
    lang = (language or "en").split("-")[0].lower()
    try:
        mod = import_module(f"school.i18n.privacy_{lang}")
    except ModuleNotFoundError:
        mod = import_module("school.i18n.privacy_en")
    return dict(mod.STRINGS)


def default_notice_version(language: str = "en") -> str:
    lang = (language or "en").split("-")[0].lower()
    try:
        mod = import_module(f"school.i18n.privacy_{lang}")
    except ModuleNotFoundError:
        mod = import_module("school.i18n.privacy_en")
    return mod.NOTICE_VERSION


def default_notice_body(language: str = "en") -> str:
    lang = (language or "en").split("-")[0].lower()
    try:
        mod = import_module(f"school.i18n.privacy_{lang}")
    except ModuleNotFoundError:
        mod = import_module("school.i18n.privacy_en")
    return getattr(mod, "DEFAULT_NOTICE_BODY", "")
