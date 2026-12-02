-- Retention, the end of the destruction ritual and the tombstone ledger (task 19.7; R-56.5, R-58, R-61.6).
-- Forward-only. Hand-written: no state machine changes.
--
-- * org_keys records when KeyGuard scheduled a key and with which window (OpenBao has no provider-side window, so
--   KeyGuard keeps it here). Only the KeyGuard scheduling path (sealed organization, executable key-stage request)
--   may set or change these columns.
-- * A key may move `pending_deletion -> destroyed` only when the organization is sealed and not on legal hold, a
--   key-stage request for it has been executed, and the recorded window has ended (lmqa_keys.keyguard
--   .finalize_org_keys), or when a restore replays an `organization` tombstone from the ledger.
-- * organizations.purged_at: set once the ingestion purge removed the organization's vectors and objects (R-56.5).

alter table org_keys add column if not exists deletion_scheduled_at timestamptz;
alter table org_keys add column if not exists deletion_window_days int
    check (deletion_window_days is null or deletion_window_days >= 7);
alter table organizations add column if not exists purged_at timestamptz;

create or replace function app_keyguard_org_keys() returns trigger
    language plpgsql security definer set search_path = public, pg_temp
as $$
declare
    v_status text;
    v_hold   boolean;
    v_same_schedule boolean;
begin
    if tg_op = 'DELETE' then
        if old.deletion_protection then
            raise exception 'keyguard: org key % is deletion-protected', old.key_version using errcode = '42501';
        end if;
        return old;
    end if;
    v_same_schedule := new.deletion_scheduled_at is not distinct from old.deletion_scheduled_at
        and new.deletion_window_days is not distinct from old.deletion_window_days;
    if new.deletion_protection and new.state = 'enabled' and old.state <> 'destroyed' then
        return new;  -- restoring direction (a destroyed key cannot come back)
    end if;
    if new.deletion_protection = old.deletion_protection and new.state = old.state and v_same_schedule then
        return new;  -- no change to protection, state or the recorded window
    end if;
    select status, legal_hold into v_status, v_hold from organizations where id = new.org_id;
    if v_status = 'pending' then
        return new;  -- onboarding compensation: the organization never held data
    end if;
    if v_status = 'sealed' and exists (
        select 1 from governance_requests r
        where r.org_id = new.org_id and r.kind in ('org_key_destroy', 'platform_destroy') and r.state = 'executable'
    ) then
        return new;  -- KeyGuard schedules (destroy_org_keys)
    end if;
    -- R6: the provider window recorded by KeyGuard is over (finalize_org_keys).
    if old.state = 'pending_deletion' and new.state = 'destroyed' and not new.deletion_protection
        and v_same_schedule and v_status = 'sealed' and not coalesce(v_hold, false)
        and old.deletion_scheduled_at is not null and old.deletion_window_days is not null
        and old.deletion_scheduled_at + make_interval(days => old.deletion_window_days) <= now()
        and exists (
            select 1 from governance_requests r
            where r.org_id = new.org_id and r.kind in ('org_key_destroy', 'platform_destroy')
              and r.state = 'executed' and r.executed_at is not null
        ) then
        return new;
    end if;
    -- After a restore: the tombstone ledger (re-imported from the Object Lock copy) re-marks a destroyed key.
    if new.state = 'destroyed' and not new.deletion_protection and exists (
        select 1 from deletion_tombstones t
        where t.scope = 'organization' and t.target_id = new.org_id::text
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
