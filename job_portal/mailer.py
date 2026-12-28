"""Plain one-off transactional emails (account-request received/approved/
rejected). Same shape as tailorbird-web's app/mailer.py - plain SMTP via
stdlib smtplib, sent as text plus an HTML alternative for the signature.

Kept as its own copy rather than a shared import: this project's own
docs/DEVELOPMENT.md rule is that job-portal's dependency graph stays empty of
tailorbird-web, the same reason accounts.py re-implements the password
hashing instead of importing it.
"""

from __future__ import annotations

import html as html_lib
import imaplib
import logging
import os
import re
import smtplib
import threading
import time
from email.message import EmailMessage
from email.utils import formataddr

from . import config

_log = logging.getLogger("job_portal.mailer")

# iCloud's SMTP (unlike Gmail's) does NOT automatically file a raw smtplib
# send into "Sent Messages" - verified directly against the same account
# tailorbird-web uses (see that project's app/mailer.py for the fuller
# writeup). _append_to_sent below replicates what a real mail client does
# via an explicit IMAP APPEND after sending.
_IMAP_HOST = os.environ.get("IMAP_HOST", "imap.mail.me.com")
_IMAP_PORT = int(os.environ.get("IMAP_PORT", "993"))
_SENT_FOLDER = os.environ.get("SENT_FOLDER", "Sent Messages")

_SIGNATURE = (
    "\n\n---\n"
    "Job Portal by Flockara\n"
    "Part of Soma's Flockara apps"
)

# The brand mark as email clients can draw it: the coral rounded tile with the
# dark italic F, built from a table cell rather than an image so it shows even
# when remote images are blocked. Replaced the old magnifier emoji and blue
# when the logo changed (2026-09-21). Same block as tailorbird-web's mailer.
_SIGNATURE_HTML = """\
<div style="margin-top: 28px; padding-top: 16px; border-top: 1px solid #e5e7eb;">
  <table role="presentation" cellpadding="0" cellspacing="0" border="0" style="border-collapse: collapse;">
    <tr>
      <td width="30" height="30" align="center" valign="middle" style="width: 30px; height: 30px; \
background-color: #FF7B8E; border-radius: 8px; font-family: Arial, Helvetica, sans-serif; font-size: 18px; \
font-weight: 800; font-style: italic; line-height: 30px; color: #1A0A10; text-align: center;">F</td>
      <td style="padding-left: 10px; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, \
sans-serif; font-size: 15px; font-weight: 700; color: #1f2430;">Job Portal \
<span style="font-weight: 400; color: #8a93a3;">by Flockara</span></td>
    </tr>
  </table>
  <div style="font-family: Georgia, 'Times New Roman', serif; font-style: italic; font-size: 14px; \
color: #5b6472; margin-top: 8px;">Part of Soma's Flockara apps</div>
</div>
"""

# Appended after the signature on every email - same footer tailorbird-web's
# own app/mailer.py adds.
_POWERED_BY = "\n\nPowered by Flockara"
_POWERED_BY_HTML = """\
<div style="text-align: center; margin-top: 18px; font-family: -apple-system, BlinkMacSystemFont, \
'Segoe UI', Helvetica, Arial, sans-serif; font-size: 12px; color: #8a93a3;">
  Powered by <a href="https://flockara.com" style="color: #8a93a3;">Flockara</a>
</div>
"""


def _body_html(body: str) -> str:
    paragraphs = [p for p in body.split("\n\n") if p.strip()]
    return "".join(
        f'<p style="margin: 0 0 14px;">{_linkify(html_lib.escape(p)).replace(chr(10), "<br>")}</p>'
        for p in paragraphs
    )


# Real anchors for body links (set password, sign in) instead of leaving each
# client's auto-linker to guess where a URL ends. Runs on already escaped text.
_URL_RE = re.compile(r"https?://[A-Za-z0-9._~:/?#\[\]@!$%&*+,;=-]+")


def _linkify(escaped: str) -> str:
    def repl(m):
        url = m.group(0).rstrip(".,;:")
        tail = m.group(0)[len(url):]
        return f'<a href="{url}" style="color: #D9475F; font-weight: 600;">{url}</a>{tail}'
    return _URL_RE.sub(repl, escaped)


def _html_document(body: str) -> str:
    return (
        '<div style="font-family: -apple-system, BlinkMacSystemFont, \'Segoe UI\', Helvetica, Arial, '
        'sans-serif; font-size: 14px; line-height: 1.6; color: #1f2430; max-width: 560px;">'
        f"{_body_html(body)}{_SIGNATURE_HTML}{_POWERED_BY_HTML}</div>"
    )


def is_configured(cfg: config.Config) -> bool:
    return bool(cfg.smtp_host and cfg.smtp_user and cfg.smtp_password)


def _append_to_sent(cfg: config.Config, raw_message: bytes) -> None:
    """Best-effort copy into the IMAP Sent folder - never allowed to raise,
    since the real send has already succeeded by the time this runs."""
    if not (cfg.smtp_user and cfg.smtp_password):
        return
    try:
        imap = imaplib.IMAP4_SSL(_IMAP_HOST, _IMAP_PORT)
        try:
            imap.login(cfg.smtp_user, cfg.smtp_password)
            # append() does NOT quote the mailbox name itself - a folder name
            # with a space raises a real "Parse Error" without this, verified
            # directly (see tailorbird-web's app/mailer.py for the fuller
            # writeup of that same bug).
            imap.append(
                f'"{_SENT_FOLDER}"', r"(\Seen)",
                imaplib.Time2Internaldate(time.time()), raw_message,
            )
        finally:
            imap.logout()
    except Exception:
        pass


def send(cfg: config.Config, to_email: str, subject: str, body: str) -> None:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr(("Job Portal - Flockara", cfg.smtp_from))
    msg["To"] = to_email
    msg.set_content(body + _SIGNATURE + _POWERED_BY)
    msg.add_alternative(_html_document(body), subtype="html")

    with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=30) as server:
        server.ehlo()
        if cfg.smtp_use_tls:
            server.starttls()
            server.ehlo()
        server.login(cfg.smtp_user, cfg.smtp_password)
        server.send_message(msg)
    _append_to_sent(cfg, msg.as_bytes())


def send_soon(*args, **kwargs) -> None:
    """Fire-and-forget send() on a daemon thread. The iCloud SMTP handshake
    plus the IMAP append-to-Sent is 1-3s of blocking I/O; running it inline in
    a request handler is what makes "request an account", "approve" and
    "reject" feel stuck for a beat. Every caller already treated delivery as
    best-effort, so failures are just logged here."""
    def _run() -> None:
        try:
            send(*args, **kwargs)
        except Exception:  # noqa: BLE001 - best-effort notification, never surfaced
            _log.exception("background email send failed")
    threading.Thread(target=_run, name="mailer-send", daemon=True).start()
