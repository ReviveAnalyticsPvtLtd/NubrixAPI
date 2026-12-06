-- One ledger for administrator trial extensions and reductions. Each direction keeps the
-- rules its own table had; only extensions carry the credit-sync outbox columns.
-- admin_free_trial_extensions and admin_free_trial_reductions stay, unread, until this has
-- run for a release; the copy below is safe to run again before they are dropped.
create table if not exists public.admin_trial_adjustments (
    id uuid primary key default gen_random_uuid(),
    direction text not null,
    idempotency_key uuid not null unique,
    request_hash text not null,
    user_id text not null,
    subscription_id uuid references public.subscriptions(id) on delete set null,
    requested_by uuid not null references public.admin_users(id),
    days integer not null,
    reason text,
    outcome text not null default 'PENDING',
    days_added integer,
    days_removed integer,
    previous_expiry timestamptz,
    new_expiry timestamptz,
    credit_sync_status text not null default 'NOT_APPLICABLE',
    credit_quota bigint,
    credit_topup_tokens bigint,
    credit_period_end timestamptz,
    credit_generation bigint,
    access_still_banned boolean not null default false,
    error_code text,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    completed_at timestamptz,
    constraint admin_trial_adjustments_direction_chk
        check (direction in ('EXTEND', 'REDUCE')),
    constraint admin_trial_adjustments_hash_chk
        check (request_hash ~ '^[0-9a-f]{64}$'),
    constraint admin_trial_adjustments_days_chk
        check (days between 1 and 30),
    constraint admin_trial_adjustments_reason_chk
        check (
            (direction = 'EXTEND' and (reason is null or char_length(reason) <= 1000))
            or (direction = 'REDUCE' and char_length(btrim(reason)) between 1 and 1000)
        ),
    constraint admin_trial_adjustments_outcome_chk
        check (outcome in ('PENDING', 'EXTENDED', 'REDUCED', 'FAILED')),
    constraint admin_trial_adjustments_days_added_chk
        check (days_added is null or days_added between 1 and 30),
    constraint admin_trial_adjustments_days_removed_chk
        check (days_removed is null or days_removed between 1 and 30),
    constraint admin_trial_adjustments_credit_status_chk
        check (credit_sync_status in (
            'PENDING', 'SYNCED', 'SUPERSEDED', 'CANCELLED', 'NOT_APPLICABLE'
        )),
    constraint admin_trial_adjustments_credit_values_chk
        check (
            (credit_quota is null or credit_quota >= 0)
            and (credit_topup_tokens is null or credit_topup_tokens >= 0)
            and (credit_generation is null or credit_generation >= 0)
        ),
    constraint admin_trial_adjustments_extend_shape_chk
        check (
            direction <> 'EXTEND'
            or (
                days_removed is null
                and (
                    (
                        outcome = 'PENDING'
                        and completed_at is null
                        and days_added is null
                        and previous_expiry is null
                        and new_expiry is null
                        and credit_sync_status = 'NOT_APPLICABLE'
                        and credit_quota is null
                        and credit_topup_tokens is null
                        and credit_period_end is null
                        and credit_generation is null
                        and error_code is null
                    )
                    or (
                        outcome = 'EXTENDED'
                        and completed_at is not null
                        and days_added is not null
                        and new_expiry is not null
                        and credit_sync_status in ('PENDING', 'SYNCED', 'SUPERSEDED', 'CANCELLED')
                        and credit_quota is not null
                        and credit_topup_tokens is not null
                        and credit_period_end is not null
                        and credit_generation is not null
                        and error_code is null
                    )
                    or (
                        outcome = 'FAILED'
                        and completed_at is not null
                        and days_added is null
                        and previous_expiry is null
                        and new_expiry is null
                        and credit_sync_status = 'NOT_APPLICABLE'
                        and credit_quota is null
                        and credit_topup_tokens is null
                        and credit_period_end is null
                        and credit_generation is null
                        and error_code is not null
                    )
                )
            )
        ),
    constraint admin_trial_adjustments_reduce_shape_chk
        check (
            direction <> 'REDUCE'
            or (
                days_added is null
                and credit_sync_status = 'NOT_APPLICABLE'
                and credit_quota is null
                and credit_topup_tokens is null
                and credit_period_end is null
                and credit_generation is null
                and (
                    (
                        outcome = 'PENDING'
                        and completed_at is null
                        and days_removed is null
                        and previous_expiry is null
                        and new_expiry is null
                        and error_code is null
                    )
                    or (
                        outcome = 'REDUCED'
                        and completed_at is not null
                        and days_removed is not null
                        and days_removed = days
                        and previous_expiry is not null
                        and new_expiry is not null
                        and new_expiry < previous_expiry
                        and previous_expiry - new_expiry = days * interval '1 day'
                        and error_code is null
                    )
                    or (
                        outcome = 'FAILED'
                        and completed_at is not null
                        and days_removed is null
                        and previous_expiry is null
                        and new_expiry is null
                        and error_code is not null
                    )
                )
            )
        )
);

