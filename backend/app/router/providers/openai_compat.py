"""OpenAI Chat Completions adapter.

Works for OpenAI itself and any OpenAI-compatible endpoint: NVIDIA NIM,
Ollama, vLLM, LM Studio. Chat Completions is used (not the Responses API)
because it is what every compatible server implements.
"""

import base64
import json
from collections.abc import AsyncIterator
from typing import Any

import openai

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

_STOP: dict[str, StopReason] = {
    "stop": "end",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "length": "max_tokens",
    "content_filter": "refusal",
}


class OpenAICompatLLM:
    def __init__(
        self,
        *,
        provider: str,
        api_key: str,
        model: str,
        base_url: str | None = None,
        supports_vision: bool = True,
        official: bool = False,
        timeout: float = 120.0,
    ):
        self.provider = provider
        self.model = model
        self.supports_vision = supports_vision
        # OpenAI proper supports max_completion_tokens, usage in streams and
        # reasoning_effort; compatible servers may not.
        self.official = official
        self.client = openai.AsyncOpenAI(
            api_key=api_key or "not-needed", base_url=base_url or None, timeout=timeout, max_retries=2
        )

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
            "messages": to_openai_messages(system, messages),
            "stream": True,
        }
        if self.official:
            params["max_completion_tokens"] = max_tokens
            params["stream_options"] = {"include_usage": True}
            if self.model.startswith(("gpt-5", "o")):
                params["reasoning_effort"] = "low"  # voice turns favour latency
        else:
            params["max_tokens"] = max_tokens
        if tools:
            params["tools"] = [to_openai_tool(t) for t in tools]

        text: list[str] = []
        calls: dict[int, dict[str, str]] = {}
        finish = "stop"
        usage = Usage()
        model = self.model
        try:
            stream = await self.client.chat.completions.create(**params)
            async for chunk in stream:
                model = chunk.model or model
                if chunk.usage:
                    usage = Usage(chunk.usage.prompt_tokens or 0, chunk.usage.completion_tokens or 0)
                for choice in chunk.choices:
                    delta = choice.delta
                    if delta and delta.content:
                        text.append(delta.content)
                        yield TextDelta(delta.content)
                    for tc in (delta.tool_calls or []) if delta else []:
                        slot = calls.setdefault(tc.index, {"id": "", "name": "", "arguments": ""})
                        if tc.id:
                            slot["id"] = tc.id
                        if tc.function and tc.function.name:
                            slot["name"] += tc.function.name
                        if tc.function and tc.function.arguments:
                            slot["arguments"] += tc.function.arguments
                    if choice.finish_reason:
                        finish = choice.finish_reason
        except openai.APIError as exc:
            raise map_error(self.provider, exc) from exc

        parts: list[TextPart | ToolCall] = []
        if text:
            parts.append(TextPart("".join(text)))
        for index in sorted(calls):
            parts.append(_parse_call(calls[index], index))

        stop = _STOP.get(finish, "end")
        if stop == "end" and any(isinstance(p, ToolCall) for p in parts):
            stop = "tool_use"
        usage.cost_usd = cost_usd(model, usage.input_tokens, usage.output_tokens)
        yield ChatDone(
            ChatResult(
                message=Message("assistant", parts),
                stop_reason=stop,
                usage=usage,
                provider=self.provider,
                model=model,
                refusal_detail="Blocked by the provider's content filter." if stop == "refusal" else None,
            )
        )

    async def ping(self) -> str:
        try:
            page = await self.client.models.list()
        except openai.APIError as exc:
            raise map_error(self.provider, exc) from exc
        ids = [m.id for m in page.data]
        if ids and self.model not in ids:
            raise ProviderError(self.provider, f"Endpoint works, but model '{self.model}' is not available.")
        return f"{len(ids)} models available; using {self.model}"

    async def aclose(self) -> None:
        await self.client.close()


# ---------------------------------------------------------------- conversion


def to_openai_tool(spec: ToolSpec) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {"name": spec.name, "description": spec.description, "parameters": spec.parameters},
    }


def data_url(image: ImagePart) -> str:
    return f"data:{image.media_type};base64,{base64.b64encode(image.data).decode()}"


def to_openai_messages(system: str, messages: list[Message]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for msg in messages:
        if msg.role == "assistant":
            entry: dict[str, Any] = {"role": "assistant", "content": msg.text or None}
            if msg.tool_calls:
                entry["tool_calls"] = [
                    {
                        "id": c.id,
                        "type": "function",
                        "function": {"name": c.name, "arguments": json.dumps(c.arguments)},
                    }
                    for c in msg.tool_calls
                ]
            out.append(entry)
            continue

        # Tool results become role=tool messages that must directly follow the call.
        for part in msg.parts:
            if isinstance(part, ToolResult):
                content = f"ERROR: {part.content}" if part.is_error else part.content
                out.append({"role": "tool", "tool_call_id": part.call_id, "content": content})

        images = [p for p in msg.parts if isinstance(p, ImagePart)]
        texts = [p.text for p in msg.parts if isinstance(p, TextPart) and p.text]
        if images:
            content: list[dict[str, Any]] = [
                {"type": "image_url", "image_url": {"url": data_url(img)}} for img in images
            ]
            content += [{"type": "text", "text": t} for t in texts]
            out.append({"role": "user", "content": content})
        elif texts:
            out.append({"role": "user", "content": "\n".join(texts)})
    return out


def _parse_call(raw: dict[str, str], index: int) -> ToolCall:
    call_id = raw["id"] or f"call_{index}"
    try:
        args = json.loads(raw["arguments"] or "{}")
    except json.JSONDecodeError as exc:
        return ToolCall(call_id, raw["name"], {}, parse_error=str(exc))
    if not isinstance(args, dict):
        return ToolCall(call_id, raw["name"], {}, parse_error="arguments were not a JSON object")
    return ToolCall(call_id, raw["name"], args)


def map_error(provider: str, exc: openai.APIError) -> ProviderError:
    if isinstance(exc, openai.AuthenticationError):
        return ProviderError(provider, "API key was rejected.", status=401)
    if isinstance(exc, openai.PermissionDeniedError):
        return ProviderError(provider, "API key lacks permission for this model.", status=403)
    if isinstance(exc, openai.NotFoundError):
        return ProviderError(provider, "Model or endpoint not found.", status=404)
    if isinstance(exc, openai.RateLimitError):
        return ProviderError(provider, "Rate limit or quota exceeded.", retryable=True, status=429)
    if isinstance(exc, openai.APIStatusError):
        return ProviderError(
            provider, f"API error {exc.status_code}: {exc.message}",
            retryable=exc.status_code >= 500, status=exc.status_code,
        )
    if isinstance(exc, openai.APIConnectionError):
        return ProviderError(provider, "Could not reach the endpoint.", retryable=True)
    return ProviderError(provider, str(exc))
