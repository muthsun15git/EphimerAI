"""Background polling for async video jobs.

Finished videos are downloaded into the media store (provider URLs expire)
and announced to every device the user has connected.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from app.media import MediaStore
from app.router.types import ProviderError, VideoJob

log = logging.getLogger(__name__)

Broadcast = Callable[[str, dict[str, Any]], Awaitable[None]]

POLL_START_S = 5.0
POLL_MAX_S = 20.0
JOB_TIMEOUT_S = 30 * 60


class VideoJobs:
    def __init__(self, media: MediaStore, broadcast: Broadcast):
        self.media = media
        self.broadcast = broadcast
        self._tasks: set[asyncio.Task] = set()

    def track(self, user_id: str, generator: Any, job: VideoJob, prompt: str) -> None:
        task = asyncio.create_task(self._poll(user_id, generator, job, prompt))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _poll(self, user_id: str, generator: Any, job: VideoJob, prompt: str) -> None:
        delay, started, last_status = POLL_START_S, time.monotonic(), job.status
        try:
            while time.monotonic() - started < JOB_TIMEOUT_S:
                await asyncio.sleep(delay)
                delay = min(delay * 1.5, POLL_MAX_S)
                try:
                    job = await generator.poll(job.id)
                except ProviderError as exc:
                    if not exc.retryable:
                        raise
                    continue
                if job.status != last_status:
                    last_status = job.status
                    await self.broadcast(user_id, {"type": "video_status", "job_id": job.id, "status": job.status})
                if job.status == "succeeded":
                    await self._deliver(user_id, generator, job, prompt)
                    return
                if job.status == "failed":
                    await self.broadcast(user_id, {
                        "type": "video_status", "job_id": job.id, "status": "failed", "error": job.error,
                    })
                    return
            await self.broadcast(user_id, {
                "type": "video_status", "job_id": job.id, "status": "failed", "error": "Timed out after 30 minutes.",
            })
        except ProviderError as exc:
            await self.broadcast(user_id, {"type": "video_status", "job_id": job.id, "status": "failed", "error": exc.message})
        except Exception:
            log.exception("Video job %s polling crashed", job.id)
            await self.broadcast(user_id, {"type": "video_status", "job_id": job.id, "status": "failed", "error": "Internal error."})

    async def _deliver(self, user_id: str, generator: Any, job: VideoJob, prompt: str) -> None:
        async with httpx.AsyncClient(timeout=120, follow_redirects=True) as http:
            resp = await http.get(job.video_url)
            resp.raise_for_status()
        media_type = resp.headers.get("content-type", "video/mp4").split(";")[0]
        if not media_type.startswith("video/"):
            media_type = "video/mp4"
        ref = await self.media.save(user_id, resp.content, media_type)
        await self.broadcast(user_id, {
            "type": "media", "kind": "video", "url": ref.url, "media_type": media_type, "prompt": prompt,
            "job_id": job.id, "provider": generator.provider, "model": generator.model,
        })

    async def aclose(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
