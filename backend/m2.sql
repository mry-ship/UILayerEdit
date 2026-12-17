CREATE TABLE IF NOT EXISTS gameui_projects (
    id text PRIMARY KEY,
    name text NOT NULL
);
CREATE TABLE IF NOT EXISTS gameui_runs (
    id text PRIMARY KEY,
    project_id text NOT NULL REFERENCES gameui_projects,
    state jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS gameui_runs_project ON gameui_runs(project_id);
CREATE TABLE IF NOT EXISTS gameui_integration_runs (
    project_id text NOT NULL REFERENCES gameui_projects(id),
    request_key text NOT NULL,
    request_hash text NOT NULL,
    run_id text NOT NULL UNIQUE REFERENCES gameui_runs(id),
    approval_hash text,
    PRIMARY KEY(project_id, request_key)
);
CREATE TABLE IF NOT EXISTS gameui_jobs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id text NOT NULL REFERENCES gameui_runs,
    batch text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('analysis','asset')),
    asset text NOT NULL DEFAULT '',
    notes text NOT NULL DEFAULT '',
    status text NOT NULL DEFAULT 'queued',
    owner text,
    fence bigint NOT NULL DEFAULT 0,
    lease_until timestamptz,
    touched_provider boolean NOT NULL DEFAULT false,
    applied boolean NOT NULL DEFAULT false,
    UNIQUE (run_id,batch,kind,asset)
);
CREATE INDEX IF NOT EXISTS gameui_claimable ON gameui_jobs(status,lease_until,id);
CREATE TABLE IF NOT EXISTS gameui_artifacts (
    run_id text NOT NULL REFERENCES gameui_runs(id),
    path text NOT NULL,
    object_key text NOT NULL,
    sha256 text NOT NULL,
    size_bytes bigint NOT NULL CHECK(size_bytes >= 0),
    PRIMARY KEY (run_id,path)
);

CREATE TABLE IF NOT EXISTS gameui_provider (
    id smallint PRIMARY KEY CHECK(id=1), enabled boolean NOT NULL, cipher bytea,
    vision text, image text, analysis_cost integer, image_cost integer, review_cost integer,
    CHECK(NOT enabled OR (cipher IS NOT NULL AND vision IS NOT NULL AND image IS NOT NULL
        AND analysis_cost > 0 AND image_cost > 0 AND review_cost > 0))
);
ALTER TABLE gameui_provider
    ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'ark',
    ADD COLUMN IF NOT EXISTS base_url text NOT NULL DEFAULT 'https://ark.cn-beijing.volces.com/api/v3',
    ADD COLUMN IF NOT EXISTS image_api text NOT NULL DEFAULT 'seedream',
    ADD COLUMN IF NOT EXISTS video text NOT NULL DEFAULT '';

