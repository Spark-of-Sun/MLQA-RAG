-- Document lifecycle side exits and OCR quarantine (blueprint 11.1, 6.5; R-41.3, R-42.3; task 9.6).
-- `quarantined`: ClamAV found malware; the bytes are deleted and the row is kept as a record. The transition rows
-- (`quarantine`, `delete_quarantined`) are in the generated revision 0021_document_lifecycle.
-- `chunks.quarantined`: a chunk from a page below the OCR confidence threshold. It is stored sealed like any chunk
-- but never embedded and never in the full-text index, until the owner reviews the document.
alter table documents drop constraint if exists documents_lifecycle_check;
alter table documents add constraint documents_lifecycle_check check (lifecycle in (
    'uploading', 'scanning', 'parsing', 'ocr_review', 'indexing', 'indexed', 'failed', 'quarantined', 'held',
    'deleting', 'deleted'));
alter table chunks add column quarantined boolean not null default false;
alter table chunks add constraint chunks_quarantined_unembedded check (not quarantined or embedding is null);
create index chunks_quarantined on chunks (document_id) where quarantined;
