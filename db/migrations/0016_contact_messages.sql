-- Messages from the contact form on onekami.site/contact (public_site feature).
--
-- Only the visitor's email address and the two options they chose are kept. Their name, organization and message
-- go to the team by email (sent by the website, not by this API) and are never written here.
--
--   email_ct            the address, sealed with the platform contact key (lmqa_keys purpose contact_message.email,
--                       bound to the row id), like users.email
--   email_blind_index   HMAC of the normalized address under the platform blind-index key, for "earlier messages
--                       from this address" lookups without a plaintext column
--   founder_* / autoreply_* / send_error
--                       what the website reported after sending the two emails (Resend ids, or the failure);
--                       recorded once, then delivery_recorded_at is set
--
-- Written only by svc_identity (db/roles/grants.sql); FORCE RLS and the identity_all policy come from
-- db/policies/15_force_rls.sql.
create table contact_messages (
    id                    uuid primary key,
    created_at            timestamptz not null default now(),
    email_ct              bytea not null,
    email_blind_index     bytea not null,
    product               text not null check (product in ('legal', 'medical', 'both', 'not_sure')),
    topic                 text not null check (topic in ('demo', 'pilot', 'pricing', 'support', 'security')),
    status                text not null default 'new' check (status in ('new', 'replied', 'closed', 'spam')),
    founder_email_id      text check (length(founder_email_id) <= 100),
    founder_notified_at   timestamptz,
    autoreply_email_id    text check (length(autoreply_email_id) <= 100),
    autoreply_sent_at     timestamptz,
    send_error            text check (length(send_error) <= 1000),
    delivery_recorded_at  timestamptz
);
create index contact_messages_status_created on contact_messages (status, created_at desc);
create index contact_messages_email on contact_messages (email_blind_index);
