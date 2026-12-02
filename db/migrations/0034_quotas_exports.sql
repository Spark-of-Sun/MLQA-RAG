-- Quotas per tenant and personal exports (task 23.6; R-64.1, R-64.2, R-17.9, R-56.2, R-62.4). Forward-only.
--
-- * quotas: a workspace row also holds the per-tenant limits the Super Admin sets for that workspace
--   (`identity.quotas_api`); a tenant row of its own still overrides them. Each is at most the workspace limit and
--   the organization ceiling, which identity checks before writing (R-64.2).
-- * exports: one personal export job (`audit.exports`): the caller's own audit history and answers, written to the
--   object store and downloaded through a short presigned GET. Only its owner, in their active workspace, sees or
--   changes the row (`exports_own`); the object key is built from database UUIDs only.

alter table quotas
    add column if not exists tenant_queries_per_minute int check (tenant_queries_per_minute is null or tenant_queries_per_minute > 0),
    add column if not exists tenant_queries_per_day    int check (tenant_queries_per_day is null or tenant_queries_per_day > 0),
    add column if not exists tenant_uploads_per_day    int check (tenant_uploads_per_day is null or tenant_uploads_per_day > 0),
    add column if not exists tenant_llm_tokens_per_day bigint check (tenant_llm_tokens_per_day is null or tenant_llm_tokens_per_day > 0);

create table if not exists exports (
    id           uuid primary key default uuidv7(),
    org_id       uuid not null,
    workspace_id uuid not null,
    user_id      uuid not null references users (id),
    state        text not null default 'queued' check (state in ('queued', 'running', 'ready', 'failed', 'expired')),
    object_key   text check (object_key is null or object_key ~ '^exports/org_[0-9a-f-]{36}/ws_[0-9a-f-]{36}/user_[0-9a-f-]{36}/[0-9a-f-]{36}\.json$'),
    size_bytes   bigint check (size_bytes is null or size_bytes >= 0),
    sha256       text check (sha256 is null or sha256 ~ '^[0-9a-f]{64}$'),
    error_code   text check (error_code is null or length(error_code) <= 60),
    created_at   timestamptz not null default now(),
    completed_at timestamptz,
    expires_at   timestamptz not null default now() + interval '24 hours',
    foreign key (org_id, workspace_id) references workspaces (org_id, id) on delete cascade
);
create index if not exists exports_user on exports (user_id, created_at desc);

alter table exports enable row level security;
alter table exports force row level security;
-- The `exports_own` policy is in db/policies/49_exports.sql: it calls the app_* helpers (db/policies/10_helpers.sql),
-- which a fresh database does not have until the policies are applied after the migrations.
