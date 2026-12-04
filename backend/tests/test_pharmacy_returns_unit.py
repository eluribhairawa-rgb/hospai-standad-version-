"""Unit tests for Pharmacy Returns & Credit Notes workflow (SQLite in-memory)."""
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import legacy_queries as lq


class _SqlCompatCursor:
    def __init__(self, cur):
        self._cur = cur

    def execute(self, sql, params=()):
        # Translate PostgreSQL-only FOR UPDATE / CAST AS numeric for SQLite
        cleaned = (
            sql.replace("FOR UPDATE OF pi", "")
            .replace("FOR UPDATE", "")
            .replace("AS numeric", "AS REAL")
        )
        return self._cur.execute(cleaned, params)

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


class _SqlCompatConn:
    def __init__(self, conn):
        self._conn = conn

    def cursor(self):
        return _SqlCompatCursor(self._conn.cursor())

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type:
            self._conn.rollback()
        else:
            self._conn.commit()


def _setup_db():
    raw = sqlite3.connect(":memory:")
    raw.row_factory = sqlite3.Row
    raw.executescript(
        """
        CREATE TABLE patients (
            patient_id TEXT PRIMARY KEY,
            name TEXT,
            last_name TEXT
        );
        CREATE TABLE invoices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            invoice_no TEXT,
            total_amount REAL DEFAULT 0,
            paid_amount REAL DEFAULT 0,
            refunded_amount REAL DEFAULT 0,
            payment_status TEXT DEFAULT 'paid'
        );
        CREATE TABLE invoice_payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            invoice_id INTEGER NOT NULL,
            amount REAL NOT NULL,
            payment_mode TEXT,
            gateway_ref TEXT
        );
        CREATE TABLE pharmacy_inventory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            medicine_id INTEGER,
            medicine_name TEXT NOT NULL,
            batch_no TEXT,
            qty_available INTEGER DEFAULT 0,
            qty_damaged INTEGER DEFAULT 0,
            qty_quarantine INTEGER DEFAULT 0,
            quantity INTEGER DEFAULT 0,
            reorder_level INTEGER DEFAULT 10,
            unit_price REAL DEFAULT 0,
            stock_condition TEXT DEFAULT 'proper',
            stock_source TEXT DEFAULT 'CASH'
        );
        CREATE TABLE pharmacy_sales (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            patient_id TEXT,
            admission_id INTEGER,
            invoice_id INTEGER,
            medicine_name TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            unit_price REAL NOT NULL,
            amount REAL NOT NULL,
            payment_mode TEXT DEFAULT 'cash',
            billing_type TEXT DEFAULT 'OPD_IMMEDIATE',
            stock_source TEXT DEFAULT 'CASH',
            sold_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE stock_movements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pharmacy_inventory_id INTEGER NOT NULL,
            stock_source TEXT NOT NULL,
            movement_type TEXT NOT NULL,
            delta_qty INTEGER NOT NULL,
            ref_table TEXT,
            ref_id INTEGER,
            actor TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE stock_adjustments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pharmacy_inventory_id INTEGER NOT NULL,
            delta_qty INTEGER NOT NULL,
            reason TEXT NOT NULL,
            adjusted_by TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE pharmacy_returns (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            original_sale_id INTEGER NOT NULL,
            pharmacy_inventory_id INTEGER NOT NULL,
            quantity INTEGER NOT NULL,
            stock_source TEXT NOT NULL,
            reason TEXT NOT NULL,
            rejection_reason TEXT,
            refund_amount REAL DEFAULT 0,
            status TEXT DEFAULT 'quarantined',
            created_by TEXT,
            reviewed_by TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            reviewed_at TIMESTAMP,
            idempotency_key TEXT UNIQUE
        );
        """
    )
    raw.execute("INSERT INTO patients (patient_id, name, last_name) VALUES ('PAT-1', 'Asha', 'Rao')")
    raw.execute("INSERT INTO invoices (id, invoice_no, total_amount, paid_amount, refunded_amount, payment_status) VALUES (1, 'INV-001', 100.0, 100.0, 0.0, 'paid')")
    raw.execute("INSERT INTO invoice_payments (invoice_id, amount, payment_mode, gateway_ref) VALUES (1, 100.0, 'cash', 'PAY-1')")
    # Two batches: batch 1 (id=1) was NOT sold; batch 2 (id=2) WAS sold
    raw.execute("INSERT INTO pharmacy_inventory (id, medicine_name, batch_no, qty_available, qty_quarantine, quantity, stock_source) VALUES (1, 'Dolo 650', 'B-OLD', 5, 0, 5, 'CASH')")
    raw.execute("INSERT INTO pharmacy_inventory (id, medicine_name, batch_no, qty_available, qty_quarantine, quantity, stock_source) VALUES (2, 'Dolo 650', 'B-SOLD', 6, 0, 6, 'CASH')")
    raw.execute("INSERT INTO pharmacy_sales (id, patient_id, invoice_id, medicine_name, quantity, unit_price, amount, payment_mode, stock_source) VALUES (10, 'PAT-1', 1, 'Dolo 650', 4, 25.0, 100.0, 'cash', 'CASH')")
    raw.execute("INSERT INTO stock_movements (pharmacy_inventory_id, stock_source, movement_type, delta_qty, ref_table, ref_id, actor) VALUES (2, 'CASH', 'dispense', -4, 'pharmacy_sales', 10, 'counter1')")
    raw.commit()
    return raw


