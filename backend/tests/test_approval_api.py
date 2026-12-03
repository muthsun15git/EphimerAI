"""The Approvals inbox and the activity log through the real app: parking, reconnecting, approving later."""

import csv
import io
import json

import pytest

from app.models import User
from app.router.types import ToolCall
from tests.test_realtime import NOTE_TOOL_CALLS, collect, harness, types  # noqa: F401  (fixtures and helpers)


def propose_note(harness, text="buy milk"):
    """An assistant turn that proposes a note, with a wait so short that nobody can answer in time."""
    client, state = harness([ToolCall("c1", "send_note", {"text": text}), "It's waiting for your approval."])
    state.tools.get("send_note").available = lambda env: True
    state.guardrails.gate.timeout_seconds = 0.2
    state.guardrails.gate.ttl_seconds = 120
    return client, state


def test_the_whole_journey_park_reconnect_and_approve_later(harness):
    client, state = propose_note(harness)
    # 1. nobody answers in time: the conversation moves on, the action is parked, nothing ran
    with client.websocket_connect("/ws/session") as ws:
        ws.receive_json()
        ws.send_json({"type": "text", "text": "note: buy milk"})
        events, _ = collect(ws, "assistant_done")
    kinds = types(events)
    assert "approval_required" in kinds and "approval_parked" in kinds and NOTE_TOOL_CALLS == []
    seen_by_model = str(state.router.llm.calls[1][-1].parts)
    assert "Approvals inbox" in seen_by_model  # the assistant is told it's waiting, not that it failed

    # 2. it's in the inbox, with the details
    inbox = client.get("/api/approvals").json()
    assert inbox["pending_count"] == 1
    item = inbox["approvals"][0]
    assert item["tool"] == "send_note" and item["params"] == {"text": "buy milk"} and item["parked"] and item["status"] == "pending"
    assert client.get("/api/approvals?scope=history").json()["approvals"] == []

    # 3. a different device connects later and is shown the same card
    with client.websocket_connect("/ws/session") as ws:
        ws.receive_json()
        card = ws.receive_json()
        assert card["type"] == "approval_required" and card["approval_id"] == item["id"] and card["parked"] is True

        # 4. approve it from the inbox (the REST endpoint), with an edit; every connected device is told
        r = client.post(f"/api/approvals/{item['id']}/decision", json={"approved": True, "params": {"text": "buy oat milk", "evil": 1}})
        assert r.status_code == 200 and r.json()["status"] == "executed"
        update = ws.receive_json()
        assert update["type"] == "approval_update" and update["status"] == "executed" and "buy oat milk" in update["result"]
    assert NOTE_TOOL_CALLS == [{"text": "buy oat milk"}]

    # 5. history shows the outcome; a second tap does nothing
    done = client.get("/api/approvals?scope=history").json()["approvals"][0]
    assert done["status"] == "executed" and done["result"].endswith("buy oat milk")
    assert client.get("/api/approvals").json()["pending_count"] == 0
    again = client.post(f"/api/approvals/{item['id']}/decision", json={"approved": True})
    assert again.status_code == 409 and "already" in again.json()["detail"]
    assert len(NOTE_TOOL_CALLS) == 1
    actions = [(a["action"], a["decision"], a["status"]) for a in client.get("/api/audit").json()["entries"]]
    assert ("send_note", "approved", "ok") in actions and ("send_note", "timeout", "parked") in actions


def test_answering_on_the_card_over_the_websocket_works_after_it_was_parked(harness):
    client, state = propose_note(harness, "call the bank")
    with client.websocket_connect("/ws/session") as ws:
        ws.receive_json()
        ws.send_json({"type": "text", "text": "note it"})
        events, _ = collect(ws, "assistant_done")
        aid = next(e["approval_id"] for e in events if e["type"] == "approval_required")
        # the card is still on screen; the person taps Approve now
        ws.send_json({"type": "approval_response", "approval_id": aid, "approved": True})
        ack, _ = collect(ws, "approval_ack")
        assert ack[-1]["ok"] is True and ack[-1]["status"] == "executed"
    assert NOTE_TOOL_CALLS == [{"text": "call the bank"}]


def test_rejecting_from_the_inbox_and_unknown_ids(harness):
    client, state = propose_note(harness)
    with client.websocket_connect("/ws/session") as ws:
        ws.receive_json()
        ws.send_json({"type": "text", "text": "x"})
        collect(ws, "assistant_done")
    aid = client.get("/api/approvals").json()["approvals"][0]["id"]
    assert client.post(f"/api/approvals/{aid}/decision", json={"approved": False}).json() == {"ok": True, "status": "rejected"}
    assert NOTE_TOOL_CALLS == []
    assert client.post("/api/approvals/nope/decision", json={"approved": True}).status_code == 404
    assert client.get("/api/approvals/nope").status_code == 404
    assert client.get(f"/api/approvals/{aid}").json()["status"] == "rejected"


def test_one_person_cannot_see_or_decide_anothers_approvals(harness):
    client, state = propose_note(harness)
    with client.websocket_connect("/ws/session") as ws:
        ws.receive_json()
        ws.send_json({"type": "text", "text": "private note"})
        collect(ws, "assistant_done")
    aid = client.get("/api/approvals").json()["approvals"][0]["id"]

    async def make_eve():
        async with state.db.sessionmaker() as s:
            u = User(display_name="Eve")
            s.add(u)
            await s.commit()
            return u.id

    eve = client.portal.call(make_eve)
    client.cookies.clear()  # otherwise the first person's cookie is still sent alongside
    client.cookies.set("mca_session", state.signer.issue(eve, "user"))
    assert client.get("/api/approvals").json() == {"approvals": [], "pending_count": 0}
    assert client.get(f"/api/approvals/{aid}").status_code == 404
    assert client.post(f"/api/approvals/{aid}/decision", json={"approved": True}).status_code == 404
    assert NOTE_TOOL_CALLS == []


