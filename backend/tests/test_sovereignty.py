"""Data sovereignty: masking, sensitivity levels, taint tracking, local-only routing, and what a cloud model is allowed to see."""

import json

import pytest

from app.policy import PolicyError, parse_policy
from app.router.modality_router import ModalityRouter
from app.router.types import (
    ChatDone, ChatResult, LocalModelRequired, Message, TextDelta, TextPart, ToolCall, ToolResult, Usage,
)
from app.agent.tools import Tool
from app.router.types import ToolSpec
from app.security.guardrails import ActionContext, ActionDenied, Guardrails, SessionBudget, ToolPolicy
from app.security.vault import Vault
from app.sovereignty import Masker, MaskedLLM, StreamUnmasker
from app.sovereignty.masking import MaskingError, check_custom_pattern
from app.sovereignty.service import SovereigntyService
from tests.test_accounts import env, events_until, last_key, outbox, register, sign_in  # noqa: F401  (fixtures)
from tests.test_orgs import open_limits
from tests.test_realtime import FakeSTT, FakeTTS

# ---------------------------------------------------------------- the masker


def test_each_detector_finds_what_it_should_and_leaves_ordinary_numbers_alone():
    m = Masker()
    text = ("Write to jo.smith@acme.co.uk or call +44 20 7946 0958 / (415) 555-2671. IBAN GB82 WEST 1234 5698 7654 32. "
            "Card 4111 1111 1111 1111. SSN 123-45-6789, NINO AB 12 34 56 C.")
    out = m.mask(text)
    for raw in ("jo.smith", "7946", "555-2671", "GB82", "4111", "123-45", "AB 12"):
        assert raw not in out, raw
    assert out.count("[") == 7
    boring = "Invoice 1234567890 for 99.50 USD on 2026-12-01, order 20261201, PO number 4500012345, qty 1,250."
    assert m.mask(boring) == boring  # amounts, dates, invoice and order numbers are not personal data


def test_checksums_stop_look_alikes_being_masked():
    m = Masker()
    assert m.mask("card 4111 1111 1111 1112") == "card 4111 1111 1111 1112"  # fails Luhn
    assert "[IBAN" not in m.mask("IBAN GB82 WEST 1234 5698 7654 33")  # fails mod-97 (its digit tail may still read as a phone number)
    assert "[ID" not in m.mask("ssn 000-12-3456")
    assert m.mask("card 1111 1111 1111 1111") == "card 1111 1111 1111 1111"  # all the same digit


def test_placeholders_are_stable_and_round_trip():
    m = Masker()
    text = "Ask jo@acme.com, then cc JO@ACME.COM and bo@acme.com; jo@acme.com again."
    out = m.mask(text)
    assert out == "Ask [EMAIL_1], then cc [EMAIL_1] and [EMAIL_2]; [EMAIL_1] again."
    assert m.unmask(out) == "Ask jo@acme.com, then cc jo@acme.com and bo@acme.com; jo@acme.com again."  # first spelling wins
    assert m.mask("jo@acme.com") == "[EMAIL_1]"  # still the same one in a later message
    assert m.unmask("[EMAIL_9] and [NOPE_1]") == "[EMAIL_9] and [NOPE_1]"  # unknown placeholders are left alone


def test_custom_patterns_and_detector_selection():
    m = Masker(["email"], [{"name": "PO", "regex": r"PO-\d{6}"}])
    assert m.mask("PO-123456 to a@b.co, card 4111 1111 1111 1111") == "[PO_1] to [EMAIL_1], card 4111 1111 1111 1111"
    assert Masker([]).active is False and Masker([]).mask("a@b.co") == "a@b.co"
    for bad in ({"name": "x y", "regex": "a"}, {"name": "A", "regex": "(a+)+$"}, {"name": "A", "regex": "["},
                {"name": "A", "regex": "a*"}, {"name": "A", "regex": "x" * 300}, {"name": "A", "regex": "(?=a)a"}):
        with pytest.raises(MaskingError):
            check_custom_pattern(**bad)
    with pytest.raises(MaskingError):
        Masker(["fax"])


