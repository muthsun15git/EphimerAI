"""Connections of type "openapi": find operations in an API description and call them, with the person's own credentials.

Credentials live only in the encrypted vault and are added to a request here, on the server, at the last moment. They are
never part of what the model sees, never in an error message, and never in a log line.

Which operations the assistant may use:
- read operations (GET, HEAD) are available unless the connection lists specific operations, in which case only those are;
- anything that changes data (POST, PUT, PATCH, DELETE) needs "Let the assistant change data" turned on AND the operation
  named in the list, and every such call asks for the person's approval first.
"""

import base64
import json
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlencode, urljoin, urlsplit

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.apis import spec as specs
from app.apis.spec import Operation, Spec, SpecError
from app.apis.ssrf import FetchError, UrlBlocked, fetch, parse_allowlist
from app.config import Settings

KIND = "connection"
TYPE_ID = "openapi"
MODEL_CHARS = 8000
MAX_BODY_BYTES = 262_144
SPEC_TTL_S = 3600
BLOCKED_HEADERS = {"authorization", "host", "cookie", "content-length", "transfer-encoding", "connection", "proxy-authorization"}


class ApiError(Exception):
    """A problem the person (and the model) can act on. Safe to show."""


@dataclass
class ApiConn:
    conn_id: str
    label: str
    values: dict[str, Any]

    @property
    def writable(self) -> bool:
        return bool(self.values.get("allow_write"))


def listed(values: dict[str, Any]) -> set[str]:
    return {line.strip() for line in str(values.get("operations") or "").replace(",", "\n").splitlines() if line.strip()}


def op_enabled(op: Operation, values: dict[str, Any]) -> bool:
    allow = listed(values)
    if op.is_read:
        return not allow or op.id in allow
    return bool(values.get("allow_write")) and op.id in allow


