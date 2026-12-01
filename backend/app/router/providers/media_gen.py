"""Image and video generation adapters.

Images: OpenAI (gpt-image-*), Gemini image models, Flux via fal.ai.
Video (async jobs - submit, then poll): Kie.ai (Veo 3.1, Seedance), Runway.
"""

import base64
import json
from typing import Any

import httpx
import openai

from app.router.providers.openai_compat import data_url, map_error
from app.router.types import GeneratedImage, ImagePart, ProviderError, VideoJob

# ---------------------------------------------------------------- images


class OpenAIImage:
    provider = "openai"
    SIZES = {"1024x1024", "1536x1024", "1024x1536", "auto"}

    def __init__(self, api_key: str, model: str):
        self.model = model
        self.client = openai.AsyncOpenAI(api_key=api_key, timeout=180, max_retries=1)

    async def generate(
        self, prompt: str, *, size: str = "1024x1024", reference: ImagePart | None = None
    ) -> list[GeneratedImage]:
        size = size if size in self.SIZES else "auto"
        try:
            if reference is not None:
                ext = reference.media_type.split("/")[-1]
                result = await self.client.images.edit(
                    model=self.model, prompt=prompt, size=size,
                    image=(f"reference.{ext}", reference.data, reference.media_type),
                )
            else:
                result = await self.client.images.generate(model=self.model, prompt=prompt, size=size, n=1)
        except openai.APIError as exc:
            raise map_error(self.provider, exc) from exc
        return [
            GeneratedImage(base64.b64decode(d.b64_json), "image/png", getattr(d, "revised_prompt", None))
            for d in result.data
            if d.b64_json
        ]

    async def ping(self) -> str:
        try:
            await self.client.models.retrieve(self.model)
        except openai.APIError as exc:
            raise map_error(self.provider, exc) from exc
        return f"model {self.model} available"

    async def aclose(self) -> None:
        await self.client.close()


