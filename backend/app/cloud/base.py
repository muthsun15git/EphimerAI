"""Shared types for cloud storage connections (Google Drive, OneDrive / SharePoint)."""

import posixpath
import re
from dataclasses import dataclass
from typing import Any

import httpx

MAX_WRITE_BYTES = 10 * 1024 * 1024
MAX_SYNC_FILE_BYTES = 25 * 1024 * 1024


class CloudError(Exception):
    """Message is safe to show the user."""


class NeedsAuth(CloudError):
    """The stored sign-in is missing, revoked or expired; the user must reconnect."""


@dataclass
class CloudFile:
    id: str
    name: str
    path: str  # human path inside the drive, e.g. "Finance/2026/budget.xlsx"
    mime: str
    size: int
    version: str  # changes whenever the content changes (checksum / etag / modified time)
    web_url: str = ""


def clean_path(raw: str) -> str:
    """A safe relative path ("a/b/c.txt"). Rejects traversal and empty names so the
    assistant can never write outside the folder it was pointed at."""
    parts = [p.strip() for p in raw.replace("\\", "/").split("/") if p.strip()]
    if not parts:
        raise CloudError("A file path is required, for example 'Reports/summary.docx'.")
    for p in parts:
        if p in (".", "..") or re.search(r'[<>:"|?*\x00-\x1f]', p):
            raise CloudError(f"'{p}' isn't allowed in a file or folder name.")
        if len(p) > 200:
            raise CloudError("A file or folder name is too long.")
    return "/".join(parts)


def split_path(path: str) -> tuple[str, str]:
    folder, name = posixpath.split(path)
    return folder, name


def raise_for(resp: httpx.Response, what: str) -> None:
    """Map an HTTP failure to a friendly CloudError."""
    if resp.status_code < 400:
        return
    detail = ""
    try:
        body: Any = resp.json()
        err = body.get("error")
        detail = (err.get("message") if isinstance(err, dict) else err) or ""
    except Exception:
        pass
    if resp.status_code == 401:
        raise NeedsAuth("The sign-in for this connection expired or was revoked. Reconnect it on the Connections page.")
    if resp.status_code == 403:
        raise CloudError(f"Not allowed to {what}. Check the app's permissions and that the connection allows it. {detail}".strip())
    if resp.status_code == 404:
        raise CloudError(f"Couldn't find that while trying to {what}. {detail}".strip())
    if resp.status_code == 429:
        raise CloudError("The provider is rate-limiting requests. Try again in a minute.")
    raise CloudError(f"Failed to {what} (HTTP {resp.status_code}). {detail}".strip())
