import array
import asyncio
import base64

import pytest
from fastapi.testclient import TestClient

from app.agent.tools import Tool
from app.agent.voice import SentenceChunker, pcm16_stats, speakable
from app.main import create_app
from app.router.types import (
    ChatDone,
    ChatResult,
    ImagePart,
    Message,
    TextDelta,
    TextPart,
    ToolCall,
    ToolSpec,
    Transcript,
    Usage,
)
from app.security.guardrails import ToolPolicy


# ---------------------------------------------------------------- fakes


class FakeLLM:
    provider, model, supports_vision = "fake", "fake-1", True

    def __init__(self, script, delay=0.0):
        self.script = list(script)  # each item: str (reply) or ToolCall
        self.delay = delay
        self.calls: list[list[Message]] = []

    async def stream_chat(self, *, system, messages, tools=None, max_tokens=4096):
        self.calls.append(list(messages))
        step = self.script.pop(0)
        if isinstance(step, ToolCall):
            msg = Message("assistant", [step])
            yield ChatDone(ChatResult(msg, "tool_use", Usage(10, 5), "fake", "fake-1"))
            return
        for word in step.split(" "):
            if self.delay:
                await asyncio.sleep(self.delay)
            yield TextDelta(word + " ")
        msg = Message("assistant", [TextPart(step + " ")])
        yield ChatDone(ChatResult(msg, "end", Usage(10, 5, 0.001), "fake", "fake-1"))

    async def ping(self):
        return "ok"

    async def aclose(self):
        pass


class FakeTTS:
    provider, model = "fake", "tts"

    async def stream_speech(self, text, *, voice=None):
        yield b"\x01\x00" * 100
        yield b"\x02"  # odd-length chunk: pipeline must keep frames aligned
        yield b"\x00" * 99

    async def aclose(self):
        pass


class FakeSTT:
    provider, model = "fake", "stt"

    def __init__(self):
        self.received = []

    async def transcribe(self, audio, mime_type, *, language=None, prompt=None):
        self.received.append((len(audio), mime_type))
        return Transcript("what is this")

    async def aclose(self):
        pass


class FakeCfg:
    def configured(self, provider):
        return provider == "openai"


class FakeRouter:
    def __init__(self, llm):
        self.llm, self.tts, self.stt = llm, FakeTTS(), FakeSTT()
        self.requested: list[str] = []

    async def config(self, user_id):
        return FakeCfg()

    async def get(self, user_id, modality, provider=None):
        self.requested.append(modality)
        return {"text": self.llm, "vision": self.llm, "tts": self.tts, "stt": self.stt}[modality]

    async def aclose(self):
        pass


NOTE_TOOL_CALLS: list[dict] = []


async def _send_note(args, ctx):
    NOTE_TOOL_CALLS.append(args)
    return f"Sent note: {args['text']}"


NOTE_TOOL = Tool(
    spec=ToolSpec("send_note", "Send a note", {
        "type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"], "additionalProperties": False,
    }),
    policy=ToolPolicy("send_note", scope="notes", mutating=True, label="Send note"),
    handler=_send_note,
    summarize=lambda a: f"Note: {a.get('text')}",
)


@pytest.fixture
def harness(settings, monkeypatch):
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    NOTE_TOOL_CALLS.clear()

    def make(script, delay=0.0):
        client = TestClient(create_app())
        client.__enter__()
        state = client.app.state
        state.router = FakeRouter(FakeLLM(script, delay))
        state.tools.register(NOTE_TOOL)
        state.guardrails.register(NOTE_TOOL.policy)
        client.post("/api/auth/login", json={"code": "letmein"})
        return client, state

    clients = []

    def factory(script, delay=0.0):
        client, state = make(script, delay)
        clients.append(client)
        return client, state

    yield factory
    for c in clients:
        c.__exit__(None, None, None)


