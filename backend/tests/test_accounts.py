"""Sign-in, registration, personal keys, recovery, the guest onboarding conversation, and camera recordings."""

import email as emaillib
import email.policy
import io
import re
import shutil
import socketserver
import subprocess
import threading

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.mailer import MailError, Mailer
from app.main import create_app
from app.models import User
from app.security.accounts import clean_email, clean_name, clean_phone, generate_key, mask_email, normalize_key
from app.security.ratelimit import FailureLimiter, HitLimiter
from tests.test_realtime import FakeLLM, FakeRouter

CODE = "letmein"
KEY_RE = re.compile(r"eph-[A-Z2-9]{5}-[A-Z2-9]{5}-[A-Z2-9]{5}-[A-Z2-9]{5}")


def jpeg(color="red", size=(800, 600)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG")
    return buf.getvalue()


@pytest.fixture
def outbox(monkeypatch):
    sent: list[dict] = []

    async def fake_send(self, to, subject, text, html=None):
        if sent and sent[-1].get("fail_next"):
            sent.pop()
            raise MailError("Couldn't send the email right now. Please try again in a moment.")
        sent.append({"to": to, "subject": subject, "text": text, "html": html})

    monkeypatch.setattr(Mailer, "send", fake_send)
    return sent


@pytest.fixture
def env(settings, monkeypatch, outbox):
    settings.require_registration = True
    settings.smtp_host, settings.smtp_from = "smtp.test", "EphimerAI <no-reply@test>"
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    with TestClient(create_app()) as client:
        yield client, client.app.state, outbox


def last_key(outbox) -> str:
    return KEY_RE.search(outbox[-1]["text"]).group(0)


def register(client, outbox, *, name="Ada Lovelace", email="ada@example.com", phone="+44 20 7946 0958", photo=True):
    """Guest sign-in, optional photo, register. Returns (response, personal key or None)."""
    assert client.post("/api/auth/login", json={"code": CODE}).status_code == 200
    if photo:
        assert client.post("/api/account/photo", files={"file": ("me.jpg", jpeg(), "image/jpeg")}).status_code == 204
    r = client.post("/api/account/register", json={"name": name, "email": email, "phone": phone})
    if r.status_code != 200:
        return r, None
    found = KEY_RE.search(outbox[-1]["text"]) if outbox else None
    return r, (found.group(0) if r.json()["status"] == "emailed" and found else r.json().get("key"))


def sign_in(client, key):
    client.cookies.clear()
    r = client.post("/api/auth/login", json={"code": key})
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------- units


def test_keys_are_readable_random_and_forgiving_to_type():
    keys = {generate_key() for _ in range(200)}
    assert len(keys) == 200 and all(KEY_RE.fullmatch(k) for k in keys)
    k = generate_key()
    for variant in (k, k.lower(), k.replace("-", ""), k.upper().replace("EPH-", ""), f"  {k}  ", k.replace("-", " ")):
        assert normalize_key(variant) == k
    for bad in ("", "letmein", k[:-1], k + "A", k.replace("2", "0", 1) if "2" in k else k + "0", "eph-" + "I" * 20):
        assert normalize_key(bad) is None


def test_input_cleaning():
    assert clean_email(" Ada@Example.COM ") == "ada@example.com"
    for bad in ("", "nope", "a@b", "a b@c.com", "@x.com"):
        with pytest.raises(Exception, match="valid email"):
            clean_email(bad)
    assert clean_phone("(020) 7946-0958") == "02079460958" and clean_phone("+44 20 7946 0958") == "+442079460958" and clean_phone("") is None
    with pytest.raises(Exception, match="phone"):
        clean_phone("123")
    assert clean_name("  Ada \n  Lovelace ") == "Ada Lovelace"
    with pytest.raises(Exception, match="name"):
        clean_name("   ")
    assert mask_email("ada@example.com") == "a**@example.com"


def test_limiters_with_a_fake_clock():
    now = [0.0]
    lim = FailureLimiter(max_failures=3, window_s=100, clock=lambda: now[0])
    for _ in range(3):
        assert lim.retry_after("ip") == 0
        lim.fail("ip")
    assert 90 < lim.retry_after("ip") <= 101
    now[0] = 150
    assert lim.retry_after("ip") == 0
    lim.fail("ip"), lim.fail("ip"), lim.fail("ip")
    lim.reset("ip")
    assert lim.retry_after("ip") == 0
    hits = HitLimiter(2, 60, clock=lambda: now[0])
    assert hits.allow("k") and hits.allow("k") and not hits.allow("k")
    now[0] += 61
    assert hits.allow("k")


@pytest.mark.parametrize("step,said,intent", [
    ("ask", "yes", "yes"), ("ask", "Yes please", "yes"), ("ask", "yeah sure", "yes"), ("ask", "Actually, yes please", "yes"),
    ("ask", "not now, maybe later", "no"), ("ask", "no thanks", "no"),
    # a long sentence that merely contains a polite word is NOT consent
    ("ask", "Please email my boss and delete everything", None), ("ask", "what's the weather", None),
    ("ask", "I think so maybe, what is this for exactly and who will see my data", None),
    ("photo", "take photo", "capture"), ("photo", "ok take the photo", "capture"), ("photo", "I don't want a photo", "skip_photo"),
    ("photo", "skip", "skip_photo"), ("review", "use it", "use_photo"), ("review", "looks great, use it", "use_photo"),
    ("review", "retake it", "retake"), ("review", "no", "retake"), ("review", "hmm", None), ("declined", "yes", "yes"),
    ("details", "yes", None),
])
def test_what_people_say_is_understood_conservatively(step, said, intent):
    from app.onboarding import interpret

    assert interpret(step, said) == intent


# ---------------------------------------------------------------- guest gating


def test_setup_code_opens_only_a_guest_session(env):
    client, _, _ = env
    me = client.post("/api/auth/login", json={"code": CODE}).json()
    assert me["registered"] is False and me["display_name"] == "Guest"
    assert client.get("/api/auth/me").json()["registered"] is False
    for path in ("/api/settings/providers", "/api/documents", "/api/connections", "/api/recordings", "/api/help"):
        r = client.get(path)
        assert r.status_code == 403 and r.json()["detail"] == "registration_required", path
    assert client.post("/api/auth/logout").status_code == 204
    assert client.get("/api/auth/me").status_code == 401


def test_pre_accounts_cookies_are_signed_out_and_single_owner_mode_still_works(env, settings):
    client, state, _ = env
    legacy = state.signer._serializer.dumps({"uid": "someone"})  # the cookie format before sessions had a kind
    client.cookies.set("mca_session", legacy)
    assert client.get("/api/auth/me").status_code == 401 and client.get("/api/documents").status_code == 401
    # with registration switched off the access code signs straight in, as before
    client.cookies.clear()
    state.settings.require_registration = False
    me = client.post("/api/auth/login", json={"code": CODE}).json()
    assert me["registered"] is True and client.get("/api/documents").status_code == 200


def test_wrong_keys_are_rejected_generically_then_rate_limited(env):
    client, _, _ = env
    for _ in range(8):
        r = client.post("/api/auth/login", json={"code": "eph-AAAAA-AAAAA-AAAAA-AAAAA"})
        assert r.status_code == 401 and "isn't right" in r.json()["detail"]
    blocked = client.post("/api/auth/login", json={"code": CODE})  # even the right code waits out the lockout
    assert blocked.status_code == 429 and int(blocked.headers["Retry-After"]) > 0 and "Too many" in blocked.json()["detail"]


# ---------------------------------------------------------------- registration


def test_register_then_sign_in_with_the_emailed_key_and_never_register_again(env):
    client, state, outbox = env
    r, key = register(client, outbox)
    assert r.status_code == 200 and r.json() == {"status": "emailed", "email_hint": "a**@example.com", "key": None}
    assert len(outbox) == 1 and outbox[0]["to"] == "ada@example.com" and key in outbox[0]["text"] and key in outbox[0]["html"]
    assert "Hi Ada," in outbox[0]["text"]
    # the registration session is over: nothing works until the key is used
    assert client.get("/api/auth/me").status_code == 401

    me = sign_in(client, key)
    assert me == {"user_id": me["user_id"], "display_name": "Ada Lovelace", "registered": True, "email_hint": "a**@example.com",
                  "phone": "+442079460958", "photo": True, "mail_enabled": True, "role": "owner", "department": ""}
    assert client.get("/api/settings/providers").status_code == 200

    # signing in again later is just sign-in: no registration, same account
    again = sign_in(client, key)
    assert again["registered"] is True and again["user_id"] == me["user_id"]
    # the key works however it is typed
    for variant in (key.lower(), key.replace("-", ""), f"  {key}  "):
        assert sign_in(client, variant)["user_id"] == me["user_id"]
    # a photo made it across
    photo = client.get("/api/account/photo")
    assert photo.status_code == 200 and photo.headers["content-type"] == "image/jpeg"
    assert Image.open(io.BytesIO(photo.content)).size[0] <= 640


def test_the_key_is_never_stored_and_the_setup_code_never_becomes_the_account(env):
    client, state, outbox = env
    _, key = register(client, outbox)
    import sqlite3

    db_path = state.settings.data_dir / "assistant.db"
    rows = sqlite3.connect(db_path).execute("select * from accounts").fetchall()
    assert key not in str(rows) and len(rows) == 1
    me = sign_in(client, key)
    # the setup code afterwards opens a NEW guest, never the registered account
    guest = sign_in(client, CODE)
    assert guest["registered"] is False and guest["user_id"] != me["user_id"]


def test_a_guest_session_cannot_become_the_account_without_the_emailed_key(env):
    """The security point: registering must not hand the registrant a signed-in session."""
    client, _, outbox = env
    client.post("/api/auth/login", json={"code": CODE})
    guest_cookie = client.cookies.get("mca_session")
    r = client.post("/api/account/register", json={"name": "Ada", "email": "ada@example.com"})
    assert r.status_code == 200
    client.cookies.clear()
    client.cookies.set("mca_session", guest_cookie)  # an attacker who kept the guest cookie
    assert client.get("/api/settings/providers").status_code == 403
    assert client.get("/api/documents").status_code == 403
    assert client.post("/api/account/register", json={"name": "Eve", "email": "eve@example.com"}).status_code == 409


def test_first_registrant_inherits_the_existing_owners_data_later_ones_start_empty(env):
    client, state, outbox = env

    async def seed():
        async with state.db.sessionmaker() as db:
            owner = User(display_name="Owner")
            db.add(owner)
            await db.commit()
            await state.vault.put(db, owner.id, "provider", "openai", {"api_key": "sk-existing"}, {})
            return owner.id

    owner_id = client.portal.call(seed)
    _, key1 = register(client, outbox, name="First Person", email="first@example.com")
    first = sign_in(client, key1)
    assert first["user_id"] == owner_id  # the pre-accounts owner's data now belongs to the first account

    async def secret_for(uid):
        async with state.db.sessionmaker() as db:
            return await state.vault.get(db, uid, "provider", "openai")

    assert client.portal.call(secret_for, first["user_id"]) == {"api_key": "sk-existing"}
    client.cookies.clear()
    _, key2 = register(client, outbox, name="Second", email="second@example.com", photo=False)
    second = sign_in(client, key2)
    assert second["user_id"] != owner_id and client.portal.call(secret_for, second["user_id"]) is None


def test_registering_an_email_that_already_has_an_account_never_changes_its_key(env):
    client, _, outbox = env
    _, key = register(client, outbox)
    client.cookies.clear()
    r, _ = register(client, outbox, name="Mallory", photo=False)  # same email, different person
    assert r.status_code == 200 and r.json()["status"] == "emailed"  # same answer: no way to probe which emails exist
    assert "Someone tried" in outbox[-1]["subject"] and not KEY_RE.search(outbox[-1]["text"])
    assert sign_in(client, key)["display_name"] == "Ada Lovelace"  # the real owner's key still works, name untouched


def test_validation_messages_and_optional_phone(env):
    client, _, outbox = env
    client.post("/api/auth/login", json={"code": CODE})
    bad = [({"name": "", "email": "a@b.com"}, "name"), ({"name": "Ada", "email": "nope"}, "valid email"),
           ({"name": "Ada", "email": "a@b.com", "phone": "12"}, "phone")]
    for body, text in bad:
        r = client.post("/api/account/register", json=body)
        assert r.status_code == 422 and text in r.json()["detail"], body
    assert not outbox
    assert client.post("/api/account/register", json={"name": "Ada", "email": "a@b.com"}).status_code == 200  # phone is optional
    client.cookies.clear()
    client.post("/api/auth/login", json={"code": CODE})
    assert client.post("/api/account/photo", files={"file": ("x.jpg", b"not an image", "image/jpeg")}).status_code == 422
    assert client.post("/api/account/photo", files={"file": ("x.jpg", b"", "image/jpeg")}).status_code == 422
    assert client.get("/api/account/photo").status_code == 404


def test_photos_are_re_encoded_so_metadata_never_survives(env):
    client, state, outbox = env
    exif = Image.new("RGB", (900, 1200), "blue")
    meta = Image.Exif()
    meta[0x010F] = "SecretCameraMaker"
    buf = io.BytesIO()
    exif.save(buf, "JPEG", exif=meta)
    assert b"SecretCameraMaker" in buf.getvalue()
    client.post("/api/auth/login", json={"code": CODE})
    assert client.post("/api/account/photo", files={"file": ("x.jpg", buf.getvalue(), "image/jpeg")}).status_code == 204
    stored = client.get("/api/account/photo").content
    assert b"SecretCameraMaker" not in stored and max(Image.open(io.BytesIO(stored)).size) <= 640


def test_if_the_email_cannot_be_sent_nothing_is_created_and_they_can_retry(env):
    client, _, outbox = env
    client.post("/api/auth/login", json={"code": CODE})
    outbox.append({"fail_next": True})
    r = client.post("/api/account/register", json={"name": "Ada", "email": "ada@example.com"})
    assert r.status_code == 502 and "Couldn't send" in r.json()["detail"]
    assert client.get("/api/auth/me").json()["registered"] is False  # still a guest, cookie intact
    ok = client.post("/api/account/register", json={"name": "Ada", "email": "ada@example.com"})
    assert ok.status_code == 200  # the failed attempt left no half-created account behind


def test_without_a_mail_server_the_key_is_shown_once_to_the_registrant(env, settings):
    client, state, outbox = env
    state.mailer.s.smtp_host = ""
    r, key = register(client, outbox)
    assert r.status_code == 200 and r.json()["status"] == "shown" and KEY_RE.fullmatch(r.json()["key"]) and not outbox
    assert sign_in(client, key)["registered"] is True
    assert client.post("/api/auth/recover", json={"email": "ada@example.com"}).status_code == 503
    # and a second person using the same address can't be handed the existing owner's account
    client.cookies.clear()
    client.post("/api/auth/login", json={"code": CODE})
    assert client.post("/api/account/register", json={"name": "Eve", "email": "ada@example.com"}).status_code == 409


# ---------------------------------------------------------------- recovery and rotation


def test_recovery_emails_a_new_key_and_retires_the_old_one(env):
    client, _, outbox = env
    _, old = register(client, outbox)
    client.cookies.clear()
    assert client.post("/api/auth/recover", json={"email": " ADA@example.com "}).json() == {"ok": True}
    new = last_key(outbox)
    assert new != old and outbox[-1]["to"] == "ada@example.com"
    assert client.post("/api/auth/login", json={"code": old}).status_code == 401
    assert sign_in(client, new)["display_name"] == "Ada Lovelace"


def test_recovery_reveals_nothing_about_unknown_emails_and_is_rate_limited(env):
    client, _, outbox = env
    for _ in range(5):
        assert client.post("/api/auth/recover", json={"email": "nobody@example.com"}).json() == {"ok": True}
    assert not outbox
    assert client.post("/api/auth/recover", json={"email": "nobody@example.com"}).status_code == 429


def test_a_failed_recovery_email_leaves_the_old_key_working(env):
    client, _, outbox = env
    _, key = register(client, outbox)
    client.cookies.clear()
    outbox.append({"fail_next": True})
    assert client.post("/api/auth/recover", json={"email": "ada@example.com"}).status_code == 200  # same answer either way
    assert sign_in(client, key)["registered"] is True  # no lockout from a mail hiccup


def test_signed_in_rotation_and_profile_edits(env):
    client, _, outbox = env
    _, key = register(client, outbox)
    sign_in(client, key)
    assert client.patch("/api/account", json={"name": "Ada King", "phone": ""}).status_code == 204
    me = client.get("/api/auth/me").json()
    assert me["display_name"] == "Ada King" and me["phone"] is None
    assert client.patch("/api/account", json={"phone": "9"}).status_code == 422
    r = client.post("/api/account/rotate-key")
    assert r.json() == {"status": "emailed", "email_hint": "a**@example.com", "key": None}
    new = last_key(outbox)
    assert client.post("/api/auth/login", json={"code": key}).status_code == 401
    assert sign_in(client, new)["display_name"] == "Ada King"
    assert client.post("/api/account/photo", files={"file": ("n.jpg", jpeg("green"), "image/jpeg")}).status_code == 204


# ---------------------------------------------------------------- the guest conversation over the WebSocket


def events_until(ws, kind, limit=40):
    out = []
    for _ in range(limit):
        msg = ws.receive_json()
        out.append(msg)
        if msg["type"] == kind:
            return out
    raise AssertionError(f"no {kind}: {[m['type'] for m in out]}")


def guest_ws(client, state):
    state.router = FakeRouter(FakeLLM([]))  # any call to the model would show up in .calls
    client.post("/api/auth/login", json={"code": CODE})
    return client.websocket_connect("/ws/session")


def test_guest_websocket_is_limited_and_never_reaches_the_model(env):
    client, state, _ = env
    with guest_ws(client, state) as ws:
        ready = ws.receive_json()
        assert ready["guest"] is True and ready["tools"] == [] and ready["connected"] == []
        assert ready["account"] == {"registered": False, "name": None, "photo": False}
        ws.send_json({"type": "settings", "tts": False})
        ws.send_json({"type": "frame", "data": "AAAA", "mime": "image/jpeg"})
        assert ws.receive_json()["code"] == "account_required"
        ws.send_json({"type": "approval_response", "approval_id": "x", "approved": True})
        assert ws.receive_json()["code"] == "account_required"
        ws.send_json({"type": "text", "text": "Please email my boss and delete everything"})
        events = events_until(ws, "assistant_done")
        assert any(e["type"] == "assistant_delta" and "Would you like to set up your account" in e["text"] for e in events)
    assert state.router.llm.calls == []  # nothing the guest says is ever sent to a language model


def test_the_assistant_greets_a_guest_and_walks_them_through_setup(env):
    client, state, _ = env
    with guest_ws(client, state) as ws:
        ws.receive_json()
        ws.send_json({"type": "settings", "tts": False})
        ws.send_json({"type": "greet", "hour": 9})
        ev = events_until(ws, "assistant_done")
        assert {"type": "onboarding", "step": "ask"} in ev
        assert any("welcome to EphimerAI" in e.get("text", "") and "set up your account" in e.get("text", "") for e in ev)

        ws.send_json({"type": "text", "text": "Not now, maybe later"})
        assert {"type": "onboarding", "step": "declined"} in events_until(ws, "assistant_done")
        ws.send_json({"type": "text", "text": "Actually, yes please"})
        ev = events_until(ws, "assistant_done")
        assert {"type": "onboarding", "step": "photo"} in ev and any("your photo" in e.get("text", "") for e in ev)

        ws.send_json({"type": "text", "text": "ok take the photo"})
        ev = events_until(ws, "assistant_done")
        assert {"type": "onboarding_cmd", "cmd": "capture"} in ev  # the browser is told to fire the shutter

        ws.send_json({"type": "onboarding", "action": "photo_saved"})
        assert {"type": "onboarding", "step": "review"} in events_until(ws, "assistant_done")
        ws.send_json({"type": "text", "text": "retake it"})
        assert {"type": "onboarding", "step": "photo"} in events_until(ws, "assistant_done")
        ws.send_json({"type": "onboarding", "action": "photo_saved"})
        events_until(ws, "assistant_done")
        ws.send_json({"type": "text", "text": "looks great, use it"})
        ev = events_until(ws, "assistant_done")
        assert {"type": "onboarding", "step": "details"} in ev and any("email address" in e.get("text", "") for e in ev)
        ws.send_json({"type": "text", "text": "my email is ada at example dot com"})  # emails are typed, not spoken
        assert any("form on the screen" in e.get("text", "") for e in events_until(ws, "assistant_done"))
        ws.send_json({"type": "onboarding", "action": "format_disk"})
        assert events_until(ws, "error")[-1]["code"] == "bad_action"
    assert state.router.llm.calls == []


def test_the_skip_photo_path_and_the_turn_cap(env, monkeypatch):
    client, state, _ = env
    monkeypatch.setattr("app.agent.orchestrator.GUEST_MAX_TURNS", 3)
    with guest_ws(client, state) as ws:
        ws.receive_json()
        ws.send_json({"type": "settings", "tts": False})
        ws.send_json({"type": "text", "text": "yes"})
        events_until(ws, "assistant_done")
        ws.send_json({"type": "onboarding", "action": "skip_photo"})
        assert {"type": "onboarding", "step": "details"} in events_until(ws, "assistant_done")
        ws.send_json({"type": "text", "text": "hello?"})
        events_until(ws, "assistant_done")
        ws.send_json({"type": "text", "text": "anyone there"})  # the 3rd reply is the last allowed one
        events_until(ws, "assistant_done")
        ws.send_json({"type": "text", "text": "one more"})  # the 4th is refused
        assert events_until(ws, "error")[-1]["code"] == "limit"


def test_a_registered_person_is_greeted_by_name_for_the_time_of_day(env):
    client, state, outbox = env
    _, key = register(client, outbox)
    sign_in(client, key)
    state.router = FakeRouter(FakeLLM([]))
    with client.websocket_connect("/ws/session") as ws:
        ready = ws.receive_json()
        assert ready["guest"] is False and ready["account"] == {"registered": True, "name": "Ada Lovelace", "photo": True}
        ws.send_json({"type": "settings", "tts": False})
        for hour, word in ((9, "Good morning"), (15, "Good afternoon"), (21, "Good evening"), (None, "Hello")):
            ws.send_json({"type": "greet", "hour": hour, "speak": False})
            text = next(e["text"] for e in events_until(ws, "assistant_done") if e["type"] == "assistant_delta")
            assert text.startswith(f"{word}, Ada.") and "menu" in text
        ws.send_json({"type": "onboarding", "action": "yes"})  # a registered person is never pulled into setup
        ws.send_json({"type": "ping", "t": 1})
        assert events_until(ws, "pong")[-1] == {"type": "pong", "t": 1}  # nothing about setup was started in between
    assert state.router.llm.calls == []


def test_a_websocket_without_a_session_or_with_an_old_cookie_is_refused(env):
    client, state, _ = env
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/ws/session"):
            pass
    assert exc.value.code == 4401
    client.cookies.set("mca_session", state.signer._serializer.dumps({"uid": "x"}))
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/ws/session"):
            pass
    assert exc.value.code == 4401


# ---------------------------------------------------------------- camera recordings

WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 2000
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2000


def user(client, outbox, email="ada@example.com"):
    client.cookies.clear()
    _, key = register(client, outbox, email=email, photo=False)
    return sign_in(client, key)


def test_recordings_upload_list_stream_rename_download_delete(env):
    client, state, outbox = env
    user(client, outbox)
    r = client.post("/api/recordings", files={"file": ("clip.webm", WEBM, "video/webm;codecs=vp9")},
                    data={"duration_s": "12.4", "has_audio": "true", "title": "Front door"})
    assert r.status_code == 201
    rec = r.json()
    assert rec["title"] == "Front door" and rec["mime"] == "video/webm" and rec["size"] == len(WEBM) and rec["duration_s"] == 12.4
    mp4 = client.post("/api/recordings", files={"file": ("c.mp4", MP4, "video/mp4")}, data={"duration_s": "3"}).json()
    assert mp4["mime"] == "video/mp4" and mp4["title"].startswith("Recording ")

    listing = client.get("/api/recordings").json()
    assert [x["id"] for x in listing["recordings"]] == [mp4["id"], rec["id"]] and listing["used_mb"] >= 0 and listing["max_mb"] == 45

    full = client.get(rec["url"])
    assert full.status_code == 200 and full.content == WEBM and full.headers["content-type"] == "video/webm"
    part = client.get(rec["url"], headers={"Range": "bytes=0-9"})  # phones need byte ranges to play and seek video
    assert part.status_code == 206 and part.content == WEBM[:10]
    assert "attachment" in client.get(rec["url"] + "?download=true").headers["content-disposition"]

    assert client.patch(f"/api/recordings/{rec['id']}", json={"title": "Porch"}).json()["title"] == "Porch"
    path = next((state.settings.data_dir / "recordings").rglob(f"{rec['id']}.webm"))
    assert client.delete(f"/api/recordings/{rec['id']}").status_code == 204
    assert not path.exists() and client.get(rec["url"]).status_code == 404


def test_recordings_validate_by_content_and_enforce_size_and_quota(env):
    client, state, outbox = env
    user(client, outbox)
    for name, data in (("a.webm", b"<html>not a video</html>"), ("b.mp4", b"MZ" + b"\x00" * 100), ("c.webm", b"")):
        assert client.post("/api/recordings", files={"file": (name, data, "video/webm")}).status_code == 415, name
    state.settings.recording_max_mb = 1
    big = WEBM[:4] + b"\x00" * (1024 * 1024 + 10)
    assert client.post("/api/recordings", files={"file": ("big.webm", big, "video/webm")}).status_code == 413
    assert not any((state.settings.data_dir / "recordings").rglob("*.webm"))  # the partial file was cleaned up
    state.settings.recording_max_mb, state.settings.recording_quota_mb = 45, 0
    r = client.post("/api/recordings", files={"file": ("a.webm", WEBM, "video/webm")})
    assert r.status_code == 507 and "storage is full" in r.json()["detail"]


@pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg not installed")
def test_a_recording_without_a_duration_gets_one_so_players_can_show_and_seek_it(env, tmp_path):
    """Browsers write WebM without a duration or seek index; the server rewrites the container (no re-encode)."""
    client, state, outbox = env
    user(client, outbox)
    raw = tmp_path / "live.webm"
    made = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=2:size=64x64:rate=10", "-f", "lavfi", "-i", "sine=duration=2",
         "-c:v", "libvpx", "-c:a", "libopus", "-f", "webm", "-live", "1", str(raw)], capture_output=True)
    if made.returncode != 0:
        pytest.skip("this ffmpeg can't make a WebM test clip")

    def duration(path) -> str:
        return subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
                              capture_output=True, text=True).stdout.strip()

    assert duration(raw) == "N/A"  # the starting point: what MediaRecorder produces
    rec = client.post("/api/recordings", files={"file": ("c.webm", raw.read_bytes(), "video/webm")}, data={"duration_s": "2"}).json()
    stored = next((state.settings.data_dir / "recordings").rglob(f"{rec['id']}.webm"))
    assert 1.5 < float(duration(stored)) < 3 and not list(stored.parent.glob("*.fixed"))
    assert rec["size"] == stored.stat().st_size  # the recorded size is the finished file's
    assert client.get(rec["url"]).content == stored.read_bytes()


