"""Replace personal and financial identifiers with stable placeholders before text goes to a cloud model.

`Masker` keeps a per-conversation map, so the same value always gets the same placeholder (`[EMAIL_1]`) and the model can
still reason about "the same account". Everything the model sends back (text, streamed text, and the arguments of tool
calls) is swapped back locally, so people and tools only ever see the real values.

Detection is deterministic code, not a model: it finds what it is built to find (emails, phone numbers, IBANs, card numbers
that pass the Luhn check, common national IDs and any patterns an administrator adds). It can't recognise names, free-text
addresses or anything inside images. That limit is stated in the UI and docs.
"""

import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from typing import Any

from app.router.types import ChatDone, ChatResult, ImagePart, Message, TextDelta, TextPart, ToolCall, ToolResult

MAX_CUSTOM_PATTERNS = 20
MAX_PATTERN_LEN = 200
MAX_TEXT = 400_000  # past this, detection is skipped for the piece rather than spending seconds on it
_TOKEN = re.compile(r"\[([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*_\d+)\]")


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def _iban_ok(raw: str) -> bool:
    s = re.sub(r"\s", "", raw).upper()
    if not 15 <= len(s) <= 34:
        return False
    moved = s[4:] + s[:4]
    try:
        return int("".join(str(int(c, 36)) for c in moved)) % 97 == 1
    except ValueError:
        return False


def _card_ok(raw: str) -> bool:
    digits = re.sub(r"\D", "", raw)
    return 13 <= len(digits) <= 19 and _luhn(digits) and len(set(digits)) > 1


def _phone_ok(raw: str) -> bool:
    digits = re.sub(r"\D", "", raw)
    if not 9 <= len(digits) <= 15:
        return False
    return raw.lstrip().startswith("+") or bool(re.search(r"[ ()\-.]", raw.strip()))  # a bare digit run is an id or an amount


def _ssn_ok(raw: str) -> bool:
    area, group, serial = raw.split("-")
    return area not in ("000", "666") and not area.startswith("9") and group != "00" and serial != "0000"


@dataclass(frozen=True)
class Detector:
    label: str  # the placeholder prefix
    pattern: re.Pattern[str]
    valid: Any = None
    priority: int = 5  # lower wins when two matches overlap


