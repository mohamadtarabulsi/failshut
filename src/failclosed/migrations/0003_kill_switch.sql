-- Kill switch: one durable row per scope plus an append-only event log.
-- Redis holds the fast copy; this row is the record of truth when Redis loses the key.
CREATE TABLE IF NOT EXISTS kill_switch_state (
    scope      text PRIMARY KEY,
    mode       text NOT NULL CHECK (mode IN ('CLEAR', 'PAUSE', 'HALT')),
    reason     text NOT NULL,
    changed_by text NOT NULL,
    changed_at timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS kill_switch_events (
    id     bigserial PRIMARY KEY,
    scope  text NOT NULL,
    action text NOT NULL CHECK (action IN ('engage', 'clear', 'clear_refused')),
    mode   text NOT NULL,
    actor  text NOT NULL,
    reason text NOT NULL,
    at     timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS kill_switch_events_scope_at_idx ON kill_switch_events (scope, at);

-- A missing row reads as HALT, so the default scope starts explicitly CLEAR.
INSERT INTO kill_switch_state (scope, mode, reason, changed_by, changed_at)
VALUES ('global', 'CLEAR', 'initial state', 'migration', now())
ON CONFLICT (scope) DO NOTHING;
