"""Interfaces every provider adapter implements, one per modality."""

from collections.abc import AsyncIterator
from typing import Protocol, runtime_checkable

from app.router.types import ChatEvent, GeneratedImage, ImagePart, Message, ToolSpec, Transcript, VideoJob

# All TTS adapters emit raw 16-bit little-endian mono PCM at this rate so the
# browser can play every provider through the same AudioWorklet.
TTS_SAMPLE_RATE = 24_000


@runtime_checkable
class TextLLM(Protocol):
    provider: str
    model: str
    supports_vision: bool

    def stream_chat(
        self,
        *,
        system: str,
        messages: list[Message],
        tools: list[ToolSpec] | None = None,
        max_tokens: int = 4096,
    ) -> AsyncIterator[ChatEvent]:
        """Yield TextDelta events, then exactly one ChatDone."""
        ...

    async def ping(self) -> str: ...

    async def aclose(self) -> None: ...


@runtime_checkable
class SpeechToText(Protocol):
    provider: str
    model: str

    async def transcribe(
        self, audio: bytes, mime_type: str, *, language: str | None = None, prompt: str | None = None
    ) -> Transcript: ...

    async def ping(self) -> str: ...

    async def aclose(self) -> None: ...


@runtime_checkable
class TextToSpeech(Protocol):
    provider: str
    model: str

    def stream_speech(self, text: str, *, voice: str | None = None) -> AsyncIterator[bytes]:
        """Yield PCM16 mono chunks at TTS_SAMPLE_RATE."""
        ...

    async def ping(self) -> str: ...

    async def aclose(self) -> None: ...


@runtime_checkable
class ImageGenerator(Protocol):
    provider: str
    model: str

    async def generate(
        self, prompt: str, *, size: str = "1024x1024", reference: ImagePart | None = None
    ) -> list[GeneratedImage]: ...

    async def ping(self) -> str: ...

    async def aclose(self) -> None: ...


@runtime_checkable
class VideoGenerator(Protocol):
    provider: str
    model: str

    async def submit(
        self,
        prompt: str,
        *,
        image: ImagePart | None = None,
        aspect_ratio: str = "16:9",
        duration_s: int = 5,
    ) -> VideoJob: ...

    async def poll(self, job_id: str) -> VideoJob: ...

    async def ping(self) -> str: ...

    async def aclose(self) -> None: ...
