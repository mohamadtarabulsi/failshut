# agentfuse

Fail-closed infrastructure for LLM agents that touch money.

When an agent can spend money (on model calls) or act on money (by reading accounts and
checking orders), the dangerous failures are the quiet ones: a cost counter that resets on
restart, a stop flag that reads as "go" when Redis is down, a tool that trusts the model to
say whose account it is, or a test suite that skips its database tests and reports green.
This repository is a small, complete system built around one rule: **when the state needed
to make a safe decision cannot be read, the answer is no.**

It has four parts. The first three make up the agent path; the fourth stands apart from it:

| Part | What it does |
|---|---|
| **LLM gateway** (`src/agentfuse/llm`) | Routes each request through PII scrubbing, a prompt-cache guard, a per-model circuit breaker, a per-provider daily cap, a global spend cap and a durable cost ledger, with fallback across models: your own provider adapters, or any text model OpenRouter serves. |
| **Locked-down MCP server** (`src/agentfuse/mcp`, `src/agentfuse/rails`) | Three read-only tools over synthetic market data. It verifies its own JWTs, takes the tenant from the token, validates closed-set arguments, audits every call, refuses everything while a kill switch is engaged, and refuses option orders with unbounded loss. |
| **Verification kit** (`tests`, `tools`, `.github/workflows/ci.yml`) | Tests on real Postgres and Redis that fail rather than skip when those are missing, row-level security proven from a non-privileged login, and a mutation gate that fails a change whose guards the tests do not pin. |
| **Point-in-time data guards** (`src/agentfuse/pit`) | For machine-learning training data and backtests, not for the agent: nothing in the gateway or the MCP server uses them. They keep a model trained, or a strategy tested, on history from seeing a value before it was known: as-of reads, a bitemporal store, a CI check for reads not bounded in time, and purged k-fold splits with an embargo. |

