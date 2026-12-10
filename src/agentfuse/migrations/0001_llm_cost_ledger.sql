-- Durable LLM spend: one row per attempt, written BEFORE the provider is called.
--
-- A row starts as 'reserved' at the attempt's worst-case cost, inside the same locked
-- transaction that checks the monthly cap, so money can only move once its row exists.
-- After the call it becomes:
--   billed     the provider reported usage; cost_usd is the exact price of that usage
--   estimated  billing is unknown (timeout, cancellation, broken reply); cost stays at worst case
--   released   the provider certainly did not bill (refused before running); cost is zero
-- A row that never leaves 'reserved' (its process died mid-call) keeps counting at its
-- worst case. The ledger can over-count; it cannot miss an attempt that may have billed.
--
-- (request_id, provider, model) is the key. call_id ties the rows of one gateway call
-- together, so a request id reused by a later call is refused instead of billed twice.
CREATE TABLE IF NOT EXISTS llm_cost_ledger (
    request_id         text NOT NULL,
    provider           text NOT NULL,
    model              text NOT NULL,
    tier               text NOT NULL,
    call_id            uuid,
    state              text NOT NULL DEFAULT 'billed'
                       CHECK (state IN ('reserved', 'billed', 'estimated', 'released')),
    input_tokens       integer NOT NULL CHECK (input_tokens >= 0),
    output_tokens      integer NOT NULL CHECK (output_tokens >= 0),
    cache_read_tokens  integer NOT NULL DEFAULT 0 CHECK (cache_read_tokens >= 0),
    cache_write_tokens integer NOT NULL DEFAULT 0 CHECK (cache_write_tokens >= 0),
    cost_usd           numeric NOT NULL CHECK (cost_usd >= 0),  -- unconstrained numeric: exact
    occurred_at        timestamptz NOT NULL,
    recorded_at        timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (request_id, provider, model),
    CHECK (state <> 'released' OR cost_usd = 0)
);
CREATE INDEX IF NOT EXISTS llm_cost_ledger_occurred_at_idx ON llm_cost_ledger (occurred_at);
CREATE INDEX IF NOT EXISTS llm_cost_ledger_tier_occurred_at_idx ON llm_cost_ledger (tier, occurred_at);
CREATE INDEX IF NOT EXISTS llm_cost_ledger_provider_occurred_at_idx ON llm_cost_ledger (provider, occurred_at);

-- Running totals per UTC month, kept by a trigger so any write to the ledger (including a
-- manual correction) moves them. The monthly cap check locks the month's row, which
-- serialises reservations without summing the month on every call.
CREATE TABLE IF NOT EXISTS llm_spend_months (
    month        date PRIMARY KEY,
    spent_usd    numeric NOT NULL DEFAULT 0 CHECK (spent_usd >= 0),     -- billed + estimated
    reserved_usd numeric NOT NULL DEFAULT 0 CHECK (reserved_usd >= 0)   -- in flight, at worst case
);

CREATE OR REPLACE FUNCTION llm_spend_months_apply(at timestamptz, state text, amount numeric)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    m date := date_trunc('month', at AT TIME ZONE 'UTC')::date;
BEGIN
    IF state = 'released' OR amount = 0 THEN
        RETURN;
    END IF;
    INSERT INTO llm_spend_months (month) VALUES (m) ON CONFLICT (month) DO NOTHING;
    IF state = 'reserved' THEN
        UPDATE llm_spend_months SET reserved_usd = reserved_usd + amount WHERE month = m;
    ELSE
        UPDATE llm_spend_months SET spent_usd = spent_usd + amount WHERE month = m;
    END IF;
END;
$$;

CREATE OR REPLACE FUNCTION llm_cost_ledger_totals() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        PERFORM llm_spend_months_apply(OLD.occurred_at, OLD.state, -OLD.cost_usd);
    END IF;
    IF TG_OP IN ('INSERT', 'UPDATE') THEN
        PERFORM llm_spend_months_apply(NEW.occurred_at, NEW.state, NEW.cost_usd);
    END IF;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS llm_cost_ledger_totals ON llm_cost_ledger;
CREATE TRIGGER llm_cost_ledger_totals
AFTER INSERT OR UPDATE OR DELETE ON llm_cost_ledger
FOR EACH ROW EXECUTE FUNCTION llm_cost_ledger_totals();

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

-- Every engage and clear of the flag, and every refused clear (a wrong confirmation
-- phrase, a blank operator or reason, or spend still at or above the cap).
CREATE TABLE IF NOT EXISTS spend_cap_events (
    id     bigserial PRIMARY KEY,
    scope  text NOT NULL,
    action text NOT NULL CHECK (action IN ('engage', 'clear', 'clear_refused')),
    actor  text NOT NULL,
    reason text NOT NULL,
    at     timestamptz NOT NULL
);
