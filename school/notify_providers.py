"""Email providers for notification deliveries.

Credentials come only from the environment. Never log secrets or full addresses
beyond a masked local-part for ops (we log delivery id + status only).
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass

logger = logging.getLogger("karobapaar.notify")


def mask_email(address: str) -> str:
    """Mask an email for logs/files: a***@example.com (never the full address)."""
    address = (address or "").strip()
    if not address or "@" not in address:
        return "***"
    local, _, domain = address.partition("@")
    if not local:
        return f"***@{domain}"
    return f"{local[0]}***@{domain}"


_EMAIL_IN_TEXT = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def scrub_emails(text: str) -> str:
    return _EMAIL_IN_TEXT.sub(lambda m: mask_email(m.group(0)), text or "")


@dataclass
class SendResult:
    ok: bool
    provider_message_id: str = ""
    error: str = ""


class EmailProvider:
    """Extension point: WhatsApp/push providers can mirror this interface later."""

    def send(
        self,
        *,
        to_email: str,
        subject: str,
        body: str,
        school_slug: str,
        idempotency_key: str = "",
    ) -> SendResult:
        raise NotImplementedError


class ConsoleEmailProvider(EmailProvider):
    """Dev/test backend: write to a log file under NOTIFY_EMAIL_FILE or stdout."""

    def __init__(self, path=None):
        self.path = path
        self._seen = set()  # process-local idempotency for crash/retry tests

    def send(
        self,
        *,
        to_email: str,
        subject: str,
        body: str,
        school_slug: str,
        idempotency_key: str = "",
    ) -> SendResult:
        if idempotency_key and idempotency_key in self._seen:
            return SendResult(ok=True, provider_message_id=f"console-dedup:{idempotency_key[:40]}")
        masked = mask_email(to_email)
        # Never write the full address; body may contain first names only by design.
        line = (
            f"[notify-email] school={school_slug} to={masked} "
            f"subject={subject!r}\n{scrub_emails(body)}\n---\n"
        )
        if self.path:
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line)
        else:
            logger.info("console_email school=%s subject=%s to=%s", school_slug, subject, masked)
        if idempotency_key:
            self._seen.add(idempotency_key)
        return SendResult(ok=True, provider_message_id="console")


class SESEmailProvider(EmailProvider):
    """Amazon SES via boto3. Region and credentials from the environment."""

    def __init__(self):
        self.region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "ap-south-1"
        self.from_email = os.environ.get("NOTIFY_EMAIL_FROM", "").strip()
        if not self.from_email:
            raise RuntimeError("NOTIFY_EMAIL_FROM is required for SES")

    def send(
        self,
        *,
        to_email: str,
        subject: str,
        body: str,
        school_slug: str,
        idempotency_key: str = "",
    ) -> SendResult:
        import boto3
        from botocore.exceptions import BotoCoreError, ClientError

        client = boto3.client("ses", region_name=self.region)
        try:
            # Do not log to_email. Tags carry only the opaque outbox key.
            kwargs = {
                "Source": self.from_email,
                "Destination": {"ToAddresses": [to_email]},
                "Message": {
                    "Subject": {"Data": subject, "Charset": "UTF-8"},
                    "Body": {"Text": {"Data": body, "Charset": "UTF-8"}},
                },
            }
            if idempotency_key:
                kwargs["Tags"] = [{"Name": "outbox_key", "Value": idempotency_key[:256]}]
            resp = client.send_email(**kwargs)
            mid = (resp or {}).get("MessageId") or ""
            return SendResult(ok=True, provider_message_id=mid[:120])
        except (BotoCoreError, ClientError) as exc:
            # Do not include addresses or message body in the stored error.
            return SendResult(ok=False, error=exc.__class__.__name__[:200])


class BrevoEmailProvider(EmailProvider):
    """Brevo over HTTPS. Works on DigitalOcean, which blocks the usual email ports."""

    URL = "https://api.brevo.com/v3/smtp/email"

    def __init__(self):
        self.api_key = os.environ.get("BREVO_API_KEY", "").strip()
        self.from_email = os.environ.get("NOTIFY_EMAIL_FROM", "").strip()
        if not self.api_key or not self.from_email:
            raise RuntimeError("BREVO_API_KEY and NOTIFY_EMAIL_FROM are required for Brevo")

    def send(
        self,
        *,
        to_email: str,
        subject: str,
        body: str,
        school_slug: str,
        idempotency_key: str = "",
    ) -> SendResult:
        sender = {"email": self.from_email}
        brand = os.environ.get("BRAND_NAME", "").strip()
        if brand:
            sender["name"] = brand
        request = urllib.request.Request(
            self.URL,
            data=json.dumps(
                {
                    "sender": sender,
                    # No open or click tracking on messages about children or passwords.
                    "to": [{"email": to_email, "contactPixelTrackingConsent": False}],
                    "subject": subject,
                    "textContent": body,
                }
            ).encode(),
            headers={
                "api-key": self.api_key,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:  # nosec B310 — fixed https URL
                answer = response.read()
        except urllib.error.HTTPError as exc:
            # Status only: the reply can repeat the address we sent to.
            return SendResult(ok=False, error=f"brevo_http_{exc.code}")
        except OSError as exc:
            return SendResult(ok=False, error=f"brevo_{exc.__class__.__name__}"[:200])
        try:
            message_id = str(json.loads(answer).get("messageId") or "")
        except (ValueError, AttributeError):
            message_id = ""  # accepted all the same
        return SendResult(ok=True, provider_message_id=message_id[:120])


def get_email_provider() -> EmailProvider:
    backend = (os.environ.get("NOTIFY_EMAIL_BACKEND") or "console").strip().lower()
    if backend == "ses":
        return SESEmailProvider()
    if backend == "brevo":
        return BrevoEmailProvider()
    path = os.environ.get("NOTIFY_EMAIL_FILE", "").strip() or None
    return ConsoleEmailProvider(path=path)