def collect(ws, until: str, limit: int = 200):
    events, audio = [], 0
    for _ in range(limit):
        msg = ws.receive()
        if msg.get("bytes") is not None:
            assert len(msg["bytes"]) % 2 == 0, "TTS frames must be 16-bit aligned"
            audio += len(msg["bytes"])
            continue
        import json

        event = json.loads(msg["text"])
        events.append(event)
        if event["type"] == until:
            return events, audio
    raise AssertionError(f"never saw {until}: {[e['type'] for e in events]}")


def types(events):
    return [e["type"] for e in events]


# ---------------------------------------------------------------- tests


def test_chunker_and_speakable():
    chunker = SentenceChunker()
    out = chunker.feed("Hello there, friend. This is a **longer** second sentence that keeps going. And")
    assert out == ["Hello there, friend.", "This is a longer second sentence that keeps going."]
    assert chunker.flush() == "And"
    # Very short first sentences merge with the next so TTS doesn't speak fragments.
    assert SentenceChunker().feed("Hi. Sure thing, here it is. ") == ["Hi. Sure thing, here it is."]
    assert speakable("See [docs](https://x.y) at https://a.b now") == "See docs at now"


def test_pcm16_stats():
    # 0.5 s at 16 kHz alternating +-16384 (half scale): peak 0.5, rms 0.5.
    pcm = array.array("h", [16384, -16384] * 4000).tobytes()
    assert pcm16_stats(pcm, 16_000) == "0.50 s, peak 0.500, rms 0.5000"
    assert pcm16_stats(b"", 16_000) == "0.00 s (empty)"


def test_text_turn_streams_text_and_audio(harness):
    client, _ = harness(["Hello there. Nice to meet you."])
    with client.websocket_connect("/ws/session") as ws:
        ready = ws.receive_json()
        # Only tools whose provider is configured are offered (fake config: OpenAI only).
        assert ready["type"] == "ready"
        assert "generate_image" in ready["tools"] and "generate_video" not in ready["tools"]
        ws.send_json({"type": "text", "text": "hi"})
        events, audio = collect(ws, "assistant_done")
    t = types(events)
    assert t.index("transcript") < t.index("assistant_delta") < t.index("assistant_done")
    assert "tts_start" in t and "tts_end" in t and audio > 0
    done = events[-1]
    assert done["text"].strip() == "Hello there. Nice to meet you."
    assert done["budget"]["tokens_used"] == 15


def test_help_tool_shows_card_and_reflects_setup(harness):
    call = ToolCall("c1", "get_help", {"topic": "email"})
    client, state = harness([call, "Email isn't connected yet; you can connect Gmail in Settings."])
    with client.websocket_connect("/ws/session") as ws:
        assert "get_help" in ws.receive_json()["tools"]  # always offered
        ws.send_json({"type": "text", "text": "what can you do with my email?"})
        events, _ = collect(ws, "assistant_done")
    help_event = next(e for e in events if e["type"] == "help")
    assert help_event["topic"] == "email" and help_event["articles"][0]["id"] == "email"
    assert help_event["articles"][0]["status"] == "setup"  # fake config: OpenAI only, no accounts
    assert "tool_result" not in types(events)  # the help card replaces the raw data card
    tool_result = state.router.llm.calls[1][-1].parts[0]
    assert "not set up yet" in tool_result.content and "Things to try" in tool_result.content


def test_help_api(harness, settings):
    client, _ = harness([])
    body = client.get("/api/help").json()
    assert {a["id"]: a["status"] for a in body["articles"]}["images"] == "ready"
    assert "What am I looking at?" in body["suggestions"]
    assert [a["id"] for a in client.get("/api/help", params={"q": "tweet"}).json()["articles"]] == ["social"]
    client.post("/api/auth/logout")
    assert client.get("/api/help").status_code == 401


