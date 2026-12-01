"""ERP adapters (SAP, Oracle Fusion, Dynamics 365) through the real MCP server process and a fake upstream."""

import json

import pytest

from app.connectors.manager import ConnectorError
from app.router.types import ToolCall
from tests.test_connectors import ERP_CREDS, client, upstream  # noqa: F401  (fixtures)
from tests.test_realtime import FakeLLM, FakeRouter, collect

SAP = {"label": "SAP Prod", "system": "s4_cloud", "auth": "basic", "username": "sapuser", "password": "sappass"}
SAP_OAUTH = {"label": "SAP Cloud", "system": "s4_cloud", "auth": "oauth_client", "client_id": "sap-id", "client_secret": "sap-secret"}
FUSION = {"label": "Fusion", "auth": "basic", "username": "fususer", "password": "fuspass"}
FUSION_OAUTH = {"label": "Fusion Cloud", "auth": "oauth_jwt", "client_id": "fus-id", "client_secret": "fus-secret", "scope": "urn:opc:resource:consumer::all"}


@pytest.fixture(autouse=True)
def ms_authority(monkeypatch, upstream):  # noqa: F811
    """Point Microsoft's sign-in at the fake (the authority isn't a form field in production)."""
    monkeypatch.setattr("app.connectors.erp_profiles.MS_AUTHORITY", f"{upstream.url}/ms")


def dyn(upstream, product, **extra):  # noqa: F811
    env = {"dataverse": f"{upstream.url}/dv", "finops": f"{upstream.url}/fo", "business_central": f"{upstream.url}/bc"}[product]
    return {"label": {"dataverse": "Dataverse", "finops": "FinOps", "business_central": "BC"}[product], "product": product,
            "environment_url": env, "tenant_id": "tenant-1", "client_id": "ms-id", "client_secret": "ms-secret", **extra}


def save(client, type_id, values, **extra):  # noqa: F811
    r = client.put(f"/api/connections/{type_id}", json={"values": {**values, **extra}})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def probe(client, type_id, cid):  # noqa: F811
    return client.post(f"/api/connections/{type_id}/{cid}/test").json()


def call(client, tool, args):  # noqa: F811
    uid = client.get("/api/auth/me").json()["user_id"]
    return json.loads(client.portal.call(client.app.state.connectors.call, uid, "erp", tool, args))


def fails(client, tool, args, contains):  # noqa: F811
    uid = client.get("/api/auth/me").json()["user_id"]
    with pytest.raises(ConnectorError) as exc:
        client.portal.call(client.app.state.connectors.call, uid, "erp", tool, args)
    assert contains.lower() in exc.value.message.lower(), exc.value.message
    return exc.value.message


def status(client, kind, ident, **extra):  # noqa: F811
    return call(client, "get_inventory_or_order_status", {"kind": kind, "identifier": ident, **extra})


# ---------------------------------------------------------------- SAP


def test_sap_basic_lookup_uses_odata_root_and_strips_noise(client, upstream):  # noqa: F811
    cid = save(client, "sap", SAP, base_url=upstream.url)
    res = probe(client, "sap", cid)
    assert res["ok"] and res["level"] == "verified" and "sapuser" in res["text"]
    upstream.log.clear()
    out = status(client, "order", "5001")
    assert out["records"] == [{"SalesOrder": "5001", "OverallSDProcessStatus": "B", "TotalNetAmount": "1200.00"}]  # no __metadata / nested
    assert upstream.find("SAP_GET")[0][1] == "API_SALES_ORDER_SRV/A_SalesOrder"  # host URL + default OData root
    stock = status(client, "inventory", "MAT-1")
    assert stock["records"][0]["MatlWrhsStkQtyInMatBaseUnit"] == "42"
    assert "sappass" not in json.dumps(client.get("/api/connections").json())


def test_sap_entity_overrides_and_odata_root(client, upstream):  # noqa: F811
    cid = save(client, "sap", SAP, base_url=upstream.url, order_entity="API_SALES_ORDER_SRV/A_Forbidden")
    fails(client, "get_inventory_or_order_status", {"kind": "order", "identifier": "1"}, "role permissions")
    bad_root = save(client, "sap", {**SAP, "label": "Wrong root"}, base_url=upstream.url, odata_root="/nope")
    fails(client, "get_inventory_or_order_status", {"kind": "order", "identifier": "1", "connection": "Wrong root"}, "not found")


