"""Unified modality router: picks and builds the provider adapter for each
modality (text, vision, stt, tts, image, video) per user.

Credentials resolve in order: the user's vault entry (pasted in /settings) ->
the .env fallback. Defaults and model choices are per-user preferences stored
alongside, falling back to .env defaults and the DEFAULT_MODELS table.
"""

import asyncio
import hashlib
import time
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import Settings
from app.router.providers import nim
from app.router.providers.anthropic_provider import AnthropicLLM
from app.router.providers.gemini import GeminiLLM
from app.router.providers.media_gen import FluxImage, GeminiImage, KieVideo, OpenAIImage, RunwayVideo
from app.router.providers.openai_compat import OpenAICompatLLM
from app.router.providers.speech import DeepgramSTT, ElevenLabsTTS, OpenAISTT, OpenAITTS
from app.router.types import LocalModelRequired, ProviderError, ProviderNotConfigured
from app.security.vault import Vault
from app.usage import MeteredLLM, UsageRecorder

Modality = Literal["text", "vision", "stt", "tts", "image", "video"]
LOCAL_NEEDS = {
    "text": "a local language model (set LOCAL_LLM_BASE_URL and LOCAL_LLM_MODEL)",
    "vision": "a local model that can see images (set LOCAL_LLM_BASE_URL and LOCAL_VLM_MODEL)",
    "stt": "a local speech-to-text server (set LOCAL_STT_BASE_URL)",
    "tts": "a local voice server (set LOCAL_TTS_BASE_URL)",
}
MODALITIES: tuple[Modality, ...] = ("text", "vision", "stt", "tts", "image", "video")


@dataclass(frozen=True)
class ProviderInfo:
    label: str
    modalities: tuple[Modality, ...]
    env_key: str | None  # Settings attribute holding the .env API key
    needs_base_url: bool = False
    docs_url: str = ""


PROVIDERS: dict[str, ProviderInfo] = {
    "anthropic": ProviderInfo("Anthropic Claude", ("text", "vision"), "anthropic_api_key", docs_url="https://console.anthropic.com/settings/keys"),
    "openai": ProviderInfo("OpenAI", ("text", "vision", "stt", "tts", "image"), "openai_api_key", docs_url="https://platform.openai.com/api-keys"),
    "gemini": ProviderInfo("Google Gemini", ("text", "vision", "image"), "gemini_api_key", docs_url="https://aistudio.google.com/apikey"),
    "nim": ProviderInfo("NVIDIA NIM", ("text", "vision"), "nvidia_api_key", docs_url="https://build.nvidia.com"),
    "local": ProviderInfo("Local (Ollama / vLLM)", ("text", "vision", "stt", "tts"), None, needs_base_url=True),
    "deepgram": ProviderInfo("Deepgram", ("stt",), "deepgram_api_key", docs_url="https://console.deepgram.com"),
    "elevenlabs": ProviderInfo("ElevenLabs", ("tts",), "elevenlabs_api_key", docs_url="https://elevenlabs.io/app/settings/api-keys"),
    "fal": ProviderInfo("Flux (fal.ai)", ("image",), "fal_api_key", docs_url="https://fal.ai/dashboard/keys"),
    "kie": ProviderInfo("Kie.ai (Veo / Seedance)", ("video",), "kie_api_key", docs_url="https://kie.ai/api-key"),
    "runway": ProviderInfo("Runway", ("video",), "runway_api_key", docs_url="https://dev.runwayml.com"),
}

DEFAULT_MODELS: dict[tuple[str, Modality], str] = {
    ("anthropic", "text"): "claude-opus-5-5",
    ("anthropic", "vision"): "claude-opus-5-5",
    ("openai", "text"): "gpt-5-mini",
    ("openai", "vision"): "gpt-5-mini",
    ("openai", "stt"): "gpt-4o-mini-transcribe",
    ("openai", "tts"): "gpt-4o-mini-tts",
    ("openai", "image"): "gpt-image-2",
    ("gemini", "text"): "gemini-2.5-flash",
    ("gemini", "vision"): "gemini-2.5-flash",
    ("gemini", "image"): "gemini-2.5-flash-image",
    ("nim", "text"): nim.DEFAULT_TEXT_MODEL,
    ("nim", "vision"): nim.DEFAULT_VISION_MODEL,
    ("local", "tts"): "kokoro",
    ("local", "stt"): "whisper-1",
    ("deepgram", "stt"): "nova-3",
    ("elevenlabs", "tts"): "eleven_flash_v2_5",
    ("fal", "image"): "fal-ai/flux/schnell",
    ("kie", "video"): "veo3_fast",
    ("runway", "video"): "gen4.5",
}

# Cheap models for bulk background work (see ModalityRouter.get_light_text).
LIGHT_TEXT_MODELS: dict[str, str] = {
    "anthropic": "claude-haiku-5-5",
    "openai": "gpt-5-mini",
    "gemini": "gemini-2.5-flash",
}

PREFS_KIND, PREFS_NAME = "pref", "router"
CRED_KIND = "provider"


