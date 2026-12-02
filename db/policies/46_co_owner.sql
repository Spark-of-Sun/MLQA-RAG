-- Co-owner invites (task 23.2, migration 0030). Idempotent; re-applied on every migrate.
-- identity reaches co_owner_invites only in the system context (no Super Admin context: the co-owner service checks
-- the caller in code, then acts as `identity:co_owner`), like the other identity control tables (15_force_rls.sql).
-- No data-plane role holds a grant on it.
do $$
begin
    if to_regclass('public.co_owner_invites') is null
       or not exists (select 1 from pg_roles where rolname = 'svc_identity') then
        return;
    end if;
    drop policy if exists identity_co_owner on co_owner_invites;
    create policy identity_co_owner on co_owner_invites for all to svc_identity
        using ((select app_super_admin_org()) is null) with check ((select app_super_admin_org()) is null);
    grant select, insert, update on co_owner_invites to svc_identity;
end
$$;
