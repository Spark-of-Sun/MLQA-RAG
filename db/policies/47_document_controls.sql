-- Document controls (task 23.5; R-5.3, R-17.6, R-17.7, R-36.1, R-36.6, R-74.1, R-75.1). Idempotent; re-applied on
-- every migrate.
--
-- The workspace admin acts on a removed tenant's held documents without opening them, and an owner changes the tier,
-- matter and visibility of their own document. Neither fits a row policy: the admin cannot read a private document
-- (app_can_read rule 3), and an UPDATE whose new row the caller can no longer read fails RLS. So each action is a
-- SECURITY DEFINER function that re-checks its own conditions from the session claims (app_user_id,
-- app_active_workspace, app_active_role); the caller cannot name a workspace, a role or a time.
--
--   app_held_documents()                  metadata of the caller's workspace's held documents: ID, size, date,
--                                         matter label and whether a legal hold applies. No title, file name or text.
--   app_held_target_ok(doc, user)         may this held document go to this tenant (same workspace, active tenant,
--                                         on a matter: a live grant at or above the document tier and no wall)
--   app_held_reassign(doc, user)          `held -> indexed` with the new owner (the outbox trigger re-scopes chunks
--                                         and queues `upsert_payload`)
--   app_held_shred(doc)                   crypto-shred, exactly as app_retention_shred (45_retention.sql, task 19.7):
--                                         `held -> deleting` (the outbox trigger queues `delete_vectors`), the
--                                         document key overwritten and a tombstone naming the admin, in one
--                                         transaction; refused under any legal hold. Returns the original's object
--                                         key (null when refused); app_retention_finish then moves the document to
--                                         `deleted` once that object is gone.
--   app_document_update(...)              the owner's PATCH: tier within app_upload_ceiling (R-5.3), the outbox row
--                                         written by the trigger in the same transaction (R-36.1)
-- Organization and workspace keys are untouched: those stay with KeyGuard (lmqa_keys.keyguard).

create or replace function app_held_documents()
    returns table (id uuid, size_bytes bigint, created_at timestamptz, matter_id uuid, matter_label text,
                   on_hold boolean)
    language sql stable security definer set search_path = public, pg_temp
as $$
    select d.id, d.size_bytes, d.created_at, d.matter_id, m.label,
           (d.legal_hold or w.legal_hold or o.legal_hold)
    from documents d
    join workspaces w on w.id = d.workspace_id
    join organizations o on o.id = d.org_id
    left join matters m on m.id = d.matter_id
    where d.lifecycle = 'held'
      and app_active_role() = 'admin'
      and d.workspace_id = app_active_workspace()
    order by d.created_at, d.id
$$;

create or replace function app_held_target_ok(p_document uuid, p_user uuid) returns boolean
    language sql stable security definer set search_path = public, pg_temp
as $$
    select exists (
        select 1
        from documents d
        join memberships t on t.user_id = p_user and t.workspace_id = d.workspace_id
                          and t.role = 'tenant' and t.status = 'active'
        where d.id = p_document and d.lifecycle = 'held'
          and app_active_role() = 'admin'
          and d.workspace_id = app_active_workspace()
          and d.owner_id <> p_user
          and (d.matter_id is null or (
              exists (select 1 from matter_grants g
                      where g.matter_id = d.matter_id and g.user_id = p_user and g.max_tier >= d.tier
                        and (g.expires_at is null or g.expires_at > now()))
              and not exists (select 1 from matter_walls w
                              where w.matter_id = d.matter_id and w.user_id = p_user and w.lifted_at is null)))
    )
$$;

create or replace function app_held_reassign(p_document uuid, p_user uuid) returns boolean
    language plpgsql security definer set search_path = public, pg_temp
as $$
begin
    perform 1 from documents d where d.id = p_document for update;
    if not found or not app_held_target_ok(p_document, p_user) then
        return false;
    end if;
    update documents set owner_id = p_user, lifecycle = 'indexed', updated_at = now()
    where id = p_document and lifecycle = 'held';
    return found;
end
$$;

create or replace function app_held_shred(p_document uuid) returns text
    language plpgsql security definer set search_path = public, pg_temp
as $$
declare
    v_org  uuid;
    v_ws   uuid;
    v_key  text;
    v_hold boolean;
begin
    select d.org_id, d.workspace_id, d.object_key, (d.legal_hold or w.legal_hold or o.legal_hold)
    into v_org, v_ws, v_key, v_hold
    from documents d
    join workspaces w on w.id = d.workspace_id
    join organizations o on o.id = d.org_id
    where d.id = p_document and d.lifecycle = 'held'
    for update of d;
    if not found or app_active_role() is distinct from 'admin' or v_ws is distinct from app_active_workspace() then
        return null;
    end if;
    if v_hold then
        raise exception 'legal hold: document % cannot be deleted', p_document using errcode = 'P0001';
    end if;
    update documents set lifecycle = 'deleting', updated_at = now() where id = p_document;
    update doc_keys set wrapped_key = '\x00'::bytea, state = 'destroyed', destroyed_at = coalesce(destroyed_at, now())
    where document_id = p_document and state <> 'destroyed';
    if not exists (select 1 from deletion_tombstones t where t.scope = 'document' and t.target_id = p_document::text) then
        insert into deletion_tombstones (org_id, workspace_id, scope, target_id, approver_refs)
        values (v_org, v_ws, 'document', p_document::text, array[app_user_id()]::uuid[]);
    end if;
    return v_key;
end
$$;

create or replace function app_document_update(
    p_document uuid, p_title_ct bytea, p_visibility text, p_matter uuid, p_tier smallint
) returns boolean
    language plpgsql security definer set search_path = public, pg_temp
as $$
declare
    v_owner uuid;
    v_ws    uuid;
    v_lc    text;
begin
    select d.owner_id, d.workspace_id, d.lifecycle into v_owner, v_ws, v_lc
    from documents d where d.id = p_document for update;
    if not found or v_owner is distinct from app_user_id() or v_ws is distinct from app_active_workspace()
       or v_lc in ('uploading', 'held', 'deleting', 'deleted', 'quarantined') then
        return false;
    end if;
    if p_tier is null or p_tier > coalesce(app_upload_ceiling(p_visibility, p_matter), 0) then
        raise exception 'the tier is above your ceiling on this matter' using errcode = '42501';
    end if;
    update documents
    set title_ct = coalesce(p_title_ct, title_ct), visibility = p_visibility, matter_id = p_matter, tier = p_tier,
        updated_at = now()
    where id = p_document;
    return true;
end
$$;

revoke all on function app_held_documents(), app_held_target_ok(uuid, uuid), app_held_reassign(uuid, uuid),
    app_held_shred(uuid), app_document_update(uuid, bytea, text, uuid, smallint) from public;

do $$
begin
    if exists (select 1 from pg_roles where rolname = 'svc_ingestion') then
        grant execute on function app_held_documents(), app_held_reassign(uuid, uuid), app_held_shred(uuid),
            app_document_update(uuid, bytea, text, uuid, smallint) to svc_ingestion;
    end if;
end
$$;
