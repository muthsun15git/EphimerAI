"""Text of the emails the app sends. Each builder returns (subject, plain text, html)."""

from html import escape

SIGN_IN_HINT = "Keep this key private: anyone who has it can sign in as you. If you lose it, use \"Lost your key?\" on the sign-in page."


def _wrap(title: str, paragraphs: list[str], key: str | None, link: str) -> str:
    body = "".join(f"<p style='margin:0 0 14px'>{escape(p)}</p>" for p in paragraphs)
    key_block = (f"<p style='margin:18px 0;padding:14px 18px;background:#0b1220;color:#22d3ee;font:600 20px/1.2 ui-monospace,Menlo,Consolas,monospace;"
                 f"letter-spacing:.04em;border-radius:10px;text-align:center'>{escape(key)}</p>") if key else ""
    return (f"<div style='font:15px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;color:#111;max-width:520px;margin:0 auto;padding:24px'>"
            f"<h2 style='margin:0 0 16px'>{escape(title)}</h2>{body}{key_block}"
            f"<p style='margin:18px 0'><a href='{escape(link)}' style='color:#0891b2'>Open EphimerAI</a></p></div>")


def key_email(name: str, key: str, public_url: str, *, reason: str = "register") -> tuple[str, str, str]:
    first = name.split()[0] if name else "there"
    intro = {
        "register": "Your EphimerAI account is ready. Here is your personal access key:",
        "recover": "You asked for a new access key. Here it is (your old key no longer works):",
        "rotate": "You asked for a new access key. Here it is (your old key no longer works):",
    }[reason]
    subject = "Your EphimerAI access key"
    paras = [f"Hi {first},", intro]
    text = f"Hi {first},\n\n{intro}\n\n    {key}\n\n{SIGN_IN_HINT}\n\nSign in: {public_url}\n"
    html = _wrap(subject, paras + [SIGN_IN_HINT], key, public_url)
    return subject, text, html


def already_registered_email(name: str, public_url: str) -> tuple[str, str, str]:
    subject = "Someone tried to create an EphimerAI account with your email"
    para = ("An account for this email address already exists, so nothing was changed and your key still works. "
            "If it was you, sign in with your key, or use \"Lost your key?\" on the sign-in page to get a new one. "
            "If it wasn't you, you can ignore this email.")
    text = f"Hi,\n\n{para}\n\nSign in: {public_url}\n"
    return subject, text, _wrap(subject, [para], None, public_url)
