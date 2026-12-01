"""MCP server: company ERP access as the signed-in user.

Backends: SAP OData v2/v4 (S/4HANA, BTP), Odoo (JSON-RPC), ERPNext (REST).
Every request is made with the user's own credentials, so the ERP's native
role-based permissions decide what they can read or create; this server adds
no privileges of its own.

Credentials arrive per call in the MCP request `_meta` under "claw/credentials":

  {"kind": "sap", "base_url": "https://host/sap/opu/odata/sap", "auth": "basic"|"bearer",
   "username": "...", "password": "...", "token": "...", "sap_client": "100",
   "inventory_entity": "API_MATERIAL_STOCK_SRV/A_MatlStkInAcctMod", "inventory_key": "Material",
   "order_entity": "API_SALES_ORDER_SRV/A_SalesOrder", "order_key": "SalesOrder"}
  {"kind": "odoo", "base_url": "https://company.odoo.com", "database": "...", "username": "...", "api_key": "..."}
  {"kind": "erpnext", "base_url": "https://erp.company.com", "api_key": "...", "api_secret": "..."}

`create_erp_draft_document` changes external state; the assistant backend
requires the user's approval in the UI before calling it.

Run standalone:  python connectors/mcp_erp/server.py   (stdio transport)
"""

import json
import re
from typing import Any, Literal

import httpx
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

CREDS_KEY = "claw/credentials"
MAX_ROWS = 100
_ENTITY_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./ -]*$")

mcp = MCPServer(
    "claw-erp",
    instructions=(
        "Query and create records in the user's company ERP (SAP, Odoo or ERPNext) with the user's own "
        "permissions. Entity names are backend-specific: SAP service/EntitySet paths, Odoo models "
        "(e.g. sale.order, product.product), ERPNext DocTypes (e.g. Sales Order, Item)."
    ),
)


def _creds(ctx: Context) -> dict[str, Any]:
    meta = ctx.request_context.meta or {}
    creds = meta.get(CREDS_KEY)
    if not isinstance(creds, dict) or creds.get("kind") not in ("sap", "odoo", "erpnext"):
        raise ToolError("No ERP is connected. Connect SAP, Odoo or ERPNext in Settings.")
    return creds


def _entity(name: str) -> str:
    name = name.strip()
    if not _ENTITY_RE.match(name) or ".." in name:
        raise ToolError(f"Invalid entity name '{name}'.")
    return name


def _permission_error(status: int, backend: str, detail: str = "") -> ToolError:
    if status == 401:
        return ToolError(f"{backend} rejected your credentials. Update the ERP connection in Settings.")
    return ToolError(
        f"{backend} denied this for your user account (ERP role permissions). {detail}".strip()
    )


# ---------------------------------------------------------------- SAP OData


