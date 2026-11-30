-- 30 Nov 2026 (client): "Invoices already approved and posted still sit in the inbox as waiting for approval - it
-- looks like a backlog that was never done." And: clicking one only opened the Invoice register, not the invoice.
--
-- A notification now knows what it is about (subject_type / subject_id). Once that thing is dealt with - the invoice
-- approved, rejected or voided, the task completed, the request answered, the recall closed - the notification is
-- marked resolved (and read) for everyone it went to, whoever dealt with it and wherever; it stops counting in the
-- bell and "Action required" and shows as Done. Its link opens the record's own panel (?open=<type>:<id>).
ALTER TABLE staff_notifications ADD COLUMN IF NOT EXISTS subject_type text;
ALTER TABLE staff_notifications ADD COLUMN IF NOT EXISTS subject_id text;
ALTER TABLE staff_notifications ADD COLUMN IF NOT EXISTS resolved_at timestamptz;
CREATE INDEX IF NOT EXISTS ix_staff_notifications_subject ON staff_notifications (subject_type, subject_id) WHERE resolved_at IS NULL;

-- Existing "Invoice N ... is waiting for your approval": find the Frontdesk invoice by its number (titles may
-- start with the branch, "Lagos: Invoice 53605 for ...") and point the link at the invoice itself.
WITH m AS (
    SELECT n.id, f.id::text AS fid, n.link_id,
           ROW_NUMBER() OVER (PARTITION BY n.id ORDER BY (f.status = 'cancelled'), f.created_at DESC) AS rk
      FROM staff_notifications n
      JOIN frontdesk_invoices f ON f.invoice_number = substring(n.title from 'Invoice ([0-9]+) ')
     WHERE n.kind = 'finance_approval' AND n.subject_id IS NULL
)
UPDATE staff_notifications n
   SET subject_type = 'frontdesk_invoice', subject_id = m.fid,
       link_id = '/finance/books/sales?tab=register&open=frontdesk:' || m.fid
                 || COALESCE('&' || substring(m.link_id from '(branch=[^&]+)'), '')
  FROM m
 WHERE m.id = n.id AND m.rk = 1;

-- Tasks and requests already carry their record in link_type / link_id.
UPDATE staff_notifications SET subject_type = link_type, subject_id = link_id
 WHERE subject_id IS NULL AND link_type IN ('task', 'request') AND link_id IS NOT NULL;

-- What is already dealt with stops asking for attention now (the app keeps this up to date from here on).
UPDATE staff_notifications n SET resolved_at = now(), read_at = COALESCE(n.read_at, now())
 WHERE n.resolved_at IS NULL AND (
       (n.subject_type = 'frontdesk_invoice' AND NOT EXISTS (
            SELECT 1 FROM frontdesk_invoices f WHERE f.id::text = n.subject_id
               AND f.status IN ('draft', 'qc_pending', 'qc_passed', 'qc_failed', 'finance_pending')))
    OR (n.subject_type = 'task' AND n.kind IN ('assigned', 'reminder', 'escalation') AND EXISTS (
            SELECT 1 FROM placeware_tasks t WHERE t.id::text = n.subject_id AND t.status IN ('completed', 'cancelled')))
    OR (n.subject_type = 'request' AND n.kind IN ('request', 'escalation') AND EXISTS (
            SELECT 1 FROM staff_requests r WHERE r.id::text = n.subject_id AND r.status IN ('responded', 'closed', 'declined'))));
