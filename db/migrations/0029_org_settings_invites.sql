-- Organization settings and email-bound invites (task 23.1; R-12, R-16.2, R-18.1, R-72.1). Forward-only.
-- Hand-written: no state machine changes.
--
-- * join_codes kind `admin_invite`: an invite to join the organization as an admin (`POST /v1/org/invites`, kind
--   `admin`). Like an Organization Code it names no workspace; kind `successor` (0006) names the frozen workspace.
-- * The email binding is join_codes.bound_email_blind_index (0006): the keyed HMAC-SHA-256 of the normalized invitee
--   email under the platform blind-index key (lmqa_keys `FieldCipher.blind_index`, R-51.5), never the plaintext.
--   Both invite kinds must carry it (NOT VALID: rows written before this migration are not re-checked).
-- * organizations: the admin approval mode, the SSO connection name and the delivery defaults that new workspaces
--   copy (workspaces.delivery_mode, workspaces.on_fail).

alter table join_codes drop constraint if exists join_codes_kind_check;
alter table join_codes add constraint join_codes_kind_check
    check (kind in ('org', 'admin', 'admin_invite', 'successor'));
alter table join_codes drop constraint if exists join_codes_scope;
alter table join_codes add constraint join_codes_scope
    check ((kind in ('org', 'admin_invite')) = (workspace_id is null));
alter table join_codes drop constraint if exists join_codes_invite_bound;
alter table join_codes add constraint join_codes_invite_bound
    check (kind not in ('admin_invite', 'successor') or bound_email_blind_index is not null) not valid;
create index if not exists join_codes_live_invites on join_codes (org_id, kind, bound_email_blind_index)
    where bound_email_blind_index is not null and revoked_at is null;

alter table organizations add column if not exists approval_mode text not null default 'manual';
alter table organizations add column if not exists sso_connection text;
alter table organizations add column if not exists default_delivery_mode text not null default 'sentence';
alter table organizations add column if not exists default_on_fail text not null default 'strip';
alter table organizations drop constraint if exists organizations_approval_mode_check;
alter table organizations add constraint organizations_approval_mode_check
    check (approval_mode in ('manual', 'invite_only'));
alter table organizations drop constraint if exists organizations_sso_connection_check;
alter table organizations add constraint organizations_sso_connection_check
    check (sso_connection is null or sso_connection ~ '^[A-Za-z0-9][A-Za-z0-9-]{0,127}$');
alter table organizations drop constraint if exists organizations_default_delivery_check;
alter table organizations add constraint organizations_default_delivery_check
    check (default_delivery_mode in ('sentence', 'buffered') and default_on_fail in ('strip', 'regenerate'));
