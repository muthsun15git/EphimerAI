"""Camera video recordings: the browser records a clip with MediaRecorder and uploads it here."""

import asyncio
import logging
import re
import shutil
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.models import Recording
from app.security.auth import current_user_id

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/recordings", tags=["recordings"])

CHUNK = 1024 * 1024
MAX_SECONDS = 15 * 60
EXTENSIONS = {"video/webm": ".webm", "video/mp4": ".mp4"}


class RenameIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)


def _kind(data: bytes) -> str | None:
    """The real container type, from the file's own bytes (never from what the client claims)."""
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return "video/webm"
    if data[4:8] == b"ftyp":
        return "video/mp4"
    return None


async def _finalize(path: Path, mime: str) -> int:
    """Rewrite the container so players know the length and can seek (no re-encoding, so no quality loss).

    Browsers' MediaRecorder writes WebM with no duration or seek index, which leaves the player's timeline blank.
    Best effort: without ffmpeg, or if it fails, the original file is kept and still plays.
    """
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        return path.stat().st_size
    fixed = path.with_name(path.name + ".fixed")
    fmt = "webm" if mime == "video/webm" else "mp4"
    cmd = [ffmpeg, "-y", "-v", "error", "-i", str(path), "-c", "copy", *(["-movflags", "+faststart"] if fmt == "mp4" else []), "-f", fmt, str(fixed)]
    try:
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await asyncio.wait_for(proc.wait(), 90)
        if proc.returncode == 0 and fixed.exists() and fixed.stat().st_size > 0:
            fixed.replace(path)
    except (TimeoutError, OSError):
        log.warning("Couldn't fix up a recording's container", exc_info=True)
        if proc.returncode is None:
            proc.kill()
    finally:
        fixed.unlink(missing_ok=True)
    return path.stat().st_size


def _view(r: Recording) -> dict[str, Any]:
    return {"id": r.id, "title": r.title, "mime": r.mime, "size": r.size, "duration_s": round(r.duration_s, 1),
            "has_audio": r.has_audio, "created_at": r.created_at.isoformat(), "url": f"/api/recordings/{r.id}/file"}


def _path(request: Request, user_id: str, rec_id: str, mime: str) -> Path:
    return Path(request.app.state.settings.data_dir) / "recordings" / user_id / f"{rec_id}{EXTENSIONS[mime]}"


@router.get("")
async def list_recordings(request: Request, user_id: str = Depends(current_user_id)) -> dict[str, Any]:
    s = request.app.state.settings
    async with request.app.state.db.sessionmaker() as db:
        rows = (await db.scalars(select(Recording).where(Recording.user_id == user_id).order_by(Recording.created_at.desc()))).all()
    return {"recordings": [_view(r) for r in rows], "max_mb": s.recording_max_mb, "max_seconds": MAX_SECONDS,
            "used_mb": round(sum(r.size for r in rows) / 1048576, 1), "quota_mb": s.recording_quota_mb}


@router.post("", status_code=status.HTTP_201_CREATED)
async def upload(
    request: Request, file: UploadFile = File(...), duration_s: float = Form(0.0), has_audio: bool = Form(True),
    title: str = Form(""), user_id: str = Depends(current_user_id),
) -> dict[str, Any]:
    s = request.app.state.settings
    limit = s.recording_max_mb * 1024 * 1024
    head = await file.read(16)
    mime = _kind(head)
    if mime is None:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "That isn't a WebM or MP4 video.")
    async with request.app.state.db.sessionmaker() as db:
        used = await db.scalar(select(func.coalesce(func.sum(Recording.size), 0)).where(Recording.user_id == user_id)) or 0

    rec_id = str(uuid.uuid4())
    path = _path(request, user_id, rec_id, mime)
    path.parent.mkdir(parents=True, exist_ok=True)
    size = len(head)
    try:
        with path.open("wb") as out:
            out.write(head)
            while chunk := await file.read(CHUNK):
                size += len(chunk)
                if size > limit:
                    raise HTTPException(413, f"That clip is larger than {s.recording_max_mb} MB. Record a shorter one.")
                if used + size > s.recording_quota_mb * 1024 * 1024:
                    raise HTTPException(status.HTTP_507_INSUFFICIENT_STORAGE, "Your recordings storage is full. Delete some clips first.")
                out.write(chunk)
    except HTTPException:
        path.unlink(missing_ok=True)
        raise
    size = await _finalize(path, mime)
    name = re.sub(r"[\x00-\x1f]", "", title).strip()[:200] or f"Recording {uuid.uuid4().hex[:4].upper()}"
    rec = Recording(id=rec_id, user_id=user_id, title=name, mime=mime, size=size,
                    duration_s=max(0.0, min(duration_s, MAX_SECONDS)), has_audio=has_audio)
    async with request.app.state.db.sessionmaker() as db:
        db.add(rec)
        await db.commit()
        await db.refresh(rec)
    return _view(rec)


async def _own(request: Request, user_id: str, rec_id: str) -> Recording:
    async with request.app.state.db.sessionmaker() as db:
        rec = await db.scalar(select(Recording).where(Recording.id == rec_id, Recording.user_id == user_id))
    if rec is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Recording not found.")
    return rec


@router.get("/{rec_id}/file")
async def stream(rec_id: str, request: Request, download: bool = False, user_id: str = Depends(current_user_id)) -> FileResponse:
    rec = await _own(request, user_id, rec_id)
    path = _path(request, user_id, rec.id, rec.mime)
    if not path.exists():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "The file is missing.")
    safe = re.sub(r"[^\w .-]", "_", rec.title) + EXTENSIONS[rec.mime]
    return FileResponse(path, media_type=rec.mime, filename=safe if download else None,
                        content_disposition_type="attachment" if download else "inline",
                        headers={"Cache-Control": "private, max-age=3600"})


@router.patch("/{rec_id}")
async def rename(rec_id: str, body: RenameIn, request: Request, user_id: str = Depends(current_user_id)) -> dict[str, Any]:
    await _own(request, user_id, rec_id)
    async with request.app.state.db.sessionmaker() as db:
        rec = await db.get(Recording, rec_id)
        rec.title = re.sub(r"[\x00-\x1f]", "", body.title).strip()[:200] or rec.title
        await db.commit()
        return _view(rec)


@router.delete("/{rec_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete(rec_id: str, request: Request, user_id: str = Depends(current_user_id)) -> None:
    rec = await _own(request, user_id, rec_id)
    _path(request, user_id, rec.id, rec.mime).unlink(missing_ok=True)
    async with request.app.state.db.sessionmaker() as db:
        row = await db.get(Recording, rec_id)
        if row is not None:
            await db.delete(row)
            await db.commit()
