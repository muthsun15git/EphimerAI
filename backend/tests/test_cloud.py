import io
import time
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from app.cloud.base import CloudError, clean_path
from app.cloud.convert import render
from app.main import create_app
from tests.fake_cloud import DOCX, GDOC, FakeCloud
from tests.test_docs import FakeEmbedder, make_docx


@pytest.fixture
def env(settings, monkeypatch):
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    fake = FakeCloud()
    with TestClient(create_app()) as client:
        state = client.app.state
        state.cloud._transport = fake.transport()
        state.docs._contextual = False

        async def embedder(_uid):
            return FakeEmbedder()

        state.docs._embedder_factory = embedder
        client.post("/api/auth/login", json={"code": "letmein"})
        yield client, state, fake


GOOGLE = {"label": "Company Drive", "client_id": "cid.apps.googleusercontent.com", "client_secret": "gsecret", "folder": "Finance", "sync": "daily"}
ONEDRIVE = {"label": "SharePoint Finance", "tenant_id": "tenant-1", "client_id": "app-1", "client_secret": "msecret",
            "source": "sharepoint", "site_url": "https://contoso.sharepoint.com/sites/finance", "sync": "manual"}


def connect(client, type_id, values, code="good-code"):
    """Save a connection, run the browser sign-in round trip, and return its id."""
    conn = client.put(f"/api/connections/{type_id}", json={"values": values}).json()
    redirect = client.get(f"/api/connections/{type_id}/{conn['id']}/connect", follow_redirects=False)
    assert redirect.status_code == 303
    auth = urlparse(redirect.headers["location"])
    params = {k: v[0] for k, v in parse_qs(auth.query).items()}
    done = client.get("/api/connections/oauth/callback", params={"code": code, "state": params["state"]}, follow_redirects=False)
    return conn["id"], auth, params, done


def settle(client, state):
    client.portal.call(state.cloud.wait_idle)
    client.portal.call(state.docs.wait_idle)


# ---------------------------------------------------------------- helpers


def test_clean_path_blocks_traversal_and_junk():
    assert clean_path("Reports\\2026//q3.docx") == "Reports/2026/q3.docx"
    for bad in ("", "../secrets.txt", "a/../../b", "x/./y", "a:b.txt", "bad|name.md"):
        with pytest.raises(CloudError):
            clean_path(bad)


def test_render_text_docx_and_xlsx_round_trip():
    from docx import Document
    from openpyxl import load_workbook

    assert render("n.md", "# Hi") == b"# Hi"
    doc = Document(io.BytesIO(render("r.docx", "# Title\n\nA paragraph.\n- one\n- two\n| a | b |\n|---|---|\n| 1 | 2 |")))
    assert [p.text for p in doc.paragraphs if p.text][:2] == ["Title", "A paragraph."]
    assert doc.tables[0].cell(1, 1).text == "2"
    ws = load_workbook(io.BytesIO(render("t.xlsx", "name,qty\nbolt,12\nnut,3.5"))).active
    assert [c.value for c in ws[2]] == ["bolt", 12] and ws["B3"].value == 3.5
    with pytest.raises(Exception, match="Can't create"):
        render("x.exe", "no")


# ---------------------------------------------------------------- Google Drive


def test_google_sign_in_requests_least_privilege_and_uses_pkce(env):
    client, state, fake = env
    cid, auth, params, done = connect(client, "google_drive", GOOGLE)
    assert auth.netloc == "accounts.google.com"
    assert params["scope"] == "https://www.googleapis.com/auth/drive.readonly"  # read-only unless writing is allowed
    assert params["code_challenge_method"] == "S256" and params["access_type"] == "offline"
    assert params["redirect_uri"] == "http://testserver/api/connections/oauth/callback"
    assert done.headers["location"].startswith("/connections/?connected=google_drive")
    assert "ada%40gmail.com" in done.headers["location"]

    conn = client.get("/api/connections").json()["connections"][0]
    assert conn["oauth"] == {"account": "ada@gmail.com", "authorized": True, "write": False}
    assert "at-1" not in str(client.get("/api/connections").json()) and "gsecret" not in str(client.get("/api/connections").json())
    test = client.post(f"/api/connections/google_drive/{cid}/test").json()
    assert test["ok"] and test["level"] == "verified" and "ada@gmail.com" in test["text"]

    # a stale or replayed link is refused
    _, _, _, replay = connect(client, "google_drive", {**GOOGLE, "label": "Other"}, code="wrong-code")
    assert "error=" in replay.headers["location"] and "refused" in replay.headers["location"]


