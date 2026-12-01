import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture
def client(settings, monkeypatch):
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    with TestClient(create_app()) as c:
        yield c


def test_health(client):
    assert client.get("/health").json()["status"] == "ok"
    assert client.get("/api/health/ready").json() == {"status": "ready"}


def test_login_flow_and_websocket(client):
    assert client.get("/api/auth/me").status_code == 401
    assert client.post("/api/auth/login", json={"code": "wrong"}).status_code == 401

    me = client.post("/api/auth/login", json={"code": "letmein"}).json()
    assert client.get("/api/auth/me").json()["user_id"] == me["user_id"]

    with client.websocket_connect("/ws/session") as ws:
        assert ws.receive_json()["type"] == "ready"
        ws.send_json({"type": "ping", "t": 1})
        assert ws.receive_json() == {"type": "pong", "t": 1}


def test_settings_api_saves_keys_without_exposing_them(client):
    assert client.get("/api/settings/providers").status_code == 401
    client.post("/api/auth/login", json={"code": "letmein"})

    assert client.put("/api/settings/providers/openai", json={"api_key": "sk-test-123456789"}).status_code == 204
    assert client.put("/api/settings/providers/local", json={"api_key": "x"}).status_code == 422
    assert client.put("/api/settings/providers/nope", json={"api_key": "x"}).status_code == 404

    body = client.get("/api/settings/providers").json()
    openai = next(p for p in body["providers"] if p["name"] == "openai")
    assert openai["configured"] and openai["source"] == "vault" and openai["key_hint"] == "…6789"
    assert "sk-test-123456789" not in str(body)

    assert client.put("/api/settings/routing", json={"defaults": {"text": "openai"}}).status_code == 204
    assert client.get("/api/settings/providers").json()["defaults"]["text"] == "openai"
    assert client.put("/api/settings/routing", json={"defaults": {"video": "openai"}}).status_code == 422

    assert client.delete("/api/settings/providers/openai").status_code == 204
    openai = next(p for p in client.get("/api/settings/providers").json()["providers"] if p["name"] == "openai")
    assert openai["source"] != "vault"


def test_websocket_rejects_anonymous(settings, monkeypatch):
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    with TestClient(create_app()) as c:
        with pytest.raises(Exception):
            with c.websocket_connect("/ws/session") as ws:
                ws.receive_json()