def test_mutating_tool_waits_for_approval(harness):
    call = ToolCall("c1", "send_note", {"text": "buy milk"})
    client, state = harness([call, "Done, the note is sent."])
    state.tools.get("send_note").available = lambda cfg: True
    with client.websocket_connect("/ws/session") as ws:
        ws.receive_json()
        ws.send_json({"type": "text", "text": "send a note to buy milk"})
        events, _ = collect(ws, "approval_required")
        approval = events[-1]
        assert approval["label"] == "Send note" and approval["params"] == {"text": "buy milk"}
        assert NOTE_TOOL_CALLS == []
        ws.send_json({"type": "approval_response", "approval_id": approval["approval_id"], "approved": True,
                      "params": {"text": "buy oat milk"}})
        events, _ = collect(ws, "assistant_done")
    assert NOTE_TOOL_CALLS == [{"text": "buy oat milk"}]
    statuses = [e["status"] for e in events if e["type"] == "tool_status"]
    assert statuses[-1] == "done"
    # The model saw the tool result on its second call.
    second_call = state.router.llm.calls[1]
    assert "Sent note: buy oat milk" in str(second_call[-1].parts)


def test_rejected_tool_returns_error_to_model(harness):
    call = ToolCall("c1", "send_note", {"text": "x"})
    client, state = harness([call, "Okay, I won't send it."])
    state.tools.get("send_note").available = lambda cfg: True
    with client.websocket_connect("/ws/session") as ws:
        ws.receive_json()
        ws.send_json({"type": "text", "text": "send it"})
        approval = collect(ws, "approval_required")[0][-1]
        ws.send_json({"type": "approval_response", "approval_id": approval["approval_id"], "approved": False})
        events, _ = collect(ws, "assistant_done")
    assert NOTE_TOOL_CALLS == []
    assert [e["status"] for e in events if e["type"] == "tool_status"][-1] == "denied"
    result_part = state.router.llm.calls[1][-1].parts[0]
    assert result_part.is_error and "rejected" in result_part.content


def test_voice_turn_with_snapshot_uses_vision(harness):
    client, state = harness(["It's a test image."])
    frame = base64.b64encode(b"\xff\xd8fake-jpeg").decode()
    with client.websocket_connect("/ws/session") as ws:
        ws.receive_json()
        ws.send_json({"type": "frame", "data": frame, "mime": "image/jpeg", "source": "snapshot"})
        assert ws.receive_json()["type"] == "frame_ack"
        ws.send_json({"type": "audio_start", "mime": "audio/pcm", "sample_rate": 16000})
        speech = array.array("h", [3000, -3000] * 1600).tobytes()  # 0.2 s of non-silent audio
        ws.send_bytes(speech)
        ws.send_bytes(speech)
        ws.send_json({"type": "audio_end"})
        events, _ = collect(ws, "assistant_done")
    transcript = next(e for e in events if e["type"] == "transcript")
    assert transcript["text"] == "what is this"
    assert state.router.stt.received[0][1] == "audio/wav"
    assert "vision" in state.router.requested
    sent = state.router.llm.calls[0][-1]
    assert isinstance(sent.parts[0], ImagePart) and sent.parts[1].text == "what is this"


def test_interrupt_cancels_turn_and_next_turn_works(harness):
    client, state = harness(["one two three four five six seven eight nine ten " * 3, "Second answer."], delay=0.05)
    with client.websocket_connect("/ws/session") as ws:
        ws.receive_json()
        ws.send_json({"type": "text", "text": "talk a lot"})
        collect(ws, "assistant_delta")
        ws.send_json({"type": "interrupt"})
        events, _ = collect(ws, "turn_cancelled")
        ws.send_json({"type": "text", "text": "again"})
        events, _ = collect(ws, "assistant_done")
    assert events[-1]["text"].strip() == "Second answer."
    second = state.router.llm.calls[1]
    # The interrupted partial reply stays in history, marked as cut off.
    assert second[1].role == "assistant" and second[1].text.endswith("…")


def test_silent_mic_reports_clear_error_without_calling_stt(harness):
    client, state = harness(["unused"])
    with client.websocket_connect("/ws/session") as ws:
        ws.receive_json()
        ws.send_json({"type": "audio_start", "mime": "audio/pcm", "sample_rate": 16000})
        ws.send_bytes(b"\x00\x00" * 16000)
        ws.send_json({"type": "audio_end"})
        events, _ = collect(ws, "error")
    assert events[-1]["code"] == "mic_silent"
    assert not state.router.stt.received


