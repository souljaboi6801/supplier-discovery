-- 0002_review_status.sql — human review outcomes + a faster "my searches" lookup.

alter table public.searches drop constraint if exists searches_status_check;
alter table public.searches add constraint searches_status_check
  check (status in ('queued', 'running', 'awaiting_review', 'approved', 'rejected', 'done', 'failed'));

alter table public.searches add column if not exists updated_at timestamptz not null default now();
