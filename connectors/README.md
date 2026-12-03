# MCP connectors

Each connector is a standalone [Model Context Protocol](https://modelcontextprotocol.io) server (Python `mcp` SDK 2.x, stdio transport). The backend launches them as subprocesses ([backend/app/connectors/manager.py](../backend/app/connectors/manager.py)).

**Security model**
- **No stored secrets.** A connector holds no credentials. Each tool call carries only the requesting user's own, freshly refreshed credentials, in the MCP request `_meta` under `ephimerai/credentials`. They never appear in the tool arguments the model sees.
- **Default deny.** The backend exposes only allow-listed tools to the model, and the backend (not the server) marks which ones mutate external state. Those always pause for the user's approval.
- **The user's own permissions.** ERP calls run as the user, so the ERP's role-based access control applies.

| Server | Tools | Needs approval |
|---|---|---|
| `mcp_email` (Gmail API, IMAP/SMTP fallback) | `search_emails`, `read_thread`, `draft_email`, `send_email` | `send_email` |
| `mcp_social` (LinkedIn, X) | `draft_post`, `fetch_mentions`, `publish_post` | `publish_post` |
| `mcp_erp` (SAP OData, Odoo, ERPNext) | `query_erp_entity`, `get_inventory_or_order_status`, `create_erp_draft_document` | `create_erp_draft_document` |

`draft_email` and `draft_post` only compose and validate text, so nothing external changes until the matching send or publish tool is approved. Each server also has an internal `test_connection` tool. Settings uses it to verify credentials before saving them, and it is never offered to the model.

Run a server on its own for debugging: `python connectors/mcp_erp/server.py`. Set `EPHIMERAI_GMAIL_API_BASE`, `EPHIMERAI_X_API_BASE` or `EPHIMERAI_LINKEDIN_API_BASE` to point a server at a test API.

To set up accounts, see [docs/CONNECTORS.md](../docs/CONNECTORS.md).
