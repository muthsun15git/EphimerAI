"""Send one test email with the SMTP settings from .env, to confirm they work. Never prints the password.

Run from backend/:  python scripts/send_test_mail.py you@example.com
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings  # noqa: E402
from app.mailer import MailError, Mailer  # noqa: E402


async def main(to: str) -> int:
    s = Settings()
    mailer = Mailer(s)
    if not mailer.configured:
        print("SMTP isn't set up: add SMTP_HOST and SMTP_FROM (and SMTP_USER / SMTP_PASSWORD) to .env.")
        return 1
    print(f"Sending via {s.smtp_host}:{s.smtp_port} ({s.smtp_security}) as {s.smtp_user or '(no login)'}, from {s.smtp_from} ...")
    try:
        await mailer.send(
            to, "EphimerAI test email",
            "This is a test from EphimerAI. If you can read it, access keys can be emailed from this server.\n",
            "<p>This is a test from <b>EphimerAI</b>. If you can read it, access keys can be emailed from this server.</p>",
        )
    except MailError as exc:
        print(f"FAILED: {exc}")
        return 1
    print(f"Sent. Check the inbox of {to} (and its spam folder).")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2 or "@" not in sys.argv[1]:
        sys.exit("usage: python scripts/send_test_mail.py you@example.com")
    sys.exit(asyncio.run(main(sys.argv[1])))
