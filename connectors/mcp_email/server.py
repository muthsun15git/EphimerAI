"""MCP server: email via the Gmail API (OAuth2) or any IMAP/SMTP mailbox.

The server holds no credentials. Every call carries the requesting user's own
credentials in the MCP request `_meta` under "ephimerai/credentials":

  {"mode": "gmail", "access_token": "..."}
  {"mode": "imap", "imap_host": "...", "imap_port": 993, "username": "...", "password": "...",
   "smtp_host": "...", "smtp_port": 465, "from_address": "..."}

`send_email` changes external state; the assistant backend requires the user to
approve it in the UI before it is ever called.

Run standalone:  python connectors/mcp_email/server.py   (stdio transport)
"""

import asyncio
import base64
import email
import email.policy
import html
import imaplib
import os
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr
from typing import Any

import httpx
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

GMAIL_API = os.environ.get("EPHIMERAI_GMAIL_API_BASE", "https://gmail.googleapis.com/gmail/v1").rstrip("/")
MAX_BODY_CHARS = 6000
CREDS_KEY = "ephimerai/credentials"

mcp = MCPServer(
    "ephimerai-email",
    instructions="Search, read, draft and send email from the user's own mailbox (Gmail or IMAP/SMTP).",
)


# ---------------------------------------------------------------- helpers


def _creds(ctx: Context) -> dict[str, Any]:
    meta = ctx.request_context.meta or {}
    creds = meta.get(CREDS_KEY)
    if not isinstance(creds, dict) or creds.get("mode") not in ("gmail", "imap"):
        raise ToolError("Email is not connected. Connect Gmail or an IMAP mailbox in Settings.")
    return creds


def _html_to_text(markup: str) -> str:
    markup = re.sub(r"(?is)<(script|style).*?</\1>", " ", markup)
    markup = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", markup)
    return html.unescape(re.sub(r"<[^>]+>", " ", markup))


def _clean(text: str) -> str:
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    return text if len(text) <= MAX_BODY_CHARS else text[:MAX_BODY_CHARS] + "\n[... truncated]"


def _addresses(value: str) -> list[str]:
    found = [addr for _name, addr in getaddresses([value]) if "@" in addr]
    if not found:
        raise ToolError(f"No valid email address in '{value}'.")
    return found


def _build_message(
    sender: str, to: str, subject: str, body: str, cc: str | None, in_reply_to: str | None, references: str | None
) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = ", ".join(_addresses(to))
    if cc:
        msg["Cc"] = ", ".join(_addresses(cc))
    msg["Subject"] = subject
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = f"{references} {in_reply_to}".strip() if references else in_reply_to
    msg.set_content(body)
    return msg


# ---------------------------------------------------------------- Gmail