@dataclass
class Credential:
    api_key: str = ""
    base_url: str = ""
    source: Literal["vault", "env", "none"] = "none"

    @property
    def usable(self) -> bool:
        return bool(self.api_key or self.base_url)


@dataclass
class RouterConfig:
    creds: dict[str, Credential]
    defaults: dict[Modality, str]
    models: dict[str, str]  # "provider.modality" -> model id

    def model_for(self, provider: str, modality: Modality, settings: Settings) -> str:
        override = self.models.get(f"{provider}.{modality}")
        if override:
            return override
        if provider == "local":
            if modality == "stt":
                return settings.local_stt_model or DEFAULT_MODELS[("local", "stt")]
            if modality == "vision":
                return settings.local_vlm_model or settings.local_llm_model
            if modality == "text":
                return settings.local_llm_model
        return DEFAULT_MODELS.get((provider, modality), "")

    def configured(self, provider: str) -> bool:
        return self.creds.get(provider, Credential()).usable

    def usable_for(self, provider: str, modality: Modality, settings: Settings) -> bool:
        """Configured, and for the local server's speech endpoints, actually pointed at one."""
        if provider not in PROVIDERS or modality not in PROVIDERS[provider].modalities or not self.configured(provider):
            return False
        if provider == "local":
            if modality == "stt":
                return bool(settings.local_stt_base_url)
            if modality == "tts":
                return bool(settings.local_tts_base_url)
            return bool(self.model_for("local", modality, settings))
        return True


class ModalityRouter:
    def __init__(self, settings: Settings, vault: Vault, sessionmaker: async_sessionmaker, usage: UsageRecorder | None = None):
        self.usage = usage
        self.settings = settings
        self.vault = vault
        self._sessionmaker = sessionmaker
        self._adapters: dict[str, Any] = {}
        self._lock = asyncio.Lock()

    # ---------------------------------------------------------------- config

    async def config(self, user_id: str) -> RouterConfig:
        async with self._sessionmaker() as db:
            stored = {i.name: i for i in await self.vault.info(db, user_id, CRED_KIND)}
            secrets = {name: await self.vault.get(db, user_id, CRED_KIND, name) or {} for name in stored}
            prefs = next(iter(await self.vault.info(db, user_id, PREFS_KIND)), None)
        prefs_meta = prefs.meta if prefs else {}

        creds: dict[str, Credential] = {}
        for name, info in PROVIDERS.items():
            secret = secrets.get(name) or {}
            if secret.get("api_key") or secret.get("base_url"):
                creds[name] = Credential(secret.get("api_key", ""), secret.get("base_url", ""), "vault")
                continue
            env_key = getattr(self.settings, info.env_key, "") if info.env_key else ""
            env_url = (self.settings.local_llm_base_url or self.settings.local_tts_base_url) if name == "local" else ""
            if env_key or env_url:
                creds[name] = Credential(env_key, env_url, "env")
            else:
                creds[name] = Credential()

        defaults: dict[Modality, str] = {}
        stored_defaults = prefs_meta.get("defaults", {})
        for modality in MODALITIES:
            choice = stored_defaults.get(modality) or getattr(self.settings, f"default_{modality}_provider", "")
            defaults[modality] = choice
        return RouterConfig(creds, defaults, dict(prefs_meta.get("models", {})))

    async def save_preferences(
        self, user_id: str, defaults: dict[str, str] | None = None, models: dict[str, str] | None = None
    ) -> None:
        for modality, provider in (defaults or {}).items():
            if modality not in MODALITIES or provider not in PROVIDERS or modality not in PROVIDERS[provider].modalities:
                raise ValueError(f"{provider} cannot be used for {modality}")
        for key in models or {}:
            provider, _, modality = key.partition(".")
            if provider not in PROVIDERS or modality not in PROVIDERS[provider].modalities:
                raise ValueError(f"Invalid model key '{key}' (expected provider.modality)")
        async with self._sessionmaker() as db:
            current = next(iter(await self.vault.info(db, user_id, PREFS_KIND)), None)
            meta = dict(current.meta) if current else {}
            if defaults is not None:
                meta["defaults"] = {**meta.get("defaults", {}), **defaults}
            if models is not None:
                meta["models"] = {k: v for k, v in {**meta.get("models", {}), **models}.items() if v}
            await self.vault.put(db, user_id, PREFS_KIND, PREFS_NAME, {}, meta)

    # ---------------------------------------------------------------- adapters

    async def get(self, user_id: str, modality: Modality, provider: str | None = None, *, local_only: bool = False) -> Any:
        """The adapter for a modality. With `local_only` only the local server qualifies, and if it can't serve this
        modality the call fails with LocalModelRequired rather than ever falling back to a cloud provider."""
        cfg = await self.config(user_id)
        if local_only:
            if not cfg.usable_for("local", modality, self.settings):
                raise LocalModelRequired("local", LOCAL_NEEDS[modality])
            provider = "local"
        provider = provider or cfg.defaults.get(modality, "")
        usable = cfg.usable_for(provider, modality, self.settings)
        if not usable:
            # Default unusable: fall back to the first configured provider for this modality.
            fallback = next((p for p in PROVIDERS if cfg.usable_for(p, modality, self.settings)), None)
            if fallback is None:
                raise ProviderNotConfigured(
                    provider or modality, f"No provider is configured for {modality}. Add an API key in Settings."
                )
            provider = fallback
        model = cfg.model_for(provider, modality, self.settings)
        if not model:
            raise ProviderNotConfigured(provider, f"No model set for {provider} {modality}. Choose one in Settings.")
        cred = cfg.creds[provider]
        if provider == "local" and modality == "tts" and self.settings.local_tts_base_url:
            cred = Credential(cred.api_key, self.settings.local_tts_base_url, cred.source)
        if provider == "local" and modality == "stt":
            cred = Credential(cred.api_key, self.settings.local_stt_base_url, cred.source)
        return self._metered(await self._adapter(provider, modality, model, cred), user_id, modality)

    def _metered(self, adapter: Any, user_id: str, modality: Modality) -> Any:
        if self.usage is None or modality not in ("text", "vision"):
            return adapter
        return MeteredLLM(adapter, self.usage, user_id, modality)

    async def get_light_text(self, user_id: str, *, local_only: bool = False) -> Any:
        """A small, fast text model on the user's default text provider.

        For high-volume background calls (contextualising chunks, reranking) where the
        flagship model would be slow and expensive.
        """
        if local_only:
            return await self.get(user_id, "text", local_only=True)
        cfg = await self.config(user_id)
        wanted = cfg.defaults.get("text", "")
        provider = wanted if wanted in LIGHT_TEXT_MODELS and cfg.configured(wanted) else next(
            (p for p in LIGHT_TEXT_MODELS if cfg.configured(p)), None
        )
        if provider is None:
            return await self.get(user_id, "text")
        adapter = await self._adapter(provider, "text", LIGHT_TEXT_MODELS[provider], cfg.creds[provider])
        return self._metered(adapter, user_id, "text")

    async def _adapter(self, provider: str, modality: Modality, model: str, cred: Credential) -> Any:
        fingerprint = hashlib.sha256(f"{cred.api_key}|{cred.base_url}".encode()).hexdigest()[:16]
        cache_key = f"{provider}|{modality}|{model}|{fingerprint}"
        async with self._lock:
            adapter = self._adapters.get(cache_key)
            if adapter is None:
                adapter = build_adapter(provider, modality, model, cred)
                self._adapters[cache_key] = adapter
            return adapter

    async def test(self, user_id: str, provider: str) -> dict[str, Any]:
        """Cheap live check for every modality the provider is used for."""
        if provider not in PROVIDERS:
            raise ValueError(f"Unknown provider {provider}")
        cfg = await self.config(user_id)
        cred = cfg.creds[provider]
        if not cred.usable:
            return {"ok": False, "detail": "Not configured.", "latency_ms": 0}
        modality = PROVIDERS[provider].modalities[0]
        model = cfg.model_for(provider, modality, self.settings)
        adapter = build_adapter(provider, modality, model, cred)
        started = time.perf_counter()
        try:
            detail = await adapter.ping()
            ok = True
        except ProviderError as exc:
            detail, ok = exc.message, False
        finally:
            await adapter.aclose()
        return {"ok": ok, "detail": detail, "latency_ms": round((time.perf_counter() - started) * 1000)}

    async def aclose(self) -> None:
        async with self._lock:
            adapters, self._adapters = list(self._adapters.values()), {}
        for adapter in adapters:
            await adapter.aclose()


