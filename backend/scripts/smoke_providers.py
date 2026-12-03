"""Live smoke test of the modality router against real provider APIs.

Uses keys from .env (never printed). Makes small, cheap calls:
  - text: streamed chat with one tool round-trip (anthropic, openai, gemini)
  - vision: describe the app icon
  - tts -> stt: synthesize a phrase, then transcribe it back
  - image: one generation (skip with --no-image)
  - video: credit/key check only; pass --video to submit a real (paid) job

Run from backend/:  python scripts/smoke_providers.py [--no-image] [--video]
"""

import argparse
import asyncio
import io
import sys
import tempfile
import time
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import REPO_DIR, Settings  # noqa: E402
from app.db import Database  # noqa: E402
from app.models import User  # noqa: E402
from app.router.modality_router import PROVIDERS, ModalityRouter  # noqa: E402
from app.router.providers.base import TTS_SAMPLE_RATE  # noqa: E402
from app.router.types import (  # noqa: E402
    ChatDone,
    ImagePart,
    Message,
    ProviderError,
    TextDelta,
    ToolResult,
    ToolSpec,
    validate_tool_args,
)
from app.security.vault import Vault  # noqa: E402

WEATHER = ToolSpec(
    name="get_weather",
    description="Get the current weather for a city.",
    parameters={
        "type": "object",
        "properties": {"city": {"type": "string", "description": "City name"}},
        "required": ["city"],
        "additionalProperties": False,
    },
)
SYSTEM = "You are a concise voice assistant. Use tools when they help. Answer in one short sentence."

results: list[tuple[str, bool, str]] = []


def record(name: str, ok: bool, detail: str) -> None:
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}", flush=True)


async def run_chat(llm, messages, tools=None):
    text, done = [], None
    async for event in llm.stream_chat(system=SYSTEM, messages=messages, tools=tools, max_tokens=2048):
        if isinstance(event, TextDelta):
            text.append(event.text)
        elif isinstance(event, ChatDone):
            done = event.result
    return "".join(text), done


async def chat_with_tool(router, user_id, provider):
    name = f"text/{provider}"
    try:
        llm = await router.get(user_id, "text", provider)
        t0 = time.perf_counter()
        messages = [Message.user("What's the weather in Paris right now? Use the tool.")]
        _, first = await run_chat(llm, messages, [WEATHER])
        if first.stop_reason != "tool_use" or not first.message.tool_calls:
            return record(name, False, f"expected a tool call, got stop={first.stop_reason}: {first.message.text[:80]!r}")
        call = first.message.tool_calls[0]
        if err := validate_tool_args(WEATHER, call):
            return record(name, False, f"invalid tool args: {err}")
        messages += [first.message, Message("user", [ToolResult(call.id, call.name, "18°C and sunny")])]
        streamed, final = await run_chat(llm, messages, [WEATHER])
        ok = final.stop_reason == "end" and "18" in final.message.text and streamed == final.message.text
        usage = first.usage + final.usage
        record(
            name, ok,
            f"{final.model}: tool {call.name}({call.arguments}) -> {final.message.text.strip()!r} "
            f"[{usage.total_tokens} tok, ${usage.cost_usd:.4f}, {time.perf_counter() - t0:.1f}s]",
        )
    except ProviderError as exc:
        record(name, False, exc.message)


async def vision(router, user_id, provider, icon: bytes):
    name = f"vision/{provider}"
    try:
        llm = await router.get(user_id, "vision", provider)
        _, done = await run_chat(llm, [Message.user("Name the two main colours in this icon.", ImagePart(icon, "image/png"))])
        record(name, done.stop_reason == "end" and bool(done.message.text), f"{done.model}: {done.message.text.strip()[:100]!r}")
    except ProviderError as exc:
        record(name, False, exc.message)


async def speech_roundtrip(router, user_id):
    phrase = "The quick brown fox jumps over the lazy dog."
    try:
        tts = await router.get(user_id, "tts", "openai")
        t0 = time.perf_counter()
        pcm = bytearray()
        first_chunk_ms = None
        async for chunk in tts.stream_speech(phrase):
            if first_chunk_ms is None:
                first_chunk_ms = (time.perf_counter() - t0) * 1000
            pcm += chunk
        seconds = len(pcm) / 2 / TTS_SAMPLE_RATE
        record("tts/openai", seconds > 1, f"{tts.model}: {seconds:.1f}s of PCM16 audio, first chunk after {first_chunk_ms:.0f} ms")

        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(TTS_SAMPLE_RATE)
            w.writeframes(bytes(pcm))
        stt = await router.get(user_id, "stt", "openai")
        transcript = await stt.transcribe(buf.getvalue(), "audio/wav", language="en")
        ok = "fox" in transcript.text.lower() and "lazy dog" in transcript.text.lower()
        record("stt/openai", ok, f"{stt.model}: {transcript.text!r}")
    except ProviderError as exc:
        record("speech/openai", False, exc.message)


async def image(router, user_id, provider):
    name = f"image/{provider}"
    try:
        gen = await router.get(user_id, "image", provider)
        t0 = time.perf_counter()
        images = await gen.generate("A minimalist flat icon of a cyan microphone on a dark background")
        out = Path(tempfile.gettempdir()) / f"ephimerai-smoke-{provider}.png"
        out.write_bytes(images[0].data)
        record(name, bool(images), f"{gen.model}: {len(images[0].data) // 1024} KB in {time.perf_counter() - t0:.1f}s -> {out}")
    except ProviderError as exc:
        record(name, False, exc.message)


async def video(router, user_id, submit: bool):
    try:
        gen = await router.get(user_id, "video", "kie")
        record("video/kie (key)", True, await gen.ping())
        if not submit:
            return
        job = await gen.submit("A slow pan over a calm ocean at sunrise", duration_s=4)
        print(f"   submitted {job.id}; polling (can take several minutes)...", flush=True)
        for _ in range(120):
            await asyncio.sleep(10)
            job = await gen.poll(job.id)
            if job.status in ("succeeded", "failed"):
                break
        record("video/kie (job)", job.status == "succeeded", job.video_url or job.error or job.status)
    except ProviderError as exc:
        record("video/kie", False, exc.message)


async def main(args) -> int:
    settings = Settings(data_dir=Path(tempfile.mkdtemp(prefix="ephimerai-smoke-")), database_url="")
    db = Database(settings)
    await db.create_all()
    async with db.sessionmaker() as s:
        user = User(display_name="smoke")
        s.add(user)
        await s.commit()
    router = ModalityRouter(settings, Vault(settings.vault_key or Vault.generate_key()), db.sessionmaker)
    cfg = await router.config(user.id)
    configured = [p for p in PROVIDERS if cfg.configured(p)]
    print(f"Configured providers: {', '.join(configured) or 'none'}\n", flush=True)

    icon = (REPO_DIR / "frontend" / "public" / "icon-192.png").read_bytes()
    for provider in ("anthropic", "openai", "gemini"):
        if provider in configured:
            await chat_with_tool(router, user.id, provider)
            await vision(router, user.id, provider, icon)
    if "openai" in configured:
        await speech_roundtrip(router, user.id)
        if not args.no_image:
            await image(router, user.id, "openai")
    if "kie" in configured:
        await video(router, user.id, args.video)

    await router.aclose()
    await db.dispose()
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-image", action="store_true", help="skip the (paid) image generation call")
    parser.add_argument("--video", action="store_true", help="submit a real (paid) Kie.ai video job")
    sys.exit(asyncio.run(main(parser.parse_args())))