class Gmail:
    def __init__(self, access_token: str, transport: httpx.AsyncBaseTransport | None = None):
        self.http = httpx.AsyncClient(
            base_url=GMAIL_API, headers={"Authorization": f"Bearer {access_token}"}, timeout=30, transport=transport
        )

    async def __aenter__(self) -> "Gmail":
        return self

    async def __aexit__(self, *_exc) -> None:
        await self.http.aclose()

    async def _get(self, path: str, **params: Any) -> dict[str, Any]:
        resp = await self.http.get(path, params=params)
        return self._check(resp)

    @staticmethod
    def _check(resp: httpx.Response) -> dict[str, Any]:
        if resp.status_code == 401:
            raise ToolError("Gmail rejected the access token. Reconnect Gmail in Settings.")
        if resp.status_code == 403:
            raise ToolError("Gmail denied access (missing permission scope). Reconnect Gmail in Settings.")
        if resp.status_code == 404:
            raise ToolError("That email or thread was not found.")
        if resp.status_code >= 400:
            raise ToolError(f"Gmail API error {resp.status_code}: {resp.text[:200]}")
        return resp.json()

    async def search(self, query: str, max_results: int) -> list[dict[str, Any]]:
        listing = await self._get("/users/me/messages", q=query, maxResults=max_results)
        ids = [m["id"] for m in listing.get("messages", [])]

        async def meta(mid: str) -> dict[str, Any]:
            data = await self.http.get(
                f"/users/me/messages/{mid}",
                params=[("format", "metadata"), *[("metadataHeaders", h) for h in ("From", "To", "Subject", "Date")]],
            )
            m = self._check(data)
            headers = {h["name"].lower(): h["value"] for h in m.get("payload", {}).get("headers", [])}
            return {
                "id": m["id"], "thread_id": m.get("threadId"), "from": headers.get("from"),
                "to": headers.get("to"), "subject": headers.get("subject"), "date": headers.get("date"),
                "snippet": html.unescape(m.get("snippet", "")), "unread": "UNREAD" in m.get("labelIds", []),
            }

        return list(await asyncio.gather(*(meta(i) for i in ids)))

    async def read_thread(self, thread_id: str) -> dict[str, Any]:
        thread = await self._get(f"/users/me/threads/{thread_id}", format="full")
        messages = []
        for m in thread.get("messages", []):
            payload = m.get("payload", {})
            headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}
            messages.append({
                "id": m["id"], "from": headers.get("from"), "to": headers.get("to"), "cc": headers.get("cc"),
                "date": headers.get("date"), "subject": headers.get("subject"),
                "body": _clean(self._body(payload)),
            })
        return {"thread_id": thread_id, "messages": messages}

    @classmethod
    def _body(cls, part: dict[str, Any]) -> str:
        plain, rich = [], []

        def walk(p: dict[str, Any]) -> None:
            mime = p.get("mimeType", "")
            data = p.get("body", {}).get("data")
            if data and mime == "text/plain":
                plain.append(base64.urlsafe_b64decode(data + "===").decode("utf-8", "replace"))
            elif data and mime == "text/html":
                rich.append(_html_to_text(base64.urlsafe_b64decode(data + "===").decode("utf-8", "replace")))
            for child in p.get("parts", []) or []:
                walk(child)

        walk(part)
        return "\n".join(plain) if plain else "\n".join(rich)

    async def send(self, to: str, subject: str, body: str, cc: str | None, thread_id: str | None) -> dict[str, Any]:
        profile = await self._get("/users/me/profile")
        in_reply_to = references = None
        if thread_id:
            thread = await self._get(f"/users/me/threads/{thread_id}", format="metadata")
            last = (thread.get("messages") or [{}])[-1]
            headers = {h["name"].lower(): h["value"] for h in last.get("payload", {}).get("headers", [])}
            in_reply_to, references = headers.get("message-id"), headers.get("references")
        msg = _build_message(profile["emailAddress"], to, subject, body, cc, in_reply_to, references)
        payload: dict[str, Any] = {"raw": base64.urlsafe_b64encode(msg.as_bytes()).decode()}
        if thread_id:
            payload["threadId"] = thread_id
        sent = self._check(await self.http.post("/users/me/messages/send", json=payload))
        return {"sent": True, "id": sent.get("id"), "thread_id": sent.get("threadId"), "from": profile["emailAddress"]}


# ---------------------------------------------------------------- IMAP / SMTP


def _imap_connect(c: dict[str, Any]) -> imaplib.IMAP4:
    host, port = c["imap_host"], int(c.get("imap_port") or 993)
    try:
        conn = imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(), timeout=30)
        conn.login(c["username"], c["password"])
    except imaplib.IMAP4.error as exc:
        raise ToolError(f"IMAP login failed: {exc}. Check the mailbox settings.") from exc
    except OSError as exc:
        raise ToolError(f"Could not reach IMAP server {host}:{port} ({exc}).") from exc
    return conn


