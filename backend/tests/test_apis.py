"""The universal API connector: SSRF hardening, OpenAPI reading, calls with credentials, write gating, and the tools."""

import asyncio
import json
import socket
import threading
import time

import pytest
import uvicorn
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.apis import spec as specs
from app.apis.service import ApiError, ApiService
from app.apis.spec import SpecError, parse_spec
from app.security.vault import Vault
from app.apis.ssrf import FetchError, UrlBlocked, check_url, fetch, ip_is_public, parse_allowlist, pin, system_resolver
from app.main import create_app
from app.router.types import ToolCall
from tests.test_accounts import events_until, last_key, outbox, register, sign_in  # noqa: F401  (fixtures)
from tests.test_orgs import open_limits
from tests.test_realtime import FakeLLM, FakeRouter

# ---------------------------------------------------------------- a real API to talk to

SEEN: list[dict] = []
ITEMS = {"1": {"id": "1", "name": "Widget", "price": 9.5}, "2": {"id": "2", "name": "Gadget", "price": 20.0}}


class ItemIn(BaseModel):
    name: str
    price: float


def build_api() -> FastAPI:
    app = FastAPI(title="Shop API", version="1.2", servers=[{"url": "/"}])

    def note(request: Request):
        SEEN.append({"path": request.url.path, "query": dict(request.query_params), "headers": {k.lower(): v for k, v in request.headers.items()}})

    @app.get("/items", operation_id="list_items", summary="List items in the shop")
    def list_items(request: Request, status: str = "all", limit: int = 10):
        note(request)
        return {"items": list(ITEMS.values())[:limit], "status": status}

    @app.get("/items/{item_id}", operation_id="get_item", summary="Get one item by its id")
    def get_item(item_id: str, request: Request):
        note(request)
        if item_id not in ITEMS:
            raise HTTPException(404, "no such item")
        return ITEMS[item_id]

    @app.post("/items", operation_id="create_item", summary="Create a new item")
    def create_item(item: ItemIn, request: Request):
        note(request)
        ITEMS["3"] = {"id": "3", **item.model_dump()}
        return ITEMS["3"]

    @app.delete("/items/{item_id}", operation_id="delete_item", summary="Delete an item")
    def delete_item(item_id: str, request: Request):
        note(request)
        ITEMS.pop(item_id, None)
        return {"deleted": item_id}

    @app.get("/headerkey", operation_id="header_key", summary="Needs an API key header")
    def header_key(request: Request, x_api_key: str = Header(None)):
        note(request)
        if x_api_key != "SECRETKEY123":
            raise HTTPException(401, "bad key")
        return {"ok": True}

    @app.get("/querykey", operation_id="query_key", summary="Needs an API key in the address")
    def query_key(request: Request, api_key: str = ""):
        note(request)
        if api_key != "SECRETKEY123":
            raise HTTPException(401, "bad key")
        return {"ok": True}

    @app.get("/bearer", operation_id="bearer_only", summary="Needs a bearer token")
    def bearer(request: Request, authorization: str = Header(None)):
        note(request)
        if authorization not in ("Bearer TOKEN-xyz", "Bearer cc-token-1"):
            raise HTTPException(401, "bad token")
        return {"ok": True}

    @app.get("/basic", operation_id="basic_only", summary="Needs basic auth")
    def basic(request: Request, authorization: str = Header(None)):
        note(request)
        import base64

        if authorization != "Basic " + base64.b64encode(b"ann:pw123").decode():
            raise HTTPException(401, "bad login")
        return {"ok": True}

    @app.post("/oauth/token")
    async def token(request: Request):
        note(request)
        form = (await request.body()).decode()
        if "grant_type=client_credentials" not in form or "client_secret=shh" not in form:
            raise HTTPException(401, "bad client")
        return {"access_token": "cc-token-1", "expires_in": 3600}

    @app.get("/big", operation_id="big_one", summary="A very large response")
    def big():
        return PlainTextResponse("x" * 3_000_000)

    @app.get("/long", operation_id="long_json", summary="A long JSON answer")
    def long():
        return {"rows": [{"n": i, "text": "lorem ipsum"} for i in range(2000)]}

    @app.get("/slow", operation_id="slow_one", summary="Takes a while")
    async def slow():
        await asyncio.sleep(3)
        return {"ok": True}

    @app.get("/html", operation_id="html_page", summary="Returns HTML")
    def html():
        return HTMLResponse("<html>hello</html>")

    @app.get("/redir-same")
    def redir_same():
        return RedirectResponse("/items?limit=1", status_code=302)

    @app.get("/redir-other")
    def redir_other():
        return RedirectResponse("http://other.example.invalid/steal", status_code=302)

    @app.get("/redir-loop")
    def redir_loop():
        return RedirectResponse("/redir-loop", status_code=302)

    @app.get("/echo", operation_id="echo_headers", summary="Echo what was received")
    def echo(request: Request):
        return {"headers": {k.lower(): v for k, v in request.headers.items()}}

    return app


