-- Membership status history (task 23.4, migration 0032): policies, re-applied on every migrate. The select grant to
-- svc_identity is in db/roles/grants.sql.
--   lmqa_owner     the trigger `app_membership_history` (SECURITY DEFINER) writes every row
--   svc_identity   select only: the control-plane context reads everything (as identity_all does elsewhere); a
--                  Super Admin context reads only the history of the organization's admin memberships, the same
--                  rows its memberships policy allows (16_super_admin.sql, R-3 criterion 3)
-- No role may insert, update or delete: the log is written by the trigger alone.

do $$
begin
    if to_regclass('public.membership_transitions') is null then
        return;  -- migration 0032 not applied yet
    end if;
    alter table membership_transitions enable row level security;
    alter table membership_transitions force row level security;
    drop policy if exists owner_definer on membership_transitions;
    create policy owner_definer on membership_transitions for all to lmqa_owner using (true) with check (true);
    if exists (select 1 from pg_roles where rolname = 'svc_identity') then
        drop policy if exists identity_read on membership_transitions;
        create policy identity_read on membership_transitions for select to svc_identity
            using ((select app_super_admin_org()) is null);
        drop policy if exists super_admin_history on membership_transitions;
        create policy super_admin_history on membership_transitions for select to svc_identity
            using (org_id = (select app_super_admin_org()) and role = 'admin');
    end if;
end
$$;
