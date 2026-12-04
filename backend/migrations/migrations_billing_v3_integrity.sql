-- ====================================================================
-- Billing & Financial Management v3: Integrity, Exact Decimals,
-- Credit Notes, Invoice Versioning, Unified Ledger & Maker-Checker
-- Safe, additive, non-destructive migration.
-- ====================================================================

-- 1. Convert monetary columns to unconstrained NUMERIC so exact decimal
--    values entered by users are preserved without scale-2 rounding.
ALTER TABLE invoices
    ALTER COLUMN subtotal TYPE NUMERIC USING subtotal::numeric,
    ALTER COLUMN tax TYPE NUMERIC USING tax::numeric,
    ALTER COLUMN discount TYPE NUMERIC USING discount::numeric,
    ALTER COLUMN total_amount TYPE NUMERIC USING total_amount::numeric,
    ALTER COLUMN paid_amount TYPE NUMERIC USING paid_amount::numeric,
    ALTER COLUMN due_amount TYPE NUMERIC USING due_amount::numeric,
    ALTER COLUMN advance_amount TYPE NUMERIC USING advance_amount::numeric,
    ALTER COLUMN refunded_amount TYPE NUMERIC USING refunded_amount::numeric;

ALTER TABLE invoices
    ADD COLUMN IF NOT EXISTS credited_amount NUMERIC NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS is_cancelled BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS cancelled_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS cancelled_by TEXT,
    ADD COLUMN IF NOT EXISTS cancellation_reason TEXT,
    ADD COLUMN IF NOT EXISTS version INTEGER NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS hospital_id INTEGER NOT NULL DEFAULT 1;

ALTER TABLE invoice_payments
    ALTER COLUMN amount TYPE NUMERIC USING amount::numeric;

ALTER TABLE invoice_payments
    ADD COLUMN IF NOT EXISTS hospital_id INTEGER NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS idempotency_key TEXT,
    ADD COLUMN IF NOT EXISTS created_by TEXT,
    ADD COLUMN IF NOT EXISTS reversed_payment_id INTEGER,
    ADD COLUMN IF NOT EXISTS is_reversal BOOLEAN NOT NULL DEFAULT FALSE;