CREATE TABLE IF NOT EXISTS gameui_skill_versions (
    revision bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    splitting text NOT NULL, generation text NOT NULL, created timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE gameui_skill_versions
    ADD COLUMN IF NOT EXISTS structure jsonb NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS ugui_export jsonb NOT NULL DEFAULT '{}';
CREATE TABLE IF NOT EXISTS gameui_users (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, email text NOT NULL UNIQUE,
    created timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE gameui_users ADD COLUMN IF NOT EXISTS password_hash text;
ALTER TABLE gameui_users ADD COLUMN IF NOT EXISTS recovery_digest text;
ALTER TABLE gameui_users ADD COLUMN IF NOT EXISTS recovery_until timestamptz;
ALTER TABLE gameui_projects ADD COLUMN IF NOT EXISTS owner_id bigint REFERENCES gameui_users(id);
CREATE INDEX IF NOT EXISTS gameui_owned_projects ON gameui_projects(owner_id, name, id);
CREATE TABLE IF NOT EXISTS gameui_sessions (
    token_digest text PRIMARY KEY,
    user_id bigint NOT NULL REFERENCES gameui_users(id) ON DELETE CASCADE,
    expires timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS gameui_session_expiry ON gameui_sessions(expires);
CREATE TABLE IF NOT EXISTS gameui_auth_limits (
    client_key text PRIMARY KEY, attempts int NOT NULL, until_at timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS gameui_admin_account (
    id integer PRIMARY KEY CHECK (id=1),
    username text NOT NULL,
    password_hash text NOT NULL
);
CREATE TABLE IF NOT EXISTS gameui_admin_sessions (
    token_digest text PRIMARY KEY,
    expires timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS gameui_admin_session_expiry ON gameui_admin_sessions(expires);
ALTER TABLE gameui_users ADD COLUMN IF NOT EXISTS quota_fen bigint NOT NULL DEFAULT 0 CHECK(quota_fen>=0);
CREATE TABLE IF NOT EXISTS gameui_costs (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    attempt_id text NOT NULL UNIQUE, run_id text NOT NULL REFERENCES gameui_runs(id),
    kind text NOT NULL, asset text, fixture boolean NOT NULL,
    max_fen bigint NOT NULL CHECK(max_fen>=0), outcome text NOT NULL,
    provider_request text, created timestamptz DEFAULT now(),
    actual_fen bigint CHECK(actual_fen>=0), bill_line text UNIQUE, settled timestamptz,
    CHECK ((actual_fen IS NULL) = (bill_line IS NULL) AND (bill_line IS NULL) = (settled IS NULL))
);
CREATE INDEX IF NOT EXISTS gameui_run_costs ON gameui_costs(run_id, seq DESC);
ALTER TABLE gameui_costs ADD COLUMN IF NOT EXISTS provider_name text;
ALTER TABLE gameui_costs ADD COLUMN IF NOT EXISTS model_name text;
CREATE TABLE IF NOT EXISTS gameui_quota_changes (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, user_id bigint NOT NULL REFERENCES gameui_users(id),
    old_fen bigint NOT NULL, new_fen bigint NOT NULL, created timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS gameui_migrations (name text PRIMARY KEY);
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM gameui_migrations WHERE name='attempt-ledger-v1') THEN
        INSERT INTO gameui_costs(attempt_id,run_id,kind,asset,fixture,max_fen,outcome,provider_request,created)
        SELECT a->>'id',r.id,a->>'kind',a->>'asset',coalesce((r.state->>'fixture')::boolean,false),
               (a->>'maxFen')::bigint,a->>'state',a->>'requestId',NULL
        FROM gameui_runs r CROSS JOIN LATERAL jsonb_array_elements(r.state->'attempts') a
        ON CONFLICT(attempt_id) DO NOTHING;
        INSERT INTO gameui_migrations VALUES ('attempt-ledger-v1');
    END IF;
END $$;

DO $$
DECLARE
    old_name text;
BEGIN
    FOR old_name IN
        SELECT con.conname
        FROM pg_constraint con
        JOIN pg_class rel ON rel.oid = con.conrelid
        JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
        WHERE nsp.nspname = current_schema()
          AND rel.relname = 'gameui_jobs'
          AND con.contype = 'c'
          AND pg_get_constraintdef(con.oid) ILIKE '%kind%'
          AND pg_get_constraintdef(con.oid) NOT ILIKE '%''atlas''%'
    LOOP
        EXECUTE format('ALTER TABLE gameui_jobs DROP CONSTRAINT %I', old_name);
    END LOOP;
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint con
        JOIN pg_class rel ON rel.oid = con.conrelid
        JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
        WHERE nsp.nspname = current_schema()
          AND rel.relname = 'gameui_jobs'
          AND con.conname = 'gameui_jobs_kind_check'
    ) THEN
        BEGIN
            ALTER TABLE gameui_jobs ADD CONSTRAINT gameui_jobs_kind_check
                CHECK (kind IN ('analysis', 'asset', 'atlas'));
        EXCEPTION WHEN duplicate_object THEN
            NULL;
        END;
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS gameui_job_events (
    job_id bigint PRIMARY KEY REFERENCES gameui_jobs(id),
    run_id text NOT NULL REFERENCES gameui_runs(id),
    batch text NOT NULL,
    outcome text NOT NULL,
    created timestamptz NOT NULL DEFAULT now()
);