class TestPharmacyReturnsWorkflow(unittest.TestCase):
    def test_return_stays_quarantined_and_no_refund_before_approval(self):
        raw = _setup_db()
        with patch.object(lq, "get_connection", lambda db: _SqlCompatConn(raw)):
            ret_id = lq.create_pharmacy_return(
                None,
                {"original_sale_id": 10, "quantity": 2, "reason": "Extra strips", "idempotency_key": "k-1"},
                "counter1",
            )
            self.assertIsNotNone(ret_id)

            # Idempotency: calling again with same key returns same id without duplicating
            self.assertEqual(
                lq.create_pharmacy_return(
                    None,
                    {"original_sale_id": 10, "quantity": 2, "reason": "Extra strips", "idempotency_key": "k-1"},
                    "counter1",
                ),
                ret_id,
            )

            # Quarantined on exact sold batch (id=2), NOT batch 1; qty_available unchanged
            b1 = raw.execute("SELECT * FROM pharmacy_inventory WHERE id = 1").fetchone()
            b2 = raw.execute("SELECT * FROM pharmacy_inventory WHERE id = 2").fetchone()
            self.assertEqual(b1["qty_quarantine"], 0)
            self.assertEqual(b1["qty_available"], 5)
            self.assertEqual(b2["qty_quarantine"], 2)
            self.assertEqual(b2["qty_available"], 6)

            # Invoice and payments MUST NOT be touched before pharmacist approval
            inv = raw.execute("SELECT * FROM invoices WHERE id = 1").fetchone()
            self.assertEqual(inv["refunded_amount"], 0.0)
            self.assertEqual(inv["paid_amount"], 100.0)
            self.assertEqual(inv["payment_status"], "paid")
            neg_payments = raw.execute("SELECT * FROM invoice_payments WHERE invoice_id = 1 AND amount < 0").fetchall()
            self.assertEqual(len(neg_payments), 0)

    def test_release_approves_refund_and_returns_to_exact_batch(self):
        raw = _setup_db()
        with patch.object(lq, "get_connection", lambda db: _SqlCompatConn(raw)):
            ret_id = lq.create_pharmacy_return(
                None,
                {"original_sale_id": 10, "quantity": 2, "reason": "Unopened"},
                "counter1",
            )
            result = lq.release_pharmacy_return(None, ret_id, "pharmacist1")
            self.assertEqual(result["refund_amount"], 50.0)

            # Stock moved from quarantine back to batch 2's qty_available
            b2 = raw.execute("SELECT * FROM pharmacy_inventory WHERE id = 2").fetchone()
            self.assertEqual(b2["qty_quarantine"], 0)
            self.assertEqual(b2["qty_available"], 8)

            # Invoice and negative payment recorded once
            inv = raw.execute("SELECT * FROM invoices WHERE id = 1").fetchone()
            self.assertEqual(inv["refunded_amount"], 50.0)
            self.assertEqual(inv["paid_amount"], 50.0)
            neg_payments = raw.execute("SELECT * FROM invoice_payments WHERE invoice_id = 1 AND amount < 0").fetchall()
            self.assertEqual(len(neg_payments), 1)
            self.assertEqual(neg_payments[0]["amount"], -50.0)

            # Duplicate approval / refund is blocked
            with self.assertRaisesRegex(ValueError, "already been reviewed"):
                lq.release_pharmacy_return(None, ret_id, "pharmacist1")

            # Credit note reflects approved refund
            note = lq.get_pharmacy_return_receipt(None, ret_id)
            self.assertEqual(note["status"], "released")
            self.assertEqual(note["refund_amount"], 50.0)

    def test_reject_requires_reason_keeps_out_of_stock_and_no_refund(self):
        raw = _setup_db()
        with patch.object(lq, "get_connection", lambda db: _SqlCompatConn(raw)):
            ret_id = lq.create_pharmacy_return(
                None,
                {"original_sale_id": 10, "quantity": 2, "reason": "Damaged"},
                "counter1",
            )

            with self.assertRaisesRegex(ValueError, "rejection reason"):
                lq.reject_pharmacy_return(None, ret_id, "pharmacist1", reason="  ")

            self.assertTrue(lq.reject_pharmacy_return(None, ret_id, "pharmacist1", reason="Seal broken"))

            # Out of quarantine AND NOT added to saleable qty_available
            b2 = raw.execute("SELECT * FROM pharmacy_inventory WHERE id = 2").fetchone()
            self.assertEqual(b2["qty_quarantine"], 0)
            self.assertEqual(b2["qty_available"], 6)

            ret = raw.execute("SELECT * FROM pharmacy_returns WHERE id = ?", (ret_id,)).fetchone()
            self.assertEqual(ret["status"], "rejected")
            self.assertEqual(ret["rejection_reason"], "Seal broken")
            self.assertEqual(ret["refund_amount"], 0.0)

            # No refund on invoice or invoice_payments
            inv = raw.execute("SELECT * FROM invoices WHERE id = 1").fetchone()
            self.assertEqual(inv["refunded_amount"], 0.0)
            self.assertEqual(inv["paid_amount"], 100.0)
            neg_payments = raw.execute("SELECT * FROM invoice_payments WHERE invoice_id = 1 AND amount < 0").fetchall()
            self.assertEqual(len(neg_payments), 0)
