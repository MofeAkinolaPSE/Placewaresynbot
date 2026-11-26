-- 25 Nov 2026 (client: "when they maintain a product it is not showing on invoicing").
--
-- v_inventory - the stock view behind Frontdesk's item search, the Inventory page, the reorder plan and the
-- dashboards - took each item's description, price, reorder level, active flag and expiry from the frozen Sage
-- item snapshot; only the quantity came from ACE Books. So whatever finance changed in Maintain (a new price,
-- a corrected description, "make inactive", a new lot added for an incoming batch) never reached those screens,
-- and items created in ACE (23 on dev) were missing from them altogether.
--
-- Now, once the books are live, the item list IS ACE Books' item list (fin_products, which Maintain edits):
-- every ACE item appears, with its Maintain description / price / reorder level / class / unit / status /
-- lot expiry; the Sage snapshot only fills what ACE does not keep (cost price, VAT category, company id).
-- Sage items that never came into ACE still show as before. Before the books are live nothing changes.
-- Same columns, same types, so every view and query built on v_inventory keeps working.
CREATE OR REPLACE VIEW v_inventory WITH (security_invoker = true) AS
 WITH latest_items AS (
         SELECT DISTINCT ON (s.item_id, COALESCE(s.company_id, 'default'::text)) s.item_id AS sku,
            s.item_name AS name, s.category, s.unit, s.cost_price, s.selling_price, s.vat_category, s.reorder_level,
            s.is_active, s.expiry_date, s.batch_number, s.company_id
           FROM sage_items_snapshot s
          ORDER BY s.item_id, COALESCE(s.company_id, 'default'::text), s.imported_at DESC
        ), books_live AS (
         SELECT (EXISTS ( SELECT 1 FROM fin_journals
                  WHERE fin_journals.journal_type = 'OPENING'::text AND fin_journals.status = 'POSTED'::text)) AS live
        ), sage_one AS (
         -- one Sage row per item, for the details ACE Books does not keep
         SELECT DISTINCT ON (li.sku) li.* FROM latest_items li ORDER BY li.sku, li.company_id NULLS FIRST
        ), book_items AS (
         SELECT p.sku, p.name, p.legacy_class, p.uom, p.standard_price, p.reorder_level, p.status, p.lot_expiry
           FROM fin_products p
          WHERE p.product_type = 'INVENTORY'::text
        ), items AS (
         -- books live: ACE Books' items, as maintained
         SELECT bi.sku, bi.name, COALESCE(NULLIF(bi.legacy_class, ''), so.category) AS category,
            COALESCE(NULLIF(bi.uom, ''), so.unit) AS unit, so.cost_price,
            COALESCE(bi.standard_price, so.selling_price) AS selling_price, so.vat_category,
            COALESCE(bi.reorder_level, so.reorder_level) AS reorder_level,
            (bi.status = 'ACTIVE'::text) AS is_active, COALESCE(bi.lot_expiry, so.expiry_date) AS expiry_date,
            so.batch_number, so.company_id
           FROM book_items bi
             CROSS JOIN books_live bl
             LEFT JOIN sage_one so ON so.sku = bi.sku
          WHERE bl.live
        UNION ALL
         -- before the books are live, and Sage items that never came into ACE: the Sage snapshot, as before
         SELECT li.sku, li.name, li.category, li.unit, li.cost_price, li.selling_price, li.vat_category, li.reorder_level,
            li.is_active, li.expiry_date, li.batch_number, li.company_id
           FROM latest_items li
             CROSS JOIN books_live bl
          WHERE NOT bl.live OR NOT (EXISTS ( SELECT 1 FROM book_items bi WHERE bi.sku = li.sku))
        ), books AS (
         SELECT p.sku,
            COALESCE(sum(l.qty_remaining), (0)::numeric) AS qty,
            ( SELECT b.batch_number FROM fin_cost_layers l2 JOIN fin_batches b ON b.id = l2.batch_id
                  WHERE l2.sku = p.sku AND l2.qty_remaining > (0)::numeric ORDER BY b.expiry_date LIMIT 1) AS next_batch,
            ( SELECT min(b.expiry_date) AS min FROM fin_cost_layers l2 JOIN fin_batches b ON b.id = l2.batch_id
                  WHERE l2.sku = p.sku AND l2.qty_remaining > (0)::numeric) AS next_expiry
           FROM fin_products p
             LEFT JOIN fin_cost_layers l ON l.legal_entity_id = p.legal_entity_id AND l.sku = p.sku
          GROUP BY p.sku
        ), latest_inv_batch AS (
         SELECT sage_inventory_snapshot.batch_id FROM sage_inventory_snapshot
          ORDER BY sage_inventory_snapshot.imported_at DESC LIMIT 1
        ), stock_agg AS (
         SELECT d.sku, sum(d.quantity) AS baseline_qty, max(d.imported_at) AS baseline_ts
           FROM ( SELECT DISTINCT ON (s.sku, COALESCE(s.warehouse_id, ''::text), COALESCE(s.batch_number, ''::text)) s.sku,
                    s.quantity, s.imported_at
                   FROM sage_inventory_snapshot s JOIN latest_inv_batch lb ON s.batch_id = lb.batch_id
                  ORDER BY s.sku, COALESCE(s.warehouse_id, ''::text), COALESCE(s.batch_number, ''::text), s.imported_at DESC) d
          GROUP BY d.sku
        ), event_deltas AS (
         SELECT e.sku, sum(e.quantity_change) AS delta_qty, count(*) AS event_count
           FROM placeware_inventory_events e
             LEFT JOIN stock_agg sa_1 ON sa_1.sku = e.sku
          WHERE e.created_at > COALESCE(sa_1.baseline_ts, '-infinity'::timestamp with time zone)
          GROUP BY e.sku
        )
 SELECT li.sku,
    li.name,
    li.category,
    li.unit,
    li.cost_price,
    li.selling_price,
    li.vat_category,
    li.reorder_level,
    li.is_active,
        CASE
            WHEN bl.live AND bk.sku IS NOT NULL THEN COALESCE(bk.next_expiry, li.expiry_date)
            ELSE li.expiry_date
        END AS expiry_date,
        CASE
            WHEN bl.live AND bk.sku IS NOT NULL THEN COALESCE(bk.next_batch, li.batch_number)
            ELSE li.batch_number
        END AS batch_number,
    li.company_id,
        CASE
            WHEN bl.live AND bk.sku IS NOT NULL THEN bk.qty
            ELSE COALESCE(sa.baseline_qty, 0.0) + COALESCE(ed.delta_qty, 0.0)
        END AS current_stock,
    sa.sku IS NOT NULL AS has_sage_qty,
    COALESCE(ed.event_count, (0)::bigint) AS events_since_baseline,
        CASE
            WHEN bl.live AND bk.sku IS NOT NULL THEN 'ACE Books'::text
            ELSE 'Sage baseline + events'::text
        END AS stock_source
   FROM items li
     CROSS JOIN books_live bl
     LEFT JOIN books bk ON bk.sku = li.sku
     LEFT JOIN stock_agg sa ON sa.sku = li.sku
     LEFT JOIN event_deltas ed ON ed.sku = li.sku;