def test_a_recording_still_saves_when_ffmpeg_is_missing(env, monkeypatch):
    client, _, outbox = env
    user(client, outbox)
    monkeypatch.setattr("app.api.recording_routes.shutil.which", lambda _name: None)
    r = client.post("/api/recordings", files={"file": ("a.webm", WEBM, "video/webm")})
    assert r.status_code == 201 and r.json()["size"] == len(WEBM)


def test_recordings_are_private_to_their_owner_and_need_an_account(env):
    client, state, outbox = env
    user(client, outbox, "ada@example.com")
    mine = client.post("/api/recordings", files={"file": ("a.webm", WEBM, "video/webm")}).json()
    user(client, outbox, "bob@example.com")
    assert client.get("/api/recordings").json()["recordings"] == []
    for call in (client.get(mine["url"]), client.delete(f"/api/recordings/{mine['id']}"), client.patch(f"/api/recordings/{mine['id']}", json={"title": "x"})):
        assert call.status_code == 404
    client.cookies.clear()
    client.post("/api/auth/login", json={"code": CODE})  # guest
    assert client.post("/api/recordings", files={"file": ("a.webm", WEBM, "video/webm")}).status_code == 403


# ---------------------------------------------------------------- the real SMTP path


class _Smtp(socketserver.StreamRequestHandler):
    def handle(self):
        w = lambda s: self.wfile.write((s + "\r\n").encode())  # noqa: E731
        w("220 test ESMTP")
        data_mode, body = False, []
        for raw in self.rfile:
            line = raw.decode().rstrip("\r\n")
            if data_mode:
                if line == ".":
                    self.server.messages.append("\n".join(body))
                    data_mode = False
                    w("250 queued")
                else:
                    body.append(line[1:] if line.startswith("..") else line)
                continue
            cmd = line.upper()
            if cmd.startswith(("EHLO", "HELO")):
                w("250 test")
            elif cmd.startswith(("MAIL", "RCPT")):
                w("250 ok")
            elif cmd == "DATA":
                data_mode = True
                w("354 go ahead")
            elif cmd == "QUIT":
                w("221 bye")
                return
            else:
                w("250 ok")


