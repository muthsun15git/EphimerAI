"""Speech-to-text and text-to-speech adapters.

STT: OpenAI (gpt-4o-*-transcribe / whisper-1), Deepgram.
TTS: OpenAI, ElevenLabs, and any OpenAI-compatible local server (Kokoro-FastAPI,
Piper wrappers). Every TTS adapter streams PCM16 mono at TTS_SAMPLE_RATE.
"""

import mimetypes
from collections.abc import AsyncIterator

import httpx
import openai

from app.router.providers.base import TTS_SAMPLE_RATE
from app.router.providers.openai_compat import map_error
from app.router.types import ProviderError, Transcript

_CHUNK = 4096


# Don't rely on the OS mime database: Linux lacks "audio/wav", and a wrong extension
# makes OpenAI reject the file ("Audio file might be corrupted or unsupported").
_AUDIO_EXT = {
    "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/wave": ".wav", "audio/vnd.wave": ".wav",
    "audio/webm": ".webm", "audio/ogg": ".ogg", "audio/mpeg": ".mp3", "audio/mp3": ".mp3",
    "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/flac": ".flac", "audio/x-flac": ".flac",
}


def _filename(mime_type: str) -> str:
    base = mime_type.split(";")[0].strip().lower()
    ext = _AUDIO_EXT.get(base) or mimetypes.guess_extension(base) or ".webm"
    return f"audio{ext}"


# ---------------------------------------------------------------- STT


class OpenAISTT:
    def __init__(self, api_key: str, model: str, *, provider: str = "openai", base_url: str | None = None):
        self.provider = provider
        self.model = model
        self.client = openai.AsyncOpenAI(api_key=api_key or "not-needed", base_url=base_url, timeout=60, max_retries=2)

    async def transcribe(
        self, audio: bytes, mime_type: str, *, language: str | None = None, prompt: str | None = None
    ) -> Transcript:
        kwargs = {"model": self.model, "file": (_filename(mime_type), audio, mime_type.split(";")[0])}
        if language:
            kwargs["language"] = language
        if prompt:
            kwargs["prompt"] = prompt
        try:
            result = await self.client.audio.transcriptions.create(**kwargs)
        except openai.APIError as exc:
            raise map_error(self.provider, exc) from exc
        return Transcript(text=result.text.strip(), language=language)

    async def ping(self) -> str:
        try:
            await self.client.models.retrieve(self.model)
        except openai.APIError as exc:
            raise map_error(self.provider, exc) from exc
        return f"model {self.model} available"

    async def aclose(self) -> None:
        await self.client.close()


class DeepgramSTT:
    provider = "deepgram"

    def __init__(self, api_key: str, model: str):
        self.model = model
        self.http = httpx.AsyncClient(
            base_url="https://api.deepgram.com/v1", headers={"Authorization": f"Token {api_key}"}, timeout=60
        )

    async def transcribe(
        self, audio: bytes, mime_type: str, *, language: str | None = None, prompt: str | None = None
    ) -> Transcript:
        params = {"model": self.model, "smart_format": "true", "punctuate": "true"}
        if language:
            params["language"] = language
        else:
            params["detect_language"] = "true"
        try:
            resp = await self.http.post(
                "/listen", params=params, content=audio, headers={"Content-Type": mime_type.split(";")[0]}
            )
        except httpx.HTTPError as exc:
            raise ProviderError(self.provider, "Could not reach Deepgram.", retryable=True) from exc
        if resp.status_code != 200:
            raise _http_error(self.provider, resp)
        data = resp.json()
        channel = data["results"]["channels"][0]
        return Transcript(
            text=channel["alternatives"][0]["transcript"].strip(),
            language=channel.get("detected_language") or language,
            duration_s=data.get("metadata", {}).get("duration"),
        )

    async def ping(self) -> str:
        resp = await self.http.get("/projects")
        if resp.status_code != 200:
            raise _http_error(self.provider, resp)
        return "key valid"

    async def aclose(self) -> None:
        await self.http.aclose()


# ---------------------------------------------------------------- TTS


class OpenAITTS:
    """OpenAI /v1/audio/speech - also used for OpenAI-compatible local TTS servers."""

    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        provider: str = "openai",
        base_url: str | None = None,
        default_voice: str = "alloy",
        instructions: str | None = "Speak naturally and concisely, like a helpful assistant.",
    ):
        self.provider = provider
        self.model = model
        self.default_voice = default_voice
        self.instructions = instructions if provider == "openai" else None
        self.client = openai.AsyncOpenAI(api_key=api_key or "not-needed", base_url=base_url, timeout=60, max_retries=1)

    async def stream_speech(self, text: str, *, voice: str | None = None) -> AsyncIterator[bytes]:
        kwargs = {
            "model": self.model,
            "voice": voice or self.default_voice,
            "input": text,
            "response_format": "pcm",  # raw 24 kHz 16-bit mono
        }
        if self.instructions:
            kwargs["instructions"] = self.instructions
        try:
            async with self.client.audio.speech.with_streaming_response.create(**kwargs) as resp:
                async for chunk in resp.iter_bytes(_CHUNK):
                    yield chunk
        except openai.APIError as exc:
            raise map_error(self.provider, exc) from exc

    async def ping(self) -> str:
        if self.provider != "openai":
            async for _ in self.stream_speech("ok"):
                break
            return "speech endpoint responded"
        try:
            await self.client.models.retrieve(self.model)
        except openai.APIError as exc:
            raise map_error(self.provider, exc) from exc
        return f"model {self.model} available"

    async def aclose(self) -> None:
        await self.client.close()


class ElevenLabsTTS:
    provider = "elevenlabs"
    DEFAULT_VOICE = "21m00Tcm4TlvDq8ikWAM"  # "Rachel", a stock voice on every account

    def __init__(self, api_key: str, model: str, *, default_voice: str | None = None):
        self.model = model
        self.default_voice = default_voice or self.DEFAULT_VOICE
        self.http = httpx.AsyncClient(
            base_url="https://api.elevenlabs.io/v1", headers={"xi-api-key": api_key}, timeout=60
        )

    async def stream_speech(self, text: str, *, voice: str | None = None) -> AsyncIterator[bytes]:
        try:
            async with self.http.stream(
                "POST",
                f"/text-to-speech/{voice or self.default_voice}/stream",
                params={"output_format": f"pcm_{TTS_SAMPLE_RATE}"},
                json={"text": text, "model_id": self.model},
            ) as resp:
                if resp.status_code != 200:
                    await resp.aread()
                    raise _http_error(self.provider, resp)
                async for chunk in resp.aiter_bytes(_CHUNK):
                    yield chunk
        except httpx.HTTPError as exc:
            raise ProviderError(self.provider, "Could not reach ElevenLabs.", retryable=True) from exc

    async def ping(self) -> str:
        resp = await self.http.get("/user")
        if resp.status_code != 200:
            raise _http_error(self.provider, resp)
        return "key valid"

    async def aclose(self) -> None:
        await self.http.aclose()


def _http_error(provider: str, resp: httpx.Response) -> ProviderError:
    status = resp.status_code
    if status in (401, 403):
        return ProviderError(provider, "API key was rejected.", status=status)
    if status == 429:
        return ProviderError(provider, "Rate limit or quota exceeded.", retryable=True, status=status)
    return ProviderError(provider, f"API error {status}: {resp.text[:200]}", retryable=status >= 500, status=status)
