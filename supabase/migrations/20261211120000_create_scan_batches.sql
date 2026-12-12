-- Photo-to-Data: batches of photographed register pages, read into a draft table before the user confirms it.
-- Only the service key touches these tables, functions and the ScanPages bucket.

create table if not exists public.scan_batches (
    batch_id uuid primary key default gen_random_uuid(),
    project_id text not null,
    user_id text not null,
    state text not null default 'open'
        check (state in ('open', 'queued', 'processing', 'ready', 'failed', 'confirming', 'confirmed')),
    fail_reason text,
    draft jsonb,
    processing_started_at timestamptz,
    last_progress_at timestamptz,
    attempts integer not null default 0,
    confirmed_table_name text,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    check (state <> 'failed' or fail_reason is not null)
);

-- every batch of a project (resume list, project delete) and of a user (account erasure)
create index if not exists scan_batches_by_project on public.scan_batches (project_id, updated_at desc);
create index if not exists scan_batches_by_user on public.scan_batches (user_id);
-- the daily 30-day sweep
create index if not exists scan_batches_by_created on public.scan_batches (created_at);

create index if not exists scan_batches_in_flight
    on public.scan_batches (last_progress_at)
    where state in ('queued', 'processing', 'confirming');

create table if not exists public.scan_batch_pages (
    batch_id uuid not null references public.scan_batches (batch_id) on delete cascade,
    page_index integer not null check (page_index between 0 and 149),
    storage_path text not null,
    processed boolean not null default false,
    unread boolean not null default false,
    page_result jsonb,
    uploaded_at timestamptz not null default now(),
    primary key (batch_id, page_index)
);

-- Pages each user started reading, kept when a batch is discarded, so the daily limit cannot be reset.
create table if not exists public.scan_usage (
    id bigserial primary key,
    user_id text not null,
    pages integer not null check (pages > 0),
    started_at timestamptz not null default now()
);

create index if not exists scan_usage_by_user_started on public.scan_usage (user_id, started_at);

alter table public.scan_batches enable row level security;
alter table public.scan_batch_pages enable row level security;
alter table public.scan_usage enable row level security;
revoke all on table public.scan_batches, public.scan_batch_pages, public.scan_usage from anon, authenticated;
grant select, insert, update, delete on table public.scan_batches, public.scan_batch_pages, public.scan_usage to service_role;
revoke all on sequence public.scan_usage_id_seq from anon, authenticated;
grant usage on sequence public.scan_usage_id_seq to service_role;

-- Upload: accept a page only while its batch is open. The batch row lock orders it against scan_start.
create or replace function public.scan_put_page(p_batch uuid, p_index integer, p_path text)
returns table (outcome text, replaced_path text)
language plpgsql
set search_path = public
as $$
declare
    current_state text;
    previous_path text;
begin
    select state into current_state from public.scan_batches where batch_id = p_batch for update;
    if current_state is null then
        return query select 'missing'::text, null::text;
        return;
    end if;
    if current_state in ('confirming', 'confirmed') then
        return query select 'confirmed'::text, null::text;
        return;
    end if;
    if current_state <> 'open' then
        return query select 'closed'::text, null::text;
        return;
    end if;
    select storage_path into previous_path
        from public.scan_batch_pages where batch_id = p_batch and page_index = p_index;
    insert into public.scan_batch_pages (batch_id, page_index, storage_path)
        values (p_batch, p_index, p_path)
        on conflict (batch_id, page_index) do update
            set storage_path = excluded.storage_path, processed = false, unread = false,
                page_result = null, uploaded_at = now();
    update public.scan_batches set updated_at = now() where batch_id = p_batch;
    return query select 'ok'::text, previous_path;
end
$$;

-- Process: close uploads once. Returns 'started' when this call closed them, else the batch's state,
-- or 'missing', 'empty' or 'limit'.
-- p_daily_limit caps the pages a user starts reading in 24 hours, this batch included.
create or replace function public.scan_start(p_batch uuid, p_daily_limit integer)
returns text
language plpgsql
set search_path = public
as $$
declare
    current_state text;
    owner_id text;
    page_total integer;
    started_today integer;
begin
    select state, user_id into current_state, owner_id
        from public.scan_batches where batch_id = p_batch for update;
    if current_state is null then
        return 'missing';
    end if;
    if current_state <> 'open' then
        return current_state;
    end if;
    select count(*) into page_total from public.scan_batch_pages where batch_id = p_batch;
    if page_total = 0 then
        return 'empty';
    end if;
    -- one user's starts take turns, so two batches started together cannot both slip under the limit
    perform pg_advisory_xact_lock(hashtext('scan_start:' || owner_id));
    select coalesce(sum(pages), 0) into started_today
        from public.scan_usage
        where user_id = owner_id and started_at >= now() - interval '24 hours';
    if started_today + page_total > p_daily_limit then
        return 'limit';
    end if;
    insert into public.scan_usage (user_id, pages) values (owner_id, page_total);
    update public.scan_batches
        set state = 'queued', processing_started_at = now(), last_progress_at = now(),
            attempts = attempts + 1, updated_at = now()
        where batch_id = p_batch;
    return 'started';
end
$$;

-- Status: the batch row and both page counts in one read. No side effects.
create or replace function public.scan_status(p_batch uuid)
returns table (
    batch_id uuid, project_id text, user_id text, state text, fail_reason text,
    processing_started_at timestamptz, page_count bigint, pages_processed bigint
)
language sql
stable
set search_path = public
as $$
    select b.batch_id, b.project_id, b.user_id, b.state, b.fail_reason, b.processing_started_at,
           (select count(*) from public.scan_batch_pages p where p.batch_id = b.batch_id),
           (select count(*) from public.scan_batch_pages p where p.batch_id = b.batch_id and p.processed)
    from public.scan_batches b
    where b.batch_id = p_batch;
$$;

-- Resume list: a user's unconfirmed batches in a project, newest first.
create or replace function public.scan_open_batches(p_project text, p_user text)
returns table (batch_id uuid, state text, page_count bigint, updated_at timestamptz)
language sql
stable
set search_path = public
as $$
    select b.batch_id, b.state,
           (select count(*) from public.scan_batch_pages p where p.batch_id = b.batch_id),
           b.updated_at
    from public.scan_batches b
    where b.project_id = p_project and b.user_id = p_user
      and b.state not in ('confirming', 'confirmed')
    order by b.updated_at desc;
$$;

revoke all on function public.scan_put_page(uuid, integer, text) from public, anon, authenticated;
revoke all on function public.scan_start(uuid, integer) from public, anon, authenticated;
revoke all on function public.scan_status(uuid) from public, anon, authenticated;
revoke all on function public.scan_open_batches(text, text) from public, anon, authenticated;
grant execute on function public.scan_put_page(uuid, integer, text) to service_role;
grant execute on function public.scan_start(uuid, integer) to service_role;
grant execute on function public.scan_status(uuid) to service_role;
grant execute on function public.scan_open_batches(text, text) to service_role;

-- Page photos: private, read and written with the service key only.
-- Plain Postgres (CI's migration rehearsal) has no storage schema; Supabase always does.
do $$
begin
    if to_regclass('storage.buckets') is not null then
        insert into storage.buckets (id, name, public)
            values ('ScanPages', 'ScanPages', false)
            on conflict (id) do nothing;
    end if;
end
$$;
