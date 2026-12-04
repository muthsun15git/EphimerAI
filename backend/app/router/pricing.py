"""Token prices used for the session cost budget (USD per 1M tokens).

Unknown models cost $0 here, so only the token budget limits them. Add
entries (or adjust them when prices change) to keep the USD budget accurate.
"""

import logging

log = logging.getLogger(__name__)

# model id prefix -> (input $/1M, output $/1M). Longest matching prefix wins.
PRICES: dict[str, tuple[float, float]] = {
    # Anthropic
    "claude-fable-5-2": (8.00, 40.00),
    "claude-fable-5-1": (10.00, 50.00),
    "claude-opus-5-5": (4.00, 20.00),
    "claude-opus-5": (5.00, 25.00),
    "claude-opus-4": (5.00, 25.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
    # OpenAI (approximate - check https://openai.com/api/pricing)
    "gpt-5-mini": (0.25, 2.00),
    "gpt-5": (1.25, 10.00),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    # Google (approximate - check https://ai.google.dev/pricing)
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-pro": (1.25, 10.00),
}

# Price of input read from the prompt cache, as a share of the input price. 0.1 unless listed.
CACHE_READ_SHARE: dict[str, float] = {
    "claude-fable-5-2": 0.025,
    "claude-fable-5-1": 0.025,
    "claude-opus-5-5": 0.05,
    "claude-sonnet-5-5": 0.05,
}
# Haiku 5.5 costs more once the whole prompt is longer than this.
HAIKU_LONG_PROMPT = 100_000
HAIKU_LONG_PRICES = (0.50, 2.50)

_warned: set[str] = set()


def cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    *,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> float:
    match = max((p for p in PRICES if model.startswith(p)), key=len, default=None)
    if match is None:
        if model not in _warned:
            _warned.add(model)
            log.info("No price for model %s; it will count against the token budget only", model)
        return 0.0
    price_in, price_out = PRICES[match]
    if match == "claude-haiku-5-5" and input_tokens + cache_read_tokens + cache_write_tokens > HAIKU_LONG_PROMPT:
        price_in, price_out = HAIKU_LONG_PRICES
    return (
        input_tokens * price_in
        + cache_read_tokens * price_in * CACHE_READ_SHARE.get(match, 0.1)
        + cache_write_tokens * price_in * 1.25
        + output_tokens * price_out
    ) / 1_000_000