def test_tiny_clip_is_ignored_without_calling_stt(harness):
    client, state = harness(["unused"])
    with client.websocket_connect("/ws/session") as ws:
        ws.receive_json()
        ws.send_json({"type": "audio_start", "mime": "audio/pcm", "sample_rate": 16000})
        ws.send_bytes(array.array("h", [3000, -3000] * 300).tobytes())  # ~0.04 s
        ws.send_json({"type": "audio_end"})
        events = []
        while not (events and events[-1].get("type") == "status" and events[-1].get("state") == "idle"):
            events.append(ws.receive_json())
    assert not state.router.stt.received


def test_odd_byte_count_audio_is_trimmed_before_stt(harness):
    client, state = harness(["ok"])
    with client.websocket_connect("/ws/session") as ws:
        ws.receive_json()
        ws.send_json({"type": "audio_start", "mime": "audio/pcm", "sample_rate": 16000})
        ws.send_bytes(array.array("h", [3000, -3000] * 3200).tobytes() + b"\x01")
        ws.send_json({"type": "audio_end"})
        collect(ws, "assistant_done")
    # 12800 PCM bytes + the 44-byte WAV header; the stray odd byte is gone
    assert state.router.stt.received[0][0] == 12800 + 44


def test_stt_filename_extension_does_not_depend_on_os_mime_database():
    from app.router.providers.speech import _filename

    assert _filename("audio/wav") == "audio.wav"
    assert _filename("audio/webm;codecs=opus") == "audio.webm"
    assert _filename("audio/mp4") == "audio.m4a"


def test_search_documents_tool_returns_numbered_passages_and_a_sources_card(harness, tmp_path):
    from app.docs.service import DocumentService
    from tests.test_docs import FakeEmbedder, FakeLLM as DocsLLM, FakeRouter as DocsRouter, make_docx

    call = ToolCall("c1", "search_documents", {"query": "meal allowance"})
    client, state = harness([call, "According to the travel policy, it's 60 dollars a day."])

    async def embedder(_uid):
        return FakeEmbedder()

    state.docs = DocumentService(state.db.sessionmaker, DocsRouter(DocsLLM()), tmp_path / "docs", embedder_factory=embedder)
    uid = client.get("/api/auth/me").json()["user_id"]
    client.portal.call(state.docs.add, uid, "travel-policy.docx", make_docx())
    client.portal.call(state.docs.wait_idle)

    with client.websocket_connect("/ws/session") as ws:
        assert "search_documents" in ws.receive_json()["tools"]  # offered once the user has indexed documents
        ws.send_json({"type": "text", "text": "what's the meal allowance?"})
        events, _ = collect(ws, "assistant_done")
    cite = next(e for e in events if e["type"] == "citations")
    assert cite["sources"][0]["title"] == "travel-policy.docx" and cite["sources"][0]["n"] == 1
    assert "tool_result" not in types(events)  # the Sources card replaces the raw passages
    result = state.router.llm.calls[1][-1].parts[0].content
    assert result.startswith("[1] travel-policy.docx") and "60 dollars" in result


def test_search_documents_tool_is_hidden_without_documents(harness):
    client, _ = harness([])
    with client.websocket_connect("/ws/session") as ws:
        assert "search_documents" not in ws.receive_json()["tools"]


# ---------------------------------------------------------------- cloud storage tools


def _signed_in_drive(client, state, *, allow_write):
    from tests.fake_cloud import FakeCloud
    from tests.test_cloud import GOOGLE, connect

    fake = FakeCloud()
    state.cloud._transport = fake.transport()
    state.docs._contextual = False
    fake.g_folder("Finance")
    connect(client, "google_drive", {**GOOGLE, "allow_write": allow_write})
    client.portal.call(state.cloud.wait_idle)
    return fake


