-- Detection signals and alerts (blueprint 13.6, R-63, G9.3; task 19.8). Re-applied on every migrate.
--
-- An alert never carries document, question or answer text, or a secret: the rule catalog in alert_raise fixes each
-- rule's severity and summary, and a caller passes only the rule name, organization and workspace IDs and a subject
-- token (IDs, hashes, hours) that becomes the dedup key.
--
--   alert_raise        VOLATILE SECURITY DEFINER, owned by the NOLOGIN role alert_writer (created by
--                      lmqa_db.migrate), whose only table privilege is INSERT on alerts. Each login role may raise
--                      only the rules listed for it (session_user); everything else is refused with 42501.
--   app_alert_signals  STABLE SECURITY DEFINER, owned by policy_helper (95_helper_owner.sql, select only). The
--                      periodic checks of the audit worker: returns rule, IDs and a subject token, never content.
--   svc_audit_reader   reads alerts and marks them delivered (db/roles/grants.sql); it never inserts directly.

create or replace function alert_raise(p_rule text, p_org uuid, p_workspace uuid, p_subject text) returns int
    language plpgsql volatile security definer set search_path = public, pg_temp
as $$
declare
    c record;
    n int;
begin
    select r.severity, r.summary, r.raisers into c
    from (values
        -- Runtime signals (request path).
        ('policy_write_rejected', 'warning', 'a write was rejected by a row-level security policy (42501)',
         array['lmqa_app', 'svc_ingestion', 'svc_identity', 'svc_gateway']),
        ('vector_rls_refused', 'page', 'a vector search hit was refused by PostgreSQL row-level security',
         array['lmqa_app', 'svc_retrieval']),
        ('not_found_burst', 'warning', 'burst of out-of-scope resource lookups (404) by one principal',
         array['svc_gateway', 'svc_identity', 'lmqa_app']),
        -- Periodic checks and verification (audit worker).
        ('code_failure_burst', 'warning', 'burst of failed join-code attempts from one address',
         array['svc_audit_reader']),
        ('admin_pending_too_long', 'warning', 'an admin has waited longer than the approval limit',
         array['svc_audit_reader']),
        ('bulk_tenants_after_approval', 'page', 'many members were created right after an admin approval',
         array['svc_audit_reader']),
        ('break_glass_active', 'page', 'a break-glass session is active', array['svc_audit_reader']),
        ('emergency_active', 'page', 'an emergency access session is active', array['svc_audit_reader']),
        ('operator_session_active', 'page', 'an operator access session is active', array['svc_audit_reader']),
        ('outbox_dead', 'warning', 'vector index updates are failing', array['svc_audit_reader']),
        ('kms_key_state', 'page', 'an organization key is disabled or scheduled for deletion',
         array['svc_audit_reader']),
        ('token_spend_unusual', 'warning', 'unusual LLM token spend in a workspace today', array['svc_audit_reader']),
        ('quota_80', 'warning', 'a daily LLM token budget reached its alert threshold', array['svc_audit_reader']),
        ('schema_drift', 'page', 'schema audit failed: FORCE RLS or role attributes drifted',
         array['svc_audit_reader']),
        ('audit_chain_failed', 'page', 'audit chain verification failed', array['svc_audit_reader']),
        ('audit_anchor_failed', 'page', 'audit anchor verification failed', array['svc_audit_reader'])
    ) as r(rule, severity, summary, raisers)
    where r.rule = p_rule;
    if not found then
        raise exception 'unknown alert rule' using errcode = '22023';
    end if;
    if not (session_user::text = any (c.raisers)) then
        raise exception 'this role may not raise alert rule %', p_rule using errcode = '42501';
    end if;
    if p_subject is null or p_subject !~ '^[A-Za-z0-9:._-]{1,160}$' then
        raise exception 'an alert subject is an id, hash or time token' using errcode = '22023';
    end if;
    insert into alerts (org_id, workspace_id, rule, severity, summary, dedup_key)
    values (p_org, p_workspace, p_rule, c.severity, c.summary, p_rule || ':' || p_subject)
    on conflict do nothing;
    get diagnostics n = row_count;
    return n;
end
$$;
revoke all on function alert_raise(text, uuid, uuid, text) from public;

-- Thresholds come from the worker's settings (audit.alerts.thresholds_from_env); a missing key uses the default.
create or replace function app_alert_signals(p jsonb)
    returns table (rule text, org_id uuid, workspace_id uuid, subject text)
    language sql stable security definer set search_path = public, pg_temp