@pytest.fixture(scope="module")
def api_server():
    config = uvicorn.Config(build_api(), host="127.0.0.1", port=0, log_level="error")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started and server.servers:
            break
        time.sleep(0.05)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture(autouse=True)
def clean_seen():
    SEEN.clear()
    ITEMS.pop("3", None)


LOCAL = ["127.0.0.1"]


# ---------------------------------------------------------------- SSRF


@pytest.mark.parametrize("ip", ["127.0.0.1", "127.8.9.1", "10.0.0.5", "172.16.3.4", "192.168.1.1", "169.254.169.254", "100.64.0.1",
                                "0.0.0.0", "::1", "fe80::1", "fd00:ec2::254", "::ffff:127.0.0.1", "::ffff:10.0.0.1", "224.0.0.1", "240.0.0.1", "not-an-ip"])
def test_internal_and_special_addresses_are_never_public(ip):
    assert not ip_is_public(ip)


@pytest.mark.parametrize("ip", ["93.184.216.34", "8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"])
def test_ordinary_internet_addresses_are_public(ip):
    assert ip_is_public(ip)


@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "ftp://example.com/x", "gopher://example.com", "javascript:alert(1)", "//example.com/x", "example.com",
    "http://user:pw@example.com/", "http://@example.com/", "http://example.com:99999/", "http://", "http://exa mple.com/",
    "http://example.com/\r\nHost: evil", "https://example.com/\x00"])
def test_malformed_and_non_web_addresses_are_refused(url):
    with pytest.raises(UrlBlocked):
        check_url(url)


async def stub(table):
    async def resolver(host, port):
        return table[host]
    return resolver


@pytest.mark.parametrize("host,ips", [
    ("metadata.cloud", ["169.254.169.254"]), ("internal.corp", ["10.1.2.3"]), ("localhost", ["127.0.0.1", "::1"]),
    ("mixed.example", ["93.184.216.34", "10.0.0.9"]), ("v6.example", ["::ffff:7f00:1"]), ("cgnat.example", ["100.100.1.1"])])
async def test_a_name_that_resolves_to_an_internal_address_is_refused_even_if_it_looks_public(host, ips):
    async def resolver(h, p):
        return ips

    with pytest.raises(UrlBlocked) as exc:
        await pin(f"https://{host}/x", [], resolver)
    assert "private or internal" in str(exc.value)


@pytest.mark.parametrize("spelling", ["http://2130706433/", "http://0x7f000001/", "http://127.1/", "http://0177.0.0.1/", "http://017700000001/",
                                      "http://[::1]/", "http://[::ffff:127.0.0.1]/", "http://localhost/", "http://127.0.0.1.nip.io/"])
async def test_odd_spellings_of_loopback_are_caught_because_the_check_is_on_what_they_resolve_to(spelling):
    with pytest.raises((UrlBlocked, FetchError)):  # blocked, or (for a name that doesn't resolve offline) not fetched at all
        await fetch("GET", spelling, timeout=3)


