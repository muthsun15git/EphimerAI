"""Voice helpers: WAV wrapping for STT and sentence chunking for streaming TTS."""

import io
import re
import wave

_SENTENCE_END = re.compile(r"(?<=[.!?…])[\"')\]]*\s+|\n+")
_MARKDOWN = re.compile(r"[*_`#>|]+|\[(.*?)\]\(.*?\)|https?://\S+")
# Speak the first chunk early (shorter minimum) so audio starts fast.
FIRST_MIN_CHARS = 12
MIN_CHARS = 40


def pcm16_to_wav(pcm: bytes, sample_rate: int, channels: int = 1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    return buf.getvalue()


def speakable(text: str) -> str:
    """Strip markdown/URLs that TTS would read out literally."""
    text = _MARKDOWN.sub(lambda m: m.group(1) or " ", text)
    return re.sub(r"\s+", " ", text).strip()


class SentenceChunker:
    """Accumulates streamed text and yields speakable chunks at sentence ends."""

    def __init__(self) -> None:
        self._buf = ""
        self._emitted = 0

    def feed(self, text: str) -> list[str]:
        self._buf += text
        out: list[str] = []
        while True:
            minimum = FIRST_MIN_CHARS if self._emitted == 0 else MIN_CHARS
            cut = None
            for match in _SENTENCE_END.finditer(self._buf):
                if match.end() >= minimum:
                    cut = match.end()
                    break
            if cut is None:
                return out
            chunk, self._buf = speakable(self._buf[:cut]), self._buf[cut:]
            if chunk:
                out.append(chunk)
                self._emitted += 1

    def flush(self) -> str | None:
        chunk, self._buf = speakable(self._buf), ""
        return chunk or None
