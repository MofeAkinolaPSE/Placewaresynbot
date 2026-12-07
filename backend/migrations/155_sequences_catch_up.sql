-- 7 Dec 2026 ("Bring ACE up to date" for Abuja: 500 Internal Server Error).
--
-- The live database had 22 id sequences behind their tables' highest id (customers 2630 vs 2635,
-- fin_sage_gl_lines 1 vs 411958, fin_audit_events 194 vs 16941, ...) - rows had been copied in with their
-- ids without moving the sequences on. Every insert into such a table works until the sequence reaches an id
-- already taken, then fails with a duplicate-key error: the Abuja roll-forward failed creating its first
-- customer, and any Sage history load would fail at once.
--
-- Move every sequence that owns a column in the public schema up to that column's highest value. Never lowers
-- a sequence; safe to run again (it runs on every deploy).
DO $$
DECLARE
    r record;
    mx bigint;
BEGIN
    FOR r IN
        SELECT c.table_name, c.column_name,
               pg_get_serial_sequence(format('public.%I', c.table_name), c.column_name) AS seq
          FROM information_schema.columns c
          JOIN information_schema.tables t ON t.table_schema = c.table_schema AND t.table_name = c.table_name
         WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE'
           AND pg_get_serial_sequence(format('public.%I', c.table_name), c.column_name) IS NOT NULL
    LOOP
        EXECUTE format('SELECT max(%I)::bigint FROM public.%I', r.column_name, r.table_name) INTO mx;
        IF mx IS NOT NULL THEN
            EXECUTE format(
                'SELECT setval(%L, %s, true) WHERE (SELECT CASE WHEN is_called THEN last_value ELSE last_value - 1 END FROM %s) < %s',
                r.seq, mx, r.seq, mx);
        END IF;
    END LOOP;
END $$;
