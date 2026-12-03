# Universal API connector

Connect any service that publishes an OpenAPI 3.x or Swagger 2.0 description (ticketing, CRM, an internal tool) from **Connections > Other systems (APIs)**. Give it the address of the description (or paste it), the sign-in, and press *Save and test*.

The assistant gets three generic tools however big the API is, which keeps the prompt small:
- `api_search_operations`: find what the API can do, by describing the task; returns operation ids with their parameters.
- `api_call_read`: run a read-only (GET) operation.
- `api_call_write`: run an operation that changes data. It always shows the exact request and waits for your approval, and it only exists when you turned on *Let the assistant change data*.

## Which operations the assistant may use
The **Operations** button previews everything in the description. Tick the ones the assistant may use, or leave the list empty to allow every read-only operation. Changing data needs **both** the switch and the operation being ticked. You can try a read-only call from the same panel, exactly as the assistant would make it.

## Sign-in
None, API key in a header or in the address, bearer token, user name and password, or OAuth client credentials (the token is fetched and reused until it expires). Credentials are stored encrypted, added to requests on the server, and are never shown to the model, in results, or in error messages.

## Safety (hardening)
- **Server-side request forgery:** only http/https, no user name or password in the address, and the host is resolved by the server; every address it resolves to must be public (not loopback, private, link-local such as the cloud metadata address, carrier-grade NAT, multicast or reserved). The request is then made to *that* address, so a DNS answer that changes afterwards (rebinding) can't redirect it, and TLS still checks the certificate against the real name. Decimal, hex, octal and IPv4-in-IPv6 spellings of an address are caught because the check is on what the name resolves to.
- **Redirects** are followed by hand, at most 3, only to the same host, never from https to http, and each hop is checked again.
- **Internal APIs:** by default only public hosts are reachable. An administrator can allow specific internal hosts with `API_ALLOWED_HOSTS` (names, addresses or CIDR ranges, comma separated). People can't grant this to themselves.
- **Descriptions** are read defensively: size limit (5 MB), complexity limit (stops alias "bombs" and absurd nesting), YAML `safe_load` only, and `$ref` is only followed inside the document (never fetched), with a depth limit and cycle protection.
- **Values** the model supplies are checked against the operation: unknown parameters are refused, path values are URL-quoted so they can't become a new path, query or fragment, headers must be declared and can't carry credentials or line breaks, request bodies are size-limited.
- **Limits:** responses are capped (`API_MAX_RESPONSE_KB`, default 1024) and cut to 8000 characters for the model, calls time out (`API_TIMEOUT_S`, default 20), and each connection is limited to `API_CALLS_PER_MINUTE` (default 60).
- Mark a connection **Restricted** and a conversation that reads from it stays on the local model (see SOVEREIGNTY.md). Roles can allow or refuse the whole connector with the `api` scope (`scope:api`), and the organisation's rules can too.

## Limits to know
- JSON request bodies only (no file uploads or form posts); responses that aren't text or JSON are summarised, not shown.
- Operation search is keyword based over ids, paths and summaries, so a well-described API works best.
- Only the first 1000 operations of a very large description are read.
- OpenAPI `securitySchemes` are not read: you choose the sign-in on the connection.
- Verified against a real local API (a FastAPI app serving its own description) and in a real browser; not yet against a third-party SaaS API.