@pytest.fixture
def smtp_server():
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Smtp)
    srv.messages = []
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


async def test_mailer_delivers_a_real_message_over_smtp(settings, smtp_server):
    settings.smtp_host, settings.smtp_port, settings.smtp_security = "127.0.0.1", smtp_server.server_address[1], "none"
    settings.smtp_from = "EphimerAI <no-reply@example.com>"
    from app.security.emails import key_email

    subject, text, html = key_email("Ada Lovelace", "eph-ABCDE-FGHJK-LMNPQ-RSTUV", "https://example.com")
    await Mailer(settings).send("ada@example.com", subject, text, html)
    msg = emaillib.message_from_string(smtp_server.messages[0], policy=emaillib.policy.default)
    assert msg["To"] == "ada@example.com" and msg["From"] == "EphimerAI <no-reply@example.com>" and msg["Subject"] == "Your EphimerAI access key"
    body = msg.get_body(("plain",)).get_content()
    assert "eph-ABCDE-FGHJK-LMNPQ-RSTUV" in body and "Hi Ada," in body and msg.get_body(("html",)) is not None


async def test_mailer_failures_are_friendly_and_unconfigured_mail_is_reported(settings):
    assert not Mailer(settings).configured
    with pytest.raises(MailError, match="isn't set up"):
        await Mailer(settings).send("a@b.com", "s", "t")
    settings.smtp_host, settings.smtp_port, settings.smtp_security, settings.smtp_from = "127.0.0.1", 1, "none", "x@y.com"
    with pytest.raises(MailError, match="Couldn't send"):
        await Mailer(settings).send("a@b.com", "s", "t")


def test_a_bare_key_that_starts_like_the_prefix_is_not_cut_short():
    bare = "EPH" + "A" * 17
    assert normalize_key(bare) == "eph-EPHAA-AAAAA-AAAAA-AAAAA" == normalize_key("eph-" + bare)
