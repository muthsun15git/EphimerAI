"""ERP profiles: every ERP the user has connected, turned into credentials for the MCP ERP server.

Two sources are served together: the original single ERP slot (Settings > Connections, vault
("connector", "erp")) and connections saved from the Connections dashboard (SAP, Oracle Fusion,
Dynamics 365, Odoo, ERPNext). OAuth client-credentials tokens are fetched here, not in the MCP server,
so the server stays stateless and secret-free; it receives only a short-lived bearer token.
"""

import time
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.security.vault import Vault

KIND = "connection"
ERP_TYPES = ("sap", "oracle_fusion", "dynamics365", "odoo", "erpnext")
LEGACY_ID = "legacy"
TOKEN_MARGIN_S = 60
MS_AUTHORITY = "https://login.microsoftonline.com"
BC_SCOPE = "https://api.businesscentral.dynamics.com/.default"


class ErpConfigError(Exception):
    """Message is safe to show the user."""


@dataclass
class Profile:
    id: str  # "legacy" or "<type>:<conn id>"
    label: str
    kind: str  # sap | fusion | dynamics | odoo | erpnext
    type_id: str | None  # catalog type, None for the legacy slot
    allow_create: bool
    values: dict[str, Any]
    updated: str


class ErpProfiles:
    def __init__(self, vault: Vault, sessionmaker: async_sessionmaker, transport: httpx.AsyncBaseTransport | None = None):
        self._vault = vault
        self._sm = sessionmaker
        self._transport = transport
        self._tokens: dict[tuple[str, str], tuple[str, float]] = {}

    # ---------------------------------------------------------------- listing

    async def list(self, user_id: str) -> list[Profile]:
        async with self._sm() as db:
            direct = {i.name: i for i in await self._vault.info(db, user_id, "connector")}
            conns = [i for i in await self._vault.info(db, user_id, KIND) if i.name.partition(":")[0] in ERP_TYPES]
        out: list[Profile] = []
        if "erp" in direct:
            meta = direct["erp"].meta
            out.append(Profile(LEGACY_ID, f"{meta.get('kind', 'ERP').upper()} (from Settings)", meta.get("kind", ""), None,
                               True, dict(meta), str(direct["erp"].updated_at)))
        for i in conns:
            type_id, _, conn_id = i.name.partition(":")
            values = i.meta.get("values") or {}
            out.append(Profile(i.name, i.meta.get("label", conn_id), _kind(type_id), type_id, bool(values.get("allow_create")),
                               values, str(i.meta.get("updated_at"))))
        return out

    async def pick(self, user_id: str, name: str | None, *, create: bool = False) -> Profile:
        profiles = [p for p in await self.list(user_id) if p.allow_create or not create]
        if not profiles:
            raise ErpConfigError(
                "No connected ERP allows creating documents. Turn on drafting for one on the Connections page." if create
                else "No ERP is connected. Add one on the Connections page.")
        if name:
            n = name.strip().lower()
            hits = [p for p in profiles if n in p.label.lower() or n == p.id or n == p.kind or n == (p.type_id or "")]
            exact = [p for p in hits if p.label.lower() == n]
            hits = exact or hits
            if len(hits) == 1:
                return hits[0]
            raise ErpConfigError(f"'{name}' matches {'several ERPs' if hits else 'no ERP'}. Available: {', '.join(p.label for p in (hits or profiles))}.")
        if len(profiles) > 1:
            raise ErpConfigError(f"Which ERP? Available: {', '.join(p.label for p in profiles)}.")
        return profiles[0]

    # ---------------------------------------------------------------- credentials for the MCP server

    async def creds(self, user_id: str, profile: Profile) -> dict[str, Any]:
        async with self._sm() as db:
            if profile.id == LEGACY_ID:
                return await self._vault.get(db, user_id, "connector", "erp") or {}
            secret = await self._vault.get(db, user_id, KIND, profile.id) or {}
        return await self._map(profile, {**profile.values, **secret})

    async def _map(self, p: Profile, v: dict[str, Any]) -> dict[str, Any]:
        entities = {k: v[k] for k in ("inventory_entity", "order_entity") if v.get(k)}
        if p.type_id == "sap":
            root = (v.get("odata_root") or "/sap/opu/odata/sap").strip()
            creds: dict[str, Any] = {"kind": "sap", "base_url": v["base_url"].rstrip("/") + "/" + root.strip("/"), **entities}
            if v.get("sap_client"):
                creds["sap_client"] = v["sap_client"]
            if v.get("auth") == "oauth_client":
                creds |= {"auth": "bearer", "token": await self._client_token(p, v["token_url"], v["client_id"], v["client_secret"], v.get("scope"))}
            else:
                creds |= {"auth": "basic", "username": v["username"], "password": v["password"]}
            return creds
        if p.type_id == "oracle_fusion":
            creds = {"kind": "fusion", "base_url": v["base_url"], "api_version": v.get("api_version") or "11.13.18.05", **entities}
            if v.get("auth") == "oauth_jwt":
                creds |= {"auth": "bearer", "token": await self._client_token(p, v["token_url"], v["client_id"], v["client_secret"], v.get("scope"))}
            else:
                creds |= {"auth": "basic", "username": v["username"], "password": v["password"]}
            return creds
        if p.type_id == "dynamics365":
            product = v.get("product", "dataverse")
            env = v["environment_url"].rstrip("/")
            authority = (v.get("authority") or MS_AUTHORITY).rstrip("/")
            scope = BC_SCOPE if product == "business_central" else f"{env}/.default"
            token = await self._client_token(p, f"{authority}/{v['tenant_id']}/oauth2/v2.0/token", v["client_id"], v["client_secret"], scope)
            return {"kind": "dynamics", "product": product, "environment_url": env, "tenant_id": v["tenant_id"], "token": token,
                    "bc_environment": v.get("bc_environment") or "production", "bc_company": v.get("bc_company") or "", **entities}
        if p.type_id == "odoo":
            return {"kind": "odoo", "base_url": v["base_url"], "database": v["database"], "username": v["username"], "api_key": v["api_key"]}
        if p.type_id == "erpnext":
            return {"kind": "erpnext", "base_url": v["base_url"], "api_key": v["api_key"], "api_secret": v["api_secret"]}
        raise ErpConfigError(f"Unsupported ERP type '{p.type_id}'.")

    async def _client_token(self, p: Profile, token_url: str, client_id: str, client_secret: str, scope: str | None) -> str:
        key = (p.id, p.updated)  # editing the connection invalidates its cached token
        cached = self._tokens.get(key)
        if cached and cached[1] - time.time() > TOKEN_MARGIN_S:
            return cached[0]
        form = {"grant_type": "client_credentials", "client_id": client_id, "client_secret": client_secret}
        if scope:
            form["scope"] = scope
        try:
            async with httpx.AsyncClient(timeout=30, transport=self._transport) as http:
                resp = await http.post(token_url, data=form, headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            raise ErpConfigError(f"Couldn't reach the sign-in service at {httpx.URL(token_url).host}.") from exc
        body = resp.json() if resp.content else {}
        if resp.status_code >= 400 or "access_token" not in body:
            reason = str(body.get("error_description") or body.get("error") or f"HTTP {resp.status_code}").splitlines()[0][:160]
            raise ErpConfigError(f"The ERP rejected your credentials when requesting an access token: {reason}")
        self._tokens[key] = (body["access_token"], time.time() + int(body.get("expires_in", 3600)))
        return body["access_token"]

    async def forget(self, profile_id: str) -> None:
        for key in [k for k in self._tokens if k[0] == profile_id]:
            del self._tokens[key]


def _kind(type_id: str) -> str:
    return {"oracle_fusion": "fusion", "dynamics365": "dynamics"}.get(type_id, type_id)
