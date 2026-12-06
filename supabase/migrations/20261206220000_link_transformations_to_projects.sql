-- transformations.project_id was a uuid with no foreign key, so deleting a project left
-- its transformations behind. Give it the type of Projects."projectId" and cascade deletes.
-- Stop rather than delete anything if a row points at a missing project.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM public.transformations t
        WHERE NOT EXISTS (
            SELECT 1 FROM public."Projects" p WHERE p."projectId" = t.project_id::text
        )
    ) THEN
        RAISE EXCEPTION 'transformations has rows for missing projects; resolve them first';
    END IF;
END $$;

ALTER TABLE public.transformations
    ALTER COLUMN project_id TYPE text USING project_id::text;

ALTER TABLE public.transformations
    ADD CONSTRAINT transformations_project_id_fkey
    FOREIGN KEY (project_id) REFERENCES public."Projects" ("projectId") ON DELETE CASCADE;