class SapOData:
    name = "SAP"

    def __init__(self, c: dict[str, Any], transport: httpx.AsyncBaseTransport | None = None):
        self.c = c
        auth = None
        headers = {"Accept": "application/json"}
        if c.get("auth") == "bearer":
            headers["Authorization"] = f"Bearer {c['token']}"
        else:
            auth = httpx.BasicAuth(c.get("username", ""), c.get("password", ""))
        params = {"sap-client": c["sap_client"]} if c.get("sap_client") else {}
        self.http = httpx.AsyncClient(
            base_url=c["base_url"].rstrip("/"), headers=headers, auth=auth, params=params,
            timeout=45, transport=transport,
        )

    async def aclose(self) -> None:
        await self.http.aclose()

    def _check(self, resp: httpx.Response) -> dict[str, Any]:
        if resp.status_code in (401, 403):
            raise _permission_error(resp.status_code, self.name, _sap_message(resp))
        if resp.status_code == 404:
            raise ToolError(f"SAP entity or record not found: {_sap_message(resp)}")
        if resp.status_code >= 400:
            raise ToolError(f"SAP error {resp.status_code}: {_sap_message(resp)}")
        return resp.json() if resp.content else {}

    @staticmethod
    def _rows(data: dict[str, Any]) -> list[dict[str, Any]]:
        if "value" in data:  # OData v4
            rows = data["value"]
        else:  # OData v2
            d = data.get("d", {})
            rows = d.get("results", [d] if d else [])
        return [{k: v for k, v in r.items() if k != "__metadata" and not isinstance(v, dict)} for r in rows]

    @staticmethod
    def _filter(filters: dict[str, Any] | None, raw: str | None) -> str | None:
        clauses = []
        for key, value in (filters or {}).items():
            if not re.match(r"^[A-Za-z0-9_/]+$", key):
                raise ToolError(f"Invalid field name '{key}'.")
            if isinstance(value, bool):
                literal = "true" if value else "false"
            elif isinstance(value, (int, float)):
                literal = str(value)
            else:
                literal = "'" + str(value).replace("'", "''") + "'"
            clauses.append(f"{key} eq {literal}")
        if raw:
            clauses.append(f"({raw})")
        return " and ".join(clauses) or None

    async def query(self, entity, filters, fields, limit, raw_filter) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"$top": limit, "$format": "json"}
        if fields:
            params["$select"] = ",".join(fields)
        if flt := self._filter(filters, raw_filter):
            params["$filter"] = flt
        return self._rows(self._check(await self.http.get(f"/{entity}", params=params)))

    async def status(self, kind: str, identifier: str) -> dict[str, Any]:
        if kind == "inventory":
            entity = self.c.get("inventory_entity") or "API_MATERIAL_STOCK_SRV/A_MatlStkInAcctMod"
            key = self.c.get("inventory_key") or "Material"
        else:
            entity = self.c.get("order_entity") or "API_SALES_ORDER_SRV/A_SalesOrder"
            key = self.c.get("order_key") or "SalesOrder"
        rows = await self.query(_entity(entity), {key: identifier}, None, 20, None)
        return {"kind": kind, "identifier": identifier, "records": rows}

    async def create(self, entity: str, fields: dict[str, Any]) -> dict[str, Any]:
        # Modifying OData calls need a CSRF token fetched in the same cookie session.
        probe = await self.http.get(f"/{entity}", params={"$top": 0, "$format": "json"}, headers={"x-csrf-token": "Fetch"})
        if probe.status_code in (401, 403):
            raise _permission_error(probe.status_code, self.name, _sap_message(probe))
        token = probe.headers.get("x-csrf-token", "")
        resp = await self.http.post(
            f"/{entity}", json=fields, headers={"x-csrf-token": token, "Content-Type": "application/json"}
        )
        created = self._rows(self._check(resp))
        return {"created": True, "backend": "sap", "entity": entity, "record": created[0] if created else {}}


def _sap_message(resp: httpx.Response) -> str:
    try:
        err = resp.json().get("error", {})
        msg = err.get("message")
        return (msg.get("value") if isinstance(msg, dict) else msg) or resp.text[:200]
    except ValueError:
        return resp.text[:200]


# ---------------------------------------------------------------- Odoo