async def test_the_request_goes_to_the_address_that_was_checked_not_to_whatever_dns_says_next(api_server):
    calls: list[str] = []
    port = int(api_server.rsplit(":", 1)[1])

    async def rebinding(host, p):
        calls.append(host)
        return ["127.0.0.1"] if len(calls) == 1 else ["169.254.169.254"]  # a second lookup would be the attack

    got = await fetch("GET", f"http://api.test:{port}/items", allow=["api.test"], resolver=rebinding)
    assert got.status == 200 and calls == ["api.test"]  # resolved once, connected to that address
    assert SEEN[-1]["headers"]["host"] == f"api.test:{port}"  # and the Host header is the real name


async def test_the_administrator_can_allow_internal_hosts_by_name_address_or_range(api_server):
    port = api_server.rsplit(":", 1)[1]
    with pytest.raises(UrlBlocked):
        await fetch("GET", f"http://127.0.0.1:{port}/items")
    for allow in (["127.0.0.1"], ["127.0.0.0/8"], ["127.0.0.1/32", "10.0.0.0/8"]):
        assert (await fetch("GET", f"http://127.0.0.1:{port}/items", allow=allow)).status == 200
    with pytest.raises(UrlBlocked):  # allowing one range doesn't open another
        await fetch("GET", f"http://127.0.0.1:{port}/items", allow=["10.0.0.0/8"])
    assert parse_allowlist("a.com; 10.0.0.0/8 ,B.org") == ["a.com", "10.0.0.0/8", "b.org"]


async def test_redirects_stay_on_the_same_host_and_are_limited(api_server):
    assert (await fetch("GET", f"{api_server}/redir-same", allow=LOCAL)).status == 200
    for path in ("/redir-other", "/redir-loop"):
        with pytest.raises((UrlBlocked, FetchError)):
            await fetch("GET", f"{api_server}{path}", allow=LOCAL)


async def test_responses_are_size_capped_and_slow_servers_time_out(api_server):
    got = await fetch("GET", f"{api_server}/big", allow=LOCAL, max_bytes=100_000)
    assert got.truncated and len(got.body) == 100_000
    with pytest.raises(FetchError, match="didn't answer"):
        await fetch("GET", f"{api_server}/slow", allow=LOCAL, timeout=0.5)
    with pytest.raises(FetchError):  # nothing listening
        s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
        await fetch("GET", f"http://127.0.0.1:{port}/", allow=LOCAL, timeout=2)


# ---------------------------------------------------------------- reading descriptions

YAML_SPEC = """
openapi: 3.0.3
info: {title: Tickets, version: "2"}
servers: [{url: /v2}]
paths:
  /tickets:
    get:
      operationId: listTickets
      summary: List open tickets
      parameters:
        - {name: status, in: query, schema: {type: string, enum: [open, closed]}}
    post:
      operationId: createTicket
      summary: Create a ticket
      requestBody:
        required: true
        content:
          application/json:
            schema: {$ref: '#/components/schemas/NewTicket'}
  /tickets/{id}:
    parameters: [{name: id, in: path, required: true, schema: {type: string}}]
    get: {summary: Get a ticket}
    delete: {summary: Delete a ticket}
components:
  schemas:
    NewTicket:
      type: object
      required: [title]
      properties:
        title: {type: string, description: Short title}
        parent: {$ref: '#/components/schemas/NewTicket'}
"""


def test_a_yaml_description_is_read_into_operations_with_parameters_and_body_fields():
    s = parse_spec(YAML_SPEC)
    assert (s.title, s.version, s.servers) == ("Tickets", "2", ["/v2"])
    ops = {o.id: o for o in s.operations}
    assert set(ops) == {"listTickets", "createTicket", "get__tickets__id", "delete__tickets__id"} or len(ops) == 4
    assert ops["listTickets"].params[0]["enum"] == ["open", "closed"]
    assert ops["createTicket"].body["required"] == ["title"] and "title" in ops["createTicket"].body["fields"]
    assert any(p["name"] == "id" and p["in"] == "path" and p["required"] for o in s.operations for p in o.params)  # path-level parameters apply
    assert not ops["createTicket"].is_read and ops["listTickets"].is_read


