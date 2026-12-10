-- Circuit-breaker state changes, written off the hot path by a bounded telemetry queue.
CREATE TABLE IF NOT EXISTS breaker_transitions (
    id                 bigserial PRIMARY KEY,
    breaker_key        text NOT NULL,
    from_state         text NOT NULL CHECK (from_state IN ('closed', 'open', 'half_open')),
    to_state           text NOT NULL CHECK (to_state IN ('closed', 'open', 'half_open')),
    reason             text NOT NULL,
    failures_in_window integer NOT NULL CHECK (failures_in_window >= 0),
    occurred_at        timestamptz NOT NULL,
    recorded_at        timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS breaker_transitions_key_idx ON breaker_transitions (breaker_key, occurred_at);
