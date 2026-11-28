"""Email providers for notification deliveries.

Credentials come only from the environment. Never log secrets or full addresses
beyond what is needed for ops (we log delivery id + status only).
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

logger = logging.getLogger("karobapaar.notify")


@dataclass
class SendResult:
    ok: bool
    provider_message_id: str = ""
    error: str = ""


class EmailProvider:
    """Extension point: WhatsApp/push providers can mirror this interface later."""

    def send(self, *, to_email: str, subject: str, body: str, school_slug: str) -> SendResult:
        raise NotImplementedError


class ConsoleEmailProvider(EmailProvider):
    """Dev/test backend: write to a log file under BASE_DIR/tmp or stdout."""

    def __init__(self, path=None):
        self.path = path

    def send(self, *, to_email: str, subject: str, body: str, school_slug: str) -> SendResult:
        line = f"[notify-email] school={school_slug} to={to_email!r} subject={subject!r}\n{body}\n---\n"
        if self.path:
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line)
        else:
            logger.info("console_email school=%s subject=%s", school_slug, subject)
        return SendResult(ok=True, provider_message_id="console")


class SESEmailProvider(EmailProvider):
    """Amazon SES via boto3. Region and credentials from the environment."""

    def __init__(self):
        self.region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "ap-south-1"
        self.from_email = os.environ.get("NOTIFY_EMAIL_FROM", "").strip()
        if not self.from_email:
            raise RuntimeError("NOTIFY_EMAIL_FROM is required for SES")

    def send(self, *, to_email: str, subject: str, body: str, school_slug: str) -> SendResult:
        import boto3
        from botocore.exceptions import BotoCoreError, ClientError

        client = boto3.client("ses", region_name=self.region)
        try:
            resp = client.send_email(
                Source=self.from_email,
                Destination={"ToAddresses": [to_email]},
                Message={
                    "Subject": {"Data": subject, "Charset": "UTF-8"},
                    "Body": {"Text": {"Data": body, "Charset": "UTF-8"}},
                },
            )
            mid = (resp or {}).get("MessageId") or ""
            return SendResult(ok=True, provider_message_id=mid[:120])
        except (BotoCoreError, ClientError) as exc:
            # Do not include addresses or message body in the stored error.
            return SendResult(ok=False, error=exc.__class__.__name__[:200])


def get_email_provider() -> EmailProvider:
    backend = (os.environ.get("NOTIFY_EMAIL_BACKEND") or "console").strip().lower()
    if backend == "ses":
        return SESEmailProvider()
    path = os.environ.get("NOTIFY_EMAIL_FILE", "").strip() or None
    return ConsoleEmailProvider(path=path)