class Odoo:
    name = "Odoo"

    def __init__(self, c: dict[str, Any], transport: httpx.AsyncBaseTransport | None = None):
        self.c = c
        self.http = httpx.AsyncClient(base_url=c["base_url"].rstrip("/"), timeout=45, transport=transport)
        self.uid: int | None = None

    async def aclose(self) -> None:
        await self.http.aclose()

    async def _rpc(self, service: str, method: str, *args: Any) -> Any:
        resp = await self.http.post("/jsonrpc", json={
            "jsonrpc": "2.0", "method": "call", "id": 1,
            "params": {"service": service, "method": method, "args": list(args)},
        })
        if resp.status_code >= 400:
            raise ToolError(f"Odoo HTTP error {resp.status_code}.")
        body = resp.json()
        if "error" in body:
            data = body["error"].get("data", {})
            name, message = data.get("name", ""), data.get("message") or body["error"].get("message", "")
            if "AccessError" in name or "AccessDenied" in name:
                raise _permission_error(403, self.name, message)
            raise ToolError(f"Odoo error: {message}")
        return body.get("result")

    async def _execute(self, model: str, method: str, args: list, kwargs: dict | None = None) -> Any:
        if self.uid is None:
            self.uid = await self._rpc("common", "authenticate", self.c["database"], self.c["username"], self.c["api_key"], {})
            if not self.uid:
                raise _permission_error(401, self.name)
        return await self._rpc(
            "object", "execute_kw", self.c["database"], self.uid, self.c["api_key"], model, method, args, kwargs or {}
        )

    async def query(self, entity, filters, fields, limit, raw_filter) -> list[dict[str, Any]]:
        domain: list[Any] = [[k, "=", v] for k, v in (filters or {}).items()]
        if raw_filter:
            try:
                extra = json.loads(raw_filter)
            except ValueError as exc:
                raise ToolError("For Odoo, raw_filter must be a JSON domain like [[\"state\",\"=\",\"sale\"]].") from exc
            domain += extra
        kwargs: dict[str, Any] = {"limit": limit}
        if fields:
            kwargs["fields"] = fields
        return await self._execute(entity, "search_read", [domain], kwargs)

    async def status(self, kind: str, identifier: str) -> dict[str, Any]:
        if kind == "inventory":
            rows = await self._execute(
                "product.product", "search_read",
                [["|", ["default_code", "=", identifier], ["name", "ilike", identifier]]],
                {"fields": ["name", "default_code", "qty_available", "virtual_available", "uom_id"], "limit": 10},
            )
        else:
            rows = await self._execute(
                "sale.order", "search_read", [[["name", "=", identifier]]],
                {"fields": ["name", "state", "partner_id", "date_order", "amount_total", "invoice_status"], "limit": 5},
            )
        return {"kind": kind, "identifier": identifier, "records": rows}

    async def create(self, entity: str, fields: dict[str, Any]) -> dict[str, Any]:
        fields = {k: v for k, v in fields.items() if k != "state"}  # new records start in their default (draft) state
        record_id = await self._execute(entity, "create", [fields])
        return {"created": True, "backend": "odoo", "entity": entity, "id": record_id}


# ---------------------------------------------------------------- ERPNext


class ERPNext:
    name = "ERPNext"

    def __init__(self, c: dict[str, Any], transport: httpx.AsyncBaseTransport | None = None):
        self.http = httpx.AsyncClient(
            base_url=c["base_url"].rstrip("/"),
            headers={"Authorization": f"token {c['api_key']}:{c['api_secret']}", "Accept": "application/json"},
            timeout=45, transport=transport,
        )

    async def aclose(self) -> None:
        await self.http.aclose()

    def _check(self, resp: httpx.Response) -> Any:
        if resp.status_code in (401, 403):
            raise _permission_error(resp.status_code, self.name, _frappe_message(resp))
        if resp.status_code == 404:
            raise ToolError(f"ERPNext record or DocType not found: {_frappe_message(resp)}")
        if resp.status_code >= 400:
            raise ToolError(f"ERPNext error {resp.status_code}: {_frappe_message(resp)}")
        return resp.json().get("data")

    async def query(self, entity, filters, fields, limit, raw_filter) -> list[dict[str, Any]]:
        flt: Any = [[k, "=", v] for k, v in (filters or {}).items()]
        if raw_filter:
            try:
                flt += json.loads(raw_filter)
            except ValueError as exc:
                raise ToolError("For ERPNext, raw_filter must be JSON like [[\"status\",\"=\",\"Draft\"]].") from exc
        params = {"fields": json.dumps(fields or ["*"]), "filters": json.dumps(flt), "limit_page_length": limit}
        return self._check(await self.http.get(f"/api/resource/{entity}", params=params))

    async def status(self, kind: str, identifier: str) -> dict[str, Any]:
        if kind == "inventory":
            rows = await self.query(
                "Bin", {"item_code": identifier},
                ["item_code", "warehouse", "actual_qty", "projected_qty", "reserved_qty", "ordered_qty"], 50, None,
            )
            return {"kind": kind, "identifier": identifier, "records": rows,
                    "total_actual_qty": sum(r.get("actual_qty") or 0 for r in rows)}
        doc = self._check(await self.http.get(f"/api/resource/Sales Order/{identifier}"))
        keep = ("name", "customer", "status", "transaction_date", "delivery_date", "grand_total", "currency",
                "per_delivered", "per_billed")
        return {"kind": kind, "identifier": identifier, "records": [{k: doc.get(k) for k in keep}]}

    async def create(self, entity: str, fields: dict[str, Any]) -> dict[str, Any]:
        doc = self._check(await self.http.post(f"/api/resource/{entity}", json={**fields, "docstatus": 0}))
        return {"created": True, "backend": "erpnext", "entity": entity, "id": doc.get("name"), "docstatus": doc.get("docstatus")}


