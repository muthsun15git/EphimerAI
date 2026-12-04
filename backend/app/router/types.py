"""Provider-neutral types shared by every modality adapter.

The agent works only with these types; each provider adapter converts them
to and from its own wire format. Assistant turns keep the provider's native
content in `Message.native` so it can be replayed verbatim to the same
provider (Anthropic thinking blocks, Gemini thought signatures).
"""

from dataclasses import dataclass, field
from typing import Any, Literal

from jsonschema import Draft202012Validator

Role = Literal["user", "assistant"]
StopReason = Literal["end", "tool_use", "max_tokens", "refusal"]


# ---------------------------------------------------------------- message parts


@dataclass
class TextPart:
    text: str


@dataclass
class ImagePart:
    data: bytes
    media_type: str = "image/jpeg"


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    # Set when the model produced arguments that are not valid JSON.
    parse_error: str | None = None


@dataclass
class ToolResult:
    call_id: str
    name: str
    content: str
    is_error: bool = False


Part = TextPart | ImagePart | ToolCall | ToolResult


@dataclass
class Message:
    role: Role
    parts: list[Part]
    # provider name -> native assistant content, replayed only to that provider.
    native: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def user(cls, text: str, *images: ImagePart) -> "Message":
        return cls("user", [*images, TextPart(text)])

    @property
    def text(self) -> str:
        return "".join(p.text for p in self.parts if isinstance(p, TextPart))

    @property
    def tool_calls(self) -> list[ToolCall]:
        return [p for p in self.parts if isinstance(p, ToolCall)]


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]  # JSON Schema (object)


# ---------------------------------------------------------------- results


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    # Parts of input_tokens that were served from, or written to, the provider's prompt cache.
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(
            self.input_tokens + other.input_tokens,
            self.output_tokens + other.output_tokens,
            self.cost_usd + other.cost_usd,
            self.cache_read_tokens + other.cache_read_tokens,
            self.cache_write_tokens + other.cache_write_tokens,
        )

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass
class ChatResult:
    message: Message
    stop_reason: StopReason
    usage: Usage
    provider: str
    model: str
    refusal_detail: str | None = None


@dataclass
class TextDelta:
    text: str


@dataclass
class ChatDone:
    result: ChatResult


ChatEvent = TextDelta | ChatDone


@dataclass
class Transcript:
    text: str
    language: str | None = None
    duration_s: float | None = None


@dataclass
class GeneratedImage:
    data: bytes
    media_type: str = "image/png"
    revised_prompt: str | None = None


VideoStatus = Literal["queued", "running", "succeeded", "failed"]


@dataclass
class VideoJob:
    id: str
    provider: str
    status: VideoStatus
    video_url: str | None = None
    error: str | None = None


# ---------------------------------------------------------------- errors


class ProviderError(Exception):
    """A provider call failed. `message` is safe to show the user."""

    def __init__(self, provider: str, message: str, *, retryable: bool = False, status: int | None = None):
        super().__init__(f"{provider}: {message}")
        self.provider = provider
        self.message = message
        self.retryable = retryable
        self.status = status


class ProviderNotConfigured(ProviderError):
    pass


class LocalModelRequired(ProviderNotConfigured):
    """Restricted data may only be handled locally, and no local model is set up for this."""

    def __init__(self, provider: str, needs: str):
        super().__init__(provider, f"This needs {needs}.")
        self.needs = needs


# ---------------------------------------------------------------- helpers


def validate_tool_args(spec: ToolSpec, call: ToolCall) -> str | None:
    """Return a human-readable error if the call's arguments don't match the schema."""
    if call.parse_error:
        return f"Arguments were not valid JSON: {call.parse_error}"
    errors = sorted(Draft202012Validator(spec.parameters).iter_errors(call.arguments), key=lambda e: e.path)
    if not errors:
        return None
    return "; ".join(
        f"{'/'.join(map(str, e.path)) or '(root)'}: {e.message}" for e in errors[:5]
    )
