import socket
import threading

import pytest
from fastapi.testclient import TestClient

from app.connections.catalog import TYPES, TYPES_BY_ID, clean_values
from app.main import create_app


@pytest.fixture
def client(settings, monkeypatch):
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    with TestClient(create_app()) as c:
        c.post("/api/auth/login", json={"code": "letmein"})
        yield c


@pytest.fixture
def listener():
    """A local TCP port that accepts connections, standing in for a database."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    threading.Thread(target=lambda: [srv.accept() for _ in range(3)], daemon=True).start()
    yield srv.getsockname()[1]
    srv.close()


PG = {"label": "Finance DB", "host": "127.0.0.1", "database": "fin", "username": "ro", "password": "s3cret-pw"}


def test_catalog_is_consistent():
    assert len({t.id for t in TYPES}) == len(TYPES)
    cats = {"documents", "databases", "erp", "apis"}
    assert {t.category for t in TYPES} == cats
    for t in TYPES:
        keys = [f.key for f in t.fields]
        assert len(keys) == len(set(keys)), t.id
        assert "label" in keys
        for f in t.fields:  # show_if must point at real select fields
            for dep in f.show_if:
                assert dep in keys, (t.id, f.key)
            assert f.kind != "password" or f.secret or t.id == "other_db", (t.id, f.key)
    # the systems the user asked for
    assert {"google_drive", "onedrive", "sap", "oracle_fusion", "dynamics365", "postgres", "other_db"} <= set(TYPES_BY_ID)


def test_conditional_fields_are_dropped_and_not_required():
    cleaned, errors = clean_values(
        TYPES_BY_ID["sap"],
        {"label": "S4", "base_url": "https://sap.example.com/", "auth": "basic", "username": "u", "password": "p",
         "client_secret": "ignored"},
    )
    assert not errors and "client_secret" not in cleaned and cleaned["base_url"] == "https://sap.example.com"
    _, errors = clean_values(TYPES_BY_ID["sap"], {"label": "S4", "base_url": "https://x", "auth": "oauth_client"})
    assert set(errors) == {"token_url", "client_id", "client_secret"}


def test_requires_login(client):
    client.cookies.clear()
    assert client.get("/api/connections").status_code == 401


def test_save_hides_secrets_and_edit_keeps_them(client, listener):
    r = client.put("/api/connections/postgres", json={"values": {**PG, "port": str(listener)}})
    assert r.status_code == 200, r.text
    conn = r.json()
    assert conn["id"] == "finance-db" and conn["secrets_set"] == ["password"]
    assert "s3cret-pw" not in client.get("/api/connections").text

    # edit with a blank password keeps the stored one and the test result is reset (settings changed)
    edited = client.put("/api/connections/postgres", json={"id": conn["id"], "values": {**PG, "port": str(listener), "password": "", "database": "fin2"}})
    assert edited.status_code == 200 and edited.json()["values"]["database"] == "fin2"
    assert edited.json()["secrets_set"] == ["password"]

    # a second connection with the same name gets its own id
    again = client.put("/api/connections/postgres", json={"values": {**PG, "port": str(listener)}}).json()
    assert again["id"] == "finance-db-2"
    assert len(client.get("/api/connections").json()["connections"]) == 2


def test_validation_errors(client):
    assert client.put("/api/connections/nope", json={"values": {}}).status_code == 404
    bad = client.put("/api/connections/postgres", json={"values": {"label": "x"}})
    assert bad.status_code == 422 and "Host is required" in bad.json()["detail"]
    assert client.put("/api/connections/postgres", json={"id": "ghost", "values": PG}).status_code == 404


async def test_reachability_fallback_is_honest_about_what_it_checks(listener):
    """Types without a real connector only get a network check, and the message says so."""
    from dataclasses import replace

    from app.api.connection_routes import _run_test

    fake = replace(TYPES_BY_ID["sap"], host_field="base_url")
    good = await _run_test(fake, {"base_url": f"http://127.0.0.1:{listener}"})
    assert good["ok"] and good["level"] == "reachable" and "isn't checked" in good["text"]

    s = socket.socket(); s.bind(("127.0.0.1", 0)); closed = s.getsockname()[1]; s.close()
    bad = await _run_test(fake, {"base_url": f"http://127.0.0.1:{closed}"})
    assert not bad["ok"] and bad["level"] == "unreachable"
    none = await _run_test(replace(fake, host_field=None), {})
    assert none["level"] == "saved"


def test_server_folder_has_nothing_to_probe_and_says_so(client):
    conn = client.put("/api/connections/server_folder", json={"values": {"label": "Docs", "path": "/srv/docs"}}).json()
    assert client.post(f"/api/connections/server_folder/{conn['id']}/test").json()["level"] == "saved"


def test_delete(client, listener):
    conn = client.put("/api/connections/postgres", json={"values": {**PG, "port": str(listener)}}).json()
    assert client.delete(f"/api/connections/postgres/{conn['id']}").status_code == 204
    assert client.delete(f"/api/connections/postgres/{conn['id']}").status_code == 404
    assert client.get("/api/connections").json()["connections"] == []
