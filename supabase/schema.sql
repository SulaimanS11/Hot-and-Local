create table if not exists public.users (
    id text primary key,
    display_name text not null,
    roles jsonb not null default '["resident"]'::jsonb,
    email text,
    is_demo boolean not null default false,
    neighbourhood text
);

create table if not exists public.storefronts (
    id text primary key,
    name text not null,
    category text,
    subcategory text,
    description text,
    street text,
    neighbourhood text,
    landmark text,
    lat double precision not null,
    lon double precision not null,
    endorsement_count integer not null default 0,
    price_level text,
    price_level_votes jsonb not null default '{}'::jsonb,
    vibe_tags jsonb not null default '{}'::jsonb,
    dietary_options jsonb not null default '[]'::jsonb,
    claim_status text not null default 'unclaimed' check (claim_status in ('unclaimed', 'pending', 'verified')),
    owner_user_id text references public.users(id) on delete set null,
    full_address text,
    hours_summary text,
    phone text,
    website text,
    owner_note text,
    owner_last_updated timestamptz,
    updated_at timestamptz not null default now()
);

create table if not exists public.storefront_items (
    id text primary key,
    store_id text not null references public.storefronts(id) on delete cascade,
    item_key text not null,
    display_name text not null,
    endorsement_count integer not null default 1,
    sample_quotes jsonb not null default '[]'::jsonb,
    updated_at timestamptz not null default now(),
    unique (store_id, item_key)
);

create table if not exists public.storefront_reviews (
    id text primary key,
    store_id text not null references public.storefronts(id) on delete cascade,
    author_user_id text not null references public.users(id) on delete cascade,
    author_name text not null,
    highlight_quote text not null,
    transcript text not null,
    items_mentioned jsonb not null default '[]'::jsonb,
    match_reasons jsonb not null default '[]'::jsonb,
    created_at timestamptz not null default now()
);

create table if not exists public.review_queue (
    id text primary key,
    kind text not null check (kind in ('recommendation', 'claim')),
    status text not null default 'pending' check (status in ('pending', 'approved', 'rejected')),
    submitted_by text not null references public.users(id) on delete cascade,
    submitted_by_name text not null,
    target_store_id text,
    target_store_name text not null,
    extraction jsonb,
    claim_note text,
    decision_reason text,
    reviewed_by text references public.users(id) on delete set null,
    created_at timestamptz not null default now(),
    reviewed_at timestamptz
);

do $$
begin
    if exists (select 1 from information_schema.columns where table_schema = 'public' and table_name = 'review_queue' and column_name = 'submitter_name') then
        alter table public.review_queue rename column submitter_name to submitted_by_name;
    end if;
    if exists (select 1 from information_schema.columns where table_schema = 'public' and table_name = 'review_queue' and column_name = 'payload') then
        alter table public.review_queue drop column payload;
    end if;
    alter table public.review_queue add column if not exists extraction jsonb;
    alter table public.review_queue add column if not exists claim_note text;
end $$;

create index if not exists idx_storefronts_endorsements on public.storefronts(endorsement_count desc);
create index if not exists idx_storefront_items_store on public.storefront_items(store_id, endorsement_count desc);
create index if not exists idx_storefront_reviews_store on public.storefront_reviews(store_id);
create index if not exists idx_review_queue_status on public.review_queue(status);

-- Enable Row Level Security (FastAPI backend connects using service_role secret key)
alter table public.users enable row level security;
alter table public.storefronts enable row level security;
alter table public.storefront_items enable row level security;
alter table public.storefront_reviews enable row level security;
alter table public.review_queue enable row level security;

drop policy if exists "Public read storefronts" on public.storefronts;
create policy "Public read storefronts" on public.storefronts for select using (true);

drop policy if exists "Public read storefront_items" on public.storefront_items;
create policy "Public read storefront_items" on public.storefront_items for select using (true);

drop policy if exists "Public read storefront_reviews" on public.storefront_reviews;
create policy "Public read storefront_reviews" on public.storefront_reviews for select using (true);
