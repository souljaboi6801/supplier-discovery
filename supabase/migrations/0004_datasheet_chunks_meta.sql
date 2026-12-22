-- 0004_datasheet_chunks_meta.sql — what step 2 (extract, chunk, embed) did to each datasheet (P5).

alter table public.datasheets add column if not exists page_count int;
alter table public.datasheets add column if not exists chunk_count int;
alter table public.datasheets add column if not exists embed_model text;     -- vectors are only comparable within one model
alter table public.datasheets add column if not exists ingested_at timestamptz;

create index if not exists datasheet_chunks_datasheet_idx on public.datasheet_chunks (datasheet_id);