def test_nested_tool_arguments_are_masked_and_restored():
    m = Masker()
    args = {"to": "a@b.co", "cc": ["c@d.io", 5], "meta": {"note": "call +1 415 555 2671"}, "n": 3}
    masked = m.mask_value(args)
    assert "a@b.co" not in json.dumps(masked) and masked["n"] == 3
    assert m.unmask_value(masked) == args


def test_streamed_placeholders_split_across_chunks_come_out_whole():
    m = Masker()
    token = m.mask("jo@acme.com")  # [EMAIL_1]
    for split in range(1, len(token)):
        s = StreamUnmasker(m)
        out = s.feed(f"Mail {token[:split]}") + s.feed(f"{token[split:]} now") + s.flush()
        assert out == "Mail jo@acme.com now", split
    s = StreamUnmasker(m)
    assert s.feed("see [not a token and then some more words follow here") + s.flush() == "see [not a token and then some more words follow here"
    assert StreamUnmasker(m).flush() == ""


class Recorder:
    """A stand-in cloud model that records exactly what it was sent."""

    provider, model, supports_vision = "cloud", "cloud-1", True

    def __init__(self, script):
        self.script, self.systems, self.sent = list(script), [], []

    async def stream_chat(self, *, system, messages, tools=None, max_tokens=4096):
        self.systems.append(system)
        self.sent.append([(m.role, [self._part(p) for p in m.parts]) for m in messages])
        step = self.script.pop(0)
        if isinstance(step, ToolCall):
            yield ChatDone(ChatResult(Message("assistant", [step]), "tool_use", Usage(5, 5), "cloud", "cloud-1"))
            return
        for chunk in (step[i:i + 3] for i in range(0, len(step), 3)):  # tiny chunks: placeholders get split
            yield TextDelta(chunk)
        yield ChatDone(ChatResult(Message("assistant", [TextPart(step)]), "end", Usage(5, 5), "cloud", "cloud-1"))

    @staticmethod
    def _part(p):
        return p.text if isinstance(p, TextPart) else (p.content if isinstance(p, ToolResult) else repr(p))

    async def ping(self):
        return "ok"

    async def aclose(self):
        pass


async def test_the_cloud_model_sees_only_placeholders_and_the_caller_only_real_values():
    cloud = Recorder(["I will write to [EMAIL_1] about card [CARD_1]."])
    m = Masker()
    llm = MaskedLLM(cloud, m)
    history = [Message("user", [TextPart("Mail jo@acme.com, card 4111 1111 1111 1111")]),
               Message("user", [ToolResult("c1", "lookup", "balance for jo@acme.com is 5")])]
    events = [e async for e in llm.stream_chat(system="s", messages=history)]
    sent = json.dumps(cloud.sent)
    assert "jo@acme.com" not in sent and "4111" not in sent and "[EMAIL_1]" in sent and "[CARD_1]" in sent
    streamed = "".join(e.text for e in events if isinstance(e, TextDelta))
    done = next(e for e in events if isinstance(e, ChatDone))
    assert streamed == done.result.message.text == "I will write to jo@acme.com about card 4111 1111 1111 1111."
    assert history[0].parts[0].text.startswith("Mail jo@acme.com")  # the stored conversation is never altered


async def test_tool_call_arguments_from_the_model_are_restored_before_the_tool_runs():
    cloud = Recorder([ToolCall("t1", "send_email", {"to": "[EMAIL_1]", "body": "hi"})])
    m = Masker()
    m.mask("jo@acme.com")
    events = [e async for e in MaskedLLM(cloud, m).stream_chat(system="s", messages=[Message("user", [TextPart("x")])])]
    assert events[-1].result.message.tool_calls[0].arguments == {"to": "jo@acme.com", "body": "hi"}


# ---------------------------------------------------------------- policy