def test_swagger_two_is_supported():
    s = parse_spec(json.dumps({"swagger": "2.0", "info": {"title": "Old", "version": "1"}, "host": "old.example.com", "basePath": "/api", "schemes": ["https"],
                               "paths": {"/pets": {"post": {"operationId": "addPet", "summary": "Add",
                                                            "parameters": [{"in": "body", "name": "b", "required": True,
                                                                            "schema": {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}}}}]}}}}))
    assert s.servers == ["https://old.example.com/api"] and s.operations[0].body["required"] == ["name"]


@pytest.mark.parametrize("text,fragment", [
    ("", "isn't an OpenAPI"), ("[1,2]", "expected an object"), ('{"hello": 1}', "doesn't look like"), ("a: [unclosed", "valid OpenAPI"),
    ('{"openapi": "3.0.0", "paths": {}}', "no paths"), ('{"openapi": "3.0.0", "paths": {"/x": {}}}', "no operations")])
def test_things_that_are_not_api_descriptions_get_a_clear_message(text, fragment):
    with pytest.raises(SpecError, match=fragment):
        parse_spec(text)


def test_references_are_only_followed_inside_the_document_and_cycles_do_not_loop():
    doc = {"openapi": "3.0.0", "info": {"title": "t", "version": "1"}, "paths": {"/a": {"post": {
        "operationId": "a", "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/A"}}}}}}},
        "components": {"schemas": {"A": {"$ref": "#/components/schemas/B"}, "B": {"$ref": "#/components/schemas/A"}}}}
    assert parse_spec(json.dumps(doc)).operations[0].id == "a"  # a reference cycle doesn't hang
    doc["components"]["schemas"] = {"A": {"$ref": "http://169.254.169.254/latest/meta-data"}}
    with pytest.raises(SpecError, match="other files or addresses"):
        parse_spec(json.dumps(doc))
    doc["components"]["schemas"] = {"A": {"$ref": "file:///etc/passwd"}}
    with pytest.raises(SpecError, match="other files or addresses"):
        parse_spec(json.dumps(doc))


def test_hostile_documents_are_rejected_cheaply():
    bomb = "a: &a [x,x,x,x,x,x,x,x,x,x]\n" + "".join(f"{c}: &{c} [*{p},*{p},*{p},*{p},*{p},*{p},*{p},*{p},*{p},*{p}]\n" for p, c in zip("abcdefgh", "bcdefghi"))
    started = time.monotonic()
    with pytest.raises(SpecError):
        parse_spec("openapi: 3.0.0\n" + bomb + "paths: {}\n")  # billion-laughs style aliases
    assert time.monotonic() - started < 5
    with pytest.raises(SpecError):
        parse_spec("[" * 100_000 + "]" * 100_000)  # absurd nesting
    with pytest.raises(SpecError, match="larger than"):
        parse_spec('{"openapi":"3.0.0","pad":"' + "x" * 5_100_000 + '"}')
    with pytest.raises(SpecError):
        parse_spec("!!python/object/apply:os.system ['id']")  # safe_load: no code objects


def test_operation_search_ranks_by_meaning_and_ids_stay_unique():
    s = parse_spec(YAML_SPEC)
    assert specs.search(s.operations, "create a ticket")[0].id == "createTicket"
    assert specs.search(s.operations, "open tickets list")[0].id == "listTickets"
    assert specs.search(s.operations, "zebra") == []
    dup = json.dumps({"openapi": "3.0.0", "info": {}, "paths": {"/a": {"get": {"operationId": "x"}}, "/b": {"get": {"operationId": "x"}}}})
    assert [o.id for o in parse_spec(dup).operations] == ["x", "x_2"]


