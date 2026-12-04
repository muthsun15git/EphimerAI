import pytest
from fastapi.testclient import TestClient

from app import usage
from app.main import create_app
from app.router.pricing import cost_usd
from app.router.types import ChatDone, ChatResult, Message, ProviderError, TextDelta, ToolCall, Usage
from app.usage import MeteredLLM, UsageRecorder


class Fake:
    provider, model, supports_vision = "fake", "fake-1", True

    def __init__(self, calls=(), fail=False):
        self.tool_calls, self.fail = list(calls), fail

    async def stream_chat(self, **kwargs):
        yield TextDelta("secret answer")
        if self.fail:
            raise ProviderError("fake", "down")
        parts = [ToolCall("1", name, {}) for name in self.tool_calls]
        spent = Usage(100, 20, 0.01, cache_read_tokens=50)
        yield ChatDone(ChatResult(Message("assistant", parts), "tool_use" if parts else "end", spent, "fake", "fake-1"))


async def run(llm):
    return [e async for e in llm.stream_chat(system="s", messages=[])]


async def test_calls_are_recorded_and_grouped_by_request(db, user_id):
    recorder = UsageRecorder(db.sessionmaker)
    reader = MeteredLLM(Fake(["read_document"]), recorder, user_id, "text")
    plain = MeteredLLM(Fake(), recorder, user_id, "text")
    assert reader.supports_vision and reader.model == "fake-1"
    with usage.task("chat", "turn-a"):
        await run(reader)
        with usage.task("document_search"):  # a helper call made while answering belongs to that request
            await run(plain)
        await run(plain)
    with usage.task("chat", "turn-b"):
        await run(plain)
        with pytest.raises(ProviderError):
            await run(MeteredLLM(Fake(fail=True), recorder, user_id, "text"))
    await run(plain)
    await recorder.flush()

    report = await recorder.summary([user_id], days=1)
    assert report["totals"]["calls"] == 6 and report["totals"]["requests"] == 3
    assert report["totals"]["errors"] == 1 and report["totals"]["cost_usd"] == pytest.approx(0.05)
    kinds = {k["kind"]: k for k in report["by_kind"]}
    assert set(kinds) == {"chat: read_document", "chat: reply only", "other"}
    assert kinds["chat: read_document"]["calls"] == 3
    assert kinds["chat: read_document"]["cost_per_request_usd"] == pytest.approx(0.03)
    assert kinds["other"]["cached_share"] == 0.5
    assert (await recorder.summary(["someone-else"], days=1))["totals"]["calls"] == 0


async def test_an_interrupted_call_is_recorded(db, user_id):
    recorder = UsageRecorder(db.sessionmaker)
    stream = MeteredLLM(Fake(), recorder, user_id, "text").stream_chat(system="s", messages=[])
    await anext(stream)
    await stream.aclose()
    await recorder.flush()
    report = await recorder.summary([user_id], days=1)
    assert report["totals"]["calls"] == 1 and report["totals"]["cost_usd"] == 0


def test_cached_input_and_long_prompt_prices():
    assert cost_usd("claude-opus-5-5", 0, 0, cache_read_tokens=1_000_000) == pytest.approx(0.20)
    assert cost_usd("claude-sonnet-5-5", 0, 0, cache_read_tokens=1_000_000) == pytest.approx(0.10)
    assert cost_usd("claude-haiku-5-5", 100_000, 0) == pytest.approx(0.01)
    assert cost_usd("claude-haiku-5-5", 200_000, 0) == pytest.approx(0.10)


class Closable(Fake):
    async def aclose(self):
        pass


def test_a_typed_question_shows_up_in_the_usage_report(settings, monkeypatch):
    """Through the real router and chat loop: only the provider adapter is replaced."""
    settings.anthropic_api_key = "test-key"
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    monkeypatch.setattr("app.router.modality_router.build_adapter", lambda *a: Closable())
    with TestClient(create_app()) as client:
        assert client.get("/api/usage").status_code == 401
        client.post("/api/auth/login", json={"code": "letmein"})
        with client.websocket_connect("/ws/session") as ws:
            ws.send_json({"type": "settings", "tts": False})
            ws.send_json({"type": "text", "text": "a private question"})
            while ws.receive_json().get("type") != "assistant_done":
                pass
        client.portal.call(client.app.state.usage.flush)
        report = client.get("/api/usage").json()
    assert report["totals"]["requests"] == 1 and report["by_kind"][0]["kind"] == "chat: reply only"
    assert report["by_model"][0]["model"] == "fake-1"
    assert "private question" not in str(report) and "secret answer" not in str(report)
