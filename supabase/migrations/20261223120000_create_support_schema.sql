-- Customer support: tickets from emails and the in-app form, their messages, AI drafts and approvals.
-- The backend writes form tickets here. The support service does the rest with its own login, support_service,
-- which reaches these five tables and nothing else. The schema is not exposed through PostgREST.
-- support_service is created without a password, so it cannot log in until one is set outside this repository.

create schema if not exists support;
revoke all on schema support from public, anon, authenticated, service_role;

do $$
begin
    if not exists (select 1 from pg_roles where rolname = 'support_service') then
        create role support_service login noinherit;
    end if;
end
$$;
alter role support_service with connection limit 8;
alter role support_service set statement_timeout = '15s';
alter role support_service set lock_timeout = '5s';
alter role support_service set idle_in_transaction_session_timeout = '60s';

create table if not exists support.tickets (
    -- shown to customers as T-1001
    id bigint generated always as identity (start with 1001) primary key,
    kind text not null check (kind in ('help', 'feature_request')),
    source text not null check (source in ('email', 'form')),
    topic text,
    issue text,
    urgency text,
    mood text,
    -- a short label the service gives feature requests, so similar ones can be counted
    request_label text,
    status text not null default 'new'
        check (status in ('new', 'drafted', 'waiting_approval', 'replied', 'closed')),
    blocking boolean,
    name text not null,
    email text not null,
    user_id text,
    project_id text,
    plan text,
    form jsonb not null default '{}'::jsonb,
    submission_id uuid,
    -- true until a completed sort finds no reason, so a crash or a failed sort leaves a person in charge
    person_required boolean not null default true,
    person_reasons text[] not null default '{}',
    slack_channel text,
    slack_ts text,
    attempts integer not null default 0,
    next_try_at timestamptz not null default now(),
    last_customer_at timestamptz not null default now(),
    close_suggested_at timestamptz,
    closed_at timestamptz,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    -- a double click on the form sends the same submission_id and gets the same ticket
    unique (user_id, submission_id),
    check (source <> 'form' or (user_id is not null and submission_id is not null))
);

create table if not exists support.messages (
    id bigint generated always as identity primary key,
    ticket_id bigint references support.tickets (id) on delete cascade,
    direction text not null check (direction in ('in', 'out')),
    kind text not null check (kind in ('customer', 'ack', 'reply', 'ignored')),
    message_id text not null unique,
    in_reply_to text,
    reference_ids text[] not null default '{}',
    subject text,
    body text,
    sender_email text,
    sender_verified boolean not null default false,
    reply_to text,
    folder text,
    uidvalidity bigint,
    uid bigint,
    ignored_reason text,
    draft_id bigint unique,
    -- sending is saved before the email provider is called; unclear means a person must check, never a retry
    send_state text check (send_state in ('queued', 'sending', 'sent', 'failed', 'unclear', 'blocked')),
    send_attempts integer not null default 0,
    next_send_at timestamptz not null default now(),
    provider_message_id text,
    error_code text,
    created_at timestamptz not null default now(),
    sent_at timestamptz,
    check ((direction = 'out') = (kind in ('ack', 'reply'))),
    check ((direction = 'out') = (send_state is not null)),
    check ((kind = 'reply') = (draft_id is not null)),
    check (kind = 'ignored' or ticket_id is not null),
    check ((kind = 'ignored') = (ignored_reason is not null))
);

create table if not exists support.drafts (
    id bigint generated always as identity primary key,
    ticket_id bigint not null references support.tickets (id) on delete cascade,
    for_message_id bigint references support.messages (id) on delete cascade,
    body text,
    sources jsonb not null default '[]'::jsonb,
    confidence real check (confidence between 0 and 1),
    model text,
    decision text not null default 'pending'
        check (decision in ('pending', 'approved', 'edited', 'written', 'rejected', 'superseded')),
    decided_by text,
    decided_at timestamptz,
    final_text text,
    slack_ts text,
    reminded_at timestamptz,
    created_at timestamptz not null default now(),
    check (decision not in ('approved', 'edited', 'written')
           or (decided_by is not null and decided_at is not null and final_text is not null))
);

do $$
begin
    if not exists (select 1 from pg_constraint where conname = 'messages_draft_id_fkey'
                   and conrelid = 'support.messages'::regclass) then
        alter table support.messages add constraint messages_draft_id_fkey
            foreign key (draft_id) references support.drafts (id) on delete cascade;
    end if;
end
$$;

create table if not exists support.attachments (
    id bigint generated always as identity primary key,
    ticket_id bigint not null references support.tickets (id) on delete cascade,
    message_id bigint not null references support.messages (id) on delete cascade,
    name text not null,
    type text not null,
    size bigint not null check (size >= 0),
    -- a path in the SupportFiles bucket; empty when the file was refused and only its name is kept
    storage_path text,
    created_at timestamptz not null default now()
);

create table if not exists support.mailbox_state (
    folder text primary key,
    uidvalidity bigint not null,
    last_uid bigint not null default 0,
    -- mail that arrived before the first run is never imported, also after the folder is rebuilt
    started_at timestamptz not null default now(),
    -- kept here so that a restart does not give a wrong password three more tries
    failed_logins integer not null default 0,
    last_checked_at timestamptz,
    last_daily_check timestamptz
);

-- one acknowledgement and one waiting draft for each ticket
create unique index if not exists messages_one_ack on support.messages (ticket_id) where kind = 'ack';
create unique index if not exists drafts_one_pending on support.drafts (ticket_id) where decision = 'pending';

-- the service's work lists
create index if not exists tickets_to_handle on support.tickets (next_try_at) where status in ('new', 'drafted');
create index if not exists messages_to_send on support.messages (next_send_at) where send_state in ('queued', 'sending');
-- form rate limit, account erasure and threading
create index if not exists tickets_by_user on support.tickets (user_id, created_at);
create index if not exists tickets_by_email on support.tickets (lower(email));
create index if not exists messages_by_sender on support.messages (lower(sender_email), created_at);
create index if not exists messages_by_ticket on support.messages (ticket_id);
create index if not exists messages_by_provider_id on support.messages (provider_message_id);
create index if not exists drafts_by_ticket on support.drafts (ticket_id);
create index if not exists drafts_by_message on support.drafts (for_message_id);
create index if not exists attachments_by_ticket on support.attachments (ticket_id);
create index if not exists attachments_by_message on support.attachments (message_id);

revoke all on all tables in schema support from public, anon, authenticated, service_role;
grant usage on schema support to support_service;
grant select, insert, update on support.tickets, support.messages, support.drafts, support.attachments,
    support.mailbox_state to support_service;

-- Screenshots and email attachments: private, read and written by the backend only.
-- Plain Postgres (CI's migration rehearsal) has no storage schema; Supabase always does.
do $$
begin
    if to_regclass('storage.buckets') is not null then
        insert into storage.buckets (id, name, public)
            values ('SupportFiles', 'SupportFiles', false)
            on conflict (id) do nothing;
    end if;
end
$$;