class ApiService:
    def __init__(self, vault: Any, sessionmaker: async_sessionmaker, settings: Settings):
        self._vault, self._sm, self._settings = vault, sessionmaker, settings
        self._specs: dict[tuple[str, str], tuple[str, float, Spec]] = {}
        self._tokens: dict[tuple[str, str], tuple[str, float]] = {}
        self._hits: dict[tuple[str, str], list[float]] = {}

    # ---------------------------------------------------------------- connections

    async def connections(self, user_id: str) -> list[ApiConn]:
        async with self._sm() as db:
            infos = await self._vault.info(db, user_id, KIND)
        out = []
        for i in infos:
            type_id, _, conn_id = i.name.partition(":")
            if type_id == TYPE_ID:
                out.append(ApiConn(conn_id, i.meta.get("label", conn_id), dict(i.meta.get("values") or {})))
        return out

    async def scopes(self, user_id: str) -> set[str]:
        conns = await self.connections(user_id)
        scopes = {"api"} if conns else set()
        if any(c.writable for c in conns):
            scopes.add("api_write")
        return scopes

    async def resolve(self, user_id: str, name: str | None, *, writable: bool = False) -> ApiConn:
        conns = [c for c in await self.connections(user_id) if not writable or c.writable]
        if not conns:
            raise ApiError("No API connection allows changes. Turn on \"Let the assistant change data\" for one on the Connections page."
                           if writable else "No API is connected. Add one on the Connections page.")
        if name:
            n = name.strip().lower()
            hits = [c for c in conns if n in c.label.lower() or n == c.conn_id]
            hits = [c for c in hits if c.label.lower() == n] or hits
            if len(hits) == 1:
                return hits[0]
            raise ApiError(f"'{name}' matches {'several connections' if hits else 'no connection'}. Available: {', '.join(c.label for c in (hits or conns))}.")
        if len(conns) > 1:
            raise ApiError(f"Which API? Available: {', '.join(c.label for c in conns)}.")
        return conns[0]

    async def _secret(self, user_id: str, conn_id: str) -> dict[str, Any]:
        async with self._sm() as db:
            return await self._vault.get(db, user_id, KIND, f"{TYPE_ID}:{conn_id}") or {}

    # ---------------------------------------------------------------- the API description

    def _allow(self) -> list[str]:
        return parse_allowlist(self._settings.api_allowed_hosts)

    async def spec_for(self, user_id: str, conn: ApiConn, *, refresh: bool = False) -> Spec:
        secret = await self._secret(user_id, conn.conn_id)
        source = conn.values.get("spec_url") if conn.values.get("spec_source", "url") == "url" else None
        fingerprint = json.dumps([source, len(secret.get("spec_text") or ""), hash(secret.get("spec_text") or "")])
        key = (user_id, conn.conn_id)
        cached = self._specs.get(key)
        if cached and not refresh and cached[0] == fingerprint and time.monotonic() - cached[1] < SPEC_TTL_S:
            return cached[2]
        if source:
            try:
                got = await fetch("GET", source, headers={"Accept": "application/json, application/yaml, text/yaml, */*"},
                                  allow=self._allow(), timeout=self._settings.api_timeout_s, max_bytes=specs.MAX_SPEC_BYTES)
            except UrlBlocked as exc:
                raise ApiError(str(exc)) from exc
            except FetchError as exc:
                raise ApiError(f"Couldn't download the API description: {exc}") from exc
            if got.status >= 400:
                raise ApiError(f"The API description address answered with an error ({got.status}).")
            if got.truncated:
                raise ApiError("The API description is larger than 5 MB.")
            text = got.body.decode("utf-8", "replace")
        else:
            text = str(secret.get("spec_text") or "")
            if not text.strip():
                raise ApiError("Add the address of the API description (or paste it) on the Connections page.")
        try:
            parsed = specs.parse_spec(text)
        except SpecError as exc:
            raise ApiError(str(exc)) from exc
        self._specs[key] = (fingerprint, time.monotonic(), parsed)
        return parsed

    def forget(self, user_id: str, conn_id: str) -> None:
        self._specs.pop((user_id, conn_id), None)
        self._tokens.pop((user_id, conn_id), None)

    async def test(self, user_id: str, conn_id: str) -> dict[str, Any]:
        conn = next((c for c in await self.connections(user_id) if c.conn_id == conn_id), None)
        if conn is None:
            return {"ok": False, "level": "unreachable", "text": "Connection not found."}
        try:
            spec = await self.spec_for(user_id, conn, refresh=True)
            base = self._base_url(conn, spec)
        except ApiError as exc:
            return {"ok": False, "level": "unreachable", "text": str(exc)}
        on = [o for o in spec.operations if op_enabled(o, conn.values)]
        note = " " + " ".join(spec.warnings) if spec.warnings else ""
        return {"ok": True, "level": "reachable",
                "text": f"Read “{spec.title}” {spec.version}: {len(spec.operations)} operations, {len(on)} available to the assistant. Calls go to {base}.{note}"}

    async def operations(self, user_id: str, conn_id: str) -> list[dict[str, Any]]:
        conn = next((c for c in await self.connections(user_id) if c.conn_id == conn_id), None)
        if conn is None:
            raise ApiError("Connection not found.")
        spec = await self.spec_for(user_id, conn)
        return [{**o.detail(), "enabled": op_enabled(o, conn.values)} for o in spec.operations]

    def _base_url(self, conn: ApiConn, spec: Spec) -> str:
        base = str(conn.values.get("base_url") or "").strip()
        if not base and spec.servers:
            server = spec.servers[0]
            if server.startswith("/"):  # a relative server URL is relative to where the description came from
                origin = str(conn.values.get("spec_url") or "")
                base = urljoin(origin, server) if origin else ""
            else:
                base = server
        if not base:
            raise ApiError("The API description doesn't say where the API lives. Enter the API address (base URL) on the connection.")
        return base.rstrip("/")

    # ---------------------------------------------------------------- tools

    async def search(self, user_id: str, name: str | None, query: str, *, writable: bool = False) -> str:
        conn = await self.resolve(user_id, name)
        spec = await self.spec_for(user_id, conn)
        usable = [o for o in spec.operations if op_enabled(o, conn.values)]
        hits = specs.search(usable, query)
        if not hits:
            return f"No available operation in {conn.label} matches that. {len(usable)} operations are available; try different words."
        lines = [f"{conn.label}: {spec.title}. Matching operations (use the id with api_call_read{' or api_call_write' if writable else ''}):"]
        for i, op in enumerate(hits):
            lines.append(f"- {op.id}: {op.method} {op.path}: {op.summary}")
            if i < 4:
                for p in op.params:
                    lines.append(f"    {p['in']} {p['name']} ({p['type']}{', required' if p['required'] else ''})"
                                 + (f": {p['description']}" if p["description"] else ""))
                if op.body and op.body.get("fields"):
                    fields = ", ".join(f"{k} ({v['type']})" + ("*" if k in op.body.get("required", []) else "") for k, v in op.body["fields"].items())
                    lines.append(f"    body: {fields}  (* required)")
        return "\n".join(lines)

    async def call(self, user_id: str, name: str | None, operation: str, args: dict[str, Any], *, write: bool) -> str:
        conn = await self.resolve(user_id, name, writable=write)
        spec = await self.spec_for(user_id, conn)
        op = next((o for o in spec.operations if o.id == operation), None)
        if op is None or not op_enabled(op, conn.values):
            raise ApiError(f"'{operation}' isn't an operation the assistant can use on {conn.label}. Search for the right one first.")
        if write and op.is_read:
            raise ApiError(f"{operation} only reads data; use api_call_read.")
        if not write and not op.is_read:
            raise ApiError(f"{operation} changes data; use api_call_write, which asks for approval.")
        self._rate_limit(user_id, conn.conn_id)

        url, headers, body = self._build(conn, spec, op, args)
        secret = await self._secret(user_id, conn.conn_id)
        url = await self._authorise(user_id, conn, secret, headers, url)
        try:
            got = await fetch(op.method, url, headers=headers, json=body, allow=self._allow(), timeout=self._settings.api_timeout_s,
                              max_bytes=self._settings.api_max_response_kb * 1024)
        except UrlBlocked as exc:
            raise ApiError(str(exc)) from exc
        except FetchError as exc:
            raise ApiError(str(exc)) from exc
        return self._format(conn, op, got)

    def _rate_limit(self, user_id: str, conn_id: str) -> None:
        now = time.monotonic()
        hits = [t for t in self._hits.get((user_id, conn_id), []) if now - t < 60]
        if len(hits) >= self._settings.api_calls_per_minute:
            raise ApiError(f"Slow down: more than {self._settings.api_calls_per_minute} calls a minute to this API.")
        hits.append(now)
        self._hits[(user_id, conn_id)] = hits

    def _build(self, conn: ApiConn, spec: Spec, op: Operation, args: dict[str, Any]) -> tuple[str, dict[str, str], Any]:
        path_args = args.get("path") if isinstance(args.get("path"), dict) else {}
        query_args = args.get("query") if isinstance(args.get("query"), dict) else {}
        header_args = args.get("headers") if isinstance(args.get("headers"), dict) else {}
        body = args.get("body")
        declared = {(p["in"], p["name"]): p for p in op.params}

        path = op.path
        for pname in re.findall(r"{([^}/]+)}", op.path):
            value = path_args.get(pname)
            if value in (None, ""):
                raise ApiError(f"Missing path value '{pname}' for {op.id}.")
            text = str(value)
            if re.search(r"[\x00-\x1f\x7f]", text):
                raise ApiError(f"'{pname}' contains characters that aren't allowed.")
            path = path.replace("{" + pname + "}", quote(text, safe=""))
        for key in path_args:
            if ("path", key) not in declared:
                raise ApiError(f"{op.id} has no path value '{key}'.")

        pairs: list[tuple[str, str]] = []
        for key, value in query_args.items():
            if ("query", key) not in declared:
                raise ApiError(f"{op.id} has no query parameter '{key}'. Its parameters: "
                               + (", ".join(p["name"] for p in op.params if p["in"] == "query") or "none") + ".")
            for item in value if isinstance(value, list) else [value]:
                if item is not None:
                    pairs.append((key, str(item).lower() if isinstance(item, bool) else str(item)))
        for p in op.params:
            if p["in"] == "query" and p["required"] and p["name"] not in query_args:
                raise ApiError(f"Missing required query parameter '{p['name']}' for {op.id}.")

        headers: dict[str, str] = {"Accept": "application/json, */*;q=0.5", "User-Agent": "ephimerai-assistant"}
        for key, value in header_args.items():
            if key.lower() in BLOCKED_HEADERS or ("header", key) not in declared:
                raise ApiError(f"The header '{key}' can't be set.")
            text = str(value)
            if re.search(r"[\r\n\x00]", text):
                raise ApiError("Header values can't contain line breaks.")
            headers[key] = text

        payload = None
        if body is not None:
            if op.method in ("GET", "HEAD"):
                raise ApiError(f"{op.id} doesn't take a request body.")
            if not isinstance(body, (dict, list)):
                raise ApiError("The body must be a JSON object.")
            if len(json.dumps(body)) > MAX_BODY_BYTES:
                raise ApiError("The request body is too large.")
            payload = body
            headers["Content-Type"] = "application/json"
        elif op.body and op.body.get("required"):
            raise ApiError(f"{op.id} needs a body with: {', '.join(op.body.get('required') or op.body.get('fields', {}).keys())}.")

        url = self._base_url(conn, spec) + path
        if pairs:
            url += "?" + urlencode(pairs)
        return url, headers, payload

    async def _authorise(self, user_id: str, conn: ApiConn, secret: dict[str, Any], headers: dict[str, str], url: str) -> str:
        kind = conn.values.get("auth", "none")
        if kind == "api_key_header":
            headers[str(conn.values.get("auth_name") or "X-API-Key")] = str(secret.get("api_key") or "")
        elif kind == "api_key_query":
            sep = "&" if "?" in url else "?"
            url += f"{sep}{urlencode({str(conn.values.get('auth_name') or 'api_key'): str(secret.get('api_key') or '')})}"
        elif kind == "bearer":
            headers["Authorization"] = f"Bearer {secret.get('token') or ''}"
        elif kind == "basic":
            raw = f"{secret.get('username') or ''}:{secret.get('password') or ''}".encode()
            headers["Authorization"] = "Basic " + base64.b64encode(raw).decode()
        elif kind == "oauth_cc":
            headers["Authorization"] = f"Bearer {await self._client_credentials_token(user_id, conn, secret)}"
        return url

    async def _client_credentials_token(self, user_id: str, conn: ApiConn, secret: dict[str, Any]) -> str:
        key = (user_id, conn.conn_id)
        cached = self._tokens.get(key)
        if cached and cached[1] - 30 > time.monotonic():
            return cached[0]
        token_url = str(conn.values.get("token_url") or "")
        form = {"grant_type": "client_credentials", "client_id": conn.values.get("client_id") or "",
                "client_secret": secret.get("client_secret") or ""}
        if conn.values.get("scope"):
            form["scope"] = conn.values["scope"]
        try:
            got = await fetch("POST", token_url, headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
                              content=urlencode(form).encode(), allow=self._allow(), timeout=self._settings.api_timeout_s, max_bytes=65_536)
            data = json.loads(got.body or b"{}")
        except (UrlBlocked, FetchError) as exc:
            raise ApiError(f"Couldn't sign in to the API: {exc}") from exc
        except ValueError:
            raise ApiError("The API's sign-in answered with something unexpected.") from None
        if got.status >= 400 or not isinstance(data, dict) or not data.get("access_token"):
            raise ApiError("The API rejected the client credentials. Check the client ID, secret and token address.")
        self._tokens[key] = (str(data["access_token"]), time.monotonic() + float(data.get("expires_in") or 300))
        return self._tokens[key][0]

    @staticmethod
    def _format(conn: ApiConn, op: Operation, got: Any) -> str:
        ctype = got.headers.get("content-type", "")
        if got.status >= 400:
            snippet = got.body[:300].decode("utf-8", "replace").strip()
            return f"{conn.label} answered {got.status} for {op.id}. {snippet}"
        if not got.body:
            return f"{conn.label}: {op.id} succeeded ({got.status}) with no content."
        if "json" in ctype or got.body[:1] in (b"{", b"["):
            try:
                text = json.dumps(json.loads(got.body), ensure_ascii=False, separators=(",", ":"))
            except ValueError:
                text = got.body.decode("utf-8", "replace")
        elif ctype.startswith("text/") or "xml" in ctype:
            text = got.body.decode("utf-8", "replace")
        else:
            return f"{conn.label}: {op.id} returned {len(got.body):,} bytes of {ctype or 'binary data'}, which can't be shown here."
        note = ""
        if len(text) > MODEL_CHARS:
            text, note = text[:MODEL_CHARS], f"\n[Cut at {MODEL_CHARS} characters. Ask for fewer fields, filter, or use paging parameters for the rest.]"
        elif got.truncated:
            note = "\n[The response was larger than the size limit and was cut.]"
        return f"{conn.label} {op.id} -> {got.status}\n{text}{note}"
