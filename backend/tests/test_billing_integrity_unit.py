"""Comprehensive unit & integration tests for Billing & Financial Management."""
import sqlite3
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import billing_integrity as bi
import legacy_sql
import security


class _CompatCursor:
    def __init__(self, cur):
        self._cur = cur

    def execute(self, sql, params=()):
        cleaned = (
            sql.replace("FOR UPDATE OF pi", "")
            .replace("FOR UPDATE", "")
            .replace("CURRENT_TIMESTAMP", "CURRENT_TIMESTAMP")
        )
        # SQLite supports RETURNING id in >=3.35; cast Decimal params to str if needed
        conv = tuple(str(p) if isinstance(p, Decimal) else p for p in params)
        return self._cur.execute(cleaned, conv)

    def fetchone(self):
        row = self._cur.fetchone()
        return dict(row) if row is not None else None

    def fetchall(self):
        return [dict(r) for r in self._cur.fetchall()]

    @property
    def lastrowid(self):
        return self._cur.lastrowid

    @property
    def rowcount(self):
        return self._cur.rowcount


class _CompatConn:
    def __init__(self, raw):
        self._raw = raw

    def cursor(self):
        return _CompatCursor(self._raw.cursor())

    def commit(self):
        self._raw.commit()

    def rollback(self):
        self._raw.rollback()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type:
            self._raw.rollback()
        else:
            self._raw.commit()