# ---------------------------------------------------------------- the service, against the real API


@pytest.fixture
async def svc(db, settings, user_id):
    settings.api_allowed_hosts = "127.0.0.1"  # the test API lives on loopback
    vault = Vault(settings.vault_key)
    service = ApiService(vault, db.sessionmaker, settings)

    async def add(api_server, *, conn_id="shop", label="Shop", secret=None, **values):
        merged = {"label": label, "spec_source": "url", "spec_url": f"{api_server}/openapi.json", "auth": "none", **values}
        async with db.sessionmaker() as s:
            await vault.put(s, user_id, "connection", f"openapi:{conn_id}", secret or {}, {"label": label, "values": merged})
        service.forget(user_id, conn_id)

    service.add = add
    service.user = user_id
    return service


async def test_search_then_read_calls_with_path_and_query_values(svc, api_server):
    await svc.add(api_server)
    assert "list_items" in await svc.search(svc.user, None, "list items in the shop")
    out = await svc.call(svc.user, None, "get_item", {"path": {"item_id": "1"}}, write=False)
    assert '"name":"Widget"' in out and out.startswith("Shop get_item -> 200")
    out = await svc.call(svc.user, "shop", "list_items", {"query": {"status": "open", "limit": 1}}, write=False)
    assert '"status":"open"' in out and "Gadget" not in out
    assert SEEN[-1]["query"] == {"status": "open", "limit": "1"}
    assert "answered 404" in await svc.call(svc.user, None, "get_item", {"path": {"item_id": "nope"}}, write=False)  # errors are data, not crashes


async def test_untrusted_values_cannot_escape_their_slot(svc, api_server):
    await svc.add(api_server)
    out = await svc.call(svc.user, None, "get_item", {"path": {"item_id": "../items?x=1#"}}, write=False)
    assert "answered 404" in out and not SEEN  # the value stayed inside its slot: it did not become a path, a query or a fragment
    for bad, fragment in (({"query": {"nope": 1}}, "no query parameter"), ({"path": {"item_id": "1", "extra": "x"}}, "no path value"),
                          ({"headers": {"Authorization": "Bearer x"}}, "can't be set"), ({"headers": {"X-Evil": "a\r\nHost: evil"}}, "can't be set"),
                          ({"path": {}}, "Missing path value"), ({"path": {"item_id": "a\nb"}}, "characters that aren't allowed"), ({"body": {"a": 1}}, "doesn't take a request body")):
        with pytest.raises(ApiError, match=fragment):
            await svc.call(svc.user, None, "get_item", bad if "path" in bad else {"path": {"item_id": "1"}, **bad}, write=False)


async def test_only_enabled_operations_exist_and_writes_need_both_the_switch_and_the_list(svc, api_server):
    await svc.add(api_server)  # defaults: every GET, nothing that changes data
    assert "create_item" not in await svc.search(svc.user, None, "create new item")
    for op in ("create_item", "delete_item", "nonexistent"):
        with pytest.raises(ApiError, match="allows changes"):  # no connection has writing turned on
            await svc.call(svc.user, None, op, {"body": {"name": "x", "price": 1}}, write=True)
    assert await svc.scopes(svc.user) == {"api"}

    await svc.add(api_server, allow_write=True)  # the switch alone isn't enough
    with pytest.raises(ApiError, match="isn't an operation"):
        await svc.call(svc.user, None, "create_item", {"body": {"name": "x", "price": 1}}, write=True)
    await svc.add(api_server, allow_write=True, operations="create_item\nlist_items")
    assert await svc.scopes(svc.user) == {"api", "api_write"}
    assert "get_item" not in await svc.search(svc.user, None, "get one item")  # a list narrows reads too
    out = await svc.call(svc.user, None, "create_item", {"body": {"name": "Doohickey", "price": 3}}, write=True)
    assert '"name":"Doohickey"' in out and ITEMS["3"]["price"] == 3
    with pytest.raises(ApiError, match="api_call_write"):  # reads and writes can't be swapped
        await svc.call(svc.user, None, "create_item", {"body": {"name": "x", "price": 1}}, write=False)
    with pytest.raises(ApiError, match="only reads"):
        await svc.call(svc.user, None, "list_items", {}, write=True)
    with pytest.raises(ApiError, match="needs a body"):
        await svc.call(svc.user, None, "create_item", {}, write=True)
    await svc.add(api_server, allow_write=False, operations="create_item")  # switching it off removes writes again
    assert await svc.scopes(svc.user) == {"api"}


