-- Retention, shredding and the tombstone ledger (task 19.7; R-56.5, R-58.1, R-58.4, R-61.6). Idempotent; re-applied on
-- every migrate.
--
-- The retention and purge jobs act without a principal (no workspace context), so they go through these SECURITY
-- DEFINER functions, each of which re-checks its own conditions: the caller cannot pick a document, a month or an
-- organization that is not due, and cannot pass a time. Nothing here destroys an organization or workspace key:
-- those stay with KeyGuard (lmqa_keys.keyguard) and the governance request (migrations 0024, 0028).
--
--   app_retention_due / app_retention_shred / app_retention_finish   svc_ingestion: documents past `retention_until`
--   app_org_purge_due / app_org_purge_done                           svc_ingestion: vectors and objects of a destroyed
--                                                                    organization (R-56.5)
--   app_audit_retention_shred                                        svc_identity: audit months past the organization's
--                                                                    retention (R-61.6)
--   app_tombstone_record                                             svc_identity: workspace and organization tombstones,
--                                                                    only for a governed destruction
--   app_tombstones_unmirrored / app_tombstone_mirrored               svc_audit_reader: the mirror to the ledger bucket
-- Restore replay (audit.anchor.replay_tombstones) runs on the restore operator's connection to the restored database,
-- before it accepts traffic; no runtime role can re-shred keys from a ledger entry.

-- The definer functions run as lmqa_owner, which FORCE RLS also binds (15_force_rls.sql gives it the control tables).
drop policy if exists retention_owner on documents;
create policy retention_owner on documents for all to lmqa_owner using (true) with check (true);
drop policy if exists retention_owner on doc_keys;
create policy retention_owner on doc_keys for all to lmqa_owner using (true) with check (true);
drop policy if exists retention_owner on document_versions;
create policy retention_owner on document_versions for all to lmqa_owner using (true) with check (true);

-- A document is due when its retention has ended and no hold applies to it, its workspace or its organization.
create or replace function app_retention_is_due(p_document uuid) returns boolean
    language sql security definer set search_path = public, pg_temp
as $$
    select exists (
        select 1 from documents d
        join workspaces w on w.id = d.workspace_id
        join organizations o on o.id = d.org_id
        where d.id = p_document and d.retention_until is not null and d.retention_until < now()
          and not d.legal_hold and not w.legal_hold and not o.legal_hold
          and (d.lifecycle in ('indexed', 'failed', 'held', 'quarantined')
               or (d.lifecycle = 'deleting' and exists (
                   select 1 from deletion_tombstones t where t.scope = 'document' and t.target_id = d.id::text))))
$$;

create or replace function app_retention_due(p_limit int default 100)
    returns table (org_id uuid, workspace_id uuid, document_id uuid, object_key text)
    language sql security definer set search_path = public, pg_temp
as $$
    select d.org_id, d.workspace_id, d.id, d.object_key
    from documents d
    where d.retention_until is not null and d.retention_until < now() and app_retention_is_due(d.id)
    order by d.retention_until
    limit greatest(1, least(coalesce(p_limit, 100), 1000))
$$;

-- Crypto-shred one due document (R-58.1): `deleting` (the outbox trigger queues `delete_vectors`), the document key
-- overwritten, and a tombstone, in one transaction. Idempotent; false when the document is not due.
create or replace function app_retention_shred(p_document uuid) returns boolean
    language plpgsql security definer set search_path = public, pg_temp
as $$
declare
    v_org uuid;
    v_ws  uuid;
    v_lc  text;
begin
    select d.org_id, d.workspace_id, d.lifecycle into v_org, v_ws, v_lc
    from documents d where d.id = p_document for update;
    if not found or not app_retention_is_due(p_document) then
        return false;
    end if;
    if v_lc <> 'deleting' then
        update documents set lifecycle = 'deleting', updated_at = now() where id = p_document;
    end if;
    update doc_keys set wrapped_key = '\x00'::bytea, state = 'destroyed', destroyed_at = coalesce(destroyed_at, now())
    where document_id = p_document and state <> 'destroyed';
    if not exists (select 1 from deletion_tombstones t where t.scope = 'document' and t.target_id = p_document::text) then
        insert into deletion_tombstones (org_id, workspace_id, scope, target_id)
        values (v_org, v_ws, 'document', p_document::text);
    end if;
    return true;
end
$$;

-- After the objects are gone: `deleting -> deleted` once the key is shredded and the tombstone exists.
create or replace function app_retention_finish(p_document uuid) returns boolean
    language plpgsql security definer set search_path = public, pg_temp
as $$
begin
    update documents d set lifecycle = 'deleted', updated_at = now()
    where d.id = p_document and d.lifecycle = 'deleting'
      and exists (select 1 from deletion_tombstones t where t.scope = 'document' and t.target_id = d.id::text)
      and not exists (select 1 from doc_keys k where k.document_id = d.id and k.state <> 'destroyed');
    return found;
end
$$;

-- R6 purge: the documents of every destroyed organization not yet purged (one row with null ids when it has none).
create or replace function app_org_purge_due(p_limit int default 500)
    returns table (org_id uuid, workspace_id uuid, document_id uuid, object_key text)
    language sql security definer set search_path = public, pg_temp
as $$
    select o.id, d.workspace_id, d.id, d.object_key
    from organizations o
    left join documents d on d.org_id = o.id
    where o.status = 'destroyed' and o.purged_at is null
    order by o.id
    limit greatest(1, least(coalesce(p_limit, 500), 5000))
