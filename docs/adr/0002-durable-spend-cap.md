# 0002. A durable spend cap: the ledger row comes first, reservations everywhere

- Status: accepted
- Code: `src/failclosed/llm/{ledger,daily_cap,spend_cap,gateway}.py`,
  `src/failclosed/migrations/0001_llm_cost_ledger.sql`, `src/failclosed/cli/spend_cap.py`

## Context

An agent loop with a bug can spend a month's budget in minutes. Counting spend in process
memory loses the count on restart and cannot see other workers. Checking a cap only
*after* a call lets concurrent callers overshoot it together. And any spend that happens
without a durable record (a timeout, a cancelled caller, a crashed worker, a retried
request) is spend the cap never sees.

## Decision

- **Money is `Decimal` end to end.** Provider usage is priced with `Decimal` per-token
  rates. Redis counters hold integer micro-dollars, rounded up, so they never round spend
  away.
- **The ledger row is written before the provider is called.** Each attempt inserts a
  `reserved` row into `llm_cost_ledger` at its worst-case cost (input bound plus
  `max_output_tokens`). If the row cannot be written, the call is not made. After the call
  the row becomes `billed` (the exact price of the usage the provider reported, including a
  refusal that consumed tokens), `released` at zero (a failure the provider certainly did
  not bill), or `estimated` at the worst case (a timeout, a connection dropped after the
  request was sent, a broken reply, a caller cancelled while the provider ran). Cancelling
  the caller never cuts this bookkeeping short: the steps before the provider call and the
  settling after it run in their own task, so a caller cancelled before the call has its
  attempt released and one cancelled after it still records the exact cost. An update
  that the database refuses or times out is retried in the background until it lands.
  Shutting down drains the gateway first: new calls are refused, and the calls in flight
  and their bookkeeping finish before the pool closes. A row a crashed worker leaves
  `reserved`, or one a draining worker could not write before it gave up (it logs the
  state and cost the row should hold), keeps counting at its worst case. The ledger can
  over-count; it cannot miss an attempt that may have billed.
- **The monthly cap is a reservation too.** A trigger keeps running totals per UTC month
  (`llm_spend_months`: spent, and reserved in flight). The reservation locks the month's
  row, checks `spent + in flight + worst case <= cap` and inserts the ledger row in one
  transaction, so concurrent callers cannot pass the cap together. A model that does not
  fit is skipped like one over its daily cap, so a cheaper model can still serve.
- **One request id, one billable request.** The same transaction refuses a request id that
  an earlier call used for an attempt that billed or may have billed. A retry, a replayed
  queue message or a duplicate delivery cannot bill twice; only an id whose attempts were
  all released can be used again.
- **Per-provider daily cap with worst-case reservation in Redis.** One Lua
  check-and-increment per call; settled to the actual cost afterwards, released when the
  provider certainly did not bill, kept when it may have. If Redis loses a counter (a
  restart without persistence, a failover), or a new UTC day has none yet, the next
  reservation rebuilds it from the day's ledger rows before admitting anything, so losing
  Redis does not hand out a second day's budget. Those rows include attempts whose own
  reservation has not happened yet (the row is written first); the rebuild names them in
  a set beside the counter, and their reservations then add nothing, so a burst at the
  start of a day counts each attempt once. The set also holds a marker that nothing
  removes: a counter found without it lost its set (Redis evicted that key alone) and is
  rebuilt too, rather than counting those attempts twice. An attempt reserves on the
  counter of its ledger row's UTC day, even when midnight passes between the two, so each
  day's counter and ledger cover the same attempts. A counter's TTL must outlive its day.
- **Reaching the cap engages a flag only an operator clears.** When the month's settled
  spend leaves no room for a call that no model in its tier can fit, the gateway engages
  the spend flag. A call crowded out only by calls still in flight is refused without
  engaging it, since those may settle lower; so is a call whose worst case alone is larger
  than the whole cap. The flag lives in Redis (read on every call) and Postgres (the
  durable row and an append-only event log). Engaging writes Redis first; if Redis loses
  the key, the next read rehydrates from Postgres. If the durable write fails, the process
  keeps refusing and retries it on every call until it lands. **The gateway can engage the
  flag but never clears it**, not even at month rollover. `failclosed-spend-cap clear`
  needs a named operator, a reason and a confirmation phrase; it refuses while settled
  spend is at or above the cap, and records every refused attempt.
- **The flag is checked three times per call**: in Redis before any work, in Postgres
  inside the reservation transaction, and in Redis again as the last step before the
  provider call, which closes the race with a flag set by another worker while this
  request was being prepared. The durable read means an engage that reached Postgres but
  not the Redis key this gateway reads (a failed Redis write, or an operator's shell with
  another `FAILCLOSED_REDIS_KEY_PREFIX`) still refuses every call. It costs one more
  statement in a transaction that is already open.
- **Unknown state refuses.** A Redis error, an unreadable ledger or durable row, or an
  unknown flag value refuses the call.

## Consequences

- Postgres is on the admission path: every attempt is one short transaction that locks
  its month's totals row, so reservations for the same month are serialised. That costs a
  round trip per attempt, caps admission at what one row lock allows (not measured here;
  a short local transaction, so far more than LLM latency lets an agent fleet use), and
  makes Postgres availability a precondition for spending. Both are deliberate: no
  ledger, no spend.
- Over-counting is the failure direction. Timeouts, dropped connections and crashed
  workers count at their worst case. A rebuilt daily counter counts an attempt that never
  reaches it afterwards (its worker stopped) at its worst case until the day ends.
- The cap is never passed by the gateway's own accounting. The one way past it is a
  provider that reports more usage than the worst-case bound allowed (more output than
  `max_output_tokens`); the excess is recorded and the evaluator then engages the flag.
- Resuming after a cap is a human decision, recorded with who and why.

## Alternatives considered

- **Cap only in Redis.** Fast, but a flush or failover resets the month.
- **Check the monthly cap after the call from the ledger.** Admission stays in Redis, but
  concurrent calls overshoot together and anything that bills without reaching the
  ledger write (a cancelled caller, a crash) is invisible. That was this project's first
  design; adversarial tests broke it in both ways.
- **Sum the month's ledger on every reservation.** Exact without a trigger, but the cost
  grows with the month's row count. The running totals cost the same on the last day of
  the month as on the first.
- **Provider-side budget alerts.** Useful as a backstop, but they arrive late and do not
  stop calls.