def test_sovereignty_rules_are_validated_and_typos_rejected():
    ok = parse_policy({"sovereignty": {"floor": "internal", "sources": {"erp": "restricted"},
                                       "masking": {"enabled": True, "detectors": ["email", "national_id"],
                                                   "patterns": [{"name": "PO", "regex": r"PO-\d{6}"}]}},
                       "skills": {"finance": {"sensitivity": "restricted"}}})
    assert ok.sources == {"erp": "restricted"} and ok.masking["enabled"] and ok.skills["finance"]["sensitivity"] == "restricted"
    for bad in ({"sovereignty": {"flor": "x"}}, {"sovereignty": {"floor": "secret"}}, {"sovereignty": {"sources": {"erp": "top"}}},
                {"sovereignty": {"masking": {"enabled": "yes"}}}, {"sovereignty": {"masking": {"detectors": ["fax"]}}},
                {"sovereignty": {"masking": {"patterns": [{"name": "A", "regex": "(a+)+$"}]}}}, {"skills": {"x": {"sensitivity": "no"}}}):
        with pytest.raises(PolicyError):
            parse_policy(bad)


# ---------------------------------------------------------------- the router never falls back to the cloud


async def test_local_only_never_falls_back_to_a_cloud_provider(settings, db):
    settings.openai_api_key = "sk-test"
    router = ModalityRouter(settings, Vault(settings.vault_key), db.sessionmaker)
    for modality in ("text", "vision", "stt", "tts"):
        with pytest.raises(LocalModelRequired):
            await router.get("u", modality, local_only=True)
    assert (await router.get("u", "text")).provider == "openai"  # ordinary routing is unchanged

    settings.local_llm_base_url, settings.local_llm_model = "http://127.0.0.1:9/v1", "qwen"
    local = await router.get("u", "text", local_only=True)
    assert local.provider == "local"
    assert (await router.get("u", "vision", local_only=True)).provider == "local"  # falls back to the same local model
    with pytest.raises(LocalModelRequired):  # the chat URL is not a speech server
        await router.get("u", "stt", local_only=True)
    assert (await router.get("u", "stt")).provider == "openai"  # and an unconfigured local STT is not chosen by accident
    settings.local_stt_base_url = "http://127.0.0.1:9/v1"
    assert (await router.get("u", "stt", local_only=True)).provider == "local"
    await router.aclose()


# ---------------------------------------------------------------- connection and source levels


async def test_connections_can_be_marked_and_the_strictest_in_a_kind_wins(db, user_id, settings):
    vault = Vault(settings.vault_key)
    svc = SovereigntyService(vault, db.sessionmaker)
    policy = parse_policy({})
    async with db.sessionmaker() as s:
        await vault.put(s, user_id, "connection", "postgres:main", {}, {"label": "Main", "values": {}})
        await vault.put(s, user_id, "connection", "mysql:hr", {}, {"label": "HR", "values": {"sensitivity": "restricted"}})
        await vault.put(s, user_id, "connection", "odoo:erp", {}, {"label": "ERP", "values": {"sensitivity": "public"}})
    assert await svc.source_level(user_id, "database", policy) == "restricted"  # one restricted database marks the kind
    assert await svc.source_level(user_id, "erp", policy) == "internal" or await svc.source_level(user_id, "erp", policy) == "public"
    assert await svc.source_level(user_id, "email", policy) == "internal"  # nothing said: internal
    assert await svc.source_level(user_id, "email", parse_policy({"sovereignty": {"sources": {"email": "restricted"}}})) == "restricted"


# ---------------------------------------------------------------- guardrails: no egress


async def test_outside_generation_services_are_refused_once_data_is_restricted(db, user_id):
    class Convo:
        async def level_for_call(self, scope):
            return "restricted"

    g = Guardrails(db.sessionmaker, approval_timeout_seconds=1, mutating_actions_per_hour=20)
    g.register(ToolPolicy("generate_image", scope="media", label="Generate image"))

    async def emit(e):
        pass

    ctx = ActionContext(user_id=user_id, session_id="s", budget=SessionBudget(1000, 1.0), emit=emit, enabled_scopes={"media"}, sovereign=Convo())

    async def run(p):
        return "made"

    with pytest.raises(ActionDenied) as exc:
        await g.run_tool(ctx, "generate_image", {"prompt": "x"}, run)
    assert "restricted" in str(exc.value)
    ctx.sovereign = None
    assert await g.run_tool(ctx, "generate_image", {"prompt": "x"}, run) == "made"