def _frappe_message(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        return str(body.get("exception") or body.get("message") or body.get("_server_messages") or "")[:200]
    except ValueError:
        return resp.text[:200]


# ---------------------------------------------------------------- tools


def _backend(c: dict[str, Any]):
    return {"sap": SapOData, "odoo": Odoo, "erpnext": ERPNext}[c["kind"]](c)


@mcp.tool()
async def query_erp_entity(
    ctx: Context,
    entity: str,
    filters: dict[str, Any] | None = None,
    fields: list[str] | None = None,
    limit: int = 20,
    raw_filter: str | None = None,
) -> dict[str, Any]:
    """Read records from the ERP. `entity` is a SAP "SERVICE/EntitySet" path, an Odoo model
    (e.g. "res.partner") or an ERPNext DocType (e.g. "Customer"). `filters` are field=value
    equality conditions; `raw_filter` is an optional backend-native filter (OData $filter text,
    or a JSON domain/filter list for Odoo/ERPNext). Only records your ERP role can see are returned."""
    erp = _backend(_creds(ctx))
    try:
        rows = await erp.query(_entity(entity), filters, fields, max(1, min(int(limit), MAX_ROWS)), raw_filter)
    finally:
        await erp.aclose()
    return {"entity": entity, "count": len(rows), "records": rows}


@mcp.tool()
async def get_inventory_or_order_status(
    ctx: Context, kind: Literal["inventory", "order"], identifier: str
) -> dict[str, Any]:
    """Look up stock levels for a product/material (kind="inventory", identifier = item code,
    material number or product name) or the status of a sales order (kind="order",
    identifier = order number)."""
    erp = _backend(_creds(ctx))
    try:
        return await erp.status(kind, identifier.strip())
    finally:
        await erp.aclose()


@mcp.tool()
async def create_erp_draft_document(ctx: Context, document_type: str, fields: dict[str, Any]) -> dict[str, Any]:
    """Create a new draft document (e.g. a quotation or sales order) in the ERP as the user.
    Requires the user's approval in the app. Odoo records start in their draft state and
    ERPNext documents are saved unsubmitted (docstatus 0); for SAP the record is created
    through the OData service with the user's permissions."""
    if not fields:
        raise ToolError("No fields were provided for the new document.")
    erp = _backend(_creds(ctx))
    try:
        return await erp.create(_entity(document_type), fields)
    finally:
        await erp.aclose()


@mcp.tool()
async def test_connection(ctx: Context) -> dict[str, Any]:
    """Internal: verify the supplied ERP credentials (used by Settings, not offered to the model)."""
    c = _creds(ctx)
    erp = _backend(c)
    try:
        if isinstance(erp, Odoo):
            uid = await erp._rpc("common", "authenticate", c["database"], c["username"], c["api_key"], {})
            if not uid:
                raise _permission_error(401, erp.name)
            return {"ok": True, "account": f"{c['username']} (uid {uid})"}
        if isinstance(erp, ERPNext):
            resp = await erp.http.get("/api/method/frappe.auth.get_logged_user")
            if resp.status_code in (401, 403):
                raise _permission_error(401, erp.name)
            if resp.status_code >= 400:
                raise ToolError(f"ERPNext error {resp.status_code}: {_frappe_message(resp)}")
            return {"ok": True, "account": resp.json().get("message")}
        entity = _entity(c.get("order_entity") or "API_SALES_ORDER_SRV/A_SalesOrder")
        resp = await erp.http.get(f"/{entity}", params={"$top": 1, "$format": "json"})
        if resp.status_code == 401:
            raise _permission_error(401, erp.name)
        if resp.status_code == 403:
            return {"ok": True, "account": c.get("username") or "token",
                    "warning": f"Signed in, but your SAP role cannot read {entity}."}
        if resp.status_code >= 400:
            raise ToolError(f"SAP error {resp.status_code}: {_sap_message(resp)}")
        return {"ok": True, "account": c.get("username") or "token"}
    finally:
        await erp.aclose()


if __name__ == "__main__":
    mcp.run("stdio")