def test_google_sync_add_update_remove_and_export(env):
    client, state, fake = env
    fin = fake.g_folder("Finance")
    sub = fake.g_folder("2026", fin)
    fake.g_file("policy.md", "# Policy\n\nMeals are 60 dollars.", fin, "text/markdown")
    budget = fake.g_file("budget.csv", "item,cost\nlaptops,9000", sub, "text/csv")
    fake.g_file("logo.png", b"\x89PNG", fin, "image/png")                # unsupported: skipped
    fake.g_file("elsewhere.md", "# Other\n\nnot in Finance", "root")      # outside the configured folder
    fake.g_file("Roadmap", make_docx(), fin, GDOC)                        # Google-native Doc, exported to .docx
    cid, *_ = connect(client, "google_drive", GOOGLE)
    settle(client, state)  # the sign-in itself started the first sync

    docs = {d["title"]: d for d in client.get("/api/documents").json()["documents"]}
    assert set(docs) == {"policy.md", "budget.csv", "Roadmap.docx"} and all(d["status"] == "ready" for d in docs.values())
    assert docs["budget.csv"]["source"] == f"google_drive:{cid}"
    sync = client.get("/api/connections").json()["connections"][0]["sync"]
    assert sync["state"] == "done" and sync["added"] == 3 and sync["files"] == 3 and not sync["errors"]

    # nothing changed: nothing re-downloaded or re-indexed
    before = len(fake.requests)
    assert client.post(f"/api/connections/google_drive/{cid}/sync").json() == {"started": True}
    settle(client, state)
    sync = client.get("/api/connections").json()["connections"][0]["sync"]
    assert sync["unchanged"] == 3 and sync["added"] == 0 and sync["updated"] == 0
    assert not [r for r in fake.requests[before:] if r.url.params.get("alt") == "media"]

    # one file edited, one deleted
    fake.g_edit(budget, "item,cost\nlaptops,12000")
    del fake.g[next(k for k, v in fake.g.items() if v["name"] == "policy.md")]
    client.post(f"/api/connections/google_drive/{cid}/sync")
    settle(client, state)
    sync = client.get("/api/connections").json()["connections"][0]["sync"]
    assert (sync["updated"], sync["removed"], sync["unchanged"]) == (1, 1, 1)
    titles = {d["title"] for d in client.get("/api/documents").json()["documents"]}
    assert titles == {"budget.csv", "Roadmap.docx"}
    hit = client.post("/api/documents/search", json={"query": "laptops", "source": "google_drive"}).json()["passages"]
    assert hit and "12000" in hit[0]["text"]


def test_deleting_a_connection_removes_what_it_synced(env):
    client, state, fake = env
    fin = fake.g_folder("Finance")
    fake.g_file("a.md", "# A\n\nalpha", fin)
    cid, *_ = connect(client, "google_drive", GOOGLE)
    settle(client, state)
    assert len(client.get("/api/documents").json()["documents"]) == 1
    client.delete(f"/api/connections/google_drive/{cid}")
    assert client.get("/api/documents").json()["documents"] == []


def test_tokens_refresh_and_revocation_is_reported(env):
    client, state, fake = env
    fake.g_folder("Finance")
    cid, *_ = connect(client, "google_drive", GOOGLE)
    settle(client, state)

    # expire the access token: the next call refreshes it and keeps working
    uid = user_id(client)

    async def expire():
        secret, meta = await state.cloud._load(uid, "google_drive", cid)
        secret["oauth"]["expires_at"] = time.time() - 10
        await state.cloud._save(uid, "google_drive", cid, secret, meta)

    client.portal.call(expire)
    assert client.post(f"/api/connections/google_drive/{cid}/test").json()["ok"]
    assert [f["grant_type"] for f in fake.token_forms] == ["authorization_code", "refresh_token"]
    assert fake.requests[-1].headers["authorization"] == "Bearer at-refreshed-2"

    # the user revokes access at Google: reported plainly, with a way forward
    fake.revoked = True
    res = client.post(f"/api/connections/google_drive/{cid}/test").json()
    assert not res["ok"] and "Reconnect" in res["text"]
    assert client.post(f"/api/connections/google_drive/{cid}/sync").status_code == 409


