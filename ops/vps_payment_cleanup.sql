-- VPS payment cleanup and audit script
--
-- Safety: take a pg_dump first. Review every result returned by the preview
-- queries. This script intentionally ends with ROLLBACK; replace it with
-- COMMIT only after inserting the exact, reviewed IDs into the two cleanup
-- temp tables below.

BEGIN;

-- 1. Preview Excel temporary lock-file records.
SELECT id, batch_id, original_filename, file_hash, created_at
FROM import_files
WHERE original_filename LIKE '~$%'
ORDER BY id;

-- 2. Convert REAL amounts without PostgreSQL's six-significant-digit REAL
-- -> NUMERIC conversion. The double-precision hop preserves the displayed
-- float value, after which the explicit two-decimal rounding is intentional.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'staged_payments'
          AND column_name = 'amount_paid'
          AND data_type <> 'numeric'
    ) THEN
        ALTER TABLE staged_payments
        ALTER COLUMN amount_paid TYPE NUMERIC(12,2)
        USING ROUND(amount_paid::double precision::numeric, 2);
    END IF;
END $$;

-- 3. Repair payments from their source staged row. This only updates rows
-- whose source identity matches exactly; it does not infer matches by amount.
SELECT p.id AS payment_id,
       p.amount_paid AS payment_amount,
       s.id AS staged_id,
       s.amount_paid AS staged_amount,
       p.source_file_hash,
       p.source_sheet,
       p.source_row,
       p.source_column
FROM payments p
JOIN import_files f ON f.file_hash = p.source_file_hash
JOIN staged_payments s
  ON s.file_id = f.id
 AND s.source_sheet = p.source_sheet
 AND s.source_row = p.source_row
 AND s.source_column = p.source_column
WHERE p.amount_paid IS DISTINCT FROM s.amount_paid
ORDER BY p.id;

UPDATE payments p
SET amount_paid = s.amount_paid
FROM import_files f
JOIN staged_payments s
  ON s.file_id = f.id
 AND s.source_sheet = p.source_sheet
 AND s.source_row = p.source_row
 AND s.source_column = p.source_column
WHERE f.file_hash = p.source_file_hash
  AND p.amount_paid IS DISTINCT FROM s.amount_paid;

-- 4. Preview possible business-key groups. Do not delete these groups merely
-- because they have count > 1: identical same-day payments can be legitimate.
SELECT payment_date, supplier_name, amount_paid, COUNT(*) AS occurrence_count,
       ARRAY_AGG(id ORDER BY id) AS staged_ids
FROM staged_payments
GROUP BY payment_date, supplier_name, amount_paid
HAVING COUNT(*) > 1
ORDER BY payment_date, supplier_name, amount_paid;

SELECT payment_date, supplier_name, amount_paid, COUNT(*) AS occurrence_count,
       ARRAY_AGG(id ORDER BY id) AS payment_ids
FROM payments
GROUP BY payment_date, supplier_name, amount_paid
HAVING COUNT(*) > 1
ORDER BY payment_date, supplier_name, amount_paid;

-- 5. Explicit deletion allow-list. Populate these only with IDs confirmed as
-- duplicates from source_file_hash/source coordinates and the previews above.
CREATE TEMP TABLE cleanup_staged_ids (id bigint PRIMARY KEY);
CREATE TEMP TABLE cleanup_payment_ids (id bigint PRIMARY KEY);
CREATE TEMP TABLE cleanup_lock_file_ids (id bigint PRIMARY KEY);

-- INSERT INTO cleanup_staged_ids (id) VALUES (...);
-- INSERT INTO cleanup_payment_ids (id) VALUES (...);
-- INSERT INTO cleanup_lock_file_ids (id) VALUES (...);

DELETE FROM payments
WHERE id IN (SELECT id FROM cleanup_payment_ids)
RETURNING id, payment_date, supplier_name, amount_paid, source_file_hash;

DELETE FROM staged_payments
WHERE id IN (SELECT id FROM cleanup_staged_ids)
RETURNING id, payment_date, supplier_name, amount_paid, file_id;

-- Only populate cleanup_lock_file_ids after reviewing the lock-file preview.
-- This removes payments first because payments has no FK to import_files.
DELETE FROM payments p
USING import_files f
WHERE f.id IN (SELECT id FROM cleanup_lock_file_ids)
  AND p.source_file_hash = f.file_hash
RETURNING p.id, p.source_file_hash;

DELETE FROM staged_payments s
WHERE s.file_id IN (SELECT id FROM cleanup_lock_file_ids)
RETURNING s.id, s.file_id;

DELETE FROM import_files
WHERE id IN (SELECT id FROM cleanup_lock_file_ids)
RETURNING id, original_filename, file_hash;

-- 6. Reinspect lock-file records and their dependent staged rows. Review the
-- result before choosing exact IDs for removal; payments have no FK to files.
SELECT f.id AS file_id,
       f.original_filename,
       f.file_hash,
       COUNT(s.id) AS staged_rows,
       COUNT(p.id) AS payment_rows
FROM import_files f
LEFT JOIN staged_payments s ON s.file_id = f.id
LEFT JOIN payments p ON p.source_file_hash = f.file_hash
WHERE f.original_filename LIKE '~$%'
GROUP BY f.id, f.original_filename, f.file_hash
ORDER BY f.id;

-- Review all output, then change this to COMMIT to apply the reviewed allow-list.
ROLLBACK;
