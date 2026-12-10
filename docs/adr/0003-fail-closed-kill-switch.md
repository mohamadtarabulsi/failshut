# 0003. A fail-closed kill switch that only a person can clear

- Status: accepted
- Code: `src/failclosed/rails/kill_switch.py`, `src/failclosed/cli/kill_switch.py`, `src/failclosed/migrations/0003_kill_switch.sql`

## Context

Every tool an agent can call needs one switch that stops all of them at once, and that
the agent itself cannot turn back on. The switch has to work while parts of the system are
broken: the reason someone pulls it is often that something is broken.

## Decision

- Three modes: `CLEAR`, `PAUSE`, `HALT`. Parsing is an exact match on those strings.
  **Anything else reads as `HALT`**, including a missing durable row, bytes, or a typo.
- The live state is in Redis, read on every tool call. **Redis unreadable means
  engaged.** A missing key is rehydrated from the durable row in Postgres; if that cannot
  be read either, the result is `HALT`.
- **A `CLEAR` in Redis is never trusted alone.** It is confirmed against the durable row
  on every read (one primary-key lookup), and the durable mode wins. `PAUSE` or `HALT` in
  Redis refuses at once without touching Postgres.
- **Engage writes Redis first, then Postgres.** Stopping takes effect immediately even if
  Postgres is down. Both writes are attempted; a partial write is reported as an error
  while the switch already refuses: if the Redis write failed, readers that still see
  `CLEAR` there find `HALT` in the durable row.
- **Clear needs the exact confirmation phrase, a named actor and a reason**, compared in
  constant time. A wrong attempt is refused *and recorded*. Clear writes Postgres first
  and Redis last, so tools resume only once the decision is on record. If the durable
  write fails, Redis is not touched and the switch stays engaged.
- The switch is **not an MCP tool**. Operators use `failclosed-kill-switch`, which reads
  the phrase from stdin so it does not land in shell history. An agent can be stopped by
  the switch but can never clear it.
- Every MCP tool checks the switch before argument validation, so an engaged switch
  refuses even malformed calls with the same answer.

## Consequences

- A Redis outage stops every tool, and so does a Postgres outage while the switch is
  clear. That is the intended trade: an outage of the state store must not be read as
  permission. (Tool calls need Postgres for their audit row anyway.)
- A reader never repairs a stale Redis value itself: a reader rewriting Redis could
  race an operator's clear and leave the switch stuck at `HALT`. The operator's next
  engage or clear rewrites it.
- A fresh deployment needs its initial `CLEAR` row (the migration seeds it); without it
  everything refuses.
- The operator command works with Postgres down for engage (Redis is written first) and
  refuses to clear without Postgres.

## Alternatives considered

- **Default to the last known state on read errors.** Keeps tools up during an outage,
  but a stale `CLEAR` would let calls through exactly when the system is least observable.
- **A clear endpoint on the MCP server.** Convenient, but any credential that can reach
  the tools could then reach the switch.
