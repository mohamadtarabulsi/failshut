# failclosed

Fail-closed infrastructure for LLM agents that touch money.

When an agent can spend money (on model calls) or act on money (by reading accounts and
checking orders), the dangerous failures are the quiet ones: a cost counter that resets on
restart, a stop flag that reads as "go" when Redis is down, a tool that trusts the model to
say whose account it is, or a test suite that skips its database tests and reports green.
This repository is a small, complete system built around one rule: **when the state needed
to make a safe decision cannot be read, the answer is no.**

It has three parts:

| Part | What it does |
|---|---|
| **LLM gateway** (`src/failclosed/llm`) | Routes each request through PII scrubbing, a prompt-cache guard, a per-model circuit breaker, a per-provider daily cap, a global spend cap and a durable cost ledger, with fallback across models. |
| **Locked-down MCP server** (`src/failclosed/mcp`, `src/failclosed/rails`) | Three read-only tools over synthetic market data. It verifies its own JWTs, takes the tenant from the token, validates closed-set arguments, audits every call, refuses everything while a kill switch is engaged, and refuses option orders with unbounded loss. |
| **Verification kit** (`tests`, `tools`, `.github/workflows/ci.yml`) | Tests on real Postgres and Redis that fail rather than skip when those are missing, row-level security proven from a non-privileged login, point-in-time guards, and a mutation gate that fails a change whose guards the tests do not pin. |

Everything runs on synthetic data and scriptable fake providers. There are no API keys, no
vendor data and no real thresholds: every limit is an example value, marked as
illustrative, not production.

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
    H[HTTP POST /mcp] --> A{bearer JWT valid?<br/>asymmetric alg, iss, aud, exp, lifetime}
    A -- no --> E401[401]
    A -- yes --> V{protocol version header<br/>pinned to 2025-06-18?}
    V -- no --> E400[400]
    V -- yes --> SZ{body over the cap?}
    SZ -- yes --> E413[413]
    SZ -- no --> ONE{one JSON-RPC message?}
    ONE -- no --> E400
    ONE -- yes --> T[tenant := token tenant claim, in a context variable]
    T --> K{kill switch CLEAR?<br/>unknown or unreadable = HALT}
    K -- no --> REF[refused result]
    K -- yes --> S{tool in token scopes?}
    S -- no --> REF
    S -- yes --> P{arguments match the closed-set model?}
    P -- no --> REF
    P -- yes --> TOOL[tool runs with a timeout<br/>tenant reads under RLS as a non-bypass role]
    TOOL --> AU[(audit row + JSON log line)]
    REF --> AU
    AU -- row not written --> REF2[refused: audit_unavailable]