def test_editing_permissions_requires_signing_in_again_but_other_edits_do_not(env):
    client, state, fake = env
    cid, *_ = connect(client, "google_drive", GOOGLE)
    kept = client.put("/api/connections/google_drive", json={"id": cid, "values": {**GOOGLE, "client_secret": "", "sync": "hourly"}}).json()
    assert kept["oauth"]["authorized"] and kept["values"]["sync"] == "hourly"  # blank secret kept; sign-in kept
    widened = client.put("/api/connections/google_drive", json={"id": cid, "values": {**GOOGLE, "client_secret": "", "allow_write": True}}).json()
    assert widened["oauth"] is None  # broader permission: must consent again
    assert client.post(f"/api/connections/google_drive/{cid}/test").json()["level"] == "unauthorized"


def test_connect_needs_saved_app_credentials_and_valid_type(env):
    client, state, fake = env
    assert client.get("/api/connections/postgres/x/connect", follow_redirects=False).status_code == 404
    pg = client.put("/api/connections/onedrive", json={"values": {**ONEDRIVE, "client_secret": "s"}}).json()
    client.put("/api/connections/onedrive", json={"id": pg["id"], "values": {**ONEDRIVE}})
    assert client.get("/api/connections/oauth/callback", params={"code": "x", "state": "nope"}, follow_redirects=False).headers["location"].startswith("/connections/?error=")
    assert "cancelled" in client.get("/api/connections/oauth/callback", params={"error": "access_denied"}, follow_redirects=False).headers["location"]


# ---------------------------------------------------------------- OneDrive / SharePoint


def test_onedrive_sharepoint_sign_in_sync_and_scheduler(env):
    client, state, fake = env
    fake.m_file("Reports/q3.md", "# Q3\n\nRevenue grew 12 percent.")
    fake.m_file("Reports/2026/plan.txt", "Hiring plan: four engineers.")
    fake.m_file("scan.jpg", b"\xff\xd8")
    cid, auth, params, done = connect(client, "onedrive", ONEDRIVE)
    assert "tenant-1" in auth.path and "Sites.Read.All" in params["scope"] and "ReadWrite" not in params["scope"]
    assert "offline_access" in params["scope"]
    assert client.post(f"/api/connections/onedrive/{cid}/test").json()["text"] == "Signed in as ada@contoso.com."
    settle(client, state)
    assert {d["title"] for d in client.get("/api/documents").json()["documents"]} == {"q3.md", "plan.txt"}
    assert any("/sites/site-1/drive" in str(r.url) for r in fake.requests)  # SharePoint library, not personal OneDrive
    assert client.get("/api/connections").json()["connections"][0]["sync"]["added"] == 2

    # scheduled sync: only connections with a schedule that is overdue
    fake.m_file("Reports/late.md", "# Late\n\nfiled yesterday")
    client.portal.call(state.cloud._sync_due)
    settle(client, state)
    assert len(client.get("/api/documents").json()["documents"]) == 2  # sync=manual: untouched
    client.put("/api/connections/onedrive", json={"id": cid, "values": {**ONEDRIVE, "client_secret": "", "sync": "hourly"}})
    client.portal.call(state.cloud._sync_due)
    settle(client, state)
    assert len(client.get("/api/documents").json()["documents"]) == 2  # hourly, but synced moments ago: not due

    from datetime import UTC, datetime, timedelta
    uid = user_id(client)
    two_hours_ago = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    client.portal.call(lambda: state.cloud._update_meta(uid, "onedrive", cid, sync={"state": "done", "at": two_hours_ago}))
    client.portal.call(state.cloud._sync_due)
    settle(client, state)
    assert len(client.get("/api/documents").json()["documents"]) == 3
    runs = len(fake.requests)
    client.portal.call(state.cloud._sync_due)  # just synced: not due again
    settle(client, state)
    assert len(fake.requests) == runs


# ---------------------------------------------------------------- write-back (service level)


def user_id(client):
    return client.get("/api/auth/me").json()["user_id"]


