"""Outgoing email over SMTP (used to send personal access keys)."""

import asyncio
import logging
import smtplib
import ssl
from email.message import EmailMessage

from app.config import Settings

log = logging.getLogger(__name__)
TIMEOUT_S = 20


class MailError(Exception):
    """Message is safe to show the user."""


class Mailer:
    def __init__(self, settings: Settings):
        self.s = settings

    @property
    def configured(self) -> bool:
        return bool(self.s.smtp_host and self.s.smtp_from)

    async def send(self, to: str, subject: str, text: str, html: str | None = None) -> None:
        if not self.configured:
            raise MailError("Email isn't set up on this server.")
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = self.s.smtp_from, to, subject
        msg.set_content(text)
        if html:
            msg.add_alternative(html, subtype="html")
        await asyncio.to_thread(self._send_sync, msg)

    def _send_sync(self, msg: EmailMessage) -> None:
        s = self.s
        try:
            if s.smtp_security == "ssl":
                server: smtplib.SMTP = smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, timeout=TIMEOUT_S, context=ssl.create_default_context())
            else:
                server = smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=TIMEOUT_S)
            with server:
                if s.smtp_security == "starttls":
                    server.starttls(context=ssl.create_default_context())
                if s.smtp_user:
                    server.login(s.smtp_user, s.smtp_password)
                server.send_message(msg)
        except smtplib.SMTPAuthenticationError as exc:
            log.error("SMTP sign-in rejected: %s", exc.smtp_code)
            raise MailError("The mail server rejected its sign-in. Check SMTP_USER and SMTP_PASSWORD.") from exc
        except smtplib.SMTPRecipientsRefused as exc:
            raise MailError("The mail server refused that email address.") from exc
        except (smtplib.SMTPException, OSError) as exc:
            log.error("SMTP send failed: %s", type(exc).__name__)
            raise MailError("Couldn't send the email right now. Please try again in a moment.") from exc
