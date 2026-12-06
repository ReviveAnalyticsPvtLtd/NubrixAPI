-- Project metadata, KPIs and insights live in storage files; these columns were never
-- written or read and hold only their defaults on production (checked 2026-12-06).
-- Stop rather than drop anything that has since been filled in.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'Projects' AND column_name = 'metadata'
    ) AND EXISTS (
        SELECT 1 FROM public."Projects"
        WHERE metadata IS DISTINCT FROM '{}'::jsonb
           OR kpis IS DISTINCT FROM '[]'::jsonb
           OR insights IS DISTINCT FROM '[]'::jsonb
    ) THEN
        RAISE EXCEPTION 'Projects metadata, kpis or insights hold data; review before dropping';
    END IF;
END $$;

ALTER TABLE IF EXISTS public."Projects"
    DROP COLUMN IF EXISTS metadata,
    DROP COLUMN IF EXISTS kpis,
    DROP COLUMN IF EXISTS insights;
