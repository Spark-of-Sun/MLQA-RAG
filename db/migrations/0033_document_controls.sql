-- Document controls (task 23.5; R-42.4, R-43.1). A reviewed OCR page creates a new document version whose text
-- came from a person: `document_versions.text_source` gains `human_corrected`. The corrected chunks carry that
-- version in `chunks.version` (their offsets, pages and spans are copied from the quarantined chunks they replace).
-- The held-document queue, reassignment, crypto-shred and the owner's tier and matter change are SECURITY DEFINER
-- functions in db/policies/47_document_controls.sql (re-applied on every migrate).
alter table document_versions drop constraint if exists document_versions_text_source_check;
alter table document_versions add constraint document_versions_text_source_check check (
    text_source in ('text_layer', 'ocr', 'mixed', 'structured', 'human_corrected')
);
