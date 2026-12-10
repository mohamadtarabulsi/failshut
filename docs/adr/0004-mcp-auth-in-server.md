# 0004. The MCP server verifies its own tokens and takes the tenant from them

- Status: accepted
- Code: `src/failclosed/mcp/{guard,auth,config,app,server,params,tools,repository}.py`, `tests/mcp/`, `tests/infra/test_rls.py`

## Context

An MCP server exposes functions to a model. The model writes the arguments, so
arguments are untrusted input. A common shortcut is to let a gateway or proxy
authenticate and pass identity through in a header, or to accept a tenant or account id
as a tool argument. Either way, one misconfiguration or one prompt injection reads
another tenant's data.

## Decision

- **The server verifies the bearer JWT itself**: asymmetric algorithms only (RS256 by
  default; `none` and every HMAC algorithm are refused at construction, so a public key
  can never double as a shared secret), issuer and audience pinned, `exp`, `iat` and the
  tenant claim required, and a maximum token lifetime. Any failure is a 401 with
  `WWW-Authenticate` before the request reaches the MCP layer.
- **Keys come from one source, chosen by configuration**: a PEM file holding the issuer's
  public key, or an identity provider's JWKS URL. JWKS keys are picked by `kid`, cached,
  and fetched with a timeout off the event loop; an unknown `kid` or an unreachable key
  set is a 401, never a fallback to "accept". The server never holds a private key.
- **The tenant comes from one token claim** (`sub` by default; an identity provider may
  put it in another claim, such as an organization id), must match a configured pattern in
  full, and is placed in a context variable for the call. No tool accepts a tenant
  argument: tool argument models forbid extra fields, so passing one is an argument error.
- **Scopes come from `scope` (a space-separated string) or `scp` (a list)**, bounded in
  count and length. `jti` is optional: when it is absent, the audit record carries a
  SHA-256 prefix of the token instead, so a call can still be traced to its token.
- **OAuth protected-resource metadata (RFC 9728)** is served at
  `/.well-known/oauth-protected-resource/...` when a resource URL and authorization
  servers are configured, and every 401 names it in `WWW-Authenticate`, so a standard MCP
  client can find where to get a token.
- **Row-level security backs it up.** Tenant tables have forced RLS on
  `current_setting('app.tenant_id')`. Reads run as a role with no superuser and no
  `BYPASSRLS`, and the queries carry no tenant filter: a missing `WHERE` cannot leak rows,
  because the database does the filtering. A test proves this from a separate login
  with neither privilege. Roles are cluster-wide, so the migration refuses to reuse an
  existing app role that has `SUPERUSER`, `BYPASSRLS` or `LOGIN`, every read checks
  `row_security_active()` for both tables after switching role and refuses if it is off,
  and the role is a setting (`FAILCLOSED_DB_APP_ROLE`): a member of one deployment's role
  could read the tenant tables of every database that granted it, so deployments that
  share a cluster name one each.
- **Closed-set arguments.** Each tool has a pydantic model with `extra="forbid"`, strict
  numeric types, symbol checks against the known universe, and prices as bounded decimal
  strings. Refusal messages never echo caller values or unknown argument names; the only
  symbols they name are ones already found in the served universe.
- **`tools/list` is filtered by the token's scopes**, and calling a tool outside them is
  refused, not just hidden. Each tool declares its own scope, so a project can add tools
  with new scopes without touching the server.
- **Transport limits.** Only `POST` is served (405 otherwise), so no standing event
  stream can pin a connection past its token's expiry. Bodies over the cap get 413
  (Content-Length and streamed); a body the parser cannot take (bad UTF-8, a 5,000-digit
  number, deep nesting) gets 400, never a 500; the body must be one JSON-RPC 2.0 request
  or notification with a string or integer id and object params, and a method the server
  does not serve gets a fixed "method not found". The protocol is pinned to the
  2025-06-18 revision and a mismatched version header gets 400; DNS-rebinding protection
  limits `Host`; websocket upgrades are closed with 1008. Error statuses from the MCP SDK
  are sent with fixed bodies, and a 401 names no library exception.
- **The kill switch is read before and after each tool**, so a switch engaged while a
  tool runs stops its result too. An exception a tool did not expect becomes an
  `internal_error` refusal: its class goes to the audit row and the log, its text nowhere.
- **One audit record per tool call**: a Postgres row and a JSON log line with tenant,
  tool, outcome, reason, duration and a SHA-256 of the arguments (never the arguments).
  **If the row cannot be written, the call is refused.**

## Consequences

- Key distribution is a real task. The demo makes a keypair at startup and mounts only
  the public half; a deployment points the server at its identity provider's JWKS URL,
  which also handles rotation (a new `kid` is fetched on first sight).
- Pinning one protocol revision means newer clients negotiate down to it. That keeps the
  surface the tests cover equal to the surface that runs.
- An audit-store outage stops tool calls. Unaudited access to money data is not an
  acceptable degraded mode.

## Alternatives considered

- **Auth at a proxy with identity passthrough.** Fine as an extra layer, not as the only
  one: the server would trust a header anyone inside the network can set.
- **Tenant as an argument checked against the token.** Works, but adds a field the
  model can get wrong and a check someone can forget. Not having the field is simpler.
