-- Co-owner invites (task 23.2; R-1.9, R-15.1 to R-15.4; §7.5, §6.7 `co_owner_set`). Forward-only, hand-written.
-- Own table rather than columns on join_codes, so 23.1's email binding (0029) is not touched.
--
-- * co_owner_invites: one email-bound invite per `co_owner_set` governance request. The invitee's email is kept only
--   as its keyed blind index (the same HMAC as users.email_blind_index, lmqa_keys.FieldCipher.blind_index) and the
--   code only as a keyed HMAC under the join-code pepper; the plaintext code is shown once. `membership_id` is the
--   request's target: the co-owner membership is created `pending_approval` when the invitee accepts and made
--   effective by the request's effect when the 72-hour cooling-off ends.
-- * At most one open invite per organization, and at most one live co-owner membership, which is always a
--   `super_admin` membership (R-1.9, R-15.4).
-- Policies and grants: db/policies/46_co_owner.sql (re-applied on every migrate).

-- The request reference carries org_id, like every FK between organization tables (R-1 criterion 3).
do $$
begin
    if not exists (select 1 from pg_constraint where conname = 'governance_requests_org_id_id_key') then
        alter table governance_requests add constraint governance_requests_org_id_id_key unique (org_id, id);
    end if;
end
$$;

create table co_owner_invites (
    id                    uuid primary key default uuidv7(),
    org_id                uuid not null references organizations (id) on delete cascade,
    governance_request_id uuid not null unique,
    membership_id         uuid not null unique,
    lookup_id             text not null unique,
    code_hmac             bytea not null,
    pepper_id             text not null,
    email_blind_index     bytea not null,
    invited_by            uuid not null references users (id),
    invitee_user_id       uuid references users (id),
    state                 text not null default 'pending' check (state in (
        'pending', 'accepted', 'effective', 'cancelled', 'expired', 'failed', 'removed')),
    expires_at            timestamptz not null,
    accepted_at           timestamptz,
    effective_at          timestamptz,
    ended_at              timestamptz,
    created_at            timestamptz not null default now(),
    updated_at            timestamptz not null default now(),
    foreign key (org_id, governance_request_id) references governance_requests (org_id, id),
    constraint co_owner_invites_accepted check (
        state not in ('accepted', 'effective', 'removed') or (invitee_user_id is not null and accepted_at is not null))
);
create unique index co_owner_invites_one_open on co_owner_invites (org_id) where state in ('pending', 'accepted');
create index co_owner_invites_org on co_owner_invites (org_id, created_at desc);

alter table co_owner_invites enable row level security;
alter table co_owner_invites force row level security;

-- R-1.9: at most one live co-owner per organization; R-15.4: the co-owner holds the super_admin role.
alter table memberships add constraint memberships_co_owner_super_admin check (not co_owner or role = 'super_admin');
create unique index memberships_one_co_owner on memberships (org_id)
    where co_owner and status in ('pending_approval', 'active', 'suspended');
