-- Browser roles reach PostgREST with the public key; the backend uses
-- service_role, which bypasses RLS. Only the pricing revision anchor that the
-- pricing page subscribes to stays readable by browser roles.
ALTER TABLE IF EXISTS public.transformations ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.message_store ENABLE ROW LEVEL SECURITY;

REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM PUBLIC, anon, authenticated;
REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC, anon, authenticated;
GRANT SELECT ON TABLE public.pricing_catalog_state TO anon, authenticated;

-- Tables created later must not inherit browser access from the default ACLs.
DO $browser_role_defaults$
DECLARE
    owner_role text;
BEGIN
    FOREACH owner_role IN ARRAY ARRAY['postgres', 'supabase_admin'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = owner_role) THEN
            EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public '
                'REVOKE ALL ON TABLES FROM anon, authenticated', owner_role);
            EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public '
                'REVOKE ALL ON SEQUENCES FROM anon, authenticated', owner_role);
        END IF;
    END LOOP;
END
$browser_role_defaults$;
