ALTER TABLE pharmacy_returns ADD COLUMN IF NOT EXISTS rejection_reason TEXT;
ALTER TABLE pharmacy_returns ADD COLUMN IF NOT EXISTS refund_amount REAL DEFAULT 0;