def _setup_billing_db():
    raw = sqlite3.connect(":memory:")
    raw.row_factory = sqlite3.Row
    raw.executescript(
        """
        CREATE TABLE patients (
            patient_id TEXT PRIMARY KEY,
            name TEXT,
            last_name TEXT
        );
        CREATE TABLE diagnostics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            invoice_no TEXT,
            paid_amount TEXT,
            due_amount TEXT,
            status TEXT,
            payment_mode TEXT
        );
        CREATE TABLE invoices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            hospital_id INTEGER NOT NULL DEFAULT 1,
            invoice_no TEXT UNIQUE NOT NULL,
            patient_id TEXT,
            module TEXT NOT NULL,
            doctor_name TEXT,
            clinic_name TEXT,
            referral_source TEXT,
            subtotal TEXT DEFAULT '0',
            tax TEXT DEFAULT '0',
            discount TEXT DEFAULT '0',
            total_amount TEXT NOT NULL,
            paid_amount TEXT DEFAULT '0',
            due_amount TEXT DEFAULT '0',
            advance_amount TEXT DEFAULT '0',
            refunded_amount TEXT DEFAULT '0',
            credited_amount TEXT DEFAULT '0',
            payment_status TEXT DEFAULT 'due',
            is_cancelled INTEGER DEFAULT 0,
            cancelled_at TIMESTAMP,
            cancelled_by TEXT,
            cancellation_reason TEXT,
            version INTEGER DEFAULT 1,
            created_by TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE invoice_versions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            hospital_id INTEGER NOT NULL DEFAULT 1,
            invoice_id INTEGER NOT NULL,
            version INTEGER NOT NULL,
            action TEXT NOT NULL,
            snapshot_json TEXT NOT NULL,
            reason TEXT,
            changed_by TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE invoice_payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            hospital_id INTEGER NOT NULL DEFAULT 1,
            invoice_id INTEGER NOT NULL,
            amount TEXT NOT NULL,
            payment_mode TEXT,
            gateway_ref TEXT,
            converted_from_mode TEXT,
            converted_to_mode TEXT,
            idempotency_key TEXT,
            created_by TEXT,
            reversed_payment_id INTEGER,
            is_reversal INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE receipt_invoice_allocations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            receipt_id INTEGER,
            invoice_id INTEGER NOT NULL,
            allocated_amount TEXT NOT NULL
        );
        CREATE TABLE advance_allocations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            advance_id INTEGER,
            invoice_id INTEGER NOT NULL,
            amount TEXT NOT NULL
        );
        CREATE TABLE financial_receipts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            hospital_id INTEGER NOT NULL DEFAULT 1,
            receipt_no TEXT UNIQUE NOT NULL,
            receipt_type TEXT NOT NULL,
            patient_id TEXT NOT NULL,
            admission_id INTEGER,
            total_amount TEXT NOT NULL,
            cashier_session_id INTEGER,
            notes TEXT,
            created_by TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE receipt_payment_lines (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            receipt_id INTEGER NOT NULL,
            payment_mode TEXT NOT NULL,
            amount TEXT NOT NULL,
            transaction_ref TEXT
        );
        CREATE TABLE cashier_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            hospital_id INTEGER NOT NULL DEFAULT 1,
            session_code TEXT UNIQUE NOT NULL,
            cashier_username TEXT NOT NULL,
            cashier_name TEXT NOT NULL,
            counter_name TEXT DEFAULT 'Main Billing Counter',
            opening_float TEXT DEFAULT '0',
            status TEXT DEFAULT 'open',
            opened_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            cash_received TEXT DEFAULT '0',
            cash_refunded TEXT DEFAULT '0',
            cash_handover TEXT DEFAULT '0',
            cash_movements TEXT DEFAULT '0',
            cash_doctor_payouts TEXT DEFAULT '0',
            expected_cash TEXT DEFAULT '0',
            counted_cash TEXT,
            variance TEXT DEFAULT '0',
            notes TEXT,
            closed_by TEXT
        );
        CREATE TABLE refund_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            hospital_id INTEGER NOT NULL DEFAULT 1,
            refund_no TEXT UNIQUE NOT NULL,
            patient_id TEXT,
            admission_id INTEGER,
            advance_id INTEGER,
            invoice_id INTEGER,
            original_payment_id INTEGER,
            original_receipt_id INTEGER,
            refund_type TEXT DEFAULT 'invoice_payment',
            amount TEXT NOT NULL,
            reason TEXT NOT NULL,
            refund_method TEXT NOT NULL,
            notes TEXT,
            status TEXT DEFAULT 'awaiting_approval',
            requested_by TEXT NOT NULL,
            approved_by TEXT,
            approved_at TIMESTAMP,
            rejected_by TEXT,
            rejected_at TIMESTAMP,
            rejection_reason TEXT,
            paid_by TEXT,
            paid_at TIMESTAMP,
            payment_ref TEXT,
            voucher_receipt_id INTEGER,
            cashier_session_id INTEGER,
            is_reversed INTEGER DEFAULT 0,
            reversed_by TEXT,
            reversed_at TIMESTAMP,
            reversal_reason TEXT,
            idempotency_key TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE credit_notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            hospital_id INTEGER NOT NULL DEFAULT 1,
            credit_note_no TEXT UNIQUE NOT NULL,
            invoice_id INTEGER NOT NULL,
            patient_id TEXT,
            subtotal TEXT DEFAULT '0',
            gst_rate TEXT DEFAULT '0',
            cgst_amount TEXT DEFAULT '0',
            sgst_amount TEXT DEFAULT '0',
            igst_amount TEXT DEFAULT '0',
            gst_amount TEXT DEFAULT '0',
            total_amount TEXT NOT NULL,
            reason TEXT NOT NULL,
            notes TEXT,
            status TEXT DEFAULT 'draft',
            created_by TEXT NOT NULL,
            approved_by TEXT,
            approved_at TIMESTAMP,
            issued_by TEXT,
            issued_at TIMESTAMP,
            cancelled_by TEXT,
            cancelled_at TIMESTAMP,
            cancellation_reason TEXT,
            idempotency_key TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE credit_note_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            credit_note_id INTEGER NOT NULL,
            from_status TEXT,
            to_status TEXT NOT NULL,
            reason TEXT,
            actor TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE financial_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            hospital_id INTEGER NOT NULL DEFAULT 1,
            entry_no TEXT UNIQUE NOT NULL,
            entry_type TEXT NOT NULL,
            account_code TEXT NOT NULL,
            debit_amount TEXT DEFAULT '0',
            credit_amount TEXT DEFAULT '0',
            reference_type TEXT NOT NULL,
            reference_id INTEGER NOT NULL,
            invoice_id INTEGER,
            patient_id TEXT,
            payment_mode TEXT,
            transaction_ref TEXT,
            description TEXT,
            created_by TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE financial_approval_config (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            hospital_id INTEGER NOT NULL DEFAULT 1,
            operation_type TEXT NOT NULL,
            auto_approve_limit TEXT DEFAULT '0',
            maker_checker_required INTEGER DEFAULT 1
        );
        """
    )
    raw.execute("INSERT INTO patients (patient_id, name, last_name) VALUES ('PAT-1', 'Riya', 'Sen')")
    raw.execute("INSERT INTO financial_approval_config (hospital_id, operation_type, auto_approve_limit, maker_checker_required) VALUES (1, 'refund', '0', 1)")
    raw.execute("INSERT INTO financial_approval_config (hospital_id, operation_type, auto_approve_limit, maker_checker_required) VALUES (1, 'credit_note', '0', 1)")
    raw.commit()
    return raw