comment on table public.admin_trial_adjustments is
    'Idempotent single-user administrator free-trial extension and reduction ledger; extensions are also the credit-sync outbox.';
comment on column public.admin_trial_adjustments.user_id is
    'Product user identifier. The user-erasure workflow removes matching operations.';

create index if not exists admin_trial_adjustments_requested_by_idx
    on public.admin_trial_adjustments (requested_by, created_at desc);

create index if not exists admin_trial_adjustments_user_idx
    on public.admin_trial_adjustments (user_id, created_at desc);

create index if not exists admin_trial_adjustments_pending_credit_idx
    on public.admin_trial_adjustments (created_at)
    where credit_sync_status = 'PENDING';

alter table public.admin_trial_adjustments enable row level security;

revoke all on table public.admin_trial_adjustments from anon, authenticated;

grant select, insert, update, delete
    on table public.admin_trial_adjustments to service_role;

insert into public.admin_trial_adjustments (
    id, direction, idempotency_key, request_hash, user_id, subscription_id,
    requested_by, days, reason, outcome, days_added, previous_expiry, new_expiry,
    credit_sync_status, credit_quota, credit_topup_tokens, credit_period_end,
    credit_generation, access_still_banned, error_code, created_at, updated_at,
    completed_at
)
select
    id, 'EXTEND', idempotency_key, request_hash, user_id,
    -- The old extension table had no foreign key; keep only subscriptions that still exist.
    (select s.id from public.subscriptions s where s.id = e.subscription_id),
    requested_by, days, reason, outcome, days_added, previous_expiry, new_expiry,
    credit_sync_status, credit_quota, credit_topup_tokens, credit_period_end,
    credit_generation, access_still_banned, error_code, created_at, updated_at,
    completed_at
from public.admin_free_trial_extensions e
on conflict (id) do nothing;

insert into public.admin_trial_adjustments (
    id, direction, idempotency_key, request_hash, user_id, subscription_id,
    requested_by, days, reason, outcome, days_removed, previous_expiry, new_expiry,
    access_still_banned, error_code, created_at, updated_at, completed_at
)
select
    id, 'REDUCE', idempotency_key, request_hash, user_id, subscription_id,
    requested_by, days, reason, outcome, days_removed, previous_expiry, new_expiry,
    access_still_banned, error_code, created_at, updated_at, completed_at
from public.admin_free_trial_reductions
on conflict (id) do nothing;

-- Credit reconciliation must not overwrite a balance an extension has yet to publish.
create or replace function public.reconcile_credit_balance_if_no_admin_refresh(
    p_user_id text,
    p_remaining_tokens bigint,
    p_used_tokens bigint,
    p_last_reconciled_at timestamptz,
    p_period_start timestamptz,
    p_period_end timestamptz
)
returns boolean
language plpgsql
security definer
set search_path = ''
as $$
begin
    perform pg_advisory_xact_lock(hashtextextended(p_user_id, 0));

    update public.credit_balances as balance
    set remaining_tokens = greatest(0, p_remaining_tokens),
        used_tokens = greatest(0, p_used_tokens),
        period_start = coalesce(p_period_start, balance.period_start),
        period_end = coalesce(p_period_end, balance.period_end),
        last_reset_at = case
            when p_period_end is null then balance.last_reset_at
            else p_last_reconciled_at
        end,
        last_reconciled_at = p_last_reconciled_at,
        updated_at = p_last_reconciled_at
    where balance.user_id = p_user_id
      and not exists (
          select 1
          from public.admin_trial_adjustments as adjustment
          where adjustment.user_id = p_user_id
            and adjustment.credit_sync_status = 'PENDING'
      );

    return found;
end;
$$;
