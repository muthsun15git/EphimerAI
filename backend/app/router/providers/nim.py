"""NVIDIA NIM (build.nvidia.com hosted or self-hosted NIM containers).

NIM exposes the OpenAI Chat Completions API, so this is a thin preset over
the OpenAI-compatible adapter.
"""

from app.router.providers.openai_compat import OpenAICompatLLM

NIM_BASE_URL = "https://integrate.api.nvidia.com/v1"
DEFAULT_TEXT_MODEL = "meta/llama-3.3-70b-instruct"
DEFAULT_VISION_MODEL = "meta/llama-3.2-90b-vision-instruct"


def nim_llm(api_key: str, model: str, *, base_url: str | None = None, vision: bool = False) -> OpenAICompatLLM:
    return OpenAICompatLLM(
        provider="nim",
        api_key=api_key,
        model=model,
        base_url=base_url or NIM_BASE_URL,
        supports_vision=vision,
    )