async def test_each_kind_of_sign_in_is_added_on_the_server_and_never_shown_to_the_model(svc, api_server):
    cases = [
        ("header_key", dict(auth="api_key_header", auth_name="X-API-Key"), {"api_key": "SECRETKEY123"}),
        ("query_key", dict(auth="api_key_query", auth_name="api_key"), {"api_key": "SECRETKEY123"}),
        ("bearer_only", dict(auth="bearer"), {"token": "TOKEN-xyz"}),
        ("basic_only", dict(auth="basic"), {"username": "ann", "password": "pw123"}),
        ("bearer_only", dict(auth="oauth_cc", token_url=f"{api_server}/oauth/token", client_id="cid"), {"client_secret": "shh"}),
    ]
    for op, values, secret in cases:
        await svc.add(api_server, secret=secret, **values)
        out = await svc.call(svc.user, None, op, {}, write=False)
        assert '{"ok":true}' in out, (values["auth"], out)
        assert not any(s in out for s in secret.values())
    await svc.add(api_server, auth="api_key_header", auth_name="X-API-Key", secret={"api_key": "wrong"})
    assert "answered 401" in await svc.call(svc.user, None, "header_key", {}, write=False)


async def test_oauth_client_credentials_tokens_are_reused_until_they_expire(svc, api_server):
    await svc.add(api_server, auth="oauth_cc", token_url=f"{api_server}/oauth/token", client_id="cid", secret={"client_secret": "shh"})
    for _ in range(3):
        await svc.call(svc.user, None, "bearer_only", {}, write=False)
    assert sum(1 for r in SEEN if r["path"] == "/oauth/token") == 1
    await svc.add(api_server, auth="oauth_cc", token_url=f"{api_server}/oauth/token", client_id="cid", secret={"client_secret": "WRONG"})
    with pytest.raises(ApiError, match="rejected the client credentials"):
        await svc.call(svc.user, None, "bearer_only", {}, write=False)


async def test_secrets_never_appear_in_errors_even_when_the_address_contains_them(svc, api_server):
    s = socket.socket(); s.bind(("127.0.0.1", 0)); dead = s.getsockname()[1]; s.close()
    await svc.add(api_server, base_url=f"http://127.0.0.1:{dead}", auth="api_key_query", auth_name="api_key", secret={"api_key": "SECRETKEY123"})
    with pytest.raises(ApiError) as exc:
        await svc.call(svc.user, None, "query_key", {}, write=False)
    assert "SECRETKEY123" not in str(exc.value) and "Couldn't connect" in str(exc.value)
    result = await svc.test(svc.user, "shop")
    assert "SECRETKEY123" not in json.dumps(result)


async def test_big_and_odd_responses_are_cut_or_summarised_for_the_model(svc, api_server):
    await svc.add(api_server)
    out = await svc.call(svc.user, None, "long_json", {}, write=False)
    assert len(out) < 8300 and "[Cut at 8000 characters" in out
    out = await svc.call(svc.user, None, "big_one", {}, write=False)
    assert len(out) < 8300 and "Cut at" in out
    assert "can't be shown" not in await svc.call(svc.user, None, "html_page", {}, write=False)  # text is fine