CREATE UNIQUE INDEX IF NOT EXISTS idx_invoice_payments_idempotency
    ON invoice_payments(hospital_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

ALTER TABLE cashier_sessions
    ALTER COLUMN opening_float TYPE NUMERIC USING opening_float::numeric,
    ALTER COLUMN cash_received TYPE NUMERIC USING cash_received::numeric,
    ALTER COLUMN cash_refunded TYPE NUMERIC USING cash_refunded::numeric,
    ALTER COLUMN cash_handover TYPE NUMERIC USING cash_handover::numeric,
    ALTER COLUMN cash_movements TYPE NUMERIC USING cash_movements::numeric,
    ALTER COLUMN cash_doctor_payouts TYPE NUMERIC USING cash_doctor_payouts::numeric,
    ALTER COLUMN expected_cash TYPE NUMERIC USING expected_cash::numeric,
    ALTER COLUMN counted_cash TYPE NUMERIC USING counted_cash::numeric,
    ALTER COLUMN variance TYPE NUMERIC USING variance::numeric;

ALTER TABLE cashier_sessions
    ADD COLUMN IF NOT EXISTS hospital_id INTEGER NOT NULL DEFAULT 1;

ALTER TABLE cashier_drawer_movements
    ALTER COLUMN amount TYPE NUMERIC USING amount::numeric;

ALTER TABLE financial_receipts
    ALTER COLUMN total_amount TYPE NUMERIC USING total_amount::numeric;

ALTER TABLE financial_receipts
    ADD COLUMN IF NOT EXISTS hospital_id INTEGER NOT NULL DEFAULT 1;

ALTER TABLE receipt_payment_lines
    ALTER COLUMN amount TYPE NUMERIC USING amount::numeric;

ALTER TABLE receipt_invoice_allocations
    ALTER COLUMN allocated_amount TYPE NUMERIC USING allocated_amount::numeric;

ALTER TABLE patient_advances
    ALTER COLUMN amount TYPE NUMERIC USING amount::numeric,
    ALTER COLUMN allocated_amount TYPE NUMERIC USING allocated_amount::numeric,
    ALTER COLUMN refunded_amount TYPE NUMERIC USING refunded_amount::numeric,
    ALTER COLUMN reserved_refund_amount TYPE NUMERIC USING reserved_refund_amount::numeric;

ALTER TABLE patient_advances
    ADD COLUMN IF NOT EXISTS hospital_id INTEGER NOT NULL DEFAULT 1;

ALTER TABLE advance_allocations
    ALTER COLUMN amount TYPE NUMERIC USING amount::numeric;

ALTER TABLE refund_requests
    ALTER COLUMN amount TYPE NUMERIC USING amount::numeric;

ALTER TABLE refund_requests
    ADD COLUMN IF NOT EXISTS hospital_id INTEGER NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS original_payment_id INTEGER REFERENCES invoice_payments(id) ON DELETE RESTRICT,
    ADD COLUMN IF NOT EXISTS refund_type TEXT NOT NULL DEFAULT 'advance',
    ADD COLUMN IF NOT EXISTS is_reversed BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS reversed_by TEXT,
    ADD COLUMN IF NOT EXISTS reversed_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS reversal_reason TEXT,
    ADD COLUMN IF NOT EXISTS idempotency_key TEXT;

CREATE UNIQUE INDEX IF NOT EXISTS idx_refund_requests_idempotency
    ON refund_requests(hospital_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

ALTER TABLE doctor_statements
    ALTER COLUMN fees_earned TYPE NUMERIC USING fees_earned::numeric,
    ALTER COLUMN adjustments TYPE NUMERIC USING adjustments::numeric,
    ALTER COLUMN net_payable TYPE NUMERIC USING net_payable::numeric,
    ALTER COLUMN paid_amount TYPE NUMERIC USING paid_amount::numeric,
    ALTER COLUMN remaining_payable TYPE NUMERIC USING remaining_payable::numeric;

ALTER TABLE doctor_statement_lines
    ALTER COLUMN bill_amount TYPE NUMERIC USING bill_amount::numeric,
    ALTER COLUMN earning_amount TYPE NUMERIC USING earning_amount::numeric;

-- 2. Invoice Version History (complete audit & version tracking)
CREATE TABLE IF NOT EXISTS invoice_versions (
    id SERIAL PRIMARY KEY,
    hospital_id INTEGER NOT NULL DEFAULT 1,
    invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE RESTRICT,
    version INTEGER NOT NULL,
    action TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    reason TEXT,
    changed_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_invoice_versions_invoice ON invoice_versions(invoice_id, version);
CREATE INDEX IF NOT EXISTS idx_invoice_versions_hospital ON invoice_versions(hospital_id);

-- 3. Credit Notes & History
CREATE TABLE IF NOT EXISTS credit_notes (
    id SERIAL PRIMARY KEY,
    hospital_id INTEGER NOT NULL DEFAULT 1,
    credit_note_no TEXT UNIQUE NOT NULL,
    invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE RESTRICT,
    patient_id TEXT REFERENCES patients(patient_id) ON DELETE RESTRICT,
    subtotal NUMERIC NOT NULL DEFAULT 0,
    gst_rate NUMERIC NOT NULL DEFAULT 0,
    cgst_amount NUMERIC NOT NULL DEFAULT 0,
    sgst_amount NUMERIC NOT NULL DEFAULT 0,
    igst_amount NUMERIC NOT NULL DEFAULT 0,
    gst_amount NUMERIC NOT NULL DEFAULT 0,
    total_amount NUMERIC NOT NULL CHECK (total_amount > 0),
    reason TEXT NOT NULL,
    notes TEXT,
    status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'pending_approval', 'approved', 'issued', 'cancelled')),
    created_by TEXT NOT NULL,
    approved_by TEXT,
    approved_at TIMESTAMPTZ,
    issued_by TEXT,
    issued_at TIMESTAMPTZ,
    cancelled_by TEXT,
    cancelled_at TIMESTAMPTZ,
    cancellation_reason TEXT,
    idempotency_key TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_credit_notes_invoice ON credit_notes(invoice_id);
CREATE INDEX IF NOT EXISTS idx_credit_notes_hospital ON credit_notes(hospital_id, status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_credit_notes_idempotency
    ON credit_notes(hospital_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS credit_note_history (
    id SERIAL PRIMARY KEY,
    credit_note_id INTEGER NOT NULL REFERENCES credit_notes(id) ON DELETE RESTRICT,
    from_status TEXT,
    to_status TEXT NOT NULL,
    reason TEXT,
    actor TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_credit_note_history_cn ON credit_note_history(credit_note_id);

-- 4. Unified Double-Entry Financial Ledger (immutable posted entries)
CREATE TABLE IF NOT EXISTS financial_ledger (
    id SERIAL PRIMARY KEY,
    hospital_id INTEGER NOT NULL DEFAULT 1,
    entry_no TEXT UNIQUE NOT NULL,
    entry_type TEXT NOT NULL,
    account_code TEXT NOT NULL,
    debit_amount NUMERIC NOT NULL DEFAULT 0 CHECK (debit_amount >= 0),
    credit_amount NUMERIC NOT NULL DEFAULT 0 CHECK (credit_amount >= 0),
    reference_type TEXT NOT NULL,
    reference_id INTEGER NOT NULL,
    invoice_id INTEGER REFERENCES invoices(id) ON DELETE RESTRICT,
    patient_id TEXT,
    payment_mode TEXT,
    transaction_ref TEXT,
    description TEXT,
    created_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_financial_ledger_hospital ON financial_ledger(hospital_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_financial_ledger_invoice ON financial_ledger(invoice_id);
CREATE INDEX IF NOT EXISTS idx_financial_ledger_ref ON financial_ledger(reference_type, reference_id);

-- 5. Configurable Maker-Checker & Approval Limits
CREATE TABLE IF NOT EXISTS financial_approval_config (
    id SERIAL PRIMARY KEY,
    hospital_id INTEGER NOT NULL DEFAULT 1,
    operation_type TEXT NOT NULL,
    auto_approve_limit NUMERIC NOT NULL DEFAULT 0,
    maker_checker_required BOOLEAN NOT NULL DEFAULT TRUE,
    updated_by TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(hospital_id, operation_type)
);

INSERT INTO financial_approval_config (hospital_id, operation_type, auto_approve_limit, maker_checker_required, updated_by)
VALUES
    (1, 'refund', 0, TRUE, 'system'),
    (1, 'credit_note', 0, TRUE, 'system'),
    (1, 'invoice_cancel', 0, TRUE, 'system'),
    (1, 'invoice_correct', 0, TRUE, 'system')
ON CONFLICT (hospital_id, operation_type) DO NOTHING;