def test_the_endpoints_need_a_signed_in_person(harness):
    client, _ = harness([])
    client.cookies.clear()
    for method, url in (("get", "/api/approvals"), ("post", "/api/approvals/x/decision"), ("get", "/api/audit"), ("get", "/api/audit/export"), ("get", "/api/audit/verify")):
        assert getattr(client, method)(url, **({"json": {"approved": True}} if method == "post" else {})).status_code == 401


# ---------------------------------------------------------------- the activity log


def seed_log(client, state, n=7):
    uid = client.get("/api/auth/me").json()["user_id"]

    async def go():
        for i in range(n):
            await state.guardrails.trail.write(
                user_id=uid, session_id="s", action="send_email" if i % 2 else "run_sql", decision="approved" if i % 3 == 0 else "auto",
                status="ok" if i != 4 else "error", params={"i": i}, detail=f"entry {i}" if i != 5 else "=cmd|' /C calc'!A0")

    client.portal.call(go)


def test_browse_filter_and_page_through_the_activity_log(harness):
    client, state = harness([])
    seed_log(client, state, 7)
    page1 = client.get("/api/audit?limit=3").json()
    assert [e["detail"] for e in page1["entries"]] == ["entry 6", "=cmd|' /C calc'!A0", "entry 4"]  # newest first
    assert page1["next_before_id"] is not None and set(page1["actions"]) == {"send_email", "run_sql"}
    page2 = client.get(f"/api/audit?limit=3&before_id={page1['next_before_id']}").json()
    assert [e["seq"] for e in page2["entries"]] == [4, 3, 2] and page2["next_before_id"] is not None
    page3 = client.get(f"/api/audit?limit=3&before_id={page2['next_before_id']}").json()
    assert [e["seq"] for e in page3["entries"]] == [1] and page3["next_before_id"] is None
    assert {e["action"] for e in client.get("/api/audit?action=run_sql").json()["entries"]} == {"run_sql"}
    assert [e["status"] for e in client.get("/api/audit?status=error").json()["entries"]] == ["error"]
    assert len(client.get("/api/audit?decision=approved").json()["entries"]) == 3
    assert [e["detail"] for e in client.get("/api/audit?q=entry 2").json()["entries"]] == ["entry 2"]


def test_export_as_csv_and_jsonl_is_safe_to_open_in_a_spreadsheet(harness):
    client, state = harness([])
    seed_log(client, state, 7)
    r = client.get("/api/audit/export?format=csv")
    assert r.headers["content-type"].startswith("text/csv") and "ephimerai-activity.csv" in r.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(r.text)))
    assert rows[0][:5] == ["seq", "ts", "action", "decision", "status"] and len(rows) == 8
    details = [row[5] for row in rows[1:]]
    assert "'=cmd|' /C calc'!A0" in details and "" not in [d for d in details if d == "'"]  # the formula is defanged, empties stay empty
    assert all(row[10] for row in rows[1:])  # every row carries its hash
    j = [json.loads(line) for line in client.get("/api/audit/export?format=jsonl").text.splitlines()]
    assert [e["seq"] for e in j] == [1, 2, 3, 4, 5, 6, 7] and j[3]["params"] == {"i": 3}
    filtered = list(csv.reader(io.StringIO(client.get("/api/audit/export?format=csv&action=run_sql").text)))
    assert len(filtered) == 1 + 4 and client.get("/api/audit/export?format=xml").status_code == 422


def test_verify_reports_a_clean_chain_and_then_a_tampered_one(harness):
    client, state = harness([])
    seed_log(client, state, 5)
    ok = client.get("/api/audit/verify?deep=true").json()
    assert ok["ok"] and ok["checked"] == 5 and ok["problems"] == [] and ok["deep"]["compared"] == 5 and ok["deep"]["differs"] == []

    async def tamper():
        async with state.db.engine.begin() as conn:
            from sqlalchemy import text

            await conn.execute(text("UPDATE audit_log SET detail = 'rewritten' WHERE seq = 2"))
            await conn.execute(text("DELETE FROM audit_log WHERE seq = 5"))

    client.portal.call(tamper)
    quick = client.get("/api/audit/verify").json()
    assert not quick["ok"] and [(p["seq"], p["kind"]) for p in quick["problems"]] == [(2, "modified")]
    deep = client.get("/api/audit/verify?deep=true").json()
    assert not deep["ok"] and deep["deep"]["missing_from_database"] == [5]


def test_the_activity_log_only_shows_your_own_entries(harness):
    client, state = harness([])
    seed_log(client, state, 3)

    async def other():
        async with state.db.sessionmaker() as s:
            u = User(display_name="Eve")
            s.add(u)
            await s.commit()
        await state.guardrails.trail.write(user_id=u.id, session_id=None, action="secret_thing", decision="auto", status="ok")
        return u.id

    eve = client.portal.call(other)
    assert "secret_thing" not in client.get("/api/audit").text and "secret_thing" not in client.get("/api/audit/export").text
    client.cookies.clear()  # otherwise the first person's cookie is still sent alongside
    client.cookies.set("mca_session", state.signer.issue(eve, "user"))
    assert [e["action"] for e in client.get("/api/audit").json()["entries"]] == ["secret_thing"]