The tests and the demo run on synthetic data and scriptable fake providers, so they need
no API keys; to call real models, give the gateway an OpenRouter key (see [Any model
through OpenRouter](#any-model-through-openrouter)). There is no vendor data and there are
no real thresholds: every limit is an example value, marked as illustrative, not
production.

## Architecture

### Gateway pipeline

```mermaid
flowchart TD
    R[LLMRequest: request id, tier, messages, declared static blocks] --> F1{spend flag set?}
    F1 -- yes --> X1[refuse: spend_cap_engaged]
    F1 -- unreadable --> X3[refuse: spend_flag_unavailable]
    F1 -- no --> P[scrub PII and secrets in every message]
    P --> C[build cache prefix from declared static blocks only]
    C --> M[next model in the tier]
    M --> B{breaker open?}
    B -- open --> M
    B -- closed / probe --> LR{"write ledger row, reserved at the worst case<br/>(locks the month: spent + in flight + worst &lt;= cap?)"}
    LR -- request id already used --> X5[refuse: duplicate_request]
    LR -- durable spend flag engaged --> X1
    LR -- ledger unreachable --> X6[refuse: ledger_unavailable]
    LR -- month has no room --> M
    LR -- written --> D{reserve the worst case<br/>under the provider's daily cap}
    D -- over cap --> M
    D -- unreadable --> X4[refuse: daily_cap_unavailable]
    D -- reserved --> F2{spend flag set? re-checked}
    F2 -- yes --> X1
    F2 -- unreadable --> X3
    F2 -- no --> CALL[provider call with explicit timeout]
    CALL -- certainly not billed --> REL[row released at zero] --> M
    CALL -->|"billing unknown: timeout, dropped connection, broken reply, cancelled"| EST[(row kept at the worst case: estimated)]
    CALL -->|"ok, or a refusal with usage"| S[(row and daily counter settled to the exact cost)]
    S --> E{settled spend >= cap?}
    E -- yes --> FLAG[engage flag: Redis first, then Postgres]
    M -- no models left --> NM{did the month's settled spend<br/>leave no room for it?}
    NM -- yes --> FLAG2[engage flag, refuse: spend_cap_engaged]
    NM -- no --> X2[refuse: no_model_available, with the trail]
```

### MCP request path

```mermaid
flowchart TD
    H[HTTP request to /mcp] --> A{bearer JWT valid?<br/>asymmetric alg, iss, aud, exp, lifetime}
    A -- no --> E401[401]
    A -- yes --> V{protocol version header<br/>pinned to 2025-06-18?}
    V -- no --> E400[400]
    V -- yes --> PO{POST?}
    PO -- no --> E405[405]
    PO -- yes --> SZ{body over the cap?}
    SZ -- yes --> E413[413]
    SZ -- no --> ONE{one JSON-RPC 2.0 request or notification?}
    ONE -- no --> E400
    ONE -- yes --> T[tenant := token tenant claim, in a context variable]
    T --> K{kill switch CLEAR?<br/>unknown or unreadable = HALT}
    K -- no --> REF[refused result]
    K -- yes --> S{tool in token scopes?}
    S -- no --> REF
    S -- yes --> P{arguments match the closed-set model?}
    P -- no --> REF
    P -- yes --> TOOL[tool runs with a timeout<br/>tenant reads under RLS as a non-bypass role, checked per read]
    TOOL --> K2{kill switch still CLEAR?}
    K2 -- no --> REF
    K2 -- yes --> AU[(audit row + JSON log line)]
    REF --> AU
    AU -- row not written --> REF2[refused: audit_unavailable]
```

## Use it in your project

agentfuse is a library first; the demo services are thin wrappers around it. It needs
Python 3.12+, Postgres and Redis (CI tests Postgres 16 and Redis 7). Both stores are on the
admission path by design: when either cannot be read, calls are refused. Run Redis with
`maxmemory-policy noeviction`, so that a full Redis refuses writes (and calls) rather than
dropping keys: a dropped key is rebuilt or read from Postgres, and never reads as "go",
but each rebuild is a burst of ledger reads.

### Install and create the tables

```bash
pip install "agentfuse @ git+https://github.com/mohamadtarabulsi/agentfuse"
# extras go before the @: "agentfuse[anthropic,gate] @ git+https://..." adds the
# Anthropic SDK and the mutation gate's coverage dependency (OpenRouter needs no extra)

export AGENTFUSE_DATABASE_URL=postgresql://app@localhost:5432/app?search_path=agentfuse
export AGENTFUSE_REDIS_URL=redis://localhost:6379/0
agentfuse-migrate            # applies the packaged migrations, once each
agentfuse-migrate --print-sql > agentfuse.sql   # or hand the SQL to your own migration tool
```

agentfuse is not published on PyPI, and a project there under that name would not be this
one, so install from the repository or from a wheel you build with
`pip wheel --no-deps -w dist .` (without `--no-deps`, `pip wheel` also writes a wheel for
every dependency). Both URLs are required: there is no default, so a process that was not
told where its stores are stops at start-up instead of reaching a local database by
accident. `agentfuse-migrate` prints the database and schema it applied the migrations to.
Naming a schema in `search_path` (create it first) keeps the tables out of yours; the
suite passes with every table in one. Only asyncpg, which agentfuse uses, reads
`?search_path=` in a URL; psql and psycopg refuse it. `?options=-csearch_path%3Dagentfuse`
names the schema in a form all three accept, for a URL your own tools share. The printed
SQL records each version in `agentfuse_schema_migrations` as `agentfuse-migrate` does, so
running the command after the file was applied applies nothing twice. Apply the file as
the login role in `AGENTFUSE_DATABASE_URL`, with the same `search_path`: the tables belong
to whoever runs it, and nothing in it grants another role access to them. A DBA applying
it for that role runs, for example,
`psql -v ON_ERROR_STOP=1 -c 'SET ROLE app' -c 'SET search_path = agentfuse' -f agentfuse.sql`.

The tenant-data migration creates the app role named by `AGENTFUSE_DB_APP_ROLE`
(`agentfuse_app` by default), a `NOLOGIN` role without `BYPASSRLS`, and refuses to reuse
an existing role of that name that can log in or bypass row-level security. The role that
runs the migrations owns the tables, and the MCP server's login role switches to the app
role for every tenant read, so it must be a member of it; run the migrations as that login
role. Roles belong to the whole Postgres cluster, and every member of the app role can read
the tenant tables of each database that ran the migrations with it, so deployments that
share a cluster (staging and production on one instance, say) each set their own
`AGENTFUSE_DB_APP_ROLE` before their first migration (the printed SQL carries it too), as
they set their own Redis key prefix. A login role with `CREATEROLE` creates the app role
and grants it to itself, but only while the role does not exist yet. Otherwise a DBA runs
this once (with the app role's name), and then the login role runs `agentfuse-migrate`;
when a step is missing, the migration stops and its hint names the statement:

```sql
CREATE ROLE agentfuse_app NOLOGIN NOBYPASSRLS;
GRANT agentfuse_app TO app;                  -- the login role in AGENTFUSE_DATABASE_URL
-- Unless app owns the schema (CREATE SCHEMA agentfuse AUTHORIZATION app), also:
GRANT USAGE, CREATE ON SCHEMA agentfuse TO app;
GRANT USAGE ON SCHEMA agentfuse TO agentfuse_app;
```

From Postgres 16 on, a membership granted `WITH SET FALSE` does not let the login role
switch to the app role; a plain `GRANT` leaves that option as it is, so the hint says
`GRANT agentfuse_app TO app WITH SET TRUE`.

Every setting is an `AGENTFUSE_*` environment variable read by `Settings.from_env()`;
[`.env.example`](.env.example) lists them with their example values. An unknown
`AGENTFUSE_*` name stops start-up (`UnknownSettingError` lists it), so a misspelled limit
cannot leave the default in force; so does an infinite or negative limit, or a timeout
above an hour. Processes that share caps and switches must share
`AGENTFUSE_REDIS_KEY_PREFIX`; two deployments on one Redis must not.

### The LLM gateway

```python
from agentfuse.core import Settings, configure_logging
from agentfuse.llm import LLMRequest, Message, ModelSpec, create_gateway

configure_logging()
service = await create_gateway(
    Settings.from_env(),
    providers=[MyProvider("primary"), MyProvider("backup")],
    models=[
        ModelSpec(name="main", provider="primary", price=PRICE),
        ModelSpec(name="fallback", provider="backup", price=PRICE),
    ],
    tiers={"standard": ["main", "fallback"]},
)
try:
    response = await service.gateway.complete(
        LLMRequest(tier="standard", messages=(Message(role="user", content="..."),), max_output_tokens=200)
    )
finally:
    await service.aclose()
```

[`examples/gateway_quickstart.py`](examples/gateway_quickstart.py) runs as is.

- **A provider** is any object with a `name` and an async `complete(ProviderRequest)`
  that honours `request.timeout_s` and returns a `ProviderResponse` (text and token
  usage). Its errors say what was billed: `ProviderUnavailableError`,
  `ProviderRateLimitedError` and `ProviderValidationError` mean the request certainly was
  not, so its reservation is released; a timeout, a lost connection or any other
  exception keeps the worst case. They also say whether to try the next model: an
  unavailable, rate-limited or timed-out provider falls back, while
  `ProviderValidationError` and `ProviderRefusalError` are raised from `complete()` to
  your code, as is any exception that is not a `ProviderError` (after the worst case is
  kept). A reply that is not a `ProviderResponse` breaks the contract: it raises
  `TypeError`, counts against the provider's breaker and keeps the worst case.
  `OpenRouterProvider` ([below](#any-model-through-openrouter)) and
  `agentfuse.llm.providers.anthropic.AnthropicProvider` (extra `anthropic`) are two.
- **Cancelling a call** (a timeout around `complete()`, a client that went away) leaves
  no row `reserved`: cancelled before the provider was called, the attempt is released;
  while it runs, the worst case is kept as `estimated`; after it replied, the exact cost
  is recorded. This bookkeeping runs in its own task, so a cancel scope that cancels at
  every await cannot cut it short. A ledger update that fails (a database stall longer
  than the statement timeout) is retried in the background until it lands.
- **Shutting down:** `service.aclose()` drains the gateway before it closes the pool
  (with `build_gateway`, call `await stack.gateway.drain()` before closing yours).
  `drain()` stops new calls, which are refused with `gateway_closed`, then waits up to
  its timeout (5 s by default, illustrative) for the calls in flight, including any your
  server has just cancelled, and for all of their bookkeeping. It returns `False` if it
  gave up; each row it could not write is then logged, see
  [Rows left reserved](#rows-left-reserved).
- **Every refusal** raises a `GatewayRefusedError` subclass with a stable `reason`:
  `spend_cap_engaged`, `spend_flag_unavailable`, `ledger_unavailable`,
  `daily_cap_unavailable`, `duplicate_request`, `no_model_available` and a few more.
  Nothing was sent to a provider unless the response says so.
- **Two caps limit spend; the tier budget only alerts.** Before a provider is called, the
  call's worst case is reserved under `AGENTFUSE_DAILY_CAP_USD_PER_PROVIDER` (per
  provider, per UTC day) and `AGENTFUSE_GLOBAL_MONTHLY_CAP_USD` (all spend, per UTC
  month). A model that does not fit is skipped for the next one in its tier; when none
  fits the call is refused (`no_model_available`, with `daily_cap_exceeded` or
  `monthly_cap_exceeded` in the trail), and when settled spend leaves no model room under
  the monthly cap the spend flag engages (`spend_cap_engaged`) until an operator clears
  it. `AGENTFUSE_TIER_MONTHLY_BUDGET_USD` refuses nothing: once per tier and UTC month,
  at 50, 75, 90 and 100 percent of it (illustrative thresholds,
  `agentfuse.llm.budgets.ALERT_THRESHOLDS_PCT`), it logs a `budget.threshold_crossed`
  warning and writes an `llm_budget_alerts` row. The values in `.env.example` are
  illustrative.
- **A request id is billed once.** `LLMRequest.request_id` defaults to a fresh UUID. Pass
  your own idempotency key to make retries safe: a second request with the same id is
  refused (`DuplicateRequestError`) unless every earlier attempt was certainly not billed.
  A key is 8 to 128 characters of letters, digits, `.`, `_`, `:` and `-`
  (`invoice-2026-0001`, not `invoice/2026/0001`); any other fails pydantic validation when
  the `LLMRequest` is built.
- **Messages are bounded.** `Message.content` holds at most 200,000 characters (an
  illustrative bound); a longer message fails pydantic validation when you build the
  `Message`, before the gateway sees it. The text sent on may be longer than the bound
  once scrubbed, because a placeholder is longer than most values it replaces; the
  worst case reserved before the call counts the text as sent.
- **PII and secrets are scrubbed, best effort.** Every message is matched on normalised
  copies (zero-width and other format characters dropped, or read as spaces; fullwidth
  forms folded; backslash escapes read as escaped text, so a secret inside a JSON string,
  a structured log record or JSON inside JSON is found) and only the matched spans are
  replaced with typed placeholders such as `[redacted:api_key]`: values after
  secret-named keys (`API_KEY=`, `API Key:`, `**Password:**`, `apiKey: string = "..."`),
  `Authorization` headers, JWTs, common token prefixes, PEM private-key blocks (from the
  BEGIN line to the END line, whatever lies between), emails, SSNs, card numbers, IPv4
  addresses and phone numbers. The scan repeats until it finds nothing new, so scrubbing
  is idempotent (for text that stays under the 1 Mi-character scrub bound once
  scrubbed). Names, postal addresses, bank account numbers and secrets written as prose
  are not caught; the module docstring of `agentfuse.llm.pii` has the full table. The
  cost is linear, from about 0.1 to 1 s per MiB of ordinary text to about 6 s per MiB
  for the worst inputs found (illustrative, one laptop core). A request whose messages
  hold more than 1,024 characters is scrubbed in a worker thread, one such request at a
  time per event loop, so the default executor stays free for its other work (such as
  the DNS lookup of each new connection); a shorter one is scrubbed on the event loop,
  in a few milliseconds at most, so it never waits behind long ones. The regex engine
  holds the GIL while it matches, so the thread does not make scrubbing free: while a
  long message is scrubbed, the event loop runs in slices and stalls for up to tens of
  milliseconds at a time, and a burst of long messages slows every call in the process.
  Where long messages are common, run more worker processes. `scrub()` keeps dict keys
  that scrub to the same placeholder apart (`[redacted:email]#2`). It errs on the side
  of redacting, and ordinary financial numbers are sometimes caught: on synthetic text,
  about 70% of random ten-digit ids or volumes read as phone numbers, a line of six
  four-digit index levels holds a Luhn-valid "card" 27% of the time, and dotted four-part
  numbers read as IPv4 addresses (epoch timestamps, ISO dates, prices, signed P&L, option
  symbols, certificates and public keys are left alone). Keep secrets out of prompts
  anyway.
- **Static blocks are for static text.** Blocks declared for the prompt cache are refused
  when they look like live data in a layout the guard knows (dates, times, amounts with
  a currency, epoch timestamps, and market or account words with a value: `Spot: 101.5`,
  `Unrealized P&L: -1,250.50`, `Margin used: 45,000.00`, `ACME closed at 101.25`), and
  template field values that read as a number, a date or a time are refused too. The
  text check is a heuristic: a bare number, a ticker and a price, or a layout it does not
  know passes, so put live data in `messages`. When a reviewed block of fixed text trips
  it (`US equities trade from 9:30 to 16:00 ET.`), name the kinds it may hold:
  `blocks.declare("hours", text, allow=("clock_time",))`; the kinds are listed in
  `agentfuse.llm.cache_guard.LIVE_DATA_KINDS`. PII is always refused, and that includes
  the scrubber's false positives (a list of strike prices that reads as a phone number,
  `Secret: never share it.`): reword such a block; the error names the kind.
- **Prices** are `ModelPrice` per million tokens; a model that charges more for long
  prompts takes a `LongContextPrice` as well, used for the whole call above its threshold
  and for the worst case reserved before it.
- **Text only.** The gateway sends text messages and returns text; tool use, images and
  streaming are not proxied.
- **Your own pool and client:** `build_gateway(db, redis, ...)` takes any connection
  source and a `redis.asyncio` client instead of building them from settings.

### Any model through OpenRouter

One [OpenRouter](https://openrouter.ai) key reaches models from many vendors, and
`OpenRouterProvider` puts each of them behind the gateway. It needs no extra:

```python
from agentfuse.llm.providers.openrouter import OpenRouterProvider, openrouter_models

# Ids from openrouter.ai/models, most preferred first, priced from OpenRouter's model list.
models = await openrouter_models(["mistralai/mistral-nemo", "meta-llama/llama-3.1-8b-instruct"])
provider = OpenRouterProvider(models)  # reads OPENROUTER_API_KEY, or pass api_key=
service = await create_gateway(
    Settings.from_env(),
    providers=[provider],
    models=models,
    tiers={"standard": [model.name for model in models]},
)
# On shutdown: await service.aclose(), then await provider.aclose().
```

[`examples/openrouter_quickstart.py`](examples/openrouter_quickstart.py) takes the model
ids as arguments and makes one call. What the adapter does to keep the ledger honest:

- **Prices come from OpenRouter, rounded up.** `openrouter_models()` reads the per-token
  prices of the models you name from OpenRouter's public model list (no key needed), turns
  them into a `ModelPrice` rounded up to six places per million tokens (a higher rate for
  long prompts becomes a `LongContextPrice`), and refuses every model whose worst case it
  cannot bound, naming each one and why: a router such as `openrouter/auto`, whose price
  is variable; a model that answers with images or audio; a fee per request; a price field
  the adapter does not know. Prices are read when you call it, so call it again and
  rebuild the gateway to pick up a change. `ModelSpec`s with prices you set work too, as
  long as their provider is `"openrouter"`.
- **OpenRouter may not charge more than that.** Each request names one model and sends its
  prices as `provider.max_price`: OpenRouter may try another host of the same model, but
  only at those prices or below, and fails the request when none is available. The adapter
  never retries; the gateway's fallback, breakers and caps decide what happens next.
- **Errors say what was billed.** OpenRouter answers with an error status only before a
  model starts on the request, so those cost nothing: a bad key, no credits (402), an
  unknown model (404) and no host within `max_price` release the reservation and fall back
  to the next model, a malformed request (400) is raised to you, and a moderation block is
  raised as a `ProviderRefusalError` recorded at $0. A timeout status (408), an error
  inside a `200` answer, and a lost connection or a timeout once connected may have been
  billed: they keep the worst case, or record the usage OpenRouter reports with them.
- **One provider name, one daily cap.** Every model reached this way has the provider name
  `openrouter`, so `AGENTFUSE_DAILY_CAP_USD_PER_PROVIDER` caps them together. Breakers are
  per model, so one failing model does not stop the others.
- **A higher bill is logged.** When the `cost` OpenRouter reports is above what the same
  usage costs at the model's prices, the adapter logs `openrouter_cost_above_card`; the
  ledger keeps its own figure.

### The MCP server

```python
from agentfuse.mcp import TOOLS, create_mcp_app

service = await create_mcp_app(Settings.from_env(), market=MyMarket(), tools=[*TOOLS, MY_TOOL])
# service.app is an ASGI app: serve it with uvicorn, and await service.aclose() on shutdown.
```

[`examples/mcp_server.py`](examples/mcp_server.py) adds a tool to the built-in three.

- **Tokens** come from your identity provider: set `AGENTFUSE_MCP_JWKS_URL` (or
  `AGENTFUSE_MCP_PUBLIC_KEY_FILE` for one PEM public key), the issuer and the audience,
  and the claim and pattern that name the tenant. With `AGENTFUSE_MCP_RESOURCE_URL` and
  `AGENTFUSE_MCP_AUTHORIZATION_SERVERS` set, the server publishes the OAuth metadata that
  MCP clients use to find where to get a token.
- **What a token must carry:** a signature in one of `AGENTFUSE_MCP_ALGORITHMS`; `iss`
  and `aud` equal to the configured issuer and audience; `exp` and `iat`, at most
  `AGENTFUSE_MCP_TOKEN_MAX_LIFETIME_S` apart; and the tenant claim
  (`AGENTFUSE_MCP_TENANT_CLAIM`, `sub` by default), matching
  `AGENTFUSE_MCP_TENANT_PATTERN` in full. A missing claim is a 401. Scopes are read from
  `scope` and `scp`, each a space-separated string or a list. The built-in tools need
  `quotes:read`, `positions:read` and `risk:check` (`BUILTIN_SCOPES`); a token without a
  tool's scope is refused that tool.
- **Host names:** the server accepts only the `Host` headers in
  `AGENTFUSE_MCP_ALLOWED_HOSTS` (DNS-rebinding protection; `localhost` and `127.0.0.1`
  with an explicit port by default) and answers 421 to any other. List a host as clients
  send it: `mcp.example.com` (or `localhost`) on the scheme's default port,
  `mcp.example.com:*` for any explicit port. Names match exactly as written: list them in
  lower case without a trailing dot, as HTTP clients send them. A request that carries an
  `Origin` header, as a browser's does, is refused with 403 whatever its host, and no
  setting allows one: connect from a server-side MCP client.
- **Your tools** are `ToolSpec`s: a name, a scope, a pydantic model with
  `extra="forbid"` for the arguments, and an async handler. Each runs only for tokens
  with its scope, inside the caller's tenant (`current_tenant()`), with the timeout, the
  kill switch and the audit row around it. A handler returns a `ToolOutput` whose payload
  holds JSON values; a finite `Decimal` is sent as plain decimal text, and any other type
  (a datetime, a NaN) fails the call as `internal_error`, so convert it first.
- **Your tools' own tables are not isolated for you.** `current_tenant()` is the verified
  tenant, but a handler's own queries read whatever its connection may read. Filter each
  one by `current_tenant()`, or read under row-level security as the built-in tools do:
  give the table a policy like the one migration `0005_tenant_rls.sql` puts on
  `tenant_accounts` (`USING (tenant_id = current_setting('app.tenant_id', true))`),
  `ENABLE` and `FORCE ROW LEVEL SECURITY` on it, grant the app role `SELECT` on it and
  `USAGE` on its schema, and read in one transaction, from any driver:

  ```sql
  SET LOCAL ROLE agentfuse_app;                       -- AGENTFUSE_DB_APP_ROLE
  SELECT set_config('app.tenant_id', $1, true);       -- $1: current_tenant()
  SELECT row_security_active('customer_accounts');    -- refuse the call unless true
  SELECT balance FROM customer_accounts WHERE account_id = $2;
  ```

- **Tenant data** for the built-in tools is read from `tenant_accounts` and
  `tenant_positions` under row-level security, as the app role (`AGENTFUSE_DB_APP_ROLE`);
  pass `tenants=` to read it from elsewhere.
  The policy is forced on the table owner too, so a role that writes these rows and does
  not bypass row-level security names the tenant in the same transaction first,
  `SELECT set_config('app.tenant_id', $1, true)`, once per tenant; a maintenance role
  with `BYPASSRLS` writes across tenants.

### The rails and guards on their own

- `agentfuse.rails.bounded_loss.check_order(legs, account, max_loss_limit_usd=...)` is a
  pure function: no database, no network. It returns a verdict with the structure, the
  refusal and the worst-case loss.
- `agentfuse.rails.kill_switch.KillSwitch`: call `await switch.refuse_while_engaged()`
  before any action your own services take, and operate it with the CLI below. Build it
  with `KillSwitch.from_settings(settings, db, redis)`, where `db` is a connection source
  such as `PoolSource` and `redis` comes from `make_redis`: it reads the same Redis key
  (`AGENTFUSE_REDIS_KEY_PREFIX`) and confirmation phrase as the CLI and the MCP server,
  so one `engage` from the CLI stops your services and the MCP server alike.
- `agentfuse.pit` is for machine-learning training data and backtests, not for the agent
  path: nothing in the gateway or the MCP server uses it. It holds an as-of contract, a
  bitemporal store, a lookahead check and purged k-fold splits with an embargo, so that a
  model trained, or a strategy tested, on history never sees a value before it was known.
  `PitStore.record` returns `False` for a version it already holds, so a load can be
  rerun; a different value for the same event and knowledge times raises
  `PitConflictError` (record a restatement at a later knowledge time instead). Both times
  must be timezone-aware (a naive one raises `PitAsofError`: stored as UTC, a local
  wall-clock time would become visible hours early or late), and the value finite (NaN
  and the infinities raise `ValueError`). Nothing is written when either is refused, and
  `pit_observations` refuses a non-finite value from any other writer too.

### Logs

The library only emits [structlog](https://www.structlog.org) events and configures
nothing on import. Call `configure_logging()` once for JSON lines on standard output, or
`configure_logging(stdlib=True)` to hand them to `logging` under `agentfuse.*` logger
names. Events logged at `critical` need a person: `kill_switch.redis_unreadable`,
`spend_cap.engaged`, `mcp.audit_write_failed`, `mcp.row_security_off` and the rest. To
list them all, search the installed package:

```bash
grep -rn --include='*.py' 'logger.critical' "$(python -c 'import agentfuse, os; print(os.path.dirname(agentfuse.__file__))')"
```

The console scripts write their log lines to standard error, so the JSON that `status`
prints on standard output can be piped as is.

### In your CI

Two console scripts check a project's own code. [`docs/ci-gates.md`](docs/ci-gates.md)
covers their settings, exit codes, limits and a GitHub Actions job for each.

- `agentfuse-pit-check` fails the build when code reads a point-in-time table without
  bounding both time axes (settings under `[tool.agentfuse.pit]` in `pyproject.toml`).
  It needs only the standard library: install it with `pip install --no-deps`, so that
  agentfuse's runtime dependencies cannot clash with your pins.
- `agentfuse-mutation-gate --base origin/main` breaks the comparisons, guards and
  `raise` statements on the changed lines one at a time and fails the build when no test
  notices (settings under `[tool.agentfuse.mutation]`). Beyond the standard library it
  needs only `coverage`: install it in your test environment with `pip install --no-deps`
  beside `coverage[toml]>=7.5`, so that agentfuse's runtime dependencies cannot clash
  with your pins.

## Operating it

Two switches stop an agent, and neither is an MCP tool: an agent can be stopped by them
but can never clear them. Both commands read the same `AGENTFUSE_*` settings as the
services, read the confirmation phrase for `clear` from standard input (so it stays out
of shell history), and record every attempt, refused ones included.

| Command | What it does |
|---|---|
| `agentfuse-kill-switch status` | Prints the effective and the durable mode. Exit 0 when CLEAR, 3 otherwise (an unreadable Redis reads as HALT), and 1, with nothing on standard output, when the durable record in Postgres cannot be read. |
| `agentfuse-kill-switch engage --mode HALT --reason R --actor A` | Every MCP tool refuses (`PAUSE` or `HALT`). |
| `agentfuse-kill-switch clear --reason R --actor A` | Resumes, given the phrase in `AGENTFUSE_KILL_SWITCH_CONFIRMATION`. |
| `agentfuse-spend-cap status` | Prints the flag, month-to-date spend, spend in flight (attempts still reserved at their worst case) and the cap. Exit 0 CLEAR, 3 ENGAGED, 1 when unreadable, and 4 when Redis reads CLEAR but the durable record reads ENGAGED: the gateway still refuses, at the ledger write after its first checks, until `engage` sets Redis too or `clear` resumes. |
| `agentfuse-spend-cap engage --reason R --actor A` | The gateway refuses every call. |
| `agentfuse-spend-cap clear --reason R --actor A` | Resumes spending, given the phrase in `AGENTFUSE_SPEND_CAP_CONFIRMATION`. Refused while month-to-date spend is at or above the cap: raise `AGENTFUSE_GLOBAL_MONTHLY_CAP_USD` or wait for the UTC month to roll over. |

Either command exits 2, having read and changed nothing, when its settings are refused
(a missing URL, an unknown `AGENTFUSE_*` name), so a monitor that runs `status` should
alert on every exit other than 0, not only on 3.

Both act on scope `global`, the one the services read; another scope also needs
`--custom-scope`, so a typo cannot engage a switch that nothing reads. Each command prints
the Redis key it acted on (`status` as `redis_key`), so a process started with a different
`AGENTFUSE_REDIS_KEY_PREFIX` shows up as a different key. Their log lines go to standard
error.

```bash
agentfuse-kill-switch engage --reason "agent looping" --actor you
agentfuse-kill-switch clear --reason "loop fixed" --actor you \
  <<< "I confirm the cause is fixed and it is safe to resume"
```

### Rows left reserved

An attempt's ledger row is left `reserved` at the worst case, and nothing settles it
later, when its worker stops mid-call (killed, out of memory, its host lost), or when the
worker shuts down while it cannot write the row: the database was down or stalled, and
`drain()` gave up retrying. In the second case the worker logs
`gateway.ledger_update_failed` (critical) with the row (`call_id`, `model`) and what it
should hold (`state`, `cost_usd`, `usage`); write that, as below. A row left `reserved`
keeps counting against the monthly cap as spend in flight, so a month can refuse calls
(`no_model_available`, with `monthly_cap_exceeded` in the trail) while `status` reads
CLEAR; `status` shows the amount as `in_flight_usd`.

```sql
-- A row named by a gateway.ledger_update_failed line: write the state and cost it logged.
UPDATE llm_cost_ledger SET state = '<state>', cost_usd = <cost_usd>, recorded_at = now()
WHERE call_id = '<call_id>' AND model = '<model>' AND state = 'reserved';
```

For the rest, rows older than any call can last (the provider timeout plus the
statement timeouts, or longer while a live worker still retries its write through a
database outage; one hour here, illustrative) are such rows:

```sql
SELECT request_id, provider, model, cost_usd, occurred_at
FROM llm_cost_ledger
WHERE state = 'reserved' AND occurred_at < now() - interval '1 hour';

-- Billing unknown: keep the worst case, now as spend rather than in flight.
UPDATE llm_cost_ledger SET state = 'estimated', recorded_at = now()
WHERE state = 'reserved' AND occurred_at < now() - interval '1 hour';
```

Release a row at zero (`state = 'released', cost_usd = 0`) only when the provider's own
usage records show it billed nothing. A trigger keeps the monthly totals in step with
either update.

## Design decisions and trade-offs

Each decision has an ADR in [`docs/adr`](docs/adr).

- **Sliding-window breaker per model** ([0001](docs/adr/0001-sliding-window-breaker.md)).
  A success does not reset the failure count, so a flapping provider still trips it.
  After the cooldown exactly one caller probes. Trade-off: state is per process, so each
  instance pays up to the threshold in failed calls before it opens.
- **Durable spend cap** ([0002](docs/adr/0002-durable-spend-cap.md)). Each attempt's
  ledger row is written before the provider is called, reserved at the worst-case cost
  under a lock on the month's totals, so concurrent calls cannot pass the monthly cap
  together. The row is settled to the exact cost, released at zero when the call
  certainly was not billed, or kept at the worst case when billing is unknown (a
  timeout, a dropped connection, a call cancelled while the provider ran): totals can
  over-count, never under-count. A lost daily counter is rebuilt from the ledger,
  counting each attempt in flight once. When settled spend leaves no room for any model,
  a flag engages that survives a Redis flush, and only an operator clears it. The locked
  transaction also reads the flag's durable row, so an engage whose Redis write failed,
  or one made under another key prefix, still refuses. A request id is billed once.
  Trade-off: Postgres is on every call's path (one locked transaction before the call,
  one update after), so an unreachable ledger refuses calls.
- **Fail-closed kill switch** ([0003](docs/adr/0003-fail-closed-kill-switch.md)). An
  unknown, missing or unreadable state reads as HALT. Engage writes Redis first, so it
  takes effect immediately; clear writes Postgres first, so the decision is on record
  before tools resume. A CLEAR in Redis is confirmed against the durable row on every
  read, so an engage whose Redis write failed still refuses. Clearing needs a
  confirmation phrase, and the switch is not an MCP tool. Trade-off: a Redis or
  Postgres outage stops every tool.
- **MCP auth inside the server** ([0004](docs/adr/0004-mcp-auth-in-server.md)). There is
  no identity passthrough and no tenant argument. Row-level security is enforced
  underneath, as a role that cannot bypass it. A call that cannot be audited is refused.
  Trade-off: protocol revision 2025-06-18 is pinned, so newer clients negotiate down.
- **Real Postgres and Redis in tests** ([0005](docs/adr/0005-real-db-tests-over-mocks.md)).
  Each test runs in a transaction that is rolled back. With no database the run fails;
  nothing is skipped.
- **One attempt is one billable request.** The optional hosted-model adapter (off by
  default) sets `max_retries=0` and uses no server-side model fallback. The gateway owns
  retries and fallback, and the ledger prices the model that was actually asked for.
- **Money is `Decimal` end to end.** Integer micro-dollars (rounded up) are used where
  Redis needs integers. Losses are shown in cents, rounded up.
- **Bounded loss is judged by what fills, not by what the caller says.** The check
  computes the expiry payoff of the position the order would leave on its underlying
  (current holdings at their marks plus the order's fills at their limit prices), using an
  OCC/OSI symbol parser, and reports that position's worst-case loss in cents, rounded up.
  An unbounded result (a naked short call, short stock) is refused. A bounded one is
  allowed when it is within the limit, or when the order does not increase the worst-case
  loss of the position before it, so an account over its limit can still sell shares or
  write covered calls. If the position before could lose without limit, the order must
  also fit the limit on its own, so one stray short share cannot switch the limit off. A
  short call covered by the caller's own shares is a covered call; the same order from an
  account without shares is a naked short, whatever its label says. Trade-off: a position
  is valued at one expiry, so calendars are refused and options held long on another
  expiry count as worthless; the limit applies per underlying, not across the account.
- **A diff-scoped mutation gate instead of a coverage target.** It flips comparisons,
  shifts boundaries and constants, deletes guard branches and turns added `raise`
  statements into `pass` on changed lines only, in a scratch copy of the commit. Each
  mutant runs against the test files that execute its line, and a kill counts only if it
  repeats on the mutant and those tests pass again on the clean source. Trade-off: the
  covering set is found per test file, which is coarser than per test, every run is a
  fresh interpreter, and a mutant that breaks collection is reported as undecidable
  (exit 2), never as killed.
- **The point-in-time scan is lexical.** It is not a SQL parser: the obvious parser is
  GPL-licensed and this project keeps to permissive dependencies (see [Licence](#licence)).
  It checks every query block in Python strings and `.sql` files, treats an interpolated
  table name as a point-in-time table, and counts a bound only where it filters the table
  (an outer join's `ON` clause does not filter its preserved side). It catches unbounded
  reads in the shapes listed in [`docs/ci-gates.md`](docs/ci-gates.md) and states its
  limits there. The bitemporal store and its tests cover the semantics.

## How to run this repository

Requirements: Python 3.12 and Docker with Compose 2.24+ (for Postgres 16 and Redis 7).

```bash
make install   # .venv with the package and dev tools
make up        # Postgres, Redis, the gateway on :8080 and the MCP server on :8765 (127.0.0.1 only)
make test      # the suite, on real Postgres and Redis
make demo      # the four scenarios; `make demo-logs` also shows the log lines they emit
make check     # lint, mypy --strict, point-in-time scan, tests, licences
make secrets   # gitleaks 8.19+ over the tree and the history
make down      # stop and delete volumes
```

`make demo` runs, against real Postgres and Redis:

1. **Provider outage.** The gateway falls back to the next model. After three failures the
   breaker stops calling the dead provider. After the cooldown, one probe closes it.
2. **Spend cap.** A concurrent burst against a shared $0.01 monthly cap (illustrative)
   cannot pass it: calls that do not fit fall back to a cheaper model. Once settled spend
   leaves room for no model, the flag engages, and a second client is refused before any
   provider call.
3. **Kill switch.** HALT makes all three MCP tools refuse. A wrong confirmation phrase is
   refused and recorded. The right one restores service, and the audit rows show every
   call.
4. **Naked short.** Selling a call from an account with no shares is refused, with
   `max loss unbounded`. Adding a long wing gives an allowed credit spread with its max
   loss. The same short call from an account holding the shares is an allowed covered call.

Each scenario checks its own claims (the demo exits 1 if one fails) and rolls back what it
wrote, so it can be rerun.

With the stack up, you can call both services directly. MCP tokens are signed with a
keypair made at startup:

```bash
curl -s http://127.0.0.1:8080/v1/complete -H "Content-Type: application/json" \
  -d '{"prompt":"Summarise the report for ops@example.com","max_output_tokens":200}'

TOKEN=$(docker compose run --rm --no-deps setup python -m demo.keys token /keys ACCT-DEMO-0001)
curl -s http://127.0.0.1:8765/mcp \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" -H "MCP-Protocol-Version: 2025-06-18" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"get_quote","arguments":{"symbol":"ALFA"}}}'

docker compose exec mcp-server agentfuse-kill-switch engage --reason drill --actor you
docker compose exec -T mcp-server agentfuse-kill-switch clear --reason "drill over" --actor you \
  <<< "I confirm the cause is fixed and it is safe to resume"
```

Without Docker, use your own Postgres 16 and Redis 7 with two empty databases, one for the
demo and one for the tests (the suite refuses a database that holds committed rows):

```bash
cp .env.example .env                        # then point the four URLs at your servers
set -a && . ./.env && set +a
make install && . .venv/bin/activate
agentfuse-migrate && python -m demo.seed    # the demo database
make test demo                              # the suite applies its own migrations
python -m demo.keys init /tmp/agentfuse-keys
python -m demo.serve_mcp &                  # reads AGENTFUSE_MCP_PUBLIC_KEY_FILE
python -m demo.serve_gateway &
```

CI (`.github/workflows/ci.yml`) runs: ruff (Google docstrings, no blind excepts,
annotations, complexity at most 10), `mypy --strict`, the point-in-time scan, pytest with
Postgres 16 and Redis 7 service containers followed by the demo, the documented Compose
stack end to end, the mutation gate on pull requests, a self-test that commits an unpinned
guard in a scratch clone and expects the gate to go red, gitleaks over the tree and the
history, and a licence check (permissive licences only, apart from the two MPL-2.0
packages named under [Licence](#licence)). A version tag runs
`.github/workflows/release.yml`, which builds, checks and installs the package, then
publishes it to PyPI ([docs/releasing.md](docs/releasing.md)).

## Layout

```
src/agentfuse/
  core/        Decimal money, clocks, atomic Redis counters, DB sources, settings, logging
  llm/         gateway, breaker, daily cap, spend cap, ledger, PII scrub, cache guard, providers
  mcp/         HTTP guard, JWT verification, tenancy, closed-set params, tools, audit, server
  rails/       kill switch, bounded-loss check (OSI parser, payoff-based max loss)
  pit/         for ML data and backtests: as-of reads, bitemporal store, lookahead check, purged k-fold
  cli/         agentfuse-migrate, agentfuse-kill-switch, agentfuse-spend-cap
  tools/       agentfuse-mutation-gate, agentfuse-pit-check
  migrations/  ledger, breaker transitions, kill switch, tool audit, tenants + RLS, PIT table
examples/      the gateway (your provider, or OpenRouter) and the MCP server in your own code
demo/          synthetic market, local servers, the four scenarios
tools/         the mutation gate's self-test
tests/         core, llm, mcp, rails, pit, infra (RLS), tools (gate, scan, no-skip meta tests)
docs/          five decision records (adr/), the CI gates in your own project (ci-gates.md),
               releasing to PyPI (releasing.md)
```

## What is deliberately left out, and why

This is the safety layer, not the strategy. Everything that decides *what* to do is left
out, because it is the private part of the work, and because the infrastructure is easier
to evaluate on its own:

- signals, features, forecasting models and their training, and anything about how
  decisions or position sizes are made;
- prompts;
- market-data vendor integrations, broker and account code, and compliance material;
- real limits. Every number here is an illustrative example.

The tools are read-only, and there is no order execution. A check that says an order *may*
be placed is a different system from one that places it.

## Origin

agentfuse distils the engineering behind Falak, my private automated investment system.
That system runs more than 60,000 tests on real Postgres. Its LLM calls go through
multi-model tiers with circuit breakers and hard cost caps, and its risk limits are
enforced in plain code outside the AI, where a model's output cannot move them. The code here was
written fresh for this repository, to show those patterns in a form that can be read, run
and tested in a few minutes.

## Licence

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).

Every dependency of an installed package, with or without the `anthropic` and `gate`
extras, is under a permissive licence (MIT, BSD, Apache-2.0, PSF, ISC). The `dev` extra
(tests, linting, type checking) brings in two packages under MPL-2.0, a file-level licence
that applies to those packages' own files: `certifi`, through `httpx`, which the tests use as
an HTTP client, and `pathspec`, through `mypy`. Neither is modified or bundled here.
`make licenses` and CI fail on any other licence outside the permissive set.
