-- admin_trial_adjustments replaced both tables on 2026-12-06 and has run for a release since.
-- 20261206230000 copied their rows; nothing has read or written them after that.
DROP TABLE IF EXISTS public.admin_free_trial_extensions;
DROP TABLE IF EXISTS public.admin_free_trial_reductions;
