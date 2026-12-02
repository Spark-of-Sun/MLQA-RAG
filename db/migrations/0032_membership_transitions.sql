-- Task 23.4: the membership lifecycle transition log, read by the Super Admin's admin drawer
-- (`GET /v1/org/admins/{id}`, R-72.1, R-81.3). No such log existed: `state_transitions` holds the machine's
-- definition, not its history, and audit events are outside the Super Admin's policy set.
--
-- One row per status change of a membership, written only by the trigger below (SECURITY DEFINER, lmqa_owner); no
-- service holds insert, update or delete on it. Metadata only: statuses, the state reason code, the actor kind and
-- the time. Policies and grants: db/policies/48_membership_history.sql.

-- The history is keyed by (org_id, membership_id), like every FK between organization tables (R-1 criterion 3). It
-- carries no workspace_id: nothing reads one, and a nullable one would leave org-level memberships unchecked.
do $$
begin
    if not exists (select 1 from pg_constraint where conname = 'memberships_org_id_id_key') then
        alter table memberships add constraint memberships_org_id_id_key unique (org_id, id);
    end if;
end
$$;

create table if not exists membership_transitions (
    id            bigint generated always as identity primary key,
    org_id        uuid not null,
    membership_id uuid not null,
    role          text not null,
    from_status   text,
    to_status     text not null,
    state_reason  text,
    actor_kind    text check (actor_kind in ('member', 'approver', 'system', 'owner')),
    at            timestamptz not null default now(),
    foreign key (org_id, membership_id) references memberships (org_id, id) on delete cascade
);
create index if not exists membership_transitions_membership on membership_transitions (membership_id, at);

create or replace function app_membership_history() returns trigger
    language plpgsql security definer set search_path = public, pg_temp
as $$
declare
    v_user uuid := nullif(current_setting('app.user_id', true), '')::uuid;
    v_tool text := nullif(current_setting('app.actor', true), '');
begin
    if tg_op = 'UPDATE' and old.status is not distinct from new.status then
        return null;
    end if;
    insert into membership_transitions
        (org_id, membership_id, role, from_status, to_status, state_reason, actor_kind)
    values (
        new.org_id, new.id, new.role,
        case when tg_op = 'UPDATE' then old.status end,
        new.status, new.state_reason,
        case when v_user is null then case when v_tool is not null then 'system' else 'owner' end
             when v_user = new.user_id then 'member'
             else 'approver' end
    );
    return null;
end
$$;
revoke all on function app_membership_history() from public;
drop trigger if exists membership_history on memberships;
create trigger membership_history after insert or update of status on memberships
    for each row execute function app_membership_history();

-- Backfill what the membership row itself records: an admin's request (admins always join pending), then the
-- current status at its last decision. Earlier intermediate steps were never stored and are not invented.
insert into membership_transitions (org_id, membership_id, role, from_status, to_status, actor_kind, at)
select m.org_id, m.id, m.role, null, 'pending_approval', 'member', m.created_at
from memberships m
where m.role = 'admin'
  and not exists (select 1 from membership_transitions t where t.membership_id = m.id);
insert into membership_transitions (org_id, membership_id, role, from_status, to_status, state_reason, at)
select m.org_id, m.id, m.role, null, m.status, m.state_reason, coalesce(m.decided_at, m.created_at)
from memberships m
where m.status <> 'pending_approval'
  and not exists (select 1 from membership_transitions t where t.membership_id = m.id and t.to_status = m.status);
