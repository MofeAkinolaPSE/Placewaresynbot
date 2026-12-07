-- 7 Dec 2026 (client: "each branch must only see its own data - two standalone businesses").
--
-- Migration 150 put the books, customers, suppliers, stock, invoices and Sage tables in a branch; the CRM sales
-- side, dashboard alerts / briefings and some operations tables were missed, so an Abuja user saw Lagos's
-- 157 leads, 1,792 prospects, sales targets, weekly reports, pipeline value and alerts. Same treatment as 150:
-- every existing row is Lagos's (the only branch that has worked in ACE), new rows take the request's branch
-- (pw_entity_default(): background jobs -> the primary branch), and pw_apply_branch_security() - run by the
-- migration runner after every deploy - adds the grants and row-level security.
--
-- Not branched on purpose: people and logins, personal workspace items, chat / knowledge / AI memory, system
-- logs, and document line tables (they follow their parent document).
DO $$
DECLARE
    lagos uuid;
    t text;
    branch_tables text[] := ARRAY[
        -- CRM / sales
        'leads', 'placeware_leads', 'crm_prospects', 'opportunities', 'campaigns', 'crm_sales_targets',
        'crm_followups', 'crm_follow_up_reminders', 'crm_activities', 'crm_interaction_log', 'crm_weekly_reports',
        'crm_bulk_message_jobs', 'crm_pipeline_snapshot', 'customer_360', 'promotions', 'placeware_kpi_promotions',
        'revenue_goals', 'revenue_forecasts', 'revenue_scenarios',
        -- dashboards
        'placeware_alerts', 'placeware_executive_briefings',
        -- operations
        'placeware_shipments', 'placeware_procurement_shipments', 'placeware_procurement_shipment_events',
        'inventory_items', 'inventory_movements', 'inventory_requests', 'stock_levels', 'placeware_storage_zones',
        'placeware_temperature_logs', 'delivery_vehicle_temps'];
BEGIN
    SELECT id INTO lagos FROM fin_legal_entities WHERE is_primary ORDER BY created_at LIMIT 1;
    IF lagos IS NULL THEN
        RETURN;   -- no books yet: branches are set up with ACE Books (migration 150)
    END IF;
    FOREACH t IN ARRAY branch_tables LOOP
        IF to_regclass('public.' || quote_ident(t)) IS NULL THEN
            CONTINUE;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                        WHERE table_schema = 'public' AND table_name = t AND column_name = 'legal_entity_id') THEN
            EXECUTE format('ALTER TABLE public.%I ADD COLUMN legal_entity_id uuid DEFAULT %L', t, lagos);
        END IF;
        EXECUTE format('UPDATE public.%I SET legal_entity_id = %L WHERE legal_entity_id IS NULL', t, lagos);
        EXECUTE format('ALTER TABLE public.%I ALTER COLUMN legal_entity_id SET DEFAULT pw_entity_default()', t);
        EXECUTE format('ALTER TABLE public.%I ALTER COLUMN legal_entity_id SET NOT NULL', t);
        EXECUTE format('CREATE INDEX IF NOT EXISTS %I ON public.%I (legal_entity_id)', 'ix_' || left(t, 50) || '_entity', t);
    END LOOP;
END $$;

-- Unique per branch, not across the company (each branch has its own weekly report, briefing, targets, ...).
DO $$
BEGIN
    IF to_regclass('public.crm_weekly_reports') IS NOT NULL THEN
        ALTER TABLE crm_weekly_reports DROP CONSTRAINT IF EXISTS crm_weekly_reports_week_start_key;
        CREATE UNIQUE INDEX IF NOT EXISTS uq_crm_weekly_reports_entity_week ON crm_weekly_reports (legal_entity_id, week_start);
    END IF;
    IF to_regclass('public.placeware_executive_briefings') IS NOT NULL THEN
        ALTER TABLE placeware_executive_briefings DROP CONSTRAINT IF EXISTS placeware_executive_briefings_report_date_key;
        CREATE UNIQUE INDEX IF NOT EXISTS uq_exec_briefings_entity_date ON placeware_executive_briefings (legal_entity_id, report_date);
    END IF;
    IF to_regclass('public.crm_sales_targets') IS NOT NULL THEN
        ALTER TABLE crm_sales_targets DROP CONSTRAINT IF EXISTS crm_sales_targets_rep_id_period_key;
        CREATE UNIQUE INDEX IF NOT EXISTS uq_crm_sales_targets_entity_rep_period ON crm_sales_targets (legal_entity_id, rep_id, period);
    END IF;
    IF to_regclass('public.inventory_items') IS NOT NULL THEN
        ALTER TABLE inventory_items DROP CONSTRAINT IF EXISTS inventory_items_sku_key;
        CREATE UNIQUE INDEX IF NOT EXISTS uq_inventory_items_entity_sku ON inventory_items (legal_entity_id, sku);
    END IF;
    IF to_regclass('public.stock_levels') IS NOT NULL THEN
        ALTER TABLE stock_levels DROP CONSTRAINT IF EXISTS stock_levels_item_id_location_key;
        CREATE UNIQUE INDEX IF NOT EXISTS uq_stock_levels_entity_item_location ON stock_levels (legal_entity_id, item_id, location);
    END IF;
    IF to_regclass('public.placeware_shipments') IS NOT NULL THEN
        ALTER TABLE placeware_shipments DROP CONSTRAINT IF EXISTS placeware_shipments_shipment_ref_key;
        CREATE UNIQUE INDEX IF NOT EXISTS uq_placeware_shipments_entity_ref ON placeware_shipments (legal_entity_id, shipment_ref);
    END IF;
    IF to_regclass('public.placeware_procurement_shipments') IS NOT NULL THEN
        ALTER TABLE placeware_procurement_shipments DROP CONSTRAINT IF EXISTS placeware_procurement_shipments_shipment_ref_key;
        CREATE UNIQUE INDEX IF NOT EXISTS uq_procurement_shipments_entity_ref ON placeware_procurement_shipments (legal_entity_id, shipment_ref);
    END IF;
    IF to_regclass('public.crm_prospects') IS NOT NULL THEN
        DROP INDEX IF EXISTS idx_crm_prospects_place_id;
        CREATE UNIQUE INDEX IF NOT EXISTS uq_crm_prospects_entity_place ON crm_prospects (legal_entity_id, place_id) WHERE place_id IS NOT NULL;
    END IF;
END $$;
