# 0004. The MCP server verifies its own tokens and takes the tenant from them

- Status: accepted
- Code: `src/failclosed/mcp/{guard,auth,server,params,tools,repository}.py`, `tests/mcp/`, `tests/infra/test_rls.py`

## Context

An MCP server exposes functions to a model. The model writes the arguments, so
arguments are untrusted input. A common shortcut is to let a gateway or proxy
authenticate and pass identity through in a header, or to accept a tenant or account id
as a tool argument. Either way, one misconfiguration or one prompt injection reads
another tenant's data.

## Decision

- **The server verifies the bearer JWT itself**: RS256 only (no `none`, no HS256 with a
  guessable secret), issuer and audience pinned, `exp`, `iat`, `sub` and `jti` required,
  and a maximum token lifetime. Any failure is a 401 with `WWW-Authenticate` before the
  request reaches the MCP layer. Keys are generated at runtime; only the public key is
  given to the server.
- **The tenant comes from `sub`**, validated against a closed pattern, and is placed in a
  context variable for the call. No tool accepts a tenant argument: tool argument models
  forbid extra fields, so passing one is an argument error.
- **Row-level security backs it up.** Tenant tables have forced RLS on
  `current_setting('app.tenant_id')`. Reads run as a role with no superuser and no
  `BYPASSRLS`, and the queries carry no tenant filter: a missing `WHERE` cannot leak rows,
  because the database does the filtering. A test proves this from a separate login
  with neither privilege.
- **Closed-set arguments.** Each tool has a pydantic model with `extra="forbid"`, strict
  numeric types, symbol checks against the known universe, and prices as bounded decimal
  strings. Refusal messages never echo caller values or unknown argument names; the only
  symbols they name are ones already found in the served universe.
- **`tools/list` is filtered by the token's scopes**, and calling a tool outside them is
  refused, not just hidden.
- **Transport limits.** Bodies over the cap get 413 (Content-Length and streamed);
  batches are refused; the protocol is pinned to the 2025-06-18 revision and a
  mismatched version header gets 400; DNS-rebinding protection limits `Host`.
- **One audit record per tool call**: a Postgres row and a JSON log line with tenant,
  tool, outcome, reason, duration and a SHA-256 of the arguments (never the arguments).
  **If the row cannot be written, the call is refused.**

## Consequences

- Key distribution is a real task (here: a keypair made at startup, the public half
  mounted read-only). Rotation would add a key id and a small key set.
- Pinning one protocol revision means newer clients negotiate down to it. That keeps the
  surface the tests cover equal to the surface that runs.
- An audit-store outage stops tool calls. Unaudited access to money data is not an
  acceptable degraded mode.

## Alternatives considered

- **Auth at a proxy with identity passthrough.** Fine as an extra layer, not as the only
  one: the server would trust a header anyone inside the network can set.
- **Tenant as an argument checked against the token.** Works, but adds a field the
  model can get wrong and a check someone can forget. Not having the field is simpler.