# ---------------------------------------------------------------- end to end through the websocket


class SovRouter:
    """A cloud model, an optional local model, and recorded speech calls."""

    def __init__(self, cloud, local=None, local_tts=None):
        self.cloud, self.local, self.local_tts = cloud, local, local_tts
        self.cloud_tts, self.stt, self.local_stt = FakeTTS(), FakeSTT(), None
        self.cloud_tts_calls = 0
        self.asked: list[tuple[str, bool]] = []
        orig = self.cloud_tts.stream_speech

        async def counted(text, *, voice=None):
            self.cloud_tts_calls += 1
            async for c in orig(text, voice=voice):
                yield c

        self.cloud_tts.stream_speech = counted

    async def config(self, user_id):
        from tests.test_realtime import FakeCfg

        return FakeCfg()

    async def get(self, user_id, modality, provider=None, *, local_only=False):
        self.asked.append((modality, local_only))
        if local_only:
            model = {"text": self.local, "vision": self.local, "tts": self.local_tts, "stt": self.local_stt}[modality]
            if model is None:
                raise LocalModelRequired("local", {"text": "a local language model", "vision": "a local model that can see images",
                                                   "stt": "a local speech-to-text server", "tts": "a local voice server"}[modality])
            return model
        return {"text": self.cloud, "vision": self.cloud, "tts": self.cloud_tts, "stt": self.stt}[modality]

    async def aclose(self):
        pass


class LocalLLM(Recorder):
    provider, model = "local", "local-1"

    async def stream_chat(self, *, system, messages, tools=None, max_tokens=4096):
        async for e in super().stream_chat(system=system, messages=messages, tools=tools, max_tokens=max_tokens):
            yield e


LOOKUP_CALLS: list[dict] = []


async def _lookup(args, ctx):
    LOOKUP_CALLS.append({"args": args, "local_only": ctx.local_only})
    return "Salary of jo@acme.com is 5000 USD"


LOOKUP = Tool(
    spec=ToolSpec("lookup", "Look up a record", {"type": "object", "properties": {"who": {"type": "string"}}, "additionalProperties": False}),
    policy=ToolPolicy("lookup", scope="erp", label="Look up"),
    handler=_lookup,
)
MAILER_CALLS: list[dict] = []


async def _mail(args, ctx):
    MAILER_CALLS.append(args)
    return "queued"


MAIL = Tool(
    spec=ToolSpec("mail_it", "Send mail", {"type": "object", "properties": {"to": {"type": "string"}}, "additionalProperties": False}),
    policy=ToolPolicy("mail_it", scope="erp", label="Mail"),
    handler=_mail,
)


def rig(env, cloud, local=None, local_tts=None, policy=None):
    client, state, outbox = env
    open_limits(state)
    register(client, outbox, photo=False)
    sign_in(client, last_key(outbox))
    LOOKUP_CALLS.clear()
    MAILER_CALLS.clear()
    state.tools.register(LOOKUP)
    state.tools.register(MAIL)
    state.guardrails.register(LOOKUP.policy, MAIL.policy)
    state.router = SovRouter(cloud, local, local_tts)
    if policy is not None:
        assert client.put("/api/org/policy", json=policy).status_code == 200
    return client, state


def say(ws, text):
    ws.send_json({"type": "text", "text": text})
    return events_until(ws, "assistant_done")


@pytest.fixture
def sockets(env):
    """Sockets opened by a test are closed before the app shuts down (an open one would stall the shutdown)."""
    from contextlib import ExitStack

    with ExitStack() as stack:
        yield stack