def test_sap_oauth_client_credentials_token_is_fetched_cached_and_refetched_on_edit(client, upstream):  # noqa: F811
    cid = save(client, "sap", SAP_OAUTH, base_url=upstream.url, token_url=f"{upstream.url}/sap/oauth/token")
    assert probe(client, "sap", cid)["ok"]
    tokens = lambda: [e for e in upstream.log if e[0] == "TOKEN" and e[1] == "/sap/oauth/token"]  # noqa: E731
    before = len(tokens())
    assert status(client, "order", "5001")["records"]
    assert status(client, "inventory", "MAT-1")["records"]
    assert len(tokens()) == before  # cached bearer token reused
    assert tokens()[-1][2]["grant_type"] == "client_credentials"
    client.put("/api/connections/sap", json={"id": cid, "values": {**SAP_OAUTH, "client_secret": "", "base_url": upstream.url,
                                                                       "token_url": f"{upstream.url}/sap/oauth/token", "sap_client": "100"}})
    status(client, "order", "5001")
    assert len(tokens()) == before + 1  # edited connection: token not reused


def test_wrong_oauth_secret_reports_a_fixable_message(client, upstream):  # noqa: F811
    cid = save(client, "sap", {**SAP_OAUTH, "client_secret": "nope"}, base_url=upstream.url, token_url=f"{upstream.url}/sap/oauth/token")
    res = probe(client, "sap", cid)
    assert not res["ok"] and res["level"] == "unauthorized" and "access token" in res["text"] and "nope" not in json.dumps(res)


def test_wrong_basic_password_is_unauthorized(client, upstream):  # noqa: F811
    cid = save(client, "sap", {**SAP, "password": "bad"}, base_url=upstream.url)
    res = probe(client, "sap", cid)
    assert not res["ok"] and res["level"] == "unauthorized"


# ---------------------------------------------------------------- Oracle Fusion


def test_fusion_lookup_filters_resources_and_hides_links(client, upstream):  # noqa: F811
    cid = save(client, "oracle_fusion", FUSION, base_url=upstream.url)
    res = probe(client, "oracle_fusion", cid)
    assert res["ok"] and "fususer" in res["text"]
    upstream.log.clear()
    stock = status(client, "inventory", "A-1")
    assert stock["records"] == [{"ItemNumber": "A-1", "OrganizationCode": "M1", "PrimaryUOMQuantity": 17}]  # "links" removed
    get = upstream.find("FUSION_GET")[0]
    assert get[1] == "fscmRestApi/inventoryOnhandBalances" and get[2]["q"] == "ItemNumber='A-1'" and get[2]["onlyData"] == "true"
    assert status(client, "order", "7001")["records"][0]["StatusCode"] == "OPEN"
    hcm = call(client, "query_erp_entity", {"entity": "hcm:workers", "filters": {"PersonNumber": "E1"}, "fields": ["DisplayName"]})
    assert hcm["records"][0]["DisplayName"] == "Ada Lovelace" and upstream.find("FUSION_GET")[-1][1] == "hcmRestApi/workers"
    assert upstream.find("FUSION_GET")[-1][2]["fields"] == "DisplayName"


def test_fusion_errors_are_specific(client, upstream):  # noqa: F811
    cid = save(client, "oracle_fusion", FUSION, base_url=upstream.url)
    fails(client, "query_erp_entity", {"entity": "restricted"}, "role permissions")
    fails(client, "query_erp_entity", {"entity": "nothing"}, "not found")
    fails(client, "query_erp_entity", {"entity": "xyz:workers"}, "unknown fusion api family")
    fails(client, "query_erp_entity", {"entity": "workers", "filters": {"Name": "O'Neil"}}, "raw_filter")
    wrong_ver = save(client, "oracle_fusion", {**FUSION, "label": "Old"}, base_url=upstream.url, api_version="1.0")
    res = probe(client, "oracle_fusion", wrong_ver)
    assert not res["ok"] and "REST API version 1.0" in res["text"]
    bad = save(client, "oracle_fusion", {**FUSION, "label": "Bad", "password": "x"}, base_url=upstream.url)
    assert probe(client, "oracle_fusion", bad)["level"] == "unauthorized"


def test_fusion_oauth_uses_scope_and_bearer(client, upstream):  # noqa: F811
    cid = save(client, "oracle_fusion", FUSION_OAUTH, base_url=upstream.url, token_url=f"{upstream.url}/idcs/oauth2/v1/token")
    assert probe(client, "oracle_fusion", cid)["ok"]
    token = [e for e in upstream.log if e[0] == "TOKEN" and e[1] == "/idcs/oauth2/v1/token"][-1]
    assert token[2]["scope"] == "urn:opc:resource:consumer::all"
    assert status(client, "inventory", "A-1")["records"]


