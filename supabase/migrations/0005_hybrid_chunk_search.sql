-- 0005_hybrid_chunk_search.sql — table chunks + keyword search next to vector search (P5 step 3).
-- Why: datasheet specs live in tables full of exact tokens ("VDO", "800 mA", "IDD"); MiniLM alone drifts to prose.

alter table public.datasheet_chunks add column if not exists kind text not null default 'text';  -- text | table
alter table public.datasheet_chunks add column if not exists fts tsvector
  generated always as (to_tsvector('simple', content)) stored;                    -- 'simple': no stemming, keeps symbols
create index if not exists datasheet_chunks_fts_idx on public.datasheet_chunks using gin (fts);

-- Reciprocal rank fusion: each chunk scores 1/(k + rank) in each list it appears in (vector, keyword).
-- query_tsquery is built in code from plain words joined with " | " (any word may match).
create or replace function public.hybrid_datasheet_chunks(
  query_tsquery text,
  query_embedding extensions.vector(384),
  match_mpn text default null,
  match_count int default 8,
  rrf_k int default 50)
returns table (id bigint, mpn text, page int, kind text, content text,
               similarity float, vector_rank bigint, keyword_rank bigint, score float)
language sql stable
set search_path = public, extensions
as $$
  with q as (select to_tsquery('simple', query_tsquery) as tsq),
  sem as (
    select c.id, row_number() over (order by c.embedding <=> query_embedding) as r
    from public.datasheet_chunks c
    where match_mpn is null or c.mpn = match_mpn
    order by c.embedding <=> query_embedding
    limit match_count * 4),
  kw as (
    select c.id, row_number() over (order by ts_rank_cd(c.fts, q.tsq) desc) as r
    from public.datasheet_chunks c, q
    where (match_mpn is null or c.mpn = match_mpn) and c.fts @@ q.tsq
    order by ts_rank_cd(c.fts, q.tsq) desc
    limit match_count * 4),
  fused as (
    select coalesce(s.id, k.id) as id, s.r as sr, k.r as kr,
           coalesce(1.0 / (rrf_k + s.r), 0) + coalesce(1.0 / (rrf_k + k.r), 0) as score
    from sem s full outer join kw k on s.id = k.id)
  select c.id, c.mpn, c.page, c.kind, c.content,
         1 - (c.embedding <=> query_embedding) as similarity, f.sr, f.kr, f.score
  from fused f join public.datasheet_chunks c on c.id = f.id
  order by f.score desc
  limit match_count;
$$;
revoke execute on function public.hybrid_datasheet_chunks(text, extensions.vector, text, int, int)
  from public, anon, authenticated;