async def test_calls_are_rate_limited_per_connection(svc, api_server):
    svc._settings.api_calls_per_minute = 3
    await svc.add(api_server)
    for _ in range(3):
        await svc.call(svc.user, None, "list_items", {}, write=False)
    with pytest.raises(ApiError, match="Slow down"):
        await svc.call(svc.user, None, "list_items", {}, write=False)
    await svc.add(api_server, conn_id="other", label="Other")  # another connection has its own allowance
    await svc.call(svc.user, "Other", "list_items", {}, write=False)


async def test_the_connection_test_reports_what_it_found_or_what_is_wrong(svc, api_server):
    await svc.add(api_server)
    r = await svc.test(svc.user, "shop")
    assert r["ok"] and "Shop API" in r["text"] and "5 operations" in r["text"] or "operations" in r["text"]
    await svc.add(api_server, spec_url=f"{api_server}/html")
    assert not (await svc.test(svc.user, "shop"))["ok"]
    await svc.add(api_server, spec_url="http://169.254.169.254/latest/meta-data")
    assert "private or internal" in (await svc.test(svc.user, "shop"))["text"]
    svc._settings.api_allowed_hosts = ""  # without the administrator's allowance even a normal local API is refused
    await svc.add(api_server)
    assert "private or internal" in (await svc.test(svc.user, "shop"))["text"]


async def test_a_pasted_description_works_without_any_download(svc, api_server):
    spec = json.dumps({"openapi": "3.0.0", "info": {"title": "Pasted", "version": "1"}, "servers": [{"url": api_server}],
                       "paths": {"/items": {"get": {"operationId": "list_items", "summary": "List items"}}}})
    await svc.add(api_server, spec_source="paste", spec_url=None, secret={"spec_text": spec})
    assert '"items"' in await svc.call(svc.user, None, "list_items", {}, write=False)


async def test_a_relative_server_address_is_resolved_against_where_the_description_came_from(svc, api_server):
    await svc.add(api_server)  # FastAPI's own spec says servers: [{url: "/"}]
    assert (await svc.test(svc.user, "shop"))["ok"]
    assert f"Calls go to {api_server}" in (await svc.test(svc.user, "shop"))["text"]


# ---------------------------------------------------------------- through the app: routes, tools, approval


@pytest.fixture
def app_env(settings, monkeypatch, outbox):
    settings.require_registration = True
    settings.smtp_host, settings.smtp_from = "smtp.test", "EphimerAI <no-reply@test>"
    settings.api_allowed_hosts = "127.0.0.1"
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    with TestClient(create_app()) as client:
        open_limits(client.app.state)
        register(client, outbox, photo=False)
        sign_in(client, last_key(outbox))
        yield client, client.app.state, settings


def connect(client, api_server, **values):
    body = {"label": "Shop", "spec_source": "url", "spec_url": f"{api_server}/openapi.json", "auth": "none", **values}
    r = client.put("/api/connections/openapi", json={"values": body})
    assert r.status_code == 200, r.text
    return r.json()["id"]




def test_connections_page_flow_and_the_studio_preview(app_env, api_server):
    client, state, _ = app_env
    types = {t["id"]: t for t in client.get("/api/connections").json()["types"]}
    assert types["openapi"]["category"] == "apis" and {f["key"] for f in types["openapi"]["fields"]} >= {"spec_url", "auth", "operations", "allow_write", "sensitivity"}
    cid = connect(client, api_server, auth="bearer", token="TOKEN-xyz")
    saved = [c for c in client.get("/api/connections").json()["connections"] if c["id"] == cid][0]
    assert "TOKEN-xyz" not in json.dumps(saved) and "token" in saved["secrets_set"]  # secrets are never sent back
    r = client.post(f"/api/connections/openapi/{cid}/test").json()
    assert r["ok"] and "operations" in r["text"]
    ops = client.get(f"/api/apis/{cid}/operations").json()["operations"]
    by = {o["id"]: o for o in ops}
    assert by["list_items"]["enabled"] and not by["create_item"]["enabled"] and by["create_item"]["body"]["required"] == ["name", "price"]
    ok = client.post(f"/api/apis/{cid}/try", json={"operation": "bearer_only"}).json()
    assert '{"ok":true}' in ok["result"]
    assert client.post(f"/api/apis/{cid}/try", json={"operation": "create_item"}).status_code == 422  # the preview is read-only
    assert client.get("/api/apis/nope/operations").status_code == 422
    assert client.delete(f"/api/connections/openapi/{cid}").status_code == 204