as $$
    with t as (
        select coalesce((p ->> 'code_failure_burst')::int, 20) as code_burst,
               coalesce((p ->> 'code_failure_window_minutes')::int, 10) as code_window,
               coalesce((p ->> 'admin_pending_days')::int, 7) as pending_days,
               coalesce((p ->> 'bulk_tenants_after_approval')::int, 20) as bulk_tenants,
               coalesce((p ->> 'bulk_tenants_window_hours')::int, 24) as bulk_window,
               coalesce((p ->> 'token_spend_factor')::numeric, 3) as spend_factor,
               coalesce((p ->> 'token_spend_min_tokens')::bigint, 100000) as spend_min,
               coalesce((p ->> 'quota_percent')::numeric, 80) as quota_pct,
               date_trunc('day', now()) as today,
               to_char(now(), 'YYYYMMDD') as day
    ),
    spend as (
        select q.org_id, q.workspace_id,
               coalesce(sum(coalesce(q.tokens_in, 0) + coalesce(q.tokens_out, 0))
                   filter (where q.created_at >= t.today), 0) as today,
               coalesce(sum(coalesce(q.tokens_in, 0) + coalesce(q.tokens_out, 0))
                   filter (where q.created_at < t.today), 0) / 7.0 as daily_mean
        from queries q, t
        where q.created_at >= t.today - interval '7 days'
        group by q.org_id, q.workspace_id
    )
    -- Bursts of failed code attempts from one (hashed) address.
    select 'code_failure_burst', null::uuid, null::uuid, encode(a.ip_hash, 'hex') || ':' || to_char(now(), 'YYYYMMDDHH24')
    from join_attempts a, t
    where a.outcome = 'rejected' and a.ip_hash is not null
      and a.created_at > now() - make_interval(mins => t.code_window)
    group by a.ip_hash, t.code_burst having count(*) >= t.code_burst
    union all
    -- Admins pending approval beyond N days.
    select 'admin_pending_too_long', m.org_id, m.workspace_id, m.id::text
    from memberships m, t
    where m.role = 'admin' and m.status in ('pending', 'pending_approval')
      and m.created_at < now() - make_interval(days => t.pending_days)
    union all
    -- An admin approval followed by bulk member (tenant) creation in that workspace.
    select 'bulk_tenants_after_approval', a.org_id, a.workspace_id, a.id::text
    from memberships a, t
    where a.role = 'admin' and a.status = 'active' and a.decided_at is not null
      and a.decided_at > now() - make_interval(hours => t.bulk_window)
      and (select count(*) from memberships m
           where m.workspace_id = a.workspace_id and m.role = 'tenant' and m.created_at >= a.decided_at)
          >= t.bulk_tenants
    union all
    select 'break_glass_active', b.org_id, b.workspace_id, b.id::text
    from break_glass_sessions b where b.state = 'active'
    union all
    select 'emergency_active', e.org_id, e.workspace_id, e.id::text
    from access_exceptions e where e.state = 'active'
    union all
    select 'operator_session_active', g.org_id, g.workspace_id, g.id::text
    from ops.operator_access_grants g where g.state = 'active'
    union all
    select 'outbox_dead', o.org_id, o.workspace_id, o.id::text
    from index_outbox o where o.state = 'dead'
    union all
    -- KMS state recorded by the key lifecycle and KeyGuard: a disabled key or one scheduled for deletion.
    select 'kms_key_state', k.org_id, null::uuid, k.org_id::text || ':' || k.key_version || ':' || k.state
    from org_keys k where k.state in ('disabled', 'pending_deletion')
    union all
    -- Today's tokens per workspace against its trailing 7-day daily mean.
    select 'token_spend_unusual', s.org_id, s.workspace_id, s.workspace_id::text || ':' || t.day
    from spend s, t
    where s.today >= t.spend_min and s.today > t.spend_factor * s.daily_mean
    union all
    -- Daily LLM token budget at the alert percentage: workspace quota.
    select 'quota_80', s.org_id, s.workspace_id, 'ws:' || s.workspace_id::text || ':' || t.day
    from spend s
    join quotas w on w.scope = 'workspace' and w.scope_id = s.workspace_id and w.llm_tokens_per_day > 0, t
    where s.today * 100 >= w.llm_tokens_per_day * t.quota_pct
    union all
    -- ... and organization quota.
    select 'quota_80', o.org_id, null::uuid, 'org:' || o.org_id::text || ':' || t.day
    from (select s.org_id, sum(s.today) as today from spend s group by s.org_id) o
    join quotas w on w.scope = 'organization' and w.scope_id = o.org_id and w.llm_tokens_per_day > 0, t
    where o.today * 100 >= w.llm_tokens_per_day * t.quota_pct
$$;
revoke all on function app_alert_signals(jsonb) from public;

do $$
begin
    if exists (select 1 from pg_roles where rolname = 'alert_writer') then
        execute 'alter function alert_raise(text, uuid, uuid, text) owner to alert_writer';
        execute 'drop policy if exists alert_writer_insert on alerts';
        execute 'create policy alert_writer_insert on alerts for insert to alert_writer with check (true)';
    end if;
    if exists (select 1 from pg_roles where rolname = 'svc_audit_reader') then
        execute 'drop policy if exists audit_alerts_read on alerts';
        execute 'create policy audit_alerts_read on alerts for select to svc_audit_reader using (true)';
        execute 'drop policy if exists audit_alerts_deliver on alerts';
        execute 'create policy audit_alerts_deliver on alerts for update to svc_audit_reader '
                'using (true) with check (true)';
    end if;
end
$$;
