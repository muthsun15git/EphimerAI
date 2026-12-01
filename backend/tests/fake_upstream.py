"""A tiny fake Gmail + ERPNext HTTP API for connector integration tests."""

import base64
import json
import re
import socket
import threading
import time
from email import message_from_bytes, policy
from urllib.parse import parse_qsl

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

ERP_TOKEN = "token key1:secret1"
GMAIL_TOKEN = "Bearer gmail-token"


def build_app(log: list) -> FastAPI:
    app = FastAPI()

    def erp_auth(request: Request):
        if request.headers.get("authorization") != ERP_TOKEN:
            return JSONResponse({"exception": "AuthenticationError"}, status_code=401)
        return None

    @app.get("/api/method/frappe.auth.get_logged_user")
    async def whoami(request: Request):
        return erp_auth(request) or {"message": "alice@corp.example"}

    @app.get("/api/resource/{doctype}")
    async def list_docs(doctype: str, request: Request):
        if denied := erp_auth(request):
            return denied
        log.append(("GET", doctype, dict(request.query_params)))
        if doctype == "Bin":
            return {"data": [
                {"item_code": "ITEM-1", "warehouse": "Stores", "actual_qty": 12, "projected_qty": 10},
                {"item_code": "ITEM-1", "warehouse": "Finished", "actual_qty": 3, "projected_qty": 3},
            ]}
        return {"data": [{"name": f"{doctype}-1"}]}

    @app.post("/api/resource/{doctype}")
    async def create_doc(doctype: str, request: Request):
        if denied := erp_auth(request):
            return denied
        body = await request.json()
        log.append(("POST", doctype, body))
        if doctype == "Payroll Entry":
            return JSONResponse({"exception": "frappe.exceptions.PermissionError"}, status_code=403)
        return {"data": {"name": "QTN-0001", "docstatus": body.get("docstatus")}}

    # ------------------------------------------------------------ OAuth token endpoints (client credentials)

    TOKENS = {"/sap/oauth/token": ("sap-id", "sap-secret", "sap-tok"), "/idcs/oauth2/v1/token": ("fus-id", "fus-secret", "fus-tok"),
              "/ms/tenant-1/oauth2/v2.0/token": ("ms-id", "ms-secret", "ms-tok")}

    for token_path, (cid, csecret, tok) in TOKENS.items():
        async def token(request: Request, _cid=cid, _cs=csecret, _tok=tok, _path=token_path):
            form = dict(parse_qsl((await request.body()).decode()))
            log.append(("TOKEN", _path, {k: v for k, v in form.items() if k != "client_secret"}))
            if form.get("grant_type") != "client_credentials" or form.get("client_id") != _cid or form.get("client_secret") != _cs:
                return JSONResponse({"error": "invalid_client", "error_description": "Client authentication failed"}, status_code=401)
            return {"access_token": _tok, "expires_in": 3600, "token_type": "Bearer"}

        app.post(token_path)(token)

    def odata_eq(flt: str | None) -> dict[str, str]:
        """{"Field": "value"} from "A eq 'x' and B eq 5" (equality only, like the connector sends)."""
        out = {}
        for m in re.finditer(r"(\w+) eq ('(?:[^']|'')*'|[\w.-]+)", flt or ""):
            out[m.group(1)] = m.group(2).strip("'").replace("''", "'")
        return out

    def odata_select(rows, flt, top):
        want = odata_eq(flt)
        hits = [r for r in rows if all(str(r.get(k)) == v for k, v in want.items())]
        return hits[: int(top or 100)]

    # ------------------------------------------------------------ SAP OData v2 (S/4HANA style)

    SAP_ROWS = {
        "API_SALES_ORDER_SRV/A_SalesOrder": [{"SalesOrder": "5001", "OverallSDProcessStatus": "B", "TotalNetAmount": "1200.00",
                                              "__metadata": {"uri": "x"}, "to_Item": {"__deferred": {}}}],
        "API_MATERIAL_STOCK_SRV/A_MatlStkInAcctMod": [{"Material": "MAT-1", "Plant": "1010", "MatlWrhsStkQtyInMatBaseUnit": "42"}],
    }

    def sap_auth(request: Request):
        auth = request.headers.get("authorization", "")
        ok = auth in ("Bearer sap-tok", "Basic " + base64.b64encode(b"sapuser:sappass").decode())
        return None if ok else JSONResponse({"error": {"message": {"value": "Unauthorized"}}}, status_code=401)

    @app.get("/sap/opu/odata/sap/{service}/{entity}")
    async def sap_get(service: str, entity: str, request: Request):
        if denied := sap_auth(request):
            return denied
        key = f"{service}/{entity}"
        log.append(("SAP_GET", key, dict(request.query_params)))
        if entity == "A_Forbidden":
            return JSONResponse({"error": {"message": {"value": "No authorization for A_Forbidden"}}}, status_code=403)
        if key not in SAP_ROWS:
            return JSONResponse({"error": {"message": {"value": "Resource not found"}}}, status_code=404)
        headers = {"x-csrf-token": "csrf-123"} if request.headers.get("x-csrf-token") == "Fetch" else {}
        rows = odata_select(SAP_ROWS[key], request.query_params.get("$filter"), request.query_params.get("$top"))
        return JSONResponse({"d": {"results": rows}}, headers=headers)

    @app.post("/sap/opu/odata/sap/{service}/{entity}")
    async def sap_post(service: str, entity: str, request: Request):
        if denied := sap_auth(request):
            return denied
        if request.headers.get("x-csrf-token") != "csrf-123":
            return JSONResponse({"error": {"message": {"value": "CSRF token validation failed"}}}, status_code=403)
        body = await request.json()
        log.append(("SAP_POST", f"{service}/{entity}", body))
        return JSONResponse({"d": {"SalesOrder": "5002", **body}}, status_code=201)

    # ------------------------------------------------------------ Oracle Fusion Cloud REST

    FUSION_ROWS = {
        ("fscmRestApi", "inventoryOnhandBalances"): [{"ItemNumber": "A-1", "OrganizationCode": "M1", "PrimaryUOMQuantity": 17,
                                                      "links": [{"rel": "self"}]}],
        ("fscmRestApi", "salesOrdersForOrderHub"): [{"OrderNumber": "7001", "StatusCode": "OPEN", "links": []}],
        ("hcmRestApi", "workers"): [{"PersonNumber": "E1", "DisplayName": "Ada Lovelace"}],
    }

    def fusion_auth(request: Request):
        auth = request.headers.get("authorization", "")
        ok = auth in ("Bearer fus-tok", "Basic " + base64.b64encode(b"fususer:fuspass").decode())
        return None if ok else JSONResponse({"title": "Unauthorized"}, status_code=401)

    @app.get("/{family}/resources/{version}/")
    async def fusion_root(family: str, version: str, request: Request):
        if denied := fusion_auth(request):
            return denied
        return {"items": []} if version == "11.13.18.05" else JSONResponse({"title": "Not Found"}, status_code=404)

    @app.get("/{family}/resources/{version}/{resource}")
    async def fusion_get(family: str, version: str, resource: str, request: Request):
        if denied := fusion_auth(request):
            return denied
        q = request.query_params.get("q")
        log.append(("FUSION_GET", f"{family}/{resource}", dict(request.query_params)))
        if resource == "restricted":
            return JSONResponse({"title": "Forbidden", "detail": "You do not have access to this resource"}, status_code=403)
        rows = FUSION_ROWS.get((family, resource))
        if rows is None:
            return JSONResponse({"title": "Not Found"}, status_code=404)
        want = dict(m.groups() for m in re.finditer(r"(\w+)='?([^';]*)'?", q or ""))
        hits = [r for r in rows if all(str(r.get(k)) == v for k, v in want.items())]
        return {"items": hits[: int(request.query_params.get("limit", 25))], "count": len(hits), "hasMore": False}

    @app.post("/{family}/resources/{version}/{resource}")
    async def fusion_post(family: str, version: str, resource: str, request: Request):
        if denied := fusion_auth(request):
            return denied
        body = await request.json()
        log.append(("FUSION_POST", f"{family}/{resource}", body))
        return JSONResponse({**body, "InvoiceId": 300100, "InvoiceStatus": "Incomplete", "links": [{"rel": "self"}]}, status_code=201)

    # ------------------------------------------------------------ Dynamics 365: Dataverse, F&O, Business Central

    DV = {
        "products": [{"productnumber": "P-1", "name": "Widget", "quantityonhand": 120, "@odata.etag": 'W/"1"'}],
        "salesorders": [{"ordernumber": "ORD-9", "name": "Big order", "statecode": 0, "totalamount": 5000.0}],
    }
    FO = {
        "SalesOrderHeadersV2": [{"SalesOrderNumber": "SO-100", "OrderingCustomerAccountNumber": "C-1"}],
        "OnHandCustom": [{"ItemNumber": "ITEM-5", "AvailPhysical": 9}],
    }
    BC_COMPANIES = [{"id": "co-1", "name": "CRONUS", "displayName": "CRONUS USA"}, {"id": "co-2", "name": "FABRIKAM", "displayName": "Fabrikam"}]
    BC = {"items": [{"number": "1896-S", "displayName": "ATHENS Desk", "inventory": 33, "unitPrice": 1397.3}],
          "salesOrders": [{"number": "S-ORD101", "status": "Open", "customerName": "Adatum"}]}

    def ms_auth(request: Request):
        return None if request.headers.get("authorization") == "Bearer ms-tok" else JSONResponse({"error": {"message": "Unauthorized"}}, status_code=401)

    @app.get("/dv/api/data/v9.2/WhoAmI")
    async def dv_whoami(request: Request):
        return ms_auth(request) or {"UserId": "u-123", "OrganizationId": "o-1"}

    @app.get("/dv/api/data/v9.2/{entity}")
    async def dv_get(entity: str, request: Request):
        if denied := ms_auth(request):
            return denied
        log.append(("DV_GET", entity, dict(request.query_params)))
        if entity == "systemusers":
            return JSONResponse({"error": {"message": "Principal user is missing prvReadSystemUser privilege"}}, status_code=403)
        if entity not in DV:
            return JSONResponse({"error": {"message": f"Resource not found for the segment '{entity}'"}}, status_code=404)
        return {"value": odata_select(DV[entity], request.query_params.get("$filter"), request.query_params.get("$top"))}

    @app.post("/dv/api/data/v9.2/{entity}")
    async def dv_post(entity: str, request: Request):
        if denied := ms_auth(request):
            return denied
        body = await request.json()
        log.append(("DV_POST", entity, body, request.headers.get("prefer")))
        return JSONResponse({"quoteid": "q-1", "statecode": 0, "statuscode": 1, **body, "@odata.etag": 'W/"9"'}, status_code=201)

    @app.get("/fo/data/{entity}")
    async def fo_get(entity: str, request: Request):
        if denied := ms_auth(request):
            return denied
        log.append(("FO_GET", entity, dict(request.query_params)))
        rows = FO.get(entity, [{"LegalEntityId": "USMF"}] if entity == "LegalEntities" else None)
        if rows is None:
            return JSONResponse({"error": {"message": "Entity not found"}}, status_code=404)
        return {"value": odata_select(rows, request.query_params.get("$filter"), request.query_params.get("$top"))}

    bc_base = "/bc/v2.0/{tenant}/{env}/api/v2.0"

    @app.get(bc_base + "/companies")
    async def bc_companies(tenant: str, env: str, request: Request):
        return ms_auth(request) or {"value": BC_COMPANIES}

    @app.get(bc_base + "/companies({company})/{entity}")
    async def bc_get(tenant: str, env: str, company: str, entity: str, request: Request):
        if denied := ms_auth(request):
            return denied
        log.append(("BC_GET", company, entity, dict(request.query_params)))
        return {"value": odata_select(BC.get(entity, []), request.query_params.get("$filter"), request.query_params.get("$top"))}

    @app.post(bc_base + "/companies({company})/{entity}")
    async def bc_post(tenant: str, env: str, company: str, entity: str, request: Request):
        if denied := ms_auth(request):
            return denied
        body = await request.json()
        log.append(("BC_POST", company, entity, body))
        return JSONResponse({"id": "so-1", "number": "S-ORD102", "status": "Draft", **body}, status_code=201)

    def gmail_auth(request: Request):
        if request.headers.get("authorization") != GMAIL_TOKEN:
            return JSONResponse({"error": {"code": 401}}, status_code=401)
        return None

    @app.get("/gmail/v1/users/me/profile")
    async def profile(request: Request):
        return gmail_auth(request) or {"emailAddress": "me@gmail.com"}

    @app.get("/gmail/v1/users/me/messages")
    async def messages(request: Request):
        if denied := gmail_auth(request):
            return denied
        log.append(("GMAIL_SEARCH", request.query_params.get("q")))
        return {"messages": [{"id": "m1", "threadId": "t1"}]}

    @app.get("/gmail/v1/users/me/messages/{mid}")
    async def message(mid: str, request: Request):
        return gmail_auth(request) or {
            "id": mid, "threadId": "t1", "snippet": "Invoice &amp; receipt", "labelIds": ["UNREAD"],
            "payload": {"headers": [{"name": "From", "value": "Bob <bob@x.com>"}, {"name": "Subject", "value": "Invoice"}]},
        }

    @app.get("/gmail/v1/users/me/threads/{tid}")
    async def thread(tid: str, request: Request):
        body = base64.urlsafe_b64encode(b"Hello, here is the invoice.").decode()
        return gmail_auth(request) or {"messages": [{
            "id": "m1", "payload": {
                "headers": [{"name": "From", "value": "bob@x.com"}, {"name": "Message-ID", "value": "<abc@x.com>"},
                            {"name": "Subject", "value": "Invoice"}],
                "mimeType": "multipart/alternative",
                "parts": [{"mimeType": "text/plain", "body": {"data": body}}],
            },
        }]}

    @app.post("/gmail/v1/users/me/messages/send")
    async def send(request: Request):
        if denied := gmail_auth(request):
            return denied
        payload = await request.json()
        msg = message_from_bytes(base64.urlsafe_b64decode(payload["raw"]), policy=policy.default)
        log.append(("GMAIL_SEND", {"to": msg["To"], "subject": msg["Subject"], "in_reply_to": msg["In-Reply-To"],
                                   "thread": payload.get("threadId"), "body": msg.get_content().strip()}))
        return {"id": "sent-1", "threadId": payload.get("threadId") or "t-new"}

    return app


class FakeUpstream:
    def __init__(self):
        self.log: list = []
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.server = uvicorn.Server(uvicorn.Config(build_app(self.log), port=self.port, log_level="warning"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> "FakeUpstream":
        self.thread.start()
        deadline = time.time() + 10
        while not self.server.started:
            if time.time() > deadline:
                raise RuntimeError("fake upstream did not start")
            time.sleep(0.05)
        return self

    def __exit__(self, *_exc) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5)

    def find(self, kind: str):
        return [entry for entry in self.log if entry[0] == kind]


def dumps(obj) -> str:
    return json.dumps(obj, sort_keys=True)
