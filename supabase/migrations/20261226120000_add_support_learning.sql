-- Customer support: general answers learned from replies that a person wrote or corrected. The support service suggests
-- them, a person approves them, and then the AI may use them. An approved answer is meant for every customer, so it
-- stays when the ticket or the account behind it is deleted. The backend's account erasure empties all others.

create table if not exists support.learned_answers (
    id bigint generated always as identity primary key,
    question text not null check (length(question) between 1 and 300),
    answer text not null check (length(answer) between 1 and 3000),
    status text not null default 'suggested' check (status in ('suggested', 'approved', 'off', 'replaced')),
    -- the version before this one; every change is a new row
    previous_id bigint references support.learned_answers (id),
    -- names of help answers and guide pages that say something else
    contradicts text[] not null default '{}',
    -- whether the AI answered the question from this entry when it was last asked
    tested_ok boolean,
    tested_at timestamptz,
    source_draft_id bigint references support.drafts (id) on delete set null,
    slack_channel text,
    slack_ts text,
    decided_by text,
    decided_at timestamptz,
    created_at timestamptz not null default now(),
    check (status not in ('approved', 'off') or (decided_by is not null and decided_at is not null))
);
create index if not exists learned_answers_by_draft on support.learned_answers (source_draft_id);

-- when this reply was looked at for something to learn
alter table support.drafts add column if not exists learned_at timestamptz;
-- when the numbers of the last month were shown
alter table support.mailbox_state add column if not exists last_report timestamptz;

revoke all on support.learned_answers from public, anon, authenticated, service_role;
grant select, insert, update on support.learned_answers to support_service;
