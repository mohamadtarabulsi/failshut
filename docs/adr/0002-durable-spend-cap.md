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
- **A global monthly cap from the durable ledger.** Every attempt that may have been
  billed writes one row to `llm_cost_ledger`, idempotent on request id, provider and
  model. A completed call is priced from its usage. An attempt whose billing is unknown (a
  timeout, a cancellation while in flight, a provider that broke its contract) is written
  at its reserved worst case and marked `estimated`, so the ledger over-counts as the
  daily counter does, rather than missing spend. After each write the cap is re-evaluated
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

- Per call: three or four Redis round trips (the flag twice, the reservation and its
  settlement), one ledger insert and one month-to-date `SUM` over the ledger's
  time index. Admission uses only Redis; the Postgres work happens after the provider
  answers. It is small next to an LLM call, but it is not free, and a busy deployment
  would cache the month total or keep a running sum.
- Timeouts make both totals over-count: the daily counter until the next UTC day, and
  the month by the worst case of each attempt with unknown billing. That direction is
  deliberate.
- The request that crosses the cap is served (it was admitted while under the cap); the
  next is refused everywhere. `make demo` shows this.
- Resuming after a cap is a human decision, recorded with who and why.

## Alternatives considered

- **Cap only in Redis.** Fast, but a flush or failover resets the month.
- **Cap only in Postgres.** Correct, but admission itself would need a row lock or a
  serialised check-and-reserve before every call, so concurrent callers queue on the
  database. Here admission is one atomic Redis script and Postgres is written after the
  call.
- **Provider-side budget alerts.** Useful as a backstop, but they arrive late and do not
  stop calls.
