-- 0001_init.sql — Supplier Discovery Agent: tables, RLS, pgvector, private buckets.
-- Safe to re-run (idempotent where Postgres allows).

create extension if not exists vector with schema extensions;

-- ---------------------------------------------------------------- user-owned
create table if not exists public.searches (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete cascade,
  request jsonb not null,
  status text not null default 'queued'
    check (status in ('queued', 'running', 'awaiting_review', 'done', 'failed')),
  created_at timestamptz not null default now()
);
create index if not exists searches_user_idx on public.searches (user_id, created_at desc);

create table if not exists public.run_events (
  id bigserial primary key,
  search_id uuid not null references public.searches(id) on delete cascade,
  step text not null,
  message text,
  created_at timestamptz not null default now()
);
create index if not exists run_events_search_idx on public.run_events (search_id, id);

create table if not exists public.supplier_records (
  id bigserial primary key,
  search_id uuid not null references public.searches(id) on delete cascade,
  record jsonb not null,                   -- SupplierRecord
  rank int,
  approved boolean
);
create index if not exists supplier_records_search_idx on public.supplier_records (search_id);

create table if not exists public.alternatives (
  id bigserial primary key,
  search_id uuid not null references public.searches(id) on delete cascade,
  suggestion jsonb not null,               -- AlternativeSuggestion
  accepted boolean
);
create index if not exists alternatives_search_idx on public.alternatives (search_id);

-- ---------------------------------------------------------------- shared (service key only)
create table if not exists public.api_cache (
  key text primary key,                    -- provider + normalised query
  provider text not null,
  response jsonb not null,
  fetched_at timestamptz not null default now(),
  expires_at timestamptz not null
);
create index if not exists api_cache_expires_idx on public.api_cache (expires_at);

create table if not exists public.datasheets (
  id uuid primary key default gen_random_uuid(),
  mpn text not null,
  manufacturer text,
  source_url text,
  storage_path text,
  status text not null default 'pending'
    check (status in ('pending', 'downloaded', 'ingested', 'manual', 'failed')),
  created_at timestamptz not null default now()
);
create index if not exists datasheets_mpn_idx on public.datasheets (mpn);

create table if not exists public.datasheet_chunks (
  id bigserial primary key,
  datasheet_id uuid references public.datasheets(id) on delete cascade,
  mpn text not null,
  page int,
  content text not null,
  embedding extensions.vector(384)
);
create index if not exists datasheet_chunks_mpn_idx on public.datasheet_chunks (mpn);
create index if not exists datasheet_chunks_embedding_idx
  on public.datasheet_chunks using hnsw (embedding extensions.vector_cosine_ops);

create table if not exists public.part_specs (
  mpn text primary key,
  spec jsonb not null,                     -- PartSpec
  datasheet_id uuid references public.datasheets(id) on delete set null
);

-- ---------------------------------------------------------------- RLS
alter table public.searches          enable row level security;
alter table public.run_events        enable row level security;
alter table public.supplier_records  enable row level security;
alter table public.alternatives      enable row level security;
-- RLS on with no policies = no anon/authenticated access; the service key bypasses RLS.
alter table public.api_cache         enable row level security;
alter table public.datasheets        enable row level security;
alter table public.datasheet_chunks  enable row level security;
alter table public.part_specs        enable row level security;

drop policy if exists "own searches" on public.searches;
create policy "own searches" on public.searches
  for all to authenticated
  using ((select auth.uid()) = user_id)
  with check ((select auth.uid()) = user_id);

drop policy if exists "own run_events" on public.run_events;
create policy "own run_events" on public.run_events
  for select to authenticated
  using (exists (select 1 from public.searches s
                 where s.id = search_id and s.user_id = (select auth.uid())));

drop policy if exists "own supplier_records" on public.supplier_records;
create policy "own supplier_records" on public.supplier_records
  for select to authenticated
  using (exists (select 1 from public.searches s
                 where s.id = search_id and s.user_id = (select auth.uid())));

drop policy if exists "own alternatives" on public.alternatives;
create policy "own alternatives" on public.alternatives
  for select to authenticated
  using (exists (select 1 from public.searches s
                 where s.id = search_id and s.user_id = (select auth.uid())));

-- ---------------------------------------------------------------- vector search RPC
create or replace function public.match_datasheet_chunks(
  query_embedding extensions.vector(384),
  match_mpn text default null,
  match_count int default 5)
returns table (id bigint, mpn text, page int, content text, similarity float)
language sql stable
set search_path = public, extensions
as $$
  select c.id, c.mpn, c.page, c.content, 1 - (c.embedding <=> query_embedding) as similarity
  from public.datasheet_chunks c
  where match_mpn is null or c.mpn = match_mpn
  order by c.embedding <=> query_embedding
  limit match_count;
$$;
revoke execute on function public.match_datasheet_chunks(extensions.vector, text, int)
  from public, anon, authenticated;

-- ---------------------------------------------------------------- private storage buckets
insert into storage.buckets (id, name, public)
values ('datasheets', 'datasheets', false),
       ('uploads',    'uploads',    false),
       ('exports',    'exports',    false)
on conflict (id) do update set public = false;
