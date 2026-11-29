-- Embedding cache per workspace (blueprint 10.8, G4.9; closes DEV-04 for the schema; task 9.8). The cache was keyed
-- by (org_id, model, text_sha256), so every workspace of an organization shared vectors and whether a text had been
-- seen in another workspace could be inferred. The key becomes (org_id, workspace_id, model, text_sha256), with a
-- composite foreign key to the workspace, so the cache is removed with the workspace.
--
-- Existing rows carry no workspace and cannot be attributed, so they are dropped. This is a cache: the only cost is
-- that the next re-index of a document embeds its passages again (no stored chunk or vector changes).
-- The vector width stays 768: the self-hosted default (BAAI/bge-base-en-v1.5) and Gemini both return 768.
truncate embedding_cache;  -- not delete: FORCE ROW LEVEL SECURITY hides rows from the owner, so delete removes none
alter table embedding_cache add column workspace_id uuid not null;
alter table embedding_cache drop constraint embedding_cache_pkey;
alter table embedding_cache add primary key (org_id, workspace_id, model, text_sha256);
alter table embedding_cache
    add constraint embedding_cache_workspace_fk foreign key (org_id, workspace_id)
        references workspaces (org_id, id) on delete cascade;