# ---------------------------------------------------------------- Dynamics 365


def test_dataverse_whoami_lookup_and_token_scope(client, upstream):  # noqa: F811
    cid = save(client, "dynamics365", dyn(upstream, "dataverse"))
    res = probe(client, "dynamics365", cid)
    assert res["ok"] and "u-123" in res["text"]
    token = [e for e in upstream.log if e[0] == "TOKEN" and e[1] == "/ms/tenant-1/oauth2/v2.0/token"][-1]
    assert token[2]["scope"] == f"{upstream.url}/dv/.default"  # scoped to this environment
    stock = status(client, "inventory", "P-1")
    assert stock["records"] == [{"productnumber": "P-1", "name": "Widget", "quantityonhand": 120}]  # no @odata.etag
    assert upstream.find("DV_GET")[-1][2]["$filter"] == "productnumber eq 'P-1'"
    assert status(client, "order", "ORD-9")["records"][0]["totalamount"] == 5000.0
    fails(client, "query_erp_entity", {"entity": "systemusers"}, "role permissions")
    fails(client, "query_erp_entity", {"entity": "ghosts"}, "not found")


def test_finops_needs_a_stock_entity_then_works(client, upstream):  # noqa: F811
    cid = save(client, "dynamics365", dyn(upstream, "finops"))
    assert probe(client, "dynamics365", cid)["ok"]
    assert status(client, "order", "SO-100")["records"][0]["OrderingCustomerAccountNumber"] == "C-1"
    fails(client, "get_inventory_or_order_status", {"kind": "inventory", "identifier": "ITEM-5"}, "stock (on-hand) entity")
    save(client, "dynamics365", dyn(upstream, "finops", label="FinOps 2"), inventory_entity="OnHandCustom")
    out = status(client, "inventory", "ITEM-5", connection="FinOps 2")
    assert out["records"] == [{"ItemNumber": "ITEM-5", "AvailPhysical": 9}]


def test_business_central_resolves_the_company_and_lists_choices(client, upstream):  # noqa: F811
    cid = save(client, "dynamics365", dyn(upstream, "business_central"))
    res = probe(client, "dynamics365", cid)
    assert not res["ok"] and "CRONUS USA" in res["text"] and "Fabrikam" in res["text"]  # two companies: must choose
    ok = save(client, "dynamics365", dyn(upstream, "business_central", label="BC CRONUS"), bc_company="cronus usa")
    assert probe(client, "dynamics365", ok)["ok"]
    stock = status(client, "inventory", "1896-S", connection="BC CRONUS")
    assert stock["records"][0]["inventory"] == 33
    assert upstream.find("BC_GET")[-1][1] == "co-1"  # the chosen company's id is in the path
    assert status(client, "order", "S-ORD101", connection="BC CRONUS")["records"][0]["status"] == "Open"


def test_dynamics_bad_secret_and_tenant(client, upstream):  # noqa: F811
    cid = save(client, "dynamics365", dyn(upstream, "dataverse", client_secret="wrong"))
    res = probe(client, "dynamics365", cid)
    assert not res["ok"] and res["level"] == "unauthorized" and "wrong" not in json.dumps(res)


# ---------------------------------------------------------------- drafting: approval-gated and per-connection


def test_creating_documents_is_off_unless_the_connection_allows_it(client, upstream):  # noqa: F811
    save(client, "dynamics365", dyn(upstream, "dataverse"))  # allow_create not ticked
    state = client.app.state
    uid = client.get("/api/auth/me").json()["user_id"]
    assert "erp" in client.portal.call(state.connectors.connected, uid)
    assert "erp_create" not in client.portal.call(state.connectors.connected, uid)
    fails(client, "create_erp_draft_document", {"document_type": "quotes", "fields": {"name": "Q"}}, "allows creating documents")
    assert not upstream.find("DV_POST")

    save(client, "dynamics365", dyn(upstream, "dataverse", label="Dataverse 2"), allow_create=True)
    assert "erp_create" in client.portal.call(state.connectors.connected, uid)
    # only the connection that allows it is a candidate; the other one isn't offered
    out = call(client, "create_erp_draft_document", {"document_type": "quotes", "fields": {"name": "Quote for Acme"}})
    assert out["created"] and out["record"]["statecode"] == 0 and out["record"]["name"] == "Quote for Acme"
    assert upstream.find("DV_POST")[-1][3] == "return=representation"


