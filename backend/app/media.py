"""Per-user storage for generated and captured media, served at /media/{id}."""

import asyncio
import mimetypes
import re
import uuid
from dataclasses import dataclass
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import FileResponse

from app.security.auth import current_user_id

_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_EXT = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "video/mp4": ".mp4", "video/quicktime": ".mov"}


@dataclass(frozen=True)
class MediaRef:
    id: str
    url: str
    media_type: str


class MediaStore:
    def __init__(self, root: Path):
        self.root = root

    async def save(self, user_id: str, data: bytes, media_type: str) -> MediaRef:
        media_id = uuid.uuid4().hex
        ext = _EXT.get(media_type) or mimetypes.guess_extension(media_type) or ".bin"
        folder = self.root / user_id
        await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread((folder / f"{media_id}{ext}").write_bytes, data)
        return MediaRef(media_id, f"/media/{media_id}", media_type)

    def path_for(self, user_id: str, media_id: str) -> Path | None:
        if not _ID_RE.match(media_id):
            return None
        return next((self.root / user_id).glob(f"{media_id}.*"), None)


router = APIRouter(tags=["media"])


@router.get("/media/{media_id}")
async def get_media(media_id: str, request: Request, user_id: str = Depends(current_user_id)) -> FileResponse:
    path = request.app.state.media.path_for(user_id, media_id)
    if path is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    return FileResponse(path, headers={"Cache-Control": "private, max-age=86400"})