$$;

create or replace function app_org_purge_done(p_org uuid) returns boolean
    language plpgsql security definer set search_path = public, pg_temp
as $$
begin
    update organizations set purged_at = now() where id = p_org and status = 'destroyed' and purged_at is null;
    return found;
end
$$;

-- R-61.6: shred the audit payload keys of every month past its organization's retention (`retention_days` after the
-- month ends), skipping held organizations and workspaces. The metadata chain stays verifiable (13.4). One
-- tombstone per key; `key_refs` names the audit key id so a restore re-shreds exactly that key.
create or replace function app_audit_retention_shred(p_limit int default 500) returns int
    language plpgsql security definer set search_path = public, pg_temp
as $$
declare
    k record;
    n int := 0;
begin
    for k in
        select a.id, a.org_id, a.workspace_id, a.month
        from audit_keys a
        join organizations o on o.id = a.org_id
        left join workspaces w on w.id = a.workspace_id
        where a.state <> 'destroyed' and not o.legal_hold and not coalesce(w.legal_hold, false)
          and a.month + interval '1 month' + make_interval(days => o.retention_days) < now()
        order by a.month
        limit greatest(1, least(coalesce(p_limit, 500), 5000))
        for update of a skip locked
    loop
        update audit_keys set wrapped_private_key = null, state = 'destroyed' where id = k.id;
        insert into deletion_tombstones (org_id, workspace_id, scope, target_id, key_refs)
        values (k.org_id, k.workspace_id, 'audit_month', to_char(k.month, 'YYYY-MM-DD'), array[k.id::text]);
        n := n + 1;
    end loop;
    return n;
end
$$;

-- Workspace and organization tombstones (R-58.4) for identity, which holds no tombstone grant. Only a governed
-- destruction may be recorded: a workspace that is sealed or destroyed under an executable or executed
-- workspace_destroy / platform_destroy request, or an organization already `destroyed` (R6). Idempotent.
create or replace function app_tombstone_record(
    p_scope text, p_org uuid, p_target uuid, p_key_refs text[] default '{}', p_approvers uuid[] default '{}'
) returns uuid
    language plpgsql security definer set search_path = public, pg_temp
as $$
declare
    v_id uuid;
    v_ws uuid;
begin
    if p_scope = 'workspace' then
        if not exists (select 1 from workspaces w where w.id = p_target and w.org_id = p_org
                       and w.status in ('sealed', 'destroyed'))
           or not exists (select 1 from governance_requests r
                          where r.org_id = p_org and r.state in ('executable', 'executed')
                            and ((r.kind = 'workspace_destroy' and r.target_id = p_target)
                                 or r.kind = 'platform_destroy')) then
            raise exception 'tombstone: workspace % is not being destroyed through governance', p_target
                using errcode = '42501';
        end if;
        v_ws := p_target;
    elsif p_scope = 'organization' then
        if p_target <> p_org or not exists (select 1 from organizations o where o.id = p_org
                                            and o.status = 'destroyed') then
            raise exception 'tombstone: organization % is not destroyed', p_target using errcode = '42501';
        end if;
    else
        raise exception 'tombstone: scope % is recorded by its own path', p_scope using errcode = '22023';
    end if;
    select t.id into v_id from deletion_tombstones t
    where t.scope = p_scope and t.target_id = p_target::text limit 1;
    if v_id is null then
        insert into deletion_tombstones (org_id, workspace_id, scope, target_id, key_refs, approver_refs)
        values (p_org, v_ws, p_scope, p_target::text, coalesce(p_key_refs, '{}'), coalesce(p_approvers, '{}'))
        returning id into v_id;
    end if;
    return v_id;
end
$$;

-- The mirror to the ledger bucket outside the backup set (audit.anchor.mirror_tombstones).
create or replace function app_tombstones_unmirrored(p_limit int default 500)
    returns setof deletion_tombstones
    language sql security definer set search_path = public, pg_temp
as $$
    select * from deletion_tombstones where mirrored_at is null order by created_at
    limit greatest(1, least(coalesce(p_limit, 500), 5000)) for update skip locked
$$;

create or replace function app_tombstone_mirrored(p_id uuid) returns boolean
    language plpgsql security definer set search_path = public, pg_temp
as $$
begin
    update deletion_tombstones set mirrored_at = now() where id = p_id and mirrored_at is null;
    return found;
end
$$;

revoke all on function app_retention_is_due(uuid), app_retention_due(int), app_retention_shred(uuid),
    app_retention_finish(uuid), app_org_purge_due(int), app_org_purge_done(uuid), app_audit_retention_shred(int),
    app_tombstone_record(text, uuid, uuid, text[], uuid[]), app_tombstones_unmirrored(int),
    app_tombstone_mirrored(uuid) from public;

do $$
begin
    if exists (select 1 from pg_roles where rolname = 'svc_ingestion') then
        grant execute on function app_retention_due(int), app_retention_shred(uuid), app_retention_finish(uuid),
            app_org_purge_due(int), app_org_purge_done(uuid) to svc_ingestion;
    end if;
    if exists (select 1 from pg_roles where rolname = 'svc_identity') then
        grant execute on function app_audit_retention_shred(int),
            app_tombstone_record(text, uuid, uuid, text[], uuid[]) to svc_identity;
    end if;
    if exists (select 1 from pg_roles where rolname = 'svc_audit_reader') then
        grant execute on function app_tombstones_unmirrored(int), app_tombstone_mirrored(uuid) to svc_audit_reader;
    end if;
end
$$;
