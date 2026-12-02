-- Authenticator counts (task 23.3; R-21.3, R-21.4, R-71.2, R-81.5). The identity worker syncs them read-only from
-- the Auth0 Management API (`GET /api/v2/users/{id}/authentication-methods`, identity.account_api); the Gateway
-- reads them for `GET /v1/me` (`has_backup_authenticator`) and `GET /v1/me/authenticators`.
--
-- Counts and type names only: no authenticator ID, name, public key, phone number or email is stored here.
--   counts              {type: count} over a fixed vocabulary (identity.account_api.TYPES)
--   total               every counted authenticator (passwords are not counted)
--   phishing_resistant  passkeys, security keys and platform authenticators (WebAuthn)
-- A user without a row has never been synced: `has_backup_authenticator` is then unknown (null), never false.

create table if not exists user_authenticators (
    user_id uuid primary key references users (id) on delete cascade,
    counts jsonb not null default '{}'::jsonb check (jsonb_typeof(counts) = 'object'),
    total smallint not null default 0 check (total between 0 and 100),
    phishing_resistant smallint not null default 0 check (phishing_resistant between 0 and 100),
    synced_at timestamptz not null default now(),
    check (phishing_resistant <= total),
    check (counts - array['passkey', 'security_key', 'platform_authenticator', 'totp', 'push', 'phone', 'email',
                          'recovery_code'] = '{}'::jsonb)
);

create index if not exists user_authenticators_synced on user_authenticators (synced_at);

-- Control plane: identity only (db/policies/15_force_rls.sql forces RLS on every table). The rows are per person,
-- not organization data, so the Super Admin context does not narrow them (as platform_keys).
alter table user_authenticators enable row level security;
alter table user_authenticators force row level security;
do $$
begin
    if exists (select 1 from pg_roles where rolname = 'svc_identity') then
        execute 'grant select, insert, update, delete on user_authenticators to svc_identity';
        execute 'drop policy if exists identity_all on user_authenticators';
        execute 'create policy identity_all on user_authenticators for all to svc_identity'
                ' using (true) with check (true)';
    end if;
end
$$;
