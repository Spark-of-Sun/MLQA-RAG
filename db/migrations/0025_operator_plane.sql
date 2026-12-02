-- Operator plane (task 19.4; R-66, R-67, R-68, R-76). Forward-only. Hand-written: the access_session state machine
-- (requested -> approved -> active -> expired | revoked) is unchanged.
--
-- * Operator roles take their R-66.2 names: operator_sre, operator_support, security_officer, key_custodian and
--   operator_admin. One account (one named human) is never both key_custodian and security_officer (R-66.3).
-- * Each operator account binds the SHA-256 fingerprints of its device certificates (R-66.1) and records its
--   quarterly review and removal (R-66.4).
-- * A grant keeps its requested duration and its approval time: an approval unused for 24 hours cannot be activated
--   (R-67.4), and the session length is counted from activation. A denial records who denied it.
-- * A security hold records the workspaces it froze and needs a second operator to release (R-76, R-68).

alter table ops.operator_accounts drop constraint if exists operator_accounts_roles_check;
update ops.operator_accounts
   set roles = array_replace(array_replace(roles, 'sre', 'operator_sre'), 'support', 'operator_support');
alter table ops.operator_accounts add constraint operator_accounts_roles_check check (
    roles <@ array['operator_sre', 'operator_support', 'security_officer', 'key_custodian', 'operator_admin']::text[]
    and cardinality(roles) > 0);
alter table ops.operator_accounts drop constraint if exists operator_accounts_custodian_not_officer;
alter table ops.operator_accounts add constraint operator_accounts_custodian_not_officer
    check (not (roles @> array['key_custodian', 'security_officer']::text[]));
alter table ops.operator_accounts
    add column if not exists device_cert_sha256 text[] not null default '{}',
    add column if not exists reviewed_at        date,
    add column if not exists removed_at         timestamptz;

alter table ops.operator_access_grants
    add column if not exists requested_seconds int check (requested_seconds is null or requested_seconds > 0),
    add column if not exists approved_at       timestamptz,
    add column if not exists denied_by         uuid;
alter table ops.operator_access_grants drop constraint if exists operator_access_grants_not_self_denied;
alter table ops.operator_access_grants add constraint operator_access_grants_not_self_denied
    check (denied_by is null or denied_by <> operator_id);

alter table ops.security_holds
    add column if not exists workspace_ids        uuid[] not null default '{}',
    add column if not exists release_requested_by uuid references ops.operator_accounts (id),
    add column if not exists release_requested_at timestamptz,
    add column if not exists released_by          uuid references ops.operator_accounts (id);
alter table ops.security_holds drop constraint if exists security_holds_two_person_release;
alter table ops.security_holds add constraint security_holds_two_person_release
    check (released_by is null or (release_requested_by is not null and released_by <> release_requested_by));
create unique index if not exists security_holds_one_open on ops.security_holds (org_id) where released_at is null;