```

## Design decisions and trade-offs

Each decision has an ADR in [`docs/adr`](docs/adr).

- **Sliding-window breaker per model** ([0001](docs/adr/0001-sliding-window-breaker.md)).
  A success does not reset the failure count, so a flapping provider still trips it.
  After the cooldown exactly one caller probes. Trade-off: state is per process, so each
  instance pays up to the threshold in failed calls before it opens.
- **Durable spend cap** ([0002](docs/adr/0002-durable-spend-cap.md)). The worst-case cost
  is reserved atomically before each call and settled after. A timeout, a cancelled call
  or a broken provider response keeps its reservation and is written to the ledger at
  that worst case, so both totals can over-count but never under-count. The monthly cap
  is computed from the Postgres ledger, and its flag survives a Redis flush. Only an
  operator clears it. Trade-off: per call, three or four Redis round trips, a ledger
  insert and a month-to-date sum.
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
  shifts boundaries and constants, and deletes guard branches on changed lines only. Each
  mutant runs against the test files that execute its line. Trade-off: the covering set
  is found per test file, which is coarser than per test, and a mutant that breaks
  collection is reported as undecidable (exit 2), never as killed.
- **The point-in-time scan is lexical.** It is not a SQL parser: the obvious parser is
  GPL-licensed and this project keeps to permissive dependencies. It catches the common
  mistake (a read bounded on event time but not on knowledge time). The bitemporal store
  and its tests cover the semantics.

## How to run

Requirements: Python 3.12 and Docker (for Postgres 16 and Redis 7).

```bash
make install   # .venv with the package and dev tools
make up        # Postgres, Redis, the gateway on :8080 and the MCP server on :8765 (127.0.0.1 only)
make test      # the suite, on real Postgres and Redis
make demo      # four scenarios; `python -m demo.run --logs` also shows the alert lines
make check     # lint, mypy --strict, point-in-time scan, tests, licences
make down      # stop and delete volumes
```

`make demo` runs, against real Postgres and Redis:

1. **Provider outage.** The gateway falls back to the next model. After three failures the
   breaker stops calling the dead provider. After the cooldown, one probe closes it.
2. **Spend cap.** A burst crosses a shared $0.01 cap (illustrative). The next request is
   refused, and a second client is refused before any provider call.
3. **Kill switch.** HALT makes all three MCP tools refuse. A wrong confirmation phrase is
   refused and recorded. The right one restores service, and the audit rows show every
   call.
4. **Naked short.** Selling a call from an account with no shares is refused, with
   `max loss unbounded`. Adding a long wing gives an allowed credit spread with its max
   loss. The same short call from an account holding the shares is an allowed covered call.

Each scenario checks its own claims (the demo exits 1 if one fails) and rolls back what it
wrote, so it can be rerun.

With the stack up, you can talk to the MCP server directly. Tokens are signed with a
keypair made at startup:

```bash
TOKEN=$(docker compose run --rm --no-deps setup python -m demo.keys token /keys ACCT-DEMO-0001)
curl -s http://127.0.0.1:8765/mcp \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" -H "MCP-Protocol-Version: 2025-06-18" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"get_quote","arguments":{"symbol":"ALFA"}}}'

# The operator switch (reads the confirmation phrase from stdin when clearing):
docker compose exec mcp-server failclosed-kill-switch engage --reason drill --actor you
docker compose exec -T mcp-server failclosed-kill-switch clear --reason "drill over" --actor you \
  <<< "I confirm the cause is fixed and it is safe to resume"
```

Without Docker, point `FAILCLOSED_TEST_DATABASE_URL` and `FAILCLOSED_TEST_REDIS_URL` (see
`.env.example`) at your own Postgres 16 and Redis 7. The suite applies its migrations
itself.

CI (`.github/workflows/ci.yml`) runs: ruff (Google docstrings, no blind excepts,
annotations, complexity at most 10), `mypy --strict`, the point-in-time scan, pytest with
Postgres 16 and Redis 7 service containers followed by the demo, the mutation gate on pull
requests, a self-test that commits an unpinned guard in a scratch clone and expects the
gate to go red, gitleaks over the tree and the history, and a permissive-licence check.

## Layout

```
src/failclosed/
  core/    Decimal money, clocks, atomic Redis counters, DB sources, settings, logging
  llm/     gateway, breaker, daily cap, spend cap, ledger, PII scrub, cache guard, providers
  mcp/     HTTP guard, JWT verification, tenancy, closed-set params, tools, audit, server
  rails/   kill switch, bounded-loss check (OSI parser, payoff-based max loss)
  pit/     asof contract, bitemporal store, lookahead check, purged k-fold with embargo
  cli/     failclosed-migrate, failclosed-kill-switch
migrations/  ledger, breaker transitions, kill switch, tool audit, tenants + RLS, PIT table
demo/        synthetic market, local servers, the four scenarios
tools/       mutation gate (+ self-test), point-in-time scan
tests/       core, llm, mcp, rails, pit, infra (RLS), tools (gate, scan, no-skip meta tests)
docs/adr/    five decision records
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

failclosed distils the engineering behind Falak, my private automated investment system.
That system runs more than 60,000 tests on real Postgres. Its LLM calls go through
multi-model tiers with circuit breakers and hard cost caps, and its risk limits are
enforced in plain code outside the AI, where a model's output cannot move them. The code here was
written fresh for this repository, to show those patterns in a form that can be read, run
and tested in a few minutes.

## Licence

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