class GeminiImage:
    provider = "gemini"

    def __init__(self, api_key: str, model: str):
        self.model = model
        self.http = httpx.AsyncClient(
            base_url="https://generativelanguage.googleapis.com/v1beta",
            headers={"x-goog-api-key": api_key},
            timeout=180,
        )

    async def generate(
        self, prompt: str, *, size: str = "1024x1024", reference: ImagePart | None = None
    ) -> list[GeneratedImage]:
        from app.router.providers.gemini import gemini_error

        parts: list[dict[str, Any]] = []
        if reference is not None:
            parts.append({"inlineData": {"mimeType": reference.media_type, "data": base64.b64encode(reference.data).decode()}})
        parts.append({"text": prompt})
        body = {"contents": [{"role": "user", "parts": parts}], "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]}}
        try:
            resp = await self.http.post(f"/models/{self.model}:generateContent", json=body)
        except httpx.HTTPError as exc:
            raise ProviderError(self.provider, "Could not reach the Gemini API.", retryable=True) from exc
        if resp.status_code != 200:
            raise gemini_error(resp.status_code, resp.content)
        images = []
        for cand in resp.json().get("candidates", []):
            for part in cand.get("content", {}).get("parts", []):
                inline = part.get("inlineData")
                if inline:
                    images.append(GeneratedImage(base64.b64decode(inline["data"]), inline.get("mimeType", "image/png")))
        if not images:
            raise ProviderError(self.provider, "The model returned no image (it may have declined the prompt).")
        return images

    async def ping(self) -> str:
        from app.router.providers.gemini import gemini_error

        resp = await self.http.get(f"/models/{self.model}")
        if resp.status_code != 200:
            raise gemini_error(resp.status_code, resp.content)
        return f"model {self.model} available"

    async def aclose(self) -> None:
        await self.http.aclose()


class FluxImage:
    """Flux on fal.ai (synchronous endpoint)."""

    provider = "fal"
    _SIZES = {"1024x1024": "square_hd", "1536x1024": "landscape_16_9", "1024x1536": "portrait_16_9"}

    def __init__(self, api_key: str, model: str):
        self.model = model  # e.g. fal-ai/flux/schnell, fal-ai/flux/dev
        self.http = httpx.AsyncClient(headers={"Authorization": f"Key {api_key}"}, timeout=180)

    async def generate(
        self, prompt: str, *, size: str = "1024x1024", reference: ImagePart | None = None
    ) -> list[GeneratedImage]:
        body: dict[str, Any] = {"prompt": prompt, "image_size": self._SIZES.get(size, "square_hd"), "num_images": 1}
        if reference is not None:
            body["image_url"] = data_url(reference)  # used by image-to-image Flux endpoints
        try:
            resp = await self.http.post(f"https://fal.run/{self.model}", json=body)
            if resp.status_code != 200:
                raise _http_error(self.provider, resp)
            images = []
            for img in resp.json().get("images", []):
                file = await self.http.get(img["url"])
                file.raise_for_status()
                images.append(GeneratedImage(file.content, img.get("content_type", "image/jpeg")))
        except httpx.HTTPError as exc:
            raise ProviderError(self.provider, "Could not reach fal.ai.", retryable=True) from exc
        return images

    async def ping(self) -> str:
        return "key stored (fal.ai has no free validation endpoint; generate an image to test)"

    async def aclose(self) -> None:
        await self.http.aclose()


# ---------------------------------------------------------------- video


class KieVideo:
    """Kie.ai unified jobs API.

    `model` is either a Veo 3.1 tier (veo3_fast, veo3_lite, veo3) or a market
    model id such as bytedance/seedance-2-5.
    """

    provider = "kie"
    VEO_TIERS = {"veo3_fast", "veo3_lite", "veo3"}

    def __init__(self, api_key: str, model: str):
        self.model = model
        self.http = httpx.AsyncClient(
            base_url="https://api.kie.ai", headers={"Authorization": f"Bearer {api_key}"}, timeout=60
        )

    async def submit(
        self, prompt: str, *, image: ImagePart | None = None, aspect_ratio: str = "16:9", duration_s: int = 5
    ) -> VideoJob:
        image_url = await self._upload(image) if image is not None else None
        if self.model in self.VEO_TIERS:
            payload: dict[str, Any] = {
                "model": "veo-3-1",
                "input": {
                    "prompt": prompt,
                    "model": self.model,
                    "aspect_ratio": aspect_ratio if aspect_ratio in ("16:9", "9:16") else "Auto",
                    "duration": min((4, 6, 8), key=lambda d: abs(d - duration_s)),
                    "resolution": "720p",
                },
            }
            if image_url:
                payload["input"]["image_urls"] = [image_url]
        else:
            payload = {
                "model": self.model,
                "input": {
                    "prompt": prompt,
                    "aspect_ratio": aspect_ratio,
                    "duration": max(4, min(duration_s, 30)),
                    "resolution": "720p",
                },
            }
            if image_url:
                payload["input"]["first_frame_url"] = image_url
        data = await self._call("POST", "/api/v1/jobs/createTask", json=payload)
        return VideoJob(id=data["taskId"], provider=self.provider, status="queued")

    async def poll(self, job_id: str) -> VideoJob:
        data = await self._call("GET", "/api/v1/jobs/recordInfo", params={"taskId": job_id})
        state = data.get("state")
        if state == "success":
            url = _first_url(data.get("resultJson"))
            if not url:
                return VideoJob(job_id, self.provider, "failed", error="Task succeeded but returned no video URL.")
            return VideoJob(job_id, self.provider, "succeeded", video_url=url)
        if state == "fail":
            return VideoJob(job_id, self.provider, "failed", error=data.get("failMsg") or "Generation failed.")
        return VideoJob(job_id, self.provider, "running" if state == "generating" else "queued")

    async def ping(self) -> str:
        credits = await self._call("GET", "/api/v1/chat/credit")
        return f"key valid; {credits} credits remaining"

    async def _upload(self, image: ImagePart) -> str:
        ext = image.media_type.split("/")[-1]
        data = await self._call(
            "POST",
            "/api/file-base64-upload",
            json={"base64Data": data_url(image), "uploadPath": "claw-assistant/frames", "fileName": f"frame.{ext}"},
        )
        return data["downloadUrl"]

    async def _call(self, method: str, path: str, **kwargs) -> Any:
        try:
            resp = await self.http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise ProviderError(self.provider, "Could not reach Kie.ai.", retryable=True) from exc
        try:
            body = resp.json()
        except ValueError:
            raise _http_error(self.provider, resp) from None
        # Kie returns HTTP 200 with the real status in the body's `code`.
        code = body.get("code", resp.status_code)
        if code != 200:
            messages = {401: "API key was rejected.", 402: "Not enough Kie.ai credits.", 429: "Rate limited."}
            raise ProviderError(
                self.provider, messages.get(code, f"{body.get('msg') or 'request failed'} (code {code})"),
                retryable=code in (429, 455, 500), status=code,
            )
        return body.get("data")

    async def aclose(self) -> None:
        await self.http.aclose()


class RunwayVideo:
    provider = "runway"
    _RATIOS = {"16:9": "1280:720", "9:16": "720:1280", "1:1": "960:960"}

    def __init__(self, api_key: str, model: str):
        self.model = model  # gen4.5, gen4_turbo (image only), veo3.1, ...
        self.http = httpx.AsyncClient(
            base_url="https://api.dev.runwayml.com/v1",
            headers={"Authorization": f"Bearer {api_key}", "X-Runway-Version": "2024-11-06"},
            timeout=60,
        )

    async def submit(
        self, prompt: str, *, image: ImagePart | None = None, aspect_ratio: str = "16:9", duration_s: int = 5
    ) -> VideoJob:
        body: dict[str, Any] = {
            "model": self.model,
            "promptText": prompt[:1000],
            "ratio": self._RATIOS.get(aspect_ratio, "1280:720"),
            "duration": max(2, min(duration_s, 10)),
        }
        if image is not None:
            body["promptImage"] = [{"uri": data_url(image), "position": "first"}]
            path = "/image_to_video"
        else:
            if body["ratio"] == "960:960":
                body["ratio"] = "1280:720"
            path = "/text_to_video"
        resp = await self._request("POST", path, json=body)
        return VideoJob(id=resp["id"], provider=self.provider, status="queued")

    async def poll(self, job_id: str) -> VideoJob:
        task = await self._request("GET", f"/tasks/{job_id}")
        status = task.get("status")
        if status == "SUCCEEDED":
            output = task.get("output") or []
            if not output:
                return VideoJob(job_id, self.provider, "failed", error="Task succeeded but returned no output.")
            return VideoJob(job_id, self.provider, "succeeded", video_url=output[0])
        if status in ("FAILED", "CANCELLED"):
            return VideoJob(job_id, self.provider, "failed", error=task.get("failure") or status.lower())
        return VideoJob(job_id, self.provider, "running" if status == "RUNNING" else "queued")

    async def ping(self) -> str:
        await self._request("GET", "/organization")
        return "key valid"

    async def _request(self, method: str, path: str, **kwargs) -> dict[str, Any]:
        try:
            resp = await self.http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise ProviderError(self.provider, "Could not reach Runway.", retryable=True) from exc
        if resp.status_code >= 400:
            raise _http_error(self.provider, resp)
        return resp.json()

    async def aclose(self) -> None:
        await self.http.aclose()


# ---------------------------------------------------------------- helpers


def _first_url(result_json: Any) -> str | None:
    """Find the video URL in Kie's resultJson (a JSON string whose shape varies by model)."""
    if isinstance(result_json, str):
        try:
            result_json = json.loads(result_json)
        except ValueError:
            return None
    if not isinstance(result_json, dict):
        return None
    for source in (result_json, result_json.get("data") or {}):
        for key in ("resultUrls", "result_urls", "originUrls", "origin_urls"):
            urls = source.get(key)
            if isinstance(urls, list) and urls:
                return urls[0]
            if isinstance(urls, str) and urls:
                return urls
    return None


def _http_error(provider: str, resp: httpx.Response) -> ProviderError:
    status = resp.status_code
    if status in (401, 403):
        return ProviderError(provider, "API key was rejected.", status=status)
    if status == 429:
        return ProviderError(provider, "Rate limit or quota exceeded.", retryable=True, status=status)
    return ProviderError(provider, f"API error {status}: {resp.text[:200]}", retryable=status >= 500, status=status)
