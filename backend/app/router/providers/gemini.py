"""Google Gemini adapter (Generative Language REST API, SSE streaming)."""

import base64
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx

from app.router.pricing import cost_usd
from app.router.types import (
    ChatDone,
    ChatEvent,
    ChatResult,
    ImagePart,
    Message,
    ProviderError,
    StopReason,
    TextDelta,
    TextPart,
    ToolCall,
    ToolResult,
    ToolSpec,
    Usage,
)

PROVIDER = "gemini"
BASE_URL = "https://generativelanguage.googleapis.com/v1beta"

_REFUSAL = {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "IMAGE_SAFETY"}


class GeminiLLM:
    provider = PROVIDER
    supports_vision = True

    def __init__(self, api_key: str, model: str, *, timeout: float = 120.0):
        self.model = model
        self.http = httpx.AsyncClient(
            base_url=BASE_URL, headers={"x-goog-api-key": api_key}, timeout=timeout
        )

    async def stream_chat(
        self,
        *,
        system: str,
        messages: list[Message],
        tools: list[ToolSpec] | None = None,
        max_tokens: int = 4096,
    ) -> AsyncIterator[ChatEvent]:
        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": to_gemini_contents(messages),
            "generationConfig": {"maxOutputTokens": max_tokens},
        }
        if tools:
            body["tools"] = [{"functionDeclarations": [to_gemini_tool(t) for t in tools]}]

        raw_parts: list[dict[str, Any]] = []
        finish = "STOP"
        usage_meta: dict[str, Any] = {}
        block_reason = None
        try:
            async with self.http.stream(
                "POST", f"/models/{self.model}:streamGenerateContent", params={"alt": "sse"}, json=body
            ) as resp:
                if resp.status_code != 200:
                    raise gemini_error(resp.status_code, await resp.aread())
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    chunk = json.loads(line[5:])
                    usage_meta = chunk.get("usageMetadata", usage_meta)
                    block_reason = chunk.get("promptFeedback", {}).get("blockReason", block_reason)
                    for cand in chunk.get("candidates", [])[:1]:
                        for part in cand.get("content", {}).get("parts", []):
                            raw_parts.append(part)
                            if part.get("text") and not part.get("thought"):
                                yield TextDelta(part["text"])
                        finish = cand.get("finishReason", finish)
        except httpx.HTTPError as exc:
            raise ProviderError(PROVIDER, f"Could not reach the Gemini API ({type(exc).__name__}).", retryable=True) from exc

        yield ChatDone(self._result(raw_parts, finish, usage_meta, block_reason))

    def _result(self, raw_parts, finish, usage_meta, block_reason) -> ChatResult:
        parts: list[TextPart | ToolCall] = []
        text = "".join(p["text"] for p in raw_parts if p.get("text") and not p.get("thought"))
        if text:
            parts.append(TextPart(text))
        for p in raw_parts:
            if "functionCall" in p:
                fc = p["functionCall"]
                args = fc.get("args") or {}
                call_id = fc.get("id") or f"call_{uuid.uuid4().hex[:12]}"
                p["functionCall"]["id"] = call_id  # keep ids aligned with our ToolResults
                parts.append(ToolCall(call_id, fc["name"], args if isinstance(args, dict) else {}))

        if block_reason or finish in _REFUSAL:
            stop: StopReason = "refusal"
        elif finish == "MAX_TOKENS":
            stop = "max_tokens"
        elif any(isinstance(p, ToolCall) for p in parts):
            stop = "tool_use"
        else:
            stop = "end"

        prompt = usage_meta.get("promptTokenCount", 0)
        output = usage_meta.get("candidatesTokenCount", 0) + usage_meta.get("thoughtsTokenCount", 0)
        return ChatResult(
            message=Message("assistant", parts, native={PROVIDER: raw_parts}),
            stop_reason=stop,
            usage=Usage(prompt, output, cost_usd(self.model, prompt, output)),
            provider=PROVIDER,
            model=self.model,
            refusal_detail=(block_reason or finish) if stop == "refusal" else None,
        )

    async def ping(self) -> str:
        try:
            resp = await self.http.get(f"/models/{self.model}")
        except httpx.HTTPError as exc:
            raise ProviderError(PROVIDER, "Could not reach the Gemini API.", retryable=True) from exc
        if resp.status_code != 200:
            raise gemini_error(resp.status_code, resp.content)
        return f"model {self.model} available"

    async def aclose(self) -> None:
        await self.http.aclose()


# ---------------------------------------------------------------- conversion


def to_gemini_tool(spec: ToolSpec) -> dict[str, Any]:
    return {"name": spec.name, "description": spec.description, "parametersJsonSchema": spec.parameters}


def to_gemini_contents(messages: list[Message]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for msg in messages:
        if msg.role == "assistant" and PROVIDER in msg.native:
            # Replay raw parts so thought signatures survive function-calling turns.
            out.append({"role": "model", "parts": msg.native[PROVIDER]})
            continue
        parts: list[dict[str, Any]] = []
        for part in msg.parts:
            if isinstance(part, TextPart) and part.text:
                parts.append({"text": part.text})
            elif isinstance(part, ImagePart):
                parts.append({"inlineData": {"mimeType": part.media_type, "data": base64.b64encode(part.data).decode()}})
            elif isinstance(part, ToolCall):
                parts.append({"functionCall": {"id": part.id, "name": part.name, "args": part.arguments}})
            elif isinstance(part, ToolResult):
                key = "error" if part.is_error else "result"
                parts.append({"functionResponse": {"id": part.call_id, "name": part.name, "response": {key: part.content}}})
        if parts:
            out.append({"role": "model" if msg.role == "assistant" else "user", "parts": parts})
    return out


def gemini_error(status: int, body: bytes) -> ProviderError:
    try:
        message = json.loads(body).get("error", {}).get("message", "")
    except (ValueError, AttributeError):
        message = body[:200].decode(errors="replace")
    if status == 429:
        return ProviderError(
            PROVIDER, "Quota exceeded for this model (free-tier keys have no quota on Pro/preview/image models).",
            retryable=True, status=429,
        )
    if status in (401, 403):
        return ProviderError(PROVIDER, "API key was rejected.", status=status)
    if status == 404:
        return ProviderError(PROVIDER, "Model not found.", status=404)
    return ProviderError(PROVIDER, f"API error {status}: {message[:200]}", retryable=status >= 500, status=status)