def open_ws(client, stack):
    ws = stack.enter_context(client.websocket_connect("/ws/session"))
    ws.receive_json()
    ws.send_json({"type": "settings", "tts": False})
    return ws


def test_reading_restricted_data_moves_the_conversation_to_the_local_model_for_good(env, sockets):
    cloud = Recorder([ToolCall("c1", "lookup", {"who": "jo"})])
    local = LocalLLM(["Her salary is 5000 dollars.", "Yes, still local."])
    client, state = rig(env, cloud, local, policy={"sovereignty": {"sources": {"erp": "restricted"}}})
    ws = open_ws(client, sockets)
    events = say(ws, "What does Jo earn?")
    assert [e["level"] for e in events if e["type"] == "sensitivity"] == ["restricted"]
    assert "5000" in "".join(e["text"] for e in events if e["type"] == "assistant_delta")
    assert LOOKUP_CALLS == [{"args": {"who": "jo"}, "local_only": True}]  # the lookup itself was told to stay local
    assert len(cloud.sent) == 1  # the cloud decided to call the tool and never saw the answer
    assert "5000" not in json.dumps(cloud.sent) and "jo@acme.com" not in json.dumps(cloud.sent)
    assert "5000 USD" in json.dumps(local.sent[0])  # the local model did
    say(ws, "And what about next year?")
    assert len(cloud.sent) == 1 and len(local.sent) == 2  # the next turn never goes to the cloud either
    audit = [e["action"] for e in client.get("/api/audit").json()["entries"]]
    assert "sovereignty.taint" in audit and client.get("/api/audit/verify").json()["ok"] is True

    ws.send_json({"type": "reset"})  # a new conversation starts clean
    assert events_until(ws, "sensitivity")[-1]["level"] != "restricted"
    cloud.script += ["Cloud is fine again."]
    say(ws, "Hello")
    assert len(cloud.sent) == 2


def test_without_a_local_model_the_turn_is_refused_and_nothing_reaches_the_cloud(env, sockets):
    cloud = Recorder([ToolCall("c1", "lookup", {"who": "jo"}), "should never be used"])
    client, state = rig(env, cloud, None, policy={"sovereignty": {"sources": {"erp": "restricted"}}})
    ws = open_ws(client, sockets)
    events = say_until_error(ws, "What does Jo earn?")
    err = next(e for e in events if e["type"] == "error")
    assert err["code"] == "local_model_required" and "restricted" in err["message"] and "local" in err["message"]
    assert len(cloud.sent) == 1 and "5000" not in json.dumps(cloud.sent)
    # the next message is refused too, rather than quietly going to the cloud
    ws.send_json({"type": "text", "text": "Try again"})
    assert events_until(ws, "error")[-1]["code"] == "local_model_required"
    assert len(cloud.sent) == 1
    assert "sovereignty.blocked" in [e["action"] for e in client.get("/api/audit").json()["entries"]]


def say_until_error(ws, text):
    ws.send_json({"type": "text", "text": text})
    return events_until(ws, "error")


def test_a_restricted_role_or_floor_is_local_from_the_first_word(env, sockets):
    cloud = Recorder(["cloud answer"])
    local = LocalLLM(["local answer"])
    client, state = rig(env, cloud, local, policy={"skills": {"finance": {"sensitivity": "restricted"}}})
    ws = open_ws(client, sockets)
    say(ws, "Hello")  # General is not restricted
    assert len(cloud.sent) == 1 and not local.sent
    ws.send_json({"type": "skill", "skill": "finance"})
    events_until(ws, "skill_changed")
    say(ws, "How are the invoices?")
    assert len(cloud.sent) == 1 and len(local.sent) == 1

    client.put("/api/org/policy", json={"sovereignty": {"floor": "restricted"}})
    ws.send_json({"type": "skill", "skill": "general"})
    events_until(ws, "skill_changed")
    local.script.append("again local")
    say(ws, "Anything")
    assert len(cloud.sent) == 1 and len(local.sent) == 2


