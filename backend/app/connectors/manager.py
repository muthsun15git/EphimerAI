"""Runs the MCP connector servers and bridges their tools into the agent.

Sandbox boundary (NemoClaw/OpenShell-style):
- Each connector is a separate process speaking MCP over stdio.
- Only tools listed in CONNECTORS are exposed to the model (default deny);
  the backend, not the server, decides which tools mutate external state and
  therefore require human approval.
- Servers hold no secrets: each call carries only the requesting user's own,
  freshly refreshed credentials in the MCP request `_meta`.
"""

import asyncio
import json
import logging
import os
import sys
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.agent.tools import Tool, ToolContext, ToolRegistry
from app.connectors.erp_profiles import ErpConfigError, ErpProfiles
from app.connectors.oauth import NeedsReconnect, OAuthFlows
from app.router.types import ProviderError, ToolSpec
from app.security.guardrails import Guardrails, ToolPolicy
from app.security.vault import Vault

log = logging.getLogger(__name__)

CREDS_KEY = "claw/credentials"
MAX_RESULT_CHARS = 12_000
CALL_TIMEOUT_S = 60


@dataclass(frozen=True)
class ToolRule:
    mutating: bool = False
    label: str = ""
    summary_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class ConnectorSpec:
    name: str
    script: str
    tools: dict[str, ToolRule]


CONNECTORS: dict[str, ConnectorSpec] = {
    "email": ConnectorSpec("email", "mcp_email/server.py", {
        "search_emails": ToolRule(),
        "read_thread": ToolRule(),
        "draft_email": ToolRule(),
        "send_email": ToolRule(True, "Send email", ("to", "subject")),
    }),
    "social": ConnectorSpec("social", "mcp_social/server.py", {
        "draft_post": ToolRule(),
        "fetch_mentions": ToolRule(),
        "publish_post": ToolRule(True, "Publish post", ("network", "text")),
    }),
    "erp": ConnectorSpec("erp", "mcp_erp/server.py", {
        "query_erp_entity": ToolRule(),
        "get_inventory_or_order_status": ToolRule(),
        "create_erp_draft_document": ToolRule(True, "Create ERP document", ("document_type",)),
    }),
}


class ConnectorError(ProviderError):
    pass


class _Server:
    def __init__(self, spec: ConnectorSpec, script: Path, env: dict[str, str]):
        self.spec = spec
        self.script = script
        self.env = env
        self.session: ClientSession | None = None
        self.tools: list[Any] = []
        self._stack: AsyncExitStack | None = None
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        stack = AsyncExitStack()
        params = StdioServerParameters(
            command=sys.executable, args=[str(self.script)], env={**os.environ, **self.env}, cwd=str(self.script.parent)
        )
        read, write = await stack.enter_async_context(stdio_client(params))
        session = await stack.enter_async_context(ClientSession(read, write))
        await session.initialize()
        self.tools = (await session.list_tools()).tools
        self._stack, self.session = stack, session

    async def stop(self) -> None:
        stack, self._stack, self.session = self._stack, None, None
        if stack:
            try:
                await stack.aclose()
            except Exception:  # the process may already be gone
                log.debug("connector %s shutdown error", self.spec.name, exc_info=True)

    async def call(self, tool: str, args: dict[str, Any], creds: dict[str, Any]) -> Any:
        for attempt in (1, 2):
            async with self._lock:
                if self.session is None:
                    await self.start()
                session = self.session
            try:
                return await asyncio.wait_for(
                    session.call_tool(tool, args, meta={CREDS_KEY: creds}), CALL_TIMEOUT_S
                )
            except TimeoutError as exc:
                raise ConnectorError(self.spec.name, f"{tool} timed out after {CALL_TIMEOUT_S}s.", retryable=True) from exc
            except Exception:
                # Crashed or closed server process: restart once, then give up.
                if attempt == 2:
                    raise
                log.warning("connector %s failed; restarting", self.spec.name, exc_info=True)
                async with self._lock:
                    await self.stop()


