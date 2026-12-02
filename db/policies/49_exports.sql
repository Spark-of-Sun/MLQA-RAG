-- Personal exports (task 23.6, migration 0034). Idempotent; re-applied on every migrate.
-- Only the owner, in their active workspace, sees or changes an export row (R-17.9, R-62.4).
do $$
begin
    if to_regclass('public.exports') is null then
        return;
    end if;
    drop policy if exists exports_own on exports;
    create policy exports_own on exports for all
        using (user_id = (select app_user_id()) and workspace_id = (select app_active_workspace()))
        with check (user_id = (select app_user_id()) and workspace_id = (select app_active_workspace()));
end
$$;
