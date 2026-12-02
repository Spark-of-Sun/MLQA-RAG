-- Governance role composition and KeyGuard as the only disable or destroy path (task 19.1; R-54.4, R-55.1, R-73).
-- Forward-only. Hand-written: the governance_request state machine itself is unchanged.
--
-- * Two key-stage kinds: `org_key_destroy` (after the org_delete grace, a key_custodian approves the key stage)
--   and `platform_destroy` (a verified customer signatory, a security_officer and two key_custodians).
-- * Each approval records the role it was given in, so KeyGuard can check the composition of the approver set.
-- * org_keys: deletion protection cannot be lifted, and a key cannot be disabled, scheduled or destroyed, unless
--   the organization is sealed and an executable key-stage governance request exists for it, or the organization
--   was never activated (onboarding compensation). workspace_keys: `destroyed` needs a sealed workspace and an
--   executable workspace_destroy or platform_destroy request (or a tombstone, when a restore replays the ledger).
--   Restoring (enable, protect) is always allowed.

alter table governance_requests drop constraint if exists governance_requests_kind_check;
alter table governance_requests add constraint governance_requests_kind_check check (kind in (
    'successor_transfer', 'private_read_enable', 'wall_lift', 'workspace_unseal', 'workspace_destroy',
    'org_delete', 'owner_recovery', 'co_owner_set', 'org_key_destroy', 'platform_destroy'));
alter table governance_requests drop constraint if exists governance_requests_approvals_required_check;
alter table governance_requests add constraint governance_requests_approvals_required_check
    check (approvals_required between 1 and 4);

alter table governance_approvals add column if not exists approver_role text;

create or replace function app_keyguard_org_keys() returns trigger
    language plpgsql security definer set search_path = public, pg_temp
as $$
declare
    v_status text;
begin
    if tg_op = 'DELETE' then
        if old.deletion_protection then
            raise exception 'keyguard: org key % is deletion-protected', old.key_version using errcode = '42501';
        end if;
        return old;
    end if;
    if new.deletion_protection and new.state = 'enabled' then
        return new;  -- restoring direction
    end if;
    if new.deletion_protection = old.deletion_protection and new.state = old.state then
        return new;  -- no change to protection or state
    end if;
    select status into v_status from organizations where id = new.org_id;
    if v_status = 'pending' then
        return new;  -- onboarding compensation: the organization never held data
    end if;
    if v_status = 'sealed' and exists (
        select 1 from governance_requests r
        where r.org_id = new.org_id and r.kind in ('org_key_destroy', 'platform_destroy') and r.state = 'executable'
    ) then
        return new;
    end if;
    raise exception 'keyguard: org keys can be disabled or destroyed only through KeyGuard'
        using errcode = '42501';
end
$$;
revoke all on function app_keyguard_org_keys() from public;
drop trigger if exists keyguard_guard on org_keys;
create trigger keyguard_guard before update or delete on org_keys
    for each row execute function app_keyguard_org_keys();

create or replace function app_keyguard_workspace_keys() returns trigger
    language plpgsql security definer set search_path = public, pg_temp
as $$
begin
    if new.state is not distinct from old.state or new.state <> 'destroyed' then
        return new;
    end if;
    if exists (select 1 from workspaces w where w.id = new.workspace_id and w.status = 'sealed')
        and exists (
            select 1 from governance_requests r
            where r.state = 'executable'
              and ((r.kind = 'workspace_destroy' and r.target_id = new.workspace_id)
                   or (r.kind = 'platform_destroy' and r.org_id = new.org_id))
        ) then
        return new;
    end if;
    -- After a restore: the tombstone ledger (re-imported from the Object Lock copy) re-shreds a destroyed key.
    if exists (
        select 1 from deletion_tombstones t
        where t.scope = 'workspace' and t.target_id = new.workspace_id::text
    ) then
        return new;
    end if;
    raise exception 'keyguard: workspace keys can be destroyed only through KeyGuard' using errcode = '42501';
end
$$;
revoke all on function app_keyguard_workspace_keys() from public;
drop trigger if exists keyguard_guard on workspace_keys;
create trigger keyguard_guard before update of state on workspace_keys
    for each row execute function app_keyguard_workspace_keys();
