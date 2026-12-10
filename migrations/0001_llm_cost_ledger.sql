-- Durable LLM spend: one row per billable attempt, idempotent on (request, provider, model).
-- An attempt whose billing is unknown (a timeout, a cancelled or broken call) is written
-- at its reserved worst case with estimated = true: the ledger over-counts rather than
-- miss spend.
CREATE TABLE IF NOT EXISTS llm_cost_ledger (
    request_id         text NOT NULL,
    provider           text NOT NULL,
    model              text NOT NULL,
    tier               text NOT NULL,
    input_tokens       integer NOT NULL CHECK (input_tokens >= 0),
    output_tokens      integer NOT NULL CHECK (output_tokens >= 0),
    cache_read_tokens  integer NOT NULL DEFAULT 0 CHECK (cache_read_tokens >= 0),
    cache_write_tokens integer NOT NULL DEFAULT 0 CHECK (cache_write_tokens >= 0),
    cost_usd           numeric NOT NULL CHECK (cost_usd >= 0),  -- unconstrained numeric: exact
    estimated          boolean NOT NULL DEFAULT false,
    occurred_at        timestamptz NOT NULL,
    recorded_at        timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (request_id, provider, model)
);
CREATE INDEX IF NOT EXISTS llm_cost_ledger_occurred_at_idx ON llm_cost_ledger (occurred_at);
CREATE INDEX IF NOT EXISTS llm_cost_ledger_tier_occurred_at_idx ON llm_cost_ledger (tier, occurred_at);

-- Budget alerts fire once per (tier, month, threshold): the primary key enforces it.
CREATE TABLE IF NOT EXISTS llm_budget_alerts (
    tier          text NOT NULL,
    month         date NOT NULL,
    threshold_pct integer NOT NULL CHECK (threshold_pct IN (50, 75, 90, 100)),
    spent_usd     numeric NOT NULL,
    budget_usd    numeric NOT NULL,
    fired_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tier, month, threshold_pct)
);

-- The global spend flag's durable half (Redis holds the fast half).
CREATE TABLE IF NOT EXISTS spend_cap_flags (
    scope      text PRIMARY KEY,
    engaged    boolean NOT NULL,
    reason     text NOT NULL,
    changed_by text NOT NULL,
    changed_at timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS spend_cap_events (
    id     bigserial PRIMARY KEY,
    scope  text NOT NULL,
    action text NOT NULL CHECK (action IN ('engage', 'clear')),
    actor  text NOT NULL,
    reason text NOT NULL,
    at     timestamptz NOT NULL
);
