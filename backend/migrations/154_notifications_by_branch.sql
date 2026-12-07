-- 7 Dec 2026 (client: "in Abuja my workspace still shows Lagos invoices").
--
-- staff_notifications had no branch: the inbox, bell and My Day showed a person every notification they were
-- sent, so an admin working in Abuja saw "Lagos: Invoice ... is waiting for your approval". Branch business
-- (Frontdesk invoices, recalls) now records its branch here and is shown only while that branch is selected;
-- personal items (tasks, requests, messages, mentions, HR, reminders) have no branch and show in every branch.
--
-- Deliberately NOT named legal_entity_id: pw_apply_branch_security() puts strict row-level security on every
-- table with that column, which would hide the personal (branch-less) notifications everywhere.

ALTER TABLE staff_notifications ADD COLUMN IF NOT EXISTS branch_id uuid;

CREATE INDEX IF NOT EXISTS idx_staff_notifications_user_branch ON staff_notifications (user_id, branch_id);

-- Existing notifications: the branch is in the link ("...?branch=PNL-ABJ") or the title prefix ("Abuja: ...").
UPDATE staff_notifications n SET branch_id = e.id
  FROM fin_legal_entities e
 WHERE n.branch_id IS NULL
   AND n.link_type = 'path'
   AND n.link_id ~ ('[?&]branch=' || e.code || '($|&)');

UPDATE staff_notifications n SET branch_id = e.id
  FROM fin_legal_entities e
 WHERE n.branch_id IS NULL
   AND e.branch_name IS NOT NULL
   AND n.title LIKE e.branch_name || ': %';

-- Recalls raised before this change: the recall's own branch.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'fin_recalls' AND column_name = 'legal_entity_id') THEN
        UPDATE staff_notifications n SET branch_id = r.legal_entity_id
          FROM fin_recalls r
         WHERE n.branch_id IS NULL AND n.subject_type = 'recall' AND n.subject_id = r.id::text;
    END IF;
END $$;
