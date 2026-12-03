"""Integration tests: real MCP connector processes over stdio, talking to a fake upstream API."""

import importlib.util
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import REPO_DIR
from app.main import create_app
from app.router.types import ToolCall
from tests.fake_upstream import FakeUpstream
from tests.test_realtime import FakeLLM, FakeRouter, collect

ERP_CREDS = {"kind": "erpnext", "api_key": "key1", "api_secret": "secret1"}


@pytest.fixture(scope="module")
def upstream():
    with FakeUpstream() as fake:
        yield fake


@pytest.fixture
def client(settings, monkeypatch, upstream):
    monkeypatch.setenv("EPHIMERAI_GMAIL_API_BASE", f"{upstream.url}/gmail/v1")
    settings.connectors_enabled = True
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    with TestClient(create_app()) as c:
        c.post("/api/auth/login", json={"code": "letmein"})
        yield c


def test_only_allow_listed_tools_are_exposed_with_backend_policies(client):
    state = client.app.state
    names = {name for name in ("search_emails", "send_email", "publish_post", "query_erp_entity",
                               "create_erp_draft_document", "test_connection") if state.tools.get(name)}
    assert names == {"search_emails", "send_email", "publish_post", "query_erp_entity", "create_erp_draft_document"}
    assert state.guardrails.policy("send_email").mutating
    assert state.guardrails.policy("create_erp_draft_document").mutating
    assert not state.guardrails.policy("query_erp_entity").mutating
    # The LLM-facing schema never includes the MCP context or credentials.
    schema = state.tools.get("send_email").spec.parameters
    assert set(schema["required"]) == {"to", "subject", "body"} and "ctx" not in schema["properties"]


def test_erp_setup_validates_credentials_through_mcp(client, upstream):
    bad = client.put("/api/connectors/erp", json={**ERP_CREDS, "api_secret": "wrong", "base_url": upstream.url})
    assert bad.status_code == 422 and "rejected your credentials" in bad.json()["detail"]
    missing = client.put("/api/connectors/erp", json={"kind": "odoo", "base_url": upstream.url})
    assert missing.status_code == 422

    ok = client.put("/api/connectors/erp", json={**ERP_CREDS, "base_url": upstream.url})
    assert ok.status_code == 200 and ok.json()["account"] == "alice@corp.example"
    status = client.get("/api/connectors").json()
    erp = next(a for a in status["accounts"] if a["name"] == "erp")
    assert erp["connected"] and erp["details"]["kind"] == "erpnext" and "secret1" not in json.dumps(status)


def test_erp_tools_run_through_agent_with_approval(client, upstream):
    client.put("/api/connectors/erp", json={**ERP_CREDS, "base_url": upstream.url})
    state = client.app.state
    llm = FakeLLM([
        ToolCall("c1", "get_inventory_or_order_status", {"kind": "inventory", "identifier": "ITEM-1"}),
        ToolCall("c2", "create_erp_draft_document", {"document_type": "Quotation", "fields": {"party_name": "ACME"}}),
        ToolCall("c3", "create_erp_draft_document", {"document_type": "Payroll Entry", "fields": {"x": 1}}),
        "Quotation drafted; payroll is not permitted for you.",
    ])
    state.router = FakeRouter(llm)
    upstream.log.clear()

    with client.websocket_connect("/ws/session") as ws:
        ready = ws.receive_json()
        assert "erp" in ready["connected"] and "create_erp_draft_document" in ready["tools"]
        ws.send_json({"type": "text", "text": "check stock and draft a quotation"})
        events, _ = collect(ws, "approval_required")
        approval = events[-1]
        assert approval["label"] == "Create ERP document" and approval["params"]["fields"] == {"party_name": "ACME"}
        # The read-only inventory lookup already ran without approval.
        assert [e[1] for e in upstream.log] == ["Bin"]
        ws.send_json({"type": "approval_response", "approval_id": approval["approval_id"], "approved": True})
        more, _ = collect(ws, "approval_required")
        events += more
        ws.send_json({"type": "approval_response", "approval_id": events[-1]["approval_id"], "approved": True})
        more, _ = collect(ws, "assistant_done")
        events += more

    posts = [e for e in upstream.log if e[0] == "POST"]
    assert posts[0] == ("POST", "Quotation", {"party_name": "ACME", "docstatus": 0})
    statuses = [(e["name"], e["status"]) for e in events if e["type"] == "tool_status" and e["status"] != "running"]
    assert statuses == [
        ("get_inventory_or_order_status", "done"),
        ("create_erp_draft_document", "done"),
        ("create_erp_draft_document", "error"),
    ]

    # Tool results the model saw: stock totals, created doc, and the ERP's RBAC refusal.
    results = [m.parts[0] for m in llm.calls[-1] if m.role == "user" and m.parts and hasattr(m.parts[0], "call_id")]
    assert '"total_actual_qty": 15' in results[0].content
    assert "QTN-0001" in results[1].content
    assert results[2].is_error and "role permissions" in results[2].content

    audit = client.get("/api/settings/audit").json()
    assert [(a["action"], a["decision"], a["status"]) for a in audit[:3]] == [
        ("create_erp_draft_document", "approved", "error"),
        ("create_erp_draft_document", "approved", "ok"),
        ("get_inventory_or_order_status", "auto", "ok"),
    ]