def _imap_search(c: dict[str, Any], query: str, max_results: int) -> list[dict[str, Any]]:
    conn = _imap_connect(c)
    try:
        conn.select("INBOX", readonly=True)
        if not query:
            criteria = ["ALL"]
        elif "gmail" in c["imap_host"]:
            criteria = ["X-GM-RAW", f'"{query}"']
        else:
            criteria = ["TEXT", f'"{query}"']
        status, data = conn.uid("SEARCH", None, *criteria)
        if status != "OK":
            raise ToolError(f"IMAP search failed: {data!r}")
        uids = data[0].split()[-max_results:][::-1]
        results = []
        for uid in uids:
            status, parts = conn.uid("FETCH", uid, "(FLAGS BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE)])")
            if status != "OK" or not parts or not isinstance(parts[0], tuple):
                continue
            headers = email.message_from_bytes(parts[0][1], policy=email.policy.default)
            flags = parts[0][0].decode(errors="replace")
            results.append({
                "id": uid.decode(), "thread_id": uid.decode(), "from": str(headers.get("from", "")),
                "to": str(headers.get("to", "")), "subject": str(headers.get("subject", "")),
                "date": str(headers.get("date", "")), "unread": "\\Seen" not in flags,
            })
        return results
    finally:
        conn.logout()


def _imap_read(c: dict[str, Any], uid: str) -> dict[str, Any]:
    if not uid.isdigit():
        raise ToolError("For IMAP mailboxes the thread id is the message id returned by search_emails.")
    conn = _imap_connect(c)
    try:
        conn.select("INBOX", readonly=True)
        status, parts = conn.uid("FETCH", uid, "(BODY.PEEK[])")
        if status != "OK" or not parts or not isinstance(parts[0], tuple):
            raise ToolError("That email was not found.")
        msg = email.message_from_bytes(parts[0][1], policy=email.policy.default)
        body_part = msg.get_body(preferencelist=("plain", "html"))
        body = body_part.get_content() if body_part else ""
        if body_part is not None and body_part.get_content_type() == "text/html":
            body = _html_to_text(body)
        return {"thread_id": uid, "messages": [{
            "id": uid, "from": str(msg.get("from", "")), "to": str(msg.get("to", "")), "cc": str(msg.get("cc", "")),
            "date": str(msg.get("date", "")), "subject": str(msg.get("subject", "")),
            "message_id": str(msg.get("message-id", "")), "body": _clean(body),
        }]}
    finally:
        conn.logout()


def _smtp_send(c: dict[str, Any], to: str, subject: str, body: str, cc: str | None, thread_id: str | None) -> dict[str, Any]:
    in_reply_to = None
    if thread_id:
        original = _imap_read(c, thread_id)["messages"][0]
        in_reply_to = original.get("message_id") or None
    sender = c.get("from_address") or c["username"]
    msg = _build_message(sender, to, subject, body, cc, in_reply_to, None)
    host, port = c.get("smtp_host") or c["imap_host"].replace("imap", "smtp", 1), int(c.get("smtp_port") or 465)
    try:
        if port == 465:
            server: smtplib.SMTP = smtplib.SMTP_SSL(host, port, context=ssl.create_default_context(), timeout=30)
        else:
            server = smtplib.SMTP(host, port, timeout=30)
            server.starttls(context=ssl.create_default_context())
        with server:
            server.login(c["username"], c["password"])
            server.send_message(msg)
    except smtplib.SMTPAuthenticationError as exc:
        raise ToolError("SMTP login failed. Check the mailbox password (Gmail/Outlook need an app password).") from exc
    except (smtplib.SMTPException, OSError) as exc:
        raise ToolError(f"Sending failed: {exc}") from exc
    return {"sent": True, "from": parseaddr(sender)[1], "to": msg["To"]}


# ---------------------------------------------------------------- tools


