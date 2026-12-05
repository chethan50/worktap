"""Outbound SMS and email delivery for WorkTap.

Backends are chosen with environment variables so the app runs locally with no
accounts, and switches to a real provider in production:

    SMS_BACKEND=console | twilio | msg91      (default: console)
    WHATSAPP_BACKEND=console | twilio         (default: console)
    EMAIL_BACKEND=console | smtp              (default: console)

The console backends never send anything: they log the message and keep it in
``OUTBOX`` (used by tests). Only standard-library HTTP/SMTP is used, so no extra
dependencies are needed.
"""

import base64
import json
import logging
import os
import re
import smtplib
import urllib.parse
import urllib.request
from email.message import EmailMessage

logger = logging.getLogger("worktap.notifications")

# Messages captured by the console backends: dicts with channel, to, body.
OUTBOX = []
OUTBOX_LIMIT = 200


class DeliveryError(Exception):
    """Raised when a provider rejects or cannot be reached."""


def sms_backend():
    return os.environ.get("SMS_BACKEND", "console").strip().lower() or "console"


def whatsapp_backend():
    return os.environ.get("WHATSAPP_BACKEND", "console").strip().lower() or "console"


def email_backend():
    return os.environ.get("EMAIL_BACKEND", "console").strip().lower() or "console"


def _record(channel, to, body, **extra):
    OUTBOX.append({"channel": channel, "to": to, "body": body, **extra})
    del OUTBOX[:-OUTBOX_LIMIT]


def _post(url, data, headers, timeout=10):
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = response.read().decode("utf-8") or "{}"
    except Exception as error:
        raise DeliveryError(f"Provider request failed: {error}") from error
    try:
        return json.loads(payload)
    except ValueError:
        return {}


def send_sms(to, body, otp=None):
    """Send an SMS to an E.164 number. `otp` lets OTP-template providers fill the code."""
    backend = sms_backend()
    if backend == "console":
        _record("sms", to, body, otp=otp)
        logger.warning("[console SMS] to %s: %s", to, body)
        return
    if backend == "twilio":
        fields = {"To": to, "Body": body}
        if os.environ.get("TWILIO_MESSAGING_SERVICE_SID"):
            fields["MessagingServiceSid"] = os.environ["TWILIO_MESSAGING_SERVICE_SID"]
        else:
            fields["From"] = os.environ["TWILIO_FROM_NUMBER"]
        _twilio_message(fields)
        return
    if backend == "msg91":
        # India: OTP SMS must use a DLT-approved template; MSG91 fills ##OTP## itself.
        if otp is None:
            raise DeliveryError("MSG91 backend only supports OTP messages.")
        params = urllib.parse.urlencode({
            "template_id": os.environ["MSG91_TEMPLATE_ID"],
            "mobile": re.sub(r"\D", "", to),
            "otp": otp,
        })
        result = _post(
            f"https://control.msg91.com/api/v5/otp?{params}",
            b"{}",
            {"authkey": os.environ["MSG91_AUTH_KEY"], "Content-Type": "application/json"},
        )
        if str(result.get("type", "")).lower() == "error":
            raise DeliveryError(f"MSG91 rejected the message: {result.get('message', 'unknown error')}")
        return
    raise DeliveryError(f"Unknown SMS_BACKEND '{backend}'.")


def _twilio_message(fields):
    sid = os.environ["TWILIO_ACCOUNT_SID"]
    token = os.environ["TWILIO_AUTH_TOKEN"]
    auth = base64.b64encode(f"{sid}:{token}".encode()).decode()
    _post(
        f"https://api.twilio.com/2010-04-01/Accounts/{urllib.parse.quote(sid)}/Messages.json",
        urllib.parse.urlencode(fields).encode(),
        {"Authorization": f"Basic {auth}", "Content-Type": "application/x-www-form-urlencoded"},
    )


def send_whatsapp(to, body):
    """Send a WhatsApp message to an E.164 number.

    Note: WhatsApp only allows free-form business messages within 24 hours of the
    user's last message; outside that window Meta requires pre-approved templates
    (configure them as Twilio Content templates in production).
    """
    backend = whatsapp_backend()
    if backend == "console":
        _record("whatsapp", to, body)
        logger.warning("[console WhatsApp] to %s: %s", to, body)
        return
    if backend == "twilio":
        _twilio_message({
            "To": f"whatsapp:{to}",
            "From": f"whatsapp:{os.environ['TWILIO_WHATSAPP_FROM']}",
            "Body": body,
        })
        return
    raise DeliveryError(f"Unknown WHATSAPP_BACKEND '{backend}'.")


def email_is_configured():
    """True when emails can actually reach people (not just the console)."""
    return email_backend() == "smtp" and bool(os.environ.get("SMTP_HOST"))


def send_email(to, subject, body):
    backend = email_backend()
    if backend == "console":
        _record("email", to, body, subject=subject)
        logger.warning("[console email] to %s: %s | %s", to, subject, body)
        return
    if backend == "smtp":
        message = EmailMessage()
        message["From"] = os.environ.get("SMTP_FROM", os.environ.get("SMTP_USER", "no-reply@localhost"))
        message["To"] = to
        message["Subject"] = subject
        message.set_content(body)
        host = os.environ["SMTP_HOST"]
        port = int(os.environ.get("SMTP_PORT", "587"))
        try:
            with smtplib.SMTP(host, port, timeout=10) as server:
                if os.environ.get("SMTP_STARTTLS", "1") != "0":
                    server.starttls()
                if os.environ.get("SMTP_USER"):
                    server.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
                server.send_message(message)
        except Exception as error:
            raise DeliveryError(f"Email delivery failed: {error}") from error
        return
    raise DeliveryError(f"Unknown EMAIL_BACKEND '{backend}'.")
