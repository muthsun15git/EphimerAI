import pytest

from app.router.modality_router import ModalityRouter
from app.router.providers.anthropic_provider import AnthropicLLM, to_anthropic_messages
from app.router.providers.gemini import to_gemini_contents
from app.router.providers.media_gen import _first_url
from app.router.providers.openai_compat import OpenAICompatLLM, to_openai_messages
from app.router.types import (
    ImagePart,
    Message,
    ProviderNotConfigured,
    TextPart,
    ToolCall,
    ToolResult,
    ToolSpec,
    validate_tool_args,
)
from app.security.vault import Vault

CONVERSATION = [
    Message.user("What is this?", ImagePart(b"\x89PNG", "image/png")),
    Message("assistant", [TextPart("Checking."), ToolCall("call_1", "lookup", {"q": "x"})]),
    Message("user", [ToolResult("call_1", "lookup", "found it")]),
]


def test_anthropic_conversion_and_native_replay():
    out = to_anthropic_messages(CONVERSATION)
    assert [m["role"] for m in out] == ["user", "assistant", "user"]
    assert out[0]["content"][0]["type"] == "image" and out[0]["content"][1] == {"type": "text", "text": "What is this?"}
    assert out[1]["content"][1] == {"type": "tool_use", "id": "call_1", "name": "lookup", "input": {"q": "x"}}
    assert out[2]["content"][0]["type"] == "tool_result" and out[2]["content"][0]["tool_use_id"] == "call_1"

    native = [{"type": "thinking", "thinking": "", "signature": "sig"}, {"type": "text", "text": "hi"}]
    replay = to_anthropic_messages([Message("assistant", [TextPart("hi")], native={"anthropic": native})])
    assert replay == [{"role": "assistant", "content": native}]


def test_openai_conversion():
    out = to_openai_messages("sys", CONVERSATION)
    assert out[0] == {"role": "system", "content": "sys"}
    assert out[1]["content"][0]["image_url"]["url"].startswith("data:image/png;base64,")
    assert out[2]["tool_calls"][0]["function"] == {"name": "lookup", "arguments": '{"q": "x"}'}
    assert out[3] == {"role": "tool", "tool_call_id": "call_1", "content": "found it"}


def test_gemini_conversion_ignores_other_providers_native():
    msgs = [*CONVERSATION[:1], Message("assistant", CONVERSATION[1].parts, native={"anthropic": [{"x": 1}]}), CONVERSATION[2]]
    out = to_gemini_contents(msgs)
    assert [c["role"] for c in out] == ["user", "model", "user"]
    assert out[0]["parts"][0]["inlineData"]["mimeType"] == "image/png"
    assert out[1]["parts"][1]["functionCall"]["name"] == "lookup"
    assert out[2]["parts"][0]["functionResponse"] == {"id": "call_1", "name": "lookup", "response": {"result": "found it"}}


def test_validate_tool_args():
    spec = ToolSpec("send", "", {"type": "object", "properties": {"to": {"type": "string"}}, "required": ["to"], "additionalProperties": False})
    assert validate_tool_args(spec, ToolCall("1", "send", {"to": "a"})) is None
    assert "required" in validate_tool_args(spec, ToolCall("1", "send", {}))
    assert "not valid JSON" in validate_tool_args(spec, ToolCall("1", "send", {}, parse_error="bad"))


def test_kie_result_url_shapes():
    assert _first_url('{"resultUrls": ["https://a/v.mp4"]}') == "https://a/v.mp4"
    assert _first_url({"data": {"result_urls": ["https://b/v.mp4"]}}) == "https://b/v.mp4"
    assert _first_url("not json") is None


async def test_router_prefers_vault_over_env_and_falls_back(db, settings, user_id):
    settings.openai_api_key = "env-openai"
    settings.anthropic_api_key = ""
    vault = Vault(settings.vault_key)
    router = ModalityRouter(settings, vault, db.sessionmaker)

    # Default text provider is anthropic, but only OpenAI is configured -> falls back.
    text = await router.get(user_id, "text")
    assert isinstance(text, OpenAICompatLLM) and text.model == "gpt-5-mini"

    async with db.sessionmaker() as s:
        await vault.put(s, user_id, "provider", "anthropic", {"api_key": "vault-key"})
    text = await router.get(user_id, "text")
    assert isinstance(text, AnthropicLLM) and text.model == "claude-opus-5-5"
    assert (await router.config(user_id)).creds["anthropic"].source == "vault"

    await router.save_preferences(user_id, defaults={"text": "openai"}, models={"openai.text": "gpt-5"})
    text = await router.get(user_id, "text")
    assert isinstance(text, OpenAICompatLLM) and text.model == "gpt-5"

    with pytest.raises(ValueError):
        await router.save_preferences(user_id, defaults={"video": "openai"})
    with pytest.raises(ProviderNotConfigured):
        await router.get(user_id, "video")
    await router.aclose()
