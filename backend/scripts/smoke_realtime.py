"""Live end-to-end check of /ws/session against a running server and real providers.

  python scripts/smoke_realtime.py [--url http://localhost:8000] [--no-image]

Signs in with ACCESS_CODE from .env, then runs: a typed turn, a spoken turn
(audio synthesized with the configured TTS provider), a camera-snapshot
turn, and (optionally) an image-generation tool turn.
"""

import argparse
import asyncio
import base64
import json
import sys
import time
from pathlib import Path

import httpx
import websockets

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import REPO_DIR, Settings  # noqa: E402
from app.router.modality_router import build_adapter, Credential  # noqa: E402

results: list[bool] = []


def report(name: str, ok: bool, detail: str) -> None:
    results.append(ok)
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}", flush=True)


async def turn(ws, send: list, *, until="assistant_done", timeout=90):
    t0 = time.perf_counter()
    for item in send:
        await (ws.send(item) if isinstance(item, bytes) else ws.send(json.dumps(item)))
    events, audio, first_delta, first_audio = [], 0, None, None
    async with asyncio.timeout(timeout):
        while True:
            raw = await ws.recv()
            if isinstance(raw, bytes):
                audio += len(raw)
                first_audio = first_audio or time.perf_counter() - t0
                continue
            event = json.loads(raw)
            events.append(event)
            if event["type"] == "assistant_delta" and first_delta is None:
                first_delta = time.perf_counter() - t0
            if event["type"] == "error":
                print(f"   error event: {event}", flush=True)
            if event["type"] == until:
                return events, audio, first_delta, first_audio, time.perf_counter() - t0


def text_of(events):
    return next((e["text"] for e in events if e["type"] == "assistant_done"), "")


async def main(args) -> int:
    settings = Settings()
    async with httpx.AsyncClient(base_url=args.url) as http:
        resp = await http.post("/api/auth/login", json={"code": settings.access_code})
        resp.raise_for_status()
        cookie = f"mca_session={resp.cookies['mca_session']}"
        ws_url = args.url.replace("http", "ws", 1) + "/ws/session"

        async with websockets.connect(ws_url, additional_headers={"Cookie": cookie}, max_size=None) as ws:
            ready = json.loads(await ws.recv())
            print(f"Session {ready['session_id'][:8]} tools={ready['tools']} providers={ready['providers']}\n", flush=True)

            # 1. typed turn
            events, audio, fd, fa, total = await turn(ws, [{"type": "text", "text": "What is two plus two? Answer in one short sentence."}])
            reply = text_of(events)
            report("typed turn", ("4" in reply or "four" in reply.lower()) and audio > 0,
                   f"{reply.strip()!r} | first text {fd:.2f}s, first audio {fa:.2f}s, {audio / 48000:.1f}s audio, total {total:.1f}s")

            # 2. spoken turn: synthesize a question with the TTS provider, send it as PCM.
            tts = build_adapter("openai", "tts", "gpt-4o-mini-tts", Credential(settings.openai_api_key))
            pcm = b"".join([c async for c in tts.stream_speech("What is the capital of France?")])
            await tts.aclose()
            frames = [pcm[i:i + 9600] for i in range(0, len(pcm), 9600)]
            events, audio, fd, fa, total = await turn(
                ws, [{"type": "audio_start", "mime": "audio/pcm", "sample_rate": 24000}, *frames, {"type": "audio_end"}]
            )
            heard = next((e["text"] for e in events if e["type"] == "transcript"), "")
            reply = text_of(events)
            report("spoken turn", "france" in heard.lower() and "paris" in reply.lower(),
                   f"heard {heard!r} -> {reply.strip()!r} | first text {fd:.2f}s, first audio {fa:.2f}s")

            # 3. camera snapshot turn
            icon = (REPO_DIR / "frontend" / "public" / "icon-512.png").read_bytes()
            await ws.send(json.dumps({"type": "frame", "data": base64.b64encode(icon).decode(), "mime": "image/png", "source": "snapshot"}))
            events, *_rest = await turn(ws, [{"type": "text", "text": "What colours are in what I'm showing you?"}])
            reply = text_of(events)
            report("snapshot turn", "cyan" in reply.lower() or "blue" in reply.lower(), repr(reply.strip()))

            # 4. image generation tool
            if not args.no_image:
                events, *_rest = await turn(
                    ws, [{"type": "text", "text": "Generate an image of a red apple on a wooden table."}], timeout=180
                )
                media = next((e for e in events if e["type"] == "media"), None)
                tools = [(e["name"], e["status"]) for e in events if e["type"] == "tool_status"]
                ok = media is not None
                if media:
                    img = await http.get(media["url"], headers={"Cookie": cookie})
                    ok = img.status_code == 200 and img.headers["content-type"].startswith("image/")
                    detail = f"tools={tools} -> {media['url']} ({len(img.content) // 1024} KB) | {text_of(events).strip()!r}"
                else:
                    detail = f"tools={tools}, no media event | {text_of(events).strip()!r}"
                report("image tool", ok, detail)

            # 5. barge-in
            await ws.send(json.dumps({"type": "text", "text": "Count slowly from one to forty, one number per sentence."}))
            async with asyncio.timeout(60):
                while True:  # wait until it starts speaking, then cut it off
                    raw = await ws.recv()
                    if not isinstance(raw, bytes) and json.loads(raw)["type"] == "tts_start":
                        break
            events, *_rest = await turn(ws, [{"type": "interrupt"}], until="turn_cancelled", timeout=20)
            events, *_rest = await turn(ws, [{"type": "text", "text": "Sorry, just say OK."}])
            report("barge-in", "ok" in text_of(events).lower(), f"interrupted, then {text_of(events).strip()!r}")

    print(f"\n{sum(results)}/{len(results)} checks passed", flush=True)
    return 0 if all(results) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--no-image", action="store_true")
    sys.exit(asyncio.run(main(parser.parse_args())))
