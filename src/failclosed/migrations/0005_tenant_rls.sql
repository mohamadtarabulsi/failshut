-- Tenant data behind row-level security.
--
-- The MCP server reads tenant rows only as the app role: NOLOGIN, NOSUPERUSER,
-- NOBYPASSRLS. It switches to that role per transaction (SET LOCAL ROLE) and sets
-- app.tenant_id from the verified token. FORCE ROW LEVEL SECURITY applies the policy to
-- the table owner too, so only a superuser or a BYPASSRLS role sees across tenants.
--
-- The app role is FAILCLOSED_DB_APP_ROLE (failclosed_app by default), passed in the
-- session setting failclosed.app_role by failclosed-migrate and by the SQL it prints.
-- Roles are cluster-wide and this grants the role SELECT on this database's tenant
-- tables, so every member of it can read them: deployments that share a cluster each
-- need their own.
CREATE TABLE IF NOT EXISTS tenant_accounts (
    tenant_id text PRIMARY KEY,
    -- In numeric, NaN sorts above Infinity, so "< 'Infinity'" refuses both.
    cash_usd  numeric NOT NULL CHECK (cash_usd >= 0 AND cash_usd < 'Infinity')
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
DECLARE
    app_role text := coalesce(nullif(current_setting('failclosed.app_role', true), ''), 'failclosed_app');
    -- SET ROLE needs the SET option from Postgres 16 on; before 16 any membership allows it.
    pg16 boolean := current_setting('server_version_num')::int >= 160000;
    switch_privilege text := CASE WHEN pg16 THEN 'SET' ELSE 'MEMBER' END;
    schema_name text := current_schema();
BEGIN
    IF app_role !~ '^[a-z_][a-z0-9_]{0,62}$' THEN
        RAISE EXCEPTION 'app role % is not a lowercase SQL identifier', quote_literal(app_role);
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = app_role) THEN
        BEGIN
            EXECUTE format('CREATE ROLE %I NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS', app_role);
        EXCEPTION WHEN insufficient_privilege THEN
            RAISE EXCEPTION 'role % may not create role %', current_user, app_role
                USING HINT = format('A DBA runs: CREATE ROLE %I NOLOGIN NOBYPASSRLS; GRANT %I TO %I; '
                                    'then migrate again.', app_role, app_role, current_user);
        END;
    ELSIF EXISTS (
        SELECT FROM pg_roles
        WHERE rolname = app_role AND (rolsuper OR rolbypassrls OR rolcanlogin)
    ) THEN
        -- Roles are cluster-wide: one made elsewhere with these attributes would read every
        -- tenant's rows. Stop rather than reuse it (the server also checks at each read).
        RAISE EXCEPTION 'role % exists with SUPERUSER, BYPASSRLS or LOGIN; '
            'make it NOSUPERUSER NOBYPASSRLS NOLOGIN or drop it, then migrate again', app_role;
    END IF;
    -- Let the connecting role switch to the app role. A role that already can (a DBA
    -- granted it, or a superuser) gets no grant: it may not hold the right to make one.
    IF NOT pg_has_role(current_user, app_role, switch_privilege) THEN
        BEGIN
            EXECUTE format('GRANT %I TO %I', app_role, current_user);
        EXCEPTION WHEN insufficient_privilege THEN
            -- From 16 on, a plain GRANT leaves an existing membership's SET FALSE in place.
            RAISE EXCEPTION 'role % may not switch to % and may not grant it to itself',
                current_user, app_role
                USING HINT = format('A DBA runs: GRANT %I TO %I%s; then migrate again.',
                                    app_role, current_user,
                                    CASE WHEN pg16 THEN ' WITH SET TRUE' ELSE '' END);
        END;
    END IF;
    -- Let the app role reach the schema these tables were made in (search_path may name a
    -- dedicated one), unless it already can. A role that does not own the schema and holds
    -- no grant option gets only a warning from GRANT, so check that it took.
    IF NOT has_schema_privilege(app_role, schema_name, 'USAGE') THEN
        EXECUTE format('GRANT USAGE ON SCHEMA %I TO %I', schema_name, app_role);
        IF NOT has_schema_privilege(app_role, schema_name, 'USAGE') THEN
            RAISE EXCEPTION 'role % may not grant USAGE on schema % to %', current_user, schema_name, app_role
                USING HINT = format('A DBA runs: GRANT USAGE ON SCHEMA %I TO %I; then migrate again.',
                                    schema_name, app_role);
        END IF;
    END IF;
    EXECUTE format('GRANT SELECT ON tenant_accounts, tenant_positions TO %I', app_role);
    IF NOT (has_table_privilege(app_role, 'tenant_accounts', 'SELECT')
            AND has_table_privilege(app_role, 'tenant_positions', 'SELECT')) THEN
        RAISE EXCEPTION 'role % may not grant SELECT on the tenant tables to %', current_user, app_role
            USING HINT = 'Run the migrations as the role that owns tenant_accounts and tenant_positions.';
    END IF;
END
$$;
