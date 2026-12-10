-- One row per MCP tool call, whatever the outcome.
CREATE TABLE IF NOT EXISTS tool_audit (
    id          bigserial PRIMARY KEY,
    request_id  text NOT NULL,
    tenant_id   text NOT NULL,
    token_id    text NOT NULL,
    tool        text NOT NULL,
    outcome     text NOT NULL CHECK (outcome IN ('ok', 'refused', 'error')),
    reason      text NOT NULL,
    args_sha256 text NOT NULL CHECK (length(args_sha256) = 64),
    duration_ms integer NOT NULL CHECK (duration_ms >= 0),
    at          timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS tool_audit_tenant_at_idx ON tool_audit (tenant_id, at);
