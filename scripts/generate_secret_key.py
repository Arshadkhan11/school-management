#!/usr/bin/env python3
"""Write a random DJANGO_SECRET_KEY into .env (gitignored). Does not print the value."""

import secrets
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / ".env"
KEY_NAME = "DJANGO_SECRET_KEY"
DEFAULTS = {
    "DJANGO_DEBUG": "1",
    "ALLOWED_HOSTS": "localhost,127.0.0.1,.localhost",
    "BASE_DOMAIN": "localhost",
}


def main():
    secret = secrets.token_urlsafe(50)
    values = {}
    order = []
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in line:
                order.append(("raw", line))
                continue
            name, _, value = line.partition("=")
            name = name.removeprefix("export ").strip()
            if name == KEY_NAME:
                continue
            values[name] = value
            order.append(("kv", name))
    values[KEY_NAME] = secret
    for name, value in DEFAULTS.items():
        values.setdefault(name, value)

    lines = []
    seen = set()
    for kind, payload in order:
        if kind == "raw":
            lines.append(payload)
            continue
        name = payload
        if name in seen:
            continue
        seen.add(name)
        lines.append(f"{name}={values[name]}")
    if KEY_NAME not in seen:
        lines.insert(0, f"{KEY_NAME}={secret}")
        seen.add(KEY_NAME)
    for name, value in DEFAULTS.items():
        if name not in seen:
            lines.append(f"{name}={value}")
    while lines and lines[-1] == "":
        lines.pop()
    lines.append("")
    ENV_PATH.write_text("\n".join(lines), encoding="utf-8")
    print(f"Wrote {KEY_NAME} (and local defaults if missing) to {ENV_PATH}. Value not printed.")


if __name__ == "__main__":
    main()
