# 0001. A sliding-window circuit breaker per model, with one half-open probe

- Status: accepted
- Code: `src/failclosed/llm/circuit_breaker.py`, `tests/llm/test_circuit_breaker.py`

## Context

The gateway routes each tier to an ordered list of models on different providers. When a
provider degrades, every request that still tries it pays the full timeout before falling
back, and a retry storm against a struggling upstream makes the outage longer.

Provider failures are rarely clean. A degraded endpoint often alternates: fail, succeed,
fail, succeed. A breaker that counts *consecutive* failures resets on every success and
never opens in that pattern.

## Decision

- One breaker per model, not per provider. One model on a provider can be overloaded
  while another is fine.
- CLOSED keeps a timestamped deque of failures; entries older than `window_s` expire. The
  breaker OPENS when `failure_threshold` failures sit inside the window. **A success does
  not reset the count.**
- OPEN refuses immediately with no network I/O, and the gateway moves to the next model.
- After `cooldown_s`, exactly one caller becomes the HALF_OPEN probe. Everyone else is
  refused fast while it is in flight. Probe success closes the breaker; probe failure
  re-opens it with a fresh cooldown.
- Health-neutral errors (a malformed request, a content refusal) count as neither success
  nor failure. A cancelled or ignored probe frees the probe slot.
- The permit methods are synchronous. asyncio switches tasks only at `await`, so claiming
  the probe slot is atomic without a lock.
- Transitions go to a bounded, non-blocking queue that is written to Postgres
  (`breaker_transitions`). When the queue is full, transitions are dropped and counted:
  telemetry must never slow down or fail a request.

## Consequences

- A flapping provider is taken out of rotation, and the gateway stops paying its timeouts.
- A brief spike of `failure_threshold` errors inside the window opens the breaker even if
  most calls succeed. The threshold and window are settings (the values in this
  repository are illustrative, not production).
- State is per process. Each gateway instance learns independently that a provider is
  down. That costs at most `failure_threshold` failed calls per instance, and it keeps
  the breaker free of shared-state failure modes.
- Transition history can have gaps under extreme load; the drop counter makes that
  visible.

## Alternatives considered

- **Consecutive-failure counter.** Simpler, but defeated by alternating failures.
- **Error-rate percentage over a rolling window.** More precise at high volume, but
  meaningless at low volume (one failure in two calls is 50%) and needs a minimum-volume
  rule. A count in a time window behaves predictably at every volume.
- **Shared breaker state in Redis.** Faster convergence across instances, but makes the
  breaker depend on the same infrastructure it is often protecting, and adds a network
  hop to the hot path.
