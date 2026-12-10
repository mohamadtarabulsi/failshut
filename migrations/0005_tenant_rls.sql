-- Tenant data behind row-level security.
--
-- The MCP server reads tenant rows only as failclosed_app: NOLOGIN, NOSUPERUSER,
-- NOBYPASSRLS. It switches to that role per transaction (SET LOCAL ROLE) and sets
-- app.tenant_id from the verified token. FORCE ROW LEVEL SECURITY applies the policy to
-- the table owner too, so only a superuser or a BYPASSRLS role sees across tenants.
CREATE TABLE IF NOT EXISTS tenant_accounts (
    tenant_id text PRIMARY KEY,
    cash_usd  numeric NOT NULL CHECK (cash_usd >= 0)
);

CREATE TABLE IF NOT EXISTS tenant_positions (
    tenant_id text NOT NULL REFERENCES tenant_accounts (tenant_id),
    symbol    text NOT NULL,
    quantity  integer NOT NULL CHECK (quantity <> 0),
    PRIMARY KEY (tenant_id, symbol)
);

ALTER TABLE tenant_accounts ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenant_accounts FORCE ROW LEVEL SECURITY;
ALTER TABLE tenant_positions ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenant_positions FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS tenant_isolation ON tenant_accounts;
CREATE POLICY tenant_isolation ON tenant_accounts
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

DROP POLICY IF EXISTS tenant_isolation ON tenant_positions;
CREATE POLICY tenant_isolation ON tenant_positions
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'failclosed_app') THEN
        CREATE ROLE failclosed_app NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
    END IF;
    -- Let the connecting role switch to the app role.
    EXECUTE format('GRANT failclosed_app TO %I', current_user);
END
$$;

GRANT SELECT ON tenant_accounts, tenant_positions TO failclosed_app;
