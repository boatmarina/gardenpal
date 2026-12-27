"""Send email over SMTP: a Gmail account by default, or any other SMTP service.

Settings, all environment variables (set them in Vercel, never in code):
- SMTP_USER: the account that sends, e.g. the app's Gmail address. Turns email on.
- SMTP_PASSWORD: for Gmail, an app password (Google Account > Security > 2-Step Verification >
  App passwords), not the account's normal password.
- SMTP_HOST / SMTP_PORT: default smtp.gmail.com and 587. Change them to use another service.
- EMAIL_FROM: optional sender line, e.g. "GardenPal <address>"; defaults to "GardenPal <SMTP_USER>".
- ADMIN_EMAIL: where admin notices (privacy requests) go; defaults to SMTP_USER.
"""

import logging
import os
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

log = logging.getLogger(__name__)


def _env(name, default=""):
    return os.environ.get(name, "").strip() or default


def user_email_enabled():
    """True when the app can send email (to users and to the admin)."""
    return bool(_env("SMTP_USER") and _env("SMTP_PASSWORD"))


def admin_email_enabled():
    return user_email_enabled()


def _sender():
    return _env("EMAIL_FROM") or formataddr(("GardenPal", _env("SMTP_USER")))


def _send(sender, to, subject, text, reply_to=None):
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain=_env("SMTP_USER").rpartition("@")[2] or None)
    if reply_to:
        msg["Reply-To"] = reply_to
    msg.set_content(text)
    try:
        with smtplib.SMTP(_env("SMTP_HOST", "smtp.gmail.com"), int(_env("SMTP_PORT", "587")), timeout=10) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            smtp.login(_env("SMTP_USER"), _env("SMTP_PASSWORD"))
            smtp.send_message(msg)
    except (OSError, smtplib.SMTPException, ValueError) as exc:
        log.warning("Email not sent: %s", exc)
        return False
    return True


def send_to_user(to, subject, text):
    """Email a user. Returns True if the mail server accepted it."""
    if not user_email_enabled() or not to:
        return False
    return _send(_sender(), to, subject, text)


def send_to_admin(subject, text, reply_to=None):
    """Email the app's admin (ADMIN_EMAIL, or the sending account). Returns True if accepted."""
    if not admin_email_enabled():
        return False
    return _send(_sender(), _env("ADMIN_EMAIL") or _env("SMTP_USER"), subject, text, reply_to=reply_to)
