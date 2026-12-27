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

# Why the last send failed, in plain words, for the admin view. Empty after a success.
last_error = ""


def _env(name, default=""):
    return os.environ.get(name, "").strip() or default


def user_email_enabled():
    """True when the app can send email (to users and to the admin)."""
    return bool(_env("SMTP_USER") and _env("SMTP_PASSWORD"))


def admin_email_enabled():
    return user_email_enabled()


def _password():
    """Google shows app passwords in groups of four ("abcd efgh ijkl mnop"); Gmail wants them without spaces."""
    password = _env("SMTP_PASSWORD")
    if _env("SMTP_HOST", "smtp.gmail.com") == "smtp.gmail.com":
        password = password.replace(" ", "")
    return password


def _sender():
    return _env("EMAIL_FROM") or formataddr(("GardenPal", _env("SMTP_USER")))


def _send(sender, to, subject, text, reply_to=None):
    global last_error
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
            smtp.login(_env("SMTP_USER"), _password())
            smtp.send_message(msg)
    except smtplib.SMTPAuthenticationError as exc:
        last_error = f"the mail server refused the login (check SMTP_USER and the app password): {exc}"
    except (OSError, smtplib.SMTPException, ValueError) as exc:
        last_error = f"couldn't send via {_env('SMTP_HOST', 'smtp.gmail.com')}: {type(exc).__name__}: {exc}"
    else:
        last_error = ""
        return True
    log.warning("Email not sent: %s", last_error)
    return False


def send_to_user(to, subject, text):
    """Email a user. Returns True if the mail server accepted it."""
    if not user_email_enabled() or not to:
        return False
    return _send(_sender(), to, subject, text)


def admin_address():
    return _env("ADMIN_EMAIL") or _env("SMTP_USER")


def send_to_admin(subject, text, reply_to=None):
    """Email the app's admin (ADMIN_EMAIL, or the sending account). Returns True if accepted."""
    if not admin_email_enabled():
        return False
    return _send(_sender(), admin_address(), subject, text, reply_to=reply_to)
