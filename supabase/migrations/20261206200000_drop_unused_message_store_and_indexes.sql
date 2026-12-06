-- message_store held transformation chat history for one day in June 2026 and has had no
-- reader or writer since. Each index below duplicates a unique index on the same columns
-- (Sessions_accessToken_key, Users_email_key, uq_credit_balances_user,
-- idx_subscriptions_one_canonical) or covers only lowercase invoice statuses the code no
-- longer writes. Already applied to production on 2026-12-06, where this is a no-op.
DROP TABLE IF EXISTS public.message_store;
DROP INDEX IF EXISTS public.idx_sessions_access_token;
DROP INDEX IF EXISTS public.idx_users_email;
DROP INDEX IF EXISTS public.idx_credit_balances_user_unique;
DROP INDEX IF EXISTS public.idx_subscriptions_canonical_lookup;
DROP INDEX IF EXISTS public.idx_invoices_status_due;