def test_write_back_google_creates_inside_the_folder_and_never_overwrites_silently(env):
    client, state, fake = env
    fake.g_folder("Finance")
    cid, *_ = connect(client, "google_drive", {**GOOGLE, "allow_write": True})
    assert client.get("/api/connections").json()["connections"][0]["oauth"]["write"] is True
    uid = user_id(client)

    written, label = client.portal.call(state.cloud.write, uid, None, "Reports/summary.md", "# Summary\n\nAll good.", False)
    assert label == "Company Drive" and written.path == "Reports/summary.md"
    folders = {v["name"]: v for v in fake.g.values() if v["mimeType"].endswith("folder")}
    stored = next(v for v in fake.g.values() if v["name"] == "summary.md")
    assert stored["data"] == b"# Summary\n\nAll good."
    assert stored["parents"] == [folders["Reports"]["id"]] and folders["Reports"]["parents"] == [folders["Finance"]["id"]]  # under Finance/Reports

    with pytest.raises(CloudError, match="already exists"):
        client.portal.call(state.cloud.write, uid, None, "Reports/summary.md", "new", False)
    assert stored["data"] == b"# Summary\n\nAll good."
    client.portal.call(state.cloud.write, uid, "company", "Reports/summary.md", "# Revised", True)
    assert stored["data"] == b"# Revised"
    assert len([v for v in fake.g.values() if v["name"] == "summary.md"]) == 1  # replaced, not duplicated

    docx, _ = client.portal.call(state.cloud.write, uid, None, "Reports/memo.docx", "# Memo\n\nHello", False)
    from docx import Document
    assert Document(io.BytesIO(next(v for v in fake.g.values() if v["name"] == "memo.docx")["data"])).paragraphs[0].text == "Memo"

    for bad in ("../escape.md", "x/../../y.md"):
        with pytest.raises(CloudError):
            client.portal.call(state.cloud.write, uid, None, bad, "x", False)
    settle(client, state)
    assert "summary.md" in {d["title"] for d in client.get("/api/documents").json()["documents"]}  # the new file is searchable


def test_write_back_requires_permission_at_both_levels(env):
    client, state, fake = env
    fake.g_folder("Finance")
    connect(client, "google_drive", GOOGLE)  # allow_write off
    uid = user_id(client)
    assert client.portal.call(state.cloud.scopes, uid) == {"cloud"}  # browse/sync yes, write no
    with pytest.raises(CloudError, match="allows writing"):
        client.portal.call(state.cloud.write, uid, None, "a.md", "x", False)
    assert not [r for r in fake.requests if r.method in ("POST", "PUT", "PATCH") and "oauth" not in str(r.url) and "token" not in str(r.url)]


def test_write_back_onedrive_conflict_and_size_limit(env):
    client, state, fake = env
    connect(client, "onedrive", {**ONEDRIVE, "allow_write": True, "folder": "Reports"})
    uid = user_id(client)
    w, _ = client.portal.call(state.cloud.write, uid, None, "2026/notes.txt", "hello", False)
    assert fake.m["Reports/2026/notes.txt"]["data"] == b"hello" and w.web_url.endswith("notes.txt")
    with pytest.raises(CloudError, match="already exists"):
        client.portal.call(state.cloud.write, uid, None, "2026/notes.txt", "again", False)
    client.portal.call(state.cloud.write, uid, None, "2026/notes.txt", "again", True)
    assert fake.m["Reports/2026/notes.txt"]["data"] == b"again"
    with pytest.raises(CloudError, match="4 MB"):
        client.portal.call(state.cloud.write, uid, None, "big.txt", "x" * (5 * 1024 * 1024), False)


def test_connection_picker_disambiguates(env):
    client, state, fake = env
    fake.g_folder("Finance")
    connect(client, "google_drive", {**GOOGLE, "allow_write": True})
    connect(client, "onedrive", {**ONEDRIVE, "allow_write": True})
    uid = user_id(client)
    with pytest.raises(CloudError, match="Which connection"):
        client.portal.call(state.cloud.write, uid, None, "a.md", "x", False)
    with pytest.raises(CloudError, match="No connection matches"):
        client.portal.call(state.cloud.write, uid, "dropbox", "a.md", "x", False)
    w, label = client.portal.call(state.cloud.write, uid, "sharepoint", "a.md", "x", False)
    assert label == "SharePoint Finance"
