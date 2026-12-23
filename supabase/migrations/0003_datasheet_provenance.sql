-- 0003_datasheet_provenance.sql — where each datasheet came from, and one row per part (P5).

alter table public.datasheets add column if not exists sha256 text;          -- storage name: pdf/<sha256>.pdf
alter table public.datasheets add column if not exists byte_size int;
alter table public.datasheets add column if not exists url_source text;      -- mouser | digikey | element14 | manual
alter table public.datasheets add column if not exists fetched_at timestamptz;
alter table public.datasheets add column if not exists error text;           -- why the last attempt failed
alter table public.datasheets add column if not exists updated_at timestamptz not null default now();

-- one row per MPN (the latest attempt); several MPNs may share one PDF (same sha256)
create unique index if not exists datasheets_mpn_key on public.datasheets (mpn);
create index if not exists datasheets_sha256_idx on public.datasheets (sha256);