class TestBillingIntegrity(unittest.TestCase):
    def test_exact_decimal_preservation_no_rounding(self):
        raw = _setup_billing_db()
        user = {"username": "cashier1"}
        with patch.object(legacy_sql, "get_connection", lambda db: _CompatConn(raw)):
            created = bi.create_invoice_and_payment_atomic(
                None, 1,
                {"invoice_no": "INV-DEC-1", "patient_id": "PAT-1", "module": "OP", "total_amount": "123.456789", "subtotal": "123.456789"},
                {"amount": "23.456789", "payment_mode": "upi", "gateway_ref": "UPI-1"},
                user,
            )
            self.assertEqual(created["total_amount"], "123.456789")
            self.assertEqual(created["paid_amount"], "23.456789")
            self.assertEqual(created["due_amount"], "100.000000")

            pay2 = bi.record_payment_atomic(
                None, 1, created["invoice_id"],
                {"amount": "0.0055", "payment_mode": "card", "gateway_ref": "CARD-1"},
                user,
            )
            self.assertEqual(pay2["paid_amount"], "23.462289")
            self.assertEqual(pay2["due_amount"], "99.994500")

    def test_multiple_payments_idempotency_and_overpay_prevention(self):
        raw = _setup_billing_db()
        user = {"username": "cashier1"}
        with patch.object(legacy_sql, "get_connection", lambda db: _CompatConn(raw)):
            inv = bi.create_invoice_and_payment_atomic(
                None, 1,
                {"invoice_no": "INV-PAY-1", "patient_id": "PAT-1", "module": "OP", "total_amount": "100"},
                None, user,
            )
            p1 = bi.record_payment_atomic(None, 1, inv["invoice_id"], {"amount": "40", "payment_mode": "cash"}, user, idempotency_key="pay-k1")
            self.assertEqual(p1["payment_status"], "partial")

            # Duplicate payment with same idempotency key replays without double charging
            p1_dup = bi.record_payment_atomic(None, 1, inv["invoice_id"], {"amount": "40", "payment_mode": "cash"}, user, idempotency_key="pay-k1")
            self.assertTrue(p1_dup.get("idempotent_replay"))

            # Exceeding remaining balance is rejected
            with self.assertRaises(HTTPException) as ctx:
                bi.record_payment_atomic(None, 1, inv["invoice_id"], {"amount": "70", "payment_mode": "card"}, user)
            self.assertEqual(ctx.exception.status_code, 400)

            # Final payment settles invoice
            p2 = bi.record_payment_atomic(None, 1, inv["invoice_id"], {"amount": "60", "payment_mode": "upi"}, user)
            self.assertEqual(p2["payment_status"], "paid")
            self.assertEqual(p2["due_amount"], "0")

    def test_invoice_financial_integrity_correction_cancellation_and_delete_guard(self):
        raw = _setup_billing_db()
        maker = {"username": "cashier1"}
        sup = {"username": "sup1"}
        with patch.object(legacy_sql, "get_connection", lambda db: _CompatConn(raw)):
            inv = bi.create_invoice_and_payment_atomic(
                None, 1,
                {"invoice_no": "INV-INT-1", "patient_id": "PAT-1", "module": "OP", "total_amount": "200"},
                {"amount": "50", "payment_mode": "cash"}, maker,
            )
            # Direct modification of financial fields blocked
            with self.assertRaises(HTTPException) as ctx:
                bi.update_invoice_metadata_only(None, 1, inv["invoice_id"], {"paid_amount": "200"}, maker)
            self.assertEqual(ctx.exception.status_code, 400)

            # Deleting invoice with transactions blocked
            with self.assertRaises(HTTPException) as ctx2:
                bi.delete_invoice_safe(None, 1, inv["invoice_id"])
            self.assertEqual(ctx2.exception.status_code, 409)

            # Controlled correction updates total, due, version, and ledger
            corr = bi.correct_invoice_controlled(None, 1, inv["invoice_id"], {"total_amount": "150", "reason": "Tariff fix"}, sup)
            self.assertEqual(corr["due_amount"], "100")

            # Cannot cancel invoice with unrefunded payments
            with self.assertRaises(HTTPException):
                bi.cancel_or_reverse_invoice(None, 1, inv["invoice_id"], "Duplicate", sup)

            # Unpaid invoice can be cancelled
            inv2 = bi.create_invoice_and_payment_atomic(
                None, 1,
                {"invoice_no": "INV-INT-2", "patient_id": "PAT-1", "module": "OP", "total_amount": "80"},
                None, maker,
            )
            canc = bi.cancel_or_reverse_invoice(None, 1, inv2["invoice_id"], "Entered in error", sup)
            self.assertEqual(canc["status"], "cancelled")

    def test_refund_maker_checker_exceed_limit_duplicate_and_reversal(self):
        raw = _setup_billing_db()
        maker = {"username": "cashier1"}
        checker = {"username": "sup1"}
        with patch.object(legacy_sql, "get_connection", lambda db: _CompatConn(raw)):
            inv = bi.create_invoice_and_payment_atomic(
                None, 1,
                {"invoice_no": "INV-RF-1", "patient_id": "PAT-1", "module": "OP", "total_amount": "100"},
                {"amount": "100", "payment_mode": "cash"}, maker,
            )
            # Exceeding paid amount blocked
            with self.assertRaises(HTTPException) as ctx:
                bi.request_invoice_refund(None, 1, {"invoice_id": inv["invoice_id"], "amount": "120", "reason": "Too high"}, maker)
            self.assertEqual(ctx.exception.status_code, 409)

            rf = bi.request_invoice_refund(
                None, 1,
                {"invoice_id": inv["invoice_id"], "original_payment_id": inv["payment_id"], "amount": "40", "reason": "Partial refund"},
                maker, idempotency_key="rf-1",
            )
            # Duplicate request with same key returns same record
            rf_dup = bi.request_invoice_refund(
                None, 1,
                {"invoice_id": inv["invoice_id"], "original_payment_id": inv["payment_id"], "amount": "40", "reason": "Partial refund"},
                maker, idempotency_key="rf-1",
            )
            self.assertTrue(rf_dup.get("idempotent_replay"))

            # Maker cannot approve own refund
            with self.assertRaises(HTTPException) as self_app:
                bi.approve_refund_with_maker_checker(None, 1, rf["refund_id"], maker)
            self.assertEqual(self_app.exception.status_code, 403)

            # Supervisor approves and cashier pays
            bi.approve_refund_with_maker_checker(None, 1, rf["refund_id"], checker)
            paid = bi.pay_invoice_refund(None, 1, rf["refund_id"], "VCH-REF-1", maker)
            self.assertEqual(paid["status"], "paid")

            # Duplicate payout blocked
            with self.assertRaises(HTTPException):
                bi.pay_invoice_refund(None, 1, rf["refund_id"], "VCH-REF-1", maker)

            # Controlled reversal restores balance
            rev = bi.reverse_paid_refund(None, 1, rf["refund_id"], "Bank bounce", checker)
            self.assertTrue(rev["is_reversed"])

    def test_credit_notes_gst_approval_cancel_and_reconciliation(self):
        raw = _setup_billing_db()
        maker = {"username": "cashier1"}
        checker = {"username": "sup1"}
        with patch.object(legacy_sql, "get_connection", lambda db: _CompatConn(raw)):
            inv = bi.create_invoice_and_payment_atomic(
                None, 1,
                {"invoice_no": "INV-CN-1", "patient_id": "PAT-1", "module": "OP", "total_amount": "118"},
                None, maker,
            )
            cn = bi.create_credit_note(
                None, 1,
                {"invoice_id": inv["invoice_id"], "subtotal": "100", "gst_rate": "18", "reason": "Service discount", "submit": True},
                maker,
            )
            self.assertEqual(cn["cgst_amount"], "9.00")
            self.assertEqual(cn["sgst_amount"], "9.00")
            self.assertEqual(cn["total_amount"], "118.00")
            self.assertEqual(cn["status"], "pending_approval")

            # Maker cannot approve own credit note
            with self.assertRaises(HTTPException) as self_cn:
                bi.transition_credit_note(None, 1, cn["id"], "approve", None, maker)
            self.assertEqual(self_cn.exception.status_code, 403)

            bi.transition_credit_note(None, 1, cn["id"], "approve", None, checker)
            issued = bi.transition_credit_note(None, 1, cn["id"], "issue", None, checker)
            self.assertEqual(issued["status"], "issued")

            # Cancel issued credit note reverses invoice balance & ledger
            cancelled = bi.transition_credit_note(None, 1, cn["id"], "cancel", "Issued to wrong bill", checker)
            self.assertEqual(cancelled["status"], "cancelled")

            # Hospital isolation: hospital 2 cannot see hospital 1's invoice or credit note
            with self.assertRaises(HTTPException) as iso:
                bi.get_invoice_history(None, 2, inv["invoice_id"])
            self.assertEqual(iso.exception.status_code, 404)

            # Ledger immutability & reconciliation
            with self.assertRaises(HTTPException) as imm:
                bi.prevent_ledger_mutation()
            self.assertEqual(imm.exception.status_code, 403)

            recon = bi.get_reconciliation_report(None, 1)
            self.assertTrue(recon["ledger_balanced"])
            self.assertTrue(recon["is_reconciled"])
            self.assertEqual(recon["discrepancy_count"], 0)