DETECTORS: dict[str, Detector] = {
    "iban": Detector("IBAN", re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?\b"), _iban_ok, 1),
    "card": Detector("CARD", re.compile(r"(?<![\d-])\d(?:[ -]?\d){12,18}(?![\d-])"), _card_ok, 2),
    "email": Detector("EMAIL", re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"), None, 3),
    "ssn": Detector("ID", re.compile(r"(?<![\d-])\d{3}-\d{2}-\d{4}(?![\d-])"), _ssn_ok, 3),
    "nino": Detector("ID", re.compile(r"\b[A-CEGHJ-PR-TW-Z][A-CEGHJ-NPR-TW-Z] ?\d{2} ?\d{2} ?\d{2} ?[A-D]\b"), None, 3),
    "aadhaar": Detector("ID", re.compile(r"(?<![\d ])[2-9]\d{3} \d{4} \d{4}(?![\d ])"), None, 4),
    "phone": Detector("PHONE", re.compile(r"(?<![\w.])\+?\d[\d ()\-.]{7,17}\d(?![\w])"), _phone_ok, 6),
}
DEFAULT_DETECTORS = ("iban", "card", "email", "ssn", "nino", "aadhaar", "phone")
GROUPS = {"national_id": ("ssn", "nino", "aadhaar")}


class MaskingError(ValueError):
    pass


def expand_detectors(names: list[str]) -> list[str]:
    out: list[str] = []
    for n in names:
        for m in GROUPS.get(n, (n,)):
            if m not in DETECTORS:
                raise MaskingError(f"unknown detector '{n}' (use {', '.join([*DETECTORS, *GROUPS])})")
            if m not in out:
                out.append(m)
    return out


def check_custom_pattern(name: str, regex: str) -> None:
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,15}", name or ""):
        raise MaskingError("a pattern name must be 1 to 16 letters or digits, starting with a letter")
    if not regex or len(regex) > MAX_PATTERN_LEN:
        raise MaskingError(f"pattern '{name}' must be 1 to {MAX_PATTERN_LEN} characters")
    if re.search(r"\([^)]*[+*][^)]*\)[+*{]", regex) or re.search(r"\(\?[=!<]", regex):
        raise MaskingError(f"pattern '{name}' has nested repetition or lookaround, which can hang the server; simplify it")
    try:
        compiled = re.compile(regex)
    except re.error as exc:
        raise MaskingError(f"pattern '{name}' isn't a valid regular expression: {exc}") from None
    if compiled.match(""):
        raise MaskingError(f"pattern '{name}' matches empty text")


class Masker:
    def __init__(self, detectors: list[str] | None = None, custom: list[dict[str, str]] | None = None):
        names = expand_detectors(list(detectors if detectors is not None else DEFAULT_DETECTORS))
        self._detectors: list[Detector] = []
        for pat in custom or []:
            check_custom_pattern(pat.get("name", ""), pat.get("regex", ""))
            self._detectors.append(Detector(pat["name"].upper(), re.compile(pat["regex"]), None, 0))
        self._detectors += [DETECTORS[n] for n in names]
        self._token_of: dict[tuple[str, str], str] = {}
        self._value_of: dict[str, str] = {}
        self._counts: dict[str, int] = {}

    @property
    def active(self) -> bool:
        return bool(self._detectors)

    def _token(self, label: str, value: str) -> str:
        key = (label, re.sub(r"[\s-]", "", value).casefold() if label in ("CARD", "IBAN", "PHONE", "ID") else value.casefold())
        tok = self._token_of.get(key)
        if tok is None:
            n = self._counts[label] = self._counts.get(label, 0) + 1
            tok = self._token_of[key] = f"[{label}_{n}]"
            self._value_of[tok] = value
        return tok

    def mask(self, text: str) -> str:
        if not text or not self._detectors or len(text) > MAX_TEXT:
            return text
        spans: list[tuple[int, int, int, Detector]] = []
        for det in self._detectors:
            for m in det.pattern.finditer(text):
                if det.valid is None or det.valid(m.group(0)):
                    spans.append((det.priority, m.start(), m.end(), det))
        chosen: list[tuple[int, int, Detector]] = []
        taken: list[tuple[int, int]] = []
        for _prio, s, e, det in sorted(spans, key=lambda x: (x[0], -(x[2] - x[1]), x[1])):
            if all(e <= a or s >= b for a, b in taken):
                taken.append((s, e))
                chosen.append((s, e, det))
        out, pos = [], 0
        for s, e, det in sorted(chosen, key=lambda x: x[0]):
            out.append(text[pos:s])
            out.append(self._token(det.label, text[s:e]))
            pos = e
        out.append(text[pos:])
        return "".join(out)

    def unmask(self, text: str) -> str:
        if not text or not self._value_of:
            return text
        return _TOKEN.sub(lambda m: self._value_of.get(m.group(0), m.group(0)), text)

    def mask_value(self, value: Any) -> Any:
        """Mask every string inside tool arguments (nested dicts and lists too)."""
        if isinstance(value, str):
            return self.mask(value)
        if isinstance(value, dict):
            return {k: self.mask_value(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.mask_value(v) for v in value]
        return value

    def unmask_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.unmask(value)
        if isinstance(value, dict):
            return {k: self.unmask_value(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.unmask_value(v) for v in value]
        return value

    def mask_message(self, msg: Message) -> Message:
        parts: list[Any] = []
        for p in msg.parts:
            if isinstance(p, TextPart):
                parts.append(TextPart(self.mask(p.text)))
            elif isinstance(p, ToolResult):
                parts.append(replace(p, content=self.mask(p.content)))
            elif isinstance(p, ToolCall):
                parts.append(replace(p, arguments=self.mask_value(p.arguments)))
            else:
                parts.append(p)  # images: pixels can't be masked (documented limit)
        # Native content is keyed by provider and was produced by that provider from masked text, so it replays as is.
        return Message(msg.role, parts, msg.native)

    def unmask_message(self, msg: Message) -> Message:
        parts: list[Any] = []
        for p in msg.parts:
            if isinstance(p, TextPart):
                parts.append(TextPart(self.unmask(p.text)))
            elif isinstance(p, ToolCall):
                parts.append(replace(p, arguments=self.unmask_value(p.arguments)))
            else:
                parts.append(p)
        return Message(msg.role, parts, msg.native)


class StreamUnmasker:
    """Swaps placeholders back in streamed text, holding back a possibly incomplete `[TOKEN_1]` until it is whole."""

    MAX_HOLD = 40

    def __init__(self, masker: Masker):
        self._m = masker
        self._buf = ""

    def feed(self, text: str) -> str:
        self._buf += text
        cut = self._buf.rfind("[")
        if cut != -1 and "]" not in self._buf[cut:] and len(self._buf) - cut <= self.MAX_HOLD:
            ready, self._buf = self._buf[:cut], self._buf[cut:]
        else:
            ready, self._buf = self._buf, ""
        return self._m.unmask(ready)

    def flush(self) -> str:
        rest, self._buf = self._buf, ""
        return self._m.unmask(rest)


class MaskedLLM:
    """Wraps a cloud chat adapter: the provider only ever sees placeholders; callers only ever see real values."""

    def __init__(self, inner: Any, masker: Masker):
        self._inner, self._masker = inner, masker
        self.provider, self.model, self.supports_vision = inner.provider, inner.model, inner.supports_vision

    async def stream_chat(self, *, system: str, messages: list[Message], tools: Any = None, max_tokens: int = 4096) -> AsyncIterator[Any]:
        masked = [self._masker.mask_message(m) for m in messages]
        stream = StreamUnmasker(self._masker)
        async for event in self._inner.stream_chat(system=system, messages=masked, tools=tools, max_tokens=max_tokens):
            if isinstance(event, TextDelta):
                if text := stream.feed(event.text):
                    yield TextDelta(text)
            elif isinstance(event, ChatDone):
                if tail := stream.flush():
                    yield TextDelta(tail)
                r = event.result
                yield ChatDone(ChatResult(self._masker.unmask_message(r.message), r.stop_reason, r.usage, r.provider, r.model, r.refusal_detail))
            else:
                yield event

    async def ping(self) -> str:
        return await self._inner.ping()

    async def aclose(self) -> None:  # the router owns and closes the adapter
        return None