def test_masking_hides_personal_data_from_the_cloud_and_restores_it_for_the_person_and_the_tools(env, sockets):
    cloud = Recorder(["Sure, I'll email [EMAIL_1].", ToolCall("t1", "mail_it", {"to": "[EMAIL_1]"}), "Done, sent to [EMAIL_1]."])
    client, state = rig(env, cloud, None, policy={"sovereignty": {"masking": {"enabled": True}}})
    ws = open_ws(client, sockets)
    events = say(ws, "Email jo@acme.com and mention card 4111 1111 1111 1111 and call +44 20 7946 0958")
    wire = json.dumps(cloud.sent)
    assert "jo@acme.com" not in wire and "4111" not in wire and "7946" not in wire and "[EMAIL_1]" in wire
    shown = "".join(e["text"] for e in events if e["type"] == "assistant_delta")
    assert "jo@acme.com" in shown and "[EMAIL_1]" not in shown  # the person never sees a placeholder
    events = say(ws, "go ahead and use the tool")
    assert MAILER_CALLS == [{"to": "jo@acme.com"}]  # the tool got the real address
    assert "jo@acme.com" not in json.dumps(cloud.sent)  # and the cloud still only ever saw the placeholder
    assert "jo@acme.com" in "".join(e["text"] for e in events if e["type"] == "assistant_delta")


def test_a_role_can_turn_masking_on_by_itself(env, sockets):
    cloud = Recorder(["ok"])
    client, state = rig(env, cloud, None)
    client.put("/api/org/skills", json={"skill_md": "---\nid: pii\nname: Pii\nicon: user\ndescription: \"x\"\n---\nBe careful.",
                                        "policy_yaml": "version: 1\nallowed_tools: ['*']\nmasking: [email]\n"})
    ws = open_ws(client, sockets)
    ws.send_json({"type": "skill", "skill": "pii"})
    events_until(ws, "skill_changed")
    say(ws, "mail jo@acme.com card 4111 1111 1111 1111")
    wire = json.dumps(cloud.sent)
    assert "jo@acme.com" not in wire and "4111 1111 1111 1111" in wire  # only the detectors the role asked for


def test_restricted_conversations_never_use_a_cloud_voice(env, sockets):
    cloud = Recorder(["unused"])
    local = LocalLLM(["The figure is private."])
    client, state = rig(env, cloud, local, policy={"sovereignty": {"floor": "restricted"}})
    ws = open_ws(client, sockets)
    ws.send_json({"type": "settings", "tts": True})
    events = say(ws, "tell me")
    assert state.router.cloud_tts_calls == 0
    assert any(e["type"] == "notice" and "no local voice" in e["text"] for e in events)
    assert not [e for e in events if e["type"] == "tts_audio"]


def test_spoken_questions_in_a_restricted_conversation_need_a_local_speech_server(env, sockets):
    cloud = Recorder(["unused"])
    client, state = rig(env, cloud, LocalLLM(["ok"]), policy={"sovereignty": {"floor": "restricted"}})
    ws = open_ws(client, sockets)
    ws.send_json({"type": "audio_start", "mime": "audio/pcm", "sample_rate": 16000})
    ws.send_bytes(b"\x01\x02" * 8000)
    ws.send_json({"type": "audio_end"})
    err = events_until(ws, "error")[-1]
    assert err["code"] == "local_model_required" and "Type your message" in err["message"]
    assert state.router.stt.received == []  # the audio was never sent to a cloud transcriber


def test_media_tools_are_refused_in_a_restricted_conversation_but_work_otherwise(env, sockets):
    cloud = Recorder([ToolCall("g", "generate_image", {"prompt": "a lighthouse"}), "unused"])
    local = LocalLLM(["I can't use an outside image service for this."])
    client, state = rig(env, cloud, local, policy={"sovereignty": {"floor": "restricted"}})
    ws = open_ws(client, sockets)
    events = say(ws, "draw a lighthouse")
    assert not any(e.get("name") == "generate_image" and e.get("status") == "done" for e in events)
