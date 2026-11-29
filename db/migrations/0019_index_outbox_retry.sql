-- Outbox retry with backoff (blueprint 10.6, R-36 criterion 2; task 9.10). The indexer picks a pending row only
-- once `next_attempt_at` has passed and pushes it back exponentially after each failure, so one failing document
-- does not stall the queue. The trigger that writes the rows (also on delete and on `lifecycle = 'deleting'`) is in
-- db/policies/11_access.sql, which is re-applied on every migrate.
alter table index_outbox add column next_attempt_at timestamptz not null default now();
drop index if exists index_outbox_pending;
create index index_outbox_pending on index_outbox (next_attempt_at) where state = 'pending';
create index index_outbox_document on index_outbox (document_id) where state = 'pending';