def test_write_cloud_file_needs_approval_and_honours_the_users_edits(harness):
    call = ToolCall("c1", "write_cloud_file", {"path": "Reports/q3.md", "content": "# Q3\n\ndraft numbers"})
    client, state = harness([call, "Saved it to your Drive."])
    fake = _signed_in_drive(client, state, allow_write=True)
    with client.websocket_connect("/ws/session") as ws:
        tools = ws.receive_json()["tools"]
        assert "write_cloud_file" in tools and "list_cloud_files" in tools
        ws.send_json({"type": "text", "text": "save a Q3 summary to Drive"})
        events, _ = collect(ws, "approval_required")
        approval = events[-1]
        assert approval["label"] == "Save file to cloud storage" and approval["params"]["path"] == "Reports/q3.md"
        assert not [v for v in fake.g.values() if v["name"] == "q3.md"]  # nothing written yet
        ws.send_json({"type": "approval_response", "approval_id": approval["approval_id"], "approved": True,
                      "params": {**approval["params"], "content": "# Q3\n\nfinal numbers"}})
        collect(ws, "assistant_done")
    assert next(v for v in fake.g.values() if v["name"] == "q3.md")["data"] == b"# Q3\n\nfinal numbers"
    assert "Saved 'Reports/q3.md'" in str(state.router.llm.calls[1][-1].parts)


def test_rejected_cloud_write_changes_nothing(harness):
    call = ToolCall("c1", "write_cloud_file", {"path": "x.md", "content": "nope"})
    client, state = harness([call, "Okay, I won't save it."])
    fake = _signed_in_drive(client, state, allow_write=True)
    with client.websocket_connect("/ws/session") as ws:
        ws.receive_json()
        ws.send_json({"type": "text", "text": "save x"})
        events, _ = collect(ws, "approval_required")
        ws.send_json({"type": "approval_response", "approval_id": events[-1]["approval_id"], "approved": False})
        collect(ws, "assistant_done")
    assert not [v for v in fake.g.values() if v["name"] == "x.md"]
    assert not [r for r in fake.requests if "upload" in str(r.url)]


def test_overwrite_conflict_is_explained_to_the_model_not_raised(harness):
    first = ToolCall("c1", "write_cloud_file", {"path": "notes.md", "content": "v1"})
    second = ToolCall("c2", "write_cloud_file", {"path": "notes.md", "content": "v2"})
    client, state = harness([first, second, "That file already exists; should I replace it?"])
    fake = _signed_in_drive(client, state, allow_write=True)
    with client.websocket_connect("/ws/session") as ws:
        ws.receive_json()
        ws.send_json({"type": "text", "text": "save notes twice"})
        for _ in range(2):
            events, _ = collect(ws, "approval_required")
            ws.send_json({"type": "approval_response", "approval_id": events[-1]["approval_id"], "approved": True})
        collect(ws, "assistant_done")
    assert next(v for v in fake.g.values() if v["name"] == "notes.md")["data"] == b"v1"  # second write did NOT replace it
    assert "already exists" in str(state.router.llm.calls[2][-1].parts)


def test_read_only_connection_offers_browsing_but_not_writing(harness):
    call = ToolCall("c1", "list_cloud_files", {"folder": "Finance"})
    client, state = harness([call, "There is one file."])
    fake = _signed_in_drive(client, state, allow_write=False)
    fin = next(k for k, v in fake.g.items() if v["name"] == "Finance")
    fake.g_file("budget.csv", "a,b\n1,2", fin)
    with client.websocket_connect("/ws/session") as ws:
        tools = ws.receive_json()["tools"]
        assert "list_cloud_files" in tools and "write_cloud_file" not in tools
        ws.send_json({"type": "text", "text": "what's in Finance?"})
        collect(ws, "assistant_done")
    assert "budget.csv" in str(state.router.llm.calls[1][-1].parts)


# ---------------------------------------------------------------- database tools