def test_gmail_search_read_and_send(client, upstream):
    state = client.app.state
    user_id = client.get("/api/auth/me").json()["user_id"]

    async def connect_gmail():
        async with state.db.sessionmaker() as db:
            await state.vault.put(db, user_id, "oauth", "google",
                                  {"access_token": "gmail-token", "expires_at": time.time() + 3600}, {"account": "me@gmail.com"})

    client.portal.call(connect_gmail)
    manager = state.connectors
    call = lambda tool, args: client.portal.call(manager.call, user_id, "email", tool, args)  # noqa: E731

    found = json.loads(call("search_emails", {"query": "invoice newer_than:7d", "max_results": 5}))
    assert found[0]["subject"] == "Invoice" and found[0]["snippet"] == "Invoice & receipt" and found[0]["unread"]
    assert ("GMAIL_SEARCH", "invoice newer_than:7d") in upstream.log

    thread = json.loads(call("read_thread", {"thread_id": "t1"}))
    assert thread["messages"][0]["body"] == "Hello, here is the invoice."

    draft = json.loads(call("draft_email", {"to": "Bob <bob@x.com>", "subject": "Re: Invoice", "body": "Thanks!"}))
    assert draft["draft"] and draft["to"] == "bob@x.com" and not upstream.find("GMAIL_SEND")

    sent = json.loads(call("send_email", {"to": "bob@x.com", "subject": "Re: Invoice", "body": "Thanks!",
                                          "reply_to_thread_id": "t1"}))
    assert sent["sent"] and sent["from"] == "me@gmail.com"
    assert upstream.find("GMAIL_SEND")[-1][1] == {
        "to": "bob@x.com", "subject": "Re: Invoice", "in_reply_to": "<abc@x.com>", "thread": "t1", "body": "Thanks!",
    }

    with pytest.raises(Exception, match="not a valid|No valid email"):
        call("send_email", {"to": "nobody", "subject": "s", "body": "b"})


def _load(module_path: str, name: str):
    spec = importlib.util.spec_from_file_location(name, REPO_DIR / "connectors" / module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_social_publish_requests():
    social = _load("mcp_social/server.py", "ephimerai_social_server")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/rest/posts"):
            return httpx.Response(201, headers={"x-restli-id": "urn:li:share:7"})
        return httpx.Response(201, json={"data": {"id": "1890", "text": "hi"}})

    transport = httpx.MockTransport(handler)
    li = await social.publish_linkedin({"access_token": "t", "person_id": "abc"}, "Hello LinkedIn", transport)
    assert li["id"] == "urn:li:share:7" and li["url"].endswith("urn:li:share:7/")
    body = json.loads(seen[0].content)
    assert body["author"] == "urn:li:person:abc" and body["commentary"] == "Hello LinkedIn"
    assert len(seen[0].headers["LinkedIn-Version"]) == 6 and seen[0].headers["X-Restli-Protocol-Version"] == "2.0.0"

    x = await social.publish_x({"access_token": "t", "username": "ada"}, "Hello X", transport)
    assert x["url"] == "https://x.com/ada/status/1890" and json.loads(seen[1].content) == {"text": "Hello X"}

    with pytest.raises(Exception, match="allows 280"):
        social._validate("x", "a" * 281)


def test_sap_filter_building():
    erp = _load("mcp_erp/server.py", "ephimerai_erp_server")
    flt = erp.SapOData._filter({"Material": "M-1", "Plant": 1000, "Blocked": False, "Name": "O'Neil"}, "Qty gt 5")
    assert flt == "Material eq 'M-1' and Plant eq 1000 and Blocked eq false and Name eq 'O''Neil' and (Qty gt 5)"
    rows = erp.SapOData._rows({"d": {"results": [{"__metadata": {}, "SalesOrder": "1", "to_Item": {"x": 1}}]}})
    assert rows == [{"SalesOrder": "1"}]
    with pytest.raises(Exception):
        erp._entity("../etc/passwd")
