# Data Model

## Pydantic models (src/supplier_agent/models.py)

```python
class PriceBreak(BaseModel):
    qty: int
    unit_price: Decimal
    currency: str

class SupplierRecord(BaseModel):
    supplier_name: str
    distributor_type: Literal["authorized", "broker", "unknown"]
    mpn: str
    manufacturer: str | None
    description: str | None
    price_breaks: list[PriceBreak]
    unit_price_at_qty: Decimal | None      # computed in code
    total_inr_at_qty: Decimal | None       # computed in code
    stock_qty: int | None
    moq: int | None
    order_multiple: int | None             # must order in multiples of this
    lead_time_days: int | None
    country: str | None
    datasheet_url: str | None
    product_url: str | None
    source_tier: Literal[1, 2, 3, 4]
    source_name: str                        # "mouser", "digikey", "element14", ...
    supplier_part_number: str | None        # distributor's own SKU
    fetched_at: datetime                    # time of the original API call
    from_cache: bool = False                # served from api_cache
    confidence: float = 1.0
    notes: str | None = None

class RequestItem(BaseModel):
    mpn: str
    qty: int                                # > 0
    manufacturer: str | None = None         # only this maker's offers are eligible

class SearchRequest(BaseModel):
    items: list[RequestItem]                # 1..200
    deadline: date | None
    region: str = "IN"

class FetchResult(BaseModel):            # one (item x provider) fetch
    item_index: int
    provider: str
    records: list[SupplierRecord]
    error: str | None                       # safe message, never URLs/keys

class RankedOffer(BaseModel):            # record + what code worked out
    record: SupplierRecord                  # with unit_price_at_qty / total_inr_at_qty
    requested_qty: int
    order_qty: int | None                   # after MOQ / multiple / first break
    fx_rate_to_inr: Decimal | None
    price_basis: str                        # "excl. GST and import duty" / "excl. GST" (terms.py)
    prices_include_gst: bool | None         # None = not stated (e.g. Marketplace sellers)
    delivery_label: str | None              # "4-6 business days (UK stock)"; None = not stated
    delivery_days_max: int | None
    latest_arrival: date | None             # today (+ lead) + max delivery days
    eligible: bool
    reasons: list[str]
    score: float | None                     # 1.0 = cheapest eligible
    rank: int | None                        # 1-based among eligible

class ItemResult(BaseModel):
    item: RequestItem
    offers: list[RankedOffer]               # eligible by rank, then ineligible
    errors: list[str]                       # provider failures

class PartSpec(BaseModel):                  # rag/specs.py; one per MPN in part_specs.spec
    mpn: str
    category: str                           # mcu | ldo | diode | can_transceiver | instrumentation_amp
                                            # | digital_isolator | rs232_transceiver (CATEGORIES)
    datasheet_id: str | None
    values: dict[str, SpecValue]            # only values that passed the code checks
    missing: list[str]                      # LLM found nothing
    rejected: dict[str, str]                # key -> why code refused the LLM's answer
    chunks_read: int
    extracted_at: str

class SpecValue(BaseModel):
    key: str                                # e.g. dropout_v, flash_kb
    value: float | None                     # canonical unit of the param (V, mA, KB, ...)
    text: str | None                        # text params (core, package)
    unit: str
    as_printed: str                         # "1.3 V" as in the datasheet
    page: int                               # from the chunk, not from the LLM
    chunk_id: int
    quote: str                              # verbatim; checked to be in the chunk
    condition: str | None                   # LLM note (max/typ, test condition): NOT checked
    variant_ok: bool | None                 # variant-specific params: cited row names this MPN?

class AlternativeSuggestion(BaseModel):
    target_mpn: str
    candidate_mpn: str
    match_score: float
    must_match_ok: bool
    differences: list[str]
    explanation: str
    citations: list[Citation]               # doc + page
    stock_ok: bool
```

## Supabase tables (supabase/migrations/0001_init.sql)

```sql
create extension if not exists vector;

create table searches (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id),
  request jsonb not null,
  status text not null default 'queued',   -- queued | running | awaiting_review | done | failed
  created_at timestamptz default now()
);

create table run_events (
  id bigserial primary key,
  search_id uuid references searches(id) on delete cascade,
  step text not null,
  message text,
  created_at timestamptz default now()
);

create table supplier_records (
  id bigserial primary key,
  search_id uuid references searches(id) on delete cascade,
  record jsonb not null,                   -- SupplierRecord
  rank int,
  approved boolean
);

create table api_cache (
  key text primary key,                    -- provider + normalised query
  provider text not null,
  response jsonb not null,
  fetched_at timestamptz default now(),
  expires_at timestamptz not null
);

create table datasheets (
  id uuid primary key default gen_random_uuid(),
  mpn text not null,
  manufacturer text,
  source_url text,
  storage_path text,
  status text default 'pending',           -- pending | downloaded | ingested | manual | failed
  created_at timestamptz default now()
);

create table datasheet_chunks (
  id bigserial primary key,
  datasheet_id uuid references datasheets(id) on delete cascade,
  mpn text not null,
  page int,
  content text not null,
  embedding vector(384)
);

create table part_specs (
  mpn text primary key,
  spec jsonb not null,                     -- PartSpec
  datasheet_id uuid references datasheets(id)
);

create table alternatives (
  id bigserial primary key,
  search_id uuid references searches(id) on delete cascade,
  suggestion jsonb not null,               -- AlternativeSuggestion
  accepted boolean
);

-- RLS: users see only their own searches and related rows
alter table searches enable row level security;
create policy "own searches" on searches for all using (auth.uid() = user_id);
-- (repeat for run_events, supplier_records, alternatives via search_id join)
-- api_cache, datasheets, datasheet_chunks, part_specs: service key only (no anon access)

-- Vector search RPC
create or replace function match_datasheet_chunks(
  query_embedding vector(384), match_mpn text default null, match_count int default 5)
returns table (id bigint, mpn text, page int, content text, similarity float)
language sql stable as $$
  select id, mpn, page, content, 1 - (embedding <=> query_embedding) as similarity
  from datasheet_chunks
  where match_mpn is null or mpn = match_mpn
  order by embedding <=> query_embedding
  limit match_count;
$$;
```

## LangGraph checkpoint tables
Created by `AsyncPostgresSaver.setup()` (`checkpoints`, `checkpoint_blobs`, `checkpoint_writes`, `checkpoint_migrations`).
`graph/checkpoint.py` enables RLS on them (no policies) so the anon key cannot read saved runs.

## Storage buckets (all private)
- `datasheets` — PDFs
- `uploads` — user BOMs and quotes
- `exports` — CSV/Excel results

## Order summary (P4b, `order.py`; built only for approved runs)
```
SearchRequest.import_duty_pct: Decimal | None   # user's own estimate, off by default; never from the LLM
RankedOffer.import_duty_badge / est_landed_inr / est_landed_label

OrderSummary
  orders: [DistributorOrder]       # one per (source_name, supplier_name, distributor_type)
    lines: [OrderLine]             # mpn, qty, unit price, total_inr, price_basis, delivery, product_url, source, fetched_at
    subtotal_inr                   # excl. GST
    delivery_charge_inr | None     # None = no verified source page ("delivery charge not verified")
    total_inr | None, latest_arrival | None
  unfilled: [UnfilledLine]         # item_index, mpn, qty, reason
  goods_subtotal_inr, delivery_charges_inr (verified only), unverified_charges, grand_total_inr, grand_total_label
```
