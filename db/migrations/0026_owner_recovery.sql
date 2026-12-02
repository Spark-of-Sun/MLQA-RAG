-- Owner recovery (R-69, §14.6, task 19.3, DEV-19): the `owner_recovery` governance effect attaches a new Super Admin
-- identity, records that it must enroll two passkeys, and removes the old owner.
--
-- * memberships.passkeys_required: passkeys the member must still enroll (0 = none). The recovery effect sets it
--   to 2 on the new owner's membership.
-- * memberships.state_reason gains 'owner_recovered' (the new owner) and 'owner_replaced' (the old owner).

alter table memberships
    add column if not exists passkeys_required smallint not null default 0
        check (passkeys_required between 0 and 5);

alter table memberships drop constraint if exists memberships_state_reason_check;
alter table memberships add constraint memberships_state_reason_check check (state_reason in (
    'requested', 'approved', 'rejected', 'suspended_by_admin', 'suspended_by_super_admin', 'workspace_frozen',
    'org_frozen', 'removed', 'successor_effective', 'reactivated', 'owner_recovered', 'owner_replaced'));
