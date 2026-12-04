"""Anthropic (Claude) adapter for text + vision, streaming with tool use."""

import base64
from collections.abc import AsyncIterator
from typing import Any

import anthropic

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

PROVIDER = "anthropic"
# Server-side refusal fallback: the API re-runs a declined request on the model
# Anthropic recommends for that refusal category. Not available for Haiku.
FALLBACK_BETA = "server-side-fallback-2026-07-01"

_STOP: dict[str, StopReason] = {
    "end_turn": "end",
    "stop_sequence": "end",
    "pause_turn": "end",
    "tool_use": "tool_use",
    "max_tokens": "max_tokens",
    "refusal": "refusal",
}


class AnthropicLLM:
    provider = PROVIDER
    supports_vision = True

    def __init__(self, api_key: str, model: str, *, effort: str = "low", timeout: float = 120.0):
        self.model = model
        # Voice turns favour latency: "low" effort keeps adaptive thinking short.
        self.effort = effort
        self.client = anthropic.AsyncAnthropic(api_key=api_key, timeout=timeout, max_retries=2)

    @property
    def use_fallbacks(self) -> bool:
        return "haiku" not in self.model

    async def stream_chat(
        self,
        *,
        system: str,
        messages: list[Message],
        tools: list[ToolSpec] | None = None,
        max_tokens: int = 4096,
    ) -> AsyncIterator[ChatEvent]:
        params: dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens,
            # Stable system prompt first so it can be served from the prompt cache.
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": to_anthropic_messages(messages),
            "output_config": {"effort": self.effort},
        }
        if tools:
            params["tools"] = [to_anthropic_tool(t) for t in tools]
        betas: list[str] = []
        if self.use_fallbacks:
            betas.append(FALLBACK_BETA)
            params["fallbacks"] = "default"

        try:
            async with self.client.beta.messages.stream(**params, betas=betas) as stream:
                async for event in stream:
                    if event.type == "text" and event.text:
                        yield TextDelta(event.text)
                final = await stream.get_final_message()
        except ValueError as exc:
            # Tool input JSON the SDK could not parse at all (eager input streaming).
            raise ProviderError(PROVIDER, f"Malformed tool input from model: {exc}", retryable=True) from exc
        except anthropic.APIError as exc:
            raise map_error(exc) from exc

        yield ChatDone(from_anthropic_response(final))

    async def ping(self) -> str:
        try:
            page = await self.client.models.list(limit=100)
        except anthropic.APIError as exc:
            raise map_error(exc) from exc
        ids = [m.id for m in page.data]
        if self.model not in ids:
            raise ProviderError(PROVIDER, f"Key works, but model '{self.model}' is not available to it.")
        return f"{len(ids)} models available; using {self.model}"

    async def aclose(self) -> None:
        await self.client.close()


# ---------------------------------------------------------------- conversion


def to_anthropic_tool(spec: ToolSpec) -> dict[str, Any]:
    return {
        "name": spec.name,
        "description": spec.description,
        "input_schema": spec.parameters,
        # Stream large tool inputs (e.g. email bodies) as they are generated;
        # the orchestrator validates arguments against the schema before running.
        "eager_input_streaming": True,
    }


def to_anthropic_messages(messages: list[Message]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for msg in messages:
        if msg.role == "assistant" and PROVIDER in msg.native:
            # Replay exactly what the API returned (thinking/fallback blocks included).
            out.append({"role": "assistant", "content": msg.native[PROVIDER]})
            continue
        blocks: list[dict[str, Any]] = []
        # tool_result blocks must lead a user turn.
        for part in sorted(msg.parts, key=lambda p: not isinstance(p, ToolResult)):
            if isinstance(part, TextPart):
                if part.text:
                    blocks.append({"type": "text", "text": part.text})
            elif isinstance(part, ImagePart):
                blocks.append({
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": part.media_type,
                        "data": base64.standard_b64encode(part.data).decode(),
                    },
                })
            elif isinstance(part, ToolCall):
                blocks.append({"type": "tool_use", "id": part.id, "name": part.name, "input": part.arguments})
            elif isinstance(part, ToolResult):
                blocks.append({
                    "type": "tool_result",
                    "tool_use_id": part.call_id,
                    "content": part.content,
                    "is_error": part.is_error,
                })
        if blocks:
            out.append({"role": msg.role, "content": blocks})
    return out


def from_anthropic_response(final: Any) -> ChatResult:
    parts: list[TextPart | ToolCall] = []
    for block in final.content:
        if block.type == "text":
            parts.append(TextPart(block.text))
        elif block.type == "tool_use":
            args = block.input if isinstance(block.input, dict) else {}
            error = None if isinstance(block.input, dict) else "tool input was not a JSON object"
            parts.append(ToolCall(block.id, block.name, args, parse_error=error))

    u = final.usage
    cache_read = getattr(u, "cache_read_input_tokens", 0) or 0
    cache_write = getattr(u, "cache_creation_input_tokens", 0) or 0
    usage = Usage(
        input_tokens=u.input_tokens + cache_read + cache_write,
        output_tokens=u.output_tokens,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
        cost_usd=cost_usd(
            final.model, u.input_tokens, u.output_tokens,
            cache_read_tokens=cache_read, cache_write_tokens=cache_write,
        ),
    )
    stop = _STOP.get(final.stop_reason or "end_turn", "end")
    detail = None
    if stop == "refusal":
        details = getattr(final, "stop_details", None)
        detail = getattr(details, "explanation", None) or getattr(details, "category", None)
    elif stop == "end" and any(isinstance(p, ToolCall) for p in parts):
        stop = "tool_use"

    native = [block.to_dict() for block in final.content]
    return ChatResult(
        message=Message("assistant", list(parts), native={PROVIDER: native}),
        stop_reason=stop,
        usage=usage,
        provider=PROVIDER,
        model=final.model,
        refusal_detail=detail,
    )


def map_error(exc: anthropic.APIError) -> ProviderError:
    if isinstance(exc, anthropic.AuthenticationError):
        return ProviderError(PROVIDER, "API key was rejected.", status=401)
    if isinstance(exc, anthropic.PermissionDeniedError):
        return ProviderError(PROVIDER, "API key lacks permission for this model.", status=403)
    if isinstance(exc, anthropic.NotFoundError):
        return ProviderError(PROVIDER, "Model not found.", status=404)
    if isinstance(exc, anthropic.RateLimitError):
        return ProviderError(PROVIDER, "Rate limited - try again shortly.", retryable=True, status=429)
    if isinstance(exc, anthropic.APIStatusError):
        return ProviderError(
            PROVIDER, f"API error {exc.status_code}: {exc.message}",
            retryable=exc.status_code >= 500, status=exc.status_code,
        )
    if isinstance(exc, anthropic.APIConnectionError):
        return ProviderError(PROVIDER, "Could not reach the Anthropic API.", retryable=True)
    return ProviderError(PROVIDER, str(exc))