class ConnectorManager:
    def __init__(
        self,
        connectors_dir: Path,
        vault: Vault,
        sessionmaker: async_sessionmaker,
        oauth: OAuthFlows,
        *,
        env: dict[str, str] | None = None,
    ):
        self.dir = connectors_dir
        self.vault = vault
        self._sessionmaker = sessionmaker
        self.oauth = oauth
        self.profiles = ErpProfiles(vault, sessionmaker)
        self._servers = {
            name: _Server(spec, connectors_dir / spec.script, env or {}) for name, spec in CONNECTORS.items()
        }

    # ---------------------------------------------------------------- lifecycle

    async def start(self, registry: ToolRegistry, guardrails: Guardrails) -> None:
        results = await asyncio.gather(*(s.start() for s in self._servers.values()), return_exceptions=True)
        for server, result in zip(self._servers.values(), results):
            if isinstance(result, BaseException):
                log.error("Connector %s failed to start: %s", server.spec.name, result)
                continue
            for tool in server.tools:
                rule = server.spec.tools.get(tool.name)
                if rule is None:
                    log.info("Connector %s: tool %s is not allow-listed; not exposed", server.spec.name, tool.name)
                    continue
                self._register(server.spec.name, tool, rule, registry, guardrails)
            log.info("Connector %s ready (%d tools)", server.spec.name, len(server.tools))

    async def aclose(self) -> None:
        await asyncio.gather(*(s.stop() for s in self._servers.values()), return_exceptions=True)

    def _register(self, connector: str, tool: Any, rule: ToolRule, registry: ToolRegistry, guardrails: Guardrails) -> None:
        schema = dict(tool.input_schema)
        schema.pop("title", None)
        spec = ToolSpec(tool.name, tool.description or tool.name, schema)
        policy = ToolPolicy(tool.name, scope=connector, mutating=rule.mutating, label=rule.label or tool.name)

        async def handler(args: dict[str, Any], ctx: ToolContext, _c=connector, _t=tool.name) -> str:
            return await self.call(ctx.user_id, _c, _t, args)

        def summarize(args: dict[str, Any], _keys=rule.summary_keys) -> str:
            return " · ".join(str(args[k])[:80] for k in _keys if args.get(k))

        needs = "erp_create" if tool.name == "create_erp_draft_document" else connector
        registry.register(Tool(
            spec=spec, policy=policy, handler=handler, summarize=summarize,
            available=lambda env, _n=needs: _n in env.connected,
        ))
        guardrails.register(policy)

    # ---------------------------------------------------------------- calls

    async def call(self, user_id: str, connector: str, tool: str, args: dict[str, Any], *, creds: dict[str, Any] | None = None) -> str:
        if connector == "erp" and creds is None:
            creds = await self._erp_creds(user_id, args, create=tool == "create_erp_draft_document")
        args = {k: v for k, v in args.items() if not (connector == "erp" and k == "connection")}
        if creds is None:
            creds = await self.credentials(user_id, connector)
        if not creds:
            raise ConnectorError(connector, f"The {connector} connector is not connected. Connect it in Settings.")
        result = await self._servers[connector].call(tool, args, creds)
        text = _result_text(result)
        if getattr(result, "is_error", False):
            raise ConnectorError(connector, text.removeprefix(f"Error executing tool {tool}: "))
        return text if len(text) <= MAX_RESULT_CHARS else text[:MAX_RESULT_CHARS] + "\n[... truncated]"

    async def _erp_creds(self, user_id: str, args: dict[str, Any], *, create: bool) -> dict[str, Any]:
        try:
            profile = await self.profiles.pick(user_id, args.get("connection"), create=create)
            return await self.profiles.creds(user_id, profile)
        except ErpConfigError as exc:
            raise ConnectorError("erp", str(exc)) from exc

    async def test_erp_connection(self, user_id: str, conn_name: str) -> dict[str, Any]:
        """Sign in to a saved ERP connection and report who we are (used by the Connections dashboard)."""
        profile = next((p for p in await self.profiles.list(user_id) if p.id == conn_name), None)
        if profile is None:
            raise ConnectorError("erp", "Connection not found.")
        try:
            await self.profiles.forget(profile.id)  # always test with fresh settings
            creds = await self.profiles.creds(user_id, profile)
        except ErpConfigError as exc:
            raise ConnectorError("erp", str(exc)) from exc
        return await self.test("erp", creds)

    async def test(self, connector: str, creds: dict[str, Any]) -> dict[str, Any]:
        """Check credentials before saving them (internal tool, never shown to the model)."""
        text = await self.call("", connector, "test_connection", {}, creds=creds)
        return json.loads(text)

    # ---------------------------------------------------------------- credentials

    async def connected(self, user_id: str) -> set[str]:
        async with self._sessionmaker() as db:
            oauth = {i.name for i in await self.vault.info(db, user_id, "oauth")}
            direct = {i.name for i in await self.vault.info(db, user_id, "connector")}
        scopes = set()
        if "google" in oauth or "imap" in direct:
            scopes.add("email")
        if oauth & {"linkedin", "x"}:
            scopes.add("social")
        profiles = await self.profiles.list(user_id)
        if profiles:
            scopes.add("erp")
        if any(p.allow_create for p in profiles):
            scopes.add("erp_create")
        return scopes

    async def credentials(self, user_id: str, connector: str) -> dict[str, Any] | None:
        try:
            if connector == "email":
                if record := await self.oauth.access(user_id, "google"):
                    return {"mode": "gmail", "access_token": record["access_token"]}
                async with self._sessionmaker() as db:
                    imap = await self.vault.get(db, user_id, "connector", "imap")
                return {"mode": "imap", **imap} if imap else None
            if connector == "social":
                creds: dict[str, Any] = {}
                if record := await self.oauth.access(user_id, "linkedin"):
                    creds["linkedin"] = {"access_token": record["access_token"], "person_id": record.get("person_id")}
                if record := await self.oauth.access(user_id, "x"):
                    creds["x"] = {"access_token": record["access_token"], "user_id": record.get("user_id"),
                                  "username": record.get("username")}
                return creds or None
            if connector == "erp":
                async with self._sessionmaker() as db:
                    return await self.vault.get(db, user_id, "connector", "erp")
        except NeedsReconnect as exc:
            raise ConnectorError(connector, str(exc)) from exc
        return None


def _result_text(result: Any) -> str:
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        if isinstance(structured, dict) and set(structured) == {"result"}:
            structured = structured["result"]
        return json.dumps(structured, ensure_ascii=False, default=str)
    return "\n".join(getattr(c, "text", "") for c in getattr(result, "content", []) if getattr(c, "text", None))