def _shop(client, tmp_path, *, read_only=True):
    import sqlite3

    path = tmp_path / "shop.db"
    con = sqlite3.connect(path)
    con.executescript("CREATE TABLE orders (id INTEGER PRIMARY KEY, status TEXT, total REAL);")
    con.executemany("INSERT INTO orders VALUES (?,?,?)", [(1, "open", 10.0), (2, "open", 32.5), (3, "paid", 99.0)])
    con.commit()
    con.close()
    client.put("/api/connections/sqlite", json={"values": {"label": "Shop", "path": str(path), "read_only": read_only}})
    return path


def test_run_sql_shows_a_table_card_and_feeds_the_model_the_rows(harness, tmp_path):
    describe = ToolCall("c1", "describe_database", {})
    query = ToolCall("c2", "run_sql", {"sql": "SELECT status, SUM(total) AS revenue FROM orders GROUP BY status ORDER BY status"})
    client, state = harness([describe, query, "Open orders total 42.5 and paid orders 99."])
    _shop(client, tmp_path)
    with client.websocket_connect("/ws/session") as ws:
        tools = ws.receive_json()["tools"]
        assert {"describe_database", "run_sql"} <= set(tools) and "write_sql" not in tools
        ws.send_json({"type": "text", "text": "what is our revenue by order status?"})
        events, _ = collect(ws, "assistant_done")
    table = next(e for e in events if e["type"] == "table")
    assert table["columns"] == ["status", "revenue"] and table["rows"] == [["open", 42.5], ["paid", 99.0]] and not table["truncated"]
    assert table["sql"].startswith("SELECT status") and table["title"] == "Shop"
    assert "tool_result" not in types(events)  # the table card replaces the raw dump
    assert "orders: id, status, total" in str(state.router.llm.calls[1][-1].parts)  # schema reached the model first
    assert "open | 42.5" in str(state.router.llm.calls[2][-1].parts)


def test_unsafe_sql_is_refused_and_explained_to_the_model(harness, tmp_path):
    bad = ToolCall("c1", "run_sql", {"sql": "DELETE FROM orders WHERE id = 1"})
    client, state = harness([bad, "I can't change data."])
    path = _shop(client, tmp_path)
    with client.websocket_connect("/ws/session") as ws:
        ws.receive_json()
        ws.send_json({"type": "text", "text": "delete order 1"})
        events, _ = collect(ws, "assistant_done")
    assert "approval_required" not in types(events) and "table" not in types(events)
    assert "Only SELECT" in str(state.router.llm.calls[1][-1].parts)
    import sqlite3

    assert sqlite3.connect(path).execute("SELECT count(*) FROM orders").fetchone()[0] == 3


def test_write_sql_needs_approval_on_a_writable_connection_only(harness, tmp_path):
    call = ToolCall("c1", "write_sql", {"sql": "UPDATE orders SET status = 'paid' WHERE id = 1"})
    client, state = harness([call, "Order 1 is now marked paid."])
    path = _shop(client, tmp_path, read_only=False)
    import sqlite3

    def status():
        return sqlite3.connect(path).execute("SELECT status FROM orders WHERE id = 1").fetchone()[0]

    with client.websocket_connect("/ws/session") as ws:
        assert "write_sql" in ws.receive_json()["tools"]
        ws.send_json({"type": "text", "text": "mark order 1 as paid"})
        events, _ = collect(ws, "approval_required")
        approval = events[-1]
        assert approval["label"] == "Change data in database" and "UPDATE orders" in approval["summary"]
        assert status() == "open"  # nothing happened yet
        ws.send_json({"type": "approval_response", "approval_id": approval["approval_id"], "approved": True})
        collect(ws, "assistant_done")
    assert status() == "paid"
    assert "1 row affected" in str(state.router.llm.calls[1][-1].parts)


def test_database_tools_hidden_without_a_connection(harness):
    client, _ = harness([])
    with client.websocket_connect("/ws/session") as ws:
        tools = ws.receive_json()["tools"]
    assert not {"describe_database", "run_sql", "write_sql"} & set(tools)