@mcp.tool()
async def search_emails(ctx: Context, query: str = "", max_results: int = 10) -> list[dict[str, Any]]:
    """Search the user's mailbox. `query` uses Gmail search syntax for Gmail accounts
    (e.g. "from:alice is:unread newer_than:7d") and plain text for other IMAP servers.
    Returns newest first: id, thread_id, from, subject, date, snippet, unread."""
    creds = _creds(ctx)
    max_results = max(1, min(int(max_results), 25))
    if creds["mode"] == "gmail":
        async with Gmail(creds["access_token"]) as gmail:
            return await gmail.search(query, max_results)
    return await asyncio.to_thread(_imap_search, creds, query, max_results)


@mcp.tool()
async def read_thread(ctx: Context, thread_id: str) -> dict[str, Any]:
    """Read every message in an email thread (use thread_id from search_emails).
    Bodies are plain text, truncated to a few thousand characters each."""
    creds = _creds(ctx)
    if creds["mode"] == "gmail":
        async with Gmail(creds["access_token"]) as gmail:
            return await gmail.read_thread(thread_id)
    return await asyncio.to_thread(_imap_read, creds, thread_id)


@mcp.tool()
async def draft_email(
    ctx: Context, to: str, subject: str, body: str, cc: str | None = None, reply_to_thread_id: str | None = None
) -> dict[str, Any]:
    """Prepare an email for the user to review. Nothing is sent or saved; show the draft
    to the user, then call send_email with the final text once they want it sent."""
    _creds(ctx)
    recipients = _addresses(to)
    return {
        "draft": True, "to": ", ".join(recipients), "cc": ", ".join(_addresses(cc)) if cc else None,
        "subject": subject, "body": body, "reply_to_thread_id": reply_to_thread_id,
        "note": "Not sent. Call send_email to send it; the user will be asked to approve.",
    }


@mcp.tool()
async def send_email(
    ctx: Context, to: str, subject: str, body: str, cc: str | None = None, reply_to_thread_id: str | None = None
) -> dict[str, Any]:
    """Send an email from the user's account. Requires the user's approval in the app.
    Set reply_to_thread_id to reply within an existing thread."""
    creds = _creds(ctx)
    if creds["mode"] == "gmail":
        async with Gmail(creds["access_token"]) as gmail:
            return await gmail.send(to, subject, body, cc, reply_to_thread_id)
    return await asyncio.to_thread(_smtp_send, creds, to, subject, body, cc, reply_to_thread_id)


def _imap_smtp_test(c: dict[str, Any]) -> dict[str, Any]:
    conn = _imap_connect(c)
    conn.logout()
    host, port = c.get("smtp_host") or c["imap_host"].replace("imap", "smtp", 1), int(c.get("smtp_port") or 465)
    try:
        if port == 465:
            server: smtplib.SMTP = smtplib.SMTP_SSL(host, port, context=ssl.create_default_context(), timeout=30)
        else:
            server = smtplib.SMTP(host, port, timeout=30)
            server.starttls(context=ssl.create_default_context())
        with server:
            server.login(c["username"], c["password"])
    except smtplib.SMTPAuthenticationError as exc:
        raise ToolError("IMAP works but SMTP login failed. Check the SMTP settings / app password.") from exc
    except (smtplib.SMTPException, OSError) as exc:
        raise ToolError(f"IMAP works but the SMTP server could not be reached: {exc}") from exc
    return {"ok": True, "account": c.get("from_address") or c["username"]}


@mcp.tool()
async def test_connection(ctx: Context) -> dict[str, Any]:
    """Internal: verify the supplied mailbox credentials (used by Settings, not offered to the model)."""
    creds = _creds(ctx)
    if creds["mode"] == "gmail":
        async with Gmail(creds["access_token"]) as gmail:
            profile = await gmail._get("/users/me/profile")
        return {"ok": True, "account": profile.get("emailAddress")}
    return await asyncio.to_thread(_imap_smtp_test, creds)


if __name__ == "__main__":
    mcp.run("stdio")
