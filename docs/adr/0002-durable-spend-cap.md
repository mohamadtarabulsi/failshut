# 0002. A durable spend cap: Postgres ledger, Redis flag, worst-case reservations

- Status: accepted
- Code: `src/failclosed/llm/{ledger,daily_cap,spend_cap,gateway}.py`, `migrations/0001_llm_cost_ledger.sql`

## Context

An agent loop with a bug can spend a month's budget in minutes. Counting spend in process
memory loses the count on restart and cannot see other workers. Checking a cap only
*after* a call lets concurrent callers overshoot it together.

## Decision

- **Money is `Decimal` end to end.** Provider usage is priced with `Decimal` per-token
  rates. Redis counters hold integer micro-dollars, rounded up, so they never round spend
  away.
- **Per-provider daily cap with worst-case reservation.** Before a call, the gateway
  reserves the call's worst-case cost (input bound plus `max_output_tokens`) with one Lua
  check-and-increment. Concurrent callers cannot overshoot. After the call the
  reservation is settled to the actual cost. A failure the provider certainly did not
  bill is released. **A timeout keeps its reservation**, because the provider may have
  billed. The counter may over-state spend, never under-state it.
- **A global monthly cap from the durable ledger.** Every call writes one row to
  `llm_cost_ledger` (idempotent on request id). After each write the cap is re-evaluated
  from the ledger. Reaching it engages a flag.
- **The flag lives in Redis and Postgres.** Engaging writes Redis first (the refusal
  takes effect everywhere at once), then the durable row and an append-only event.
  If Redis loses the key, the next read rehydrates from Postgres, so a Redis flush cannot
  silently clear it. Clearing needs a named operator and a reason, writes Postgres first
  and Redis last. **The evaluator can engage the flag but never clears it**, not even at
  month rollover.
- **The flag is checked twice per call**: before any work, and again just before the
  provider call. The second check closes the race with a flag set by another worker while
  this request was being prepared.
- **Unknown state refuses.** A Redis error, an unreadable durable row or an unknown flag
  value refuses the call. If the ledger write fails, the flag is engaged: when spend can
  no longer be accounted for, spending stops.

## Consequences

- Two Redis round trips and one Postgres write per call. That is small next to an LLM
  call.
- Timeouts can make the daily counter over-count until the next UTC day. That direction
  is deliberate.
- The request that crosses the cap is served (it was admitted while under the cap); the
  next is refused everywhere. `make demo` shows this.
- Resuming after a cap is a human decision, recorded with who and why.

## Alternatives considered

- **Cap only in Redis.** Fast, but a flush or failover resets the month.
- **Cap only in Postgres.** Correct, but puts a row lock or aggregate on every call's hot
  path.
- **Provider-side budget alerts.** Useful as a backstop, but they arrive late and do not
  stop calls.
