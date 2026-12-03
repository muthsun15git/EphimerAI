"""MCP server: LinkedIn and X (Twitter) posting via the user's own OAuth2 tokens.

Credentials arrive per call in the MCP request `_meta` under "ephimerai/credentials":

  {"linkedin": {"access_token": "...", "person_id": "..."},
   "x": {"access_token": "...", "user_id": "...", "username": "..."}}

Only connected networks are present. `publish_post` changes external state; the
assistant backend requires the user's approval in the UI before calling it.

Run standalone:  python connectors/mcp_social/server.py   (stdio transport)
"""

import os
from datetime import date
from typing import Any, Literal

import httpx
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

X_API = os.environ.get("EPHIMERAI_X_API_BASE", "https://api.x.com/2").rstrip("/")
LINKEDIN_API = os.environ.get("EPHIMERAI_LINKEDIN_API_BASE", "https://api.linkedin.com").rstrip("/")
CREDS_KEY = "ephimerai/credentials"
LIMITS = {"x": 280, "linkedin": 3000}

Network = Literal["linkedin", "x"]

mcp = MCPServer(
    "ephimerai-social",
    instructions="Draft and publish posts to the user's own LinkedIn and X accounts, and read X mentions.",
)


def _creds(ctx: Context, network: str) -> dict[str, Any]:
    meta = ctx.request_context.meta or {}
    creds = (meta.get(CREDS_KEY) or {}).get(network)
    if not isinstance(creds, dict) or not creds.get("access_token"):
        name = "LinkedIn" if network == "linkedin" else "X"
        raise ToolError(f"{name} is not connected. Connect it in Settings.")
    return creds


def linkedin_version() -> str:
    """LinkedIn's versioned API wants a recent YYYYMM release; versions stay live
    for about a year, so two months back is always supported."""
    override = os.environ.get("EPHIMERAI_LINKEDIN_VERSION")
    if override:
        return override
    today = date.today()
    month = today.month - 2
    year = today.year + (month - 1) // 12
    month = (month - 1) % 12 + 1
    return f"{year}{month:02d}"


def _check(resp: httpx.Response, network: str) -> dict[str, Any]:
    name = "LinkedIn" if network == "linkedin" else "X"
    if resp.status_code == 401:
        raise ToolError(f"{name} rejected the access token (it may have expired). Reconnect {name} in Settings.")
    if resp.status_code == 403:
        detail = resp.text[:200]
        raise ToolError(f"{name} refused the request (missing permission or API access tier): {detail}")
    if resp.status_code == 429:
        raise ToolError(f"{name} rate limit reached. Try again later.")
    if resp.status_code >= 400:
        raise ToolError(f"{name} API error {resp.status_code}: {resp.text[:200]}")
    return resp.json() if resp.content else {}


def _validate(network: str, text: str) -> str:
    text = text.strip()
    if not text:
        raise ToolError("The post is empty.")
    limit = LIMITS[network]
    if len(text) > limit:
        raise ToolError(f"The post is {len(text)} characters; {network} allows {limit}. Shorten it.")
    return text


async def publish_linkedin(creds: dict[str, Any], text: str, transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    author = f"urn:li:person:{creds['person_id']}"
    async with httpx.AsyncClient(base_url=LINKEDIN_API, timeout=30, transport=transport) as http:
        resp = await http.post(
            "/rest/posts",
            headers={
                "Authorization": f"Bearer {creds['access_token']}",
                "LinkedIn-Version": linkedin_version(),
                "X-Restli-Protocol-Version": "2.0.0",
            },
            json={
                "author": author,
                "commentary": text,
                "visibility": "PUBLIC",
                "distribution": {"feedDistribution": "MAIN_FEED", "targetEntities": [], "thirdPartyDistributionChannels": []},
                "lifecycleState": "PUBLISHED",
                "isReshareDisabledByAuthor": False,
            },
        )
        _check(resp, "linkedin")
    post_urn = resp.headers.get("x-restli-id", "")
    return {
        "published": True, "network": "linkedin", "id": post_urn,
        "url": f"https://www.linkedin.com/feed/update/{post_urn}/" if post_urn else None,
    }


async def publish_x(creds: dict[str, Any], text: str, transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    async with httpx.AsyncClient(base_url=X_API, timeout=30, transport=transport) as http:
        data = _check(
            await http.post("/tweets", headers={"Authorization": f"Bearer {creds['access_token']}"}, json={"text": text}),
            "x",
        )
    tweet_id = data.get("data", {}).get("id")
    username = creds.get("username") or "i"
    return {
        "published": True, "network": "x", "id": tweet_id,
        "url": f"https://x.com/{username}/status/{tweet_id}" if tweet_id else None,
    }


async def x_mentions(creds: dict[str, Any], max_results: int, transport: httpx.AsyncBaseTransport | None = None) -> list[dict[str, Any]]:
    async with httpx.AsyncClient(base_url=X_API, timeout=30, transport=transport) as http:
        data = _check(
            await http.get(
                f"/users/{creds['user_id']}/mentions",
                headers={"Authorization": f"Bearer {creds['access_token']}"},
                params={
                    "max_results": max(5, min(max_results, 100)),
                    "tweet.fields": "created_at,author_id,conversation_id",
                    "expansions": "author_id",
                    "user.fields": "username,name",
                },
            ),
            "x",
        )
    users = {u["id"]: u for u in data.get("includes", {}).get("users", [])}
    return [
        {
            "id": t["id"], "text": t["text"], "created_at": t.get("created_at"),
            "author": "@" + users.get(t.get("author_id"), {}).get("username", "unknown"),
            "url": f"https://x.com/i/web/status/{t['id']}",
        }
        for t in data.get("data", [])
    ][:max_results]


# ---------------------------------------------------------------- tools


@mcp.tool()
async def draft_post(ctx: Context, network: Network, text: str) -> dict[str, Any]:
    """Prepare a post for the user to review; nothing is published. Checks the network's
    length limit (X: 280, LinkedIn: 3000). Call publish_post once the user wants it posted."""
    _creds(ctx, network)
    text = _validate(network, text)
    return {
        "draft": True, "network": network, "text": text, "characters": len(text), "limit": LIMITS[network],
        "note": "Not published. Call publish_post to publish; the user will be asked to approve.",
    }


@mcp.tool()
async def publish_post(ctx: Context, network: Network, text: str) -> dict[str, Any]:
    """Publish a post to the user's LinkedIn or X account. Requires the user's approval in the app."""
    creds = _creds(ctx, network)
    text = _validate(network, text)
    if network == "linkedin":
        return await publish_linkedin(creds, text)
    return await publish_x(creds, text)


@mcp.tool()
async def fetch_mentions(ctx: Context, network: Network = "x", max_results: int = 10) -> list[dict[str, Any]]:
    """Fetch recent posts that mention the user. Supported for X (requires an X API plan
    that includes reading). LinkedIn does not offer mentions for personal accounts."""
    if network == "linkedin":
        raise ToolError("LinkedIn does not provide a mentions API for personal accounts.")
    return await x_mentions(_creds(ctx, "x"), int(max_results))


if __name__ == "__main__":
    mcp.run("stdio")