def build_adapter(provider: str, modality: Modality, model: str, cred: Credential) -> Any:
    key, url = cred.api_key, cred.base_url or None
    if modality in ("text", "vision"):
        if provider == "anthropic":
            return AnthropicLLM(key, model)
        if provider == "openai":
            return OpenAICompatLLM(provider="openai", api_key=key, model=model, base_url=url, official=True)
        if provider == "gemini":
            return GeminiLLM(key, model)
        if provider == "nim":
            return nim.nim_llm(key, model, base_url=url, vision=modality == "vision")
        if provider == "local":
            return OpenAICompatLLM(provider="local", api_key=key, model=model, base_url=url, supports_vision=modality == "vision")
    if modality == "stt":
        if provider == "openai":
            return OpenAISTT(key, model, base_url=url)
        if provider == "local":
            return OpenAISTT(key, model, provider="local", base_url=url)
        if provider == "deepgram":
            return DeepgramSTT(key, model)
    if modality == "tts":
        if provider == "openai":
            return OpenAITTS(key, model, base_url=url)
        if provider == "elevenlabs":
            return ElevenLabsTTS(key, model)
        if provider == "local":
            return OpenAITTS(key, model, provider="local", base_url=url, default_voice="af_heart")
    if modality == "image":
        if provider == "openai":
            return OpenAIImage(key, model)
        if provider == "gemini":
            return GeminiImage(key, model)
        if provider == "fal":
            return FluxImage(key, model)
    if modality == "video":
        if provider == "kie":
            return KieVideo(key, model)
        if provider == "runway":
            return RunwayVideo(key, model)
    raise ProviderNotConfigured(provider, f"{provider} does not support {modality}.")