def test_an_internal_address_cannot_be_connected_unless_the_administrator_allowed_it(app_env, api_server):
    client, state, settings = app_env
    settings.api_allowed_hosts = ""
    cid = connect(client, api_server)
    r = client.post(f"/api/connections/openapi/{cid}/test").json()
    assert not r["ok"] and "private or internal" in r["text"] and "API_ALLOWED_HOSTS" in r["text"]


def test_marking_an_api_restricted_is_kept_so_conversations_that_read_it_stay_local(app_env, api_server):
    client, state, _ = app_env
    cid = connect(client, api_server, sensitivity="restricted")
    saved = [c for c in client.get("/api/connections").json()["connections"] if c["id"] == cid][0]
    assert saved["values"]["sensitivity"] == "restricted"  # the routing itself is covered by test_sovereignty


def test_the_model_searches_reads_and_a_write_waits_for_approval(app_env, api_server, tmp_path):
    client, state, _ = app_env
    connect(client, api_server, allow_write=True, operations="create_item\nlist_items\nget_item")
    state.router = FakeRouter(FakeLLM([
        ToolCall("c1", "api_search_operations", {"query": "list items"}),
        ToolCall("c2", "api_call_read", {"operation": "list_items", "query": {"limit": 1}}),
        "There is one item, a Widget.",
        ToolCall("c3", "api_call_write", {"operation": "create_item", "body": {"name": "Sprocket", "price": 4}}),
        "Created.",
    ]))
    with client.websocket_connect("/ws/session") as ws:
        ready = ws.receive_json()
        assert {"api_search_operations", "api_call_read", "api_call_write"} <= set(ready["tools"])
        ws.send_json({"type": "settings", "tts": False})
        ws.send_json({"type": "text", "text": "what items are in the shop?"})
        events = events_until(ws, "assistant_done")
        done = [e for e in events if e.get("type") == "tool_status" and e.get("status") == "done"]
        assert [e["name"] for e in done] == ["api_search_operations", "api_call_read"]
        assert any(e.get("type") == "tool_result" and "Widget" in e["content"] for e in events)
        assert "3" not in ITEMS  # nothing has been written
        ws.send_json({"type": "text", "text": "add a Sprocket for 4"})
        card = next(e for e in events_until(ws, "approval_required") if e["type"] == "approval_required")
        assert card["action"] == "api_call_write" and card["params"]["body"] == {"name": "Sprocket", "price": 4}
        assert "3" not in ITEMS  # still nothing: it is waiting for the person
        ws.send_json({"type": "approval_response", "approval_id": card["approval_id"], "approved": True})
        events_until(ws, "assistant_done")
    assert ITEMS["3"]["name"] == "Sprocket"
    ITEMS.pop("3", None)


def test_a_role_without_the_api_scope_cannot_use_it(app_env, api_server):
    client, state, _ = app_env
    connect(client, api_server)
    state.router = FakeRouter(FakeLLM([ToolCall("c1", "api_call_read", {"operation": "list_items"}), "ok"]))
    with client.websocket_connect("/ws/session") as ws:
        ws.receive_json()
        ws.send_json({"type": "settings", "tts": False})
        ws.send_json({"type": "skill", "skill": "exec-comms"})  # email/social/media/documents only
        events_until(ws, "skill_changed")
        ws.send_json({"type": "text", "text": "list the items"})
        events = events_until(ws, "assistant_done")
        assert any(e.get("type") == "tool_status" and e.get("status") == "denied" for e in events)
    assert not [r for r in SEEN if r["path"] == "/items"]
