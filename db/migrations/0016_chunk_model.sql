-- Chunk model (blueprint 11.2; R-43 criterion 1; closes DEV-25 for the schema). The token-based chunker emits the
-- 11.2 kinds, so the kind check widens from (preamble, section, paragraph). Each chunk records its source ranges in
-- `spans` (an array of {page, char_start, char_end, bbox}; offsets only, no text) and how many leading tokens repeat
-- the previous chunk in `overlap_tokens`. Existing rows get an empty span list and no overlap.
alter table chunks drop constraint if exists chunks_kind_check;
alter table chunks add constraint chunks_kind_check check (kind in (
    'preamble', 'clause', 'section', 'soap_subjective', 'soap_objective', 'soap_assessment', 'soap_plan',
    'paragraph', 'table', 'footnote'
));
alter table chunks
    add column spans          jsonb not null default '[]'::jsonb check (jsonb_typeof(spans) = 'array'),
    add column overlap_tokens int not null default 0 check (overlap_tokens >= 0);