def test_every_erp_creates_as_a_draft_through_its_own_api(client, upstream):  # noqa: F811
    save(client, "sap", SAP, base_url=upstream.url, allow_create=True)
    save(client, "oracle_fusion", FUSION, base_url=upstream.url, allow_create=True)
    save(client, "dynamics365", dyn(upstream, "business_central", bc_company="CRONUS"), allow_create=True)
    sap = call(client, "create_erp_draft_document", {"document_type": "API_SALES_ORDER_SRV/A_SalesOrder", "fields": {"SoldToParty": "C1"}, "connection": "SAP Prod"})
    assert sap["record"]["SalesOrder"] == "5002" and upstream.find("SAP_POST")[-1][2] == {"SoldToParty": "C1"}  # CSRF handshake worked
    fus = call(client, "create_erp_draft_document", {"document_type": "invoices", "fields": {"InvoiceNumber": "INV-9"}, "connection": "fusion"})
    assert fus["record"]["InvoiceStatus"] == "Incomplete" and "links" not in fus["record"]
    bc = call(client, "create_erp_draft_document", {"document_type": "salesOrders", "fields": {"customerNumber": "10000"}, "connection": "BC"})
    assert bc["record"]["status"] == "Draft" and upstream.find("BC_POST")[-1][1] == "co-1"


# ---------------------------------------------------------------- several ERPs at once


def test_choosing_between_connected_erps(client, upstream):  # noqa: F811
    client.put("/api/connectors/erp", json={**ERP_CREDS, "base_url": upstream.url})  # the original single slot still works
    save(client, "sap", SAP, base_url=upstream.url)
    save(client, "oracle_fusion", FUSION, base_url=upstream.url)
    msg = fails(client, "get_inventory_or_order_status", {"kind": "order", "identifier": "5001"}, "Which ERP")
    assert "SAP Prod" in msg and "Fusion" in msg and "ERPNEXT" in msg
    assert status(client, "order", "5001", connection="sap")["records"]
    assert status(client, "inventory", "ITEM-1", connection="erpnext")["total_actual_qty"] == 15  # legacy slot
    fails(client, "query_erp_entity", {"entity": "x", "connection": "dropbox"}, "no ERP")
    # the dashboard lists every ERP once
    erps = [c["label"] for c in client.get("/api/connections").json()["connections"] if c["category"] == "erp"]
    assert sorted(erps) == ["Fusion", "SAP Prod"]


def test_agent_flow_picks_an_erp_and_still_needs_approval_to_create(client, upstream):  # noqa: F811
    save(client, "dynamics365", dyn(upstream, "dataverse"), allow_create=True)
    save(client, "sap", SAP, base_url=upstream.url)
    state = client.app.state
    llm = FakeLLM([
        ToolCall("c1", "get_inventory_or_order_status", {"kind": "inventory", "identifier": "P-1", "connection": "Dataverse"}),
        ToolCall("c2", "create_erp_draft_document", {"document_type": "quotes", "fields": {"name": "Acme quote"}}),
        "P-1 has 120 on hand and I drafted the quote.",
    ])
    state.router = FakeRouter(llm)
    upstream.log.clear()
    with client.websocket_connect("/ws/session") as ws:
        ready = ws.receive_json()
        assert "erp" in ready["connected"] and "create_erp_draft_document" in ready["tools"]
        ws.send_json({"type": "text", "text": "check P-1 and draft a quote for Acme"})
        events, _ = collect(ws, "approval_required")
        approval = events[-1]
        assert approval["label"] == "Create ERP document"
        assert not upstream.find("DV_POST")  # nothing created before approval
        ws.send_json({"type": "approval_response", "approval_id": approval["approval_id"], "approved": True})
        collect(ws, "assistant_done")
    assert upstream.find("DV_POST")[-1][2] == {"name": "Acme quote"}  # `connection` never reaches the ERP
    seen = str(llm.calls[1][-1].parts)
    assert '"quantityonhand": 120' in seen


def test_secrets_never_leak_through_the_api(client, upstream):  # noqa: F811
    save(client, "sap", SAP_OAUTH, base_url=upstream.url, token_url=f"{upstream.url}/sap/oauth/token")
    save(client, "dynamics365", dyn(upstream, "dataverse"))
    save(client, "oracle_fusion", FUSION, base_url=upstream.url)
    blob = json.dumps(client.get("/api/connections").json()) + json.dumps(client.get("/api/connectors").json())
    for secret in ("sap-secret", "ms-secret", "fuspass", "ms-tok", "sap-tok"):
        assert secret not in blob
